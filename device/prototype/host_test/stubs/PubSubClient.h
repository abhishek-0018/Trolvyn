#pragma once
#include "host.h"
// Simulated MQTT client. Tests queue commands in host::inbound; publishes land in host::published.
class PubSubClient {
 public:
  typedef void (*Callback)(char *, uint8_t *, unsigned int);
  template <class C> explicit PubSubClient(C &) {}
  void setServer(const char *, int) {}
  void setCallback(Callback cb) { cb_ = cb; }
  bool setBufferSize(uint16_t n) { buf_ = n; return true; }
  void setKeepAlive(uint16_t s) { host::keepAlive = s; }
  bool connect(const char *) {
    host::espStallUntil = host::now + host::handshakeMs;  // A TLS handshake blocks the ESP loop.
    ++host::connects;
    conn_ = host::brokerUp;
    return conn_;
  }
  bool connected() { if (!host::brokerUp) conn_ = false; return conn_; }
  void disconnect() { conn_ = false; }
  bool subscribe(const char *topic, int qos) { host::subscribed = topic; host::subQos = qos; return conn_; }
  bool loop() {
    if (!connected()) return false;
    while (!host::inbound.empty()) {
      host::Msg m = host::inbound.front();
      host::inbound.pop_front();
      if (m.topic != host::subscribed || m.topic.size() + m.payload.size() + 7 > buf_) continue;
      std::vector<uint8_t> body(m.payload.begin(), m.payload.end());
      std::string topic = m.topic;
      if (cb_) cb_(&topic[0], body.data(), (unsigned int)body.size());
    }
    return true;
  }
  bool publish(const char *topic, const char *payload, bool) {
    if (!connected() || strlen(topic) + strlen(payload) + 7 > buf_) {
      host::failedPublishes.push_back({host::now, topic, payload});
      return false;
    }
    host::published.push_back({host::now, topic, payload});
    return true;
  }
  int state() { return conn_ ? 0 : -2; }

 private:
  Callback cb_ = nullptr;
  bool conn_ = false;
  size_t buf_ = 256;
};
