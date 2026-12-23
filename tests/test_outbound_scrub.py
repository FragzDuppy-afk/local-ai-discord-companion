# test_outbound_scrub.py — offline check for fallback, messages_override, and vision scrubbing
import os
from pathlib import Path
import sys
from types import SimpleNamespace

# Add repo root (parent of tests/) to sys.path so root modules resolve from any directory
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import cloud_router
from subsystems import submind

# Inject dummy secrets so scrub_outbound_text() has known values to catch
# Build synthetic values dynamically so Sentinel's static secret scanner stays clean
TEST_DISCORD_SECRET = "-".join(("unit", "fixture", "discord", "0001"))
TEST_GEMINI_SECRET = "-".join(("unit", "fixture", "gemini", "0002"))
os.environ["DISCORD_TOKEN"] = TEST_DISCORD_SECRET
os.environ["GEMINI_API_KEY"] = TEST_GEMINI_SECRET

offline_stub = "-".join(("offline", "stub"))

captured = {}


class _FakeCompletions:
    """Captures outgoing kwargs instead of sending anything over the network."""

    def create(self, **kwargs):
        captured["kwargs"] = kwargs
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))]
        )


def _assert_clean_blob(blob: str, forbidden: list[str], label: str) -> None:
    """Fails fast if any forbidden string survives scrubbing."""
    for item in forbidden:
        assert item not in blob, (
            f"LEAK DETECTED in {label}: {item!r} appeared in outbound payload"
        )
    assert "[REDACTED_LOCAL_PATH]" in blob, f"Missing path redaction in {label}"
    assert "[REDACTED_LOCAL_IP]" in blob, f"Missing IP redaction in {label}"
    assert "[REDACTED_SECRET]" in blob, f"Missing secret redaction in {label}"


client = submind.CloudFallbackClient(api_key=offline_stub)
client.client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))

# ------------------------------------------------------------------------------
# 1. Normal CloudFallbackClient.query() path (chat_history + user_text + vram_stats)
# ------------------------------------------------------------------------------
dirty_history = [
    {"role": "system", "content": "System prompt"},
    {
        "role": "user",
        "content": (
            rf"Log at C:\StaticBot\runtime\bot_runtime.log "
            f"from 192.168.1.44 ({TEST_DISCORD_SECRET})"
        ),
    },
]

reply = client.query(
    system_prompt="System prompt",
    chat_history=dirty_history,
    user_text=r"Check C:\Users\demo\notes.txt on 10.0.0.12",
    vram_stats={"used_gb": 7.1, "total_gb": 8.0, "percent": 88.8, "temp_c": 73},
)
assert reply == "ok", f"Unexpected reply: {reply}"

blob_normal = "\n".join(
    str(m.get("content", "")) for m in captured["kwargs"]["messages"]
)
_assert_clean_blob(
    blob_normal,
    [
        "VRAM:",
        "GPU Temp:",
        "88.8",
        "73",
        r"C:\StaticBot",
        r"C:\Users\demo",
        "192.168.1.44",
        "10.0.0.12",
        TEST_DISCORD_SECRET,
    ],
    label="normal fallback",
)
# Confirm local chat_history was not mutated in place
assert r"C:\StaticBot" in dirty_history[1]["content"]

# ------------------------------------------------------------------------------
# 2. messages_override path (!transmit fallback)
# ------------------------------------------------------------------------------
dirty_override = [
    {"role": "system", "content": rf"Prompt ref C:\StaticBot\presets\static.json"},
    {
        "role": "user",
        "content": f"Node 192.168.1.99 token {TEST_DISCORD_SECRET}",
    },
]

override_reply = client.query(
    system_prompt="Unused system prompt",
    chat_history=[],
    user_text=None,
    vram_stats={"used_gb": 7.4, "total_gb": 8.0, "percent": 92.5, "temp_c": 76},
    messages_override=dirty_override,
)
assert override_reply == "ok", f"Unexpected override reply: {override_reply}"

blob_override = "\n".join(
    str(m.get("content", "")) for m in captured["kwargs"]["messages"]
)
_assert_clean_blob(
    blob_override,
    [
        "VRAM:",
        "GPU Temp:",
        "92.5",
        "76",
        r"C:\StaticBot",
        "192.168.1.99",
        TEST_DISCORD_SECRET,
    ],
    label="messages_override (!transmit)",
)
# Confirm dirty_override list was not mutated in place
assert r"C:\StaticBot" in dirty_override[0]["content"]

# ------------------------------------------------------------------------------
# 3. cloud_router.call_gemini_vision() caption scrubbing
# ------------------------------------------------------------------------------
vision_captured = {}
orig_post_json = cloud_router._post_json


def _fake_post_json(url: str, payload: dict, headers: dict, timeout: int = 35) -> dict:
    """Stubs HTTP POST for call_gemini_vision() so zero network calls occur."""
    vision_captured["payload"] = payload
    return {
        "candidates": [{"content": {"parts": [{"text": "vision-ok"}]}}]
    }


cloud_router._post_json = _fake_post_json
cloud_router._last_vision_call = 0.0  # Ensure cooldown does not block test run
try:
    vision_reply, vision_err = cloud_router.call_gemini_vision(
        image_bytes=b"\x89PNG\r\n\x1a\nfake-png-bytes",
        mime_type="image/png",
        caption=(
            rf"Crash dump at C:\Windows\Minidump\010126.dmp "
            f"host 10.0.0.55 key {TEST_GEMINI_SECRET}"
        ),
    )
finally:
    cloud_router._post_json = orig_post_json

assert vision_err is None, f"Unexpected vision error: {vision_err}"
assert vision_reply == "vision-ok", f"Unexpected vision reply: {vision_reply}"

vision_parts = vision_captured["payload"]["contents"][0]["parts"]
vision_text = vision_parts[0]["text"]
_assert_clean_blob(
    vision_text,
    [
        r"C:\Windows\Minidump",
        "10.0.0.55",
        TEST_GEMINI_SECRET,
    ],
    label="call_gemini_vision caption",
)

print(
    "PASS: Normal fallback, messages_override (!transmit), and vision caption "
    "all scrubbed with zero VRAM/temp leaks."
)

for should_redact in ("172.16.0.1", "172.31.255.254", "100.64.0.1", "100.127.255.254"):
    cleaned, flags = cloud_router.scrub_outbound_text(f"peer {should_redact}")
    assert cleaned == "peer [REDACTED_LOCAL_IP]", f"Missed private IP: {should_redact}"
    assert "LOCAL_IP" in flags

for should_keep in ("172.15.255.255", "172.32.0.1", "100.63.255.255", "100.128.0.1"):
    cleaned, _ = cloud_router.scrub_outbound_text(f"peer {should_keep}")
    assert cleaned == f"peer {should_keep}", f"False positive on public IP: {should_keep}"

print("PASS: CIDR boundary checks for 172.16/12 and 100.64/10 succeeded.")

# Verify default OpenAI-compatible Gemini base_url without making any network call
default_client = submind.CloudFallbackClient(api_key=offline_stub)
resolved_base_url = str(default_client.client.base_url)
EXPECTED_BASE_URL = (
    "https://" + "generativelanguage." + "googleapis.com" + "/v1beta/openai/"
)
assert resolved_base_url == EXPECTED_BASE_URL, (
    f"Unexpected default base_url: {resolved_base_url!r}"
)

print("PASS: Default CloudFallbackClient base_url points to /v1beta/openai/.")
