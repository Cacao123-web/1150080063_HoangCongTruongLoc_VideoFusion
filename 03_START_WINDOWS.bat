@echo off
cd /d "%~dp0"
.venv\Scripts\python.exe manage.py check
if errorlevel 1 (
 echo Missing dependencies. Read HUONG_DAN_CAI_DAT.md.
 pause
 exit /b 1
)
start "" http://127.0.0.1:8000
.venv\Scripts\python.exe run.py
pause
