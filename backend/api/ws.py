"""WebSocket hub pushing machine state at 10 Hz and immediate events."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import sys
import time
from typing import TYPE_CHECKING, Any

from fastapi import WebSocket, WebSocketDisconnect

if TYPE_CHECKING:
    from backend.core.state_machine import MachineEngine


async def sleep_precise(seconds: float) -> None:
    """Sleep close to `seconds`.

    One long sleep returns late by up to a scheduler tick. Sleeping in short
    steps and finishing with a small sleep keeps the error near 1 ms, which is
    enough to hold 50 Hz without busy waiting.
    """
    target = time.monotonic() + seconds
    while True:
        remaining = target - time.monotonic()
        if remaining <= 0.0005:
            return
        await asyncio.sleep(remaining - 0.0005)


def _raise_timer_resolution() -> None:
    """Windows sleeps in 15.6 ms steps by default, which caps the push rate.

    A 1 ms timer lets the broadcast loop hold a steady 50 Hz. It costs a small
    amount of power and is released when the process exits.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass



LIMIT_AXES = ("X", "Y", "Z", "A", "B", "C")


def _letters_from_endstops(endstops: dict[str, bool]) -> str:
    """Turn {"x_limit": True, ...} into a Pn-style letter string ("XZ")."""
    out = ""
    for axis in LIMIT_AXES:
        key = f"{axis.lower()}_limit"
        if endstops.get(key):
            out += axis
    return out


async def serial_endpoint(websocket: WebSocket, engine: MachineEngine, rate_hz: float = 10.0) -> None:
    """Stream new serial TX/RX lines of the GRBL link as they happen.

    Only queued command traffic is logged by the driver (`?` status polls are
    not), so this stays readable while the limit stream runs.
    """
    await websocket.accept()
    interval = 1.0 / max(1.0, rate_hz)
    seen: list[tuple[float, str, str]] = []
    try:
        while True:
            try:
                log = engine.grbl.get_serial_log(300) or []
            except Exception:
                log = []
            fresh = []
            for entry in log:
                key = (round(float(entry.get("ts") or 0.0), 3), str(entry.get("dir")), str(entry.get("line")))
                if key in seen:
                    continue
                seen.append(key)
                fresh.append({"ts": key[0], "dir": key[1], "line": key[2]})
            if len(seen) > 600:
                seen = seen[-600:]
            if fresh:
                await websocket.send_text(json.dumps({"kind": "serial", "lines": fresh}, separators=(",", ":")))
            await asyncio.sleep(interval)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        with suppress(Exception):
            await websocket.close()


async def limits_endpoint(websocket: WebSocket, engine: MachineEngine, rate_hz: float = 25.0) -> None:
    """Stream the raw limit-pin state at 50 Hz for manual switch checking.

    One `?` goes out per tick and the driver's reader loop stores the `Pn:`
    field, so the rate here is the rate GRBL is asked for status. The reply is
    about 90 bytes, which is 4.5 kB/s at 50 Hz and fits the 115200 link.
    """
    await websocket.accept()
    # Without a 1 ms timer, a 20 ms sleep takes 32 ms on Windows and the rate
    # falls to about 30 Hz.
    _raise_timer_resolution()
    ctrl = engine.grbl
    interval = 1.0 / max(1.0, rate_hz)
    sender = getattr(ctrl, "send_realtime", None)
    reader = getattr(ctrl, "pins_snapshot", None)
    try:
        while True:
            tick_start = time.monotonic()
            pending = getattr(ctrl, "command_pending", None)
            try:
                if sender is not None and reader is not None:
                    if pending is not None and pending():
                        # A command is waiting for `ok`. Keep the link free and
                        # send the last known state instead of another poll.
                        pins = reader() or ""
                    else:
                        await sender(b"?")
                        await asyncio.sleep(0.012)
                        pins = reader() or ""
                else:
                    pins = _letters_from_endstops(await ctrl.read_endstops())
            except Exception:
                pins = ""
            await websocket.send_text(
                json.dumps(
                    {
                        "kind": "limits",
                        "t": round(time.time() * 1000.0, 1),
                        "raw": pins,
                        "axes": {axis: axis in pins for axis in LIMIT_AXES},
                    },
                    separators=(",", ":"),
                )
            )
            remaining = interval - (time.monotonic() - tick_start)
            if remaining > 0:
                await sleep_precise(remaining)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        with suppress(Exception):
            await websocket.close()


class WsHub:
    """Broadcasts 10 Hz state telemetry and immediate asynchronous machine events."""

    def __init__(self, engine: MachineEngine, rate_hz: float = 10.0) -> None:
        self.engine = engine
        self.rate_hz = max(1.0, rate_hz)
        self._clients: set[WebSocket] = set()
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)

        engine.add_event_listener(self.enqueue_event)

    def enqueue_event(self, event: dict[str, Any]) -> None:
        with suppress(asyncio.QueueFull):
            self._event_queue.put_nowait({"kind": "event", **event})

    async def start(self) -> None:
        _raise_timer_resolution()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._broadcast_loop(), name=f"ws-{self.rate_hz:g}hz")

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        async with self._lock:
            for ws in list(self._clients):
                with suppress(Exception):
                    await ws.close()
            self._clients.clear()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        async with self._lock:
            self._clients.add(ws)
        # Immediately push initial snapshot on connect
        await self._send_safe(ws, json.dumps(self.engine.build_state_snapshot()))

    async def disconnect(self, ws: WebSocket) -> None:
        async with self._lock:
            self._clients.discard(ws)

    async def _send_safe(self, ws: WebSocket, payload: str) -> bool:
        try:
            await ws.send_text(payload)
            return True
        except Exception:
            return False

    async def _broadcast(self, payload: str) -> None:
        async with self._lock:
            targets = list(self._clients)
        if not targets:
            return
        results = await asyncio.gather(*(self._send_safe(ws, payload) for ws in targets), return_exceptions=True)
        dead = [ws for ws, ok in zip(targets, results) if ok is not True]
        if dead:
            async with self._lock:
                for ws in dead:
                    self._clients.discard(ws)

    @staticmethod
    def _snapshot_sig(snap: dict[str, Any]) -> str:
        details = snap.get("controllers", {}).get("details", {})
        masked_details = {
            k: {
                **v,
                "last_rx_age_s": None,
                "last_frame_age_s": None,
                "tx_count": 0,
                "rx_count": 0,
                "frame_count": 0,
            }
            for k, v in details.items()
        }
        comparable = {
            **snap,
            "t": 0,
            "controllers": {**snap.get("controllers", {}), "details": masked_details},
        }
        return json.dumps(comparable, sort_keys=True, separators=(",", ":"))

    async def _broadcast_loop(self) -> None:
        interval = 1.0 / self.rate_hz
        last_sig: str | None = None
        last_sent = 0.0
        next_tick = time.monotonic()
        while True:
            # Fixed schedule: the work below must not stretch the period.
            next_tick += interval
            try:
                has_clients = bool(self._clients)
                while not self._event_queue.empty():
                    ev = self._event_queue.get_nowait()
                    if has_clients:
                        await self._broadcast(json.dumps(ev))

                if has_clients:
                    snapshot = self.engine.build_state_snapshot()
                    sig = self._snapshot_sig(snapshot)
                    now = time.monotonic()
                    if sig != last_sig or (now - last_sent) >= 1.0:
                        await self._broadcast(json.dumps(snapshot))
                        last_sig = sig
                        last_sent = now
                else:
                    last_sig = None
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

            delay = next_tick - time.monotonic()
            if delay > -interval:
                # On time, or only a little late: sleep the rest. A small
                # lateness is not skipped, so the average rate stays exactly
                # at the configured value.
                if delay > 0:
                    await sleep_precise(delay)
            else:
                # More than one frame behind (slow client or a stalled loop).
                # Start again from now, so it never sends a burst of catch-up
                # frames that would flood the link.
                next_tick = time.monotonic()

    async def handle_client(self, ws: WebSocket) -> None:
        await self.connect(ws)
        try:
            while True:
                # Keep socket open and ignore/ping incoming keepalives
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            await self.disconnect(ws)
