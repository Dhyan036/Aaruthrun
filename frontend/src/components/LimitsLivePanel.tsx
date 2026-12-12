import React, { useEffect, useRef, useState } from "react";
import { Panel } from "./Panel";

const LIMIT_AXES = ["X", "Y", "Z", "A", "B", "C"] as const;

interface LimitsMsg {
  kind?: string;
  t?: number;
  raw?: string;
  axes?: Record<string, boolean>;
}

/**
 * Live limit-pin monitor. Opens its own socket to /ws/limits, where the
 * backend asks GRBL for a status report 50 times a second and returns the
 * raw `Pn:` field. Use it to check a switch by hand: the lamp lights the
 * moment the pin is pulled active.
 */
export const LimitsLivePanel: React.FC = () => {
  const [raw, setRaw] = useState<string>("");
  const [axes, setAxes] = useState<Record<string, boolean>>({});
  const [connected, setConnected] = useState(false);
  const [rate, setRate] = useState(0);
  const [live, setLive] = useState(false);
  const countRef = useRef(0);

  useEffect(() => {
    if (!live) {
      setConnected(false);
      setRate(0);
      return;
    }
    let closed = false;
    let ws: WebSocket | null = null;
    let retry: ReturnType<typeof setTimeout> | null = null;

    const open = () => {
      const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(`${proto}//${window.location.host}/ws/limits`);
      ws.onopen = () => setConnected(true);
      ws.onmessage = (ev) => {
        countRef.current += 1;
        try {
          const msg = JSON.parse(ev.data as string) as LimitsMsg;
          setRaw(msg.raw ?? "");
          setAxes(msg.axes ?? {});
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
    const rateTimer = setInterval(() => {
      setRate(countRef.current);
      countRef.current = 0;
    }, 1000);

    return () => {
      closed = true;
      clearInterval(rateTimer);
      if (retry) clearTimeout(retry);
      ws?.close();
    };
  }, [live]);

  return (
    <Panel
      title="Limit Pins (live)"
      right={
        <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
          <span className="mono" style={{ fontSize: "13px", color: connected ? "var(--ok)" : "var(--text-dim)" }}>
            {live ? (connected ? `${rate} Hz` : "no link") : "paused"}
          </span>
          <button
            className="btn-sm"
            style={{ minHeight: "30px", padding: "2px 10px" }}
            onClick={() => setLive((v) => !v)}
          >
            {live ? "Stop" : "Watch"}
          </button>
        </div>
      }
      style={{ flexShrink: 0 }}
      bodyStyle={{ display: "flex", flexDirection: "column", gap: "8px" }}
    >
      <div style={{ display: "grid", gridTemplateColumns: "repeat(6, minmax(0, 1fr))", gap: "6px" }}>
        {LIMIT_AXES.map((axis) => {
          const on = Boolean(axes[axis]);
          return (
            <div
              key={axis}
              style={{
                display: "flex",
                flexDirection: "column",
                alignItems: "center",
                gap: "4px",
                padding: "6px 2px",
                borderRadius: "var(--radius-panel)",
                border: `1px solid ${on ? "var(--warn)" : "var(--border)"}`,
                background: on ? "var(--warn-bg, var(--bg-2))" : "var(--bg-0)",
              }}
            >
              <span className="mono" style={{ fontWeight: 700, fontSize: "15px" }}>
                {axis}
              </span>
              <span
                className="status-dot"
                style={{ background: on ? "var(--warn)" : "var(--ok)" }}
                title={on ? `${axis} limit triggered` : `${axis} limit clear`}
              />
            </div>
          );
        })}
      </div>
      <div style={{ display: "flex", alignItems: "baseline", gap: "8px" }}>
        <span style={{ fontSize: "13px", color: "var(--text-1)" }}>Pn:</span>
        <span className="mono" style={{ fontSize: "18px", fontWeight: 700, letterSpacing: "0.08em" }}>
          {raw || "—"}
        </span>
      </div>
      <div style={{ fontSize: "12px", color: "var(--text-dim)" }}>
        Polling runs only while this panel watches. Press Stop before you jog or send other commands.
      </div>
    </Panel>
  );
};

export default LimitsLivePanel;
