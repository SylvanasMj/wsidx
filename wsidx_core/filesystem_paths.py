"""Windows filesystem paths for workspaces and their generated artifacts."""

import os


_EXTENDED = "\\\\?\\"
_EXTENDED_UNC = _EXTENDED + "UNC\\"
_WIN32_DIRECTORY_LIMIT = 248
# Build staging directories, lock files, and their children are named below
# the workspace root. Leave room for those names before reaching MAX_PATH.
_WORKSPACE_PATH_RESERVE = 80


def _extended_path(absolute):
    if absolute.startswith((_EXTENDED, "\\\\.\\")):
        return absolute
    if absolute.startswith("\\\\"):
        return _EXTENDED_UNC + absolute[2:]
    return _EXTENDED + absolute


def workspace_path(path):
    """Keep the usual spelling except where Windows needs a longer I/O path."""
    absolute = os.path.abspath(path)
    if os.name == "nt" and len(absolute.encode("utf-16-le", "surrogatepass")) // 2 >= (
            _WIN32_DIRECTORY_LIMIT - _WORKSPACE_PATH_RESERVE):
        return _extended_path(absolute)
    return absolute


def long_path(path):
    """Use extended paths for filesystem operations at any depth on Windows."""
    return _extended_path(os.path.abspath(path)) if os.name == "nt" else os.fspath(path)


def display_path(path):
    value = os.fspath(path)
    if os.name == "nt":
        if value.startswith(_EXTENDED_UNC):
            return "\\\\" + value[len(_EXTENDED_UNC):]
        if value.startswith(_EXTENDED) and value[5:6] == ":":
            return value[len(_EXTENDED):]
    return value


def sqlite_uri(path, mode):
    if os.name == "nt" and str(path).startswith(_EXTENDED):
        from urllib.parse import quote

        # Keep the UNC-form Windows filename in the URI path, with an empty
        # URI authority. Escaping also protects literal # and % in directories.
        return "file://" + quote(path.as_posix(), safe="/:") + "?mode=" + mode
    return path.as_uri() + "?mode=" + mode
