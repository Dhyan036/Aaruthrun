#!/usr/bin/env python3
"""Learn which GRBL axis each Mega limit pin belongs to.

The script asks for one pin at a time. You hold the pin on GND, press Enter,
and the script records the Pn: field that GRBL reports. No timing needed.

Usage:
    python3 grbl_pin_learn.py /dev/ttyACM0 39,40,42,44,51,53
"""
import sys
import time

import serial

SAMPLE_SECONDS = 2.5


def status_lines(ser, seconds):
    """Poll '?' for a while, return every line that contains 'Pn:'."""
    end = time.time() + seconds
    seen = []
    while time.time() < end:
        ser.write(b"?")
        ser.flush()
        time.sleep(0.15)
        raw = ser.read(400)
        if not raw:
            continue
        for line in raw.replace(b"\r", b"\n").split(b"\n"):
            text = line.decode("ascii", "replace").strip()
            if "Pn:" in text and text not in seen:
                seen.append(text)
    return seen


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    port = sys.argv[1]
    pins = [p.strip() for p in sys.argv[2].split(",") if p.strip()]

    ser = serial.Serial(port, 115200, timeout=0.2)
    time.sleep(2.0)
    ser.reset_input_buffer()

    print("Settle. Do not touch any pin yet.")
    baseline = status_lines(ser, 1.5)
    print("baseline:", baseline[-1] if baseline else "no reply")

    results = {}
    for pin in pins:
        print()
        print("Hold PIN %s on a Mega GND pin. Keep it there." % pin)
        input("Then press Enter here: ")
        lines = status_lines(ser, SAMPLE_SECONDS)
        pn = "-"
        for line in lines:
            for part in line.split("|"):
                if part.startswith("Pn:"):
                    pn = part
        results[pin] = pn
        if pn == "Pn:-":
            print("  pin %s -> no Pn change" % pin)
        else:
            print("  pin %s -> %s" % (pin, pn))
        input("Release the pin, then press Enter: ")

    print()
    print("==== RESULT ====")
    print("pin   Pn")
    for pin in pins:
        print("%-5s %s" % (pin, results[pin]))
    print("================")
    ser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
