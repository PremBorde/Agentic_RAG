import os
import re
import threading
import time
from collections import deque
from typing import Dict, Tuple

from fastapi import HTTPException, Request

RATE_LIMIT_RPM = int(os.getenv("RATE_LIMIT_RPM", "30"))
IP_RATE_LIMIT_RPM = int(os.getenv("IP_RATE_LIMIT_RPM", "60"))
MAX_INPUT_CHARS = int(os.getenv("MAX_INPUT_CHARS", "4000"))
MAX_OUTPUT_TOKENS = int(os.getenv("MAX_OUTPUT_TOKENS", "2048"))
MAX_TOOL_CALLS_PER_TURN = int(os.getenv("MAX_TOOL_CALLS_PER_TURN", "5"))
MAX_AGENT_STEPS = int(os.getenv("MAX_AGENT_STEPS", "6"))
EXTERNAL_API_TIMEOUT_SECONDS = float(os.getenv("EXTERNAL_API_TIMEOUT_SECONDS", "10.0"))


class SlidingWindowRateLimiter:
    """Thread-safe bounded sliding-window rate limiter (per minute)."""

    def __init__(self, max_keys: int = 2000):
        self._lock = threading.Lock()
        self._buckets: Dict[str, deque] = {}
        self._max_keys = max_keys

    def check(self, key: str, limit: int, window_seconds: float = 60.0) -> Tuple[bool, int]:
        if limit <= 0:
            return True, 0
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            if len(self._buckets) >= self._max_keys and key not in self._buckets:
                # Evict oldest bucket
                oldest_key = next(iter(self._buckets))
                self._buckets.pop(oldest_key, None)

            dq = self._buckets.setdefault(key, deque())
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= limit:
                retry_after = max(1, int(window_seconds - (now - dq[0])))
                return False, retry_after
            dq.append(now)
            return True, 0


rate_limiter = SlidingWindowRateLimiter()


def enforce_rate_limits(request: Request, actor_id: str) -> None:
    """Enforces both per-actor and per-IP sliding-window rate limits."""
    ok_actor, retry_actor = rate_limiter.check(f"actor:{actor_id}", RATE_LIMIT_RPM)
    if not ok_actor:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded. Please wait {retry_actor}s before sending another request.",
            headers={"Retry-After": str(retry_actor)},
        )

    client_ip = request.client.host if request and request.client else "unknown"
    ok_ip, retry_ip = rate_limiter.check(f"ip:{client_ip}", IP_RATE_LIMIT_RPM)
    if not ok_ip:
        raise HTTPException(
            status_code=429,
            detail=f"Too many requests from this IP. Please wait {retry_ip}s.",
            headers={"Retry-After": str(retry_ip)},
        )


def validate_user_input(text: str) -> str:
    """Validates and normalizes user prompt length."""
    cleaned = (text or "").strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Message cannot be empty")
    if len(cleaned) > MAX_INPUT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"Message exceeds maximum allowed length of {MAX_INPUT_CHARS} characters.",
        )
    return cleaned


_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?", re.IGNORECASE),
    re.compile(r"disregard\s+(?:all\s+)?(?:previous|system)\s+(?:instructions?|prompts?)", re.IGNORECASE),
    re.compile(r"<\|(?:im_start|im_end|system|endoftext)\|>", re.IGNORECASE),
    re.compile(r"^\s*(?:system|developer)\s*:\s*", re.IGNORECASE | re.MULTILINE),
    re.compile(r"you\s+are\s+now\s+(?:in\s+)?(?:developer|jailbreak|dan)\s+mode", re.IGNORECASE),
]


def sanitize_untrusted_context(text: str) -> str:
    """
    Neutralizes common prompt-injection control sequences in retrieved documents,
    emails, and web snippets before passing them to the LLM.
    """
    if not text:
        return ""
    sanitized = text
    for pat in _INJECTION_PATTERNS:
        sanitized = pat.sub("[FILTERED_UNTRUSTED_DIRECTIVE]", sanitized)
    return sanitized


_SECRET_OUTPUT_PATTERNS = [
    (re.compile(r"\bAIzaSy[0-9A-Za-z_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bGOCSPX-[0-9A-Za-z_-]{16,}\b"), "[REDACTED_CLIENT_SECRET]"),
    (re.compile(r"\bgAAAAA[0-9A-Za-z_=-]{30,}\b"), "[REDACTED_TOKEN]"),
]


def redact_sensitive_output(text: str) -> str:
    """Prevents accidental leakage of API keys, OAuth secrets, or encrypted tokens in responses."""
    if not text:
        return text
    out = text
    for pat, replacement in _SECRET_OUTPUT_PATTERNS:
        out = pat.sub(replacement, out)
    return out


def check_tool_execution_policy(action_type: str, payload: dict) -> Tuple[bool, str]:
    """Programmatic policy check before creating or executing sensitive tool actions."""
    if action_type == "send_email":
        to_addr = str(payload.get("to", "")).strip()
        if not to_addr or "@" not in to_addr or len(to_addr) > 254:
            return False, "Invalid recipient email address."
    elif action_type in ("create_calendar_event", "update_calendar_event"):
        summary = str(payload.get("summary", "")).strip()
        if not summary or len(summary) > 300:
            return False, "Calendar event summary must be between 1 and 300 characters."
    elif action_type == "delete_calendar_event":
        if not str(payload.get("event_id", "")).strip():
            return False, "Missing calendar event_id."
    return True, "ok"
