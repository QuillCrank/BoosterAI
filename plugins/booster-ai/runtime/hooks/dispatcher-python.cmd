@echo off
setlocal DisableDelayedExpansion
set "PYLAUNCHER_ALLOW_INSTALL="
set "PYTHON_MANAGER_AUTOMATIC_INSTALL=false"
call py -3.12 -I -S -B -c "import sys; sys.exit(sys.version_info[:2] != (3, 12) or sys.version_info.releaselevel != 'final')" <nul >nul 2>&1
if errorlevel 1 (
    >&2 echo BoosterAI Dispatcher hook requires stable Python 3.12 via py -3.12.
    exit /b 2
)
py -3.12 -I -S -B "%~dp0..\scripts\dispatcher_startup_28a6d5c1.py" %*
exit /b %errorlevel%
