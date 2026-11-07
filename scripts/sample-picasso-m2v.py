#!/usr/bin/env python3
"""Sample m2v telemetry while capture-picasso-usb-console.py keeps CDC open.

Each request records host time and the raw capture offset. gpu-table includes
the frontend's commit timestamps; a command buffer is not a displayed frame.
"""
import argparse
import json
import os
from pathlib import Path
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", default="/dev/cu.usbmodemPICASSO011")
    parser.add_argument("--capture-log", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--duration", type=float, default=60)
    parser.add_argument("--interval", type=float, default=4)
    args = parser.parse_args()
    if args.interval < 1 or args.duration <= 0:
        parser.error("Require interval >= 1 second and duration > 0")
    if not args.capture_log.is_file():
        parser.error("Start the long-running CDC capture first")
    # Opening the writer does not change the capture reader's terminal settings.
    fd = os.open(args.port, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        with args.output.open("x") as output:
            began = time.monotonic()
            index = 0
            while time.monotonic() - began < args.duration:
                command = "ps" if index % 8 == 7 else "gpu-table"
                row = dict(index=index, command=command, wall_ns=time.time_ns(),
                           elapsed=time.monotonic() - began, offset=args.capture_log.stat().st_size)
                data = (command + "\n").encode()
                if os.write(fd, data) != len(data):
                    raise OSError("Incomplete CDC command write")
                output.write(json.dumps(row) + "\n")
                output.flush()
                index += 1
                time.sleep(min(args.interval, max(0, args.duration - (time.monotonic() - began))))
    finally:
        os.close(fd)
    print("PASS: telemetry request times and capture offsets:", args.output)


if __name__ == "__main__":
    main()
