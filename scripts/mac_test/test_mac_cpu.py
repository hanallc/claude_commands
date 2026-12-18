from __future__ import annotations

from contextlib import redirect_stderr
import ctypes
import io
import json
from types import SimpleNamespace
import sys
from typing import cast
import unittest
from unittest import mock

from scripts.build_queue.remote_use import BoxCpu, CpuNotReported
from scripts.mac_test import mac_cpu


class MacCpuTests(unittest.TestCase):
    def test_mac_sampler_reports_the_whole_host_busy_percent(self) -> None:
        previous = mac_cpu.HostCpuTicks(10, 20, 30, 40)
        for ticks, baseline, code, expected in (
            ((30, 30, 70, 50), previous, 0, 50.0),
            ((10, 20, 50, 40), previous, 0, 0.0),
            ((10, 20, 30, 40), previous, 0, CpuNotReported()),
            ((9, 30, 70, 50), previous, 0, CpuNotReported()),
            ((30, 30, 70, 50), mac_cpu.HostCpuNotReported(), 0, CpuNotReported()),
            ((30, 30, 70, 50), previous, 5, CpuNotReported()),
        ):
            with self.subTest(ticks=ticks, baseline=baseline, code=code):
                def host_statistics(host: int, flavor: int, data: ctypes.c_void_p, count: ctypes.c_void_p) -> int:
                    self.assertEqual((host, flavor), (22, 3))
                    size = cast(int, ctypes.cast(count, ctypes.POINTER(ctypes.c_uint32))[0])
                    self.assertEqual(size, 4)
                    address = ctypes.cast(data, ctypes.c_void_p).value
                    assert address is not None
                    (ctypes.c_uint32 * 4).from_address(address)[:] = ticks
                    return code

                library = SimpleNamespace(mach_host_self=mock.Mock(return_value=22),
                                          host_statistics=mock.Mock(side_effect=host_statistics))
                stderr = io.StringIO()
                with redirect_stderr(stderr), mock.patch.object(ctypes, "CDLL", return_value=library):
                    exec(mac_cpu.host_sample_source(baseline), {"ctypes": ctypes, "sys": sys})
                sample, diagnostics = mac_cpu.split_host_sample(stderr.getvalue())
                self.assertEqual(diagnostics, "")
                if code:
                    self.assertEqual(stderr.getvalue(), "")
                    self.assertEqual(sample, mac_cpu.HostCpuNotReported())
                else:
                    self.assertEqual(len(stderr.getvalue().splitlines()), 1)
                    self.assertEqual(sample, mac_cpu.HostCpuSample(mac_cpu.HostCpuTicks(*ticks), expected))

    def test_cpu_sample_lines_do_not_hide_ssh_diagnostics(self) -> None:
        line = mac_cpu.SAMPLE_PREFIX + "10 20 30 40 84.5\n"
        warning = "Warning: SSH diagnostics\n"
        good = mac_cpu.HostCpuSample(mac_cpu.HostCpuTicks(10, 20, 30, 40), 84.5)
        for text, expected in (
            (warning, mac_cpu.HostCpuNotReported()), (line + warning, good), (warning + line, good),
            (warning + line + line, mac_cpu.HostCpuNotReported()),
            (warning + line.replace("84.5", "nan"), mac_cpu.HostCpuNotReported()),
            (warning + line.replace("10 20", "10 -20"), mac_cpu.HostCpuNotReported()),
        ):
            with self.subTest(text=text):
                self.assertEqual(mac_cpu.split_host_sample(text), (expected, warning))

    def test_mac_run_mean_uses_only_its_samples_across_cache_reads(self) -> None:
        first, later, reused = (1, 10.0), (2, 20.0), (1, 40.0)
        old_cache = mac_cpu.reading_from_record(None)
        ticks = mac_cpu.HostCpuTicks(1, 2, 20, 3)
        reading = old_cache.update(mac_cpu.HostCpuSample(ticks, CpuNotReported()), (), (first,))
        self.assertEqual(reading.share_for(*first), CpuNotReported())
        reading = reading.update(mac_cpu.HostCpuSample(ticks, 80.0), (first,), (first, later))
        self.assertEqual(reading.share_for(*first), BoxCpu(80.0, 80.0))
        self.assertEqual(reading.share_for(*later), CpuNotReported())

        saved = cast(object, json.loads(json.dumps(mac_cpu.reading_record(reading))))
        reading = mac_cpu.reading_from_record(saved)
        self.assertEqual(reading.ticks, ticks)
        reading = reading.update(mac_cpu.HostCpuNotReported(), (first, later), (first, later))
        self.assertEqual(reading.share_for(*first), CpuNotReported())
        self.assertEqual(reading.runs, (mac_cpu.MacRunCpu(*first, mac_cpu.MacCpuMeanOnly(80.0), 1),))
        self.assertEqual(reading.ticks, mac_cpu.HostCpuNotReported())
        reading = reading.update(mac_cpu.HostCpuSample(ticks, 0.0), (first, later), (first, later))
        self.assertEqual(reading.share_for(*first), BoxCpu(0.0, 40.0))
        self.assertEqual(reading.share_for(*later), BoxCpu(0.0, 0.0))
        reading = reading.update(mac_cpu.HostCpuSample(ticks, 40.0), (first, later), (reused, later))
        self.assertEqual(reading.share_for(*reused), CpuNotReported())
        self.assertEqual(reading.share_for(*first), CpuNotReported())
        self.assertEqual(reading.share_for(*later), BoxCpu(40.0, 20.0))
