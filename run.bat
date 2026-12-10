@echo off
rem Start AirTrace on Windows with the real boards on USB.
rem Double-click this file. The first run creates .venv and installs the packages.
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo First run: creating the virtual environment...
  py -3.12 -m venv .venv || python -m venv .venv
  if errorlevel 1 goto :failed
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 goto :failed
)

start "" cmd /c "timeout /t 4 >nul & start http://127.0.0.1:8000"
".venv\Scripts\python.exe" -m backend.main
if errorlevel 1 goto :failed
goto :end

:failed
echo.
echo AirTrace did not start. Read the message above.
pause
:end
