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
    if (sscanf(e.second.c_str(), "EV %*d %31s %31s", task, ev) == 2 && name == ev) return (long)e.first;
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
static Ev lastEv(const std::string &name) {  // Empty fields if never published.
  Ev found{0, "", "", "", ""};
  for (auto &e : events()) if (e.name == name) found = e;
  return found;
}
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
  check(host::keepAlive == 3, "MQTT keep-alive set to 3 s");
  long t0 = (long)host::now;
  send(startJson());
  run(3000);
  check(contains(host::espToNano.sent, "START TASK001 CMD001*"), "ESP forwarded \"START TASK001 CMD001\" to the Nano over serial");
  long ta = evTime("TASK_ACCEPTED");
  check(ta >= 0 && ta - t0 <= 200, fmt("TASK_ACCEPTED published %ld ms after the MQTT command", ta - t0));
  auto ev = events();
  std::string expected = "{\"device_id\":\"esp8266-lab01\",\"task_id\":\"TASK001\",\"event\":\"TASK_ACCEPTED\",\"front_mm\":500,\"seq\":0,\"age_ms\":";
  check(!ev.empty() && ev[0].payload.rfind(expected, 0) == 0, "TASK_ACCEPTED payload: " + (ev.empty() ? std::string("(none)") : ev[0].payload));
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
  check(!has("RESUMED") && motorsOff() && lastEv("RESUME_REJECTED_OBSTACLE").front == "80",
        "RESUME refused with RESUME_REJECTED_OBSTACLE (front_mm 80) while the object is still there");
  host::range_mm = 115;
  run(200);
  send(verbJson("RESUME"));
  run(500);
  check(!has("RESUMED") && motorsOff() && evCount("OBSTACLE_STOP") == 1 && evCount("RESUME_REJECTED_OBSTACLE") == 2 &&
        lastEv("RESUME_REJECTED_OBSTACLE").front == "115",
        "At 115 mm (between 100 and 130) RESUME is refused again (front_mm 115) and no new stop is reported");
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
  send(verbJson("RESUME"));
  send(startJson("TASK002", "CMD002"));
  run(1000);
  check(lastEv("RESUME_REJECTED_FAULT").task == "TASK001" && lastEv("REJECTED_BUSY").task == "TASK002" &&
        motorsOff() && nano_fw::phase == nano_fw::Fault,
        "After a fault, RESUME gets RESUME_REJECTED_FAULT and a new START gets REJECTED_BUSY; the tug stays stopped");
  send(verbJson("RESET"));
  run(300);
  check(lastEv("READY").task == "TASK001" && nano_fw::phase == nano_fw::Idle && motorsOff(), "RESET after the fault: READY, Nano idle, motors off");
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

// Link drops early in the pickup leg, so the link timeout fires mid-leg.
static void linkLossMidLeg() {
  boot();
  send(startJson());
  runUntil([] { return sim::ticksL >= 10; }, 5000);
  host::brokerUp = false;
  unsigned long t = host::now, ticksAt = sim::ticksL;
  runUntil([] { return nanoEvTime("LINK_STOP") >= 0; }, 4000);
  long stopAt = nanoEvTime("LINK_STOP");
  check(stopAt >= 0 && motorsOff() && nano_fw::interrupted == nano_fw::Pickup,
        fmt("Nano stopped mid-leg with LINK_STOP %ld ms after MQTT dropped", stopAt - (long)t));
  check(stopAt - (long)t <= 1200, "Stop came within 1.2 s (last PING up to 0.2 s old + 1 s timeout)");
  info(fmt("Tug drove %lu more ticks (~%lu cm at 1 tick/cm) after the link dropped, at 50 ticks/s", sim::ticksL - ticksAt, sim::ticksL - ticksAt));
  run(100);  // Let the EV line cross the serial wire to the ESP.
  check(!has("LINK_STOP"), "LINK_STOP not published while MQTT is down");
  reconnectAndFinish();
  check(has("LINK_STOP") && evTime("LINK_STOP") < evTime("RESUMED"), "LINK_STOP published after reconnecting, before RESUMED");
  for (auto &e : events())
    if (e.name == "LINK_STOP") info("Queued event as published: " + e.payload);
  check(has("AT_COLLECTION"), "AT_COLLECTION published (reached after the link recovered)");
}

// Normal speed: the leg finishes during the outage, so its arrival event is emitted while MQTT is down.
static void eventsDuringOutage() {
  boot();
  send(startJson());
  runUntil([] { return sim::ticksL >= 75; }, 5000);  // 25 ticks (~0.5 s) from the collection point.
  host::brokerUp = false;
  runUntil([] { return nanoEvTime("LINK_STOP") >= 0; }, 5000);
  check(nanoEvTime("AT_COLLECTION") >= 0, "Nano reached the collection point during the outage");
  check(nanoEvTime("LINK_STOP") >= 0 && motorsOff() && nano_fw::interrupted == nano_fw::Loading,
        "Nano then blocked with LINK_STOP during the loading pause");
  info(fmt("Link dropped at %d ticks; the 1 m leg ended %ld ms before the link timeout fired",
           75, nanoEvTime("LINK_STOP") - nanoEvTime("AT_COLLECTION")));
  reconnectAndFinish();
  check(names() == "TASK_ACCEPTED,TO_PICKUP,AT_COLLECTION,LINK_STOP,RESUMED,TO_STAND,AT_STAND",
        "Events held during the outage were published in order after reconnecting: " + names());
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
      {"unknown verb PARK", verbJson("PARK")},
  };
  for (auto &c : bad) {
    size_t sentBefore = host::espToNano.sent.size();
    send(c.json);
    run(300);
    std::string all = host::espToNano.sent.substr(sentBefore), forwarded;
    for (size_t p = 0, q; p < all.size(); p = q + 1) {  // Ignore the ESP's own PING and ACK lines.
      q = all.find('\n', p);
      if (q == std::string::npos) q = all.size();
      std::string line = all.substr(p, q - p);
      if (line.rfind("PING*", 0) && line.rfind("ACK ", 0)) forwarded += line;
    }
    check(forwarded.empty() && !has("TASK_ACCEPTED"), std::string("Rejected by the ESP: ") + c.label + (forwarded.empty() ? "" : " (forwarded: " + forwarded + ")"));
  }
  std::string t19 = "T234567890123456789", c27 = "C23456789012345678901234567";
  send(startJson(t19, c27));
  run(500);
  check(evTime("TASK_ACCEPTED", t19) >= 0, "Longest allowed ids accepted end to end (19-char task_id, 27-char command_id)");
}

static void startRefused() {
  // A START queued before MQTT connects reaches the Nano before the first PING.
  nano_fw::setup();
  esp_fw::setup();
  send(startJson());
  runUntil([] { return host::connects > 0; }, 10000);
  run(500);
  check(lastEv("REJECTED_LINK").task == "TASK001" && !has("TASK_ACCEPTED"),
        "START delivered right after connecting, before any PING: REJECTED_LINK");
  host::sensorTimeout = true;
  run(200);
  send(startJson());
  run(500);
  check(lastEv("REJECTED_SENSOR").front == "-1" && !has("TASK_ACCEPTED"), "START while the distance sensor times out: REJECTED_SENSOR, front_mm -1");
  host::sensorTimeout = false;
  host::range_mm = 120;
  run(200);
  send(startJson());
  run(500);
  check(lastEv("REJECTED_OBSTACLE").front == "120" && !has("TASK_ACCEPTED"), "START with an object at 120 mm (needs 130): REJECTED_OBSTACLE, front_mm 120");
  host::range_mm = 500;
  run(200);
  send(startJson());
  run(500);
  check(has("TASK_ACCEPTED"), "Same START accepted once the path is clear");
  info("Events published: " + names());
}

static void operatorStopResume() {
  boot();
  send(startJson());
  runUntil([] { return sim::ticksL >= 20; }, 5000);
  send(verbJson("RESUME"));
  run(200);
  check(!motorsOff() && has("RESUME_REJECTED_NOT_STOPPED"), "RESUME while driving: RESUME_REJECTED_NOT_STOPPED, tug keeps going");
  send(verbJson("RESET"));
  run(200);
  check(!motorsOff() && has("RESET_REJECTED_BUSY") && nano_fw::phase == nano_fw::Pickup, "RESET while driving: RESET_REJECTED_BUSY, tug keeps going");
  send(verbJson("STOP", "TASK999"));
  run(300);
  check(!motorsOff() && !has("OPERATOR_STOP"), "STOP for another task (TASK999) is ignored");
  send(verbJson("STOP"));
  unsigned long t = host::now;
  runUntil(motorsOff, 300);
  check(motorsOff(), fmt("STOP TASK001 stopped the motors after %lu ms", host::now - t));
  runUntil([] { return has("OPERATOR_STOP"); }, 300);
  check(has("OPERATOR_STOP"), "OPERATOR_STOP published");
  send(verbJson("RESUME", "TASK999"));
  run(200);
  check(motorsOff() && lastEv("RESUME_REJECTED_TASK").task == "TASK999", "RESUME for another task: RESUME_REJECTED_TASK, tug stays stopped");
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
  check(lastEv("REJECTED_BUSY").task == "TASK002", "START at the stand is refused with REJECTED_BUSY (tug must be put back first)");
  send(verbJson("RESET", "TASK999"));
  run(300);
  check(lastEv("RESET_REJECTED_TASK").task == "TASK999" && nano_fw::phase == nano_fw::Done, "RESET naming another task: RESET_REJECTED_TASK");
  send(verbJson("RESET", "TASK001"));
  run(300);
  check(lastEv("READY").task == "TASK001" && nano_fw::phase == nano_fw::Idle && motorsOff(), "RESET TASK001 after Done: READY, Nano idle, motors off");
  send(startJson());
  run(300);
  check(has("REJECTED_DUPLICATE") && nano_fw::phase == nano_fw::Idle && motorsOff(),
        "Repeated START after RESET is rejected without moving");
  send(startJson("TASK002", "CMD002"));
  runUntil([] { return evTime("AT_STAND", "TASK002") >= 0; }, 20000);
  check(evTime("TASK_ACCEPTED", "TASK002") >= 0 && evTime("AT_STAND", "TASK002") >= 0, "Second task runs to the stand without a power cycle");
  check(legL() >= 100 && legL() <= 101, fmt("Second task's delivery leg ticks: %ld", legL()));
  info("Events published: " + names());
}

static void probeLog() {
  boot();
  send(verbJson("PROBE", "BENCH001"));
  runUntil([] { return has("READY_TO_START"); }, 1500);
  check(contains(host::espLog, "MQTT PROBE received: BENCH001"), "ESP serial log identifies the received probe");
  check(has("READY_TO_START") && motorsOff(), "The probe checks readiness without starting the motors");
}

static void cancelTask() {
  boot();
  send(startJson());
  runUntil([] { return has("AT_COLLECTION"); }, 20000);
  send(verbJson("CANCEL"));
  runUntil([] { return has("CANCELED"); }, 1000);
  check(has("CANCELED") && motorsOff() && nano_fw::phase == nano_fw::Canceled,
        "CANCEL stops the tug and confirms cancellation");
  send(verbJson("RESUME"));
  run(11000);
  check(!has("TO_STAND") && motorsOff(), "Canceled task cannot resume or leave after loading");
  send(verbJson("RESET"));
  runUntil([] { return has("READY"); }, 1000);
  check(has("READY") && motorsOff(), "Canceled tug can be reset at the starting point");
}

static void obstacleDuringLoading() {
  boot();
  send(startJson());
  runUntil([] { return has("AT_COLLECTION"); }, 20000);
  run(4000);
  host::range_mm = 50;  // Someone loading by hand, 5 cm from the sensor.
  run(2000);
  check(!has("OBSTACLE_STOP") && nano_fw::phase == nano_fw::Loading, "Object at 50 mm during the pause does not block the stationary tug");
  host::range_mm = 500;
  runUntil([] { return has("TO_STAND"); }, 15000);
  long pause = nanoEvTime("TO_STAND") - nanoEvTime("AT_COLLECTION");
  check(has("TO_STAND") && pause >= 10000 && pause <= 10050, fmt("Tug left on time once clear: pause %ld ms", pause));
  check(names() == "TASK_ACCEPTED,TO_PICKUP,AT_COLLECTION,TO_STAND", "Events: " + names());
}

static void obstacleAtDeparture() {
  boot();
  send(startJson());
  runUntil([] { return has("AT_COLLECTION"); }, 20000);
  run(8000);
  host::range_mm = 120;  // Between the 100 mm stop and the 130 mm clearance.
  runUntil([] { return nanoEvTime("OBSTACLE_STOP") >= 0; }, 4000);
  long waited = nanoEvTime("OBSTACLE_STOP") - nanoEvTime("AT_COLLECTION");
  check(waited >= 10000 && waited <= 10050 && motorsOff() && !has("TO_STAND"),
        fmt("Object at 120 mm when the pause ends: OBSTACLE_STOP after %ld ms, tug stays put", waited));
  run(200);
  check(lastEv("OBSTACLE_STOP").front == "120", "OBSTACLE_STOP reports front_mm 120");
  host::range_mm = 500;
  run(1000);
  check(!has("TO_STAND"), "Tug does not leave on its own once clear (needs RESUME)");
  send(verbJson("RESUME"));
  runUntil([] { return nano_fw::phase != nano_fw::Blocked; }, 1000);
  unsigned long resumedAt = host::now;
  runUntil([] { return nano_fw::phase == nano_fw::Delivery; }, 1000);
  unsigned long gap = host::now - resumedAt;  // Measured on the Nano: events wait for ACKs, motion does not.
  check(nano_fw::phase == nano_fw::Delivery && gap <= 5, fmt("After RESUME it leaves straight away (%lu ms): the pause was already complete", gap));
  runUntil([] { return has("AT_STAND"); }, 10000);
  check(has("AT_STAND"), "Reaches the stand: " + names());
}

static void stopDuringLoading() {
  boot();
  send(startJson());
  runUntil([] { return has("AT_COLLECTION"); }, 20000);
  run(3000);
  send(verbJson("STOP"));
  runUntil([] { return nanoEvTime("OPERATOR_STOP") >= 0; }, 500);
  long waitedBefore = nanoEvTime("OPERATOR_STOP") - nanoEvTime("AT_COLLECTION");
  check(nano_fw::phase == nano_fw::Blocked, fmt("Operator STOP during the pause blocks the tug after %ld ms of waiting", waitedBefore));
  run(5000);
  send(verbJson("RESUME"));
  runUntil([] { return nanoEvTime("TO_STAND") >= 0; }, 15000);
  long afterResume = nanoEvTime("TO_STAND") - nanoEvTime("RESUMED");
  check(afterResume >= 10000 - waitedBefore - 5 && afterResume <= 10000 - waitedBefore + 50,
        fmt("After RESUME the pause continues: left %ld ms later (10000 - %ld already waited)", afterResume, waitedBefore));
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
  runUntil([] { return sim::ticksL >= 80; }, 5000);  // About 0.4 s before AT_COLLECTION.
  sim::espStallUntil = host::now + n;
  unsigned long stallEnd = sim::espStallUntil;
  run(n + 3000);
  bool nanoLink = nanoEvTime("LINK_STOP") >= 0;
  info(fmt("ESP loop blocked for %lu ms; serial bytes dropped by the 64-byte buffer: %lu", n, host::nanoToEsp.dropped));
  if (n >= 1000) check(nanoLink && motorsOff(), "Nano stopped (LINK_STOP) because pings paused for over 1 s");
  else check(!nanoLink, "Nano kept going (ping gap under 1 s)");
  std::string emitted;
  for (auto &e : sim::nanoEvents) {
    char task[32], ev[32];
    if (sscanf(e.second.c_str(), "EV %*d %31s %31s", task, ev) == 2 && !contains("," + emitted + ",", std::string(",") + ev + ","))
      emitted += (emitted.empty() ? "" : ",") + std::string(ev);
  }
  check(names() == emitted, "Every event the Nano emitted was published once, in order: " + names());
  info(fmt("AT_COLLECTION emitted by the Nano at %ld ms, published %ld ms after the stall ended",
           nanoEvTime("AT_COLLECTION"), evTime("AT_COLLECTION") - (long)stallEnd));
}

static std::string withChecksum(const std::string &body) {
  unsigned sum = 0;
  for (char c : body) sum ^= (unsigned char)c;
  return body + fmt("*%02X", sum);
}

// Lines garbled on the serial wire must be ignored in both directions.
static void corruptLines() {
  boot();
  for (const char *line : {"EV 50 TASK001 AT_STAND 500*00\r\n", "EV 51 TASK001 AT_STAND 500\r\n", "EV 52 TASK001 AT_STAND 500*4\r\n"})
    for (const char *p = line; *p; ++p) host::nanoToEsp.wire.push_back(*p);
  run(300);
  check(!has("AT_STAND") && !contains(host::espToNano.sent, "ACK 5"), "ESP ignores and does not ACK Nano lines with a wrong, missing or short checksum");
  for (std::string line : {std::string("START TASK009 C9*00\n"), std::string("START TASK009 C9\n")})
    for (char c : line) host::espToNano.wire.push_back(c);
  run(300);
  check(!has("TASK_ACCEPTED") && nano_fw::phase == nano_fw::Idle, "Nano ignores START with a wrong or missing checksum");
  for (char c : withChecksum("START TASK009 C9") + "\n") host::espToNano.wire.push_back(c);
  run(300);
  check(evTime("TASK_ACCEPTED", "TASK009") >= 0, "Nano accepts the same START with a correct checksum");
}

struct Scenario { const char *name, *desc; std::function<void()> fn; };
static const std::vector<Scenario> scenarios = {
    {"bench_motors_off", "MQTT START -> ESP -> Nano -> TASK_ACCEPTED, motor power off", benchMotorsOff},
    {"bench_hand_spin", "Motor power off, wheels turned by hand: full event sequence", benchHandSpin},
    {"floor_route", "Full route with the left wheel 10% faster", floorRoute},
    {"obstacle_stop_resume", "Obstacle on the delivery leg, hysteresis, resume", obstacleStopResume},
    {"encoder_fault", "Left encoder freezes mid-leg", encoderFault},
    {"link_loss_mid_leg", "MQTT drops early in a leg, then recovers", linkLossMidLeg},
    {"events_during_outage", "Leg ends while MQTT is down, then recovers", eventsDuringOutage},
    {"command_validation", "Malformed and out-of-range commands are rejected", commandValidation},
    {"start_refused", "START refused by the Nano (sensor timeout, object too close)", startRefused},
    {"operator_stop_resume", "Operator STOP and RESUME", operatorStopResume},
    {"second_task_after_done", "RESET after the first task, then a second task", secondTaskAfterDone},
    {"cancel_task", "Cancel during loading and refuse to resume", cancelTask},
    {"probe_log", "Log the MQTT probe and return readiness with motors off", probeLog},
    {"obstacle_during_loading", "Object near the sensor during the 10 s loading pause", obstacleDuringLoading},
    {"obstacle_at_departure", "Object in the way when the loading pause ends", obstacleAtDeparture},
    {"stop_during_loading", "Operator STOP and RESUME during the loading pause", stopDuringLoading},
    {"sensor_fault_driving", "Distance sensor times out while driving", sensorFaultDriving},
    {"esp_stall_600", "ESP loop blocked 0.6 s (e.g. TLS or Wi-Fi) while driving", [] { espStall(600); }},
    {"esp_stall_1500", "ESP loop blocked 1.5 s while driving", [] { espStall(1500); }},
    {"esp_stall_2600", "ESP loop blocked 2.6 s while driving", [] { espStall(2600); }},
    {"corrupt_lines", "Serial lines with bad checksums are ignored both ways", corruptLines},
};

// Every scenario: published event seq numbers must run 0, 1, 2... with no gaps or repeats.
static void checkSequence() {
  auto ev = events();
  if (ev.empty()) return;
  bool ok = true;
  std::string seqs;
  for (size_t i = 0; i < ev.size(); ++i) {
    std::string s = field(ev[i].payload, "seq");
    seqs += (i ? "," : "") + s;
    ok &= s == std::to_string(i);
  }
  check(ok, "Event seq numbers have no gaps or repeats: " + seqs);
}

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
      checkSequence();
      printf("   %d passed, %d failed\n", g_pass, g_fail);
      return g_fail ? 1 : 0;
    }
  fprintf(stderr, "unknown scenario: %s\n", argv[1]);
  return 2;
}
