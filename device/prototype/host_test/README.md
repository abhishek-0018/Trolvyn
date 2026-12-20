# Firmware tests without hardware

`harness.cpp` compiles `EspTug.ino` and `NanoTug.ino` unchanged on a PC. It connects them through simulated 9600-baud serial, then runs scripted scenarios with simulated MQTT, motors, encoders and the distance sensor. Each scenario runs in its own process.

```powershell
powershell -ExecutionPolicy Bypass -File device\prototype\host_test\run_tests.ps1
powershell -ExecutionPolicy Bypass -File device\prototype\host_test\run_tests.ps1 obstacle_stop_resume
```

It needs `g++` with C++17 (MSYS2 UCRT64 works). The output lines are PASS/FAIL checks, INFO measurements and FINDINGs, which are behaviours worth deciding on.

## What this does not prove

- Wiring, 5 V / 3.3 V levels, Wi-Fi, TLS, AWS IoT policies, or the real PubSubClient, BearSSL, SoftwareSerial, VL53L0X and ArduinoJson libraries. `stubs/` holds small stand-ins; the JSON stand-in only approximates ArduinoJson 7.
- Board compilation. The Nano's 16-bit `int` and the ESP8266 toolchain are not used.
- Real motor and encoder physics. The model assumes PWM 100 gives about 50 ticks/s, no wheel turns below PWM 40, no coasting after a stop, and clean encoder pulses without bounce.
- Real timing. The serial model moves 1 byte per ms each way into a 64-byte RX buffer. The ESP stall durations are examples, not measured TLS handshake times.
