#include <ESP8266WiFi.h>
#include <WiFiClientSecureBearSSL.h>
#include <SoftwareSerial.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <time.h>
#include <math.h>
#include <Wire.h>
#include <Adafruit_VL53L0X.h>
#include "secrets.h"

// Lab wiring: ESP D5/D6 encoders, D7 serial TX to Nano RX, D2/D1 I2C.
SoftwareSerial motor(-1,D7);
BearSSL::WiFiClientSecure tls;
PubSubClient mqtt(tls);
const char DEVICE[]="esp8266-lab01";
const char COMMANDS[]="lab/esp8266-lab01/commands";
const char EVENTS[]="lab/esp8266-lab01/events";
const char SENSORS[]="lab/esp8266-lab01/sensors";
constexpr double PI_VALUE=3.141592653589793;
constexpr double TICKS_PER_MM=20.0/(PI_VALUE*64.0);
constexpr long OUTBOUND_MM=2000;
constexpr unsigned long LOAD_MS=10000;
long targetTicks(long distance) { return lround(distance*TICKS_PER_MM); }
constexpr int PWM=100;

// ---- obstacle settings ----
constexpr int STOP_MM=300, RESUME_MM=350, SLOW_MM=600, SLOW_PWM=70;
constexpr unsigned long AUTO_RESUME_MS=1000;     // path must stay clear this long before auto restart
Adafruit_VL53L0X tof;
bool tofOk=false, blocked=false, obstaclePaused=false;
int frontMm=9999;
unsigned long rangeAt=0, lastRange=0, clearSince=0;

enum Phase { Idle, Pickup, Loading, Delivery, Paused, Canceled, Fault };
Phase phase=Idle, interrupted=Idle;
volatile unsigned long ticksL=0,ticksR=0,edgeL=0,edgeR=0;
unsigned long startL,startR,prevL,prevR,progressL,progressR,loadAt,loadElapsed;
unsigned long lastControl,lastTelemetry,lastConnect,probeUntil;
char task[20]="", probe[20]="", lastStart[28]="";
unsigned int sequence=0;
struct Event { char id[20]; const char *name; unsigned int seq; int front; const char *encoderSide; const char *reason; };
Event queue[12];
byte head=0, count=0;

void IRAM_ATTR leftEdge() {
  unsigned long now=micros();
  if (now-edgeL>300) { ++ticksL; edgeL=now; }
}
void IRAM_ATTR rightEdge() {
  unsigned long now=micros();
  if (now-edgeR>300) { ++ticksR; edgeR=now; }
}

void readCounts(unsigned long &l,unsigned long &r) {
  noInterrupts(); l=ticksL; r=ticksR; interrupts();
}
void stopMotor() { motor.print("M,0,0\n"); }

void report(const char *name,const char *id,int front=-1,const char *encoderSide="",const char *reason="") {
  Serial.printf("%s %s\n",name,id);
  if (count==12) { Serial.println("Event buffer full"); return; }
  Event &event=queue[(head+count)%12];
  strcpy(event.id,id);
  event.name=name; event.front=front; event.encoderSide=encoderSide; event.reason=reason; event.seq=sequence++;
  ++count;
}

void publishEvents() {
  while (count && mqtt.connected()) {
    const Event &event=queue[head];
    char payload[272];
    snprintf(payload,sizeof(payload),
             "{\"device_id\":\"%s\",\"task_id\":\"%s\",\"event\":\"%s\",\"seq\":%u,\"front_mm\":%d,\"encoder_side\":\"%s\",\"reason\":\"%s\"}",
             DEVICE,event.id,event.name,event.seq,event.front,event.encoderSide,event.reason);
    if (!mqtt.publish(EVENTS,payload,false)) return;
    head=(head+1)%12; --count;
  }
}

void beginLeg(Phase next) {
  readCounts(startL,startR);
  prevL=startL; prevR=startR;
  progressL=progressR=millis();
  phase=next;
}

bool active() { return phase==Pickup || phase==Loading || phase==Delivery; }

void pauseRun(const char *reason,int distance=-1) {
  if (!active()) return;
  obstaclePaused = !strcmp(reason,"OBSTACLE_STOP");   // only obstacle stops restart automatically
  stopMotor();
  if (phase==Loading) loadElapsed=millis()-loadAt;
  interrupted=phase;
  phase=Paused;
  report(reason,task,distance);
}

void resumeRun() {
  phase=interrupted;
  if (phase==Loading) loadAt=millis()-loadElapsed;
  readCounts(prevL,prevR); progressL=progressR=millis();
  report("RESUMED",task);
}

// Automatic restart after an obstacle stop: path clear for AUTO_RESUME_MS, sensor OK, cloud link up.
void autoResume() {
  if (phase!=Paused || !obstaclePaused || blocked || !tofOk ||
      WiFi.status()!=WL_CONNECTED || !mqtt.connected()) { clearSince=0; return; }
  if (!clearSince) clearSince=millis();
  if (millis()-clearSince>=AUTO_RESUME_MS) { obstaclePaused=false; clearSince=0; resumeRun(); }
}

// Distance sensor, read every 100 ms. Status 4 = nothing in range = clear.
void readSensor() {
  if (!tofOk || millis()-lastRange<100) return;
  lastRange=millis();
  VL53L0X_RangingMeasurementData_t m;
  tof.rangingTest(&m,false);
  if (m.RangeStatus!=0 && m.RangeStatus!=4) return;              // hardware fault: no update -> SENSOR_FAULT after 0.5 s
  frontMm=(m.RangeStatus==4) ? 9999 : (int)m.RangeMilliMeter;
  rangeAt=millis();
  if (frontMm<STOP_MM) {
    if (!blocked) { blocked=true; pauseRun("OBSTACLE_STOP",frontMm); }
  } else if (frontMm>=RESUME_MM) {
    blocked=false;
  }
}

const char *readinessIssue() {
  if (!tofOk || millis()-rangeAt>500) return "sensor_unavailable";
  if (blocked) return "obstacle";
  return nullptr;
}

bool safeId(const char *id,size_t limit) {
  return *id && strlen(id)<=limit &&
         strspn(id,"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")==strlen(id);
}

void onCommand(char *topic,byte *bytes,unsigned int length) {
  JsonDocument json;
  if (strcmp(topic,COMMANDS) || deserializeJson(json,bytes,length)) return;
  const char *verb=json["command"] | "";
  const char *id=json["task_id"] | "";
  if (!safeId(id,19)) return;
  unsigned long expires=json["expires_at"] | 0UL;
  if (!strcmp(verb,"PROBE")) Serial.printf("MQTT PROBE received: %s\n",id);
  if (expires && (unsigned long)time(nullptr)>expires) return;
  if (!strcmp(verb,"PROBE")) {
    if (phase!=Idle && phase!=Canceled && phase!=Fault) { report("REJECTED_BUSY",id); return; }
    if (const char *reason=readinessIssue()) {
      report("REJECTED_NOT_READY",id,frontMm,"",reason); return;
    }
    phase=Idle;
    strcpy(probe,id);
    probeUntil=millis()+20000;
    report("READY_TO_START",id);
  } else if (!strcmp(verb,"START_TASK")) {
    const char *cmd=json["command_id"] | "";
    if (const char *reason=readinessIssue()) {
      report("REJECTED_START",id,frontMm,"",reason); return;
    }
    if (phase!=Idle || strcmp(id,probe) || (long)(probeUntil-millis())<=0 ||
        !safeId(cmd,27) || !strcmp(cmd,lastStart) || (json["pickup_mm"] | 0)!=OUTBOUND_MM ||
        (json["delivery_mm"] | 0)!=OUTBOUND_MM || (json["pause_ms"] | 0)!=LOAD_MS ||
        strcmp(json["collection"] | "", "BHS01") || strcmp(json["stand"] | "", "A1")) {
      report("REJECTED_START",id,frontMm); return;
    }
    strcpy(task,id); strcpy(lastStart,cmd); probe[0]='\0';
    beginLeg(Pickup);
    report("TASK_ACCEPTED",task); report("TO_PICKUP",task);
  } else if (!strcmp(verb,"CANCEL") && (!strcmp(id,task) || (phase==Idle && !strcmp(id,probe)))) {
    stopMotor();
    strcpy(task,id); probe[0]='\0';
    phase=Canceled; report("CANCELED",task);
  } else if (!strcmp(verb,"RESUME") && !strcmp(id,task) && phase==Paused) {
    if (blocked || !tofOk || millis()-rangeAt>500) { Serial.println("RESUME ignored: path not clear or sensor not ready"); return; }
    obstaclePaused=false; clearSince=0;
    resumeRun();
  }
}

void drive() {
  const unsigned long now=millis();
  if (phase==Loading) {
    stopMotor();
    if (now-loadAt>=LOAD_MS) { beginLeg(Delivery); report("TO_STAND",task); }
    return;
  }
  if (!active()) { stopMotor(); return; }
  const long target=targetTicks(OUTBOUND_MM);
  unsigned long l,r;
  readCounts(l,r);
  long a=l-startL,b=r-startR;
  if (a>=target && b>=target) {
    stopMotor();
    if (phase==Pickup) { phase=Loading; loadAt=now; report("AT_COLLECTION",task); }
    else {
      phase=Idle;
      report("AT_STAND",task);
      report("READY",task);
      task[0]='\0';
    }
    return;
  }
  if (l!=prevL || a>=target) { prevL=l; progressL=now; }
  if (r!=prevR || b>=target) { prevR=r; progressR=now; }
  const bool leftStalled=now-progressL>1200;
  const bool rightStalled=now-progressR>1200;
  if (leftStalled || rightStalled) {
    stopMotor();
    phase=Fault;
    report("ENCODER_FAULT",task,-1,leftStalled && rightStalled ? "both" : leftStalled ? "left" : "right");
    return;
  }
  int base=(frontMm<SLOW_MM) ? SLOW_PWM : PWM;     // slow down near an obstacle
  int correction=constrain((int)((a-b)*3),-30,30);
  const int left=a>=target ? 0 : base-correction;
  const int right=b>=target ? 0 : base+correction;
  motor.printf("M,%d,%d\n",left,right);
}

void setup() {
  Serial.begin(115200);
  motor.begin(9600);
  stopMotor();
  pinMode(D5,INPUT); pinMode(D6,INPUT);
  attachInterrupt(digitalPinToInterrupt(D5),leftEdge,RISING);
  attachInterrupt(digitalPinToInterrupt(D6),rightEdge,RISING);
  Wire.begin(D2,D1);                       // SDA, SCL
  tofOk=tof.begin();
  Serial.println(tofOk ? "VL53L0X OK" : "VL53L0X NOT FOUND - missions will be rejected");
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID,WIFI_PASS);
  configTime(0,0,"pool.ntp.org","time.nist.gov");
  static BearSSL::X509List ca(AWS_CA), cert(AWS_CERT);
  static BearSSL::PrivateKey key(AWS_KEY);
  tls.setTrustAnchors(&ca); tls.setClientRSACert(&cert,&key);
  mqtt.setServer(AWS_ENDPOINT,8883);
  mqtt.setCallback(onCommand);
  mqtt.setBufferSize(512);
  mqtt.setKeepAlive(3);
}

void loop() {
  readSensor();
  autoResume();
  if (active() && (!tofOk || millis()-rangeAt>500)) pauseRun("SENSOR_STOP");
  if (WiFi.status()!=WL_CONNECTED || !mqtt.connected()) pauseRun("LINK_STOP");
  if (WiFi.status()==WL_CONNECTED && time(nullptr)>1700000000) {
    if (!mqtt.connected() && millis()-lastConnect>=3000) {
      lastConnect=millis();
      if (mqtt.connect(DEVICE)) {
        if (!mqtt.subscribe(COMMANDS,1)) mqtt.disconnect();
        else Serial.println("MQTT subscription sent");
      } else Serial.printf("MQTT connection error: %d\n",mqtt.state());
    }
    if (mqtt.connected() && !mqtt.loop()) pauseRun("LINK_STOP");
  }
  if (millis()-lastControl>=100) {
    lastControl=millis();
    drive();
  }
  publishEvents();
  if (mqtt.connected() && millis()-lastTelemetry>=1000) {
    lastTelemetry=millis();
    unsigned long l,r;
    readCounts(l,r);
    char payload[175];
    snprintf(payload,sizeof(payload),"{\"device_id\":\"%s\",\"left_ticks\":%lu,\"right_ticks\":%lu,\"front_mm\":%d,\"state\":\"%s\"}",
             DEVICE,l,r,frontMm,phase==Idle ? "IDLE" : active() ? "ACTIVE" : "STOPPED");
    mqtt.publish(SENSORS,payload,false);
  }
}
