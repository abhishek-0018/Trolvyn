#include "host.h"
#include <cassert>
#include <stdlib.h>
#define D1 5
#define D2 4
#define D7 13
#define IRAM_ATTR
#define RISING 1
inline unsigned long micros() { return millis() * 1000; }
inline void noInterrupts() {}
inline void interrupts() {}
HostStream Serial(nullptr, nullptr, &host::espLog);
#include "../LabEspTug/LabEspTug.ino"
namespace nano {
#include "../LabNanoMotor/LabNanoMotor.ino"
}

static void nanoFrame(const char *line) {
  strcpy(nano::line, line);
  nano::used = strlen(line);
  nano::processLine();
}

static void command(const char *payload) {
  std::string input(payload);
  onCommand(const_cast<char *>(COMMANDS), reinterpret_cast<byte *>(input.data()), input.size());
}

static void finishLeg(long ticks) {
  ticksL+=ticks; ticksR+=ticks;
  drive();
}

int main() {
  const char *start = R"({"command":"START_TASK","command_id":"test-1","task_id":"LAB-test","collection":"BHS01","stand":"A1","pickup_mm":2000,"delivery_mm":2000,"pause_ms":10000})";
  tofOk=true;
  command(start);
  assert(phase==Idle);
  command(R"({"command":"PROBE","task_id":"LAB-test"})");
  assert(host::espLog.find("READY_TO_START LAB-test")!=std::string::npos);
  command(start);
  assert(phase==Pickup);
  ticksL=4; ticksR=0;
  drive();
  assert(host::espToNano.sent.find("M,88,112")!=std::string::npos);
  ticksL=ticksR=targetTicks(2000);
  drive();
  assert(phase==Loading);
  host::now+=9999;
  drive();
  assert(phase==Loading);
  ++host::now;
  drive();
  assert(phase==Delivery);
  finishLeg(targetTicks(2000));
  assert(phase==Idle);
  assert(host::espLog.find("AT_STAND LAB-test")!=std::string::npos);
  assert(host::espLog.find("READY LAB-test")!=std::string::npos);
  assert(host::espToNano.sent.rfind("M,0,0\n")==host::espToNano.sent.size()-6);
  rangeAt=millis();
  command(R"({"command":"PROBE","task_id":"LAB-next"})");
  command(R"({"command":"START_TASK","command_id":"test-2","task_id":"LAB-next","collection":"BHS01","stand":"A1","pickup_mm":2000,"delivery_mm":2000,"pause_ms":10000})");
  assert(phase==Pickup);
  command(R"({"command":"CANCEL","task_id":"LAB-next"})");
  assert(phase==Canceled);
  for (const char *side : {"left", "right", "both"}) {
    head=count=0;
    beginLeg(Pickup);
    host::now+=1300;
    if (!strcmp(side,"left")) ++ticksR;
    if (!strcmp(side,"right")) ++ticksL;
    drive();
    assert(phase==Fault);
    assert(!strcmp(queue[(head+count-1)%12].encoderSide,side));
  }
  nano::setup();
  nanoFrame("M,0,0");
  nanoFrame("M,70,70");
  assert(host::pwm[nano::ENA]==70 && host::pwm[nano::ENB]==70);
  assert(host::level[nano::IN1] && !host::level[nano::IN2]);
  assert(host::level[nano::IN3] && !host::level[nano::IN4]);
  nanoFrame("M,70,-70");
  assert(host::level[nano::IN3] && !host::level[nano::IN4]);
  host::now+=nano::LINK_TIMEOUT_MS;
  nano::loop();
  assert(!host::pwm[nano::ENA] && !host::pwm[nano::ENB]);
  puts("Lab route, steering correction, pickup pause, delivery stop, next task and cancel passed.");
}
