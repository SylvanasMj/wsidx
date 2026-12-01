"""Report Windows directory notifications with explicit loss of continuity."""

import ctypes
from ctypes import wintypes
from math import ceil
import os
from pathlib import Path
import struct


class NotificationsLost(OSError):
    pass


class Overlapped(ctypes.Structure):
    _fields_ = [("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
                ("offset", wintypes.DWORD), ("offset_high", wintypes.DWORD),
                ("event", wintypes.HANDLE)]


def _events(buffer):
    offset = 0
    try:
        while True:
            following, action, length = struct.unpack_from("<III", buffer, offset)
            end = offset + 12 + length
            if end > len(buffer) or not length or length % 2 or not 1 <= action <= 5:
                raise ValueError("invalid directory event")
            path = buffer[offset + 12:end].decode("utf-16-le").replace("\\", "/")
            yield path, action
            if not following:
                break
            if following < 12 + length or offset + following >= len(buffer):
                raise ValueError("invalid offset")
            offset += following
    except (ValueError, struct.error) as exc:
        raise NotificationsLost("目录通知格式不完整") from exc


class WindowsWatch:
    def __init__(self, root):
        if os.name != "nt":
            raise OSError("当前运行环境支持手动更新，实时目录通知需要 Windows")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle, dword, pointer = wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p
        overlapped = ctypes.POINTER(Overlapped)
        for name, result, parameters in (
            ("CreateFileW", handle, [wintypes.LPCWSTR, dword, dword, pointer, dword, dword, handle]),
            ("CreateEventW", handle, [pointer, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]),
            ("ReadDirectoryChangesW", wintypes.BOOL, [handle, pointer, dword, wintypes.BOOL,
                                                     dword, pointer, overlapped, pointer]),
            ("WaitForSingleObject", dword, [handle, dword]),
            ("GetOverlappedResult", wintypes.BOOL, [handle, overlapped, ctypes.POINTER(dword), wintypes.BOOL]),
            ("CancelIoEx", wintypes.BOOL, [handle, overlapped]),
            ("CloseHandle", wintypes.BOOL, [handle]),
            ("ResetEvent", wintypes.BOOL, [handle]),
            ("GetDriveTypeW", wintypes.UINT, [wintypes.LPCWSTR]),
        ):
            function = getattr(kernel, name)
            function.restype = result
            function.argtypes = parameters
        self.kernel = kernel
        # Directory listing access, share read/write/delete, existing directory,
        # backup semantics plus overlapped I/O.
        self.handle = kernel.CreateFileW(str(root), 1, 7, None, 3, 0x42000000, None)
        if self.handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        self.event = kernel.CreateEventW(None, True, False, None)
        if not self.event:
            failure = ctypes.WinError(ctypes.get_last_error())
            kernel.CloseHandle(self.handle)
            raise failure
        self.request = Overlapped(event=self.event)
        # Network directories reject buffers above 64 KiB. Local bursts can use more room.
        network_drive = kernel.GetDriveTypeW(Path(root).anchor) == 4
        buffer_bytes = (64 if network_drive else 256) * 1024
        self.buffer = (ctypes.c_uint32 * (buffer_bytes // ctypes.sizeof(ctypes.c_uint32)))()
        self.pending = False
        try:
            self._arm()
        except BaseException:
            self.close()
            raise

    def _arm(self):
        if not self.kernel.ResetEvent(self.event):
            raise ctypes.WinError(ctypes.get_last_error())
        self.request = Overlapped(event=self.event)
        # File/directory names, attributes, size, writes and creation.
        if not self.kernel.ReadDirectoryChangesW(
                self.handle, self.buffer, ctypes.sizeof(self.buffer), True, 0x5F,
                None, ctypes.byref(self.request), None):
            raise ctypes.WinError(ctypes.get_last_error())
        self.pending = True

    def poll(self, seconds):
        state = self.kernel.WaitForSingleObject(self.event, ceil(seconds * 1000))
        if state == 258:  # WAIT_TIMEOUT
            return ()
        if state != 0:
            raise ctypes.WinError(ctypes.get_last_error())
        length = wintypes.DWORD()
        complete = self.kernel.GetOverlappedResult(
            self.handle, ctypes.byref(self.request), ctypes.byref(length), False)
        failure = ctypes.get_last_error() if not complete else 0
        self.pending = False
        if failure not in (0, 1022):  # ERROR_NOTIFY_ENUM_DIR
            raise ctypes.WinError(failure)
        data = ctypes.string_at(self.buffer, length.value) if complete else b""
        self._arm()
        if not data:
            raise NotificationsLost("目录通知已丢失，需要重新核验")
        return tuple(_events(data))

    def close(self):
        if self.pending:
            self.kernel.CancelIoEx(self.handle, ctypes.byref(self.request))
            received = wintypes.DWORD()
            self.kernel.GetOverlappedResult(
                self.handle, ctypes.byref(self.request), ctypes.byref(received), True)
            self.pending = False
        self.kernel.CloseHandle(self.event)
        self.kernel.CloseHandle(self.handle)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
