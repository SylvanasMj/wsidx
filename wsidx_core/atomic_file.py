"""Retry short Windows sharing conflicts without changing the atomic operation."""

import os
from time import monotonic, sleep


def retry_permission(operation, *args, timeout=0.08):
    deadline = monotonic() + timeout
    while True:
        try:
            return operation(*args)
        except PermissionError:
            remaining = deadline - monotonic()
            if os.name != "nt" or remaining <= 0:
                raise
            sleep(min(0.02, remaining))
