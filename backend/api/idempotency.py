"""Replay guard for retried commands.

The HMI retries a command when the network gives no answer. It reuses one
`X-Request-Id` on every try. This middleware stores the answer to the first run
and replays it for the same id, so a lost reply never runs a command twice.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

TTL_S = 120.0
MAX_ENTRIES = 512
MAX_BODY_BYTES = 65536
WAIT_FOR_RUNNING_S = 8.0
MUTATING = {"POST", "PUT", "DELETE"}

Reply = dict[str, Any]


class IdempotencyMiddleware:
    """Replay the stored answer when the same X-Request-Id arrives again."""

    def __init__(self, app: Any, ttl_s: float = TTL_S) -> None:
        self.app = app
        self.ttl_s = ttl_s
        self._replies: dict[str, Reply] = {}
        self._running: dict[str, asyncio.Event] = {}

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        raw_key = self._request_key(scope)
        if raw_key is None:
            await self.app(scope, receive, send)
            return

        cached = self._fresh_reply(raw_key)
        if cached is not None:
            await self._send_replay(cached, send)
            return

        # A retry can arrive while the first copy still runs (a long jog).
        # Wait for that copy instead of running the command again.
        running = self._running.get(raw_key)
        if running is not None:
            try:
                await asyncio.wait_for(running.wait(), timeout=WAIT_FOR_RUNNING_S)
            except asyncio.TimeoutError:
                await self._send_busy(send)
                return
            cached = self._fresh_reply(raw_key)
            if cached is not None:
                await self._send_replay(cached, send)
            else:
                await self._send_busy(send)
            return

        done = asyncio.Event()
        self._running[raw_key] = done
        reply = await self._run_and_capture(scope, receive, send)
        self._running.pop(raw_key, None)
        done.set()

        if reply is not None:
            self._store(raw_key, reply)

    # -- helpers ---------------------------------------------------------
    @staticmethod
    def _request_key(scope: dict[str, Any]) -> str | None:
        if scope.get("type") != "http" or scope.get("method", "").upper() not in MUTATING:
            return None
        for name, value in scope.get("headers", []):
            if name.lower() == b"x-request-id":
                return f"{scope['method']} {scope['path']} {value.decode('latin-1')}"
        return None

    def _fresh_reply(self, key: str) -> Reply | None:
        reply = self._replies.get(key)
        if reply is None or reply["expires"] <= time.monotonic():
            return None
        return reply

    def _store(self, key: str, reply: Reply) -> None:
        if len(self._replies) >= MAX_ENTRIES:
            now = time.monotonic()
            for stale in [k for k, v in self._replies.items() if v["expires"] <= now]:
                self._replies.pop(stale, None)
            if len(self._replies) >= MAX_ENTRIES:
                self._replies.clear()
        self._replies[key] = {**reply, "expires": time.monotonic() + self.ttl_s}

    async def _run_and_capture(self, scope: dict[str, Any], receive: Any, send: Any) -> Reply | None:
        """Pass the request through and keep a copy of the answer, if worth caching."""
        body = bytearray()
        status = {"code": 500}
        headers: list[tuple[bytes, bytes]] = []

        async def capture(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                status["code"] = int(message["status"])
                headers[:] = list(message.get("headers", []))
            elif message["type"] == "http.response.body":
                body.extend(message.get("body", b""))
            await send(message)

        await self.app(scope, receive, capture)

        if not 200 <= status["code"] < 300 or len(body) > MAX_BODY_BYTES:
            return None
        return {"status": status["code"], "headers": headers, "body": bytes(body)}

    @staticmethod
    async def _send_replay(reply: Reply, send: Any) -> None:
        headers = [h for h in reply["headers"] if h[0].lower() != b"content-length"]
        headers.append((b"content-length", str(len(reply["body"])).encode()))
        headers.append((b"x-request-replayed", b"1"))
        await send({"type": "http.response.start", "status": reply["status"], "headers": headers})
        await send({"type": "http.response.body", "body": reply["body"]})

    @staticmethod
    async def _send_busy(send: Any) -> None:
        body = json.dumps({"detail": "The same command is still running"}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 409,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
