#!/usr/bin/env python3
"""Send GRBL commands and print the replies.

Usage:
    python3 grbl_cmd.py /dev/ttyACM0 '$21' '$21=1' '?'
"""
import sys
import time

import serial


def send(ser, cmd, wait=1.0):
    ser.write((cmd + "\n").encode())
    ser.flush()
    end = time.time() + wait
    out = b""
    while time.time() < end:
        chunk = ser.read(300)
        if chunk:
            out += chunk
    return out.decode("ascii", "replace").strip()


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    ser = serial.Serial(sys.argv[1], 115200, timeout=0.2)
    time.sleep(2.0)
    ser.reset_input_buffer()
    for cmd in sys.argv[2:]:
        print(">> %s" % cmd)
        print("<< %s" % send(ser, cmd))
    ser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
