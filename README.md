[![Unit Tests](https://github.com)](https://github.com)


# Local AI Companion & Hardware Telemetry Suite

A fault-tolerant, cross-platform (Windows & Linux) AI orchestration engine that bridges local LLMs (**LM Studio**) with cloud failover (**Gemini API**), dual-directive GPU/RAM telemetry & self-healing daemons, and sub-millisecond process watchdogs.

## Core Engineering Highlights (System Resilience & Operations)

Built to run unattended on consumer hardware without Out-of-Memory (OOM) crashes, CLI race conditions, or silent daemon hangs:

* **Fault-Tolerant Local-to-Cloud Failover:** Automatically trims conversation context at **80% VRAM** (or when Amber Directive signals high system RAM pressure) and seamlessly reroutes active Discord sessions to the Gemini OpenAI-compatible endpoint when local VRAM is offloaded or mid-unload—preserving a 10-message context window with zero dropped requests.
* **Crash-Safe IPC & Concurrency Control:** Coordinates four independent background daemons (`AI_Bot.py`, `offloader.py`, `Overseer.py`, and `manifest.py`) using atomic `os.replace()` JSON state bridges (`offloader_state.json`, `system_health.json`, `daemon_heartbeats.json`) and an `O_EXCL` cross-process file lock (`lms_cli.lock`) with stale-lock recovery to prevent simultaneous CLI collisions.
* **Anti-Flapping & Thermal-Gated Recovery:** Filters out brief hardware spikes using sustained threshold timers (`>= 85%` for `10s+`), hysteresis pause/resume bands (`90%` pause / `70%` resume), drift latching (`+25%` trigger / `+12%` reset), post-exit cooldowns, and NVML GPU thermal ceilings (`RELOAD_MAX_GPU_TEMP_C`) so weights never reload onto a heat-soaked GPU.
* **Event-Driven Process Detection:** Uses a Windows WMI `Win32_Process` creation hook (with a `0.25s` cross-platform `psutil` fallback) and anti-cheat process-name matching to unload local weights via `lms unload --all` and verify VRAM release via `pynvml` before heavy workloads allocate memory.
* **Dual-Directive Supervision & Self-Healing (`Violet` & `Amber`):**
  * **Overseer Unit 01 — Violet Directive (`Overseer.py`):** Logs 24-hour rolling RAM/VRAM baselines in **SQLite (WAL mode)** (`telemetry.db`), publishes system pressure tiers (`system_health.json`), and buffers Discord webhook alerts locally during network outages for automatic replay.
  * **Overseer Unit 02 — Amber Directive (`manifest.py`):** Audits runtime and simulation logs via modular JSON blueprints (`blueprints/`), captures black-box diagnostic snapshots (`amber_blackbox.log`), triggers graceful load-shedding in `AI_Bot.py` during memory surges, and respawns stalled daemons via a circuit-broken heartbeat watchdog (capped at 3 restarts/hour).
* **Sentinel Pre-Flight Guard & UPS LOTO Shutdowns:** Validates AST syntax, scans for accidental secret leaks, and creates rolling zip backups (`purposed/sentinel.py`) before launch, while `subsystems/lifecycle.py` enforces single-instance OS locks and opt-in **Mock / Network UPS Tools (`nut`)** Lockout/Tagout (`lockout.flag`) shutdowns.

---

## System Architecture & Control Flow

```mermaid
flowchart LR
    subgraph PreFlight ["Pre-Flight Guard"]
        SEN["purposed/sentinel.py<br/>(AST Syntax, Secrets & Snapshot)"]
    end

    subgraph Watchdogs ["Telemetry & Self-Healing Daemons"]
        OFF["offloader.py<br/>(WMI Hook + 0.25s Poll)"]
        OVR["Overseer.py // Unit 01<br/>(Violet: RAM/VRAM & Drift)"]
        MAN["manifest.py // Unit 02<br/>(Amber: Black-Box & Heartbeats)"]
    end

    subgraph IPC ["Crash-Safe State & Storage"]
        JSON[("Atomic JSON Bridges<br/>(offloader_state / health / heartbeats)")]
        DB[("telemetry.db<br/>(SQLite WAL + Alert Queue)")]
    end

    subgraph Core ["Inference & Alerts"]
        BOT["AI_Bot.py<br/>(Discord Client + Load-Shedding)"]
        LMS["LM Studio CLI / Server<br/>(Port 1234 + lms_cli.lock)"]
        DISC["Discord Channel & Webhooks"]
    end

    SEN -- "Pre-Launch Gate" --> Watchdogs
    OFF -- "Atomic Write" --> JSON
    OVR -- "Health & Heartbeat" --> JSON
    MAN -- "Watchdog & Shed Tier" --> JSON
    JSON -- "Read State / Mute Drift" --> OVR
    JSON -- "Read Offload & Shed Tier" --> BOT
    OVR -- "Log Samples & Queue Alerts" --> DB
    DB -- "24h Rolling Baseline" --> BOT
    OVR -- "Violet Webhook Embeds" --> DISC
    MAN -- "Amber Self-Heal & Audits" --> DISC
    OFF -- "Unload / Thermal-Gated Reload" --> LMS
    BOT -- "Async Inference & Context Trim" --> LMS
    BOT -- "!status / Chat / Milestones" --> DISC
```
## Project Structure

```text
ai-bot/
├── AI_Bot.py                   # Core Discord bot, hysteresis & load-shedding client
├── offloader.py                # WMI/psutil game detector, thermal reload gate & session timer
├── Overseer.py                 # Unit 01 (Violet): RAM/VRAM spike, drift & SQLite alert daemon
├── manifest.py                 # Unit 02 (Amber): Log auditor, black-box logger & heartbeat healer
├── telemetry_db.py             # SQLite WAL telemetry & store-and-forward alert queue
├── Toggle_AI_Bot.bat           # One-click Windows start/stop background toggle (.venv aware)
├── toggle_ai_bot.sh            # One-click Linux start/stop background toggle (4-daemon parity)
├── requirements.txt            # Cross-platform Python dependencies
├── .env.example                # Environment variable & threshold template
├── games_config.example.json   # Cross-platform game library, anti-cheat & whitelist template
├── blueprints/                 # JSON telemetry directives for Amber runtime & simulation auditing
├── purposed/
│   └── sentinel.py             # Pre-flight AST syntax, secret scan & rolling zip backup guard
├── subsystems/
│   ├── hardware.py             # NVML VRAM telemetry, lms CLI lock & !status embed builder
│   ├── lifecycle.py            # Pre-flight gate, LOTO lockout, UPS monitor & heartbeat IPC
│   └── submind.py              # DDGS query sanitization, weather & Gemini cloud fallback
├── presets/
│   ├── default.json            # Default "Atlas" character preset
│   └── vesper.json             # Alternate hardware-reactive dual-voice "Vesper" preset
├── Sounds/
│   └── .gitkeep                # Optional folder for local voice-channel audio clips
└── tests/
    ├── test_bot_embeds.py      # Unit tests for !help and !transmit Discord Embed builders
    ├── test_hardware.py        # Unit tests for NVML classification, status embeds & milestones
    ├── test_lifecycle.py       # Unit tests for LOTO flags, pre-flight gates & UPS modes
    ├── test_submind.py         # Unit tests for DDGS sanitization & anti-hallucination guards
    └── test_telemetry_and_offloader.py  # Unit tests for SQLite WAL & atomic IPC
```

---

## Getting Started (User Setup & Configuration)

<details>
<summary><strong>1. Prerequisites</strong> (Click to expand)</summary>

* **Python 3.10+** (`python3-venv` required on Debian/Ubuntu-based Linux distros)
* **[LM Studio](https://lmstudio.ai)** installed with the `lms` CLI available in your system `PATH` and the local server enabled (default port `1234`).
* **Discord Bot Token** (with **Message Content Intent** enabled in the [Discord Developer Portal](https://discord.com)).
* **NVIDIA GPU with `nvidia-ml-py` (`pynvml`)** (recommended for live VRAM percentage, VRAM release verification, and GPU temperature reload gating; falls back gracefully to RAM-only mode on systems without NVIDIA drivers).
* **`wmi` & `pywin32` (Optional, Windows only):** Enables sub-millisecond process-creation triggers in `offloader.py`. If omitted, `offloader.py` automatically falls back to `0.25s` `psutil` polling.
* **FFmpeg** (optional—only required if you use voice-channel audio commands).
</details>

<details>
<summary><strong>2. Installation (Windows & Linux)</strong> (Click to expand)</summary>

#### Windows
Open a terminal in the project folder, register the `lms` CLI in your Windows PATH once, and install Python packages:
```cmd
lms bootstrap
pip install -r requirements.txt
pip install wmi pywin32
```

#### Linux
Install system prerequisites, register `lms`, and install dependencies inside a virtual environment (required by PEP 668 on modern distros):
```bash
# Ubuntu / Debian / Mint:
sudo apt update && sudo apt install -y python3-venv python3-pip ffmpeg

# Arch / EndeavourOS / Manjaro:
sudo pacman -S --needed python ffmpeg

# Register LM Studio CLI and verify PATH
~/.cache/lm-studio/bin/lms bootstrap
source ~/.bashrc

# Create virtual environment and install dependencies
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```
</details>

<details>
<summary><strong>3. Environment & Watchdog Configuration</strong> (Click to expand)</summary>

1. **Configure `.env`:** Copy `.env.example` to `.env` and set your credentials and thresholds:
   * **Core & Discord:** `DISCORD_TOKEN`, `CHANNEL_ID`, `CHARACTER_PRESET` (defaults to `default` for **Atlas**), `DEFAULT_LOCATION`, `TIMEZONE_LABEL`, `CYCLE_END_HOUR`.
   * **LM Studio & Cloud Failover:** `LM_STUDIO_URL`, `LM_STUDIO_PORT`, `LLM_MODEL` (e.g., `google/gemma-4-e2b`), plus optional `GEMINI_API_KEY` and `GEMINI_FALLBACK_MODEL` for cloud offload routing.
   * **Offloader & Thermal Gate:** `OFFLOADER_POLL_INTERVAL` (`0.25`s), `OFFLOADER_AUTO_RELOAD`, `OFFLOADER_RELOAD_COOLDOWN`, and `RELOAD_MAX_GPU_TEMP_C` (`60`°C).
   * **Overseer & Amber Supervision:** `OVERSEER_WEBHOOK_URL`, `MANIFEST_WEBHOOK_URL`, `OVERSEER_VRAM_THRESHOLD`, `OVERSEER_RAM_THRESHOLD`, `OVERSEER_DRIFT_DELTA`, `AMBER_HEARTBEAT_STALE_SEC`, and `AMBER_MAX_RESTARTS_PER_HOUR`.
2. **Configure `games_config.json`:** Copy `games_config.example.json` to `games_config.json` to customize `watched_game_dirs` (Steam/Xbox/Proton libraries) and `watched_process_names` (anti-cheat engines like BattlEye/EAC and standalone launchers).
</details>

<details>
<summary><strong>4. Running & Testing the Suite</strong> (Click to expand)</summary>

* **One-Click Background Toggle:** Run `Toggle_AI_Bot.bat` on Windows (`.venv` aware) or `./toggle_ai_bot.sh` on Linux to execute `purposed/sentinel.py` pre-flight validation and start or stop all four daemons together.
* **Run Automated Unit Tests:** Verify query sanitization, LOTO/UPS lifecycles, atomic JSON IPC, PDH VRAM parsing, and SQLite WAL baselines via `pytest`:
  ```bash
  \$ python -m pytest -v
  ======================== test session starts ========================
  collected 30 items

  tests/test_bot_embeds.py ..                                    [  6%]
  tests/test_hardware.py .....                                   [ 23%]
  tests/test_lifecycle.py ............                           [ 63%]
  tests/test_submind.py .......                                  [ 86%]
  tests/test_telemetry_and_offloader.py ....                     [100%]

  ======================== 30 passed in 2.27s =========================
  ```
</details>

---

## Discord Commands & Custom Personas
* **`!status`**: Renders a color-coded **Discord Embed** showing live CPU, RAM, GPU VRAM, 24-hour rolling baseline stats, disk headroom, backend state, and `Offloader: LIVE/OFFLINE` status.
* **`!search <query>` / Natural Search**: Runs sanitized DuckDuckGo lookups with a two-step regional retailer fallback and anti-hallucination guardrails.
* **`!transmit`**: Generates a 2-paragraph telemetry broadcast inside a source-badged **Discord Embed** (automatically falls back to cloud or cached logs when VRAM is constrained or Amber load-shedding is active).
* **`!clear` / `!help` / `!screenoff` / `!goodnight`**: Resets short-term context, displays the categorized command directory embed, powers down connected monitors, or runs a game-guarded system shutdown.
* **Custom Presets (`presets/`):** Switch between `default` (Atlas) and `vesper` (hardware-reactive dual-voice persona) via `CHARACTER_PRESET` in `.env`, or add your own JSON preset.

---

## Troubleshooting First Boot

<details>
<summary><strong>Click to expand Cross-Platform, Windows & Linux Troubleshooting</strong></summary>

* **Bot Doesn't Come Online via `Toggle_AI_Bot.bat`:** Because `Toggle_AI_Bot.bat` runs `pythonw.exe` silently in the background, startup errors (like a missing `.env` token or disabled **Message Content Intent**) won't show a window. Check `bot_runtime.log` or run `python AI_Bot.py` once in a terminal to read the exact error.
* **Model Not Found / Empty Replies:** Ensure `LLM_MODEL` in `.env` matches an exact model identifier from `lms ls`.
* **`error: externally-managed-environment` on Linux:** Activate your virtual environment (`source venv/bin/activate`) before running `pip install`.
* **`'lms' CLI not found in PATH` on Linux:** Symlink it globally: `sudo ln -s ~/.cache/lm-studio/bin/lms /usr/local/bin/lms`.
* **Case-Sensitive Paths on Linux:** Verify `Sounds/` and `presets/` filenames match the exact casing in your `.env` and JSON configs.
</details>
