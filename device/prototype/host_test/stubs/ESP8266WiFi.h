#pragma once
#include "host.h"
#define WIFI_STA 1
#define WL_CONNECTED 3
#define WL_DISCONNECTED 6
struct ESP8266WiFiClass {
  void mode(int) {}
  void setAutoReconnect(bool) {}
  void begin(const char *, const char *) {}
  int status() { return host::wifiUp ? WL_CONNECTED : WL_DISCONNECTED; }
};
inline ESP8266WiFiClass WiFi;
inline void configTime(int, int, const char *, const char *) {}
