#include <Arduino.h>

#include <WiFi.h>
#include <PubSubClient.h>

// ---------- Settings: fill these in ----------
const char* WIFI_SSID = "wifi_name";       // must be a 2.4 GHz network
const char* WIFI_PASS = "wifi_password";
const char* MQTT_HOST = "IP_of_computer";         // IP of the computer/server running Mosquitto
const uint16_t MQTT_PORT = 1883;
const char* MQTT_TOPIC = "shop-status";         // must match MQTT_TOPIC in the bot's .env

const int SWITCH_PIN = 9;   // switch wire on GPIO 9, other wire on GND
const int RGB_PIN = 48;

const unsigned long DEBOUNCE_MS = 50;
const unsigned long RETRY_MS = 5000;
// ---------------------------------------------

WiFiClient wifiClient;
PubSubClient mqtt(wifiClient);

bool shopOpen = false;            // accepted (debounced) state
bool lastReading = false;         // raw reading from the last loop
unsigned long lastChangeMs = 0;
bool needsPublish = true;         // publish on boot, on every change, and after every reconnect
unsigned long lastAttemptMs = 0;

// With INPUT_PULLUP the pin reads LOW when the switch is closed (button latched down).
// If your switch works the other way around, change LOW to HIGH here.
bool readSwitch() {
  return digitalRead(SWITCH_PIN) == LOW;
}

void showLed() {
  if (shopOpen) {
    neopixelWrite(RGB_PIN, 0, 40, 0);   // green = open
  } else {
    neopixelWrite(RGB_PIN, 0, 0, 0);    // off = closed
  }
}

void setup() {
  Serial.begin(115200);
  pinMode(SWITCH_PIN, INPUT_PULLUP);

  shopOpen = lastReading = readSwitch();
  showLed();   // the LED follows the switch even without Wi-Fi

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  mqtt.setServer(MQTT_HOST, MQTT_PORT);

  lastAttemptMs = millis() - RETRY_MS;   // allow the first MQTT attempt right away
}

void loop() {\
  static unsigned long lastPrint = 0;
  if (millis() - lastPrint > 500) {
    lastPrint = millis();
    Serial.println(digitalRead(SWITCH_PIN) ? "HIGH" : "LOW");
  }
  // 1. Read the switch and debounce it
  bool reading = readSwitch();
  if (reading != lastReading) {
    lastReading = reading;
    lastChangeMs = millis();
  }
  if (reading != shopOpen && millis() - lastChangeMs >= DEBOUNCE_MS) {
    shopOpen = reading;
    showLed();
    needsPublish = true;
    Serial.println(shopOpen ? "Switch ON -> OPEN" : "Switch OFF -> CLOSED");
  }

  // 2. Keep MQTT connected and publish the current state when needed
  if (WiFi.status() == WL_CONNECTED) {
    if (!mqtt.connected()) {
      if (millis() - lastAttemptMs >= RETRY_MS) {
        lastAttemptMs = millis();
        Serial.print("Connecting to MQTT... ");
        if (mqtt.connect("esp32-shop-switch")) {
          Serial.println("connected");
          needsPublish = true;   // re-send the current state after every reconnect
        } else {
          Serial.print("failed, rc=");
          Serial.println(mqtt.state());
        }
      }
    } else {
      mqtt.loop();
      if (needsPublish) {
        const char* payload = shopOpen ? "OPEN" : "CLOSED";
        // third argument true = retained, so the bot always gets the current state when it subscribes
        if (mqtt.publish(MQTT_TOPIC, payload, true)) {
          Serial.printf("Published %s (retained)\n", payload);
          needsPublish = false;
        }
      }
    }
  }
}
