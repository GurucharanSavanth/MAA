@echo off
setlocal
if not exist "%~dp0..\Shared\python-3.13.11\python.exe" (
  echo Run Windows\install.bat first.
  pause
  exit /b 1
)
"%~dp0..\Shared\python-3.13.11\python.exe" -B "%~dp0runtime.py" %*
set "rc=%errorlevel%"
if not "%rc%"=="0" pause
exit /b %rc%
