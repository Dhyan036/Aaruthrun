"""Drive the real HMI in a headless browser and prove the retry path.

Prerequisites:
    python tools/flaky_proxy.py --listen 8010 --target 8000 --drops 1

The proxy drops the reply to the first POST /manual/jog. This script opens the
HMI through the proxy, enables manual jog, presses one jog button, and records:
  * the banner text the operator sees,
  * the axis position before and after (read from the live WebSocket),
  * a screenshot.

A single jog of +step must move the axis by exactly that step. A double
execution would move it twice.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests
import websockets

EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
CDP_PORT = 9222
HMI_URL = "http://127.0.0.1:8010/?ui=classic"
OUT_DIR = Path(__file__).resolve().parent.parent / "backups"

JS_HELPERS = r"""
window.__hmi = {
  clickText(text) {
    const b = [...document.querySelectorAll('button')]
      .find(el => el.textContent.replace(/\s+/g, ' ').trim() === text);
    if (b) { b.click(); return true; }
    return false;
  },
  axisRow(label) {
    const leaf = [...document.querySelectorAll('div,span')]
      .filter(el => el.children.length === 0 && el.textContent.trim() === label)[0];
    if (!leaf) return null;
    let node = leaf;
    for (let i = 0; i < 8 && node; i++) {
      if (node.querySelectorAll('button').length >= 3) return node;
      node = node.parentElement;
    }
    return null;
  },
  jogButtons(label) {
    const row = window.__hmi.axisRow(label);
    if (!row) return [];
    return [...row.querySelectorAll('button')].map(b => b.textContent.replace(/\s+/g, ' ').trim());
  },
  pressPlus(label) {
    const row = window.__hmi.axisRow(label);
    if (!row) return 'row not found';
    const btn = [...row.querySelectorAll('button')]
      .find(b => b.textContent.trim().startsWith('+'));
    if (!btn) return 'plus not found';
    if (btn.disabled) return 'plus disabled';
    btn.click();
    return 'clicked ' + btn.textContent.replace(/\s+/g, ' ').trim();
  },
  axisPosition(label) {
    const row = window.__hmi.axisRow(label);
    if (!row) return null;
    const v = row.querySelector('.num-val');
    return v ? v.textContent.trim() : null;
  },
  bannerLines() {
    const hits = [];
    document.querySelectorAll('.notice-bar').forEach(el => {
      const t = (el.textContent || '').replace(/\s+/g, ' ').trim();
      const style = getComputedStyle(el);
      if (t) hits.push(`${t} [display=${style.display} visible=${el.offsetParent !== null}]`);
    });
    return hits;
  }
};
"""


class CDP:
    def __init__(self, ws_url: str) -> None:
        self.ws_url = ws_url
        self.ws = None
        self.next_id = 0

    async def connect(self) -> None:
        self.ws = await websockets.connect(self.ws_url, max_size=20 * 1024 * 1024)

    async def call(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        mid = self.next_id
        await self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(await self.ws.recv())
            if msg.get("id") == mid:
                return msg

    async def js(self, expr: str):
        res = await self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        return res.get("result", {}).get("result", {}).get("value")


def start_edge(profile: str) -> subprocess.Popen:
    args = [
        EDGE,
        "--headless=new",
        f"--remote-debugging-port={CDP_PORT}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-gpu",
        "--window-size=1400,900",
        "about:blank",
    ]
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def wait_for_cdp(timeout: float = 25.0) -> str:
    end = time.time() + timeout
    while time.time() < end:
        try:
            targets = requests.get(f"http://127.0.0.1:{CDP_PORT}/json/list", timeout=1).json()
            for t in targets:
                if t.get("type") == "page":
                    return t["webSocketDebuggerUrl"]
        except Exception:
            pass
        time.sleep(0.5)
    raise RuntimeError("Chrome DevTools endpoint did not start")


async def ws_positions(seconds: float = 0.8) -> dict[str, float]:
    """Read axis positions from the live telemetry (through the same HMI)."""
    end = time.monotonic() + seconds
    async with websockets.connect("ws://127.0.0.1:8000/ws") as ws:
        while time.monotonic() < end:
            msg = json.loads(await ws.recv())
            if msg.get("axes"):
                return {k: round(v["pos"], 2) for k, v in msg["axes"].items()}
    return {}


async def run() -> int:
    profile = tempfile.mkdtemp(prefix="hmi-edge-")
    edge = start_edge(profile)
    result: dict = {}
    try:
        ws_url = wait_for_cdp()
        cdp = CDP(ws_url)
        await cdp.connect()
        await cdp.call("Page.enable")
        await cdp.call("Runtime.enable")
        await cdp.call("Page.navigate", {"url": HMI_URL})
        await asyncio.sleep(5.0)
        await cdp.js(JS_HELPERS)

        result["title"] = await cdp.js("document.title")
        result["nav_click"] = await cdp.js("window.__hmi.clickText('Jog')")
        await asyncio.sleep(1.5)
        result["enable_manual"] = await cdp.js("window.__hmi.clickText('Enable manual jog')")
        await asyncio.sleep(2.0)

        before = await ws_positions()
        result["before"] = before
        result["buttons"] = await cdp.js("window.__hmi.jogButtons('Linear Transfer Shuttle')")

        banners: list[tuple[float, str]] = []
        started = time.monotonic()
        result["click"] = await cdp.js("window.__hmi.pressPlus('Linear Transfer Shuttle')")
        early_shot = None
        for _ in range(60):
            await asyncio.sleep(0.15)
            elapsed = time.monotonic() - started
            for line in await cdp.js("window.__hmi.bannerLines()") or []:
                if all(line != text for _, text in banners):
                    banners.append((round(elapsed, 2), line))
            if early_shot is None and 0.45 < elapsed < 1.2:
                shot0 = await cdp.call("Page.captureScreenshot", {"format": "png"})
                data0 = shot0.get("result", {}).get("data")
                if data0:
                    OUT_DIR.mkdir(parents=True, exist_ok=True)
                    early_shot = OUT_DIR / "retry-banner.png"
                    early_shot.write_bytes(base64.b64decode(data0))
        result["banners"] = banners
        result["banner_shot"] = str(early_shot) if early_shot else None
        result["dom_position"] = await cdp.js("window.__hmi.axisPosition('Linear Transfer Shuttle')")

        await asyncio.sleep(1.0)
        result["after"] = await ws_positions()

        shot = await cdp.call("Page.captureScreenshot", {"format": "png"})
        data = shot.get("result", {}).get("data")
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        path = OUT_DIR / "retry-proof.png"
        if data:
            path.write_bytes(base64.b64decode(data))
        result["screenshot"] = str(path)

        print(json.dumps(result, indent=2))
        return 0
    finally:
        edge.terminate()
        try:
            edge.wait(timeout=10)
        except Exception:
            edge.kill()


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
