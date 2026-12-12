#!/usr/bin/env python3
"""GRBL-dialect motion bridge: JANATICS HMI  <->  7-axis stepper engine.

The HMI's `GrblController` connects with
    serial_port: socket://127.0.0.1:8890
(pyserial-asyncio supports socket:// URLs) and speaks plain GRBL 1.1.
This process answers that GRBL dialect and forwards real motion to the
stepper engine, which is one of:

  serial  Arduino Mega 2560 running `firmware/mega6` over USB serial
          (default; auto-detected on /dev/serial/by-id or /dev/ttyACM*)
  router  the UNO Q's own MCU running `firmware/unoq6` (Arduino Router RPC)
  mock    software simulation, for bench tests

`--mcu auto` (default) uses the Mega only when a serial port answers the
`?` -> `ST` handshake, and falls back to the UNO Q MCU engine otherwise.

Supported GRBL subset
    $H          home            -> home on the limit switches, or zero the
                                   step counters when no switch is wired
    $X          unlock alarm
    $$ / $I / $G / $#           settings / info dumps
    G90 G91 G92 G4              absolute / relative / offsets / dwell
    G0 G1 X.. Y.. Z.. A.. B.. C.. U.. F..   linear move (F in units/min)
    M42 P0..P7 S<0|255>         valve / MOSFET output on the MCU
    M42 P10..P17 S<0|255>       relay channel 0..7 (on above 127, active LOW
                                on the 8-channel module wired to D2..D9)
    M280 P<idx> S<deg>          servo angle (7-ball gate)
    M400 M410 M112 M5           wait / quickstop / e-stop / laser off
    ?           status -> <Idle|MPos:x,y,z,a,b,c,u|FS:0,0|Pn:X>
    !  ~  ^X    hold / resume / soft reset

Run mock (no MCU, for bench testing the HMI):
    python3 unoq_motion_bridge.py --mock
"""

from __future__ import annotations

import argparse
import asyncio
import glob
import logging
import math
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

AXIS_LETTERS = ("X", "Y", "Z", "A", "B", "C", "U")
N_AXES = len(AXIS_LETTERS)
AXIS_INDEX = {letter: i for i, letter in enumerate(AXIS_LETTERS)}
BANNER = "Grbl 1.1h ['$' for help]"

# M42 P-index families.  Kept in step with firmware/unoq6 and machine.yaml.
RELAY_BASE = 10
N_RELAY = 8
PWM_BASE = 20
N_PWM = 0          # the relay module owns D3 D5 D6, so there is no PWM now
LED_INDEX = 30     # M42 P30 S<mode>: 0 off, 1 heartbeat, 2 working, 3 error

log = logging.getLogger("unoq-bridge")


# --------------------------------------------------------------------------
#  MCU back-ends
# --------------------------------------------------------------------------
class Mcu:
    """Minimal interface the GRBL layer needs from the microcontroller."""

    def move(self, steps: list[int], rate_steps_s: int) -> str: ...
    def status(self) -> tuple[str, list[int], str]: ...
    def zero(self) -> None: ...
    def stop(self) -> None: ...
    def enable(self, on: bool) -> None: ...
    def limits(self) -> tuple[bool, ...]: ...
    def output(self, index: int, on: bool) -> None: ...
    def relay(self, index: int, on: bool) -> None: ...
    def pwm(self, index: int, value: int) -> None: ...
    def servo(self, degrees: int) -> None: ...
    def home(self, mask: int) -> None: ...
    def led(self, mode: int) -> None: ...


class RouterMcu(Mcu):
    """Talks to the sketch through the Arduino Router (MessagePack-RPC)."""

    def __init__(self, timeout: float = 5.0) -> None:
        from arduino.router_bridge import Bridge  # provided by arduino-router-bridge

        self._bridge = Bridge()
        self._bridge.connect(timeout=5)
        self._timeout = timeout
        self._lock = threading.Lock()

    # Bridge.call is blocking -> guard it with a lock so concurrent HMI
    # status polls and moves never interleave on the RPC socket.
    def _call(self, method: str, *args):
        with self._lock:
            return self._bridge.call(method, *args, timeout=self._timeout)

    def move(self, steps: list[int], rate_steps_s: int) -> str:
        return str(self._call("mv_steps", *steps, int(rate_steps_s), 0))

    def status(self) -> tuple[str, list[int], str]:
        raw = str(self._call("status")).strip()
        state = "H" if raw.startswith("HOMING") else ("M" if raw.startswith("MOVING") else "I")
        rest = raw.split(" ", 1)[1] if " " in raw else ""
        pins = ""
        if "Pn:" in rest:
            rest, pins = rest.split("Pn:", 1)
        pos = [int(float(v)) for v in rest.strip().split(",") if v.strip()][:N_AXES]
        pos += [0] * (N_AXES - len(pos))
        return state, pos, pins.strip()

    def zero(self) -> None:
        self._call("zero")

    def stop(self) -> None:
        self._call("stop")

    def enable(self, on: bool) -> None:
        self._call("enable", bool(on))

    def limits(self) -> tuple[bool, ...]:
        raw = str(self._call("limits"))
        bits = [v.strip() == "1" for v in raw.split(",")]
        bits += [False] * (N_AXES - len(bits))
        return tuple(bits[:N_AXES])

    def output(self, index: int, on: bool) -> None:
        reply = str(self._call("set_output", int(index), bool(on)))
        if not reply.startswith("ok"):
            raise McuOffline(f"output {index} rejected: {reply}")

    def relay(self, index: int, on: bool) -> None:
        reply = str(self._call("set_relay", int(index), bool(on)))
        if not reply.startswith("ok"):
            raise McuOffline(f"relay {index} rejected: {reply}")

    def pwm(self, index: int, value: int) -> None:
        reply = str(self._call("set_pwm", int(index), int(value)))
        if not reply.startswith("ok"):
            raise McuOffline(f"pwm {index} rejected: {reply}")

    def servo(self, degrees: int) -> None:
        # The UNO Q MCU engine has no servo pin; the Mega drives the gate.
        log.warning("servo %s deg ignored: no servo on the UNO Q MCU", degrees)

    def home(self, mask: int) -> None:
        reply = str(self._call("home", int(mask)))
        if not reply.startswith("ok"):
            raise McuOffline(f"home rejected: {reply}")

    def led(self, mode: int) -> None:
        reply = str(self._call("set_led", int(mode)))
        if not reply.startswith("ok"):
            raise McuOffline(f"led {mode} rejected: {reply}")


class McuOffline(RuntimeError):
    """Raised when the stepper engine cannot be reached (Mega unplugged, etc.)."""


class SerialMcu(Mcu):
    """Talks to the Arduino Mega sketch (`firmware/mega6`) over USB serial.

    Line protocol, one reply per request (115200 8N1):
        MV x y z a b c u f [acc]  absolute step targets -> ok | busy | err
        ?                  -> ST I|M|H x y z a b c u Pn:...
        Z                  -> ok | busy
        X                  -> ok
        E1 / E0            -> ok
        L                  -> LK x,y,z,a,b,c,u
        S <idx> <0|1>      -> ok | err      (valve / MOSFET output)
        P                  -> OUT 0 1 ...
        SV <deg>           -> ok | err      (servo)
        H [mask]           -> ok            (home on limit switches)
        V                  -> VER mega6 2.0 ...
    """

    # Opening the port drops DTR, so the Mega reboots into its bootloader.
    BOOT_WAIT_S = 1.8
    HANDSHAKE_TIMEOUT_S = 2.5

    def __init__(self, port: str = "auto", baud: int = 115200, timeout: float = 3.0) -> None:
        self._hint = (port or "auto").strip()   # CLI value: "auto" or an explicit path
        self._baud = int(baud)
        self._timeout = timeout
        self._lock = threading.Lock()
        self._ser = None
        self.port: str | None = None            # the device we are (or were) talking to

    # -- port discovery --------------------------------------------------
    @staticmethod
    def _candidates() -> list[str]:
        """USB serial devices worth probing, stable by-id names first."""
        by_id = Path("/dev/serial/by-id")
        named = [
            str(entry)
            for entry in sorted(by_id.iterdir())
            if any(k in entry.name.lower() for k in ("mega", "arduino", "ch340", "cp210", "ftdi"))
        ] if by_id.is_dir() else []
        # by-id links resolve to the same device as /dev/ttyACM*: probe each once.
        unique: dict[str, str] = {}
        for path in named + sorted(glob.glob("/dev/ttyACM*")) + sorted(glob.glob("/dev/ttyUSB*")):
            unique.setdefault(str(Path(path).resolve()), path)
        return list(unique.values())

    def _candidate_ports(self) -> list[str]:
        return [self._hint] if self._hint not in ("", "auto") else self._candidates()

    def probe(self) -> bool:
        """Select a port only if it really speaks the mega6 handshake.

        `--mcu auto` calls this so an unrelated CDC device (another board, a
        modem, a debug port) can never take the motion path.  The winning port
        is pinned in `self.port` and left open, so the first command does not
        reset the Mega a second time.
        """
        for port in self._candidate_ports():
            self.port = port
            try:
                with self._lock:
                    self._open_locked()
            except Exception as exc:  # noqa: BLE001 - not our Mega
                log.info("serial port %s ignored (no mega6 handshake): %s", port, exc)
                self.port = None
                continue
            return True
        return False

    # -- low level -------------------------------------------------------
    def _open_locked(self):
        if self._ser is not None and self._ser.is_open:
            return self._ser
        import serial  # pyserial

        port = self.port or (self._candidate_ports() or [None])[0]
        if port is None:
            raise McuOffline(
                "no USB serial device found (expected /dev/serial/by-id/*Arduino* or /dev/ttyACM*)"
            )
        self.port = port
        try:
            ser = serial.Serial(port, self._baud, timeout=0.2, write_timeout=2.0)
        except Exception as exc:  # noqa: BLE001 - port gone, busy, no permission
            raise McuOffline(f"cannot open {port}: {exc}") from exc
        self._ser = ser
        time.sleep(self.BOOT_WAIT_S)
        ser.reset_input_buffer()
        if not self._handshake_locked(self.HANDSHAKE_TIMEOUT_S):
            self._drop_locked()
            raise McuOffline(f"{port} did not answer 'ST' (is mega6.ino flashed?)")
        log.info("Mega connected on %s @ %d baud", port, self._baud)
        return ser

    def _drop_locked(self) -> None:
        """Close the handle but keep `self.port` so reconnects hit the same device."""
        if self._ser is not None:
            try:
                self._ser.close()
            except Exception:  # noqa: BLE001
                pass
        self._ser = None

    def _handshake_locked(self, timeout: float) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                self._ser.write(b"?\n")
                line = self._ser.readline().decode("ascii", "replace").strip()
            except Exception:  # noqa: BLE001
                continue
            if line.startswith("ST"):
                return True
        return False

    def _query(self, cmd: str) -> str:
        deadline = time.time() + self._timeout
        with self._lock:
            ser = self._open_locked()
            try:
                ser.write((cmd + "\n").encode("ascii"))
            except Exception as exc:  # noqa: BLE001
                self._drop_locked()
                raise McuOffline(f"serial write failed: {exc}") from exc
            while time.time() < deadline:
                try:
                    raw = ser.readline()
                except Exception as exc:  # noqa: BLE001
                    self._drop_locked()
                    raise McuOffline(f"serial read failed: {exc}") from exc
                line = raw.decode("ascii", "replace").strip()
                if line:
                    return line
            self._drop_locked()
            raise McuOffline(f"no reply from the Mega for {cmd!r}")

    # -- Mcu interface ---------------------------------------------------
    def move(self, steps: list[int], rate_steps_s: int) -> str:
        cmd = "MV " + " ".join(str(int(s)) for s in steps) + f" {int(rate_steps_s)}"
        reply = self._query(cmd)
        if reply == "busy":
            return "busy"
        return "ok" if reply.startswith("ok") else "err"

    def status(self) -> tuple[str, list[int], str]:
        reply = self._query("?")
        parts = reply.split()
        if len(parts) < 2 + N_AXES or parts[0] != "ST":
            raise McuOffline(f"unexpected status reply: {reply!r}")
        pos = [int(float(v)) for v in parts[2 : 2 + N_AXES]]
        pins = ""
        for token in parts[2 + N_AXES :]:
            if token.startswith("Pn:"):
                pins = token[3:]
        return parts[1], pos, pins

    def zero(self) -> None:
        if self._query("Z") == "busy":
            raise McuOffline("Mega is moving; cannot zero")

    def stop(self) -> None:
        self._query("X")

    def enable(self, on: bool) -> None:
        self._query("E1" if on else "E0")

    def limits(self) -> tuple[bool, ...]:
        reply = self._query("L")
        body = reply[3:] if reply.startswith("LK") else ""
        bits = [v.strip() == "1" for v in body.split() if v.strip()]
        bits += [False] * (N_AXES - len(bits))
        return tuple(bits[:N_AXES])

    def output(self, index: int, on: bool) -> None:
        reply = self._query(f"S {int(index)} {1 if on else 0}")
        if not reply.startswith("ok"):
            raise McuOffline(f"output {index} rejected: {reply}")

    def relay(self, index: int, on: bool) -> None:
        raise McuOffline("relay channels live on the UNO Q; the Mega sketch has none")

    def pwm(self, index: int, value: int) -> None:
        raise McuOffline("PWM channels live on the UNO Q; the Mega sketch has none")

    def led(self, mode: int) -> None:
        raise McuOffline("the status LED lives on the UNO Q; the Mega sketch has none")

    def servo(self, degrees: int) -> None:
        reply = self._query(f"SV {int(degrees)}")
        if not reply.startswith("ok"):
            raise McuOffline(f"servo rejected: {reply}")

    def home(self, mask: int = 127) -> None:
        reply = self._query(f"H {int(mask)}")
        if not reply.startswith("ok"):
            raise McuOffline(f"home rejected: {reply}")


class MockMcu(Mcu):
    """Timed software simulation of the N-axis engine (bench testing)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pos = [0.0] * N_AXES
        self._start = [0] * N_AXES
        self._target = [0] * N_AXES
        self._t0 = 0.0
        self._dur = 0.0
        self._moving = False
        self._homing = False
        self._enabled = True
        self._pins: dict[int, bool] = {}
        self._outputs: dict[int, bool] = {i: False for i in range(8)}
        self._relays: dict[int, bool] = {i: False for i in range(N_RELAY)}
        self._pwm: dict[int, int] = {i: 0 for i in range(3)}
        self._servo = 15
        self._led = 0

    def move(self, steps: list[int], rate_steps_s: int) -> str:
        with self._lock:
            if self._moving:
                return "busy"
            self._start = [int(p) for p in self._pos]
            self._target = list(steps)
            n = max(abs(t - s) for s, t in zip(self._start, self._target))
            self._dur = n / max(rate_steps_s, 1) if n else 0.0
            self._t0 = time.monotonic()
            self._moving = self._dur > 0
            return "ok"

    def _advance_locked(self) -> None:
        """Interpolate the simulated position up to 'now' (caller holds the lock)."""
        if not self._moving:
            return
        frac = (time.monotonic() - self._t0) / self._dur if self._dur else 1.0
        frac = min(max(frac, 0.0), 1.0)
        self._pos = [s + (t - s) * frac for s, t in zip(self._start, self._target)]
        if frac >= 1.0:
            self._moving = False
            self._pos = [float(t) for t in self._target]

    def status(self) -> tuple[str, list[int], str]:
        with self._lock:
            self._advance_locked()
            state = "M" if self._moving else ("H" if self._homing else "I")
            pins = "".join(AXIS_LETTERS[i] for i in range(N_AXES) if self._pins.get(i))
            return state, [int(round(p)) for p in self._pos], pins

    def zero(self) -> None:
        with self._lock:
            if self._moving:
                return
            self._pos = [0.0] * N_AXES

    def stop(self) -> None:
        with self._lock:
            self._advance_locked()  # freeze at the physical stop point
            self._moving = False
            self._homing = False
            self._pos = [float(int(round(p))) for p in self._pos]

    def enable(self, on: bool) -> None:
        self._enabled = bool(on)

    def limits(self) -> tuple[bool, ...]:
        return tuple(bool(self._pins.get(i)) for i in range(N_AXES))

    def output(self, index: int, on: bool) -> None:
        if not 0 <= int(index) < 8:
            raise McuOffline(f"output {index} out of range 0..7")
        with self._lock:
            self._outputs[int(index)] = bool(on)

    def relay(self, index: int, on: bool) -> None:
        if not 0 <= int(index) < N_RELAY:
            raise McuOffline(f"relay {index} out of range 0..{N_RELAY - 1}")
        with self._lock:
            self._relays[int(index)] = bool(on)

    def pwm(self, index: int, value: int) -> None:
        if not 0 <= int(index) < N_PWM:
            raise McuOffline(f"pwm {index} out of range 0..{N_PWM - 1}")
        with self._lock:
            self._pwm[int(index)] = max(0, min(255, int(value)))

    def led(self, mode: int) -> None:
        with self._lock:
            self._led = max(0, min(3, int(mode)))

    def servo(self, degrees: int) -> None:
        with self._lock:
            self._servo = max(0, min(180, int(degrees)))

    def home(self, mask: int = 127) -> None:
        """Mock has no switches: a soft zero of the counters, like the Mega."""
        with self._lock:
            if self._moving:
                return
            self._pos = [0.0] * N_AXES
            self._target = [0] * N_AXES


# --------------------------------------------------------------------------
#  GRBL protocol layer
# --------------------------------------------------------------------------
@dataclass
class ClientState:
    absolute: bool = True
    positions: list[float] = field(default_factory=lambda: [0.0] * N_AXES)
    offsets: list[float] = field(default_factory=lambda: [0.0] * N_AXES)
    feed: float = 600.0  # units / minute
    alarm: bool = False
    hold: bool = False


class GrblSession:
    def __init__(self, mcu: Mcu, steps_per_unit: list[float], max_rate: int) -> None:
        self.mcu = mcu
        self.spu = steps_per_unit
        self.max_rate = max_rate
        self.pins = ""
        self._last_mcu_err_ts = 0.0

    async def _call(self, fn, *args):
        return await asyncio.to_thread(fn, *args)

    async def resync(self, st: ClientState) -> list[float]:
        """Adopt the MCU step counters as the session position.

        Anything that can stop the machine short of its commanded target
        (feed hold, M410/M112, a move aborted or clamped by the MCU) makes
        the last commanded position wrong. Re-reading the counters keeps
        relative (G91) moves and G92 offsets anchored to the real machine.
        """
        _state, steps, pins = await self._call(self.mcu.status)
        self.pins = pins
        st.positions = [s / u for s, u in zip(steps, self.spu)]
        return list(st.positions)

    # -- status ---------------------------------------------------------
    async def status_line(self, st: ClientState) -> str:
        try:
            mcu_state, steps, pins = await self._call(self.mcu.status)
        except Exception as exc:  # noqa: BLE001 - engine unreachable: report Alarm
            now = time.time()
            if now - self._last_mcu_err_ts > 10.0:
                self._last_mcu_err_ts = now
                log.warning("stepper engine unreachable: %s", exc)
            coords = ",".join(f"{p:.3f}" for p in st.positions)
            return f"<Alarm|MPos:{coords}|FS:0,0>"
        self.pins = pins
        if st.alarm:
            self_state = "Alarm"
        elif st.hold:
            self_state = "Hold"
        else:
            self_state = {"M": "Run", "H": "Home", "I": "Idle"}.get(mcu_state, "Idle")
        pos = [s / u for s, u in zip(steps, self.spu)]
        coords = ",".join(f"{p:.3f}" for p in pos)
        pins_field = f"|Pn:{pins}" if pins else "|Pn:"
        return f"<{self_state}|MPos:{coords}|FS:0,0{pins_field}>"

    # -- commands -------------------------------------------------------
    async def handle(self, line: str, st: ClientState) -> list[str]:
        line = line.strip()
        if not line:
            return []
        words = self._words(line)

        if line.startswith("$"):
            return await self._system(line, st)

        codes = [w for w in words if w[0] in "GM"]
        if not codes:
            if all(w[0] in AXIS_LETTERS or w[0] == "F" for w in words) and words:
                codes = ["G1"]
            else:
                return ["error:20"]

        out: list[str] = []
        for code in codes:
            if code in ("G0", "G00", "G1", "G01"):
                msg = await self._move(words, st)
                if msg:
                    out.append(msg)
            elif code in ("G90",):
                st.absolute = True
            elif code in ("G91",):
                st.absolute = False
            elif code in ("G92",):
                await self._set_offsets(words, st)
            elif code in ("G4", "G04"):
                await asyncio.sleep(self._value(words, "P") / 1000.0)
            elif code in ("M42",):
                msg = await self._output(words)
                if msg:
                    out.append(msg)
            elif code in ("M280",):
                msg = await self._servo(words)
                if msg:
                    out.append(msg)
            elif code in ("M400", "M04", "M4", "M03", "M3", "M05", "M5"):
                if code in ("M400",):
                    await self._wait_idle()
            elif code in ("M410", "M112"):
                # GRBL abort semantics: motion is stopped and the machine is
                # Idle again (feed hold is the `!` realtime byte, not M410).
                await self._call(self.mcu.stop)
                await self.resync(st)
                st.hold = False
            else:
                return ["error:20"]
        # GRBL answers a line with either ok or error:n, never both.
        if not any(msg.startswith("error") for msg in out):
            out.append("ok")
        return out

    async def _system(self, line: str, st: ClientState) -> list[str]:
        cmd = line.split()[0]
        if cmd == "$H":
            # The engine homes on the limit switches when they are wired and
            # zeroes the counters otherwise.  Homing runs in the MCU loop, so
            # wait for the machine to settle before reporting ok.
            await self._call(self.mcu.home, 127)
            await self._wait_idle()
            await self.resync(st)
            st.alarm = False
            st.hold = False
            return ["ok"]
        if cmd == "$X":
            st.alarm = False
            st.hold = False
            return ["ok"]
        if cmd == "$I":
            return ["[VER:1.1h.UNOQ6:JANATICS]", "[OPT:V,15,128]", "ok"]
        if cmd == "$G":
            mode = "G90" if st.absolute else "G91"
            return [f"[GC:{mode} G17 G21 G54 G0 G0 G0 G0 G0 G0]", "ok"]
        if cmd == "$#":
            return [f"[G54:{','.join(['0.000'] * N_AXES)}]", "ok"]
        if cmd == "$$":
            return self._settings()
        return ["ok"]

    def _settings(self) -> list[str]:
        """Real GRBL `$$` settings: $100..$106 = steps per unit, X Y Z A B C U."""
        out = [f"${100 + i}={spu:.3f}" for i, spu in enumerate(self.spu)]
        out.append("ok")
        return out

    async def _move(self, words: list[str], st: ClientState) -> str:
        if st.alarm:
            return "error:9"
        feed = self._value(words, "F", st.feed)
        st.feed = feed
        # Anchor every move on the real machine position, so a hold or an
        # aborted move can never make a relative move drift.
        await self.resync(st)
        target = list(st.positions)
        touched = False
        for w in words:
            if w[0] in AXIS_INDEX and len(w) > 1:
                try:
                    value = float(w[1:])
                except ValueError:
                    return "error:20"
                idx = AXIS_INDEX[w[0]]
                target[idx] = value if st.absolute else st.positions[idx] + value
                touched = True
        if not touched:
            return ""
        distance = max(abs(t - p) for t, p in zip(target, st.positions))
        if distance < 1e-9:
            st.positions = target
            return ""

        steps = [int(round(v * u)) for v, u in zip(target, self.spu)]
        # feed is units/minute -> steps/second on the fastest axis
        fastest = max(abs(s - int(round(p * u))) for s, p, u in zip(steps, st.positions, self.spu))
        rate = int(round(fastest * max(feed, 1.0) / (60.0 * distance)))
        rate = max(1, min(rate, self.max_rate))
        res = await self._call(self.mcu.move, steps, rate)
        if res != "ok":
            return "error:8" if res == "busy" else "error:20"
        st.positions = target
        st.hold = False
        # A short move can finish before we answer; the counters are then
        # authoritative (and reveal any clamp/abort inside the MCU).
        mcu_state, steps_now, pins_now = await self._call(self.mcu.status)
        self.pins = pins_now
        if mcu_state == "I":
            st.positions = [s / u for s, u in zip(steps_now, self.spu)]
        log.info(
            "move %s  feed=%.1f/min  %d steps @ %d steps/s",
            {AXIS_LETTERS[i]: round(target[i], 3) for i in range(N_AXES) if abs(target[i]) > 1e-9},
            feed,
            fastest,
            rate,
        )
        return ""

    async def _set_offsets(self, words: list[str], st: ClientState) -> None:
        for w in words:
            if w[0] in AXIS_INDEX and len(w) > 1:
                try:
                    st.offsets[AXIS_INDEX[w[0]]] = float(w[1:])
                except ValueError:
                    continue

    async def _output(self, words: list[str]) -> str:
        """GRBL M42 P<index> S<0..255>.

        The index selects the channel family:
            0..7    valve / MOSFET output on the MCU
            10..17  relay channel 0..7 (the module inverts: LOW means on)
            20..22  PWM channel 0..2 (none: the firmware answers "err")
            30      status LED mode: 0 off, 1 heartbeat, 2 working, 3 error
        Anything else is refused, so a wrong pin can never switch a relay.
        """
        index = int(self._value(words, "P", -1.0))
        if index < 0:
            return "error:20"
        value = self._value(words, "S", 0.0)
        try:
            if RELAY_BASE <= index < RELAY_BASE + N_RELAY:
                on = value >= 128.0
                await self._call(self.mcu.relay, index - RELAY_BASE, on)
                log.info("relay %d -> %s", index - RELAY_BASE, on)
            elif PWM_BASE <= index < PWM_BASE + N_PWM:
                level = max(0, min(255, int(round(value))))
                await self._call(self.mcu.pwm, index - PWM_BASE, level)
                log.info("pwm %d -> %d/255", index - PWM_BASE, level)
            elif index == LED_INDEX:
                mode = max(0, min(3, int(round(value))))
                await self._call(self.mcu.led, mode)
                log.info("led -> %d", mode)
            elif 0 <= index < 8:
                await self._call(self.mcu.output, index, value >= 128.0)
                log.info("output %d -> %s", index, value >= 128.0)
            else:
                log.warning("M42 P%d refused: no channel with that index", index)
                return "error:20"
        except Exception as exc:  # noqa: BLE001 - engine rejected the output
            log.warning("output %s failed: %s", index, exc)
            return "error:20"
        return ""

    async def _servo(self, words: list[str]) -> str:
        """GRBL M280 P<index> S<degrees>: servo angle, clamped to 0..180."""
        angle = int(round(self._value(words, "S", self._value(words, "P", 0.0))))
        angle = max(0, min(180, angle))
        try:
            await self._call(self.mcu.servo, angle)
        except Exception as exc:  # noqa: BLE001
            log.warning("servo %s deg failed: %s", angle, exc)
            return "error:20"
        log.info("servo -> %d deg", angle)
        return ""

    async def _wait_idle(self) -> None:
        for _ in range(900):
            mcu_state, _steps, pins = await self._call(self.mcu.status)
            self.pins = pins
            if mcu_state == "I":
                return
            await asyncio.sleep(0.05)

    @staticmethod
    def _words(line: str) -> list[str]:
        out, buf = [], ""
        for ch in line.replace(" ", ""):
            if ch.isalpha():
                if buf:
                    out.append(buf)
                buf = ch
            else:
                buf += ch
        if buf:
            out.append(buf)
        return out

    @staticmethod
    def _value(words: list[str], letter: str, default: float = 0.0) -> float:
        for w in words:
            if w[0] == letter and len(w) > 1:
                try:
                    return float(w[1:])
                except ValueError:
                    return default
        return default


# --------------------------------------------------------------------------
#  TCP server (pyserial `socket://` compatible)
# --------------------------------------------------------------------------
class BridgeServer:
    def __init__(self, session: GrblSession, mcu: Mcu) -> None:
        self.session = session
        self.mcu = mcu

    async def _safe_stop(self) -> None:
        try:
            await asyncio.to_thread(self.mcu.stop)
        except Exception as exc:  # noqa: BLE001 - engine unreachable
            log.warning("stop failed: %s", exc)

    async def _safe_resync(self, st: ClientState) -> None:
        try:
            await self.session.resync(st)
        except Exception as exc:  # noqa: BLE001 - keep the last known position
            log.warning("position resync failed: %s", exc)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        log.info("client connected %s", peer)
        st = ClientState()
        try:
            await asyncio.to_thread(self.mcu.enable, True)
        except Exception as exc:  # noqa: BLE001
            log.warning("MCU enable failed: %s", exc)

        buf = bytearray()
        try:
            writer.write(("\r\n" + BANNER + "\r\n").encode())
            await writer.drain()
            while True:
                chunk = await reader.read(1024)
                if not chunk:
                    break
                for byte in chunk:
                    if byte == ord("?"):
                        writer.write((await self.session.status_line(st) + "\r\n").encode())
                        await writer.drain()
                    elif byte == ord("!"):
                        await self._safe_stop()
                        st.hold = True
                        # The machine stopped somewhere short of its target.
                        await self._safe_resync(st)
                        writer.write(b"ok\r\n")
                        await writer.drain()
                    elif byte == ord("~"):
                        st.hold = False
                        await self._safe_resync(st)
                        writer.write(b"ok\r\n")
                        await writer.drain()
                    elif byte == 0x18:
                        await self._safe_stop()
                        st = ClientState()
                        buf.clear()
                        await self._safe_resync(st)
                        writer.write(("\r\n" + BANNER + "\r\n").encode())
                        await writer.drain()
                    elif byte in (0x0A, 0x0D):
                        if not buf:
                            continue
                        line = buf.decode("ascii", "replace")
                        buf.clear()
                        log.debug("RX %s", line)
                        try:
                            replies = await self.session.handle(line, st)
                        except Exception as exc:  # noqa: BLE001
                            log.exception("command failed: %s", line)
                            # A plain error:n keeps the HMI's promise-based
                            # reader happy; the reason goes to the bridge log.
                            replies = ["error:20"]
                        for reply in replies:
                            writer.write((reply + "\r\n").encode())
                        await writer.drain()
                    else:
                        buf.append(byte)
        except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
            pass
        finally:
            log.info("client disconnected %s", peer)
            try:
                await asyncio.to_thread(self.mcu.stop)
            except Exception:  # noqa: BLE001
                pass
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass


def parse_spu(text: str) -> list[float]:
    vals = [float(v) for v in text.split(",") if v.strip()]
    if len(vals) == 1:
        vals *= N_AXES
    if len(vals) != N_AXES:
        raise SystemExit(f"--steps-per-unit needs 1 or {N_AXES} comma separated values")
    return vals


def make_mcu(args: argparse.Namespace) -> tuple[Mcu, str]:
    """Pick the stepper engine backend and describe it for the log line."""
    if args.mock:
        return MockMcu(), "mock"

    serial = SerialMcu(args.serial, args.baud)
    if args.mcu == "serial":
        return serial, f"Mega serial {args.serial if args.serial not in ('', 'auto') else 'auto-detect'}"
    if args.mcu == "router":
        return RouterMcu(), "UNO Q MCU (router)"

    # auto: only a port that answers the mega6 handshake may take the motion
    # path. Anything else on USB serial is left alone and the UNO Q's own MCU
    # engine keeps running the cell. `--mcu serial` is the strict mode that
    # takes whatever port it is given.
    if serial.probe():
        return serial, f"Mega serial {serial.port}"
    try:
        return RouterMcu(), "UNO Q MCU (router; no Mega answering on serial)"
    except Exception as exc:  # noqa: BLE001
        log.warning("UNO Q router MCU unavailable (%s); waiting for a Mega on serial", exc)
    return serial, "Mega serial (offline - waiting for the device)"


async def main_async(args: argparse.Namespace) -> None:
    mcu, label = make_mcu(args)
    session = GrblSession(mcu, parse_spu(args.steps_per_unit), args.max_rate)
    server = BridgeServer(session, mcu)
    srv = await asyncio.start_server(server.handle, args.host, args.port)
    log.info("GRBL bridge listening on %s:%d (%s)", args.host, args.port, label)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass
    async with srv:
        await stop.wait()
    log.info("shutting down")
    # No MCU stop here on purpose: every client disconnect already stops the
    # machine, and an RPC call racing a dying Router connection would keep the
    # executor thread alive and hang the shutdown (blocking the restart).


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8890)
    ap.add_argument("--steps-per-unit", default=",".join(["80"] * N_AXES),
                    help=f"steps per mm/deg for {','.join(AXIS_LETTERS)} (one value applies to all)")
    ap.add_argument("--max-rate", type=int, default=4000, help="max steps/s per axis command")
    ap.add_argument("--mcu", choices=("auto", "serial", "router"), default="auto",
                    help="stepper engine backend: auto (Mega if present, else UNO Q MCU), "
                         "serial (Mega over USB), router (UNO Q MCU)")
    ap.add_argument("--serial", default="auto",
                    help="Mega serial port, or 'auto' to discover /dev/serial/by-id or /dev/ttyACM*")
    ap.add_argument("--baud", type=int, default=115200, help="Mega serial baud rate")
    ap.add_argument("--mock", action="store_true", help="simulate the MCU (no hardware)")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
    )
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
