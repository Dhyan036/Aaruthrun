"""HMI speed and network reliability test.

Measures, against a running JANATICS HMI:

1. TCP connect time to the HTTP port.
2. HTTP round trip on /health (small command path).
3. Payload endpoints (/config, /recipes, /production, /alarms).
4. Static page load: index.html, then every asset it references.
5. WebSocket telemetry: message rate, gaps, and the delay between the
   board's timestamp `t` and the moment the message arrives here.

Read-only: it sends GET requests and opens one WebSocket. It never sends a
machine command, so nothing moves and no setting changes.

Usage:
    python tools/net_speedtest.py --url http://10.123.4.128:8000
    python tools/net_speedtest.py --url http://10.123.4.128:8000 --save
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests
from websockets.asyncio.client import connect as ws_connect


def stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {}
    ordered = sorted(values)
    idx = lambda p: ordered[min(len(ordered) - 1, int(round(p / 100 * (len(ordered) - 1))))]
    return {
        "n": len(ordered),
        "min": ordered[0],
        "p50": idx(50),
        "p95": idx(95),
        "max": ordered[-1],
        "mean": statistics.fmean(ordered),
    }


def fmt(v: float, unit: str = "ms") -> str:
    if unit == "ms":
        return f"{v * 1000:.1f} ms"
    return f"{v:.2f} {unit}"


def print_stats(name: str, s: dict[str, float]) -> None:
    if not s:
        print(f"{name}: no samples")
        return
    print(
        f"{name}: n={int(s['n'])}  min={fmt(s['min'])}  p50={fmt(s['p50'])}  "
        f"p95={fmt(s['p95'])}  max={fmt(s['max'])}  mean={fmt(s['mean'])}"
    )


def tcp_connect_times(host: str, port: int, count: int = 20) -> list[float]:
    import socket

    out: list[float] = []
    for _ in range(count):
        s = socket.socket()
        s.settimeout(5.0)
        start = time.perf_counter()
        try:
            s.connect((host, port))
            out.append(time.perf_counter() - start)
        except OSError:
            pass
        finally:
            s.close()
    return out


def http_times(base: str, samples: int) -> tuple[list[float], int, int]:
    times: list[float] = []
    errors = 0
    total_bytes = 0
    session = requests.Session()
    for _ in range(samples):
        start = time.perf_counter()
        try:
            res = session.get(base + "/health", timeout=5.0)
            times.append(time.perf_counter() - start)
            total_bytes += len(res.content)
            if res.status_code != 200:
                errors += 1
        except requests.RequestException:
            errors += 1
        time.sleep(0.01)
    session.close()
    return times, errors, total_bytes


def clock_skew(base: str) -> float | None:
    """Board clock minus PC clock, from the HTTP Date header (1 s resolution)."""
    try:
        res = requests.head(base + "/health", timeout=5.0)
        date = res.headers.get("date")
        if not date:
            return None
        board = datetime.strptime(date, "%a, %d %b %Y %H:%M:%S %Z").replace(tzinfo=timezone.utc)
        return board.timestamp() - time.time()
    except Exception:
        return None


def payload_report(base: str) -> list[tuple[str, int, float]]:
    rows: list[tuple[str, int, float]] = []
    for path in ("/config", "/recipes", "/production", "/alarms"):
        try:
            start = time.perf_counter()
            res = requests.get(base + path, timeout=10.0)
            took = time.perf_counter() - start
            rows.append((path, len(res.content), took))
        except requests.RequestException as exc:
            rows.append((f"{path} ({exc.__class__.__name__})", 0, 0.0))
    return rows


def static_report(base: str, max_assets: int = 8) -> list[tuple[str, int, float]]:
    rows: list[tuple[str, int, float]] = []
    try:
        start = time.perf_counter()
        index = requests.get(base + "/", timeout=10.0)
        rows.append(("/", len(index.content), time.perf_counter() - start))
    except requests.RequestException as exc:
        rows.append((f"/ ({exc.__class__.__name__})", 0, 0.0))
        return rows

    refs = sorted(set(re.findall(r'(?:src|href)="(/assets/[^"]+)"', index.text)))
    for ref in refs[:max_assets]:
        try:
            start = time.perf_counter()
            res = requests.get(base + ref, timeout=20.0)
            rows.append((ref, len(res.content), time.perf_counter() - start))
        except requests.RequestException as exc:
            rows.append((f"{ref} ({exc.__class__.__name__})", 0, 0.0))
    return rows


async def ws_report(base: str, seconds: float) -> dict[str, object]:
    parsed = urlparse(base)
    url = f"ws://{parsed.hostname}:{parsed.port or 80}/ws"
    arrivals: list[float] = []
    latencies: list[float] = []
    snapshots = 0
    events = 0
    errors: list[str] = []

    try:
        async with ws_connect(url, open_timeout=8.0, ping_interval=None) as ws:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=max(0.5, end - time.monotonic()))
                except asyncio.TimeoutError:
                    break
                now = time.time()
                arrivals.append(now)
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if msg.get("kind") == "event":
                    events += 1
                    continue
                snapshots += 1
                t = msg.get("t")
                if isinstance(t, (int, float)) and t > 0:
                    latencies.append(now - float(t))
    except Exception as exc:  # noqa: BLE001 - report any socket failure
        errors.append(f"{exc.__class__.__name__}: {exc}")

    gaps = [b - a for a, b in zip(arrivals, arrivals[1:])]
    span = (arrivals[-1] - arrivals[0]) if len(arrivals) > 1 else 0.0
    return {
        "snapshots": snapshots,
        "events": events,
        "rate": (snapshots / span) if span > 0 else 0.0,
        "gaps": gaps,
        "latencies": latencies,
        "errors": errors,
        "span": span,
    }


def verdict(http_s: dict[str, float], http_errors: int, ws: dict[str, object]) -> list[str]:
    lines: list[str] = []
    p95 = http_s.get("p95", 99.0)
    if http_errors == 0 and p95 < 0.050:
        lines.append("HTTP command path: GOOD. A button press answers in well under 50 ms.")
    elif p95 < 0.150:
        lines.append("HTTP command path: OK for the HMI. Keep an eye on the p95 value.")
    else:
        lines.append("HTTP command path: SLOW. Check Wi-Fi signal and the board load.")

    gaps = ws.get("gaps", [])
    gap_s = stats(list(gaps)) if gaps else {}
    lat = ws.get("latencies", [])
    lat_s = stats(list(lat)) if lat else {}
    if ws.get("errors"):
        lines.append("WebSocket: FAILED. Live data will freeze in the browser.")
    elif gap_s and gap_s.get("max", 0) > 2.0:
        lines.append(
            f"WebSocket: GAPS. Longest silent period {fmt(gap_s['max'])}. "
            "The screen will look stuck during that time."
        )
    elif gap_s:
        rate = float(ws.get("rate", 0.0))
        if rate >= 5.0:
            note = f"Machine active: {rate:.1f} messages per second."
        else:
            note = (
                f"Machine idle: {rate:.1f} messages per second. "
                "The server sends 1 Hz when nothing changes and 10 Hz while the machine runs."
            )
        lines.append(
            f"WebSocket: STABLE. Longest silent period {fmt(gap_s['max'])}. {note}"
        )
    if lat_s:
        offset = lat_s.get("min", 0.0)
        corrected = [v - offset for v in lat]
        cs = stats(corrected)
        lines.append(
            f"Telemetry delay over the link: median {fmt(cs['p50'])}, p95 {fmt(cs['p95'])}, "
            f"worst {fmt(cs['max'])}. Clock offset removed: {offset:+.2f} s."
        )
    return lines


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://10.123.4.128:8000")
    ap.add_argument("--http-samples", type=int, default=200)
    ap.add_argument("--ws-seconds", type=float, default=20.0)
    ap.add_argument("--save", action="store_true", help="write a Markdown report next to this script")
    args = ap.parse_args()

    base = args.url.rstrip("/")
    parsed = urlparse(base)
    host, port = parsed.hostname or "127.0.0.1", parsed.port or 80

    out: list[str] = []

    def say(line: str = "") -> None:
        print(line)
        out.append(line)

    say(f"HMI speed test  {base}  {datetime.now().astimezone().isoformat(timespec='seconds')}")
    try:
        health = requests.get(base + "/health", timeout=5.0)
        say(f"Health: {health.status_code} {health.text.strip()[:120]}")
    except requests.RequestException as exc:
        say(f"Health: FAILED ({exc})")
        return 2

    skew = clock_skew(base)
    say(f"Board clock vs PC: {'unknown' if skew is None else f'{skew:+.1f} s'}")
    say("")

    say("-- TCP connect to the HTTP port")
    print_stats("tcp", stats(tcp_connect_times(host, port)))
    say("")

    say("-- HTTP GET /health")
    times, errors, _ = http_times(base, args.http_samples)
    http_s = stats(times)
    print_stats("http", http_s)
    spikes = sum(1 for v in times if v > 0.1)
    say(f"http: errors={errors} of {args.http_samples}, samples over 100 ms={spikes}")
    say("")

    say("-- Payload endpoints")
    for path, size, took in payload_report(base):
        say(f"{path:<14} {size / 1024:8.1f} kB  {fmt(took)}")
    say("")

    say("-- Static page load")
    total = 0.0
    for path, size, took in static_report(base):
        total += took
        say(f"{path:<40} {size / 1024:8.1f} kB  {fmt(took)}")
    say(f"total for the first screen: {fmt(total)}")
    say("")

    say(f"-- WebSocket /ws for {args.ws_seconds:.0f} s")
    ws = asyncio.run(ws_report(base, args.ws_seconds))
    say(f"snapshots={ws['snapshots']} events={ws['events']} rate={ws['rate']:.2f}/s")
    if ws["gaps"]:
        print_stats("gap between messages", stats(list(ws["gaps"])))
    if ws["latencies"]:
        raw_lat = list(ws["latencies"])
        print_stats("telemetry age (raw, clocks uncorrected)", stats(raw_lat))
        offset = min(raw_lat)
        corrected = [v - offset for v in raw_lat]
        print_stats("telemetry age (clock offset removed)", stats(corrected))
        print(f"time from send to receive, with clock offset {offset:+.2f} s")
    if ws["errors"]:
        say(f"websocket error: {ws['errors']}")
    say("")

    say("-- Verdict")
    for line in verdict(http_s, errors, ws):
        say("* " + line)

    if args.save:
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        name = f"net_speedtest_{stamp}.md"
        with open(name, "w", encoding="utf-8") as fh:
            fh.write("# HMI speed test\n\n```\n" + "\n".join(out) + "\n```\n")
        print(f"saved {name}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
