#!/usr/bin/env python3
"""Show exactly what comes back from the GRBL port.

Read-only: it sends '?' and '$$' and prints the raw reply.
"""

import sys
import time

import serial

port = sys.argv[1] if len(sys.argv) > 1 else "/dev/ttyACM0"
baud = int(sys.argv[2]) if len(sys.argv) > 2 else 115200

print("open %s @ %d" % (port, baud), flush=True)
ser = serial.Serial(port, baud, timeout=0.5)
print("opened, dtr=%s rts=%s" % (ser.dtr, ser.rts), flush=True)

print("settling 3 s ...", flush=True)
time.sleep(3.0)
ser.reset_input_buffer()

for attempt in range(3):
    ser.write(b"?")
    ser.flush()
    data = ser.read(400)
    print("try %d: %d bytes: %r" % (attempt, len(data), data[:120]), flush=True)
    time.sleep(0.3)

print("--- readline test ---", flush=True)
for attempt in range(3):
    ser.write(b"?")
    ser.flush()
    line = ser.readline()
    print("line %d: %r" % (attempt, line), flush=True)

ser.close()
