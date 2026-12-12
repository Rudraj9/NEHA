@echo off
REM Double-click to launch NEHA's holographic desktop app.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [NEHA] Virtual environment not found. Run: python -m venv .venv ^&^& .venv\Scripts\pip install -r requirements.txt
  pause
  exit /b 1
)
".venv\Scripts\python.exe" desktop.py
if errorlevel 1 pause
