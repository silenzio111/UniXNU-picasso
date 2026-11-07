#!/usr/bin/env python3
"""Summarize sampled m2v commits and DPU flip intervals without conflating them."""
import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import re
import statistics


def percentiles(values):
    values = sorted(values)
    if not values:
        return None
    return dict(n=len(values), median=statistics.median(values),
                p95=values[math.ceil(len(values) * .95) - 1],
                maximum=values[-1])


def trace_range_summary(text, after):
    """Summarize monotonic completed ranges; parent and child times overlap."""
    totals = defaultdict(lambda: [0, 0])
    previous = None
    intervals = 0
    for table in re.findall(r"PICASSO_GPU_TABLE begin.*?PICASSO_GPU_TABLE end", text, re.S):
        times = [float(t) for t in re.findall(r" K\d+ t=([\d.]+)s", table)]
        if not times or max(times) < after:
            continue
        ranges = {m[1]: (int(m[2]), int(m[3])) for m in re.finditer(
            r"\b(cb|rp|sy|gm|cp|bin|ld|st|cl|co|rs)=(\d+)/(\d+)us", table)}
        if "cb" not in ranges:
            continue
        if previous and set(ranges) == set(previous):
            delta = {k: (v[0] - previous[k][0], v[1] - previous[k][1])
                     for k, v in ranges.items()}
            if delta["cb"][0] > 0 and all(min(v) >= 0 for v in delta.values()):
                intervals += 1
                for k, v in delta.items():
                    totals[k][0] += v[0]
                    totals[k][1] += v[1]
        previous = ranges
    buffers = totals["cb"][0]
    if not buffers:
        return None
    return dict(intervals=intervals, command_buffers=buffers,
                ranges={k: dict(count=v[0], total_us=v[1], mean_us_per_command_buffer=v[1] / buffers)
                        for k, v in totals.items()},
                limitations="Inclusive ranges overlap. Vulkan command buffers and tile ranges are not displayed frames. "
                            "Counters update asynchronously; tracing itself adds overhead.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--after-first-gesture", action="store_true")
    args = parser.parse_args()
    text = args.log.read_text(errors="replace")
    # A capture can span multiple boots; analyze only its final boot.
    # The final CDC reset line can be lost while USB disconnects. The kernel
    # banner belongs to the new boot and is a more reliable boundary.
    boundary = text.rfind("Darwin Kernel Version ")
    if boundary >= 0:
        text = text[boundary:]
    else:
        reset = text.rfind("PICASSO CDC: reset begin")
        if reset >= 0:
            # A reboot command marks the end of the current boot. If capture
            # stops before another boot arms input, keep the completed boot.
            text = text[reset:] if "PICASSO_HID plan armed" in text[reset:] else text[:reset]
    plan = re.search(r"PICASSO_HID plan armed time_ms=(\d+).*swipe=(\d+).*swipe_delay_s=(\d+)", text)
    gesture = (int(plan[1]) / 1000 + int(plan[3])) if plan and int(plan[2]) else None
    if args.after_first_gesture and gesture is None:
        parser.error("No device-time automatic gesture plan in the log")
    after = gesture if args.after_first_gesture else 0
    pattern = re.compile(
        r"PICASSO_GPU_TABLE \d+ K(\d+) t=([\d.]+)s rp(\d+) dr(\d+) kpx(\d+) fkg(\d+) "
        r"cs(\d+) bl(\d+) xr(\d+) xl(\d+) pb(\d+) ps(\d+) ctc=(\d+)us")
    records = {}
    for table in re.findall(r"PICASSO_GPU_TABLE begin.*?PICASSO_GPU_TABLE end", text, re.S):
        status = re.search(r"PICASSO_GPU_TABLE \d+ S c(\d+)/", table)
        if not status:
            continue
        newest = int(status[1])
        gpu = {int(m[1]): int(m[2]) for m in re.finditer(
            r"PICASSO_GPU_TABLE \d+ E(\d+) age=\d+us scheduled=-?\d+us gpu=(\d+)us", table)}
        for match in pattern.finditer(table):
            index = int(match[1])
            timestamp = float(match[2])
            # The kernel retains rows beyond a shorter table's end. Those can
            # belong to another process's much older ring, not this snapshot.
            if timestamp < after or not newest - 32 < index <= newest:
                continue
            record = dict(index=index, time=timestamp,
                          **dict(zip(["passes", "draws", "kpx", "scissor_kpx", "dispatches", "blits",
                                      "xr", "xr_load", "pipeline_binds", "pipeline_switches", "callback_us"],
                                     map(int, match.groups()[2:]))))
            if gpu.get(index):
                record["gpu_us"] = gpu[index]
            previous = records.get(index, {})
            if ("gpu_us" not in record and "gpu_us" in previous
                    and previous["time"] == timestamp):
                record["gpu_us"] = previous["gpu_us"]
            # An early sample can see a command buffer before its callback.
            if record["callback_us"] or index not in records:
                records[index] = record
    ordered = sorted(records.values(), key=lambda r: r["index"])
    gaps = [(b["time"] - a["time"]) * 1000 for a, b in zip(ordered, ordered[1:])
            if b["index"] == a["index"] + 1]
    groups = defaultdict(list)
    for row in ordered:
        if row["callback_us"]:
            key = (row["passes"], row["draws"], row["pipeline_binds"], row["pipeline_switches"])
            groups[key].append(row)
    grouped = [dict(passes=k[0], draws=k[1], pipeline_binds=k[2], pipeline_switches=k[3],
                    callback_ms=percentiles([r["callback_us"] / 1000 for r in v]),
                    gpu_ms=percentiles([r["gpu_us"] / 1000 for r in v if "gpu_us" in r]))
               for k, v in groups.items()]
    grouped.sort(key=lambda g: g["callback_ms"]["n"], reverse=True)
    exact = defaultdict(list)
    dimensions = ("passes", "draws", "kpx", "scissor_kpx", "pipeline_binds", "pipeline_switches")
    for row in ordered:
        if row["callback_us"]:
            exact[tuple(row[k] for k in dimensions)].append(row)
    exact_grouped = [dict(zip(dimensions, key),
                          callback_ms=percentiles([r["callback_us"] / 1000 for r in rows]),
                          gpu_ms=percentiles([r["gpu_us"] / 1000 for r in rows if "gpu_us" in r]))
                     for key, rows in exact.items()]
    exact_grouped.sort(key=lambda g: g["callback_ms"]["n"], reverse=True)
    flips = [int(m[1]) / 1000 for m in re.finditer(r"PICASSO_DPU_FRAME n=\d+ period_us=(\d+)", text)]
    result = dict(
        log=str(args.log), first_gesture_device_seconds=gesture, after_device_seconds=after,
        sampled_commits=len(ordered),
        sampled_adjacent_commit_intervals_ms=percentiles(gaps),
        callback_ms=percentiles([r["callback_us"] / 1000 for r in ordered if r["callback_us"]]),
        gpu_ms=percentiles([r["gpu_us"] / 1000 for r in ordered if "gpu_us" in r]),
        completed_gpu_ranges=trace_range_summary(text, after),
        sampled_dpu_last_flip_intervals_ms=percentiles(flips),
        completed_auto_swipes=len(re.findall(r"PICASSO_HID swipe=\d+ reports=", text)),
        automatic_input_stop_reason=(re.search(r"automatic input stopped reason=(\S+)", text)[1]
                                     if "automatic input stopped reason=" in text else None),
        groups=grouped,
        exact_workloads=exact_grouped,
        limitations="Commit intervals are not displayed FPS; callbacks include queueing/execution/notification. "
                     "DPU values are sparse last-flip samples over the whole boot, including idle, "
                     "and are not filtered by --after-first-gesture. Workload counts do not prove identical pixels.")
    encoded = json.dumps(result, indent=2) + "\n"
    if args.output:
        args.output.write_text(encoded)
    print(encoded, end="")


if __name__ == "__main__":
    main()
