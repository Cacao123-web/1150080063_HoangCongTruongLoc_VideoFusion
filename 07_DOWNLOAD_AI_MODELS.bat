@echo off
setlocal
cd /d "%~dp0"
.venv\Scripts\python.exe setup_ai.py
if errorlevel 1 (
 echo Download failed. Check the message above. Run again to resume cached downloads.
 pause
 exit /b 1
)
echo Ready. Run 03_START_WINDOWS.bat.
pause
