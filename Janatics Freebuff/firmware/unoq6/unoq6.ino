/*
 * UNO Q 7-axis stepper + valve controller (STM32U585 / arduino:zephyr:unoq)
 * ======================================================================
 * Fallback step/dir engine for the seven stepper drivers, driven from Linux
 * over the Arduino Router Bridge (MessagePack-RPC).  The Linux side runs
 * `bridge/unoq_motion_bridge.py`, which speaks GRBL to the JANATICS HMI.
 *
 * Firmware version: 2.4  (see `version()`)
 *
 * Changes in 2.4
 *   - the built-in LED of the UNO Q shows the machine status, so a link loss
 *     or an error is visible without the HMI:
 *       0 = off, 1 = heartbeat (links up, idle), 2 = fast blink (working),
 *       3 = triple blink (error or a board link lost).
 *     The HMI sets it with `M42 P30 S<mode>`; the sketch runs the pattern.
 *     Seen on the bridge as `set_led(mode)`.
 *
 * Changes in 2.3
 *   - the relay module is an 8-channel board on D2..D9 and its inputs are
 *     ACTIVE LOW: a HIGH level releases the relay, a LOW level pulls it in.
 *     `RELAY_ACTIVE_LOW = true` holds the coils off at power-up and on reset.
 *   - because D2..D9 now carry the relays, the fallback step engine moved
 *     off those pins (X STEP D14, Y STEP D15, A STEP D16, Z DIR D17,
 *     A DIR D18).  The steppers run on the Marlin / GRBL boards anyway.
 *   - the three hardware PWM pins D3 D5 D6 are relay pins now, so PWM is
 *     off (N_PWM 0): `set_pwm()` answers "err" and can never move a relay.
 *
 * Changes in 2.2
 *   - 5 relay channels (A1 A2 A3 D40 D41, active HIGH) and 3 hardware PWM
 *     channels (D3 D5 D6, 8-bit, 500 Hz) for the UNO Q relay board and PWM
 *     driver.  In the JANATICS cell the steppers are driven by the Marlin /
 *     MKS board, so the three PWM pins hold no motion signal.  The fallback
 *     step engine still runs 7 axes: X DIR, Y DIR and Z STEP moved to the
 *     spare JMISC pins D37 D38 D39 to free D3 D5 D6.
 *
 * Changes in 2.1
 *   - every RPC method is registered with `Bridge.provide_safe`, so the
 *     callbacks run in the main loop context.  `Bridge.provide` callbacks run
 *     in the Bridge thread, where `digitalWrite()` / `delayMicroseconds()` are
 *     not safe (see the Arduino UNO Q Bridge documentation).
 *   - the step engine is non-blocking, like `mega6`: `loop()` paces the STEP
 *     pulses from `micros()`, so `status()` is answered during a move and a
 *     homing cycle.  Up to MAX_CATCHUP overdue steps run in one pass, because
 *     a `loop()` pass costs about 1 ms (the Bridge safe hook sleeps 1 ms
 *     whenever no RPC request waits).
 *   - `home(mask)` now homes exactly the axes in the mask.  Version 2.0 threw
 *     the mask away and homed every wired axis.
 *   - rate is clamped to MAX_RATE, and `stop()` also aborts homing.
 *
 * Axes / motor slots:  X  Y  Z  A  B  C  U
 *
 * Default wiring (edit the pin table below to match your drivers):
 *   slot  STEP  DIR
 *   X     D2    D37
 *   Y     D4    D38
 *   Z     D39   D7
 *   A     D8    D9
 *   B     D10   D11
 *   C     D12   D13
 *   U     A4    A5      (A4 = D18, A5 = D19)
 *   ENABLE (common, active LOW): A0
 *   LIMIT  X Y Z A B C U  (active LOW): D30 D31 D32 D33 D34 D35 D36
 *   VALVE OUT 0..7 (active HIGH)     : D22 D23 D24 D25 D26 D27 D28 D29
 *   RELAY 0..7    (active LOW)       : D2 D3 D4 D5 D6 D7 D8 D9
 *   PWM            (none on 2.3)     : D3 D5 D6 are relay pins now
 *
 * Pins D22..D24 are on JSPI, D25..D41 on JMISC.  They are plain GPIO when
 * SPI2 is not used.  There is no servo output on this engine; the 7-ball gate
 * belongs to the Mega sketch.
 *
 * Bridge methods exposed to Linux:
 *   mv_steps(x,y,z,a,b,c,u,rate,accel) -> "ok" | "busy" | "err"
 *   status()      -> "IDLE <x,y,z,a,b,c,u> <pins>" | "MOVING ..." | "HOMING ..."
 *   zero()        -> "ok" | "busy"   (set all step counters to 0)
 *   stop()        -> "ok"    (abort motion or homing)
 *   enable(bool)  -> "ok"
 *   limits()      -> "x,y,z,a,b,c,u"  (1 = switch triggered)
 *   set_output(idx,on) -> "ok" | "err"
 *   outputs()     -> "0,1,0,..."  (eight states)
 *   set_relay(idx,on)  -> "ok" | "err"   (idx 0..7, active LOW hardware)
 *   set_led(mode)      -> "ok"   (0 off, 1 heartbeat, 2 working, 3 error)
 *   set_pwm(idx,value) -> "err"     (no PWM channel on 2.3)
 *   home(mask)    -> "ok" | "busy"  (home the axes in the mask)
 *   version()     -> "unoq6 2.3 axes=7 out=8 relay=8 pwm=0 limits=0x.."
 *
 * Units are STEPS on the wire; mm/deg conversion lives in the bridge.
 */

#include "Arduino_RouterBridge.h"

#define N_AXES 7
#define N_OUT 8
#define N_RELAY 8
#define N_PWM 0
#define FW_VERSION "2.4"

/* The relays own D2..D9, so the fallback step engine keeps off that range.
   In this cell the steppers are driven by the Marlin / GRBL boards, so
   nothing is wired to these pins. */
static const uint8_t STEP_PINS[N_AXES] = {D14, D15, D39, D16, D10, D12, A4};
static const uint8_t DIR_PINS[N_AXES]  = {D37, D38, D17, D18, D11, D13, A5};

static const int EN_PIN = A0;
static const bool EN_ACTIVE_LOW = true;

/* bit i of LIMIT_WIRED_MASK = axis i has a switch. Keep 0 until wired. */
static const uint8_t LIMIT_PINS[N_AXES] = {D30, D31, D32, D33, D34, D35, D36};
static const uint8_t LIMIT_WIRED_MASK = 0x00;
static const bool LIMIT_ACTIVE_LOW = true;

static const uint8_t OUT_PINS[N_OUT] = {D22, D23, D24, D25, D26, D27, D28, D29};
static const bool OUT_ACTIVE_LOW = false;

/* Relay module: 8 channels on D2..D9.  The inputs are ACTIVE LOW, so a HIGH
   level releases the relay and a LOW level pulls it in.  Edit this table to
   match your wiring; the HMI pin tags in machine.yaml name the channels. */
static const uint8_t RELAY_PINS[N_RELAY] = {D2, D3, D4, D5, D6, D7, D8, D9};
static const bool RELAY_ACTIVE_LOW = true;
/* PWM is off on 2.3: the three hardware PWM pins D3 D5 D6 belong to the
   relay module now.  The guards below keep the code valid with N_PWM 0. */
#if N_PWM > 0
static const uint8_t PWM_PINS[N_PWM] = {D3, D5, D6};
#endif

static const int8_t AXIS_HOME_DIR[N_AXES] = {-1, -1, -1, -1, 1, -1, -1};
static const uint16_t HOME_SEEK_RATE = 500;
static const uint16_t HOME_APPROACH_RATE = 120;
static const long HOME_PULLOFF_STEPS = 160;
static const long HOME_MAX_STEPS = 400000;
static const long HOME_APPROACH_MAX = 2000;

static const uint8_t STEP_PULSE_US = 3;
static const uint8_t MAX_CATCHUP = 8;            /* steps per loop pass */
static const uint32_t MAX_RATE = 8000;           /* steps/s ceiling */
static const uint32_t DEFAULT_RATE = 2000;
static const uint32_t DEFAULT_ACCEL = 6000;      /* steps/s^2 */

static const char AXIS_LETTERS[N_AXES + 1] = "XYZABCU";

/* ---- state --------------------------------------------------------- */
/* Every RPC method is registered with provide_safe, so the handlers and
   loop() run on the same thread: no lock is needed for these values. */
static long g_pos[N_AXES];
static long g_tgt[N_AXES];
static long g_abs_delta[N_AXES];
static int8_t g_dir_sign[N_AXES];
static long g_acc[N_AXES];
static long g_total = 0;        /* steps of the fastest axis */
static long g_index = 0;
static uint32_t g_base_us = 500;
static uint32_t g_ramp = 1;     /* acceleration length in steps */
static uint32_t g_rate = DEFAULT_RATE;
static uint32_t g_accel = DEFAULT_ACCEL;
static unsigned long g_next_us = 0;
static bool g_pending = false;
static bool g_moving = false;
static bool g_stop = false;

static bool g_out[N_OUT];
static bool g_relay[N_RELAY];
static uint16_t g_pwm[N_PWM > 0 ? N_PWM : 1];

/* ---- homing state -------------------------------------------------- */
static bool g_homing = false;
static uint8_t g_home_mask = 0;
static int8_t g_home_axis = -1;
static uint8_t g_home_phase = 0;   /* 0 seek, 1 pull off, 2 slow approach */
static long g_home_steps = 0;
static uint32_t g_home_rate_us = 2000;
static unsigned long g_home_next_us = 0;

static unsigned long g_nap_ms = 0;

/* ------------------------------------------------------------------ */
/*  hardware                                                           */
/* ------------------------------------------------------------------ */

static inline void pulse(uint8_t i) {
  digitalWrite(STEP_PINS[i], HIGH);
  delayMicroseconds(STEP_PULSE_US);
  digitalWrite(STEP_PINS[i], LOW);
}

static void setEnable(bool on) {
  digitalWrite(EN_PIN, EN_ACTIVE_LOW ? (on ? LOW : HIGH) : (on ? HIGH : LOW));
}

static bool limitHit(uint8_t i) {
  if (i >= N_AXES) return false;
  if (!(LIMIT_WIRED_MASK & (1u << i))) return false;
  int v = digitalRead(LIMIT_PINS[i]);
  return LIMIT_ACTIVE_LOW ? (v == LOW) : (v == HIGH);
}

static void setOut(uint8_t idx, bool on) {
  if (idx >= N_OUT) return;
  g_out[idx] = on;
  digitalWrite(OUT_PINS[idx], OUT_ACTIVE_LOW ? (on ? LOW : HIGH) : (on ? HIGH : LOW));
}

static void setRelay(uint8_t idx, bool on) {
  if (idx >= N_RELAY) return;
  g_relay[idx] = on;
  digitalWrite(RELAY_PINS[idx], RELAY_ACTIVE_LOW ? (on ? LOW : HIGH) : (on ? HIGH : LOW));
}

/* ---- status LED --------------------------------------------------- */
/* The built-in LED of the UNO Q is active LOW.  The HMI picks one of four
   modes and the sketch runs the pattern, so it keeps blinking while the
   HMI is busy and it also shows a link loss. */
static const bool LED_ACTIVE_LOW = true;
static uint8_t g_led_mode = 1;          /* heartbeat after boot */

static void ledWrite(bool on) {
  digitalWrite(LED_BUILTIN, LED_ACTIVE_LOW ? (on ? LOW : HIGH) : (on ? HIGH : LOW));
}

static void ledEngine() {
  uint32_t t = millis();
  bool on = false;
  switch (g_led_mode) {
    case 0:  on = false; break;                                   /* off */
    case 1:  on = (t % 2000) < 60; break;                         /* heartbeat */
    case 2:  on = (t % 200) < 100; break;                         /* working */
    case 3:  on = (t % 1500) < 120 ||                             /* error: */
                  (t % 1500) >= 240 && (t % 1500) < 360 ||        /* three   */
                  (t % 1500) >= 480 && (t % 1500) < 600;          /* blinks  */
             break;
    default: on = false; break;
  }
  ledWrite(on);
}

static void setPwm(uint8_t idx, uint16_t value) {
  if (idx >= N_PWM) return;
  g_pwm[idx] = (value > 255) ? 255 : value;
#if N_PWM > 0
  analogWrite(PWM_PINS[idx], g_pwm[idx]);   /* hardware PWM, 500 Hz, 0..255 */
#endif
}

/* ------------------------------------------------------------------ */
/*  step engine (called every loop, never blocks)                      */
/* ------------------------------------------------------------------ */

static void finishMove() {
  g_moving = false;
  for (uint8_t i = 0; i < N_AXES; i++) g_tgt[i] = g_pos[i];
}

static void startMove() {
  g_total = 0;
  for (uint8_t i = 0; i < N_AXES; i++) {
    long delta = g_tgt[i] - g_pos[i];
    g_dir_sign[i] = (delta >= 0) ? 1 : -1;
    g_abs_delta[i] = (delta < 0) ? -delta : delta;
    g_acc[i] = 0;
    if (g_abs_delta[i] > g_total) g_total = g_abs_delta[i];
    digitalWrite(DIR_PINS[i], delta >= 0 ? HIGH : LOW);
  }
  if (g_total == 0) {
    finishMove();
    return;
  }

  uint32_t rate = g_rate ? g_rate : DEFAULT_RATE;
  if (rate > MAX_RATE) rate = MAX_RATE;
  g_base_us = 1000000UL / rate;
  if (g_base_us < 60UL) g_base_us = 60UL;   /* about 3 us per pulse */

  /* Ramp length in STEPS from the acceleration: steps = v^2 / (2a). */
  uint32_t accel = g_accel ? g_accel : DEFAULT_ACCEL;
  uint32_t ramp = (uint32_t)(((uint64_t)rate * (uint64_t)rate) / (2ULL * accel));
  if (ramp > (uint32_t)(g_total / 2)) ramp = (uint32_t)(g_total / 2);
  if (ramp < 1) ramp = 1;
  g_ramp = ramp;

  g_index = 0;
  g_stop = false;
  g_next_us = micros();
  g_moving = true;
}

/* Step period at index k: base period plus a ramp at both ends.  The product
   is 64-bit because boost * ramp can pass 2^32 on a very long, slow move. */
static uint32_t intervalFor(long k) {
  uint32_t boost = g_base_us * 3UL / 2UL;   /* up to 250 % slower at the ends */
  uint32_t extra = 0;
  if (k < (long)g_ramp) {
    extra = (uint32_t)((uint64_t)boost * (uint32_t)(g_ramp - k) / g_ramp);
  } else if (k > g_total - (long)g_ramp) {
    extra = (uint32_t)((uint64_t)boost * (uint32_t)(k - (g_total - g_ramp)) / g_ramp);
  }
  return g_base_us + extra;
}

/* One Bresenham tick: pulse every axis that is due on this step. */
static void emitTick() {
  for (uint8_t i = 0; i < N_AXES; i++) {
    if (g_abs_delta[i] == 0) continue;
    g_acc[i] += g_abs_delta[i];
    if (g_acc[i] >= g_total) {
      g_acc[i] -= g_total;
      pulse(i);
      g_pos[i] += g_dir_sign[i];
    }
  }
  g_index++;
}

static void stepEngine() {
  if (!g_moving) return;

  unsigned long now = micros();
  if ((long)(now - g_next_us) < 0) return;

  /* loop() costs about 1 ms per pass (the Bridge safe hook sleeps when no
     request is waiting), so one step per pass cannot reach a fast rate.
     Emit every step that is already due, up to a small burst limit. */
  for (uint8_t n = 0; n < MAX_CATCHUP; n++) {
    if (g_stop || g_index >= g_total) {
      finishMove();
      return;
    }
    g_next_us += intervalFor(g_index);
    emitTick();
    now = micros();
    if ((long)(now - g_next_us) < 0) return;
  }

  /* Still behind after the burst limit: drop the backlog, so the axis keeps
     its rate instead of jumping when the thread was held up for long. */
  g_next_us = micros();
}

/* ------------------------------------------------------------------ */
/*  homing engine (non-blocking)                                       */
/* ------------------------------------------------------------------ */

static void pulseStep(uint8_t i, int8_t dir) {
  digitalWrite(DIR_PINS[i], dir > 0 ? HIGH : LOW);
  pulse(i);
  g_pos[i] += dir;
}

static void homeAbort() {
  g_homing = false;
  g_home_mask = 0;
  g_home_axis = -1;
  g_home_phase = 0;
}

static void homeEngine() {
  if (!g_homing) return;

  if (g_stop) {
    homeAbort();
    g_stop = false;
    return;
  }

  if (g_home_axis < 0) {
    uint8_t i = 0;
    while (i < N_AXES && !(g_home_mask & (1u << i))) i++;
    if (i >= N_AXES) {
      g_homing = false;
      g_home_mask = 0;
      return;
    }
    g_home_axis = (int8_t)i;
    g_home_phase = 0;
    g_home_steps = 0;
    g_home_rate_us = 1000000UL / HOME_SEEK_RATE;
    g_home_next_us = micros();
    return;
  }

  uint8_t i = (uint8_t)g_home_axis;
  unsigned long now = micros();
  if ((long)(now - g_home_next_us) < 0) return;
  g_home_next_us += g_home_rate_us;

  if (g_home_phase == 0) {                 /* seek toward the switch */
    if (limitHit(i)) {
      g_home_phase = 1;
      g_home_steps = 0;
      return;
    }
    if (g_home_steps >= HOME_MAX_STEPS) {
      homeAbort();      /* switch not found: stop and leave the counter as is */
      return;
    }
    pulseStep(i, AXIS_HOME_DIR[i]);
    g_home_steps++;
    return;
  }

  if (g_home_phase == 1) {                 /* leave the switch */
    pulseStep(i, (int8_t)-AXIS_HOME_DIR[i]);
    g_home_steps++;
    if (!limitHit(i) || g_home_steps >= HOME_PULLOFF_STEPS) {
      g_home_phase = 2;
      g_home_steps = 0;
      g_home_rate_us = 1000000UL / HOME_APPROACH_RATE;
    }
    return;
  }

  /* phase 2: slow approach back onto the switch */
  if (limitHit(i)) {
    g_pos[i] = 0;
    g_tgt[i] = 0;
    g_home_mask &= (uint8_t)~(1u << i);
    g_home_axis = -1;
    g_home_phase = 0;
    return;
  }
  if (g_home_steps >= HOME_APPROACH_MAX) {
    homeAbort();      /* pull-off failed: stop, do not zero the counter */
    return;
  }
  pulseStep(i, AXIS_HOME_DIR[i]);
  g_home_steps++;
}

/* ------------------------------------------------------------------ */
/*  Bridge RPC handlers (run in loop context via provide_safe)         */
/* ------------------------------------------------------------------ */

static String rpc_mv(long x, long y, long z, long a, long b, long c, long u,
                     long rate, long accel) {
  if (g_moving || g_pending || g_homing) return "busy";
  g_tgt[0] = x; g_tgt[1] = y; g_tgt[2] = z;
  g_tgt[3] = a; g_tgt[4] = b; g_tgt[5] = c;
  g_tgt[6] = u;
  if (rate > 0) g_rate = (rate > (long)MAX_RATE) ? MAX_RATE : (uint32_t)rate;
  if (accel > 0) g_accel = (uint32_t)accel;
  g_stop = false;
  g_pending = true;
  return "ok";
}

static String rpc_status() {
  String s = g_homing ? "HOMING " : (g_moving ? "MOVING " : "IDLE ");
  for (uint8_t i = 0; i < N_AXES; i++) {
    s += String(g_pos[i]);
    if (i < N_AXES - 1) s += ",";
  }
  s += " Pn:";
  for (uint8_t i = 0; i < N_AXES; i++) {
    if (limitHit(i)) s += AXIS_LETTERS[i];
  }
  return s;
}

static String rpc_zero() {
  if (g_moving || g_pending || g_homing) return "busy";
  for (uint8_t i = 0; i < N_AXES; i++) { g_pos[i] = 0; g_tgt[i] = 0; }
  return "ok";
}

static String rpc_stop() {
  g_stop = true;
  g_pending = false;
  return "ok";
}

static String rpc_enable(bool on) {
  setEnable(on);
  return "ok";
}

static String rpc_limits() {
  String s;
  for (uint8_t i = 0; i < N_AXES; i++) {
    s += limitHit(i) ? "1" : "0";
    if (i < N_AXES - 1) s += ",";
  }
  return s;
}

static String rpc_set_output(int idx, bool on) {
  if (idx < 0 || idx >= N_OUT) return "err";
  setOut((uint8_t)idx, on);
  return "ok";
}

static String rpc_set_relay(int idx, bool on) {
  if (idx < 0 || idx >= N_RELAY) return "err";
  setRelay((uint8_t)idx, on);
  return "ok";
}

static String rpc_set_pwm(int idx, int value) {
  if (idx < 0 || idx >= N_PWM) return "err";
  if (value < 0) value = 0;
  if (value > 255) value = 255;
  setPwm((uint8_t)idx, (uint16_t)value);
  return "ok";
}

static String rpc_set_led(int mode) {
  if (mode < 0) mode = 0;
  if (mode > 3) mode = 3;
  g_led_mode = (uint8_t)mode;
  ledEngine();
  return "ok";
}

static String rpc_outputs() {
  String s;
  for (uint8_t i = 0; i < N_OUT; i++) {
    s += g_out[i] ? "1" : "0";
    if (i < N_OUT - 1) s += ",";
  }
  return s;
}

static String rpc_home(long mask) {
  if (g_moving || g_pending || g_homing) return "busy";
  uint8_t wired = (uint8_t)(mask & LIMIT_WIRED_MASK);
  if (wired == 0) {
    /* No switch wired: soft home, the counters become the datum. */
    for (uint8_t i = 0; i < N_AXES; i++) { g_pos[i] = 0; g_tgt[i] = 0; }
    return "ok";
  }
  g_home_mask = wired;
  g_home_axis = -1;
  g_home_phase = 0;
  g_stop = false;
  g_homing = true;
  return "ok";
}

static String rpc_version() {
  return String("unoq6 ") + FW_VERSION + " axes=" + String(N_AXES) +
         " out=" + String(N_OUT) + " relay=" + String(N_RELAY) +
         " pwm=" + String(N_PWM) + " limits=0x" +
         String((int)LIMIT_WIRED_MASK, HEX);
}

/* ------------------------------------------------------------------ */

void setup() {
  for (uint8_t i = 0; i < N_AXES; i++) {
    pinMode(STEP_PINS[i], OUTPUT);
    pinMode(DIR_PINS[i], OUTPUT);
    digitalWrite(STEP_PINS[i], LOW);
    digitalWrite(DIR_PINS[i], LOW);
    if (LIMIT_WIRED_MASK & (1u << i)) {
      pinMode(LIMIT_PINS[i], LIMIT_ACTIVE_LOW ? INPUT_PULLUP : INPUT);
    }
  }
  for (uint8_t i = 0; i < N_OUT; i++) {
    pinMode(OUT_PINS[i], OUTPUT);
    setOut(i, false);            /* valves off at power-up */
  }
  for (uint8_t i = 0; i < N_RELAY; i++) {
    pinMode(RELAY_PINS[i], OUTPUT);
    setRelay(i, false);          /* relays off at power-up */
  }
  for (uint8_t i = 0; i < N_PWM; i++) {
    /* No pinMode here: analogWrite() sets up the PWM pin on this core. */
    setPwm(i, 0);
  }
  pinMode(LED_BUILTIN, OUTPUT);
  g_led_mode = 1;
  ledWrite(false);             /* LED off until loop() starts the pattern */
  pinMode(EN_PIN, OUTPUT);
  setEnable(true);
  for (uint8_t i = 0; i < N_AXES; i++) { g_pos[i] = 0; g_tgt[i] = 0; }

  Bridge.begin();
  /* provide_safe: the callbacks touch pins, so they must run in loop(). */
  Bridge.provide_safe("mv_steps", rpc_mv);
  Bridge.provide_safe("status", rpc_status);
  Bridge.provide_safe("zero", rpc_zero);
  Bridge.provide_safe("stop", rpc_stop);
  Bridge.provide_safe("enable", rpc_enable);
  Bridge.provide_safe("limits", rpc_limits);
  Bridge.provide_safe("set_output", rpc_set_output);
  Bridge.provide_safe("set_relay", rpc_set_relay);
  Bridge.provide_safe("set_led", rpc_set_led);
  Bridge.provide_safe("set_pwm", rpc_set_pwm);
  Bridge.provide_safe("outputs", rpc_outputs);
  Bridge.provide_safe("home", rpc_home);
  Bridge.provide_safe("version", rpc_version);
}

void loop() {
  if (g_pending && !g_moving && !g_homing) {
    g_pending = false;
    startMove();
  }
  stepEngine();
  homeEngine();
  ledEngine();

  /* The sketch thread may outrank the Bridge thread.  If it does, the router
     socket is not read and status calls time out during a long move, so give
     the CPU away: a 1 ms nap every 250 ms costs under 1 % of the move time.
     Re-anchor the step schedule so no burst of catch-up steps follows. */
  if (g_moving || g_homing) {
    if (millis() - g_nap_ms >= 250) {
      g_nap_ms = millis();
      delay(1);
      g_next_us = micros();
      g_home_next_us = micros();
    }
  } else {
    g_nap_ms = millis();
    delay(1);
  }
}
