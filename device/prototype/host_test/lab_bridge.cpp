#include "host.h"
#include <cassert>
#define D2 4
#define D7 13
#define IRAM_ATTR
#define RISING 1
inline unsigned long micros() { return millis() * 1000; }
inline void noInterrupts() {}
inline void interrupts() {}
HostStream Serial(nullptr, nullptr, &host::espLog);
#include "../LabEspTug/LabEspTug.ino"

static void command(const char *payload) {
  std::string input(payload);
  onCommand(const_cast<char *>(COMMANDS), reinterpret_cast<byte *>(input.data()), input.size());
}

int main() {
  const char *start = R"({"command":"START_TASK","command_id":"test-1","task_id":"LAB-test","pickup_mm":1000,"delivery_mm":1000,"pause_ms":10000})";
  command(start);
  assert(phase==Idle);
  command(R"({"command":"PROBE","task_id":"LAB-test"})");
  assert(phase==Idle);
  assert(host::espLog.find("MQTT PROBE received: LAB-test")!=std::string::npos);
  assert(host::espLog.find("READY_TO_START LAB-test")!=std::string::npos);
  command(start);
  assert(phase==Pickup);
  assert(host::espLog.find("TASK_ACCEPTED LAB-test")!=std::string::npos);
  ticksL=ticksR=TICKS_PER_LEG;
  drive();
  assert(phase==Loading);
  host::now+=9999;
  drive();
  assert(phase==Loading);
  ++host::now;
  drive();
  assert(phase==Delivery);
  ticksL=ticksR=2*TICKS_PER_LEG;
  drive();
  assert(phase==Done);
  assert(host::espLog.find("AT_STAND LAB-test")!=std::string::npos);
  command(R"({"command":"RESET","task_id":"LAB-test"})");
  command(R"({"command":"PROBE","task_id":"LAB-next"})");
  command(R"({"command":"START_TASK","command_id":"test-2","task_id":"LAB-next","pickup_mm":1000,"delivery_mm":1000,"pause_ms":10000})");
  drive();
  assert(phase==Pickup);
  command(R"({"command":"CANCEL","task_id":"LAB-next"})");
  assert(phase==Canceled && host::espToNano.sent.find("M,0,0")!=std::string::npos);
  command(R"({"command":"RESUME","task_id":"LAB-next"})");
  assert(phase==Canceled);
  puts("Lab bridge probe, launch, two legs, pause, delivery and cancellation passed.");
}
