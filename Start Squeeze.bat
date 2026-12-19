@echo off
start "" pyw "%~dp0Squeeze.pyw"
if errorlevel 1 (
  echo Python is not installed. Install it from python.org/downloads
  echo and tick "Add Python to PATH" during setup, then try again.
  pause
)
