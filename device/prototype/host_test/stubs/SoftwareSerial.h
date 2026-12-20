#pragma once
#include "host.h"
// The ESP8266 side of the ESP8266 <-> Nano serial link.
class SoftwareSerial : public HostStream {
 public:
  SoftwareSerial(int, int) : HostStream(&host::nanoToEsp, &host::espToNano) {}
};
