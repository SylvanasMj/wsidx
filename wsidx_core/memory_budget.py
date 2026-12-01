"""Physical memory and retained Python object sizes."""

import sys
from functools import lru_cache


MIB = 1024 * 1024


def retained_size(value, limit):
    seen = set()
    total = 0

    def visit(item):
        nonlocal total
        identity = id(item)
        if identity in seen:
            return
        seen.add(identity)
        total += sys.getsizeof(item)
        if total > limit:
            return
        if isinstance(item, dict):
            for key, element in item.items():
                visit(key)
                visit(element)
                if total > limit:
                    break
        elif isinstance(item, (list, tuple)):
            for element in item:
                visit(element)
                if total > limit:
                    break

    visit(value)
    return total


@lru_cache(maxsize=1)
def _windows_memory():
    import ctypes
    from ctypes.wintypes import DWORD, ULARGE_INTEGER

    class MemoryStatus(ctypes.Structure):
        _fields_ = [("length", DWORD), ("load", DWORD)] + [
            (field, ULARGE_INTEGER) for field in
            ("total", "available", "page_total", "page_available", "virtual_total",
             "virtual_available", "extended_virtual")]

    sample = ctypes.WinDLL("kernel32").GlobalMemoryStatusEx
    sample.argtypes = (ctypes.POINTER(MemoryStatus),)
    sample.restype = ctypes.wintypes.BOOL

    def read():
        values = MemoryStatus()
        values.length = ctypes.sizeof(values)
        return (values.total, values.available) if sample(ctypes.byref(values)) else None

    return read


def physical_memory():
    """Return (total, available) in bytes, or None if unavailable."""
    try:
        if sys.platform == "win32":
            return _windows_memory()()
        if sys.platform == "linux":
            from pathlib import Path

            values = {}
            for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
                key, _, tail = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    values[key] = int(tail.split()[0]) * 1024
            return values["MemTotal"], values["MemAvailable"]
    except (OSError, ValueError, KeyError):
        return None
    return None
