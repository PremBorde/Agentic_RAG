import asyncio
import json as _json
import re
import time
import uuid
from typing import AsyncGenerator, Optional

from backend.config import get_llm
from backend.embeddings import safe_str
from backend.graph import prep_app
from backend.memory import get_thread_context_str, record_thread_turn
from backend.prompts import PROMPT_VERSION, conv_prompt, gen_prompt
from backend.services.database import get_relevant_memories_text, save_conversation_message
from backend.services.google_service import get_connection_status
from backend.services.router import QueryIntent, classify_query
from backend.utils.cache import get_corpus_version, response_cache
from backend.utils.guardrails import redact_sensitive_output
from backend.utils.retry import astream_with_backoff, format_friendly_error
from backend.utils.telemetry import RequestTelemetry, estimate_tokens
import backend.vector_store as vs_module


def sanitize_citations(text: str) -> str:
    """
    Cleans up malformed LLM citation strings, e.g. '([2 [6263] -81])' -> '[2]'.
    Ensures citations are strictly formatted as simple [1], [2].
    """
    if not text:
        return text
    text = re.sub(r"\(\s*\[([0-9]{1,2})\b[^\)]*\]\s*\)", r"[\1]", text)
    text = re.sub(r"\(\s*\[([0-9]{1,2})\]\s*(?:\[\d+\][^\)]*|[^\)]*)\)", r"[\1]", text)
    text = re.sub(r"\(\s*\[([0-9]{1,2})\]\s*\)", r"[\1]", text)
    return text


def _persist_turn(
    thread_id: str,
    question: str,
    full_answer: str,
    source: str,
    docs_meta: list,
    proposal: Optional[dict],
    images_meta: list,
    user_id: Optional[str],
    message_id: Optional[str],
    assistant_message_id: Optional[str],
) -> None:
    if not thread_id:
        return
    record_thread_turn(thread_id, "user", question)
    record_thread_turn(thread_id, "assistant", full_answer)
    try:
        u_msg_id = message_id or f"msg_{uuid.uuid4().hex[:10]}"
        a_msg_id = assistant_message_id or f"msg_{uuid.uuid4().hex[:10]}"
        save_conversation_message(thread_id, u_msg_id, "user", question, user_id=user_id)
        save_conversation_message(
            thread_id,
            a_msg_id,
            "assistant",
            full_answer,
            source=source,
            metadata={"retrievedDocs": docs_meta, "proposal": proposal, "images": images_meta},
            user_id=user_id,
        )
    except Exception:
        pass


def _stage_for_decision(decision) -> Optional[str]:
    intent = decision.intent
    sub = decision.sub_action
    if intent == QueryIntent.DOCUMENT_RAG:
        return "searching_docs"
    if intent == QueryIntent.WEB_SEARCH:
        return "searching_web"
    if intent == QueryIntent.IMAGE_SEARCH:
        return "searching_images"
    if intent == QueryIntent.GMAIL:
        return "preparing_draft" if sub == "create_draft" else "searching_gmail"
    if intent == QueryIntent.CALENDAR:
        return "checking_calendar"
    if intent == QueryIntent.TASK:
        return "organizing_tasks"
    if intent == QueryIntent.MULTI_STEP:
        return "searching_gmail"
    return None


async def stream_chat_events(
    question: str,
    model_name: str,
    thread_id: str,
    user_id: Optional[str] = None,
    doc_id: Optional[str] = None,
    doc_ids: Optional[list[str]] = None,
    message_id: Optional[str] = None,
    assistant_message_id: Optional[str] = None,
) -> AsyncGenerator[str, None]:
    """Generates Server-Sent Events (SSE) using the unified LangGraph orchestration pipeline."""
    telemetry = RequestTelemetry(actor_id=user_id)
    yield 'data: {"type":"stage","stage":"thinking"}\n\n'

    chat_hist = get_thread_context_str(thread_id)
    memories = get_relevant_memories_text(user_id=user_id)
    conn_info = get_connection_status(user_id)
    if conn_info.get("connected"):
        active_email = conn_info.get("email") or "User"
        google_ctx = (
            f"Active User Workspace: Connected to Google as {active_email} "
            "(Gmail and Google Calendar enabled and accessible via tools)."
        )
        memories = f"{memories}\n{google_ctx}" if memories else google_ctx

    doc_count = len(vs_module.vector_store.index_to_docstore_id) if vs_module.vector_store else 0
    source = "Assistant"
    docs_meta = []
    images_meta = []
    answer_parts: list[str] = []
    proposal = None

    try:
        _active_llm = None

        def get_active_llm():
            nonlocal _active_llm
            if _active_llm is None:
                _active_llm = get_llm(model_name)
            return _active_llm

        decision = classify_query(question, doc_count=doc_count, has_history=bool(chat_hist))
        telemetry.intent = decision.intent.value
        telemetry.graph_path = decision.selected_path
        telemetry.tools_executed = list(decision.tools_selected or [])

        # Check safe read-only response cache (strictly isolated by user_id, model, prompt_version, corpus_version)
        is_cacheable_intent = decision.intent in (QueryIntent.DOCUMENT_RAG, QueryIntent.GENERAL_KNOWLEDGE)
        resp_cache_key = None
        if is_cacheable_intent:
            resp_cache_key = (
                user_id,
                model_name,
                PROMPT_VERSION,
                get_corpus_version(),
                doc_id,
                tuple(doc_ids or ()),
                question.strip().lower(),
            )
            cached_entry = response_cache.get(resp_cache_key)
            if cached_entry is not None:
                telemetry.cache_hit = True
                source = cached_entry["source"]
                docs_meta = cached_entry["docs_meta"]
                yield f'data: {_json.dumps({"type":"meta","source":source,"retrieved_docs":docs_meta,"cached":True})}\n\n'
                yield 'data: {"type":"stage","stage":"generating"}\n\n'
                cached_text = cached_entry["answer"]
                answer_parts.append(cached_text)
                yield f"data: {_json.dumps({'type':'token','text':cached_text})}\n\n"
                yield 'data: {"type":"stage","stage":"success"}\n\n'
                yield 'data: {"type":"done"}\n\n'
                telemetry.finalize(model_name)
                _persist_turn(
                    thread_id, question, cached_text, source, docs_meta,
                    None, [], user_id, message_id, assistant_message_id
                )
                return

        stage_name = _stage_for_decision(decision)
        if stage_name:
            yield f'data: {_json.dumps({"type": "stage", "stage": stage_name}, separators=(",", ":"))}\n\n'

        initial_state = {
            "question": question,
            "context": "",
            "answer": "",
            "source": "Assistant",
            "docs_metadata": [],
            "model_name": model_name,
            "thread_id": thread_id,
            "chat_history": chat_hist,
            "user_id": user_id,
            "doc_id": doc_id,
            "doc_ids": doc_ids,
            "memories": memories,
            "intent_name": decision.intent.value,
            "sub_action": decision.sub_action,
            "params": decision.params,
        }

        t_prep0 = time.perf_counter()
        prep_state = await asyncio.to_thread(prep_app.invoke, initial_state)
        telemetry.retrieval_ms = (time.perf_counter() - t_prep0) * 1000.0

        source = prep_state.get("source", "Assistant")
        docs_meta = prep_state.get("docs_metadata", [])
        images_meta = prep_state.get("images_meta") or []
        proposal = prep_state.get("proposal")
        context = prep_state.get("context", "")
        if proposal:
            telemetry.approval_status = proposal.get("status", "pending")

        meta_payload = {"type": "meta", "source": source, "retrieved_docs": docs_meta}
        if prep_state.get("requires_google_auth"):
            meta_payload["requires_google_auth"] = True
        if decision.intent == QueryIntent.IMAGE_SEARCH:
            meta_payload["images"] = images_meta
        yield f"data: {_json.dumps(meta_payload)}\n\n"

        if decision.intent == QueryIntent.IMAGE_SEARCH and images_meta is not None and prep_state.get("image_query"):
            yield f'data: {_json.dumps({"type":"images","images":images_meta,"query":prep_state.get("image_query"),"provider":prep_state.get("image_provider")})}\n\n'

        if proposal:
            yield f'data: {_json.dumps({"type":"proposal","proposal":proposal})}\n\n'

        yield 'data: {"type":"stage","stage":"generating"}\n\n'

        if prep_state.get("skip_llm") or prep_state.get("answer"):
            direct_text = prep_state.get("answer", "")
            if decision.intent == QueryIntent.CONVERSATIONAL and direct_text:
                words = direct_text.split(" ")
                for i, w in enumerate(words):
                    chunk_text = w if i == 0 else " " + w
                    answer_parts.append(chunk_text)
                    yield f"data: {_json.dumps({'type':'token','text':chunk_text})}\n\n"
                    await asyncio.sleep(0.015)
            elif direct_text:
                answer_parts.append(direct_text)
                yield f"data: {_json.dumps({'type':'token','text':direct_text})}\n\n"
        else:
            prompt_mode = prep_state.get("prompt_mode") or ("conv" if not context else "gen")
            if prompt_mode == "conv":
                prompt_val = conv_prompt.invoke({
                    "memories": memories,
                    "chat_history": chat_hist,
                    "question": question,
                })
            else:
                prompt_val = gen_prompt.invoke({
                    "memories": memories,
                    "chat_history": chat_hist,
                    "context": context,
                    "question": question,
                })

            t_llm0 = time.perf_counter()
            telemetry.llm_calls += 1
            telemetry.input_tokens = estimate_tokens(safe_str(prompt_val))
            async for chunk in astream_with_backoff(get_active_llm(), prompt_val):
                usage = getattr(chunk, "usage_metadata", None)
                if isinstance(usage, dict):
                    if usage.get("input_tokens"):
                        telemetry.input_tokens = int(usage["input_tokens"])
                    if usage.get("output_tokens"):
                        telemetry.output_tokens = int(usage["output_tokens"])
                token = safe_str(chunk.content)
                if token:
                    answer_parts.append(token)
                    yield f"data: {_json.dumps({'type':'token','text':token})}\n\n"
            telemetry.llm_ms = (time.perf_counter() - t_llm0) * 1000.0
            if telemetry.output_tokens == 0:
                telemetry.output_tokens = estimate_tokens("".join(answer_parts))

        yield 'data: {"type":"stage","stage":"success"}\n\n'
        yield 'data: {"type":"done"}\n\n'

        full_answer = redact_sensitive_output(sanitize_citations("".join(safe_str(p) for p in answer_parts)))
        if is_cacheable_intent and resp_cache_key is not None and full_answer and not proposal:
            response_cache.set(
                resp_cache_key,
                {"source": source, "docs_meta": docs_meta, "answer": full_answer},
            )

        telemetry.finalize(model_name)
        _persist_turn(
            thread_id, question, full_answer, source, docs_meta,
            proposal, images_meta, user_id, message_id, assistant_message_id
        )

    except Exception as exc:
        telemetry.error = str(exc)[:200]
        telemetry.finalize(model_name)
        msg = format_friendly_error(exc)
        yield 'data: {"type":"stage","stage":"error"}\n\n'
        yield f"data: {_json.dumps({'type':'error','text':msg})}\n\n"
