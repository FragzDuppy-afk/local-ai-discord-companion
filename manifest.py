from datetime import datetime
import glob
import hashlib
import json
import os
import subprocess  # FIX: Added missing import for respawn_daemon()
import sys
import time
import psutil
import requests
from subsystems import lifecycle

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

try:
    from submind import CloudFallbackClient
except ImportError:
    from subsystems.submind import CloudFallbackClient

# ==============================================================================
# 1. CONFIGURATION & GUARDRAILS
# ==============================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RUNTIME_DIR = os.path.join(BASE_DIR, "runtime")
os.makedirs(RUNTIME_DIR, exist_ok=True)
BLUEPRINTS_DIR = os.path.join(BASE_DIR, "blueprints")

# FIX: Standardized LOCKOUT_FILE paths (checks runtime/ first, fallback to base dir)
LOCKOUT_FILE = os.path.join(RUNTIME_DIR, "lockout.flag")
LEGACY_LOCKOUT_FILE = os.path.join(BASE_DIR, "lockout.flag")

DEFAULT_WEBHOOK_URL = os.getenv("MANIFEST_WEBHOOK_URL", "")
UNIT_NAME = os.getenv("MANIFEST_NAME", "Overseer Unit 02")
POLL_INTERVAL = 3.0
CLOUD_COOLDOWN_SEC = 60.0
MAX_TRACE_LINES = 15

# Embed Colors matched to Overseer Unit 02's Amber Directive
COLOR_AMBER = 0xF39C12     # Amber (Boot & Directive Engaged)
COLOR_ANOMALY = 0xFF2A2A   # Red (Exception / Stack Trace Detected)
COLOR_STANDBY = 0x95A5A6   # Slate Gray (Conduit Severed / Standby)

cloud_client = CloudFallbackClient(
    api_key=os.getenv("GEMINI_API_KEY", ""),
    base_url=os.getenv("GEMINI_BASE_URL", "https://googleapis.com"),
    model=os.getenv("GEMINI_MODEL", "gemma-4-26b-a4b-it"),
    reasoning_effort=os.getenv("GEMINI_REASONING_EFFORT", "minimal"),
)


# ==============================================================================
# 2. DISCORD WEBHOOK RELAY & TWIN STARTUP PING
# ==============================================================================
def send_broadcast(
    webhook_url: str,
    title: str,
    description: str,
    color: int = COLOR_AMBER,
    fields: list[dict] | None = None,
) -> bool:
    """Sends a structured Amber Directive embed matching Overseer Unit 01's layout."""
    target_hook = DEFAULT_WEBHOOK_URL if (not webhook_url or "PASTE_YOUR" in webhook_url) else webhook_url
    if not target_hook:
        print(f"[LOCAL LOG] {title}\n{description}\n" + "-" * 40)
        return False

    timestamp = datetime.now().strftime("%I:%M:%S %p")
    embed = {
        "title": title,
        "description": description[:4000],
        "color": color,
        "footer": {"text": f"{UNIT_NAME} // Amber Directive // {timestamp}"},
    }
    if fields:
        embed["fields"] = fields

    payload = {
        "username": UNIT_NAME,
        "embeds": [embed],
    }
    try:
        requests.post(target_hook, json=payload, timeout=5)
        return True
    except Exception as e:
        print(f"[MANIFEST ERROR] Failed to reach Discord relay: {e}")
        return False


def send_startup_ping(blueprints: list[dict]) -> None:
    """Sends a one-time Amber Directive boot embed mirroring Overseer Unit 01."""
    if blueprints:
        directive_list = "\n".join(
            f"• **{bp.get('blueprint_name', 'Unnamed')}** (`{bp.get('target', {}).get('process_name', 'N/A')}`)"
            for bp in blueprints
        )
    else:
        directive_list = "• No active blueprints enabled (Standby Mode)"

    translator_state = (
        f"Online (`{cloud_client.model}` | {CLOUD_COOLDOWN_SEC:.0f}s cooldown)"
        if cloud_client.is_enabled
        else "Offline (Raw trace relay only)"
    )

    fields = [
        {"name": "Active Blueprints", "value": f"{len(blueprints)} Loaded", "inline": True},
        {"name": "Sweep Interval", "value": f"{POLL_INTERVAL:.1f}s", "inline": True},
        {"name": "Diagnostic Translator", "value": translator_state, "inline": False},
        {"name": "Armed Directives", "value": directive_list, "inline": False},
    ]

    send_broadcast(
        webhook_url=DEFAULT_WEBHOOK_URL,
        title="[OVERSEER UNIT 02 // SUB-PROCESS ONLINE — AMBER DIRECTIVE]",
        description=(
            "Automated simulation telemetry & diagnostic relay (`manifest` / `sentinel` / `psutil`). "
            "Watching active executables and intercepting stack-trace anomalies."
        ),
        color=COLOR_AMBER,
        fields=fields,
    )


# ==============================================================================
# 3. GUARDED CLOUD CRASH TRANSLATOR
# ==============================================================================
def translate_crash_trace(game_name: str, trace_text: str) -> str | None:
    """Uses CloudFallbackClient to summarize a unique stack trace concisely."""
    if not cloud_client.is_enabled:
        return None

    trimmed_lines = trace_text.splitlines()[:MAX_TRACE_LINES]
    trimmed_trace = "\n".join(trimmed_lines)

    messages = [
        {
            "role": "system",
            "content": (
                "You are Overseer Unit 02 (Amber Directive), a secondary Iterator observation unit "
                "dedicated to simulation telemetry and code diagnostics. Analyze the C# or engine "
                "stack trace and report the structural fault and corrective patch in 2-3 crisp, "
                "clinical sentences. Maintain a calm, precision telemetry tone with zero filler."
            ),
        },
        {
            "role": "user",
            "content": f"Game/Target: {game_name}\nStack Trace:\n{trimmed_trace}",
        },
    ]

    # SAFEGUARD: Guard cloud API call so network/rate-limit errors never stall log tailing
    try:
        return cloud_client.query(
            system_prompt="",
            chat_history=[],
            messages_override=messages,
            max_tokens=250,
            temperature=0.3,
        )
    except Exception as e:
        print(f"[MANIFEST TRANSLATOR WARNING] Cloud query failed: {e}")
        return None


# ==============================================================================
# 4. BLUEPRINT LOADER & SINGLE-PASS PROCESS SNAPSHOT
# ==============================================================================
def load_blueprints() -> list[dict]:
    """Reads all enabled .json files inside the blueprints/ folder."""
    blueprints = []
    if not os.path.exists(BLUEPRINTS_DIR):
        os.makedirs(BLUEPRINTS_DIR)

    for file_path in glob.glob(os.path.join(BLUEPRINTS_DIR, "*.json")):
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if data.get("enabled", False):
                    data["_source_file"] = os.path.basename(file_path)
                    blueprints.append(data)
        except Exception as e:
            print(f"[MANIFEST ERROR] Corrupted blueprint {file_path}: {e}")
    return blueprints


def snapshot_active_processes() -> tuple[set[str], list[str]]:
    """
    SAFEGUARD: Single-pass process scan per poll cycle.
    Returns (lowercase_exe_names, lowercase_python_cmdlines) to avoid repeated psutil walks.
    """
    exe_names: set[str] = set()
    python_cmdlines: list[str] = []

    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            name = (proc.info["name"] or "").lower()
            if not name:
                continue
            exe_names.add(name)
            if "python" in name:
                cmdline = " ".join(proc.info["cmdline"] or []).lower()
                if cmdline:
                    python_cmdlines.append(cmdline)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    return exe_names, python_cmdlines


# ==============================================================================
# 4B. AMBER BLACK-BOX DIAGNOSTICS & HEARTBEAT AUTO-HEALER
# ==============================================================================
HEARTBEAT_FILE = os.path.join(RUNTIME_DIR, "daemon_heartbeats.json")
HEALTH_BRIDGE_FILE = os.path.join(RUNTIME_DIR, "system_health.json")
BLACKBOX_LOG = os.path.join(RUNTIME_DIR, "amber_blackbox.log")
BOT_RUNTIME_LOG = os.path.join(RUNTIME_DIR, "bot_runtime.log")

HEARTBEAT_STALE_SEC = float(os.getenv("AMBER_HEARTBEAT_STALE_SEC", "50.0"))
MAX_RESTARTS_PER_HOUR = int(os.getenv("AMBER_MAX_RESTARTS_PER_HOUR", "3"))
MAX_BLACKBOX_BYTES = 1_048_576  # 1 MB cap to prevent unbounded log bloat

MANAGED_DAEMONS = {
    "offloader.py": "offloader.py",
    "overseer.py": "Overseer.py",
    "ai_bot.py": "AI_Bot.py",
}


def _get_silent_python_exe() -> str:
    """Resolves the local venv Python interpreter silently across Windows & Linux."""
    if os.name == "nt":
        venv_pyw = os.path.join(BASE_DIR, ".venv", "Scripts", "pythonw.exe")
        return venv_pyw if os.path.exists(venv_pyw) else "pythonw.exe"
    for venv_dir in (".venv", "venv"):
        venv_py = os.path.join(BASE_DIR, venv_dir, "bin", "python")
        if os.path.exists(venv_py):
            return venv_py
    return sys.executable or "python3"


def _rotate_blackbox_if_needed() -> None:
    """SAFEGUARD: Rotates amber_blackbox.log to .bak once it exceeds 1 MB."""
    try:
        if os.path.exists(BLACKBOX_LOG) and os.path.getsize(BLACKBOX_LOG) > MAX_BLACKBOX_BYTES:
            bak_path = BLACKBOX_LOG + ".bak"
            if os.path.exists(bak_path):
                os.remove(bak_path)
            os.replace(BLACKBOX_LOG, bak_path)
    except OSError:
        pass


def capture_blackbox_snapshot(trigger_reason: str) -> str:
    """Captures top RAM processes and recent bot_runtime.log lines into amber_blackbox.log."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ram_pct = psutil.virtual_memory().percent

    procs = []
    for p in psutil.process_iter(["name", "memory_info"]):
        try:
            if p.info["memory_info"]:
                procs.append((p.info["memory_info"].rss / (1024**2), p.info["name"] or "Unknown"))
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    procs.sort(reverse=True, key=lambda x: x[0])
    top_ram_str = ", ".join(f"{name} ({mb:.0f} MB)" for mb, name in procs[:3])

    log_tail = "No runtime errors recorded."
    if os.path.exists(BOT_RUNTIME_LOG):
        try:
            with open(BOT_RUNTIME_LOG, "r", encoding="utf-8", errors="replace") as f:
                lines = [ln.strip() for ln in f.readlines()[-5:] if ln.strip()]
            if lines:
                log_tail = "\n".join(lines)
        except OSError:
            pass

    snapshot = (
        f"[{ts}] TRIGGER: {trigger_reason}\n"
        f"  System RAM: {ram_pct:.1f}% | Top Consumers: {top_ram_str}\n"
        f"  Recent Runtime Tail:\n    {log_tail.replace(chr(10), chr(10) + '    ')}\n"
        + "=" * 60 + "\n"
    )
    try:
        _rotate_blackbox_if_needed()
        with open(BLACKBOX_LOG, "a", encoding="utf-8") as f:
            f.write(snapshot)
    except OSError:
        pass

    return f"**RAM:** {ram_pct:.1f}% ({top_ram_str})\n**Log Tail:**\n```{log_tail[:600]}```"


def respawn_daemon(script_filename: str) -> bool:
    """Launches a managed Python script silently on Windows or Linux."""
    script_path = os.path.join(BASE_DIR, script_filename)
    if not os.path.exists(script_path):
        return False

    py_exe = _get_silent_python_exe()
    try:
        if os.name == "nt":
            subprocess.Popen(
                [py_exe, script_path],
                cwd=BASE_DIR,
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            subprocess.Popen(
                [py_exe, "-u", script_path],
                cwd=BASE_DIR,
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        return True
    except Exception as e:
        print(f"[AMBER HEALER] Failed to respawn {script_filename}: {e}")
        return False


def run_self_diagnostics(
    now: float,
    python_cmdlines: list[str],
    restart_history: dict[str, list[float]],
    last_shed_level: int,
    heavy_workload_active: bool,
) -> int:
    """
    SAFEGUARD: Isolated self-diagnostic & auto-healer routine.
    Wrapped in try/except by caller so diagnostic hiccups never interrupt blueprint watches.
    """
    lifecycle.write_daemon_heartbeat(HEARTBEAT_FILE, "manifest.py", status="supervising")

    # 1. Check if Violet flagged a system-wide memory pressure tier
    health = lifecycle.read_json_safe(HEALTH_BRIDGE_FILE, {"shed_level": 0})
    shed_level = int(health.get("shed_level", 0))
    if shed_level > last_shed_level:
        diag = capture_blackbox_snapshot(f"Load-Shedding Escalated to Tier {shed_level}")
        send_broadcast(
            webhook_url=DEFAULT_WEBHOOK_URL,
            title=f"🟠 [AMBER DIRECTIVE // LOAD-SHEDDING TIER {shed_level}]",
            description=(
                "Memory pressure detected. Instructing `AI_Bot.py` to trim non-essential "
                "context & background features to protect active session stability."
            ),
            color=COLOR_AMBER,
            fields=[{"name": "Black-Box Telemetry", "value": diag, "inline": False}],
        )
    elif shed_level == 0 and last_shed_level > 0:
        send_broadcast(
            webhook_url=DEFAULT_WEBHOOK_URL,
            title="🟢 [AMBER DIRECTIVE // FULL CAPABILITY RESTORED]",
            description="Memory pressure cleared. Restoring full `AI_Bot.py` context and local relays.",
            color=0x00FF7F,
        )

    # 2. Double heartbeat grace window while a heavy game/mod blueprint is active
    effective_stale_sec = HEARTBEAT_STALE_SEC * 2.0 if heavy_workload_active else HEARTBEAT_STALE_SEC

    # 3. Check heartbeats for managed daemons
    heartbeats = lifecycle.read_json_safe(HEARTBEAT_FILE, {})
    for key, filename in MANAGED_DAEMONS.items():
        entry = heartbeats.get(key)
        if not entry or entry.get("status") == "goodnight":
            continue

        last_hb = float(entry.get("heartbeat_ts", 0.0))
        stale = (now - last_hb) > effective_stale_sec
        target_lower = filename.lower()
        alive = any(target_lower in cmd for cmd in python_cmdlines)

        if stale or not alive:
            recent_restarts = [t for t in restart_history[key] if (now - t) < 3600.0]
            restart_history[key] = recent_restarts

            if len(recent_restarts) >= MAX_RESTARTS_PER_HOUR:
                continue

            reason = (
                f"{filename} unresponsive (heartbeat stale {now - last_hb:.0f}s)"
                if alive
                else f"{filename} process exited unexpectedly"
            )
            diag = capture_blackbox_snapshot(reason)

            pid = entry.get("pid")
            if alive and pid:
                try:
                    psutil.Process(int(pid)).terminate()
                    time.sleep(1)
                except Exception:
                    pass

            if respawn_daemon(filename):
                restart_history[key].append(now)
                lifecycle.write_daemon_heartbeat(HEARTBEAT_FILE, key, status="restarting")
                send_broadcast(
                    webhook_url=DEFAULT_WEBHOOK_URL,
                    title=f"🛠️ [AMBER SELF-HEAL // RESPAWNED {filename.upper()}]",
                    description=(
                        f"Detected fault: **{reason}**.\n"
                        f"Auto-restarted cleanly (`{len(restart_history[key])}/{MAX_RESTARTS_PER_HOUR}` restarts used this hour)."
                    ),
                    color=COLOR_AMBER,
                    fields=[{"name": "Black-Box Snapshot", "value": diag, "inline": False}],
                )

    return shed_level


# ==============================================================================
# 5. MAIN TELEMETRY LOOP
# ==============================================================================
def run_manifest() -> None:
    guard = lifecycle.SingleInstanceGuard(
        mutex_name="LocalManifestSingleInstanceMutex",
        linux_port=49155,
    )
    if not guard.acquire():
        print("[Manifest] Already running in the background. Exiting duplicate.")
        sys.exit(0)

    try:
        print("[Manifest] Overseer Unit 02 (Amber Directive) initialized...")
        initial_blueprints = load_blueprints()
        send_startup_ping(initial_blueprints)

        active_sessions = {}
        restart_history: dict[str, list[float]] = {k: [] for k in MANAGED_DAEMONS}
        last_shed_level = 0

        hb_init = lifecycle.read_json_safe(HEARTBEAT_FILE, {})
        for daemon_key in MANAGED_DAEMONS:
            if daemon_key not in hb_init:
                lifecycle.write_daemon_heartbeat(
                    HEARTBEAT_FILE, daemon_key, status="expected"
                )

        while True:
            # Check both runtime/ and root lockout flags
            # Check both runtime/ and root lockout flags
            locked, lock_reason = lifecycle.is_lockout_active(LOCKOUT_FILE)
            if not locked:
                locked, lock_reason = lifecycle.is_lockout_active(LEGACY_LOCKOUT_FILE)
            if locked:
                print(f"[Manifest] LOTO Lockout active ({lock_reason}) — halting daemon.")
                break

            now = time.time()
            blueprints = load_blueprints()
            exe_names, python_cmdlines = snapshot_active_processes()

            # 0. Isolated Amber Self-Diagnostics & Auto-Healer
            try:
                last_shed_level = run_self_diagnostics(
                    now=now,
                    python_cmdlines=python_cmdlines,
                    restart_history=restart_history,
                    last_shed_level=last_shed_level,
                    heavy_workload_active=bool(active_sessions),
                )
            except Exception as diag_err:
                print(f"[AMBER DIAGNOSTIC WARNING] Isolated check fault (blueprints unaffected): {diag_err}")

            # 1-3. Blueprint Log & Process Telemetry Loop
            for bp in blueprints:
                name = bp.get("blueprint_name", "Unknown Directive")
                exe = bp.get("target", {}).get("process_name", "")
                if not exe:
                    continue

                webhook = bp.get("discord", {}).get("webhook_url", "")
                translator_cfg = bp.get("translator", {})
                auto_translate = translator_cfg.get("enabled", True)
                cooldown = float(translator_cfg.get("cooldown_seconds", CLOUD_COOLDOWN_SEC))

                running = exe.lower() in exe_names

                # 1. TARGET JUST LAUNCHED -> ENGAGE CONDUITS
                if running and exe not in active_sessions:
                    wake_msg = bp.get("discord", {}).get(
                        "wake_message",
                        f"[MANIFEST] Blueprint active: {name}. Syncing telemetry conduits."
                    ).format(game=name)

                    print(wake_msg)
                    file_offsets = {}
                    for log_path in bp.get("telemetry", {}).get("log_paths", []):
                        full_path = log_path if os.path.isabs(log_path) else os.path.join(BASE_DIR, log_path)
                        file_offsets[full_path] = os.path.getsize(full_path) if os.path.exists(full_path) else 0

                    send_broadcast(
                        webhook_url=webhook,
                        title="🟠 [DIRECTIVE ENGAGED // CONDUITS SYNCED]",
                        description=wake_msg,
                        color=COLOR_AMBER,
                        fields=[
                            {"name": "Active Directive", "value": name, "inline": True},
                            {"name": "Target Process", "value": f"`{exe}`", "inline": True},
                            {"name": "Monitored Logs", "value": f"{len(file_offsets)} file(s)", "inline": True},
                        ],
                    )

                    active_sessions[exe] = {
                        "offsets": file_offsets,
                        "seen_hashes": {},
                        "last_cloud_call": 0.0,
                    }

                # 2. TARGET IS ACTIVE -> READ NEW LOG LINES
                elif running and exe in active_sessions:
                    session = active_sessions[exe]
                    telemetry = bp.get("telemetry", {})
                    err_keys = telemetry.get("error_patterns", [])
                    ignore_keys = telemetry.get("ignore_patterns", [])

                    for log_path, last_pos in list(session["offsets"].items()):
                        if not os.path.exists(log_path):
                            continue

                        current_size = os.path.getsize(log_path)
                        if current_size < last_pos:
                            last_pos = 0

                        if current_size > last_pos:
                            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                                f.seek(last_pos)
                                new_lines = f.readlines()
                                session["offsets"][log_path] = f.tell()

                            captured_block = []
                            for line in new_lines:
                                if any(ig in line for ig in ignore_keys):
                                    continue
                                if any(err in line for err in err_keys) or (captured_block and line.startswith((" ", "\t", "at "))):
                                    captured_block.append(line.rstrip())

                            if captured_block:
                                signature = captured_block[0].strip()
                                sig_hash = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:12]

                                if sig_hash in session["seen_hashes"]:
                                    session["seen_hashes"][sig_hash] += 1
                                    count = session["seen_hashes"][sig_hash]
                                    if count in (5, 25, 100):
                                        print(f"[MANIFEST] Suppressed {count}x repeat of: {signature}")
                                    continue

                                session["seen_hashes"][sig_hash] = 1
                                trace_text = "\n".join(captured_block[:MAX_TRACE_LINES])
                                print(f"[MANIFEST ALERT] New anomaly in {name}:\n{trace_text}")

                                diagnosis = None
                                now = time.time()
                                if auto_translate and (now - session["last_cloud_call"]) >= cooldown:
                                    session["last_cloud_call"] = now
                                    diagnosis = translate_crash_trace(name, trace_text)

                                fields = [
                                    {"name": "Directive", "value": name, "inline": True},
                                    {"name": "Log Source", "value": f"`{os.path.basename(log_path)}`", "inline": True},
                                ]
                                if diagnosis:
                                    fields.append({"name": "Diagnostic Analysis", "value": diagnosis, "inline": False})

                                send_broadcast(
                                    webhook_url=webhook,
                                    title="🚨 [SIMULATION ANOMALY INTERCEPTED]",
                                    description=f"```csharp\n{trace_text}\n```",
                                    color=COLOR_ANOMALY,
                                    fields=fields,
                                )

                # 3. TARGET CLOSED -> RELEASE CONDUITS
                elif not running and exe in active_sessions:
                    suppressed_total = sum(max(0, c - 1) for c in active_sessions[exe]["seen_hashes"].values())
                    sleep_msg = bp.get("discord", {}).get(
                        "sleep_message",
                        f"[MANIFEST] Conduit severed: {name}. Returning to standby."
                    ).format(game=name)

                    print(sleep_msg)
                    send_broadcast(
                        webhook_url=webhook,
                        title="⚪ [DIRECTIVE SUSPENDED // STANDBY]",
                        description=sleep_msg,
                        color=COLOR_STANDBY,
                        fields=[
                            {"name": "Directive", "value": name, "inline": True},
                            {"name": "Suppressed Loop Repeats", "value": str(suppressed_total), "inline": True},
                        ],
                    )
                    del active_sessions[exe]

            time.sleep(POLL_INTERVAL)

    except KeyboardInterrupt:
        print("\n[Manifest] Manual shutdown received. Standing down.")
    finally:
        guard.release()


if __name__ == "__main__":
    run_manifest()
