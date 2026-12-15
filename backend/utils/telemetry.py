import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger("agentic_studio.telemetry")

# Configurable pricing per 1M tokens (USD)
MODEL_PRICING_PER_1M: Dict[str, Dict[str, float]] = {
    "gemini-2.5-flash": {"input": 0.15, "output": 0.60},
    "gemini-2.5-flash-lite": {"input": 0.10, "output": 0.40},
}


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, len(text) // 4)


def calculate_cost_usd(model_name: str, input_tokens: int, output_tokens: int) -> float:
    pricing = MODEL_PRICING_PER_1M.get(model_name, MODEL_PRICING_PER_1M["gemini-2.5-flash"])
    cost = (input_tokens / 1_000_000.0) * pricing["input"] + (output_tokens / 1_000_000.0) * pricing["output"]
    return round(cost, 8)


@dataclass
class RequestTelemetry:
    request_id: str = field(default_factory=lambda: f"req_{uuid.uuid4().hex[:12]}")
    actor_id: Optional[str] = None
    intent: str = "unknown"
    graph_path: str = ""
    tools_executed: List[str] = field(default_factory=list)
    retrieval_ms: float = 0.0
    llm_ms: float = 0.0
    total_ms: float = 0.0
    llm_calls: int = 0
    retries: int = 0
    fallbacks: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    cache_hit: bool = False
    approval_status: Optional[str] = None
    error: Optional[str] = None
    _start_time: float = field(default_factory=time.perf_counter, repr=False)

    def finalize(self, model_name: str = "gemini-2.5-flash") -> Dict[str, Any]:
        self.total_ms = round((time.perf_counter() - self._start_time) * 1000.0, 2)
        self.estimated_cost_usd = calculate_cost_usd(model_name, self.input_tokens, self.output_tokens)
        record = {
            "request_id": self.request_id,
            "intent": self.intent,
            "graph_path": self.graph_path,
            "tools_executed": self.tools_executed,
            "retrieval_ms": round(self.retrieval_ms, 2),
            "llm_ms": round(self.llm_ms, 2),
            "total_ms": self.total_ms,
            "llm_calls": self.llm_calls,
            "retries": self.retries,
            "fallbacks": self.fallbacks,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "estimated_cost_usd": self.estimated_cost_usd,
            "cache_hit": self.cache_hit,
            "approval_status": self.approval_status,
            "error": self.error,
        }
        logger.info(f"[TELEMETRY] {json.dumps(record)}")
        return record


def is_langsmith_enabled() -> bool:
    return (
        os.getenv("LANGCHAIN_TRACING_V2", "").lower() == "true"
        and bool(os.getenv("LANGCHAIN_API_KEY", "").strip())
    )
