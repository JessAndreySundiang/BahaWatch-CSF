/*
 * BahaWatch-CSF - ESP32 edge node firmware (Iteration 1: Wokwi prototype)
 *
 * Pins are identical in Wokwi and on the physical Stage 2 build.
 * The loop is non-blocking (millis()): sense + local LEDs/buzzer every 2 s,
 * HTTP telemetry upload every 30 s. Local alarms keep working when Wi-Fi is
 * disconnected.
 *
 * Reliability rules implemented here:
 *  - Fix #1: rate-of-rise is computed ONLY between two consecutive valid 30 s
 *    upload samples. The first valid upload after boot (or after any sensor
 *    fault) sends rate 0.0 and becomes the new baseline. Never compare across
 *    a fault, and never assume the previous depth was 0.
 *  - Fix #3: sensor_ok == false while the last valid stage was WARNING or
 *    DANGER keeps that high-water LED/buzzer alarm active (never downgrades
 *    to the low-water FAULT pattern). The FAULT pattern is shown only when
 *    the last valid stage was NORMAL or WATCH.
 *  - Stand-down rule: a sensor loss or a sudden big drop during WARNING or
 *    DANGER keeps the alarm on until the reading agrees with the last trusted
 *    depth again, or stays lower for STAND_DOWN_MS.
 *  - The high-water stage is saved in flash (Preferences), so a restart or
 *    power blink does not forget it.
 */

#include <Preferences.h>  // built into the ESP32 core
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>

// ----------------------------- User settings -----------------------------
// Free Wokwi cannot reach localhost. Put a PUBLIC backend URL here:
// a free cloud VM URL, or a cloudflared quick tunnel (https://...trycloudflare.com).
const char *WIFI_SSID = "Wokwi-GUEST";
const char *WIFI_PASSWORD = "";
const char *BACKEND_BASE_URL = "https://YOUR-PUBLIC-BACKEND-URL";
const char *API_KEY = "change-me";  // must match API_KEY in backend .env

// --------------------------------- Pins ----------------------------------
const int TRIG_PIN = 5;
const int ECHO_PIN = 18;
const int GREEN_LED_PIN = 25;
const int YELLOW_LED_PIN = 26;
const int RED_LED_PIN = 27;
const int BUZZER_PIN = 14;

// -------------------------- Calibration / stages -------------------------
const float MOUNTING_HEIGHT_CM = 200.0;  // Wokwi tank: sensor face to tank bottom
const float WATCH_CM = 10.0;
const float WARNING_CM = 50.0;
const float DANGER_CM = 150.0;
const float RAPID_RISE_CM_MIN = 5.0;

// ------------------------------ Stand-down -------------------------------
const float SUDDEN_DROP_CM = 35.0;
// DEMO value so you can watch it in Wokwi. On site use 300000UL (5 minutes).
const unsigned long STAND_DOWN_MS = 30000UL;
const float SAVE_STEP_CM = 10.0;  // re-save depth only after a 10 cm change

// -------------------------------- Timing ---------------------------------
const unsigned long SENSE_INTERVAL_MS = 2000UL;
const unsigned long UPLOAD_INTERVAL_MS = 30000UL;
const unsigned long WIFI_RETRY_INTERVAL_MS = 10000UL;
const unsigned long PING_SPACING_MS = 60UL;
const unsigned long ECHO_TIMEOUT_US = 30000UL;
const uint16_t HTTP_TIMEOUT_MS = 5000;

// -------------------------- Ultrasonic constants -------------------------
const int SAMPLE_COUNT = 5;
const float MIN_AIR_GAP_CM = 23.0;   // JSN-SR04T blind zone (mount >= 30 cm above peak flood)
const float MAX_AIR_GAP_CM = 450.0;
const float PULSE_US_PER_CM = 58.0;  // HC-SR04/JSN-SR04T: ECHO pulse width / 58 = cm

// ----------------------------- Alarm patterns ----------------------------
const unsigned int BUZZER_TONE_HZ = 2000;
const unsigned long WARNING_BEEP_PERIOD_MS = 1000UL;
const unsigned long WARNING_BEEP_ON_MS = 250UL;
const unsigned long FAULT_BLINK_PERIOD_MS = 500UL;
const unsigned long FAULT_BEEP_PERIOD_MS = 700UL;
const unsigned long FAULT_BEEP_ON_MS = 120UL;

// ----------------------------- Runtime state -----------------------------
bool sensor_ok = false;
float last_valid_depth_cm = 0.0f;        // stays 0.0 until the first valid sample
float last_computed_rate_cm_min = 0.0f;  // used by local 2 s alarms; 0.0 on boot/fault
String last_valid_stage = "NORMAL";      // last stage from a valid reading
String active_stage = "NORMAL";          // stage currently shown locally

// Fix #1: rate-of-rise baseline between valid 30 s upload samples only.
bool has_rate_baseline = false;
float rate_baseline_depth_cm = 0.0f;
unsigned long rate_baseline_ms = 0;

// High-water hold, saved across restarts.
Preferences prefs;
bool alarm_held = false;
float held_depth_cm = 0.0f;
bool lower_timer_on = false;
unsigned long lower_since_ms = 0;
String saved_stage = "NORMAL";
float saved_depth_cm = 0.0f;

// Scheduling, Wi-Fi and buzzer state.
unsigned long last_sense_ms = 0;
unsigned long last_upload_ms = 0;
unsigned long last_wifi_attempt_ms = 0;
bool wifi_was_connected = false;
bool buzzer_is_on = false;

// Same flood-stage thresholds as the backend.
String computeLocalStage(float depth_cm, float rate_cm_min) {
  if (depth_cm > DANGER_CM || rate_cm_min >= RAPID_RISE_CM_MIN) {
    return "DANGER";
  }
  if (depth_cm > WARNING_CM) {
    return "WARNING";
  }
  if (depth_cm >= WATCH_CM) {
    return "WATCH";
  }
  return "NORMAL";
}

bool isHighWaterStage(const String &stage) {
  return stage == "WARNING" || stage == "DANGER";
}

// Write to flash only when something important changes (flash wears out).
void saveStage(const String &stage, float depth_cm) {
  String to_save = isHighWaterStage(stage) ? stage : String("NORMAL");
  bool depth_moved = isHighWaterStage(to_save) &&
                     fabs(depth_cm - saved_depth_cm) >= SAVE_STEP_CM;
  if (to_save == saved_stage && !depth_moved) {
    return;
  }
  saved_stage = to_save;
  saved_depth_cm = depth_cm;
  prefs.putString("stage", saved_stage);
  prefs.putFloat("depth", saved_depth_cm);
}

void startHold() {
  if (!alarm_held) {
    alarm_held = true;
    held_depth_cm = last_valid_depth_cm;
    lower_timer_on = false;
  }
}

// Five ultrasonic pings spaced 60 ms apart -> bubble sort -> median (samples[2]).
// A timeout is stored as 0.0 cm so it sorts to the bottom; if 3 or more pings
// time out, the median is 0.0 and the range check marks the sensor faulty.
float readAirGapCm() {
  float samples[SAMPLE_COUNT];

  for (int i = 0; i < SAMPLE_COUNT; i++) {
    digitalWrite(TRIG_PIN, LOW);
    delayMicroseconds(2);
    digitalWrite(TRIG_PIN, HIGH);
    delayMicroseconds(10);
    digitalWrite(TRIG_PIN, LOW);

    unsigned long duration_us = pulseIn(ECHO_PIN, HIGH, ECHO_TIMEOUT_US);
    if (duration_us == 0) {
      samples[i] = 0.0f;  // timeout
    } else {
      samples[i] = duration_us / PULSE_US_PER_CM;
    }

    if (i < SAMPLE_COUNT - 1) {
      delay(PING_SPACING_MS);
    }
  }

  // Bubble sort ascending (simple and explainable for 5 values).
  for (int i = 0; i < SAMPLE_COUNT - 1; i++) {
    for (int j = 0; j < SAMPLE_COUNT - 1 - i; j++) {
      if (samples[j] > samples[j + 1]) {
        float temp = samples[j];
        samples[j] = samples[j + 1];
        samples[j + 1] = temp;
      }
    }
  }
  return samples[SAMPLE_COUNT / 2];  // samples[2] = median
}

// Runs every 2 seconds: sense, then update local stage/LED/buzzer state.
void takeSensorSample(unsigned long now_ms) {
  float air_gap_cm = readAirGapCm();

  if (air_gap_cm <= 0.0f || air_gap_cm < MIN_AIR_GAP_CM || air_gap_cm > MAX_AIR_GAP_CM) {
    sensor_ok = false;

    // Fix #1: ANY fault sample clears the baseline immediately, even if a
    // later 2 s sample recovers before the next 30 s upload tick.
    has_rate_baseline = false;
    last_computed_rate_cm_min = 0.0f;

    // Fix #3: keep WARNING/DANGER alarm active during high water; show the
    // low-water FAULT pattern only when last_valid_stage is NORMAL/WATCH.
    lower_timer_on = false;  // the low-reading countdown starts over
    if (isHighWaterStage(last_valid_stage)) {
      startHold();
      active_stage = last_valid_stage;
    } else {
      active_stage = "FAULT";
    }

    Serial.print("[SENSE] t=");
    Serial.print(now_ms / 1000UL);
    Serial.print("s FAULT air_gap_cm=");
    Serial.print(air_gap_cm, 1);
    Serial.print(" active_stage=");
    Serial.println(active_stage);
    return;
  }

  float depth_cm = MOUNTING_HEIGHT_CM - air_gap_cm;
  if (depth_cm < 0.0f) {
    depth_cm = 0.0f;
  }

  // A sudden big drop during high water is not believed right away.
  if (isHighWaterStage(last_valid_stage) &&
      depth_cm < last_valid_depth_cm - SUDDEN_DROP_CM) {
    startHold();
  }

  if (alarm_held) {
    if (depth_cm >= held_depth_cm - SUDDEN_DROP_CM) {
      alarm_held = false;  // agrees with the last trusted depth
    } else {
      if (!lower_timer_on) {
        lower_timer_on = true;
        lower_since_ms = now_ms;
      }
      if (now_ms - lower_since_ms >= STAND_DOWN_MS) {
        alarm_held = false;  // stayed low long enough
      }
    }
  }

  if (alarm_held) {
    // Keep the alarm; the server sees an untrusted reading (sensor_ok false).
    sensor_ok = false;
    has_rate_baseline = false;
    last_computed_rate_cm_min = 0.0f;
    active_stage = last_valid_stage;
    Serial.print("[SENSE] t=");
    Serial.print(now_ms / 1000UL);
    Serial.print("s HOLD reading_cm=");
    Serial.print(depth_cm, 1);
    Serial.print(" keeping stage=");
    Serial.println(active_stage);
    return;
  }

  sensor_ok = true;
  lower_timer_on = false;
  last_valid_depth_cm = depth_cm;

  // Local 2 s stage reuses current depth + last computed upload rate
  // (0.0 on boot and immediately after a fault).
  last_valid_stage = computeLocalStage(last_valid_depth_cm, last_computed_rate_cm_min);
  active_stage = last_valid_stage;
  saveStage(last_valid_stage, last_valid_depth_cm);

  Serial.print("[SENSE] t=");
  Serial.print(now_ms / 1000UL);
  Serial.print("s air_gap_cm=");
  Serial.print(air_gap_cm, 1);
  Serial.print(" depth_cm=");
  Serial.print(last_valid_depth_cm, 1);
  Serial.print(" rate_cm_min=");
  Serial.print(last_computed_rate_cm_min, 1);
  Serial.print(" stage=");
  Serial.println(active_stage);
}

// Wokwi's piezo buzzer (and a passive piezo on the real build) uses tone().
void setBuzzer(bool on) {
  if (on == buzzer_is_on) {
    return;
  }
  buzzer_is_on = on;
  if (on) {
    tone(BUZZER_PIN, BUZZER_TONE_HZ);
  } else {
    noTone(BUZZER_PIN);
  }
}

// LED + buzzer outputs, non-blocking patterns driven by millis().
void updateAlarmOutputs(unsigned long now_ms) {
  if (active_stage == "NORMAL") {
    digitalWrite(GREEN_LED_PIN, HIGH);
    digitalWrite(YELLOW_LED_PIN, LOW);
    digitalWrite(RED_LED_PIN, LOW);
    setBuzzer(false);
  } else if (active_stage == "WATCH") {
    digitalWrite(GREEN_LED_PIN, LOW);
    digitalWrite(YELLOW_LED_PIN, HIGH);
    digitalWrite(RED_LED_PIN, LOW);
    setBuzzer(false);
  } else if (active_stage == "WARNING") {
    digitalWrite(GREEN_LED_PIN, LOW);
    digitalWrite(YELLOW_LED_PIN, HIGH);
    digitalWrite(RED_LED_PIN, LOW);
    bool beep_on = (now_ms % WARNING_BEEP_PERIOD_MS) < WARNING_BEEP_ON_MS;
    setBuzzer(beep_on);  // yellow steady + intermittent buzzer
  } else if (active_stage == "DANGER") {
    digitalWrite(GREEN_LED_PIN, LOW);
    digitalWrite(YELLOW_LED_PIN, LOW);
    digitalWrite(RED_LED_PIN, HIGH);
    setBuzzer(true);  // red steady + continuous buzzer
  } else {  // FAULT: low-water fault pattern only
    digitalWrite(GREEN_LED_PIN, LOW);
    digitalWrite(YELLOW_LED_PIN, LOW);
    bool blink_on = (now_ms % FAULT_BLINK_PERIOD_MS) < (FAULT_BLINK_PERIOD_MS / 2UL);
    digitalWrite(RED_LED_PIN, blink_on ? HIGH : LOW);
    bool beep_on = (now_ms % FAULT_BEEP_PERIOD_MS) < FAULT_BEEP_ON_MS;
    setBuzzer(beep_on);  // red blinking + short fault beeps
  }
}

// Compute the 30 s upload rate and update local stage/rate state.
// Fix #1: only two consecutive valid upload samples are compared.
float updateUploadRate(unsigned long now_ms) {
  if (!has_rate_baseline) {
    // First valid upload after boot OR after any sensor fault: fresh baseline.
    has_rate_baseline = true;
    rate_baseline_depth_cm = last_valid_depth_cm;
    rate_baseline_ms = now_ms;
    last_computed_rate_cm_min = 0.0f;
    return 0.0f;
  }

  float elapsed_sec = (now_ms - rate_baseline_ms) / 1000.0f;
  float rate_cm_min = 0.0f;
  if (elapsed_sec > 0.0f) {
    rate_cm_min =
        (last_valid_depth_cm - rate_baseline_depth_cm) * 60.0f / elapsed_sec;
  }
  // The current valid upload becomes the baseline for the next one.
  rate_baseline_depth_cm = last_valid_depth_cm;
  rate_baseline_ms = now_ms;
  last_computed_rate_cm_min = rate_cm_min;

  // Recompute the local stage now that a new rate exists (for example a rise
  // of 5.0 cm/min or faster raises the local stage to DANGER).
  last_valid_stage = computeLocalStage(last_valid_depth_cm, last_computed_rate_cm_min);
  active_stage = last_valid_stage;
  saveStage(last_valid_stage, last_valid_depth_cm);
  return rate_cm_min;
}

bool sendTelemetry(const char *json_body) {
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("[UPLOAD] Wi-Fi down - skipped HTTP POST; local alarms continue.");
    return false;
  }

  String base_url = String(BACKEND_BASE_URL);
  while (base_url.endsWith("/")) {
    base_url.remove(base_url.length() - 1);
  }
  String url = base_url + "/api/v1/telemetry";

  // Both clients remain in scope until http.end(): HTTPClient keeps a pointer.
  WiFiClient plain_client;
  WiFiClientSecure secure_client;
  HTTPClient http;
  bool begun = false;

  if (url.startsWith("https://")) {
    // Prototype: skip certificate verification so a cloudflared/VM HTTPS URL
    // works from Wokwi. Stage 2: pin the server certificate or a trusted CA.
    secure_client.setInsecure();
    begun = http.begin(secure_client, url);
  } else {
    begun = http.begin(plain_client, url);
  }

  if (!begun) {
    Serial.println("[UPLOAD] HTTP begin() failed");
    return false;
  }

  http.setTimeout(HTTP_TIMEOUT_MS);
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-API-Key", API_KEY);

  int http_code = http.POST(String(json_body));
  if (http_code > 0) {
    Serial.print("[UPLOAD] HTTP ");
    Serial.println(http_code);
  } else {
    Serial.print("[UPLOAD] HTTP request failed: ");
    Serial.println(http.errorToString(http_code));
  }
  http.end();
  return http_code >= 200 && http_code < 300;
}

// Runs on every 30 s upload tick. Always computes the rate and local alarm
// state; only the network request is skipped while Wi-Fi is disconnected.
void handleUploadTick(unsigned long now_ms) {
  float depth_to_send = last_valid_depth_cm;  // 0.0 if no valid sample yet
  float rate_to_send = 0.0f;
  bool ok_to_send = sensor_ok;

  if (sensor_ok) {
    rate_to_send = updateUploadRate(now_ms);
  } else {
    // Fault payload: last valid depth, rate 0.0, sensor_ok false.
    rate_to_send = 0.0f;
    last_computed_rate_cm_min = 0.0f;
  }

  char body[256];
  snprintf(
      body,
      sizeof(body),
      "{\"water_depth_cm\": %.1f, \"rate_of_rise_cm_min\": %.1f, "
      "\"sensor_ok\": %s, \"uptime_sec\": %lu}",
      depth_to_send,
      rate_to_send,
      ok_to_send ? "true" : "false",
      now_ms / 1000UL);

  Serial.print("[UPLOAD] t=");
  Serial.print(now_ms / 1000UL);
  Serial.print("s payload=");
  Serial.println(body);

  sendTelemetry(body);
}

void maintainWifi(unsigned long now_ms) {
  if (WiFi.status() == WL_CONNECTED) {
    if (!wifi_was_connected) {
      wifi_was_connected = true;
      Serial.print("[WiFi] Connected, IP: ");
      Serial.println(WiFi.localIP());
    }
    return;
  }

  if (wifi_was_connected) {
    wifi_was_connected = false;
    Serial.println("[WiFi] Disconnected - local alarms keep running offline.");
  }

  if (now_ms - last_wifi_attempt_ms >= WIFI_RETRY_INTERVAL_MS) {
    last_wifi_attempt_ms = now_ms;
    Serial.println("[WiFi] Reconnecting...");
    WiFi.disconnect();
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  }
}

void setup() {
  Serial.begin(115200);
  delay(200);  // brief boot settle only; the loop schedule is millis-based

  pinMode(TRIG_PIN, OUTPUT);
  pinMode(ECHO_PIN, INPUT);
  pinMode(GREEN_LED_PIN, OUTPUT);
  pinMode(YELLOW_LED_PIN, OUTPUT);
  pinMode(RED_LED_PIN, OUTPUT);
  pinMode(BUZZER_PIN, OUTPUT);
  digitalWrite(TRIG_PIN, LOW);
  digitalWrite(GREEN_LED_PIN, LOW);
  digitalWrite(YELLOW_LED_PIN, LOW);
  digitalWrite(RED_LED_PIN, LOW);
  noTone(BUZZER_PIN);

  // Fix #1: boot starts with NO rate baseline; the first valid upload sends 0.0.
  has_rate_baseline = false;
  last_computed_rate_cm_min = 0.0f;
  sensor_ok = false;
  last_valid_depth_cm = 0.0f;
  last_valid_stage = "NORMAL";
  active_stage = "NORMAL";

  // Restore a high-water alarm that was active before the restart.
  prefs.begin("bahawatch", false);
  saved_stage = prefs.getString("stage", "NORMAL");
  saved_depth_cm = prefs.getFloat("depth", 0.0f);
  if (isHighWaterStage(saved_stage)) {
    last_valid_stage = saved_stage;
    active_stage = saved_stage;
    last_valid_depth_cm = saved_depth_cm;
    startHold();
    Serial.print("[BOOT] Restored high-water alarm: ");
    Serial.println(saved_stage);
  }

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  last_wifi_attempt_ms = millis();

  last_sense_ms = millis();
  last_upload_ms = millis();

  Serial.println("[BOOT] BahaWatch-CSF ESP32 node ready (first valid upload rate = 0.0)");
}

void loop() {
  unsigned long now_ms = millis();

  maintainWifi(now_ms);

  // Demo aid: type r in the Serial Monitor to imitate a power blink.
  if (Serial.available() && Serial.read() == 'r') {
    Serial.println("[DEMO] Restarting...");
    delay(100);
    ESP.restart();
  }

  // Sense every 2 s. The 30 s upload shares this fresh sample so the rate is
  // computed from the actual elapsed milliseconds between valid upload ticks.
  if (now_ms - last_sense_ms >= SENSE_INTERVAL_MS) {
    last_sense_ms = now_ms;
    takeSensorSample(now_ms);

    if (now_ms - last_upload_ms >= UPLOAD_INTERVAL_MS) {
      last_upload_ms = now_ms;
      handleUploadTick(now_ms);
    }
  }

  // Always run outputs (even while Wi-Fi is down) with non-blocking patterns.
  updateAlarmOutputs(now_ms);
}