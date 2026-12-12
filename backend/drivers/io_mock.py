"""Simulated discrete I/O (safety E-stop loop) & unified actuator bridge."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any

from backend.core.config import MachineConfig
from backend.drivers.base import Controller


class IOControllerBridge:
    """Bridges logical outputs (valves, MOSFETs, servo) and discrete inputs in sim or real mode."""

    def __init__(
        self,
        cfg: MachineConfig,
        marlin: Controller,
        grbl: Controller,
        uno_q: Controller | None = None,
        *,
        sim_mode: bool = True,
    ) -> None:
        self.cfg = cfg
        self.marlin = marlin
        self.grbl = grbl
        # Relay module and MCU outputs.  When the link is absent, fall back to
        # GRBL so an old config still loads.
        self.uno_q = uno_q or grbl
        self.sim_mode = sim_mode

        self.outputs: dict[str, Any] = {}
        self.inputs: dict[str, bool] = {}
        self._overrides: dict[str, bool] = {}

        self._init_defaults()

    def _init_defaults(self) -> None:
        for name, out_cfg in self.cfg.outputs.items():
            if out_cfg.kind == "servo":
                self.outputs[name] = out_cfg.closed_angle
            elif out_cfg.kind == "pwm":
                self.outputs[name] = 0
            else:
                self.outputs[name] = False

        for name in self.cfg.inputs:
            self.inputs[name] = False

    def update_config(self, cfg: MachineConfig) -> None:
        self.cfg = cfg

    def set_sim_estop(self, active: bool) -> None:
        self.inputs["estop"] = active
        if active:
            # Hardware safety drops valve/MOSFET/relay power and PWM to zero
            for name, out_cfg in self.cfg.outputs.items():
                if out_cfg.kind == "pwm":
                    self.outputs[name] = 0
                elif out_cfg.kind != "servo":
                    self.outputs[name] = False

    def set_sim_input_override(self, name: str, value: bool | None) -> None:
        if value is None:
            self._overrides.pop(name, None)
        else:
            self._overrides[name] = value
            self.inputs[name] = value

    def _controller(self, out_cfg: Any) -> Controller:
        """Pick the link an output belongs to (Marlin, Mega GRBL, or UNO Q)."""
        if out_cfg.controller == "marlin":
            return self.marlin
        if out_cfg.controller == "uno_q":
            return self.uno_q
        return self.grbl

    async def set_output(self, name: str, state: bool) -> None:
        if name not in self.cfg.outputs:
            raise KeyError(f"Unknown output: {name}")
        out_cfg = self.cfg.outputs[name]
        ctrl = self._controller(out_cfg)

        if out_cfg.kind == "servo":
            angle = out_cfg.open_angle if state else out_cfg.closed_angle
            await ctrl.set_servo(out_cfg.pin, angle)
            self.outputs[name] = angle
            return

        if out_cfg.kind == "pwm":
            await self.set_pwm_level(name, 100 if state else 0)
            return

        effective = state if out_cfg.active_high else (not state)
        await ctrl.set_output(out_cfg.pin, effective)
        self.outputs[name] = state

    async def set_pwm_level(self, name: str, level: int) -> None:
        """PWM channel: 0..100 percent, sent to the controller as 0..255."""
        if name not in self.cfg.outputs:
            raise KeyError(f"Unknown PWM output: {name}")
        out_cfg = self.cfg.outputs[name]
        ctrl = self._controller(out_cfg)
        pct = max(0, min(100, int(level)))
        value = int(round(pct * 255 / 100))
        if not out_cfg.active_high:
            value = 255 - value
        await ctrl.set_pwm(out_cfg.pin, value)
        self.outputs[name] = pct

    async def set_servo_angle(self, name: str, angle: int) -> None:
        if name not in self.cfg.outputs:
            raise KeyError(f"Unknown servo output: {name}")
        out_cfg = self.cfg.outputs[name]
        ctrl = self._controller(out_cfg)
        await ctrl.set_servo(out_cfg.pin, angle)
        self.outputs[name] = int(angle)

    async def pulse_output(self, name: str, duration_s: float) -> None:
        await self.set_output(name, True)
        await asyncio.sleep(max(0.02, duration_s))
        await self.set_output(name, False)

    async def refresh_inputs(self) -> dict[str, bool]:
        if not self.sim_mode and any(i.endstop_key for i in self.cfg.inputs.values()):
            for ctrl_name, ctrl in (("marlin", self.marlin), ("grbl", self.grbl)):
                if not getattr(self.cfg.controllers, ctrl_name).enabled:
                    continue
                with suppress(Exception):
                    es = await ctrl.read_endstops()
                    for in_name, in_cfg in self.cfg.inputs.items():
                        if in_cfg.endstop_key and in_cfg.controller == ctrl_name and in_cfg.endstop_key in es:
                            self.inputs[in_name] = es[in_cfg.endstop_key]

        for k, v in self._overrides.items():
            self.inputs[k] = v
        return dict(self.inputs)
