@echo off
REM ============================================================================
REM Toggle_AI_Bot.bat — Smart Start/Stop toggle for AI Bot, Offloader, Overseer, & Manifest
REM ============================================================================

cd /d "%~dp0"

REM Use local .venv Python if present; otherwise fall back to system python/pythonw
set "PY_EXE=python.exe"
set "PYW_EXE=pythonw.exe"
if exist ".venv\Scripts\python.exe" set "PY_EXE=.venv\Scripts\python.exe"
if exist ".venv\Scripts\pythonw.exe" set "PYW_EXE=.venv\Scripts\pythonw.exe"

REM Check if any of the four background scripts are currently running
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$targets = @('ai_bot.py', 'offloader.py', 'overseer.py', 'manifest.py'); " ^
  "$running = Get-CimInstance Win32_Process | Where-Object { ($_.Name -match '^pythonw?\.exe$') -and ($_.CommandLine -match ($targets -join '|')) }; " ^
  "if ($running) { exit 0 } else { exit 1 }"

if %errorlevel%==0 (
    echo [TOGGLE] Active processes detected. Shutting down AI Bot suite...
    powershell -NoProfile -ExecutionPolicy Bypass -Command ^
      "$targets = @('ai_bot.py', 'offloader.py', 'overseer.py', 'manifest.py'); " ^
      "Get-CimInstance Win32_Process | Where-Object { ($_.Name -match '^pythonw?\.exe$') -and ($_.CommandLine -match ($targets -join '|')) } | ForEach-Object { " ^
      "  Write-Host ('Stopping PID ' + $_.ProcessId + ': ' + $_.CommandLine); " ^
      "  Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue " ^
      "}"
    if exist "offloader_state.json" del /f /q "offloader_state.json"
    if exist "daemon_heartbeats.json" del /f /q "daemon_heartbeats.json"
    if exist "system_health.json" del /f /q "system_health.json"
    if exist "lms_cli.lock" del /f /q "lms_cli.lock"
    echo [TOGGLE] AI Bot suite stopped cleanly.
    timeout /t 2 /nobreak >nul
    exit /b 0
) else (
    REM Run Sentinel pre-flight syntax & secret check before launching daemons
    if exist "purposed\sentinel.py" (
        echo [TOGGLE] Running Sentinel pre-flight check...
        "%PY_EXE%" "purposed\sentinel.py"
        if errorlevel 1 (
            echo.
            echo [TOGGLE ABORTED] Sentinel detected syntax errors! Fix them before launching.
            pause
            exit /b 1
        )
    )

    echo [TOGGLE] Starting AI Bot, Offloader, Overseer, and Manifest silently...
    start "" "%PYW_EXE%" "offloader.py"
    timeout /t 1 /nobreak >nul
    start "" "%PYW_EXE%" "overseer.py"
    timeout /t 1 /nobreak >nul
    start "" "%PYW_EXE%" "manifest.py"
    timeout /t 1 /nobreak >nul
    start "" "%PYW_EXE%" "ai_bot.py"
    echo [TOGGLE] AI Bot suite launched.
    timeout /t 2 /nobreak >nul
    exit /b 0
)
