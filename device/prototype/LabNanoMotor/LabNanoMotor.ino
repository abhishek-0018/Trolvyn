#include <SoftwareSerial.h>
#include <stdlib.h>

// Classic ATmega328P Nano. Serial from LabEspTug is M,leftPWM,rightPWM\n.
SoftwareSerial esp(10, 11); // RX, TX. TX is unused by this sketch.
constexpr byte ENA = 5, ENB = 6, IN1 = 7, IN2 = 8, IN3 = 9, IN4 = 4;
constexpr int MAX_PWM = 140;
constexpr unsigned long LINK_TIMEOUT_MS = 350;

char line[24];
byte used = 0;
bool overflow = false;
bool armed = false;
unsigned long receivedAt = 0;

void stopDrive() {
  analogWrite(ENA, 0);
  analogWrite(ENB, 0);
  digitalWrite(IN1, LOW); digitalWrite(IN2, LOW);
  digitalWrite(IN3, LOW); digitalWrite(IN4, LOW);
}

void driveForward(int left, int right) {
  // This lab route supports forward motion only.
  digitalWrite(IN1, left != 0); digitalWrite(IN2, LOW);
  digitalWrite(IN3, right != 0); digitalWrite(IN4, LOW);
  analogWrite(ENA, left);
  analogWrite(ENB, right);
}

void processLine() {
  line[used] = '\0';
  if (overflow || line[0] != 'M' || line[1] != ',') return;
  char *end;
  const char *start = line + 2;
  if (*start < '0' || *start > '9') return;
  long left = strtol(start, &end, 10);
  if (*end != ',') return;
  start = end + 1;
  if (*start < '0' || *start > '9') return;
  long right = strtol(start, &end, 10);
  if (*end || left > MAX_PWM || right > MAX_PWM) return;

  if (left == 0 && right == 0) {
    stopDrive();
    armed = true; // Require a stationary frame after boot or link loss.
  } else if (armed) {
    driveForward(static_cast<int>(left), static_cast<int>(right));
  }
  receivedAt = millis();
}

void setup() {
  const byte outputs[] = {ENA, ENB, IN1, IN2, IN3, IN4};
  for (byte pin : outputs) {
    digitalWrite(pin, LOW);
    pinMode(pin, OUTPUT);
  }
  stopDrive();
  esp.begin(9600);
}

void loop() {
  if (armed && millis() - receivedAt >= LINK_TIMEOUT_MS) {
    stopDrive();
    armed = false;
  }
  while (esp.available()) {
    char ch = esp.read();
    if (ch == '\n') {
      processLine();
      used = 0;
      overflow = false;
    } else if (ch != '\r') {
      if (used < sizeof(line) - 1) line[used++] = ch;
      else overflow = true;
    }
  }
}
