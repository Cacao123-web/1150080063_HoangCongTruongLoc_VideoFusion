@echo off
setlocal
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
 echo Run 01_INSTALL_WINDOWS.bat first.
 pause
 exit /b 1
)
.venv\Scripts\python.exe -m pip install --upgrade pip
if errorlevel 1 goto failed
.venv\Scripts\python.exe -m pip install "torch==2.7.1" "torchvision==0.22.1" --index-url https://download.pytorch.org/whl/cpu
if errorlevel 1 goto failed
.venv\Scripts\python.exe -m pip install -r requirements-ai.txt
if errorlevel 1 goto failed
echo Installed. Install and open Ollama, then run 07_DOWNLOAD_AI_MODELS.bat.
pause
exit /b 0
:failed
echo Installation failed. Copy the error above; do not continue to step 07 yet.
pause
exit /b 1
