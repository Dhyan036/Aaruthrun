"""Simulated Arduino Mega + GRBL controller with smooth kinematics and fault injection."""

from __future__ import annotations

import asyncio
import inspect
import re
import time
from typing import Any

from backend.core.logger import SerialLogBuffer
from backend.drivers.base import ConnState, Controller, ControllerError, Response
from backend.drivers.grbl import GRBL_ALARM_CODES

_COORD_RE = re.compile(r"([XYZABCU])\s*(-?\d+(?:\.\d+)?)", re.IGNORECASE)
_FEED_RE = re.compile(r"F\s*(\d+(?:\.\d+)?)", re.IGNORECASE)


class SimGrblController(Controller):
    """Realistic simulation of Arduino Mega + GRBL (7-driver port)."""

    def __init__(
        self,
        log_buffer: SerialLogBuffer | None = None,
        *,
        speed_multiplier: float = 1.0,
        name: str = "grbl",
    ) -> None:
        super().__init__(name=name)
        self.log_buffer = log_buffer
        self.speed_multiplier = max(0.1, speed_multiplier)
        self._lock = asyncio.Lock()

        self._grbl_state: str = "Idle"
        self._pos: dict[str, float] = {
            "X": 0.0, "Y": 0.0, "Z": 0.0, "A": 0.0, "B": 0.0, "C": 0.0, "U": 0.0,
        }
        self._start_pos: dict[str, float] = dict(self._pos)
        self._target_pos: dict[str, float] = dict(self._pos)
        self._move_start_t: float = 0.0
        self._move_duration: float = 0.0
        self._hold_progress: float = 0.0
        self._absolute_mode: bool = True
        self._digital_out: dict[int, bool] = {}
        self._servo: dict[int, int] = {}

        self._settings: dict[str, str] = {
            "$0": "10 ; Step pulse time, microseconds (TBD)",
            "$1": "255 ; Step idle delay, milliseconds (TBD)",
            "$22": "1 ; Homing cycle enable",
            "$100": "80.000 ; X steps/mm (TBD)",
            "$101": "80.000 ; Y steps/mm (TBD)",
            "$102": "400.000 ; Z steps/mm (TBD)",
            "$103": "80.000 ; A steps/mm (TBD)",
            "$104": "80.000 ; B steps/mm (TBD)",
            "$105": "400.000 ; C steps/mm (TBD)",
            "$106": "80.000 ; U steps/mm (TBD)",
            "$110": "8000.000 ; X Max rate, mm/min (TBD)",
            "$111": "8000.000 ; Y Max rate, mm/min (TBD)",
            "$112": "4000.000 ; Z Max rate, mm/min (TBD)",
        }

    def _log(self, direction: str, line: str) -> None:
        if self.log_buffer:
            self.log_buffer.record(direction, line)

    def get_serial_log(self, limit: int = 150) -> list[dict[str, Any]]:
        return self.log_buffer.recent(limit) if self.log_buffer else []

    def _advance_kinematics(self) -> None:
        if self._grbl_state != "Run":
            return
        if self._move_duration <= 0.0:
            self._pos = dict(self._target_pos)
            self._grbl_state = "Idle"
            return
        elapsed = time.monotonic() - self._move_start_t
        frac = min(1.0, max(0.0, elapsed / self._move_duration))
        for ax, tgt in self._target_pos.items():
            start = self._start_pos.get(ax, 0.0)
            self._pos[ax] = start + (tgt - start) * frac
        if frac >= 1.0:
            self._grbl_state = "Idle"

    def is_moving(self) -> bool:
        self._advance_kinematics()
        return self._grbl_state in ("Run", "Home", "Jog")

    def state_label(self) -> str:
        self._advance_kinematics()
        if self.status != ConnState.READY:
            return self.status.value
        return self._grbl_state

    async def connect(self) -> None:
        self.status = ConnState.CONNECTING
        await asyncio.sleep(0.02)
        self.status = ConnState.READY
        self._grbl_state = "Idle"
        self.last_error = None
        self._log("SYS", "SIM GRBL Mega connected (mock 7-driver board)")

    async def close(self) -> None:
        self.status = ConnState.DISCONNECTED
        self._log("SYS", "SIM GRBL closed")

    async def simulate_disconnect(self) -> None:
        self.status = ConnState.DISCONNECTED
        self._grbl_state = "Unknown"
        self.error_count += 1
        self.last_error = "Simulated USB disconnect"
        self._log("SYS", "SIMULATED USB UNPLUG")
        if self._on_disconnect:
            res = self._on_disconnect(self.name)
            if inspect.isawaitable(res):
                await res

    async def simulate_reconnect(self) -> None:
        await self.connect()

    async def inject_alarm(self, alarm_code: int = 1) -> None:
        self._grbl_state = "Alarm"
        self.error_count += 1
        desc = GRBL_ALARM_CODES.get(alarm_code, "Unknown GRBL alarm")
        self.last_error = f"ALARM:{alarm_code} ({desc})"
        self._log("RX", f"ALARM:{alarm_code}")
        if self._on_fault:
            res = self._on_fault(f"GRBL_ALARM({alarm_code})", desc)
            if inspect.isawaitable(res):
                await res

    async def send(self, cmd: str, timeout: float = 5.0) -> Response:
        if self.status != ConnState.READY:
            raise ControllerError(f"{self.name} is not READY (status={self.status.value})")
        async with self._lock:
            t0 = time.monotonic()
            clean = cmd.strip()
            self.tx_count += 1
            self._log("TX", clean)
            await asyncio.sleep(0.005)
            self._advance_kinematics()

            upper = clean.upper()
            lines: list[str] = []

            if upper == "$X":
                if self._grbl_state == "Alarm":
                    self._grbl_state = "Idle"
                    self.last_error = None
            elif upper == "$H":
                self._grbl_state = "Home"
                await asyncio.sleep(0.12 / self.speed_multiplier)
                self._pos = {k: 0.0 for k in self._pos}
                self._target_pos = dict(self._pos)
                self._grbl_state = "Idle"
            elif upper == "$$":
                lines.extend(f"{k}={v}" for k, v in self._settings.items())
            elif upper.startswith("G90"):
                self._absolute_mode = True
            elif upper.startswith("G91"):
                self._absolute_mode = False
            elif upper.startswith(("G0", "G1")):
                if self._grbl_state == "Alarm":
                    msg = "error:9 (G-code locked out during alarm)"
                    self._log("RX", msg)
                    self.error_count += 1
                    return Response(ok=False, lines=[msg], error=msg, raw=msg)
                feed_m = _FEED_RE.search(upper)
                feed = float(feed_m.group(1)) if feed_m else 2400.0
                self._start_pos = dict(self._pos)
                max_dist = 0.0
                for ax, val_s in _COORD_RE.findall(upper):
                    ax_u = ax.upper()
                    val = float(val_s)
                    target = val if self._absolute_mode else self._pos.get(ax_u, 0.0) + val
                    dist = abs(target - self._pos.get(ax_u, 0.0))
                    max_dist = max(max_dist, dist)
                    self._target_pos[ax_u] = target
                speed_per_s = max(1.0, (feed / 60.0) * self.speed_multiplier)
                self._move_duration = max(0.05, min(2.0, max_dist / speed_per_s))
                self._move_start_t = time.monotonic()
                self._grbl_state = "Run"

            for ln in lines:
                self._log("RX", ln)
            self._log("RX", "ok")
            self.rx_count += 1
            self.last_rx_ts = time.time()
            self.last_latency_ms = (time.monotonic() - t0) * 1000.0
            return Response(ok=True, lines=lines, raw="\n".join(lines + ["ok"]), latency_ms=self.last_latency_ms)

    async def home(self, axes: list[str] | None = None) -> None:
        await self.send("$H", timeout=20.0)

    async def move(self, axes: dict[str, float], feed: float) -> None:
        if not axes:
            return
        parts = [f"{k.upper()}{v:.3f}" for k, v in axes.items()]
        resp = await self.send(f"G1 {' '.join(parts)} F{feed:.1f}", timeout=15.0)
        if not resp.ok:
            raise ControllerError(resp.error or "GRBL move rejected")

    async def wait_idle(self, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.status != ConnState.READY:
                raise ControllerError(f"{self.name} disconnected during move")
            if self._grbl_state == "Alarm":
                raise ControllerError(self.last_error or "GRBL Alarm active")
            self._advance_kinematics()
            if self._grbl_state == "Idle":
                return
            await asyncio.sleep(0.02)
        raise ControllerError(f"{self.name} wait_idle timed out")

    async def get_position(self) -> dict[str, float]:
        self._advance_kinematics()
        return dict(self._pos)

    async def read_endstops(self) -> dict[str, bool]:
        self._advance_kinematics()
        return {
            "x_limit": self._pos.get("X", 0.0) <= 0.01,
            "y_limit": self._pos.get("Y", 0.0) <= 0.01,
            "z_limit": self._pos.get("Z", 0.0) <= 0.01,
        }

    async def read_settings(self, *, force: bool = True) -> dict[str, str]:
        return dict(self._settings)

    async def hold(self) -> None:
        self._advance_kinematics()
        if self._grbl_state == "Run" and self._move_duration > 0:
            self._hold_progress = min(1.0, (time.monotonic() - self._move_start_t) / self._move_duration)
        self._grbl_state = "Hold"
        self._log("TX-RT", "!")

    async def resume(self) -> None:
        if self._grbl_state == "Hold":
            self._grbl_state = "Run"
            if self._move_duration > 0:
                self._move_start_t = time.monotonic() - (self._hold_progress * self._move_duration)
        self._log("TX-RT", "~")

    async def estop_reset(self) -> None:
        self._log("TX-RT", "\\x18")
        if self.status != ConnState.READY:
            await self.connect()
        else:
            self._grbl_state = "Idle"
            self.last_error = None

    async def set_output(self, pin: int, value: bool) -> None:
        self._digital_out[int(pin)] = bool(value)
        self._log("TX", f"M42 P{pin} S{255 if value else 0}")

    async def set_pwm(self, pin: int, value: int) -> None:
        self._digital_out[int(pin)] = max(0, min(255, int(value)))
        self._log("TX", f"M42 P{pin} S{max(0, min(255, int(value)))}")

    async def set_servo(self, index: int, angle: int) -> None:
        self._servo[int(index)] = max(0, min(180, int(angle)))
        self._log("TX", f"M280 P{index} S{self._servo[int(index)]}")
