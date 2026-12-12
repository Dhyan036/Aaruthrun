/* ------------------------------------------------------------------
 *  Servo test on Arduino Mega, pin 39.
 *
 *  This sketch uses NO Servo library and NO timer.  It makes the
 *  50 Hz pulse by hand, so nothing in a library or a timer can stop it.
 *
 *  At power-up it sweeps 0 -> 180 -> 90 by itself, so you see movement
 *  even if the serial link is wrong.
 *
 *  Then type an angle in the Serial Monitor (115200 baud) and press
 *  Enter:  90
 *
 *  Wiring:  servo orange/white -> pin 39
 *           servo brown/black  -> GND
 *           servo red          -> 5 V supply (its own supply if it is
 *                                 a metal-gear servo)
 *           servo supply GND   -> Mega GND   (must be common)
 *
 *  This sketch replaces the firmware on the board while it runs.
 *  The GRBL image is saved in backups/mega_grbl_1.2h_flash_20261211.hex.
 * ------------------------------------------------------------------ */

#define SERVO_PIN 39

/* Pulse width in microseconds for 0 deg and 180 deg.  Most servos
 * accept 500..2500 us.  Change these two numbers if the servo buzzes
 * at the ends or does not reach the full angle. */
static const int US_MIN = 500;
static const int US_MAX = 2500;

static int gAngle = 90;

/* One pulse, then a short pause: about 50 Hz refresh. */
static void holdAngle(int deg, unsigned long ms) {
  if (deg < 0) deg = 0;
  if (deg > 180) deg = 180;
  int us = US_MIN + (int)((long)(US_MAX - US_MIN) * deg / 180);

  unsigned long start = millis();
  while (millis() - start < ms) {
    digitalWrite(SERVO_PIN, HIGH);
    delayMicroseconds(us);
    digitalWrite(SERVO_PIN, LOW);
    delay(19);
  }
}

/* Read a number without waiting.  Letters are ignored, so a monitor
 * that sends "OPEN" or CR LF cannot confuse it. */
static void pollSerial() {
  static char buf[8];
  static uint8_t n = 0;

  while (Serial.available() > 0) {
    char c = (char)Serial.read();

    if (c == '\r' || c == '\n') {
      if (n > 0) {
        buf[n] = '\0';
        int a = atoi(buf);
        n = 0;
        if (a >= 0 && a <= 180) {
          gAngle = a;
          Serial.print("angle ");
          Serial.println(a);
        } else {
          Serial.println("err: use 0..180");
        }
      }
      continue;
    }

    if (c >= '0' && c <= '9' && n < sizeof(buf) - 1) {
      buf[n++] = c;
    }
  }
}

void setup() {
  pinMode(SERVO_PIN, OUTPUT);
  digitalWrite(SERVO_PIN, LOW);

  Serial.begin(115200);
  Serial.println();
  Serial.println("servo test: pin 39");
  Serial.println("type an angle 0..180 and press Enter");

  Serial.println("sweep 0");
  holdAngle(0, 700);
  Serial.println("sweep 180");
  holdAngle(180, 700);
  Serial.println("sweep 90");
  holdAngle(90, 700);
  Serial.println("ready");
}

void loop() {
  pollSerial();
  holdAngle(gAngle, 40);
}
