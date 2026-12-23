import contextlib
from datetime import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dotenv import load_dotenv
import psutil
from subsystems import hardware
from subsystems import lifecycle
from subsystems import telemetry_db

load_dotenv()

try:
  import pynvml

  NVML_AVAILABLE = True
except ImportError:
  NVML_AVAILABLE = False

# ==============================================================================
# 1. CONFIGURATION: THRESHOLDS, WEBHOOK & SHARED STATE (LOADED FROM .ENV)
# ==============================================================================
DISCORD_WEBHOOK_URL = os.getenv("OVERSEER_WEBHOOK_URL", "")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
RUNTIME_DIR = os.path.join(BASE_DIR, "runtime")
os.makedirs(RUNTIME_DIR, exist_ok=True)

OFFLOADER_STATE_FILE = os.path.join(RUNTIME_DIR, "offloader_state.json")
LMS_LOCK_FILE = os.path.join(RUNTIME_DIR, "lms_cli.lock")
LOCKOUT_FILE = os.path.join(RUNTIME_DIR, "lockout.flag")
HEARTBEAT_FILE = os.path.join(RUNTIME_DIR, "daemon_heartbeats.json")
HEALTH_BRIDGE_FILE = os.path.join(RUNTIME_DIR, "system_health.json")
ALERT_STATE_FILE = os.path.join(RUNTIME_DIR, "alert_state.json")
EXPECTED_RAM_GB = float(os.getenv("OVERSEER_EXPECTED_RAM_GB", "32.0"))
GPU_TEMP_ALERT_C = float(os.getenv("OVERSEER_GPU_TEMP_ALERT_C", "82.0"))
DRIFT_RESET_DELTA_PERCENT = float(os.getenv("OVERSEER_DRIFT_RESET_DELTA", "12.0"))

VRAM_THRESHOLD_PERCENT = float(os.getenv("OVERSEER_VRAM_THRESHOLD", "85.0"))
RAM_THRESHOLD_PERCENT = float(os.getenv("OVERSEER_RAM_THRESHOLD", "85.0"))
SUSTAINED_SECONDS = int(os.getenv("OVERSEER_SUSTAINED_SECONDS", "10"))
POLL_INTERVAL_SEC = float(os.getenv("OVERSEER_POLL_INTERVAL", "2.0"))
ALERT_COOLDOWN_SEC = int(os.getenv("OVERSEER_ALERT_COOLDOWN", "300"))
SAMPLE_LOG_INTERVAL_SEC = float(os.getenv("OVERSEER_SAMPLE_INTERVAL", "10.0"))
DRIFT_DELTA_PERCENT = float(os.getenv("OVERSEER_DRIFT_DELTA", "25.0"))
MIN_BASELINE_SAMPLES = int(os.getenv("OVERSEER_MIN_BASELINE_SAMPLES", "60"))
DRIFT_STARTUP_GRACE_SEC = float(os.getenv("OVERSEER_DRIFT_STARTUP_GRACE", "90.0"))
OFFLOADER_STALE_SEC = float(os.getenv("OVERSEER_OFFLOADER_STALE_SEC", "15.0"))
LMS_TIMEOUT_SEC = float(os.getenv("LMS_TIMEOUT_SEC", "20.0"))
# Optional expected RAM baseline in GB (auto-detects installed capacity if unset in .env)
_expected_ram_env = os.getenv("OVERSEER_EXPECTED_RAM_GB", "").strip()
EXPECTED_RAM_GB = (
    float(_expected_ram_env)
    if _expected_ram_env
    else round(psutil.virtual_memory().total / (1024**3), 1)
)


# Embed Colors matched to Overseer's purple avatar & alert severity
COLOR_BOOT = 0x9B59B6      # Purple (Matches Overseer's holographic glow)
COLOR_WARNING = 0xFFAA00   # Amber (Sustained RAM/VRAM spike)
COLOR_CRITICAL = 0xFF2A2A  # Red (Emergency lms unload triggered)
COLOR_RESOLVED = 0x00FF7F  # Green (Memory returned below threshold)


# ==============================================================================
# 2. OFFLOADER JSON BRIDGE & EMERGENCY RAM RELIEF
# ==============================================================================
def get_offloader_state() -> dict:
  """Safely reads offloader_state.json written by offloader.py."""
  default_state = {
      "vram_offloaded": False,
      "reason": "Offloader inactive or state file missing",
      "timestamp": 0.0,
      "heartbeat_ts": 0.0,
      "offloader_pid": None,
  }
  if not os.path.exists(OFFLOADER_STATE_FILE):
    return default_state

  try:
    with open(OFFLOADER_STATE_FILE, "r", encoding="utf-8") as f:
      data = json.load(f)
      ts = float(data.get("timestamp", 0.0))
      hb = float(data.get("heartbeat_ts", ts))
      pid_raw = data.get("offloader_pid")
      pid = int(pid_raw) if pid_raw is not None else None
      return {
          "vram_offloaded": bool(data.get("vram_offloaded", False)),
          "reason": str(data.get("reason", "")),
          "timestamp": ts,
          "heartbeat_ts": hb,
          "offloader_pid": pid,
      }
  except (OSError, json.JSONDecodeError, ValueError):
    return default_state


def is_offloader_live(state: dict, now: float | None = None) -> bool:
  """Returns True if offloader.py has a recent heartbeat and (if known) an active PID."""
  current_ts = time.time() if now is None else now
  last_beat = max(
      float(state.get("heartbeat_ts", 0.0)),
      float(state.get("timestamp", 0.0)),
  )
  if last_beat <= 0.0 or (current_ts - last_beat) > OFFLOADER_STALE_SEC:
    return False

  pid = state.get("offloader_pid")
  if pid is not None:
    try:
      if not psutil.pid_exists(pid):
        return False
      proc = psutil.Process(pid)
      if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
        return False
    except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError):
      return False

  return True


@contextlib.contextmanager
def _lms_cli_lock(wait_sec: float = 5.0):
  """Best-effort cross-process lock around `lms` CLI calls without ever deadlocking."""
  deadline = time.time() + wait_sec
  acquired = False
  while time.time() < deadline:
    try:
      fd = os.open(LMS_LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
      os.close(fd)
      acquired = True
      break
    except FileExistsError:
      try:
        if time.time() - os.path.getmtime(LMS_LOCK_FILE) > 60.0:
          os.remove(LMS_LOCK_FILE)
          continue
      except OSError:
        pass
      time.sleep(0.1)
    except OSError:
      break
  try:
    yield
  finally:
    if acquired:
      try:
        os.remove(LMS_LOCK_FILE)
      except OSError:
        pass


def check_and_relieve_memory(
    ram_percent: float, vram_percent: float
) -> tuple[str, bool]:
  """
  Tier 2 memory guard: defers to offloader.py when live, or runs an emergency
  unload only if offloader.py is stale/offline during a sustained spike.
  Returns (status_message, is_critical_action_taken).
  """
  state = get_offloader_state()
  offloader_live = is_offloader_live(state)

  if state["vram_offloaded"]:
    owner_tag = "Offloader Live" if offloader_live else "Offloader State Active"
    return f"🛡️ {owner_tag} ({state['reason']})", False

  ram_critical = ram_percent >= RAM_THRESHOLD_PERCENT
  vram_critical = vram_percent >= VRAM_THRESHOLD_PERCENT

  if ram_critical or vram_critical:
    target = "System RAM & GPU VRAM" if (ram_critical and vram_critical) else (
        "GPU VRAM" if vram_critical else "System RAM"
    )
    if offloader_live:
      return (
          f"🛡️ Deferred to Offloader (PID {state['offloader_pid']}) for {target}",
          False,
      )

    try:
      with _lms_cli_lock():
        subprocess.run(
            ["lms", "unload", "--all"],
            check=True,
            timeout=LMS_TIMEOUT_SEC,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
      return (
          f"🚨 Fallback Action (Offloader Offline): Executed `lms unload --all` to free {target}",
          True,
      )
    except FileNotFoundError:
      return (
          "⚠️ Fallback Unload Failed: `lms` CLI not found in PATH (run `lms bootstrap`)",
          True,
      )
    except subprocess.TimeoutExpired:
      return (
          f"⚠️ Fallback Unload Timed Out after {LMS_TIMEOUT_SEC:.0f}s",
          True,
      )
    except Exception as e:
      return f"⚠️ Fallback Unload Failed: {e}", True

  return (
      "🟢 Offloader Live (LLM loaded)"
      if offloader_live
      else "🟡 Offloader Offline / Stale (LLM loaded)"
  ), False


# ==============================================================================
# 3. HARDWARE & PROCESS TELEMETRY HELPERS (ZERO-POWERSHELL EDITION)
# ==============================================================================
def get_gpu_vram_stats(handle) -> tuple[float, float, float]:
  """Returns (used_mb, total_mb, used_percent) for the primary NVIDIA GPU."""
  if not NVML_AVAILABLE or handle is None:
    return 0.0, 0.0, 0.0
  try:
    mem_info = pynvml.nvmlDeviceGetMemoryInfo(handle)
    used_mb = mem_info.used / (1024**2)
    total_mb = mem_info.total / (1024**2)
    percent = (mem_info.used / mem_info.total) * 100.0
    return used_mb, total_mb, percent
  except pynvml.NVMLError:
    return 0.0, 0.0, 0.0


def _query_wddm_gpu_process_mb() -> dict[int, float]:
  """
  Lightweight native Windows C++ counter fallback (typeperf.exe).
  Avoids spawning PowerShell/.NET CLR when NVML per-process VRAM is hidden by WDDM.
  Returns {pid: dedicated_vram_mb}.
  """
  if os.name != "nt":
    return {}

  pid_vram_mb: dict[int, float] = {}
  try:
    res = subprocess.run(
        [
            "typeperf",
            r"\GPU Process Memory(*)\Dedicated Usage",
            "-sc",
            "1",
        ],
        capture_output=True,
        text=True,
        timeout=4,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if res.returncode != 0 or not res.stdout:
      return {}

    # typeperf outputs CSV lines: header row with instance names, followed by numeric value row
    lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip().startswith('"')]
    if len(lines) < 2:
      return {}

    headers = [h.strip('"') for h in lines[0].split('","')]
    values = [v.strip('"') for v in lines[-1].split('","')]

    for header, val_str in zip(headers[1:], values[1:]):
      match = re.search(r"pid_(\d+)_", header)
      if not match:
        continue
      try:
        mb = float(val_str) / (1024**2)
        if mb >= 1.0:
          pid = int(match.group(1))
          pid_vram_mb[pid] = pid_vram_mb.get(pid, 0.0) + mb
      except ValueError:
        continue
  except Exception:
    pass

  return pid_vram_mb


def get_llama_vram_percent(handle, total_vram_mb: float) -> float:
  """Returns the percentage of total GPU VRAM currently held by llama-server.exe."""
  if total_vram_mb <= 0:
    return 0.0

  # Find active llama-server.exe PIDs quickly via psutil
  llama_pids = set()
  for p in psutil.process_iter(["pid", "name"]):
    try:
      if (p.info["name"] or "").lower() == "llama-server.exe":
        llama_pids.add(p.info["pid"])
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
      continue

  if not llama_pids:
    return 0.0

  # 1. Try NVML first
  if NVML_AVAILABLE and handle is not None:
    try:
      nv_procs = pynvml.nvmlDeviceGetComputeRunningProcesses(
          handle
      ) + pynvml.nvmlDeviceGetGraphicsRunningProcesses(handle)
      llama_mb = sum(
          (item.usedGpuMemory or 0) / (1024**2)
          for item in nv_procs
          if item.pid in llama_pids
      )
      if llama_mb > 0:
        return (llama_mb / total_vram_mb) * 100.0
    except pynvml.NVMLError:
      pass

  # 2. Native WDDM Fallback via typeperf.exe (zero PowerShell/.NET overhead)
  wddm_map = _query_wddm_gpu_process_mb()
  llama_mb = sum(wddm_map.get(pid, 0.0) for pid in llama_pids)
  if llama_mb > 0:
    return (llama_mb / total_vram_mb) * 100.0

  return 0.0


def get_gpu_name(handle) -> str:
  """Returns the primary NVIDIA GPU model name."""
  if not NVML_AVAILABLE or handle is None:
    return "NVML Unavailable (RAM-Only Mode)"
  try:
    name = pynvml.nvmlDeviceGetName(handle)
    return name.decode("utf-8") if isinstance(name, bytes) else str(name)
  except pynvml.NVMLError:
    return "Unknown NVIDIA GPU"


def get_top_ram_processes(limit: int = 3) -> str:
  """Finds the top system RAM consumers formatted for Discord telemetry."""
  procs = []
  for p in psutil.process_iter(["name", "memory_info"]):
    try:
      mem_info = p.info["memory_info"]
      if mem_info:
        rss_mb = mem_info.rss / (1024**2)
        procs.append((rss_mb, p.info["name"] or "Unknown"))
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
      continue

  procs.sort(reverse=True, key=lambda x: x[0])
  return "\n".join(f"• {name}: {mb:.0f} MB" for mb, name in procs[:limit])


def get_top_vram_processes(handle, limit: int = 3) -> str:
  """Finds top GPU VRAM consumers via NVML, falling back to native typeperf counters."""
  # 1. Try NVML first
  if NVML_AVAILABLE and handle is not None:
    try:
      nv_procs = pynvml.nvmlDeviceGetComputeRunningProcesses(
          handle
      ) + pynvml.nvmlDeviceGetGraphicsRunningProcesses(handle)
      merged = {}
      for item in nv_procs:
        used_mb = (item.usedGpuMemory or 0) / (1024**2)
        if used_mb > 0:
          try:
            name = psutil.Process(item.pid).name()
          except (psutil.NoSuchProcess, psutil.AccessDenied):
            name = f"PID {item.pid}"
          merged[name] = max(merged.get(name, 0.0), used_mb)

      if merged:
        sorted_gpu = sorted(merged.items(), key=lambda x: x[1], reverse=True)
        return "\n".join(
            f"• {name}: {mb:.0f} MB" for name, mb in sorted_gpu[:limit]
        )
    except pynvml.NVMLError:
      pass

  # 2. Native WDDM Fallback via typeperf.exe (zero PowerShell/.NET overhead)
  wddm_map = _query_wddm_gpu_process_mb()
  if wddm_map:
    merged = {}
    for pid, mb in wddm_map.items():
      try:
        name = psutil.Process(pid).name()
      except (psutil.NoSuchProcess, psutil.AccessDenied):
        name = f"PID {pid}"
      merged[name] = merged.get(name, 0.0) + mb

    sorted_gpu = sorted(merged.items(), key=lambda x: x[1], reverse=True)
    return "\n".join(
        f"• {name}: {mb:.0f} MB" for name, mb in sorted_gpu[:limit]
    )

  return "• No active GPU VRAM consumers reported"


# ==============================================================================
# 4. DISCORD WEBHOOK RELAY (WITH SQLITE STORE-AND-FORWARD QUEUE)
# ==============================================================================
def _post_embed_to_discord(
    title: str,
    description: str,
    color: int,
    fields: list[dict] | None = None,
    max_retries: int = 1,
    retry_delay: int = 5,
    custom_timestamp: str | None = None,
) -> bool:
  """Low-level HTTP POST helper for Discord webhooks."""
  if (
      not DISCORD_WEBHOOK_URL
      or "YOUR_DISCORD_WEBHOOK_URL" in DISCORD_WEBHOOK_URL
  ):
    return False

  timestamp = custom_timestamp or datetime.now().strftime("%I:%M:%S %p")
  embed = {
      "title": title,
      "description": description,
      "color": color,
      "footer": {"text": f"Overseer Unit 01 // Violet Directive // {timestamp}"},
  }
  if fields:
    embed["fields"] = fields

  payload = json.dumps({
      "username": "Overseer Unit 01",
      "embeds": [embed],
  }).encode("utf-8")

  for attempt in range(1, max_retries + 1):
    req = urllib.request.Request(
        DISCORD_WEBHOOK_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "OverseerTelemetry/1.0",
        },
        method="POST",
    )
    try:
      with urllib.request.urlopen(req, timeout=8):
        return True
    except Exception as e:
      print(f"[Overseer] Webhook attempt {attempt}/{max_retries} failed: {e}")
      if attempt < max_retries:
        time.sleep(retry_delay)

  return False


def send_discord_embed(
    title: str,
    description: str,
    color: int,
    fields: list[dict] | None = None,
    max_retries: int = 1,
    retry_delay: int = 5,
) -> bool:
  """Queues embed in SQLite first so alerts survive network drops, then sends."""
  print(f"\n[Overseer] {title}\n{description}\n")
  alert_id = telemetry_db.queue_alert(title, description, color, fields)

  delivered = _post_embed_to_discord(
      title=title,
      description=description,
      color=color,
      fields=fields,
      max_retries=max_retries,
      retry_delay=retry_delay,
  )
  if delivered and alert_id is not None:
    telemetry_db.mark_alert_sent(alert_id)
  return delivered


def flush_pending_alerts() -> None:
  """Replays any queued offline alerts once Discord connectivity returns."""
  pending = telemetry_db.get_pending_alerts(limit=5)
  for item in pending:
    orig_time = datetime.fromtimestamp(item["ts"]).strftime("%I:%M:%S %p")
    delivered = _post_embed_to_discord(
        title=f"{item['title']} (Buffered)",
        description=item["description"],
        color=item["color"],
        fields=item["fields"],
        max_retries=1,
        custom_timestamp=f"Queued {orig_time}",
    )
    if delivered:
      telemetry_db.mark_alert_sent(item["id"])
    else:
      break  # Stop flushing if network is still down

def evaluate_latched_anomaly(gpu_handle, ram_percent: float, vram_percent: float) -> None:
  """Persists latched capacity/thermal alerts in runtime/alert_state.json using numbers only."""
  total_ram_gb = round(psutil.virtual_memory().total / (1024**3), 1)
  gpu_temp_c = None
  if NVML_AVAILABLE and gpu_handle is not None:
    try:
      gpu_temp_c = float(
          pynvml.nvmlDeviceGetTemperature(gpu_handle, pynvml.NVML_TEMPERATURE_GPU)
      )
    except pynvml.NVMLError:
      gpu_temp_c = None

  state = lifecycle.read_json_safe(
      ALERT_STATE_FILE,
      {"ram_capacity_latched": False, "gpu_temp_latched": False},
  )
  changed = False

  # Latch when usable RAM drops meaningfully below expected capacity (e.g., an unseated DIMM).
  low_capacity = total_ram_gb < (EXPECTED_RAM_GB - 4.0)
  if low_capacity and not state.get("ram_capacity_latched", False):
    state["ram_capacity_latched"] = True
    changed = True
    send_discord_embed(
        title="[OVERSEER // LATCHED CAPACITY ANOMALY]",
        description=(
            f"total_ram_gb={total_ram_gb:.1f} | expected_ram_gb={EXPECTED_RAM_GB:.1f}"
            f" | ram_pct={ram_percent:.1f} | vram_pct={vram_percent:.1f}"
        ),
        color=COLOR_WARNING,
    )
  elif not low_capacity and state.get("ram_capacity_latched", False):
    state["ram_capacity_latched"] = False
    changed = True
    send_discord_embed(
        title="[OVERSEER // CAPACITY RESTORED]",
        description=(
            f"total_ram_gb={total_ram_gb:.1f} | expected_ram_gb={EXPECTED_RAM_GB:.1f}"
        ),
        color=COLOR_RESOLVED,
    )

  # Latch on GPU thermal spike; clear only after cooling 5 C below threshold.
  if gpu_temp_c is not None:
    if gpu_temp_c >= GPU_TEMP_ALERT_C and not state.get("gpu_temp_latched", False):
      state["gpu_temp_latched"] = True
      changed = True
      send_discord_embed(
          title="[OVERSEER // LATCHED THERMAL ANOMALY]",
          description=(
              f"gpu_temp_c={gpu_temp_c:.0f} | threshold_c={GPU_TEMP_ALERT_C:.0f}"
              f" | ram_pct={ram_percent:.1f} | vram_pct={vram_percent:.1f}"
          ),
          color=COLOR_CRITICAL,
      )
    elif (
        gpu_temp_c <= (GPU_TEMP_ALERT_C - 5.0)
        and state.get("gpu_temp_latched", False)
    ):
      state["gpu_temp_latched"] = False
      changed = True
      send_discord_embed(
          title="[OVERSEER // THERMAL NORMALIZED]",
          description=f"gpu_temp_c={gpu_temp_c:.0f} | threshold_c={GPU_TEMP_ALERT_C:.0f}",
          color=COLOR_RESOLVED,
      )

  if changed:
    lifecycle.write_json_atomic(ALERT_STATE_FILE, state)

def send_startup_ping(gpu_handle) -> None:
  """Sends a one-time purple boot embed with rolling baseline info."""
  gpu_name = get_gpu_name(gpu_handle)
  used_vram, total_vram, vram_percent = get_gpu_vram_stats(gpu_handle)
  ram_percent = psutil.virtual_memory().percent
  baseline = telemetry_db.get_rolling_baseline(24.0)

  vram_str = (
      f"{used_vram:.0f} / {total_vram:.0f} MB ({vram_percent:.1f}%)"
      if total_vram > 0
      else "Unavailable"
  )
  baseline_str = (
      f"RAM {baseline['avg_ram']}% | VRAM {baseline['avg_vram']}% ({baseline['samples']} samples)"
      if baseline["samples"] > 0
      else "Calibrating initial baseline..."
  )

  fields = [
      {"name": "Primary GPU", "value": gpu_name, "inline": False},
      {"name": "Initial VRAM", "value": vram_str, "inline": True},
      {"name": "System RAM", "value": f"{ram_percent:.1f}%", "inline": True},
      {"name": "24h Rolling Baseline", "value": baseline_str, "inline": False},
      {
          "name": "Alert Thresholds",
          "value": f"VRAM ≥ {VRAM_THRESHOLD_PERCENT:.0f}% | RAM ≥ {RAM_THRESHOLD_PERCENT:.0f}%",
          "inline": True,
      },
  ]

  send_discord_embed(
      title="[OVERSEER UNIT 01 // SUB-PROCESS ONLINE — VIOLET DIRECTIVE]",
      description=(
          "Automated hardware telemetry & surge relay (`pynvml` / `psutil` / `sqlite3`). "
          "Logging rolling baselines and watching VRAM/RAM capacity."
      ),
      color=COLOR_BOOT,
      fields=fields,
      max_retries=3,
      retry_delay=10,
  )


# ==============================================================================
# 5. MAIN TELEMETRY LOOP
# ==============================================================================
def main():
  guard = lifecycle.SingleInstanceGuard(
      mutex_name="LocalOverseerSingleInstanceMutex",
      linux_port=49153,
  )
  if not guard.acquire():
    print("[Overseer] Already running in the background. Exiting duplicate.")
    sys.exit(0)

  try:
    telemetry_db.init_db()
    print(f"[Overseer] SQLite telemetry initialized -> {telemetry_db.DB_PATH}")

    if not DISCORD_WEBHOOK_URL:
      print(
          "[Overseer] Warning: OVERSEER_WEBHOOK_URL not set in .env — alerts"
          " will print to console only."
      )

    gpu_handle = None
    if NVML_AVAILABLE:
      try:
        pynvml.nvmlInit()
        gpu_handle = pynvml.nvmlDeviceGetHandleByIndex(0)
        print("[Overseer] NVML initialized — monitoring GPU VRAM & System RAM...")
      except pynvml.NVMLError as e:
        print(f"[Overseer] NVML warning: {e}")
    else:
      print(
          "[Overseer] Warning: 'nvidia-ml-py' not installed. Monitoring System"
          " RAM only."
      )

    send_startup_ping(gpu_handle)

    ram_spike_start = 0.0
    vram_spike_start = 0.0
    last_ram_alert = 0.0
    last_vram_alert = 0.0
    last_sample_log = 0.0
    last_prune_time = time.time()
    ram_alert_active = False
    ram_drift_active = False
    vram_drift_active = False
    vram_alert_active = False
    ram_drift_start = 0.0
    vram_drift_start = 0.0
    last_ram_drift_alert = 0.0
    last_vram_drift_alert = 0.0
    startup_time = time.time()
    last_llama_vram_check = 0.0
    cached_llama_vram_pct = 0.0

    while True:
      now = time.time()

      locked, lock_reason = lifecycle.is_lockout_active(LOCKOUT_FILE)
      if locked:
        print(f"[Overseer] LOTO Lockout active ({lock_reason}) — halting daemon.")
        break
      ram_percent = psutil.virtual_memory().percent
      used_vram, total_vram, vram_percent = get_gpu_vram_stats(gpu_handle)
      offloader_state = get_offloader_state()

      # 0. Publish live heartbeat & system_health.json bridge for Amber & AI_Bot
      lifecycle.write_daemon_heartbeat(HEARTBEAT_FILE, "overseer.py", status="monitoring")

      # 0 = Normal, 1 = Trim Features (RAM >= 85% or VRAM >= 80%), 2 = Critical Surge (RAM >= 92%)
      shed_level = 0
      if ram_percent >= 92.0:
        shed_level = 2
      elif ram_percent >= RAM_THRESHOLD_PERCENT or vram_percent >= 80.0:
        shed_level = 1

      lifecycle.write_json_atomic(
          HEALTH_BRIDGE_FILE,
          {
              "timestamp": now,
              "ram_percent": round(ram_percent, 1),
              "vram_percent": round(vram_percent, 1),
              "vram_used_mb": round(used_vram, 0),
              "shed_level": shed_level,
              "top_ram": get_top_ram_processes(3),
          },
      )

      # 1. Log telemetry sample to SQLite every SAMPLE_LOG_INTERVAL_SEC (default 10s)
      if now - last_sample_log >= SAMPLE_LOG_INTERVAL_SEC:
        telemetry_db.log_sample(
            ram_percent=ram_percent,
            vram_percent=vram_percent,
            vram_used_mb=used_vram,
            offloaded=offloader_state["vram_offloaded"],
        )
        last_sample_log = now
        flush_pending_alerts()  # Drain any offline alerts when network is healthy
        evaluate_latched_anomaly(gpu_handle, ram_percent, vram_percent)

      # 2. Prune old SQLite rows once per hour to preserve disk headroom
      if now - last_prune_time >= 3600.0:
        telemetry_db.prune_old_records()
        last_prune_time = now

      # 3. Check Sustained System RAM Spike
      if ram_percent >= RAM_THRESHOLD_PERCENT:
        if ram_spike_start == 0.0:
          ram_spike_start = now
        elif (now - ram_spike_start >= SUSTAINED_SECONDS) and (
            now - last_ram_alert >= ALERT_COOLDOWN_SEC
        ):
          offloader_note, is_critical = check_and_relieve_memory(
              ram_percent, vram_percent
          )
          top_ram = get_top_ram_processes(3)
          baseline = telemetry_db.get_rolling_baseline(24.0)
          delta_str = (
              f" (24h avg: {baseline['avg_ram']}%)"
              if baseline["samples"] > 0
              else ""
          )
          send_discord_embed(
              title="🧠 [SYSTEM RAM SATURATION ALERT]",
              description=(
                  "Sustained RAM spike detected above"
                  f" **{RAM_THRESHOLD_PERCENT:.0f}%**."
              ),
              color=COLOR_CRITICAL if is_critical else COLOR_WARNING,
              fields=[
                  {
                      "name": "System RAM",
                      "value": f"**{ram_percent:.1f}%**{delta_str}",
                      "inline": True,
                  },
                  {
                      "name": "Relay Action",
                      "value": offloader_note,
                      "inline": False,
                  },
                  {
                      "name": "Top RAM Consumers",
                      "value": top_ram,
                      "inline": False,
                  },
              ],
          )
          last_ram_alert = now
          ram_alert_active = True
      else:
        ram_spike_start = 0.0
        if ram_alert_active:
          send_discord_embed(
              title="🟢 [CONFLUX STABILIZED // RAM]",
              description=(
                  "System RAM dropped back below"
                  f" **{RAM_THRESHOLD_PERCENT:.0f}%**."
              ),
              color=COLOR_RESOLVED,
              fields=[
                  {
                      "name": "Current System RAM",
                      "value": f"**{ram_percent:.1f}%**",
                      "inline": True,
                  }
              ],
          )
          ram_alert_active = False

      # 4. Check Sustained GPU VRAM Spike
      if vram_percent >= VRAM_THRESHOLD_PERCENT:
        if vram_spike_start == 0.0:
          vram_spike_start = now
        elif (now - vram_spike_start >= SUSTAINED_SECONDS) and (
            now - last_vram_alert >= ALERT_COOLDOWN_SEC
        ):
          offloader_note, is_critical = check_and_relieve_memory(
              ram_percent, vram_percent
          )
          top_vram = get_top_vram_processes(gpu_handle, 3)
          baseline = telemetry_db.get_rolling_baseline(24.0)
          delta_str = (
              f" (24h avg: {baseline['avg_vram']}%)"
              if baseline["samples"] > 0
              else ""
          )
          send_discord_embed(
              title="🎮 [GPU VRAM SATURATION ALERT]",
              description=(
                  "Sustained VRAM spike detected above"
                  f" **{VRAM_THRESHOLD_PERCENT:.0f}%**."
              ),
              color=COLOR_CRITICAL if is_critical else COLOR_WARNING,
              fields=[
                  {
                      "name": "GPU VRAM",
                      "value": (
                          f"**{vram_percent:.1f}%** ({used_vram:.0f} /"
                          f" {total_vram:.0f} MB){delta_str}"
                      ),
                      "inline": True,
                  },
                  {
                      "name": "Relay Action",
                      "value": offloader_note,
                      "inline": False,
                  },
                  {
                      "name": "Top VRAM Consumers",
                      "value": top_vram,
                      "inline": False,
                  },
              ],
          )
          last_vram_alert = now
          vram_alert_active = True
      else:
        vram_spike_start = 0.0
        if vram_alert_active:
          send_discord_embed(
              title="🟢 [CONFLUX STABILIZED // VRAM]",
              description=(
                  "GPU VRAM dropped back below"
                  f" **{VRAM_THRESHOLD_PERCENT:.0f}%**."
              ),
              color=COLOR_RESOLVED,
              fields=[
                  {
                      "name": "Current GPU VRAM",
                      "value": (
                          f"**{vram_percent:.1f}%** ({used_vram:.0f} /"
                          f" {total_vram:.0f} MB)"
                      ),
                      "inline": True,
                  }
              ],
          )
          vram_alert_active = False

      # 5. Guarded Early Baseline-Drift Check (Muted at startup + while gaming/offloaded)
      if (
          not offloader_state["vram_offloaded"]
          and (now - startup_time >= DRIFT_STARTUP_GRACE_SEC)
      ):
        baseline = telemetry_db.get_rolling_baseline(24.0)
        if baseline["samples"] >= MIN_BASELINE_SAMPLES:
          ram_delta = ram_percent - baseline["avg_ram"]
          if now - last_llama_vram_check >= 10.0:
            cached_llama_vram_pct = get_llama_vram_percent(gpu_handle, total_vram)
            last_llama_vram_check = now
          non_llm_vram_pct = max(0.0, vram_percent - cached_llama_vram_pct)
          vram_delta = non_llm_vram_pct - baseline["avg_vram"]

          # --- Early RAM Drift (Fires once per climb; resets only when drift drops) ---
          if ram_delta <= DRIFT_RESET_DELTA_PERCENT:
            ram_drift_active = False

          if (
              ram_delta >= DRIFT_DELTA_PERCENT
              and ram_percent < RAM_THRESHOLD_PERCENT
              and not ram_drift_active
          ):
            if ram_drift_start == 0.0:
              ram_drift_start = now
            elif (now - ram_drift_start >= SUSTAINED_SECONDS) and (
                now - last_ram_drift_alert >= ALERT_COOLDOWN_SEC
            ):
              top_ram = get_top_ram_processes(3)
              send_discord_embed(
                  title="📈 [EARLY DRIFT WARNING // SYSTEM RAM]",
                  description=(
                      f"RAM jumped **+{ram_delta:.1f}%** above your 24h"
                      " baseline (latched until drift drops below"
                      f" +{DRIFT_RESET_DELTA_PERCENT:.0f}%)."
                  ),
                  color=COLOR_WARNING,
                  fields=[
                      {
                          "name": "Live vs. 24h Baseline",
                          "value": (
                              f"**{ram_percent:.1f}%** (Avg:"
                              f" {baseline['avg_ram']}%)"
                          ),
                          "inline": True,
                      },
                      {
                          "name": "Top RAM Consumers",
                          "value": top_ram,
                          "inline": False,
                      },
                  ],
              )
              last_ram_drift_alert = now
              ram_drift_active = True
          else:
            ram_drift_start = 0.0

          # --- Early GPU VRAM Drift (Fires once per climb; resets when drift drops) ---
          if vram_delta <= DRIFT_RESET_DELTA_PERCENT:
            vram_drift_active = False

          if (
              vram_delta >= DRIFT_DELTA_PERCENT
              and vram_percent < VRAM_THRESHOLD_PERCENT
              and not vram_drift_active
          ):
            if vram_drift_start == 0.0:
              vram_drift_start = now
            elif (now - vram_drift_start >= SUSTAINED_SECONDS) and (
                now - last_vram_drift_alert >= ALERT_COOLDOWN_SEC
            ):
              top_vram = get_top_vram_processes(gpu_handle, 3)
              send_discord_embed(
                  title="📈 [EARLY DRIFT WARNING // GPU VRAM]",
                  description=(
                      f"VRAM jumped **+{vram_delta:.1f}%** above your 24h"
                      " baseline (latched until drift drops below"
                      f" +{DRIFT_RESET_DELTA_PERCENT:.0f}%)."
                  ),
                  color=COLOR_WARNING,
                  fields=[
                      {
                          "name": "Live vs. 24h Baseline",
                          "value": (
                              f"**{vram_percent:.1f}%** (Avg:"
                              f" {baseline['avg_vram']}%)"
                          ),
                          "inline": True,
                      },
                      {
                          "name": "Top VRAM Consumers",
                          "value": top_vram,
                          "inline": False,
                      },
                  ],
              )
              last_vram_drift_alert = now
              vram_drift_active = True
          else:
            vram_drift_start = 0.0
      else:
        # Reset drift timers cleanly whenever a game is running
        ram_drift_start = 0.0
        vram_drift_start = 0.0
        ram_drift_active = False
        vram_drift_active = False

      time.sleep(POLL_INTERVAL_SEC)

  finally:
    if NVML_AVAILABLE and gpu_handle is not None:
      try:
        pynvml.nvmlShutdown()
      except pynvml.NVMLError:
        pass
    guard.release()


if __name__ == "__main__":
  main()
