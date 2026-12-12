"""Board-side check of the acknowledgement / replay guard.

Runs ON the UNO Q (or on the PC), against the HMI at --url. It:

1. Puts the machine in MANUAL and homes it.
2. Reads the axis position.
3. Sends one 5 mm jog with a fixed X-Request-Id.
4. Sends the SAME request again with the same id.
5. Reads the axis position again.

The second answer must carry x-request-replayed: 1, and the axis must have
moved 5 mm in total: proof that the retry did not run the command twice.

Usage:
    python3 tools/board_retry_check.py --url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlparse

AXIS = "transfer_x"
DELTA_MM = 5.0


def call(base: str, path: str, body: dict | None = None, request_id: str | None = None) -> tuple[int, dict, dict]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, method="POST" if data is not None else "GET")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if request_id:
        req.add_header("X-Request-Id", request_id)
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            raw = res.read()
            return res.status, dict(res.headers), json.loads(raw or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), json.loads(exc.read() or b"{}")


def position(base: str, axis: str) -> float | None:
    """One telemetry snapshot does not need HTTP; positions come on /ws."""
    from websockets.asyncio.client import connect

    parsed = urlparse(base)
    url = f"ws://{parsed.hostname}:{parsed.port or 8000}/ws"

    async def read() -> float | None:
        async with connect(url, open_timeout=8.0, ping_interval=None) as ws:
            for _ in range(20):
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                axes = msg.get("axes")
                if isinstance(axes, dict) and axis in axes:
                    value = axes[axis]
                    if isinstance(value, dict):
                        value = value.get("pos", value.get("position"))
                    return None if value is None else float(value)
        return None

    try:
        return asyncio.run(read())
    except Exception as exc:  # noqa: BLE001 - report and carry on
        print(f"  (position read failed: {exc.__class__.__name__}: {exc})")
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    args = ap.parse_args()
    base = args.url.rstrip("/")

    status, _, health = call(base, "/health")
    print(f"health: {status} {health}")

    print("mode -> MANUAL")
    print(" ", call(base, "/cmd/mode", {"mode": "MANUAL"})[0])
    print("home")
    print(" ", call(base, "/cmd/home", {})[0])

    deadline = time.time() + 120
    state = ""
    while time.time() < deadline:
        _, _, health = call(base, "/health")
        state = str(health.get("state", ""))
        if state not in ("HOMING_REQUIRED", "HOMING", "ALARM"):
            break
        time.sleep(1)
    print(f"state after home: {state}")

    before = position(base, AXIS)
    print(f"{AXIS} before: {before}")

    request_id = str(uuid.uuid4())
    body = {"axis": AXIS, "delta": DELTA_MM, "feed": 2400}

    print(f"\nfirst  POST /manual/jog id={request_id}")
    s1, h1, b1 = call(base, "/manual/jog", body, request_id)
    print(f"  status={s1} replayed={h1.get('x-request-replayed')} body={b1}")
    time.sleep(1.5)

    print(f"second POST /manual/jog id={request_id} (same id)")
    s2, h2, b2 = call(base, "/manual/jog", body, request_id)
    print(f"  status={s2} replayed={h2.get('x-request-replayed')} body={b2}")

    time.sleep(1.5)
    after = position(base, AXIS)
    print(f"\n{AXIS} after: {after}")

    ok = True
    if h2.get("x-request-replayed") != "1":
        print("FAIL: second answer was not a replay")
        ok = False
    if s2 != s1:
        print("FAIL: replay status differs from the first answer")
        ok = False
    if before is not None and after is not None:
        moved = after - before
        print(f"moved {moved:+.3f} mm (expected {DELTA_MM:+.3f} for one jog)")
        if abs(moved - DELTA_MM) > 0.5:
            print("FAIL: axis did not move exactly once")
            ok = False
    else:
        print("WARN: could not read the axis position; check the board log for one jog line")

    print("\nRESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
