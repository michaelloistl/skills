"""Whether this machine is short of memory: Linux pressure stall information, else macOS's pressure level and swap."""

import re
import subprocess
from pathlib import Path

PSI = Path("/proc/pressure/memory")
LEVELS = {1: "normal", 2: "warning", 4: "critical"}
GB = 1024 ** 3
UNITS = {"K": 1024, "M": 1024 ** 2, "G": GB}


def sysctl(name):
    try:
        done = subprocess.run(["sysctl", "-n", name], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def linux_stall():
    try:
        found = re.search(r"^some .*?avg10=([\d.]+)", PSI.read_text(), re.M)
    except OSError:
        return None
    return float(found.group(1)) if found else None


def read_memory(max_stall=5.0, max_swap_gb=None):
    """(reading, shortage): `shortage` is None when memory is fine or cannot be read. `max_stall` is the Linux limit in
    percent; `max_swap_gb` the macOS one, by default the size of RAM, as macOS grows its swap file on demand."""
    stall = linux_stall()
    if stall is not None:
        return (f"memory {stall:.1f}% (max {max_stall:.0f})",
                f"memory {stall:.0f}% > {max_stall:.0f}%" if stall > max_stall else None)
    readings, shortages = [], []
    level = sysctl("kern.memorystatus_vm_pressure_level")
    if level.isdigit():
        name = LEVELS.get(int(level), f"level {level}")
        readings.append(f"memory {name}")
        if int(level) > 1:
            shortages.append(f"memory pressure {name}")
    used = re.search(r"used = ([\d.]+)([KMG])", sysctl("vm.swapusage"))
    ram = sysctl("hw.memsize")
    if max_swap_gb is None and ram.isdigit():
        max_swap_gb = int(ram) / GB
    if used and max_swap_gb is not None:
        swap = float(used.group(1)) * UNITS[used.group(2)] / GB
        readings.append(f"swap {swap:.1f} GB (max {max_swap_gb:.0f})")
        if swap > max_swap_gb:
            shortages.append(f"swap {swap:.0f} GB > {max_swap_gb:.0f} GB")
    return ", ".join(readings) or "memory unknown", "; ".join(shortages) or None
