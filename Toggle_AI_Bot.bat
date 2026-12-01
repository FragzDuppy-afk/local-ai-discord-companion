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
  "$targets = @('manifest.py', 'ai_bot.py', 'overseer.py', 'offloader.py'); " ^
  "$running = Get-CimInstance Win32_Process | Where-Object { ($_.Name -match '^pythonw?\.exe$') -and ($_.CommandLine -match ($targets -join '|')) }; " ^
  "if ($running) { exit 0 } else { exit 1 }"

if %errorlevel%==0 (
    echo [TOGGLE] Active processes detected. Shutting down AI Bot suite in safe order...
    
    REM Terminate manifest.py FIRST so Amber's auto-healer cannot respawn daemons mid-shutdown
    powershell -NoProfile -ExecutionPolicy Bypass -Command ^
      "$order = @('manifest.py', 'ai_bot.py', 'overseer.py', 'offloader.py'); " ^
      "foreach ($t in $order) { " ^
      "  Get-CimInstance Win32_Process | Where-Object { ($_.Name -match '^pythonw?\.exe$') -and ($_.CommandLine -match $t) } | ForEach-Object { " ^
      "    Write-Host ('Stopping ' + $t + ' (PID ' + $_.ProcessId + ')'); " ^
      "    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue " ^
      "  }; " ^
      "  Start-Sleep -Milliseconds 300 " ^
      "}"

    REM Clean both root and runtime\ state files so stale heartbeats/locks never block next boot
    for %%F in (offloader_state.json daemon_heartbeats.json system_health.json lms_cli.lock lockout.flag) do (
        if exist "%%F" del /f /q "%%F"
        if exist "runtime\%%F" del /f /q "runtime\%%F"
    )

    echo [TOGGLE] AI Bot suite stopped cleanly.
    timeout /t 2 /nobreak >nul
    exit /b 0
) else (
    REM Clear any leftover lockout flags before starting fresh
    if exist "lockout.flag" del /f /q "lockout.flag"
    if exist "runtime\lockout.flag" del /f /q "runtime\lockout.flag"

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

    echo [TOGGLE] Starting Offloader, Overseer, AI Bot, and Manifest silently...
    start "" "%PYW_EXE%" "offloader.py"
    timeout /t 1 /nobreak >nul
    start "" "%PYW_EXE%" "Overseer.py"
    timeout /t 1 /nobreak >nul
    start "" "%PYW_EXE%" "AI_Bot.py"
    timeout /t 2 /nobreak >nul
    start "" "%PYW_EXE%" "manifest.py"
    echo [TOGGLE] AI Bot suite launched.
    timeout /t 2 /nobreak >nul
    exit /b 0
)
