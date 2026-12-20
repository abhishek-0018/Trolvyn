// Shared stand-ins for the Arduino and ESP8266 cores so both sketches build and run on a PC.
// Simulated time, pins, serial wires and MQTT state live in namespace host.
#pragma once
#include <cstdarg>
#include <cctype>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <time.h>
#include <deque>
#include <string>
#include <vector>

typedef uint8_t byte;
#define LOW 0
#define HIGH 1
#define INPUT 0
#define OUTPUT 1
#define INPUT_PULLUP 2
#define FALLING 2
#define D5 14
#define D6 12
#define F(s) (s)

namespace host {
// One direction of a serial wire: bytes in flight, then the receiver's RX buffer.
struct Link {
  std::deque<char> wire, rx;
  size_t cap = 64;              // Assumed RX buffer size (Nano HardwareSerial and EspSoftwareSerial default).
  unsigned long dropped = 0;    // Bytes lost because the RX buffer was full.
  std::string sent;             // Everything ever written, for assertions.
};
struct Msg { unsigned long t; std::string topic, payload; };

inline unsigned long now = 0;
inline Link nanoToEsp, espToNano;
inline int pwm[32] = {};
inline int level[32] = {};
inline void (*isr[2])() = {nullptr, nullptr};
inline int range_mm = 500;
inline bool sensorInitOk = true, sensorTimeout = false;
inline bool wifiUp = true, brokerUp = true;
inline unsigned long handshakeMs = 0, espStallUntil = 0;
inline int connects = 0;
inline int keepAlive = 15;  // PubSubClient default, in seconds.
inline std::string subscribed;
inline int subQos = -1;
inline std::vector<Msg> published, failedPublishes;
inline std::deque<Msg> inbound;
inline std::string espLog;
}  // namespace host

inline unsigned long millis() { return host::now; }
inline void pinMode(int, int) {}
inline void digitalWrite(int pin, int value) { host::level[pin] = value; }
inline void analogWrite(int pin, int value) { host::pwm[pin] = value; }
inline int digitalPinToInterrupt(int pin) { return pin - 2; }
inline void attachInterrupt(int n, void (*f)(), int) { host::isr[n] = f; }
template <class T, class L, class H>
T constrain(T x, L lo, H hi) { return x < lo ? T(lo) : x > hi ? T(hi) : x; }

// Serial-like stream bound to two simulated wires (or to a log for the ESP debug port).
class HostStream {
 public:
  HostStream(host::Link *in, host::Link *out, std::string *log = nullptr) : in_(in), out_(out), log_(log) {}
  void begin(long) {}
  int available() { return in_ ? (int)in_->rx.size() : 0; }
  int read() {
    if (!in_ || in_->rx.empty()) return -1;
    char c = in_->rx.front();
    in_->rx.pop_front();
    return (unsigned char)c;
  }
  void write(const std::string &s) {
    if (out_) { for (char c : s) out_->wire.push_back(c); out_->sent += s; }
    if (log_) *log_ += s;
  }
  size_t print(const char *s) { write(s); return strlen(s); }
  size_t print(char c) { write(std::string(1, c)); return 1; }
  size_t print(int v) { return print((long)v); }
  size_t print(unsigned int v) { return print((unsigned long)v); }
  size_t print(long v) { char b[24]; snprintf(b, sizeof b, "%ld", v); return print(b); }
  size_t print(unsigned long v) { char b[24]; snprintf(b, sizeof b, "%lu", v); return print(b); }
  template <class T> size_t println(T v) { size_t n = print(v); return n + print("\r\n"); }
  size_t println() { return print("\r\n"); }
  size_t printf(const char *f, ...) {
    char b[256];
    va_list a;
    va_start(a, f);
    int n = vsnprintf(b, sizeof b, f, a);
    va_end(a);
    write(b);
    return n < 0 ? 0 : (size_t)n;
  }

 private:
  host::Link *in_, *out_;
  std::string *log_;
};
