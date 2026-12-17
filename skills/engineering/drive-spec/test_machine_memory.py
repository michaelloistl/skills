"""Tests for machine_memory, which drive-spec and dispatch share."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import machine_memory as mm


class ReadMemory(unittest.TestCase):
    def read(self, level="1", swap_mb="2.88", ram=32 * mm.GB, psi=None, **limits):
        swap = f"total = 67584.00M  used = {swap_mb}M  free = 1.00M  (encrypted)" if swap_mb else ""
        values = {"kern.memorystatus_vm_pressure_level": level, "vm.swapusage": swap, "hw.memsize": str(ram)}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "memory"
            if psi:
                path.write_text(psi)
            with mock.patch.object(mm, "PSI", path), mock.patch.object(mm, "sysctl", values.get):
                return mm.read_memory(**limits)

    def test_macos_with_room(self):
        self.assertEqual(self.read(), ("memory normal, swap 0.0 GB (max 32)", None))

    def test_macos_pressure_is_a_shortage(self):
        self.assertEqual(self.read(level="2")[1], "memory pressure warning")
        self.assertEqual(self.read(level="4")[1], "memory pressure critical")

    def test_macos_swap_beyond_ram_is_a_shortage_at_a_normal_level(self):
        self.assertEqual(self.read(swap_mb="66310.06")[1], "swap 65 GB > 32 GB")

    def test_the_swap_limit_can_be_set(self):
        self.assertEqual(self.read(swap_mb="9216.00", max_swap_gb=8)[1], "swap 9 GB > 8 GB")

    def test_linux_reads_stall_information(self):
        psi = "some avg10={} avg60=9.00 avg300=0.00 total=1\nfull avg10=99.00 avg60=0.00 avg300=0.00 total=1\n"
        self.assertEqual(self.read(level="4", psi=psi.format("3.00")), ("memory 3.0% (max 5)", None))
        self.assertEqual(self.read(psi=psi.format("7.00"))[1], "memory 7% > 5%")

    def test_an_unreadable_machine_is_unknown_and_not_short(self):
        self.assertEqual(self.read(level="", swap_mb=None), ("memory unknown", None))


if __name__ == "__main__":
    unittest.main()
