import React, { useEffect, useRef, useState } from "react";
import { Panel } from "./Panel";

interface Line {
  ts: number;
  dir: string;
  line: string;
}

const MAX_LINES = 400;

/**
 * Live GRBL serial console. Every queued command the backend sends (TX) and
 * every reply line it receives (RX) arrives here as it happens. Status polls
 * (`?`) are not shown, so the text stays readable.
 */
export const SerialConsole: React.FC = () => {
  const [lines, setLines] = useState<Line[]>([]);
  const [connected, setConnected] = useState(false);
  const boxRef = useRef<HTMLDivElement | null>(null);
  const stickRef = useRef(true);

  useEffect(() => {
    let closed = false;
    let ws: WebSocket | null = null;
    let retry: ReturnType<typeof setTimeout> | null = null;

    const open = () => {
      const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(`${proto}//${window.location.host}/ws/serial`);
      ws.onopen = () => setConnected(true);
      ws.onmessage = (ev) => {
        try {
          const msg = JSON.parse(ev.data as string) as { kind?: string; lines?: Line[] };
          if (!msg.lines || msg.lines.length === 0) return;
          setLines((prev) => [...prev, ...msg.lines!].slice(-MAX_LINES));
        } catch {
          // ignore a malformed frame
        }
      };
      ws.onclose = () => {
        setConnected(false);
        if (!closed) retry = setTimeout(open, 1500);
      };
      ws.onerror = () => ws?.close();
    };

    open();
    return () => {
      closed = true;
      if (retry) clearTimeout(retry);
      ws?.close();
    };
  }, []);

  useEffect(() => {
    const box = boxRef.current;
    if (box && stickRef.current) box.scrollTop = box.scrollHeight;
  }, [lines]);

  return (
    <Panel
      title="Serial Console"
      right={
        <span className="mono" style={{ fontSize: "13px", color: connected ? "var(--ok)" : "var(--warn)" }}>
          {connected ? "live" : "no link"}
        </span>
      }
      style={{ flexShrink: 0 }}
      bodyStyle={{ display: "flex", flexDirection: "column", gap: "6px", padding: "8px" }}
    >
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <span style={{ fontSize: "12px", color: "var(--text-dim)" }}>
          GRBL {lines.length} lines
        </span>
        <button className="btn-sm" style={{ minHeight: "30px", padding: "2px 10px" }} onClick={() => setLines([])}>
          Clear
        </button>
      </div>
      <div
        ref={boxRef}
        onScroll={(e) => {
          const el = e.currentTarget;
          stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
        }}
        className="mono"
        style={{
          height: "190px",
          overflowY: "auto",
          background: "var(--bg-0)",
          border: "1px solid var(--border)",
          borderRadius: "var(--radius-panel)",
          padding: "6px 8px",
          fontSize: "12px",
          lineHeight: 1.45,
          whiteSpace: "pre-wrap",
          wordBreak: "break-word",
        }}
      >
        {lines.length === 0 && (
          <div style={{ color: "var(--text-dim)" }}>Waiting for commands. Jog, home or read settings.</div>
        )}
        {lines.map((l, i) => {
          const isTx = l.dir.startsWith("TX");
          return (
            <div key={`${l.ts}-${i}`} style={{ color: isTx ? "var(--info)" : "var(--ok)" }}>
              <span style={{ color: "var(--text-dim)" }}>
                {new Date(l.ts * 1000).toLocaleTimeString()} {isTx ? "→" : "←"}{" "}
              </span>
              {l.line}
            </div>
          );
        })}
      </div>
    </Panel>
  );
};

export default SerialConsole;
