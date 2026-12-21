#include <ESP8266WiFi.h>
#include <WiFiClientSecureBearSSL.h>
#include <SoftwareSerial.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <time.h>
#include "secrets.h"

// Lab wiring: ESP D5/D6 wheel encoders, D2 RX / D7 TX to existing Nano.
SoftwareSerial motor(D2,D7);
BearSSL::WiFiClientSecure tls;
PubSubClient mqtt(tls);
const char DEVICE[]="esp8266-lab01";
const char COMMANDS[]="lab/esp8266-lab01/commands";
const char EVENTS[]="lab/esp8266-lab01/events";
const char SENSORS[]="lab/esp8266-lab01/sensors";
constexpr long TICKS_PER_LEG=98; // 6.5 cm wheel, 20 rising edges/rev; verify on floor.
constexpr int PWM=100;
enum Phase { Idle, Pickup, Loading, Delivery, Paused, Done, Canceled, Fault };
Phase phase=Idle, interrupted=Idle;
volatile unsigned long ticksL=0,ticksR=0,edgeL=0,edgeR=0;
unsigned long startL,startR,prevL,prevR,progressL,progressR,loadAt,loadElapsed;
unsigned long lastControl,lastTelemetry,lastConnect,probeUntil;
char task[20]="", probe[20]="", lastStart[28]="";
unsigned int sequence=0;
struct Event { char id[20]; const char *name; unsigned int seq; int front; };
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

void report(const char *name,const char *id,int front=-1) {
  Serial.printf("%s %s\n",name,id);
  if (count==12) { Serial.println("Event buffer full"); return; }
  Event &event=queue[(head+count)%12];
  strcpy(event.id,id);
  event.name=name; event.front=front; event.seq=sequence++;
  ++count;
}

void publishEvents() {
  while (count && mqtt.connected()) {
    const Event &event=queue[head];
    char payload[190];
    snprintf(payload,sizeof(payload),
             "{\"device_id\":\"%s\",\"task_id\":\"%s\",\"event\":\"%s\",\"seq\":%u,\"front_mm\":%d}",
             DEVICE,event.id,event.name,event.seq,event.front);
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
  stopMotor();
  if (phase==Loading) loadElapsed=millis()-loadAt;
  interrupted=phase;
  phase=Paused;
  report(reason,task,distance);
}

// Future obstacle support. Install and validate a front sensor before enabling:
// void checkObstacle(int frontMm) {
//   if (frontMm >= 0 && frontMm < 100) pauseRun("OBSTACLE_STOP", frontMm);
// }
// Also gate PROBE, START_TASK and RESUME on validated clearance when enabling it.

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
    if (phase!=Idle) { report("REJECTED_BUSY",id); return; }
    strcpy(probe,id);
    probeUntil=millis()+20000;
    report("READY_TO_START",id);
  } else if (!strcmp(verb,"START_TASK")) {
    const char *cmd=json["command_id"] | "";
    if (phase!=Idle || strcmp(id,probe) || (long)(probeUntil-millis())<=0 ||
        !safeId(cmd,27) || !strcmp(cmd,lastStart) || (json["pickup_mm"] | 0)!=1000 ||
        (json["delivery_mm"] | 0)!=1000 || (json["pause_ms"] | 0)!=10000) {
      report("REJECTED_START",id); return;
    }
    strcpy(task,id); strcpy(lastStart,cmd); probe[0]='\0';
    beginLeg(Pickup);
    report("TASK_ACCEPTED",task); report("TO_PICKUP",task);
  } else if (!strcmp(verb,"CANCEL") && (!strcmp(id,task) || (phase==Idle && !strcmp(id,probe)))) {
    stopMotor();
    strcpy(task,id); probe[0]='\0';
    phase=Canceled; report("CANCELED",task);
  } else if (!strcmp(verb,"RESUME") && !strcmp(id,task) && phase==Paused) {
    phase=interrupted;
    if (phase==Loading) loadAt=millis()-loadElapsed;
    readCounts(prevL,prevR); progressL=progressR=millis();
    report("RESUMED",task);
  } else if (!strcmp(verb,"RESET") && !strcmp(id,task) &&
             (phase==Done || phase==Canceled || phase==Fault)) {
    stopMotor(); phase=Idle; report("READY",task); task[0]='\0';
  }
}

void drive() {
  const unsigned long now=millis();
  if (phase==Loading) {
    stopMotor();
    if (now-loadAt>=10000) { beginLeg(Delivery); report("TO_STAND",task); }
    return;
  }
  if (phase!=Pickup && phase!=Delivery) { stopMotor(); return; }
  unsigned long l,r;
  readCounts(l,r);
  long a=l-startL,b=r-startR;
  if (a>=TICKS_PER_LEG && b>=TICKS_PER_LEG) {
    stopMotor();
    if (phase==Pickup) { phase=Loading; loadAt=now; report("AT_COLLECTION",task); }
    else { phase=Done; report("AT_STAND",task); }
    return;
  }
  if (l!=prevL || a>=TICKS_PER_LEG) { prevL=l; progressL=now; }
  if (r!=prevR || b>=TICKS_PER_LEG) { prevR=r; progressR=now; }
  if (now-progressL>1200 || now-progressR>1200) {
    stopMotor(); phase=Fault; report("ENCODER_FAULT",task); return;
  }
  int correction=constrain((int)((a-b)*3),-35,35);
  motor.printf("M,%d,%d\n",a>=TICKS_PER_LEG ? 0 : PWM-correction,
              b>=TICKS_PER_LEG ? 0 : PWM+correction);
}

void setup() {
  Serial.begin(115200);
  motor.begin(9600);
  stopMotor();
  pinMode(D5,INPUT); pinMode(D6,INPUT);
  attachInterrupt(digitalPinToInterrupt(D5),leftEdge,RISING);
  attachInterrupt(digitalPinToInterrupt(D6),rightEdge,RISING);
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
    char payload[155];
    snprintf(payload,sizeof(payload),"{\"device_id\":\"%s\",\"left_ticks\":%lu,\"right_ticks\":%lu,\"state\":\"%s\"}",
             DEVICE,l,r,phase==Idle ? "IDLE" : active() ? "ACTIVE" : "STOPPED");
    mqtt.publish(SENSORS,payload,false);
  }
}
