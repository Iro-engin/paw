"""Read available host memory using each platform's native interfaces."""

import re
import sys
from collections.abc import Callable
from pathlib import Path

from paw.adapters.runner import run

_FREE = re.compile(r"System-wide memory free percentage:\s*(\d+(?:\.\d+)?)%")


def parse_free_pct(text: str) -> float:
    m = _FREE.search(text)
    if not m:
        raise ValueError("memory_pressure output has no free percentage line")
    return float(m.group(1))


def _linux_free_pct() -> float:
    memory = {}
    for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
        name, _, value = line.partition(":")
        if name in ("MemAvailable", "MemTotal"):
            memory[name] = int(value.split()[0])
    return 100 * memory["MemAvailable"] / memory["MemTotal"]


def _windows_free_pct() -> float:
    import ctypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                    ("total_physical", ctypes.c_uint64), ("available_physical", ctypes.c_uint64),
                    ("total_page_file", ctypes.c_uint64), ("available_page_file", ctypes.c_uint64),
                    ("total_virtual", ctypes.c_uint64), ("available_virtual", ctypes.c_uint64),
                    ("available_extended_virtual", ctypes.c_uint64)]

    status = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
    get_status = ctypes.WinDLL("kernel32", use_last_error=True).GlobalMemoryStatusEx
    get_status.argtypes = (ctypes.POINTER(MemoryStatus),)
    get_status.restype = ctypes.c_int
    if not get_status(ctypes.byref(status)):
        raise ctypes.WinError(ctypes.get_last_error())
    return 100 * status.available_physical / status.total_physical


def free_memory_pct(read: Callable[[], str] | None = None) -> float:
    if read is not None:
        return parse_free_pct(read())
    if sys.platform == "linux":
        return _linux_free_pct()
    if sys.platform == "win32":
        return _windows_free_pct()
    return parse_free_pct(run(["memory_pressure", "-Q"]))
