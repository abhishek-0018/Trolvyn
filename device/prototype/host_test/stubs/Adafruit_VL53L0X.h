#pragma once
#include "host.h"

struct VL53L0X_RangingMeasurementData_t { int RangeStatus; int RangeMilliMeter; };
class Adafruit_VL53L0X {
 public:
  bool begin() { return host::sensorInitOk; }
  void rangingTest(VL53L0X_RangingMeasurementData_t *reading, bool) {
    reading->RangeStatus = host::sensorTimeout ? 5 : 0;
    reading->RangeMilliMeter = host::range_mm;
  }
};
