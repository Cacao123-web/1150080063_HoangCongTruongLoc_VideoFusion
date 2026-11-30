@echo off
cd /d "%~dp0"
.venv\Scripts\python.exe manage.py check-db
if errorlevel 1 (
 echo Check PostgreSQL service, database name and credentials in .env.
 pause
 exit /b 1
)
echo PostgreSQL ready. Next: 02_CREATE_ADMIN.bat, then 03_START_WINDOWS.bat.
pause
