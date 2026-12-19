#include <ESP8266WiFi.h>
#include <WiFiClientSecureBearSSL.h>
#include <PubSubClient.h>
#include <SoftwareSerial.h>
#include <ArduinoJson.h>
#include <time.h>

const char SSID[]="YOUR_2_4_GHZ_WIFI";
const char PASSWORD[]="YOUR_WIFI_PASSWORD";
const char ENDPOINT[]="YOUR_IOT_DATA_ENDPOINT";
const char CLIENT[]="esp8266-lab01";
const char COMMANDS[]="lab/esp8266-lab01/commands";
const char EVENTS[]="lab/esp8266-lab01/events";
const char SENSORS[]="lab/esp8266-lab01/sensors";

const char ROOT[] = R"PEM(
PASTE_AMAZON_ROOT_CA_1
)PEM";
const char CERT[] = R"PEM(
PASTE_DEVICE_CERTIFICATE
)PEM";
const char KEY[] = R"PEM(
PASTE_RSA_PRIVATE_KEY
)PEM";

SoftwareSerial nano(D5,D6); // RX, TX, using NodeMCU pin labels.
BearSSL::WiFiClientSecure tls;
PubSubClient mqtt(tls);
char input[100];
size_t used=0;
bool overflow=false;
int front=-1;
unsigned long leftTicks=0, rightTicks=0, lastPing=0, lastPublish=0, lastTry=0;
bool haveReading=false;

bool safeId(const char *text, size_t maxLength) {
  return *text && strlen(text)<=maxLength &&
         strspn(text,"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")==strlen(text);
}

void onCommand(char *, byte *payload, unsigned int length) {
  JsonDocument doc;
  if (deserializeJson(doc,payload,length)) return;
  const char *verb=doc["command"] | "";
  const char *id=doc["task_id"] | "";
  const char *seq=doc["command_id"] | "";
  if (!safeId(id,19)) return;
  if (!strcmp(verb,"START_TASK") && safeId(seq,27) &&
      (doc["pickup_mm"] | 0)==1000 && (doc["delivery_mm"] | 0)==1000 &&
      (doc["pause_ms"] | 0)==10000) {
    nano.printf("START %s %s\n",id,seq);
  } else if (!strcmp(verb,"STOP") || !strcmp(verb,"RESUME")) {
    nano.printf("%s %s\n",verb,id);
  }
}

void readNano() {
  while (nano.available()) {
    char ch=nano.read();
    if (ch=='\n') {
      input[used]='\0';
      if (!overflow) {
        char id[20], name[28];
        int mm;
        if (sscanf(input,"RAW %d %lu %lu",&mm,&leftTicks,&rightTicks)==3) {
          front=mm; haveReading=true;
        } else if (sscanf(input,"EV %19s %27s %d",id,name,&mm)==3) {
          char payload[176];
          snprintf(payload,sizeof(payload),
                   "{\"device_id\":\"%s\",\"task_id\":\"%s\",\"event\":\"%s\",\"front_mm\":%d}",
                   CLIENT,id,name,mm);
          Serial.println(payload);
          if (!mqtt.publish(EVENTS,payload,false)) Serial.println("Event publish failed");
        }
      }
      used=0; overflow=false;
    } else if (ch!='\r') {
      if (used<sizeof(input)-1) input[used++]=ch;
      else overflow=true;
    }
  }
}

void setup() {
  Serial.begin(115200);
  nano.begin(9600);
  WiFi.mode(WIFI_STA);
  WiFi.begin(SSID,PASSWORD);
  configTime(0,0,"pool.ntp.org","time.nist.gov");
  static BearSSL::X509List root(ROOT), cert(CERT);
  static BearSSL::PrivateKey key(KEY);
  tls.setTrustAnchors(&root);
  tls.setClientRSACert(&cert,&key);
  mqtt.setServer(ENDPOINT,8883);
  mqtt.setCallback(onCommand);
  mqtt.setBufferSize(512);
}

void loop() {
  if (WiFi.status()==WL_CONNECTED && time(nullptr)>1700000000) {
    if (!mqtt.connected() && millis()-lastTry>=3000) {
      lastTry=millis();
      if (mqtt.connect(CLIENT)) {
        if (!mqtt.subscribe(COMMANDS,1)) mqtt.disconnect();
      } else Serial.printf("MQTT state=%d\n",mqtt.state());
    }
    if (mqtt.connected()) {
      mqtt.loop();
      if (millis()-lastPing>=500) {
        lastPing=millis(); nano.print("PING\n");
      }
      if (haveReading && millis()-lastPublish>=500) {
        lastPublish=millis();
        char payload[140];
        snprintf(payload,sizeof(payload),
                 "{\"device_id\":\"%s\",\"front_mm\":%d,\"left_ticks\":%lu,\"right_ticks\":%lu}",
                 CLIENT,front,leftTicks,rightTicks);
        mqtt.publish(SENSORS,payload,false);
      }
    }
  }
  readNano();
}
