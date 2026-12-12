"""Find an ESP32-CAM on the local /24 network.

1. ping sweep to fill the ARP table (retries, because the link is lossy)
2. read the ARP table, flag Espressif MAC addresses
3. probe HTTP ports on every host that answered
4. print the page title, and check :81/stream for the MJPEG header

Run on the board: python3 find_cam.py [subnet, e.g. 10.123.4]
"""

from __future__ import annotations

import concurrent.futures
import re
import socket
import subprocess
import sys

PORTS = (80, 81, 8080, 8899)
ESPRESSIF_OUI = (
    "7c:9e:bd", "30:ae:a4", "24:0a:c4", "a4:cf:12", "cc:50:e3",
    "3c:61:05", "84:f3:eb", "84:0d:8e", "5c:cf:7f", "b4:e6:2d",
    "48:3f:da", "68:c6:3a", "8c:aa:b5", "d8:bf:c0", "f4:cf:a2",
    "08:b6:1f", "ac:67:b2", "dc:4f:22", "e8:68:e7", "ec:fa:bc",
)


def ping(ip: str) -> bool:
    return subprocess.run(
        ["ping", "-c", "1", "-W", "1", ip],
        capture_output=True,
    ).returncode == 0


def probe(ip: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def http_get(ip: str, port: int, path: str = "/", timeout: float = 3.0) -> tuple[int, str, bytes]:
    try:
        with socket.create_connection((ip, port), timeout=timeout) as s:
            s.sendall(
                f"GET {path} HTTP/1.0\r\nHost: {ip}\r\nUser-Agent: find_cam\r\n\r\n".encode()
            )
            s.settimeout(timeout)
            data = b""
            while len(data) < 8192:
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
    except (OSError, socket.timeout) as exc:
        return 0, f"error: {exc}", b""
    head, _, body = data.partition(b"\r\n\r\n")
    text = head.decode("latin-1", "replace")
    m = re.match(r"HTTP/\d\.\d (\d+)", text)
    return (int(m.group(1)) if m else 0), text, body[:600]


def read_arp() -> dict[str, str]:
    out = subprocess.run(["ip", "neigh"], capture_output=True, text=True).stdout
    macs = {}
    for line in out.splitlines():
        m = re.match(r"(\d+\.\d+\.\d+\.\d+).*lladdr ([0-9a-f:]{17})", line)
        if m:
            macs[m.group(1)] = m.group(2)
    return macs


def main() -> int:
    if len(sys.argv) > 1:
        subnet = sys.argv[1]
    else:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout
        subnet = out.split()[0].rsplit(".", 1)[0]
    print(f"scanning {subnet}.1-254 (ping sweep, 2 rounds)", flush=True)
    hosts = [f"{subnet}.{i}" for i in range(1, 255)]

    reachable: set[str] = set()
    for round_no in (1, 2):
        with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
            for ip, ok in zip(hosts, pool.map(ping, hosts)):
                if ok:
                    reachable.add(ip)
        print(f"  round {round_no}: {len(reachable)} host(s) answer ping", flush=True)

    macs = read_arp()
    print(f"arp table: {len(macs)} entry/entries", flush=True)
    for ip, mac in sorted(macs.items()):
        print(f"  {ip}  {mac}  ({mac[:8]})", flush=True)

    espressif = {ip for ip, mac in macs.items() if mac[:8] in ESPRESSIF_OUI}
    print(f"espressif macs: {sorted(espressif) or '-'}", flush=True)

    candidates = sorted(set(reachable) | set(macs) | espressif)
    live: dict[str, list[int]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
        futures = {pool.submit(probe, ip, p): (ip, p) for ip in candidates for p in PORTS}
        for fut in concurrent.futures.as_completed(futures):
            ip, port = futures[fut]
            if fut.result():
                live.setdefault(ip, []).append(port)

    for ip in sorted(candidates, key=lambda x: (x not in espressif, x)):
        ports = sorted(live.get(ip, []))
        tag = " ESPRESSIF" if ip in espressif else ""
        print(f"\n{ip} mac={macs.get(ip, '?')}{tag} open={ports or '-'}")
        for port in ports:
            status, head, body = http_get(ip, port)
            title = re.search(rb"<title>(.*?)</title>", body, re.S | re.I)
            ctype = re.search(r"(?im)^content-type:.*$", head)
            print(f"  :{port} GET / -> {status} {ctype.group(0) if ctype else ''}")
            if title:
                print(f"    title: {title.group(1).decode('latin-1', 'replace')[:60]}")
            if port == 81:
                st, hd, _ = http_get(ip, 81, "/stream", timeout=3.0)
                ct = re.search(r"(?im)^content-type:.*$", hd)
                print(f"    GET /stream -> {st} {ct.group(0) if ct else ''}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
