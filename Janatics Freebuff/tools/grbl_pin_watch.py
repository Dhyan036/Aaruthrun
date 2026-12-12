#!/usr/bin/env python3
"""Watch GRBL limit inputs and print the axis letter of every change.

GRBL reports the state of every limit pin in the Pn: field of the
status report, even when hard limits are off ($21=0).  So this test
needs no settings write and no firmware upload.

Touch one pin at a time to GND.  When the pin is a limit input, a line
like "   12.4s  Pn:A" appears.  A pin that is not a limit input shows
no new line.

Usage:  python3 grbl_pin_watch.py /dev/ttyACM0 600
"""

import sys
import time

import serial

PORT = sys.argv[1] if len(sys.argv) > 1 else "/dev/ttyACM0"
SECONDS = int(sys.argv[2]) if len(sys.argv) > 2 else 300

p = serial.Serial(PORT, 115200, timeout=0.2)
time.sleep(2.0)                 # let the board finish its reset
p.reset_input_buffer()

start = time.time()
end = start + SECONDS
last = None
seen = {}
line_count = 0
print("watching %s for %d s" % (PORT, SECONDS), flush=True)

try:
    while time.time() < end:
        p.write(b"?")
        time.sleep(0.2)
        raw = p.read(400).decode(errors="replace")

        for line in raw.splitlines():
            line = line.strip()
            if not line.startswith("<"):
                continue
            line_count += 1
            field = ""
            for part in line.strip("<>").split("|"):
                if part.startswith("Pn:"):
                    field = part[3:]
                    break
            if field != last:
                last = field
                stamp = "%6.1fs" % (time.time() - start)
                print("%s  Pn:%s" % (stamp, field if field else "-"), flush=True)
                for ch in field:
                    seen.setdefault(ch, stamp)

        if line_count and line_count % 100 == 0:
            print("--- alive, %d status lines, Pn:%s" % (line_count, last or "-"), flush=True)
            line_count += 1

    print("--- summary ---", flush=True)
    if seen:
        for ch in sorted(seen):
            print("axis %s  first seen %s" % (ch, seen[ch]), flush=True)
    else:
        print("no limit pin was triggered", flush=True)
finally:
    p.close()
