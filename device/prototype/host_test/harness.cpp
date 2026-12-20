// Host-side test harness for the physical-tug firmware.
// Compiles EspTug.ino and NanoTug.ino unchanged, wires them together over simulated 9600-baud
// serial, and drives scripted scenarios with simulated MQTT, motors, encoders and distance sensor.
// Run one scenario per process: harness <name>; harness --list prints the names.
#include "host.h"
#include <ArduinoJson.h>
#include <ESP8266WiFi.h>
#include <PubSubClient.h>
#include <SoftwareSerial.h>
#include <VL53L0X.h>
#include <WiFiClientSecureBearSSL.h>
#include <Wire.h>
#include <util/atomic.h>
#include <algorithm>
#include <functional>

namespace nano_fw {
HostStream Serial(&host::espToNano, &host::nanoToEsp);
#include "../NanoTug/NanoTug.ino"
}  // namespace nano_fw

namespace esp_fw {
HostStream Serial(nullptr, nullptr, &host::espLog);
#include "../EspTug/EspTug.ino"
}  // namespace esp_fw

// ---------- simulated hardware ----------
namespace sim {
bool motorPower = true;          // Motor battery switch.
double scaleL = 1, scaleR = 1;   // Relative wheel speed.
double handRate = 0;             // Ticks per second from turning the wheels by hand.
bool frozenL = false;            // Left encoder stops producing pulses.
double accL = 0, accR = 0;
unsigned long ticksL = 0, ticksR = 0;
unsigned long espStallUntil = 0; // Extra ESP loop blocking (TLS, Wi-Fi), set by scenarios.
std::vector<std::pair<unsigned long, std::string>> nanoEvents;
size_t scanned = 0;
std::string partial;
constexpr int STALL_PWM = 40;                  // Assumed: below this PWM the wheels do not turn.
constexpr double TICKS_PER_PWM_SECOND = 0.5;   // Assumed: PWM 100 -> 50 ticks/s (1 m in ~2 s).
}  // namespace sim

static void moveByte(host::Link &l) {  // 9600 baud is ~1 byte per ms.
  if (l.wire.empty()) return;
  char c = l.wire.front();
  l.wire.pop_front();
  if (l.rx.size() < l.cap) l.rx.push_back(c);
  else ++l.dropped;
}

static double motorRate(int en, int in1, int in2, double scale) {
  double r = sim::handRate;
  if (sim::motorPower && host::level[in1] == HIGH && host::level[in2] == LOW && host::pwm[en] >= sim::STALL_PWM)
    r += host::pwm[en] * sim::TICKS_PER_PWM_SECOND * scale;
  return r;
}

static void spin(double &acc, double rate, bool frozen, int irq, unsigned long &count) {
  acc += rate / 1000.0;
  while (acc >= 1) {
    acc -= 1;
    if (!frozen && host::isr[irq]) { host::isr[irq](); ++count; }
  }
}

static void step() {
  ++host::now;
  moveByte(host::nanoToEsp);
  moveByte(host::espToNano);
  spin(sim::accL, motorRate(nano_fw::EN_L, nano_fw::L1, nano_fw::L2, sim::scaleL), sim::frozenL, 0, sim::ticksL);
  spin(sim::accR, motorRate(nano_fw::EN_R, nano_fw::R1, nano_fw::R2, sim::scaleR), false, 1, sim::ticksR);
  if (host::now >= host::espStallUntil && host::now >= sim::espStallUntil) esp_fw::loop();
  nano_fw::loop();
  // Record when the Nano itself writes each EV line (before any serial or MQTT delay).
  const std::string &out = host::nanoToEsp.sent;
  while (sim::scanned < out.size()) {
    char c = out[sim::scanned++];
    if (c == '\n') {
      if (sim::partial.rfind("EV ", 0) == 0) sim::nanoEvents.push_back({host::now, sim::partial});
      sim::partial.clear();
    } else if (c != '\r') {
      sim::partial += c;
    }
  }
}

// Time the Nano emitted an event (name is the third word of "EV task NAME front"), or -1.
static long nanoEvTime(const std::string &name) {
  for (auto &e : sim::nanoEvents) {
    char task[32], ev[32];
    if (sscanf(e.second.c_str(), "EV %31s %31s", task, ev) == 2 && name == ev) return (long)e.first;
  }
  return -1;
}

static void run(unsigned long ms) { for (unsigned long i = 0; i < ms; ++i) step(); }
template <class P> static bool runUntil(P done, unsigned long maxMs) {
  for (unsigned long i = 0; i < maxMs && !done(); ++i) step();
  return done();
}

// ---------- observation helpers ----------
static std::string fmt(const char *f, ...) {
  char b[512];
  va_list a;
  va_start(a, f);
  vsnprintf(b, sizeof b, f, a);
  va_end(a);
  return b;
}
static bool contains(const std::string &s, const std::string &part) { return s.find(part) != std::string::npos; }
static std::string field(const std::string &j, const char *key) {
  std::string k = std::string("\"") + key + "\":";
  size_t p = j.find(k);
  if (p == std::string::npos) return "";
  p += k.size();
  if (j[p] == '"') return j.substr(p + 1, j.find('"', p + 1) - p - 1);
  return j.substr(p, j.find_first_of(",}", p) - p);
}
struct Ev { unsigned long t; std::string name, task, front, payload; };
static std::vector<Ev> events() {
  std::vector<Ev> v;
  for (auto &m : host::published)
    if (m.topic == esp_fw::EVENTS)
      v.push_back({m.t, field(m.payload, "event"), field(m.payload, "task_id"), field(m.payload, "front_mm"), m.payload});
  return v;
}
static long evTime(const std::string &name, const std::string &task = "") {
  for (auto &e : events()) if (e.name == name && (task.empty() || e.task == task)) return (long)e.t;
  return -1;
}
static int evCount(const std::string &name) {
  int n = 0;
  for (auto &e : events()) n += e.name == name;
  return n;
}
static bool has(const std::string &name) { return evTime(name) >= 0; }
static std::string names() {
  std::string s;
  for (auto &e : events()) s += (s.empty() ? "" : ",") + e.name;
  return s.empty() ? "(none)" : s;
}
static bool motorsOff() { return host::pwm[nano_fw::EN_L] == 0 && host::pwm[nano_fw::EN_R] == 0; }
static long legL() { return (long)(nano_fw::leftTicks - nano_fw::baseL); }
static long legR() { return (long)(nano_fw::rightTicks - nano_fw::baseR); }

static void send(const std::string &json) { host::inbound.push_back({host::now, esp_fw::COMMANDS, json}); }
static std::string startJson(const std::string &task = "TASK001", const std::string &cmd = "CMD001") {
  return "{\"command\":\"START_TASK\",\"task_id\":\"" + task + "\",\"command_id\":\"" + cmd +
         "\",\"pickup_mm\":1000,\"delivery_mm\":1000,\"pause_ms\":10000}";
}
static std::string verbJson(const std::string &verb, const std::string &task = "TASK001") {
  return "{\"command\":\"" + verb + "\",\"task_id\":\"" + task + "\"}";
}
// The ESP makes its first MQTT attempt once millis() reaches 3000; wait for it, then for PINGs.
static void boot() {
  nano_fw::setup();
  esp_fw::setup();
  runUntil([] { return host::connects > 0 && host::subQos >= 0; }, 10000);
  run(1000);
}

static int g_pass = 0, g_fail = 0;
static void check(bool ok, const std::string &what) {
  printf("  %s  %s\n", ok ? "PASS" : "FAIL", what.c_str());
  (ok ? g_pass : g_fail)++;
}
static void info(const std::string &s) { printf("  INFO     %s\n", s.c_str()); }
static void finding(const std::string &s) { printf("  FINDING  %s\n", s.c_str()); }

// ---------- scenarios ----------
static void benchMotorsOff() {
  sim::motorPower = false;
  boot();
  check(host::subscribed == esp_fw::COMMANDS && host::subQos == 1, "ESP subscribed to lab/esp8266-lab01/commands at QoS 1");
  long t0 = (long)host::now;
  send(startJson());
  run(3000);
  check(contains(host::espToNano.sent, "START TASK001 CMD001\n"), "ESP forwarded \"START TASK001 CMD001\" to the Nano over serial");
  long ta = evTime("TASK_ACCEPTED");
  check(ta >= 0 && ta - t0 <= 200, fmt("TASK_ACCEPTED published %ld ms after the MQTT command", ta - t0));
  auto ev = events();
  std::string expected = "{\"device_id\":\"esp8266-lab01\",\"task_id\":\"TASK001\",\"event\":\"TASK_ACCEPTED\",\"front_mm\":500}";
  check(!ev.empty() && ev[0].payload == expected, "TASK_ACCEPTED payload: " + (ev.empty() ? std::string("(none)") : ev[0].payload));
  check(names() == "TASK_ACCEPTED,TO_PICKUP,ENCODER_FAULT", "Event order: " + names());
  long tf = evTime("ENCODER_FAULT");
  check(tf >= 0 && tf - ta >= 850 && tf - ta <= 1000,
        fmt("ENCODER_FAULT published %ld ms after TASK_ACCEPTED (wheels not turning)", tf - ta));
  check(motorsOff() && nano_fw::phase == nano_fw::Fault, "Motor PWM is 0 and the Nano is in Fault");
  int sensors = 0;
  std::string first;
  for (auto &m : host::published)
    if (m.topic == esp_fw::SENSORS) {
      if (first.empty()) first = m.payload;
      sensors += m.t + 2000 >= host::now;
    }
  check(sensors >= 3 && sensors <= 5, fmt("%d raw sensor messages in the last 2 s (expect ~4 at 500 ms)", sensors));
  check(first.rfind("{\"device_id\":\"esp8266-lab01\",\"front_mm\":500,\"left_ticks\":", 0) == 0, "Sensor payload: " + first);
  finding("With motor power off and wheels still, the Nano reports ENCODER_FAULT ~0.9 s after START. Expected on the bench; spin the wheels by hand to see the full sequence.");
}

static void benchHandSpin() {
  sim::motorPower = false;
  sim::handRate = 40;
  boot();
  send(startJson());
  runUntil([] { return has("AT_STAND"); }, 30000);
  check(names() == "TASK_ACCEPTED,TO_PICKUP,AT_COLLECTION,TO_STAND,AT_STAND", "Event order: " + names());
  long pause = nanoEvTime("TO_STAND") - nanoEvTime("AT_COLLECTION");
  check(pause >= 10000 && pause <= 10100, fmt("Pause at collection, timed on the Nano: %ld ms", pause));
}

static void floorRoute() {
  sim::scaleL = 1.10;  // Left wheel 10% faster than right.
  boot();
  long t0 = (long)host::now;
  send(startJson());
  long maxDiff = 0, pickL = -1, pickR = -1;
  for (int i = 0; i < 30000 && !has("AT_STAND"); ++i) {
    step();
    if (nano_fw::phase == nano_fw::Pickup || nano_fw::phase == nano_fw::Delivery)
      maxDiff = std::max(maxDiff, labs(legL() - legR()));
    if (nano_fw::phase == nano_fw::Loading && pickL < 0) { pickL = legL(); pickR = legR(); }
  }
  check(names() == "TASK_ACCEPTED,TO_PICKUP,AT_COLLECTION,TO_STAND,AT_STAND", "Event order: " + names());
  long pause = nanoEvTime("TO_STAND") - nanoEvTime("AT_COLLECTION");
  check(pause >= 10000 && pause <= 10100, fmt("Pause at collection, timed on the Nano: %ld ms", pause));
  check(pickL >= 100 && pickL <= 101 && pickR >= 100 && pickR <= 101, fmt("Pickup leg ticks L=%ld R=%ld (target 100)", pickL, pickR));
  check(legL() >= 100 && legL() <= 101 && legR() >= 100 && legR() <= 101, fmt("Delivery leg ticks L=%ld R=%ld (target 100)", legL(), legR()));
  check(maxDiff <= 5, fmt("Largest left/right tick difference while driving: %ld", maxDiff));
  check(motorsOff() && nano_fw::phase == nano_fw::Done, "Motors off and Nano in Done at the stand");
  info(fmt("Pickup leg %ld ms, delivery leg %ld ms, whole task %ld ms (simulated speeds)",
           evTime("AT_COLLECTION") - evTime("TO_PICKUP"), evTime("AT_STAND") - evTime("TO_STAND"), evTime("AT_STAND") - t0));
}

static void obstacleStopResume() {
  boot();
  send(startJson());
  runUntil([] { return has("TO_STAND"); }, 20000);
  run(1000);
  long before = legL();
  host::range_mm = 80;
  unsigned long t = host::now;
  runUntil(motorsOff, 500);
  check(motorsOff() && host::now - t <= 45, fmt("Motors stopped %lu ms after an object appeared at 80 mm", host::now - t));
  runUntil([] { return has("OBSTACLE_STOP"); }, 300);
  auto ev = events();
  check(has("OBSTACLE_STOP") && ev.back().front == "80", "OBSTACLE_STOP published with front_mm 80");
  send(verbJson("RESUME"));
  run(500);
  check(!has("RESUMED") && motorsOff(), "RESUME ignored while the object is still at 80 mm");
  host::range_mm = 115;
  run(200);
  send(verbJson("RESUME"));
  run(500);
  check(!has("RESUMED") && motorsOff() && evCount("OBSTACLE_STOP") == 1, "At 115 mm (between 100 and 130) RESUME is ignored and no new stop is reported");
  host::range_mm = 500;
  run(100);
  send(verbJson("RESUME"));
  runUntil([] { return has("RESUMED"); }, 300);
  check(has("RESUMED"), "RESUME accepted once the path is clear (500 mm)");
  runUntil([] { return has("AT_STAND"); }, 10000);
  check(has("AT_STAND") && legL() >= 100 && legL() <= 101, fmt("Reached stand; delivery leg ticks %ld (%ld before the stop), so the leg was not restarted", legL(), before));
  check(evCount("OBSTACLE_STOP") == 1, fmt("Exactly one OBSTACLE_STOP event (got %d)", evCount("OBSTACLE_STOP")));
}

static void encoderFault() {
  boot();
  send(startJson());
  runUntil([] { return sim::ticksL >= 30; }, 5000);
  sim::frozenL = true;
  unsigned long t = host::now, rightAt = sim::ticksR;
  runUntil([] { return has("ENCODER_FAULT"); }, 2000);
  long dt = evTime("ENCODER_FAULT") - (long)t;
  check(has("ENCODER_FAULT") && dt >= 880 && dt <= 1000, fmt("ENCODER_FAULT published %ld ms after the left encoder froze", dt));
  check(motorsOff() && nano_fw::phase == nano_fw::Fault, "Motors off and Nano in Fault");
  info(fmt("Right wheel moved %lu more ticks (~%lu cm) before the stop", sim::ticksR - rightAt, sim::ticksR - rightAt));
  size_t n = events().size();
  send(verbJson("RESUME"));
  send(startJson("TASK002", "CMD002"));
  run(1000);
  check(events().size() == n && motorsOff(), "RESUME and a new START are ignored after a fault (tug stays stopped)");
}

static void reconnectAndFinish() {
  host::brokerUp = true;
  run(4000);
  check(host::connects >= 2 && host::subscribed == esp_fw::COMMANDS, fmt("ESP reconnected and resubscribed (%d connects)", host::connects));
  send(verbJson("RESUME"));
  runUntil([] { return has("RESUMED"); }, 500);
  check(has("RESUMED"), "RESUME after reconnecting is accepted");
  runUntil([] { return has("AT_STAND"); }, 30000);
  check(has("AT_STAND"), "Task reaches the stand after the link recovers: " + names());
}

// Slow wheels (4 s per leg) so the link timeout happens mid-leg.
static void linkLossMidLeg() {
  sim::scaleL = sim::scaleR = 0.5;
  boot();
  send(startJson());
  runUntil([] { return sim::ticksL >= 10; }, 5000);
  host::brokerUp = false;
  unsigned long t = host::now, ticksAt = sim::ticksL;
  runUntil([] { return nanoEvTime("LINK_STOP") >= 0; }, 4000);
  long stopAt = nanoEvTime("LINK_STOP");
  check(stopAt >= 0 && motorsOff() && nano_fw::interrupted == nano_fw::Pickup,
        fmt("Nano stopped mid-leg with LINK_STOP %ld ms after MQTT dropped", stopAt - (long)t));
  check(stopAt - (long)t <= 3000, "Stop came within 3 s (last PING up to 0.5 s old + 2.5 s timeout)");
  info(fmt("Tug drove %lu more ticks (~%lu cm at 1 tick/cm) after the link dropped, at 25 ticks/s", sim::ticksL - ticksAt, sim::ticksL - ticksAt));
  run(100);  // Let the EV line cross the serial wire to the ESP.
  bool tried = false;
  for (auto &m : host::failedPublishes) tried |= contains(m.payload, "LINK_STOP");
  if (!has("LINK_STOP") && tried)
    finding("LINK_STOP could not be published while MQTT was down and is not resent after reconnecting. The dashboard never learns why the tug stopped.");
  reconnectAndFinish();
  check(has("AT_COLLECTION"), "AT_COLLECTION published (reached after the link recovered)");
}

// Normal speed: the leg finishes during the outage, so its arrival event is emitted while MQTT is down.
static void eventsDuringOutage() {
  boot();
  send(startJson());
  runUntil([] { return sim::ticksL >= 30; }, 5000);
  host::brokerUp = false;
  runUntil([] { return nanoEvTime("LINK_STOP") >= 0; }, 5000);
  check(nanoEvTime("AT_COLLECTION") >= 0, "Nano reached the collection point during the outage");
  check(nanoEvTime("LINK_STOP") >= 0 && motorsOff() && nano_fw::interrupted == nano_fw::Loading,
        "Nano then blocked with LINK_STOP during the loading pause");
  info(fmt("Link dropped at %d ticks; the 1 m leg ended %ld ms before the link timeout fired",
           30, nanoEvTime("LINK_STOP") - nanoEvTime("AT_COLLECTION")));
  reconnectAndFinish();
  if (!has("AT_COLLECTION"))
    finding("AT_COLLECTION happened while MQTT was down and was never published: the ESP drops events it cannot send. The dashboard would miss the arrival at collection.");
}

static void commandValidation() {
  boot();
  struct Case { const char *label; std::string json; };
  std::string t20 = "T2345678901234567890", c28 = "C234567890123456789012345678";
  std::vector<Case> bad = {
      {"truncated JSON", "{\"command\":\"START_TASK\",\"task_id\":\"TASK001\""},
      {"not JSON", "START TASK001"},
      {"verb START instead of START_TASK", "{\"command\":\"START\",\"task_id\":\"TASK001\",\"command_id\":\"C1\",\"pickup_mm\":1000,\"delivery_mm\":1000,\"pause_ms\":10000}"},
      {"pickup_mm 999", "{\"command\":\"START_TASK\",\"task_id\":\"TASK001\",\"command_id\":\"C1\",\"pickup_mm\":999,\"delivery_mm\":1000,\"pause_ms\":10000}"},
      {"pause_ms missing", "{\"command\":\"START_TASK\",\"task_id\":\"TASK001\",\"command_id\":\"C1\",\"pickup_mm\":1000,\"delivery_mm\":1000}"},
      {"command_id missing", "{\"command\":\"START_TASK\",\"task_id\":\"TASK001\",\"pickup_mm\":1000,\"delivery_mm\":1000,\"pause_ms\":10000}"},
      {"pickup_mm as a string", "{\"command\":\"START_TASK\",\"task_id\":\"TASK001\",\"command_id\":\"C1\",\"pickup_mm\":\"1000\",\"delivery_mm\":1000,\"pause_ms\":10000}"},
      {"pickup_mm as 1000.0", "{\"command\":\"START_TASK\",\"task_id\":\"TASK001\",\"command_id\":\"C1\",\"pickup_mm\":1000.0,\"delivery_mm\":1000,\"pause_ms\":10000}"},
      {"task_id with a space", startJson("TASK 1")},
      {"task_id with ';'", startJson("TASK001;STOP")},
      {"empty task_id", startJson("")},
      {"task_id 20 chars", startJson(t20)},
      {"command_id 28 chars", startJson("TASK001", c28)},
      {"STOP with a space in task_id", verbJson("STOP", "TASK 1")},
      {"unknown verb CANCEL", verbJson("CANCEL")},
  };
  for (auto &c : bad) {
    size_t sentBefore = host::espToNano.sent.size();
    send(c.json);
    run(300);
    std::string forwarded = host::espToNano.sent.substr(sentBefore);
    std::string extra;
    for (size_t p = 0; (p = forwarded.find("PING\n", p)) != std::string::npos;) forwarded.erase(p, 5);
    check(forwarded.empty() && !has("TASK_ACCEPTED"), std::string("Rejected by the ESP: ") + c.label + (forwarded.empty() ? "" : " (forwarded: " + forwarded + ")"));
  }
  std::string t19 = "T234567890123456789", c27 = "C23456789012345678901234567";
  send(startJson(t19, c27));
  run(500);
  check(evTime("TASK_ACCEPTED", t19) >= 0, "Longest allowed ids accepted end to end (19-char task_id, 27-char command_id)");
}

static void startRefused() {
  host::sensorTimeout = true;
  boot();
  send(startJson());
  run(1000);
  check(contains(host::espToNano.sent, "START TASK001") && !has("TASK_ACCEPTED"), "START refused by the Nano while the distance sensor times out");
  host::sensorTimeout = false;
  host::range_mm = 120;
  run(200);
  send(startJson());
  run(1000);
  check(!has("TASK_ACCEPTED"), "START refused by the Nano with an object at 120 mm (needs 130 mm)");
  finding("When the Nano refuses START it sends nothing back, so the operator only sees a missing TASK_ACCEPTED.");
  host::range_mm = 500;
  run(200);
  send(startJson());
  run(500);
  check(has("TASK_ACCEPTED"), "Same START accepted once the path is clear");
}

static void operatorStopResume() {
  boot();
  send(startJson());
  runUntil([] { return sim::ticksL >= 30; }, 5000);
  send(verbJson("STOP", "TASK999"));
  run(300);
  check(!motorsOff() && !has("OPERATOR_STOP"), "STOP for another task (TASK999) is ignored");
  send(verbJson("STOP"));
  unsigned long t = host::now;
  runUntil(motorsOff, 300);
  check(motorsOff(), fmt("STOP TASK001 stopped the motors after %lu ms", host::now - t));
  runUntil([] { return has("OPERATOR_STOP"); }, 300);
  check(has("OPERATOR_STOP"), "OPERATOR_STOP published");
  send(verbJson("RESUME"));
  runUntil([] { return has("RESUMED"); }, 300);
  check(has("RESUMED"), "RESUME accepted");
  runUntil([] { return has("AT_STAND"); }, 20000);
  check(has("AT_STAND"), "Task completes: " + names());
}

static void secondTaskAfterDone() {
  boot();
  send(startJson());
  runUntil([] { return has("AT_STAND"); }, 20000);
  send(startJson("TASK002", "CMD002"));
  run(1000);
  check(contains(host::espToNano.sent, "START TASK002"), "ESP forwarded START TASK002");
  check(motorsOff() && nano_fw::phase == nano_fw::Done, "Nano stays in Done with motors off");
  if (evTime("TASK_ACCEPTED", "TASK002") < 0)
    finding("A second START after AT_STAND is refused silently; the Nano needs a reset before every task.");
}

static void obstacleDuringLoading() {
  boot();
  send(startJson());
  runUntil([] { return has("AT_COLLECTION"); }, 20000);
  long at = evTime("AT_COLLECTION");
  run(4000);
  host::range_mm = 50;
  runUntil([] { return has("OBSTACLE_STOP"); }, 300);
  check(has("OBSTACLE_STOP") && motorsOff(), "Object at 50 mm during the loading pause blocks the tug");
  host::range_mm = 500;
  run(2000);
  send(verbJson("RESUME"));
  runUntil([] { return has("RESUMED"); }, 300);
  runUntil([] { return has("TO_STAND"); }, 15000);
  long afterResume = evTime("TO_STAND") - evTime("RESUMED");
  check(has("TO_STAND"), "Tug leaves for the stand after RESUME");
  info(fmt("TO_STAND came %ld ms after RESUMED; total time at collection %ld ms", afterResume, evTime("TO_STAND") - at));
  if (afterResume >= 9900)
    finding("An obstacle during the loading pause restarts the full 10 s pause after RESUME. Someone loading by hand within 10 cm of the sensor will block the tug.");
}

static void sensorFaultDriving() {
  boot();
  send(startJson());
  runUntil([] { return has("TO_STAND"); }, 20000);
  run(800);
  host::sensorTimeout = true;
  runUntil([] { return has("SENSOR_STOP"); }, 300);
  auto ev = events();
  check(has("SENSOR_STOP") && motorsOff() && ev.back().front == "-1", "Sensor timeout while driving: SENSOR_STOP with front_mm -1, motors off");
  host::sensorTimeout = false;
  run(200);
  send(verbJson("RESUME"));
  runUntil([] { return has("AT_STAND"); }, 10000);
  check(has("RESUMED") && has("AT_STAND"), "RESUME after the sensor recovers completes the task");
}

static void espStall(unsigned long n) {
  boot();
  send(startJson());
  runUntil([] { return sim::ticksL >= 40; }, 5000);  // About 1.2 s before AT_COLLECTION.
  sim::espStallUntil = host::now + n;
  run(n + 3000);
  bool nanoAt = contains(host::nanoToEsp.sent, "EV TASK001 AT_COLLECTION");
  bool nanoLink = contains(host::nanoToEsp.sent, "EV TASK001 LINK_STOP");
  info(fmt("ESP loop blocked for %lu ms while driving; serial bytes dropped by the 64-byte buffer: %lu", n, host::nanoToEsp.dropped));
  if (n >= 2500) check(nanoLink && motorsOff(), "Nano stopped (LINK_STOP) because pings paused for over 2.5 s");
  else check(!nanoLink, "Nano kept going (ping gap under 2.5 s)");
  info("Events published: " + names());
  if (nanoAt && !has("AT_COLLECTION"))
    finding(fmt("AT_COLLECTION was sent by the Nano during the %lu ms stall but lost in the full serial buffer, so it was never published.", n));
  if (nanoLink && !has("LINK_STOP"))
    finding("LINK_STOP was sent by the Nano but lost in the full serial buffer.");
}

struct Scenario { const char *name, *desc; std::function<void()> fn; };
static const std::vector<Scenario> scenarios = {
    {"bench_motors_off", "MQTT START -> ESP -> Nano -> TASK_ACCEPTED, motor power off", benchMotorsOff},
    {"bench_hand_spin", "Motor power off, wheels turned by hand: full event sequence", benchHandSpin},
    {"floor_route", "Full route with the left wheel 10% faster", floorRoute},
    {"obstacle_stop_resume", "Obstacle on the delivery leg, hysteresis, resume", obstacleStopResume},
    {"encoder_fault", "Left encoder freezes mid-leg", encoderFault},
    {"link_loss_mid_leg", "MQTT drops mid-leg (slow wheels), then recovers", linkLossMidLeg},
    {"events_during_outage", "Leg ends while MQTT is down, then recovers", eventsDuringOutage},
    {"command_validation", "Malformed and out-of-range commands are rejected", commandValidation},
    {"start_refused", "START refused by the Nano (sensor timeout, object too close)", startRefused},
    {"operator_stop_resume", "Operator STOP and RESUME", operatorStopResume},
    {"second_task_after_done", "New START after the first task finished", secondTaskAfterDone},
    {"obstacle_during_loading", "Obstacle during the 10 s loading pause", obstacleDuringLoading},
    {"sensor_fault_driving", "Distance sensor times out while driving", sensorFaultDriving},
    {"esp_stall_1000", "ESP loop blocked 1.0 s (e.g. TLS or Wi-Fi) while driving", [] { espStall(1000); }},
    {"esp_stall_1800", "ESP loop blocked 1.8 s while driving", [] { espStall(1800); }},
    {"esp_stall_2600", "ESP loop blocked 2.6 s while driving", [] { espStall(2600); }},
};

int main(int argc, char **argv) {
  setvbuf(stdout, nullptr, _IONBF, 0);
  if (argc < 2 || !strcmp(argv[1], "--list")) {
    for (auto &s : scenarios) puts(s.name);
    return 0;
  }
  for (auto &s : scenarios)
    if (s.name == std::string(argv[1])) {
      printf("== %s: %s\n", s.name, s.desc);
      s.fn();
      printf("   %d passed, %d failed\n", g_pass, g_fail);
      return g_fail ? 1 : 0;
    }
  fprintf(stderr, "unknown scenario: %s\n", argv[1]);
  return 2;
}
