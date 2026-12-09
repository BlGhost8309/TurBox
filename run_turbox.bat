@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set "PYTHONUTF8=1"
set "TURBOX_PYTHON=python"
if exist ".venv\Scripts\python.exe" set "TURBOX_PYTHON=.venv\Scripts\python.exe"
"%TURBOX_PYTHON%" -c "import flask, selenium" || goto :missing
start "" /b powershell -NoProfile -WindowStyle Hidden -Command "$until=(Get-Date).AddSeconds(10); do { try { $null=Invoke-WebRequest http://127.0.0.1:8765/ -UseBasicParsing -TimeoutSec 1; Start-Process http://127.0.0.1:8765/; exit } catch { Start-Sleep -Milliseconds 250 } } while ((Get-Date) -lt $until)"
"%TURBOX_PYTHON%" -B turbox_web.py
pause
exit /b
:missing
echo Install dependencies: python -m pip install -r requirements.txt
pause
exit /b 1
