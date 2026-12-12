# JANATICS cell firmware

Two sketches drive the seven stepper drivers of the cell and the pneumatic
valves. Use **one** of them:

| Sketch | Board | When |
| :--- | :--- | :--- |
| `mega6/mega6.ino` | Arduino Mega 2560 | **Default.** 7 step/dir drivers, 8 valve outputs, servo gate, limit switches. |
| `unoq6/unoq6.ino` | UNO Q MCU (STM32U585, `arduino:zephyr:unoq`) | Fallback when no Mega is on USB. Motion and valves. No servo. |

The UNO Q Linux side runs `bridge/unoq_motion_bridge.py`. It speaks GRBL to
the HMI and the short line protocol below to the board.

---

## 1. Wiring (Mega 2560)

| Function | Pin | Note |
| :--- | :--- | :--- |
| X STEP / DIR | D2 / D3 | `transfer_x` |
| Y STEP / DIR | D4 / D5 | `dispenser_arm` |
| Z STEP / DIR | D6 / D7 | `ball_distancer` |
| A STEP / DIR | D8 / D9 | `gripper_y` |
| B STEP / DIR | D10 / D11 | `gripper_z` |
| C STEP / DIR | D12 / D13 | `pick_place_arm` |
| U STEP / DIR | A4 / A5 | `rail_2_x` |
| Driver ENABLE (all) | A0 | active LOW, joined to every driver `ENA` |
| Valve out 0 | D22 | inner ring shift cylinder |
| Valve out 1 | D23 | gripper jaw |
| Valve out 2 | D24 | press cylinder |
| Valve out 3 | D25 | diverter cylinder |
| Valve out 4 | D26 | accept push cylinder |
| Valve out 5 | D27 | reject push cylinder |
| Output 6 | D28 | inspection LED (MOSFET) |
| Output 7 | D29 | spare |
| Servo gate | D44 | 7-ball release servo, 15 deg closed / 95 deg open |
| Limit X Y Z A B C U | D30 … D36 | active LOW, `INPUT_PULLUP`. Off until `LIMIT_WIRED_MASK` is set |

Rules:

- Common ground between the Mega, the driver signal side and the relay board.
- The valves switch **24 V** through a relay/MOSFET board. Never wire a valve
  coil to a Mega pin.
- Keep the hardware E-stop in the 24 V loop. It must cut driver and valve
  power without the firmware.
- Step/dir drivers: set the driver micro-step to match `steps_per_mm` in
  `backend/config/machine.yaml` (80 steps/mm at the default).

The same pin table is in `backend/config/machine.yaml`:
`pin_tag: MEGA_OUT_D..` for the valves and `MEGA_SERVO_D44` for the servo.

---

## 1a. Limit switches on the Mega as fitted (GRBL 1.2h)

The Mega on the robot runs GRBL `1.2h.20220109` with `[AXS:6:XYZABC]`, not the
`mega6` sketch. The two limit inputs we need today are:

| Axis | Mega pin | ATmega port | Note |
| :--- | :--- | :--- | :--- |
| X (J1) | D53 | PORTB bit 0 | also the ISP `SS` pin |
| Y (J2) | D51 | PORTB bit 2 | also the ISP `MOSI` pin |

Status, measured 2026-12-12:

- The pins come from the robot wiring, not from a GRBL reply. `Pn:` never
changed during the pin tests (three runs, one pin at a time, pin to GND), and
the stock `grbl-Mega-5X` limit pins (D3, D2, D14, D15, D18, D19, D42, D40, D44,
A5, A3, A4) gave nothing either.
- So the limit map inside this Mega build is **not proven**. `$21=0` and
`$22=0`, so hard limits and homing are off. Until `cpu_map.h` is edited to
`MIN_LIMIT_PORT_0 PORTB` / `MIN_LIMIT_BIT_0 0` and
`MIN_LIMIT_PORT_1 PORTB` / `MIN_LIMIT_BIT_1 2`, rebuilt and flashed, GRBL does
not read D53 or D51. No flash was done.

---

## 1b. Wiring (UNO Q MCU, `unoq6`)

The UNO Q uses its own STM32 pins. The numbers below are the Arduino pin names
of the board, so they go straight into the sketch.

| Function | Pin | Note |
| :--- | :--- | :--- |
| X STEP / DIR | D14 / D37 | `transfer_x` (unused: Mega drives the motors) |
| Y STEP / DIR | D15 / D38 | `dispenser_arm` (unused) |
| Z STEP / DIR | D39 / D17 | `ball_distancer` (unused) |
| A STEP / DIR | D16 / D18 | `gripper_y` (unused) |
| B STEP / DIR | D10 / D11 | `gripper_z` (unused) |
| C STEP / DIR | D12 / D13 | `pick_place_arm` (unused) |
| U STEP / DIR | A4 / A5 | `rail_2_x` (unused) |
| Driver ENABLE (all) | A0 | active LOW, joined to every driver `ENA` |
| Relay module 0..7 | D2 … D9 | 8-channel module, inputs **active LOW** |
| Valve out 0..7 | D22 … D29 | D22..D24 on JSPI, D25..D29 on JMISC |
| Limit X Y Z A B C U | D30 … D36 | JMISC, active LOW, off until `LIMIT_WIRED_MASK` is set |

The relay module sets the pin map: a **HIGH** level releases a relay, a **LOW**
level pulls it in. `RELAY_ACTIVE_LOW = true` holds every coil off at power-up
and after a reset. `M42 P10` … `M42 P17` selects relay 0..7.

The three hardware PWM pins D3, D5 and D6 are relay pins now, so PWM is off
(`N_PWM 0`) and `set_pwm()` answers `err`.

Rules:

- The STM32 pins are **3.3 V**. Put a level shifter or an opto board between
the MCU and any 5 V driver input.
- There is **no servo pin** on this engine. `M280` is ignored by the bridge and
logs a warning. Use the Mega for the 7-ball gate.
- `JSPI` (D22..D24) carries SPI2. The pins are plain GPIO here because the
sketch does not start SPI.
- Common ground between the UNO Q, the driver signal side and the relay board.

## 2. Flash

```bash
arduino-cli core install arduino:avr
arduino-cli lib install Servo
arduino-cli compile --fqbn arduino:avr:mega firmware/mega6
arduino-cli upload  --fqbn arduino:avr:mega -p /dev/ttyACM0 firmware/mega6
```

On the UNO Q (needs the `arduino:zephyr:unoq` core, the router sketch system and
the `Arduino_RouterBridge` library):

```bash
arduino-cli lib install Arduino_RouterBridge   # 2.1 uses provide_safe
cd /home/arduino/janatics/firmware/unoq6
arduino-cli compile --fqbn arduino:zephyr:unoq .
arduino-cli upload  --fqbn arduino:zephyr:unoq .   # upload over the internal SWD link
```

Do not pass `-p` for the UNO Q. The upload goes over the internal link to the
STM32; with a network port, `arduino-cli` asks for the board password.

A direct `arduino-cli upload` does **not** survive a board reboot: on boot the
UNO Q loads the sketch of the App, and an older `sketch.ino` takes over. Copy
the sketch into the App as well, then a reboot keeps the new build:

```bash
cp /home/arduino/janatics/firmware/unoq6/unoq6.ino \
   /home/arduino/ArduinoApps/janatics/sketch/sketch.ino
```

Symptom when this is missing: the bridge answers `set_relay` / `set_output`
with `method ... not available (2)` and `M42` returns `error:20`.

### Status LED

The built-in LED of the UNO Q shows the machine status, so a link loss is
visible without the HMI. The sketch runs the blink pattern and the HMI sends
`M42 P30 S<mode>` (bridge: `set_led(mode)`):

| Mode | LED | Meaning |
| :--- | :--- | :--- |
| 0 | off | idle LED off |
| 1 | one short blink every 2 s | heartbeat: Marlin and GRBL are READY |
| 2 | fast blink | the machine is working |
| 3 | three blinks, then a pause | error, alarm, E-stop, or a board link lost |

The mode comes from `state_machine._sync_status_led()` and is resent every
10 s. The LED stays on mode 3 until you acknowledge the alarm and reset.

### UNO Q RPC methods (`unoq6` 2.1)

| Method | Reply |
| :--- | :--- |
| `mv_steps(x,y,z,a,b,c,u,rate,accel)` | `ok` / `busy` / `err` |
| `status()` | `IDLE` / `MOVING` / `HOMING` + `x,y,z,a,b,c,u` + `Pn:` |
| `zero()` | `ok` / `busy` |
| `stop()` | `ok` (stops a move or a homing cycle) |
| `enable(bool)` | `ok` |
| `limits()` | `x,y,z,a,b,c,u` (1 = switch hit) |
| `set_output(idx,on)` | `ok` / `err` |
| `outputs()` | eight states, comma separated |
| `home(mask)` | `ok` / `busy` (bit 0 = X … bit 6 = U) |
| `version()` | `unoq6 2.1 axes=7 out=8 limits=0x..` |

All methods are registered with `Bridge.provide_safe`, so they run in the
`loop()` context where `digitalWrite()` is safe. The step engine is
non-blocking: `loop()` paces the pulses from `micros()`, so `status()` answers
during a move. Homing runs in the same place, and `home(mask)` homes only the
axes in the mask.

---

## 3. Bench test, no HMI

1. Power the drivers but **disconnect the motors' load** (no belts, or jack
   the machine). Keep the E-stop in reach.
2. Connect the Mega by USB. Open a serial monitor at **115200** baud,
   line ending **Newline**.
3. Send these lines one by one and read the reply:

| Send | Expected reply | Meaning |
| :--- | :--- | :--- |
| `V` | `VER mega6 2.0 axes=7 out=8 limits=0x00` | firmware alive |
| `?` | `ST I 0 0 0 0 0 0 0 Pn:` | idle at zero |
| `E1` | `ok` | drivers enabled, motors hold |
| `MV 800 0 0 0 0 0 0 2000` | `ok` | X moves 800 steps (10 mm) forward |
| `?` | `ST I 800 0 ...` | X counter moved |
| `MV 0 0 0 0 0 0 0 2000` | `ok` | X back to zero |
| `S 4 1` | `ok` | accept cylinder ON |
| `S 4 0` | `ok` | accept cylinder OFF |
| `P` | `OUT 0 0 0 0 0 0 0 0` | all outputs off |
| `SV 95` / `SV 15` | `ok` | ball gate open / closed |
| `H 127` | `ok` | home. No switch wired: counters zero |
| `X` | `ok` | abort any move |
| `ZZZ` | `err` | bad line rejected |

4. Test each of the 7 axes the same way (`MV` word order is
   `X Y Z A B C U rate`). Check that the direction and the steps/mm are
   right: 800 steps must move 10 mm at 80 steps/mm.
5. Test the valves one by one with `S <index> 1` and `S <index> 0`.

## 4. Bench test with the bridge

```bash
python3 bridge/unoq_motion_bridge.py --mcu serial --serial /dev/ttyACM0 --verbose
# second terminal
python3 bridge/bench_test.py --port 8890
```

The bench test checks status, absolute and relative moves, `$$` settings,
feed hold, `M410`, `M42` output and `M280` servo.

With no hardware at all:

```bash
python3 bridge/unoq_motion_bridge.py --mock
python3 bridge/bench_test.py --mock
```

## 5. Line protocol (Mega)

One request, one reply, `\n` terminated, ASCII, units = STEPS.

| Request | Reply |
| :--- | :--- |
| `MV x y z a b c u f [acc]` | `ok` / `busy` / `err` |
| `?` | `ST I\|M\|H x y z a b c u Pn:XYZABCU` |
| `Z` | `ok` / `busy` |
| `X` | `ok` |
| `E1` / `E0` | `ok` |
| `S <0..7> <0\|1>` | `ok` / `err` |
| `P` | `OUT 0 1 …` (8 states) |
| `SV <0..180>` | `ok` / `err` |
| `H [mask]` | `ok` (1 = home, 127 = all axes) |
| `L` | `LK 1 0 …` (7 states) |
| `V` | `VER mega6 2.0 …` |

`Pn:` lists the limit switches that are tripped. `H` runs from `loop()`, so
`?` still answers while homing; the reply is `ST H`.

Homing: fast seek toward `AXIS_HOME_DIR`, pull off 160 steps, slow approach
back onto the switch, then set the axis counter to 0. A switch that never
triggers replies `ALARM 9`, a failed pull-off replies `ALARM 8`. The bridge
turns `ALARM n` into a HMI alarm. Set `LIMIT_WIRED_MASK` (bit 0 = X … bit 6
= U) only after the switches are mounted.

## 6. Safety behaviour in the firmware

- All valve outputs go LOW in `setup()`.
- The driver enable pin is active at boot, so the motors hold position.
- `X` aborts a move or a homing cycle at the next step slot.
- A missed or too long serial line replies `err` and is dropped; the buffer
  never overflows into the next command.
- Acceleration is a real trapezoid: ramp length = `rate² / (2·accel)` steps.

## 1c. Motor map (given by the cell owner, 2026-12-12)

| CAD joint / part | Board | Axis | Note |
| --- | --- | --- | --- |
| Revolute 48 (pick and place arm) | Marlin | X | revolute joint |
| Slider 46 (gripper cross carriage) | Marlin | Y | |
| Slider 44 (transfer rail 1) | GRBL (Mega) | X | |
| Slider 50 (rail 2) | GRBL (Mega) | Y | |
| Slider 45 (gripper up/down) | Marlin | Z | two motors, Z1 and Z2, turn together |
| Slider 47 (press) | GRBL (Mega) | valve, pin 2 (D24) | single solenoid, spring return |
| Ring dispenser | Marlin | E (extruder) | no body in the URDF |

Marlin board: `/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_AL03EGWB-if00-port0`,
250000 baud. It answers `M115` with `FIRMWARE_NAME:Marlin 2.1.3 (Dec  8 2026)`.
The ring dispenser has no endstop, so it stays out of `G28`.
