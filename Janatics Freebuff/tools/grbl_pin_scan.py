#!/usr/bin/env python3
"""Label the Mega limit pins with their GRBL axis letter, without any keypress.

The script shows a big prompt for each pin. You hold that pin on GND while the
prompt is on screen. The script polls GRBL the whole time and prints the Pn:
field it saw. No input needed from you.

Usage:
    python3 grbl_pin_scan.py /dev/ttyACM0 39,40,42,44,51,53 [hold_seconds]
"""
import sys
import time

import serial

HOLD_SECONDS = 15.0
GAP_SECONDS = 4.0


def pn_of(text):
    for part in text.split("|"):
        if part.startswith("Pn:"):
            return part
    return None


def poll_block(ser, seconds, on_progress=None):
    """Poll '?' for a while. Return every Pn value seen, in order."""
    seen = []
    end = time.time() + seconds
    last_note = 0.0
    while time.time() < end:
        ser.write(b"?")
        ser.flush()
        time.sleep(0.15)
        raw = ser.read(400)
        if raw:
            for line in raw.replace(b"\r", b"\n").split(b"\n"):
                text = line.decode("ascii", "replace").strip()
                if not text or "Pn:" not in text:
                    continue
                pn = pn_of(text)
                if pn and pn not in seen:
                    seen.append(pn)
                    note = "      >>> GRBL says %s" % pn
                    seen_note = note
                else:
                    seen_note = None
                if seen_note:
                    print(seen_note, flush=True)
        if on_progress and time.time() - last_note > 3.0:
            last_note = time.time()
            print("      %2.0f s left" % (end - time.time()), flush=True)
    return seen


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    port = sys.argv[1]
    pins = [p.strip() for p in sys.argv[2].split(",") if p.strip()]
    hold = float(sys.argv[3]) if len(sys.argv) > 3 else HOLD_SECONDS

    ser = serial.Serial(port, 115200, timeout=0.2)
    time.sleep(2.0)
    ser.reset_input_buffer()

    print("Settle. Hands off the pins.", flush=True)
    base = poll_block(ser, 2.0)
    print("baseline Pn: %s" % (base if base else "none"), flush=True)
    if base and base != ["Pn:-"]:
        print("NOTE: a pin is already on GND. Remove it.", flush=True)

    results = {}
    for i, pin in enumerate(pins, 1):
        print("", flush=True)
        print("=" * 46, flush=True)
        print("  %d of %d   >>> HOLD PIN %s ON GND NOW <<<" % (i, len(pins), pin), flush=True)
        print("=" * 46, flush=True)
        seen = poll_block(ser, hold, on_progress=True)
        real = [p for p in seen if p not in ("Pn:-",)]
        results[pin] = real
        print("  pin %s -> %s" % (pin, ", ".join(real) if real else "no Pn change"), flush=True)
        print("  >>> RELEASE PIN %s <<<" % pin, flush=True)
        poll_block(ser, GAP_SECONDS)

    print("", flush=True)
    print("==== RESULT ====", flush=True)
    print("pin   Pn", flush=True)
    for pin in pins:
        print("%-5s %s" % (pin, ", ".join(results[pin]) if results[pin] else "-"), flush=True)
    print("================", flush=True)
    ser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
