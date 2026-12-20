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

// Nano events wait here until MQTT accepts them, so an outage delays events instead of losing them.
constexpr byte OUTBOX=16;
struct Pending { int seq; char task[20]; char name[28]; int mm; unsigned long at; };
Pending outbox[OUTBOX];
byte outHead=0, outCount=0;
int lastSeq=-1;

bool safeId(const char *text, size_t maxLength) {
  return *text && strlen(text)<=maxLength &&
         strspn(text,"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")==strlen(text);
}

// Every serial line ends in "*HH": the XOR of the bytes before '*', in hex.
void sendNano(const char *body) {
  byte sum=0;
  for (const char *p=body; *p; ++p) sum^=(byte)*p;
  nano.printf("%s*%02X\n",body,sum);
}

int hexDigit(char c) {
  if (c>='0' && c<='9') return c-'0';
  if (c>='A' && c<='F') return c-'A'+10;
  return -1;
}

// Strips a valid "*HH" checksum; returns false for a missing or wrong one.
bool checked(char *line) {
  char *star=strrchr(line,'*');
  if (!star || strlen(star)!=3) return false;
  int hi=hexDigit(star[1]), lo=hexDigit(star[2]);
  byte sum=0;
  for (char *p=line; p<star; ++p) sum^=(byte)*p;
  if (hi<0 || lo<0 || ((hi<<4)|lo)!=sum) return false;
  *star='\0';
  return true;
}

void publishQueued() {
  while (outCount) {
    Pending &e=outbox[outHead];
    char payload[200];
    snprintf(payload,sizeof(payload),
             "{\"device_id\":\"%s\",\"task_id\":\"%s\",\"event\":\"%s\",\"front_mm\":%d,\"seq\":%d,\"age_ms\":%lu}",
             CLIENT,e.task,e.name,e.mm,e.seq,millis()-e.at);
    if (!mqtt.publish(EVENTS,payload,false)) { Serial.println("Event publish failed; kept for retry"); return; }
    Serial.println(payload);
    outHead=(outHead+1)%OUTBOX; --outCount;
  }
}

void onCommand(char *, byte *payload, unsigned int length) {
  JsonDocument doc;
  if (deserializeJson(doc,payload,length)) return;
  const char *verb=doc["command"] | "";
  const char *id=doc["task_id"] | "";
  const char *seq=doc["command_id"] | "";
  if (!safeId(id,19)) return;
  if (!strcmp(verb,"PROBE")) {
    Serial.print("MQTT PROBE received: ");
    Serial.println(id);
  }
  unsigned long expires=doc["expires_at"] | 0UL;
  if (expires && (unsigned long)time(nullptr)>expires) return;
  char line[64];
  if (!strcmp(verb,"START_TASK") && safeId(seq,27) &&
      (doc["pickup_mm"] | 0)==1000 && (doc["delivery_mm"] | 0)==1000 &&
      (doc["pause_ms"] | 0)==10000) {
    snprintf(line,sizeof(line),"START %s %s",id,seq);
    sendNano(line);
  } else if (!strcmp(verb,"STOP") || !strcmp(verb,"RESUME") || !strcmp(verb,"RESET") ||
             !strcmp(verb,"CANCEL") || !strcmp(verb,"PROBE")) {
    snprintf(line,sizeof(line),"%s %s",verb,id);
    sendNano(line);
  }
}

void readNano() {
  while (nano.available()) {
    char ch=nano.read();
    if (ch=='\n') {
      input[used]='\0';
      if (!overflow && checked(input)) {
        char id[20], name[28];
        int mm, seq;
        unsigned long l, r;
        if (sscanf(input,"RAW %d %lu %lu",&mm,&l,&r)==3) {
          front=mm; leftTicks=l; rightTicks=r; haveReading=true;
        } else if (sscanf(input,"EV %d %19s %27s %d",&seq,id,name,&mm)==4) {
          if (seq!=lastSeq && outCount<OUTBOX) {  // The Nano resends until ACKed; skip repeats.
            Pending &e=outbox[(outHead+outCount)%OUTBOX];
            e.seq=seq; e.mm=mm; e.at=millis();
            strcpy(e.task,id); strcpy(e.name,name);
            ++outCount; lastSeq=seq;
          }
          if (seq==lastSeq) {  // Queued now or earlier. No ACK while the queue is full, so the Nano keeps it.
            char ack[12];
            snprintf(ack,sizeof(ack),"ACK %d",seq);
            sendNano(ack);
          }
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
  mqtt.setKeepAlive(3);  // Notice a dead broker in seconds, so PINGs to the Nano stop.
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
      publishQueued();
      if (millis()-lastPing>=200) {
        lastPing=millis(); sendNano("PING");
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
