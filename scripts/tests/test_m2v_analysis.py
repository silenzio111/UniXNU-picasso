"""Regression checks for capture boundaries and sampled telemetry interpretation."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "analyze-picasso-m2v.py"


def table(index, callback, gpu=None, extra=""):
    timing = f"PICASSO_GPU_TABLE 2 E{index} age=100us scheduled=200us gpu={gpu}us\n" if gpu else ""
    return ("PICASSO_GPU_TABLE begin seq=1\n"
            f"PICASSO_GPU_TABLE 0 S c{index}/0 d{index}\n"
            f"PICASSO_GPU_TABLE 1 K{index} t={index}.000s rp1 dr22 kpx2531 fkg15300 cs0 bl0 xr0 xl0 pb16 ps16 ctc={callback}us\n"
            + timing + extra + "PICASSO_GPU_TABLE end\n")


class CaptureAnalysis(unittest.TestCase):
    def analyze(self, text):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "capture.log"
            log.write_text(text)
            return json.loads(subprocess.check_output([sys.executable, str(SCRIPT), str(log)], text=True))

    def test_kernel_banner_delimits_boot_when_cdc_reset_is_lost(self):
        result = self.analyze("PICASSO CDC: reset begin\nDarwin Kernel Version old\n"
                              + table(80, 99999) + "Darwin Kernel Version new\n" + table(2, 5000, 3000))
        self.assertEqual(result["sampled_commits"], 1)
        self.assertEqual(result["callback_ms"]["median"], 5)

    def test_stale_rows_outside_current_ring_are_ignored(self):
        stale = "PICASSO_GPU_TABLE 45 K2 t=2.000s rp1 dr22 kpx2531 fkg15300 cs0 bl0 xr0 xl0 pb16 ps16 ctc=99999us\n"
        result = self.analyze(table(100, 5000, 3000, stale))
        self.assertEqual(result["sampled_commits"], 1)
        self.assertEqual(result["callback_ms"]["median"], 5)

    def test_trailing_reboot_command_keeps_completed_boot_without_banner(self):
        result = self.analyze("PICASSO_HID plan armed time_ms=100 home=0 swipe=8 swipe_delay_s=125\n"
                              + table(100, 5000, 3000) + "PICASSO CDC: reset begin\n")
        self.assertEqual(result["sampled_commits"], 1)
        self.assertEqual(result["gpu_ms"]["median"], 3)

    def test_later_callback_preserves_observed_gpu_time(self):
        result = self.analyze(table(100, 0) + table(100, 5000, 3000) + table(100, 5000))
        self.assertEqual(result["callback_ms"]["n"], 1)
        self.assertEqual(result["gpu_ms"]["median"], 3)

    def test_disabled_swipe_plan_has_no_first_gesture(self):
        result = self.analyze("PICASSO_HID plan armed time_ms=100 home=0 swipe=0 swipe_delay_s=125\n"
                              + table(100, 5000))
        self.assertIsNone(result["first_gesture_device_seconds"])

    def test_gpu_range_deltas_preserve_inclusive_times(self):
        a = table(100, 5000, extra="PICASSO_GPU_TABLE 3 TP cb=10/100000us rp=10/80000us\n")
        b = table(110, 5000, extra="PICASSO_GPU_TABLE 3 TP cb=20/200000us rp=20/160000us\n")
        ranges = self.analyze(a + b)["completed_gpu_ranges"]
        self.assertEqual(ranges["command_buffers"], 10)
        self.assertEqual(ranges["ranges"]["cb"]["mean_us_per_command_buffer"], 10000)
        self.assertEqual(ranges["ranges"]["rp"]["mean_us_per_command_buffer"], 8000)

    def test_gpu_range_counter_reset_does_not_add_negative_work(self):
        a = table(100, 5000, extra="PICASSO_GPU_TABLE 3 TP cb=10/100000us rp=10/80000us\n")
        b = table(2, 5000, extra="PICASSO_GPU_TABLE 3 TP cb=1/10000us rp=1/8000us\n")
        c = table(3, 5000, extra="PICASSO_GPU_TABLE 3 TP cb=2/20000us rp=2/16000us\n")
        ranges = self.analyze(a + b + c)["completed_gpu_ranges"]
        self.assertEqual(ranges["command_buffers"], 1)
        self.assertEqual(ranges["intervals"], 1)

    def test_compute_and_resolve_ranges_are_retained(self):
        a = table(100, 5000, extra="TP cb=10/100000us co=2/50000us rs=1/900us\n")
        b = table(110, 5000, extra="TP cb=20/200000us co=22/850000us rs=11/1900us\n")
        ranges = self.analyze(a + b)["completed_gpu_ranges"]["ranges"]
        self.assertEqual(ranges["co"]["count"], 20)
        self.assertEqual(ranges["co"]["mean_us_per_command_buffer"], 80000)
        self.assertEqual(ranges["rs"]["total_us"], 1000)

    def test_exact_workloads_keep_different_pixel_coverage_separate(self):
        a = table(100, 5000, 3000)
        b = table(101, 6000, 4000).replace("fkg15300", "fkg15400")
        result = self.analyze(a + b)
        self.assertEqual(len(result["groups"]), 1)
        self.assertEqual(len(result["exact_workloads"]), 2)
        self.assertEqual({g["scissor_kpx"] for g in result["exact_workloads"]}, {15300, 15400})


if __name__ == "__main__":
    unittest.main()
