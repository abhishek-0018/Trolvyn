#pragma once
#include "host.h"
struct TwoWire { void begin() {} void begin(int, int) {} };
inline TwoWire Wire;
