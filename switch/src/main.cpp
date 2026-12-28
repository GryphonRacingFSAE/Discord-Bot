#include <Arduino.h>
#include <WiFi.h>
#include <PubSubClient.h>

// Copy secrets.example.h to secrets.h and fill it in (secrets.h is ignored by Git)
#include "secrets.h"

const uint16_t MQTT_PORT = 1883;
const char* MQTT_TOPIC = "shop-status";          // must match MQTT_TOPIC in the bot's .env and the broker's ACL
const char* MQTT_CLIENT_ID = "esp32-shop-switch";

const int SWITCH_PIN = 9;   // C terminal on GPIO 9, NO terminal on GND
const int RGB_PIN = 48;     // on-board RGB LED (some board versions use GPIO 38 instead)

const unsigned long DEBOUNCE_MS = 50;
const unsigned long RETRY_MS = 5000;        // wait between MQTT connection attempts
const unsigned long HEARTBEAT_MS = 60000;   // re-confirm the current state this often
const uint16_t KEEPALIVE_S = 30;            // broker declares us offline after ~1.5x this

// Written by the switch code (loop, core 1), read by the network task (core 0).
volatile bool shopOpen = false;

WiFiClient wifiClient;
PubSubClient mqtt(wifiClient);   // only ever touched by networkTask

// With INPUT_PULLUP the pin reads LOW when the switch is closed (button latched down).
// If your switch works the other way around, change LOW to HIGH here.
bool readSwitch() {
  return digitalRead(SWITCH_PIN) == LOW;
}

void showLed(bool open) {
  if (open) {
    neopixelWrite(RGB_PIN, 0, 40, 0);   // green = open
  } else {
    neopixelWrite(RGB_PIN, 0, 0, 0);    // off = closed
  }
}

// Everything that can block (Wi-Fi, connecting to the broker, publishing) lives here,
// so a broker outage never delays the switch or the LED.
void networkTask(void*) {
  bool lastPublished = false;
  bool published = false;        // has this connection published the state yet?
  unsigned long lastAttemptMs = millis() - RETRY_MS;   // first attempt right away
  unsigned long lastPublishMs = 0;

  for (;;) {
    if (WiFi.status() == WL_CONNECTED) {
      if (!mqtt.connected()) {
        published = false;       // after any reconnect, publish the state again
        if (millis() - lastAttemptMs >= RETRY_MS) {
          lastAttemptMs = millis();
          Serial.print("Connecting to MQTT... ");
          // Last will: if this device disappears (power or Wi-Fi lost), the broker
          // publishes OFFLINE on the status topic so the bot doesn't trust the old state.
          if (mqtt.connect(MQTT_CLIENT_ID, MQTT_USER, MQTT_PASS, MQTT_TOPIC, 1, true, "OFFLINE")) {
            Serial.println("connected");
          } else {
            Serial.print("failed, rc=");
            Serial.println(mqtt.state());
          }
        }
      } else {
        mqtt.loop();
        bool current = shopOpen;
        bool heartbeatDue = millis() - lastPublishMs >= HEARTBEAT_MS;
        if (!published || current != lastPublished || heartbeatDue) {
          const char* payload = current ? "OPEN" : "CLOSED";
          // third argument true = retained, so the bot gets the current state when it subscribes
          if (mqtt.publish(MQTT_TOPIC, payload, true)) {
            Serial.printf("Published %s (retained)\n", payload);
            lastPublished = current;
            published = true;
            lastPublishMs = millis();
          }
        }
      }
    }
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

bool lastReading = false;        // raw reading from the last loop
unsigned long lastChangeMs = 0;

void setup() {
  Serial.begin(115200);
  pinMode(SWITCH_PIN, INPUT_PULLUP);

  bool initial = readSwitch();
  lastReading = initial;
  shopOpen = initial;
  showLed(initial);   // the LED follows the switch even without Wi-Fi or a broker

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASS);

  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setKeepAlive(KEEPALIVE_S);
  mqtt.setSocketTimeout(5);

  xTaskCreatePinnedToCore(networkTask, "network", 8192, nullptr, 1, nullptr, 0);
}

// Switch and LED only: no network calls here, so this loop never waits on the broker.
void loop() {
  bool reading = readSwitch();
  if (reading != lastReading) {
    lastReading = reading;
    lastChangeMs = millis();
  }
  if (reading != shopOpen && millis() - lastChangeMs >= DEBOUNCE_MS) {
    shopOpen = reading;
    showLed(reading);
    Serial.println(reading ? "Switch ON -> OPEN" : "Switch OFF -> CLOSED");
  }
  delay(2);
}