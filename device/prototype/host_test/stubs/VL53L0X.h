#pragma once
#include "host.h"
// Returns the simulated distance; 65535 plus timeoutOccurred() models a sensor timeout.
class VL53L0X {
 public:
  void setTimeout(uint16_t) {}
  bool init() { return host::sensorInitOk; }
  void startContinuous(uint32_t = 0) {}
  uint16_t readRangeContinuousMillimeters() { return host::sensorTimeout ? 65535 : (uint16_t)host::range_mm; }
  bool timeoutOccurred() { return host::sensorTimeout; }
};
