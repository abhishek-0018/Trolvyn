#include <Wire.h>
#include <VL53L0X.h>
#include <util/atomic.h>

constexpr byte EN_L=5, EN_R=6, L1=7, L2=8, R1=9, R2=10;
constexpr long TICKS_PER_LEG=100;  // Calibrate for each wheel and the actual floor.
constexpr int STOP_MM=100, CLEAR_MM=130, BASE_PWM=100;
constexpr unsigned long LINK_MS=1000;  // Stop if the ESP has not pinged for this long (it pings every 200 ms).
enum Phase { Idle, Pickup, Loading, Delivery, Blocked, Done, Fault, Canceled };
Phase phase=Idle, interrupted=Idle;
VL53L0X range;
bool sensorReady=false;
volatile unsigned long leftTicks=0, rightTicks=0;
unsigned long lastPing=0, lastRange=0, timeL=0, timeR=0, pauseStart=0, pausedFor=0, lastReport=0;
unsigned long baseL=0, baseR=0, progressL=0, progressR=0;
int front=-1;
char task[20]="", command[28]="", input[80];
byte used=0;
bool overflow=false;

// Events wait here until the ESP replies "ACK <seq>"; the oldest is resent every RESEND_MS.
constexpr byte OUTBOX=8;
constexpr unsigned long RESEND_MS=300;
struct Pending { byte seq; const char *name; int mm; char task[20]; };
Pending outbox[OUTBOX];
byte outHead=0, outCount=0, nextSeq=0;
unsigned long lastSend=0;

void leftPulse() { ++leftTicks; }
void rightPulse() { ++rightTicks; }

void counts(unsigned long &l, unsigned long &r) {
  ATOMIC_BLOCK(ATOMIC_RESTORESTATE) { l=leftTicks; r=rightTicks; }
}

void stopMotors() {
  analogWrite(EN_L,0);
  analogWrite(EN_R,0);
}

// Every serial line ends in "*HH": the XOR of the bytes before '*', in hex.
void sendLine(const char *body) {
  static const char digits[]="0123456789ABCDEF";
  byte sum=0;
  for (const char *p=body; *p; ++p) sum^=(byte)*p;
  Serial.print(body); Serial.print('*');
  Serial.print(digits[sum>>4]); Serial.println(digits[sum&15]);
}

int hexDigit(char c) {
  if (c>='0' && c<='9') return c-'0';
  if (c>='A' && c<='F') return c-'A'+10;
  return -1;
}

// Strips a valid "*HH" checksum; returns false for a missing or wrong one.
bool checked(char *line) {
  char *star=strrchr(line,'*');
  if (!star || strlen(star)!=3) return false;
  int hi=hexDigit(star[1]), lo=hexDigit(star[2]);
  byte sum=0;
  for (char *p=line; p<star; ++p) sum^=(byte)*p;
  if (hi<0 || lo<0 || ((hi<<4)|lo)!=sum) return false;
  *star='\0';
  return true;
}

void sendOldest() {
  if (!outCount) return;
  Pending &e=outbox[outHead];
  char line[64];
  snprintf(line,sizeof(line),"EV %u %s %s %d",(unsigned)e.seq,e.task,e.name,e.mm);
  sendLine(line);
  lastSend=millis();
}

// Queues an event for task id; rejections report the task that was requested.
void eventFor(const char *name, const char *id) {
  if (outCount==OUTBOX) { outHead=(outHead+1)%OUTBOX; --outCount; }  // Drop the oldest if the ESP is gone for long.
  Pending &e=outbox[(outHead+outCount)%OUTBOX];
  e.seq=nextSeq++; e.name=name; e.mm=front;
  strncpy(e.task,id,sizeof(e.task)-1);
  e.task[sizeof(e.task)-1]='\0';
  if (++outCount==1) sendOldest();
}

void event(const char *name) { eventFor(name,task); }

// Why the tug cannot move now, or nullptr if it can.
const char *notReady(bool resume) {
  if (millis()-lastPing>=LINK_MS) return resume ? "RESUME_REJECTED_LINK" : "REJECTED_LINK";
  if (front<0) return resume ? "RESUME_REJECTED_SENSOR" : "REJECTED_SENSOR";
  if (front<CLEAR_MM) return resume ? "RESUME_REJECTED_OBSTACLE" : "REJECTED_OBSTACLE";
  return nullptr;
}

void block(const char *reason) {
  stopMotors();
  if (phase==Pickup || phase==Delivery || phase==Loading) {
    if (phase==Loading) pausedFor=millis()-pauseStart;  // RESUME continues the pause from here.
    interrupted=phase;
    phase=Blocked;
    event(reason);
  }
}

void leg(Phase next) {
  counts(baseL,baseR);
  progressL=baseL; progressR=baseR;
  timeL=timeR=millis();
  phase=next;
}

void receive(char *line) {
  if (!checked(line)) return;
  char *verb=strtok(line," ");
  if (!verb) return;
  if (!strcmp(verb,"PING")) { lastPing=millis(); return; }
  char *id=strtok(nullptr," "), *sequence=strtok(nullptr," ");
  if (!id) return;
  if (!strcmp(verb,"PROBE")) {
    const char *reason=phase!=Idle ? "REJECTED_BUSY" : notReady(false);
    eventFor(reason ? reason : "READY_TO_START",id);
    return;
  }
  if (!strcmp(verb,"ACK")) {
    if (outCount && atoi(id)==outbox[outHead].seq) {
      outHead=(outHead+1)%OUTBOX; --outCount;
      sendOldest();
    }
    return;
  }
  if (!strcmp(verb,"STOP") && !strcmp(id,task)) { block("OPERATOR_STOP"); return; }
  if (!strcmp(verb,"CANCEL")) {
    if ((phase!=Idle && strcmp(id,task)) || strlen(id)>=sizeof(task)) {
      eventFor("CANCEL_REJECTED",id);
      return;
    }
    if (phase==Idle) strcpy(task,id);
    stopMotors();
    phase=Canceled;
    event("CANCELED");
    return;
  }
  if (!strcmp(verb,"RESUME")) {
    const char *why=strcmp(id,task) ? "RESUME_REJECTED_TASK" :
                    phase==Fault ? "RESUME_REJECTED_FAULT" :
                    phase!=Blocked ? "RESUME_REJECTED_NOT_STOPPED" : notReady(true);
    if (why) { eventFor(why,id); return; }
    phase=interrupted;
    counts(progressL,progressR);
    timeL=timeR=millis();
    if (phase==Loading) pauseStart=millis()-pausedFor;
    event("RESUMED");
    return;
  }
  // The operator has put the tug back at the start of the route; accept the next START.
  if (!strcmp(verb,"RESET")) {
    const char *why=strcmp(id,task) ? "RESET_REJECTED_TASK" :
                    (phase!=Done && phase!=Fault && phase!=Canceled) ? "RESET_REJECTED_BUSY" : nullptr;
    if (why) { eventFor(why,id); return; }
    stopMotors();
    event("READY");
    phase=interrupted=Idle;
    task[0]='\0';
    return;
  }
  if (strcmp(verb,"START") || !sequence ||
      strlen(id)>=sizeof(task) || strlen(sequence)>=sizeof(command)) return;  // The ESP already rejects these.
  const char *why=phase!=Idle ? "REJECTED_BUSY" :
                  !strcmp(sequence,command) ? "REJECTED_DUPLICATE" : notReady(false);
  if (why) { eventFor(why,id); return; }
  strcpy(task,id);
  strcpy(command,sequence);
  leg(Pickup);
  event("TASK_ACCEPTED");
  event("TO_PICKUP");
}

void setup() {
  const byte motorPins[] = {EN_L,EN_R,L1,L2,R1,R2};
  for (byte pin : motorPins) {
    digitalWrite(pin,LOW);
    pinMode(pin,OUTPUT);
  }
  stopMotors();
  digitalWrite(L1,HIGH); digitalWrite(R1,HIGH);
  Serial.begin(9600);
  pinMode(2,INPUT_PULLUP); pinMode(3,INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(2),leftPulse,FALLING);
  attachInterrupt(digitalPinToInterrupt(3),rightPulse,FALLING);
  Wire.begin();
  range.setTimeout(60);
  sensorReady=range.init();
  if (sensorReady) range.startContinuous(40);
}

void loop() {
  if (millis()-lastRange>=40) {
    lastRange=millis();
    int reading=sensorReady ? range.readRangeContinuousMillimeters() : -1;
    front=(!sensorReady || range.timeoutOccurred() || reading<=0 || reading>=8190) ? -1 : reading;
  }
  // Obstacles only stop a moving tug; at collection people load within reach, so the
  // path is checked when the pause ends instead.
  if (phase==Pickup || phase==Delivery) {
    if (front<0) block("SENSOR_STOP");
    else if (front<STOP_MM) block("OBSTACLE_STOP");
  }
  if (millis()-lastPing>=LINK_MS) block("LINK_STOP");

  while (Serial.available()) {
    char ch=Serial.read();
    if (ch=='\n') {
      input[used]='\0';
      if (!overflow) receive(input);
      used=0; overflow=false;
    } else if (ch!='\r') {
      if (used<sizeof(input)-1) input[used++]=ch;
      else overflow=true;
    }
  }
  unsigned long l,r;
  counts(l,r);
  if (phase==Pickup || phase==Delivery) {
    long a=l-baseL, b=r-baseR;
    if (a>=TICKS_PER_LEG && b>=TICKS_PER_LEG) {
      stopMotors();
      if (phase==Pickup) {
        phase=Loading; pauseStart=millis(); event("AT_COLLECTION");
      } else {
        phase=Done; event("AT_STAND");
      }
    } else {
      if (l!=progressL || a>=TICKS_PER_LEG) { timeL=millis(); progressL=l; }
      if (r!=progressR || b>=TICKS_PER_LEG) { timeR=millis(); progressR=r; }
      if (millis()-timeL>900 || millis()-timeR>900) {
        stopMotors(); phase=Fault; event("ENCODER_FAULT");
      } else {
        int correction=constrain((a-b)*3,-35,35);
        analogWrite(EN_L,a>=TICKS_PER_LEG ? 0 : BASE_PWM-correction);
        analogWrite(EN_R,b>=TICKS_PER_LEG ? 0 : BASE_PWM+correction);
      }
    }
  } else if (phase==Loading && millis()-pauseStart>=10000) {
    if (front<0) block("SENSOR_STOP");                    // Leave only with the same clearance START needs.
    else if (front<CLEAR_MM) block("OBSTACLE_STOP");
    else { leg(Delivery); event("TO_STAND"); }
  }
  if (outCount && millis()-lastSend>=RESEND_MS) sendOldest();
  if (millis()-lastReport>=250) {
    lastReport=millis();
    char line[40];
    snprintf(line,sizeof(line),"RAW %d %lu %lu",front,l,r);
    sendLine(line);
  }
}
