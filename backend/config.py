import os
from dotenv import load_dotenv
from langchain_google_genai import ChatGoogleGenerativeAI
from typing import Optional

load_dotenv()

# Resolve the active Gemini API key — prefer the one that starts with AIzaSy
# Priority: GEMINI_API_KEY (if valid) > GOOGLE_API_KEY (if valid)
_candidate_keys = [
    os.getenv("GEMINI_API_KEY", ""),
    os.getenv("GOOGLE_API_KEY", ""),
]
_resolved_key = next((k for k in _candidate_keys if k.startswith("AIzaSy")), "")

if _resolved_key:
    os.environ["GOOGLE_API_KEY"] = _resolved_key
    os.environ["GEMINI_API_KEY"] = _resolved_key
else:
    import logging as _log
    _log.warning(
        "[config] WARNING: No valid Gemini API key found (must start with 'AIzaSy'). "
        "Set GEMINI_API_KEY or GOOGLE_API_KEY in your environment. All LLM calls will fail."
    )

# Multi-Model Cache for dynamic Gemini model selection
_llm_cache = {}

AVAILABLE_MODELS = [
    {"id": "gemini-2.5-flash", "label": "Gemini 2.5 Flash (Ultra Fast & Recommended)"},
    {"id": "gemini-2.5-flash-lite", "label": "Gemini 2.5 Flash Lite (Lowest Latency)"},
    {"id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash Lite (Deep Reasoning)"}
]

DEFAULT_MODEL = "gemini-2.5-flash"

def get_llm(model_name: Optional[str] = None):
    """Returns a cached LangChain LLM instance for the specified Gemini model."""
    # Map deprecated, 404, or legacy models to high-speed stable models
    alias_map = {
        "gemini-1.5-flash": "gemini-2.5-flash",
        "gemini-2.0-flash": "gemini-2.5-flash",
        "gemini-3-flash-preview": "gemini-2.5-flash",
        "gemini-flash-latest": "gemini-2.5-flash",
        "gemini-3.5-flash-lite": "gemini-2.5-flash",
    }
    requested_model = model_name
    if model_name in alias_map:
        model_name = alias_map[model_name]
    elif not model_name:
        model_name = DEFAULT_MODEL

    # Disable hidden thinking tokens by default on 2.5-flash for fast time-to-first-token
    # unless Deep Reasoning was explicitly chosen or GEMINI_THINKING_BUDGET is overridden.
    thinking_budget_env = os.getenv("GEMINI_THINKING_BUDGET", "").strip()
    if thinking_budget_env:
        thinking_budget = int(thinking_budget_env)
    elif requested_model == "gemini-3.5-flash-lite":
        thinking_budget = None
    else:
        thinking_budget = 0

    cache_key = (model_name, thinking_budget)
    if cache_key not in _llm_cache:
        from backend.utils.guardrails import MAX_OUTPUT_TOKENS
        kwargs = {
            "model": model_name,
            "temperature": 0.2,
            "max_retries": 1,
            "max_output_tokens": MAX_OUTPUT_TOKENS,
        }
        if thinking_budget is not None and "2.5-flash" in model_name and "lite" not in model_name:
            kwargs["thinking_budget"] = thinking_budget
        _llm_cache[cache_key] = ChatGoogleGenerativeAI(**kwargs)
    return _llm_cache[cache_key]
