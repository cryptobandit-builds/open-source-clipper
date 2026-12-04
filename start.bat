@echo off
REM Double-click this file on Windows to launch the Open Source Clipper web UI.
cd /d "%~dp0"

where py >nul 2>nul && (set PY=py -3) || (set PY=python)

where ffmpeg >nul 2>nul || (
  echo WARNING: ffmpeg was not found. Install it with:  winget install Gyan.FFmpeg
)

if not exist .venv (
  echo First run: creating a virtual environment and installing dependencies...
  %PY% -m venv .venv || (echo Python 3.10+ is required: https://www.python.org/downloads/ & pause & exit /b 1)
  .venv\Scripts\python -m pip install --upgrade pip
  .venv\Scripts\python -m pip install -r requirements.txt
)

.venv\Scripts\python -m web.server %*
pause
