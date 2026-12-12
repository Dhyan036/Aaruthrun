"""Placeholder controller for a motion controller that is not installed.

Used when `controllers.<name>.enabled` is false in machine.yaml, e.g. the
bearing cell whose six steppers are driven directly by the UNO Q MCU
instead of an external Marlin board.
"""

from __future__ import annotations

from typing import Any

from backend.drivers.base import ConnState, Controller, Response


class DisabledController(Controller):
    """Reports READY and silently accepts commands so the HMI stays usable."""

    def __init__(self, name: str, reason: str = "Controller disabled in machine.yaml") -> None:
        super().__init__(name=name)
        self.reason = reason
        self.status = ConnState.READY

    async def connect(self) -> None:
        self.status = ConnState.READY

    async def close(self) -> None:
        self.status = ConnState.DISCONNECTED

    async def send(self, cmd: str, timeout: float = 5.0) -> Response:
        return Response(ok=True)

    async def home(self, axes: list[str] | None = None) -> None:
        return None

    async def move(self, axes: dict[str, float], feed: float) -> None:
        return None

    async def wait_idle(self, timeout: float = 30.0) -> None:
        return None

    async def get_position(self) -> dict[str, float]:
        return {}

    async def estop_reset(self) -> None:
        return None

    async def hold(self) -> None:
        return None

    async def resume(self) -> None:
        return None

    async def set_output(self, pin: int, value: bool) -> None:
        return None

    async def set_servo(self, index: int, angle: int) -> None:
        return None

    def state_label(self) -> str:
        return "DISABLED"

    def get_serial_log(self, limit: int = 120) -> list[dict[str, Any]]:
        return []

    def get_stats(self) -> dict[str, Any]:
        stats = super().get_stats()
        stats["state"] = "DISABLED"
        stats["disabled"] = True
        stats["reason"] = self.reason
        return stats
