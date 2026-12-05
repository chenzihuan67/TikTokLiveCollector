@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist "_runtime\python\pythonw.exe" (
  echo [ERROR] runtime not installed. Run RUN_ME.cmd
  pause
  exit /b 1
)
if not exist "_runtime_state" mkdir "_runtime_state"
if not exist "_runtime_state\xdg" mkdir "_runtime_state\xdg"
if not exist "_runtime_state\home" mkdir "_runtime_state\home"
if not exist "_runtime_state\appdata" mkdir "_runtime_state\appdata"
if not exist "_runtime_state\localappdata" mkdir "_runtime_state\localappdata"
set "TLC_RUNTIME_ROOT=%~dp0_runtime_state"
set "XDG_CACHE_HOME=%~dp0_runtime_state\xdg"
set "HOME=%~dp0_runtime_state\home"
set "APPDATA=%~dp0_runtime_state\appdata"
set "LOCALAPPDATA=%~dp0_runtime_state\localappdata"
"%~dp0_runtime\python\pythonw.exe" "%~dp0gui.py"
