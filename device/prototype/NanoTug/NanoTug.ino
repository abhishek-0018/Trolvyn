#include <Wire.h>
#include <VL53L0X.h>
#include <util/atomic.h>

constexpr byte EN_L=5, EN_R=6, L1=7, L2=8, R1=9, R2=10;
constexpr long TICKS_PER_LEG=100;  // Calibrate for each wheel and the actual floor.
constexpr int STOP_MM=100, CLEAR_MM=130, BASE_PWM=100;
enum Phase { Idle, Pickup, Loading, Delivery, Blocked, Done, Fault };
Phase phase=Idle, interrupted=Idle;
VL53L0X range;
bool sensorReady=false;
volatile unsigned long leftTicks=0, rightTicks=0;
unsigned long lastPing=0, lastRange=0, timeL=0, timeR=0, pauseStart=0, lastReport=0;
unsigned long baseL=0, baseR=0, progressL=0, progressR=0;
int front=-1;
char task[20]="", command[28]="", input[80];
byte used=0;
bool overflow=false;

void leftPulse() { ++leftTicks; }
void rightPulse() { ++rightTicks; }

void counts(unsigned long &l, unsigned long &r) {
  ATOMIC_BLOCK(ATOMIC_RESTORESTATE) { l=leftTicks; r=rightTicks; }
}

void stopMotors() {
  analogWrite(EN_L,0);
  analogWrite(EN_R,0);
}

void event(const char *name) {
  Serial.print(F("EV ")); Serial.print(task);
  Serial.print(' '); Serial.print(name);
  Serial.print(' '); Serial.println(front);
}

void block(const char *reason) {
  stopMotors();
  if (phase==Pickup || phase==Delivery || phase==Loading) {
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
  char *verb=strtok(line," ");
  if (!verb) return;
  if (!strcmp(verb,"PING")) { lastPing=millis(); return; }
  char *id=strtok(nullptr," "), *sequence=strtok(nullptr," ");
  if (!id) return;
  if (!strcmp(verb,"STOP") && !strcmp(id,task)) { block("OPERATOR_STOP"); return; }
  if (!strcmp(verb,"RESUME") && !strcmp(id,task) && phase==Blocked &&
      front>=CLEAR_MM && millis()-lastPing<2500) {
    phase=interrupted;
    counts(progressL,progressR);
    timeL=timeR=millis();
    if (phase==Loading) pauseStart=millis();
    event("RESUMED");
    return;
  }
  if (strcmp(verb,"START") || phase!=Idle || front<CLEAR_MM ||
      millis()-lastPing>=2500 || !sequence ||
      strlen(id)>=sizeof(task) || strlen(sequence)>=sizeof(command)) return;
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
  if (front<0) block("SENSOR_STOP");
  else if (front<STOP_MM) block("OBSTACLE_STOP");
  if (millis()-lastPing>=2500) block("LINK_STOP");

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
    leg(Delivery); event("TO_STAND");
  }
  if (millis()-lastReport>=250) {
    lastReport=millis();
    Serial.print(F("RAW ")); Serial.print(front);
    Serial.print(' '); Serial.print(l); Serial.print(' '); Serial.println(r);
  }
}
