"""HTTP proxy that drops the reply to one chosen request.

Used to prove the HMI's acknowledgement and retry path for real: the server
receives the command and runs it, but the answer never reaches the browser, so
the browser must retry with the same X-Request-Id.

    python tools/flaky_proxy.py --listen 8010 --target 8000 --drop-path /manual/jog --drops 1

Everything else is passed through unchanged. WebSocket traffic is piped raw.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from urllib.parse import urlparse

LISTEN_HOST = "127.0.0.1"
TARGET_HOST = "127.0.0.1"


def log(msg: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    print(f"[{stamp}] {msg}", flush=True)


class Proxy:
    def __init__(self, target_port: int, drop_path: str, drops: int) -> None:
        self.target_port = target_port
        self.drop_path = drop_path
        self.drops_left = drops
        self.seen: list[str] = []

    async def handle(self, creader: asyncio.StreamReader, cwriter: asyncio.StreamWriter) -> None:
        try:
            while True:
                try:
                    head = await creader.readuntil(b"\r\n\r\n")
                except (asyncio.IncompleteReadError, ConnectionResetError):
                    return
                if not head:
                    return

                lines = head.decode("latin-1").split("\r\n")
                method, path, _ = (lines[0].split(" ") + ["", "", ""])[:3]
                headers = {}
                for line in lines[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()

                name = headers.get("x-request-id")
                if name:
                    self.seen.append(f"{method} {path} id={name}")
                    log(f"command {method} {path} id={name}")

                # Force uncompressed answers, so every reply has a length.
                headers.pop("accept-encoding", None)
                header_text = "\r\n".join(
                    [lines[0]] + [f"{k}: {v}" for k, v in headers.items()]
                ) + "\r\n\r\n"

                body = b""
                length = int(headers.get("content-length", "0") or 0)
                if length:
                    body = await creader.readexactly(length)

                ureader, uwriter = await asyncio.open_connection(TARGET_HOST, self.target_port)
                uwriter.write(header_text.encode("latin-1") + body)
                await uwriter.drain()

                if headers.get("upgrade", "").lower() == "websocket":
                    log(f"websocket {path} opened")
                    await self._pipe(creader, uwriter, ureader, cwriter)
                    return

                # Read the whole answer.
                try:
                    rhead = await ureader.readuntil(b"\r\n\r\n")
                except asyncio.IncompleteReadError:
                    return
                rlines = rhead.decode("latin-1").split("\r\n")
                status = rlines[0]
                rheaders = {}
                for line in rlines[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        rheaders[k.strip().lower()] = v.strip()

                rbody = b""
                if "content-length" in rheaders:
                    rbody = await ureader.readexactly(int(rheaders["content-length"]))
                else:
                    rbody = await ureader.read()
                    uwriter.close()

                replay = rheaders.get("x-request-replayed", "0")
                if name:
                    log(f"answer {status.split(' ')[1] if ' ' in status else status} "
                        f"replayed={replay} id={name}")

                drop = self.drops_left > 0 and path.startswith(self.drop_path) and method == "POST"
                if drop:
                    self.drops_left -= 1
                    log(f"DROP reply for {method} {path} id={name} (drops left {self.drops_left})")
                    uwriter.close()
                    cwriter.close()
                    return

                cwriter.write(rhead + rbody)
                await cwriter.drain()
                uwriter.close()
                # One request per connection. Without a reused keep-alive socket
                # the browser cannot silently re-send the command itself, so a
                # dropped reply reaches the page as a real fetch error.
                cwriter.close()
                return
        except (ConnectionResetError, BrokenPipeError):
            return
        finally:
            try:
                cwriter.close()
            except Exception:
                pass

    async def _pipe(self, cr: asyncio.StreamReader, uw: asyncio.StreamWriter,
                    ur: asyncio.StreamReader, cw: asyncio.StreamWriter) -> None:
        async def one_way(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            try:
                while True:
                    chunk = await src.read(65536)
                    if not chunk:
                        break
                    dst.write(chunk)
                    await dst.drain()
            except Exception:
                pass
            finally:
                try:
                    dst.close()
                except Exception:
                    pass

        await asyncio.gather(one_way(cr, uw), one_way(ur, cw))


async def main_async(args: argparse.Namespace) -> None:
    proxy = Proxy(urlparse(f"//{args.target}").port or 8000, args.drop_path, args.drops)
    server = await asyncio.start_server(proxy.handle, LISTEN_HOST, args.listen)
    log(f"proxy http://{LISTEN_HOST}:{args.listen} -> http://127.0.0.1:{proxy.target_port}, "
        f"drop {args.drops} reply(ies) to POST {args.drop_path}")
    async with server:
        await server.serve_forever()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", type=int, default=8010)
    ap.add_argument("--target", default="127.0.0.1:8000")
    ap.add_argument("--drop-path", default="/manual/jog")
    ap.add_argument("--drops", type=int, default=1)
    args = ap.parse_args()
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
