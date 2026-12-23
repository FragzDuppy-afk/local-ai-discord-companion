# cloud_router.py
# Standalone safeguard wrapper, mode toggle, and browser-search-first router for AI_Bot.py.
# Keeps offloader.py, sentinel.py, and the local Static preset completely isolated.

from collections import deque
import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request
import base64

# Load .env automatically if python-dotenv is installed so standalone CLI tests work too.
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

# Primary cloud cascade and air-gapped local Submind endpoint.
GEMINI_CASCADE = (
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemma-4",
)
GEMINI_API_BASE = (
    "https://" + "generativelanguage." + "googleapis.com" + "/v1beta/models"
)
LOCAL_SUBMIND_URL = "http://localhost:1234/v1/chat/completions"

# Persistent mode toggle configuration.
VALID_MODES = ("BROWSER_CLOUD", "LOCAL_STATIC")
ROUTE_STATE_FILE = Path("route_state.json")

# Safeguard budgets.
MAX_INPUT_CHARS = 5000          # Stays inside the 4,000-6,000 char TPM guard.
MAX_HISTORY_MESSAGES = 10       # Rolling window cap (8-10 messages).
RPM_COOLDOWN_SECONDS = 6.0      # Per-minute pacing guard (~10 RPM max).
DAILY_BACKGROUND_CAP = 15       # Separate ceiling for automated background calls.

# Pre-compile regex rules to block local paths and private LAN addresses.
_WINDOWS_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"'<>|]+")
# Valid IPv4 octet (0-255) so version numbers like 10.999.0.1 do not false-match
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"

# Blocks RFC 1918 LAN ranges (10/8, 172.16/12, 192.168/16) and Tailscale/CGNAT (100.64/10)
_PRIVATE_IP_RE = re.compile(
    rf"\b(?:"
    rf"10\.{_OCTET}\.{_OCTET}\.{_OCTET}"
    rf"|192\.168\.{_OCTET}\.{_OCTET}"
    rf"|172\.(?:1[6-9]|2\d|3[01])\.{_OCTET}\.{_OCTET}"
    rf"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.{_OCTET}\.{_OCTET}"
    rf")\b"
)

# Runtime state trackers.
_last_cloud_call = 0.0
_bg_day_key = ""
_bg_calls_today = 0
_recent_history: deque[dict] = deque(maxlen=MAX_HISTORY_MESSAGES)


def _get_gemini_key() -> str:
    """Reads the Gemini API key dynamically so import order in AI_Bot.py never blanks it."""
    return (
        os.getenv("GEMINI_API_KEY")
        or os.getenv("GOOGLE_API_KEY")
        or ""
    ).strip()


def _load_env_secrets() -> list[str]:
    """Collects non-empty secret values from environment variables for exact scrubbing."""
    secret_keys = (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "DISCORD_TOKEN",
        "BROWSER_BRIDGE_TOKEN",
    )
    values = [os.getenv(k, "").strip() for k in secret_keys]
    return [v for v in values if len(v) >= 6]


def scrub_outbound_text(text: str) -> tuple[str, list[str]]:
    """Blocks local paths, private IPs, and .env secrets before any cloud call."""
    flags: list[str] = []
    cleaned = text

    if _WINDOWS_PATH_RE.search(cleaned):
        cleaned = _WINDOWS_PATH_RE.sub("[REDACTED_LOCAL_PATH]", cleaned)
        flags.append("LOCAL_PATH")

    if _PRIVATE_IP_RE.search(cleaned):
        cleaned = _PRIVATE_IP_RE.sub("[REDACTED_LOCAL_IP]", cleaned)
        flags.append("LOCAL_IP")

    for secret in _load_env_secrets():
        if secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED_SECRET]")
            flags.append("ENV_SECRET")

    # Enforce hard character cap after scrubbing so TPM limits hold.
    if len(cleaned) > MAX_INPUT_CHARS:
        cleaned = cleaned[:MAX_INPUT_CHARS]
        flags.append("TRUNCATED_CHARS")

    return cleaned, flags


def check_cloud_budget(is_background: bool = False) -> tuple[bool, str | None]:
    """Enforces per-minute RPM spacing and the separate 15/day background cap."""
    global _last_cloud_call, _bg_day_key, _bg_calls_today
    now = time.time()
    today = time.strftime("%Y-%m-%d")

    if today != _bg_day_key:
        _bg_day_key = today
        _bg_calls_today = 0

    if is_background and _bg_calls_today >= DAILY_BACKGROUND_CAP:
        return False, f"ERR_BG_DAILY_CAP ({DAILY_BACKGROUND_CAP}/day reached)"

    elapsed = now - _last_cloud_call
    if elapsed < RPM_COOLDOWN_SECONDS:
        wait_s = round(RPM_COOLDOWN_SECONDS - elapsed, 1)
        return False, f"ERR_RPM_COOLDOWN (retry in {wait_s}s)"

    _last_cloud_call = now
    if is_background:
        _bg_calls_today += 1
    return True, None


def _post_json(url: str, payload: dict, headers: dict, timeout: int = 35) -> dict:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def call_gemini_cascade(
    prompt: str,
    is_background: bool = False,
    respect_cooldown: bool = True,
    record_history: bool = True,
) -> tuple[str | None, str | None]:
    """Runs privacy scrub + quota guard, then tries the configured model cascade."""
    api_key = _get_gemini_key()
    if not api_key:
        return None, "ERR_MISSING_GEMINI_KEY"

    if respect_cooldown:
        allowed, budget_err = check_cloud_budget(is_background=is_background)
        if not allowed:
            return None, budget_err

    safe_prompt, _ = scrub_outbound_text(prompt)
    history_block = list(_recent_history)[-MAX_HISTORY_MESSAGES:] if record_history else []
    contents = history_block + [{"role": "user", "parts": [{"text": safe_prompt}]}]

    last_err = "ERR_CASCADE_EXHAUSTED"
    for model_name in GEMINI_CASCADE:
        url = f"{GEMINI_API_BASE}/{model_name}:generateContent?key={api_key}"
        try:
            data = _post_json(
                url,
                {"contents": contents},
                {"Content-Type": "application/json"},
            )
            reply = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            if record_history:
                _recent_history.append({"role": "user", "parts": [{"text": safe_prompt}]})
                _recent_history.append({"role": "model", "parts": [{"text": reply}]})
            return reply, None
        except (urllib.error.URLError, TimeoutError, OSError, KeyError, IndexError, ValueError) as exc:
            last_err = f"ERR_MODEL_{model_name}: {type(exc).__name__}"

    return None, last_err


def route_primary_browser_first(
    user_question: str,
    run_ddgs_fn,
    bookmarklet_context: str = "",
) -> tuple[str | None, str | None]:
    """
    Primary route:
    1. Translate natural question into 2-3 clean DDGS search queries (not stored in history).
    2. Gather top search snippets + any Firefox bookmarklet highlight.
    3. Synthesize final reply through the Gemini cascade without tripping its own RPM timer.
    """
    safe_q, _ = scrub_outbound_text(user_question)
    query_prompt = (
        "Rewrite this question into 2 to 3 short web search queries, one per line, "
        "with no numbering or commentary:\n"
        f"{safe_q}"
    )
    raw_queries, q_err = call_gemini_cascade(
        query_prompt,
        is_background=False,
        respect_cooldown=True,
        record_history=False,
    )
    queries = (
        [line.strip() for line in raw_queries.splitlines() if line.strip()][:3]
        if raw_queries
        else [safe_q]
    )

    snippets: list[str] = []
    for q in queries:
        for item in run_ddgs_fn(q, max_results=3) or []:
            title = str(item.get("title", "")).strip()
            href = str(item.get("href", "")).strip()
            body = str(item.get("body", "")).strip()
            snippets.append(f"- {title} ({href}): {body}")

    context_parts = []
    if bookmarklet_context.strip():
        context_parts.append(f"Firefox Capture:\n{bookmarklet_context.strip()}")
    if snippets:
        context_parts.append("Web Search Results:\n" + "\n".join(snippets))

    if not context_parts:
        note = q_err or "WARN_SEARCH_EMPTY"
        fallback_reply, err = call_gemini_cascade(
            f"Answer concisely (note: live search returned no results):\n{safe_q}",
            respect_cooldown=False,
            record_history=True,
        )
        return fallback_reply, err or note

    synth_prompt = (
        "Answer the user question using the captured browser context and search results. "
        "Cite only the exact plain URLs shown in the search results above "
        "(use the page title if a URL is long or encoded).\n\n"
        + "\n\n".join(context_parts)
        + f"\n\nQuestion: {safe_q}"
    )
    return call_gemini_cascade(
        synth_prompt,
        is_background=False,
        respect_cooldown=False,
        record_history=True,
    )


def call_local_submind_strict(prompt: str, submind_available: bool) -> tuple[str | None, str | None]:
    """Air-gapped !local handler: hard fail-closed, never falls back to cloud Gemini."""
    if not submind_available:
        return None, "ERR_LOCAL_STANDBY (offloader flag false; cloud fallback blocked)"

    try:
        data = _post_json(
            LOCAL_SUBMIND_URL,
            {
                "model": "local-model",
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2,
            },
            {"Content-Type": "application/json"},
            timeout=15,
        )
        reply = data["choices"][0]["message"]["content"].strip()
        return reply, None
    except (urllib.error.URLError, KeyError, IndexError, ValueError) as exc:
        return None, f"ERR_LOCAL_OFFLINE ({type(exc).__name__}; cloud fallback blocked)"


def get_primary_mode() -> str:
    """Reads the saved primary route, falling back to .env if the state file is missing."""
    if ROUTE_STATE_FILE.exists():
        try:
            saved = json.loads(ROUTE_STATE_FILE.read_text(encoding="utf-8")).get("mode", "")
            if saved in VALID_MODES:
                return saved
        except (OSError, json.JSONDecodeError):
            pass
    env_default = os.getenv("PRIMARY_ROUTE", "BROWSER_CLOUD").strip().upper()
    return env_default if env_default in VALID_MODES else "BROWSER_CLOUD"


def set_primary_mode(new_mode: str) -> tuple[bool, str]:
    """Switches primary routing persistently and returns (ok, status_message)."""
    mode = new_mode.strip().upper()
    if mode not in VALID_MODES:
        return False, f"ERR_INVALID_MODE (use: {', '.join(VALID_MODES)})"
    ROUTE_STATE_FILE.write_text(json.dumps({"mode": mode}, indent=2), encoding="utf-8")
    return True, f"MODE_SET: {mode}"


def dispatch_message(
    user_text: str,
    run_ddgs_fn,
    submind_available: bool,
    bookmarklet_context: str = "",
) -> tuple[str | None, str | None]:
    """Routes normal messages according to the active toggle without silent cloud leaks."""
    mode = get_primary_mode()
    if mode == "LOCAL_STATIC":
        return call_local_submind_strict(user_text, submind_available=submind_available)
    return route_primary_browser_first(
        user_text,
        run_ddgs_fn=run_ddgs_fn,
        bookmarklet_context=bookmarklet_context,
    )

# Separate vision guardrails: PNG/JPEG/WEBP under 8MB, dedicated cooldown.
ALLOWED_IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp")
MAX_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MB strict cap
VISION_COOLDOWN_SECONDS = 12.0     # Dedicated per-minute pacing (~5 images/min max)
_last_vision_call = 0.0


def call_gemini_vision(
    image_bytes: bytes,
    mime_type: str,
    caption: str = "",
) -> tuple[str | None, str | None]:
    """Routes mobile photos strictly to cloud Gemini with its own cooldown and caps."""
    global _last_vision_call

    api_key = _get_gemini_key()
    if not api_key:
        return None, "ERR_MISSING_GEMINI_KEY"

    clean_mime = mime_type.split(";")[0].strip().lower()
    if clean_mime not in ALLOWED_IMAGE_TYPES:
        return None, f"ERR_UNSUPPORTED_IMAGE ({clean_mime or 'unknown'})"

    if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
        mb = round(len(image_bytes) / (1024 * 1024), 2)
        return None, f"ERR_IMAGE_SIZE ({mb}MB; max 8MB)"

    now = time.time()
    elapsed = now - _last_vision_call
    if elapsed < VISION_COOLDOWN_SECONDS:
        wait_s = round(VISION_COOLDOWN_SECONDS - elapsed, 1)
        return None, f"ERR_VISION_COOLDOWN (retry in {wait_s}s)"

    _last_vision_call = now

    raw_prompt = caption.strip() or (
        "If this photo shows a BSOD stop code, POST screen, error message, or hardware label, "
        "quote the exact visible codes or model numbers first and give concrete next checks. "
        "Otherwise, describe what is shown directly and concisely."
    )
    safe_prompt, _ = scrub_outbound_text(raw_prompt)
    encoded = base64.b64encode(image_bytes).decode("ascii")

    contents = [
        {
            "role": "user",
            "parts": [
                {"text": safe_prompt},
                {"inline_data": {"mime_type": clean_mime, "data": encoded}},
            ],
        }
    ]

    last_err = "ERR_VISION_CASCADE_EXHAUSTED"
    for model_name in GEMINI_CASCADE:
        url = f"{GEMINI_API_BASE}/{model_name}:generateContent?key={api_key}"
        try:
            data = _post_json(
                url,
                {"contents": contents},
                {"Content-Type": "application/json"},
                timeout=30,
            )
            reply = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            return reply, None
        except (urllib.error.URLError, KeyError, IndexError, ValueError) as exc:
            last_err = f"ERR_VISION_{model_name}: {type(exc).__name__}"

    return None, last_err
