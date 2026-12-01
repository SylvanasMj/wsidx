@echo off
setlocal
set PYTHONIOENCODING=utf-8
set PYTHONDONTWRITEBYTECODE=1

set "PYEXE=%WSIDX_PYTHON%"
if not defined PYEXE if defined LOCALAPPDATA if exist "%LOCALAPPDATA%\Python\pythoncore-3.14-64\python.exe" set "PYEXE=%LOCALAPPDATA%\Python\pythoncore-3.14-64\python.exe"
if not defined PYEXE goto resolve_fallback
"%PYEXE%" "%~dp0wsidx.py" %*
exit /b %ERRORLEVEL%

:resolve_fallback
if not defined LOCALAPPDATA (
  echo [wsidx] LOCALAPPDATA is not set; refusing to use the PATH python shim. Set WSIDX_PYTHON to python.exe.
  exit /b 2
)
set "PYEXE=python"
"%PYEXE%" "%~dp0wsidx.py" %*
exit /b %ERRORLEVEL%
