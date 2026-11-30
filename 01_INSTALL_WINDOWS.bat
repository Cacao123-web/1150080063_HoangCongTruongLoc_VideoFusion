@echo off
setlocal
cd /d "%~dp0"
set "VF_PYTHON=3.12"
py -%VF_PYTHON% --version >nul 2>&1
if errorlevel 1 (
 echo Install Python 3.12 and Python Launcher first.
 pause
 exit /b 1
)
if not exist .venv\Scripts\python.exe py -%VF_PYTHON% -m venv .venv
if errorlevel 1 goto failed
.venv\Scripts\python.exe -m pip install --upgrade pip
if errorlevel 1 goto failed
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 goto failed
if not exist .env copy .env.example .env >nul
echo Libraries installed. Edit .env, then run 05_INIT_POSTGRES.bat.
pause
exit /b 0
:failed
echo Installation failed. Read the error above.
pause
exit /b 1
