import asyncio
import json as _json
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, TypedDict

from langchain_core.output_parsers import StrOutputParser
from langgraph.graph import END, START, StateGraph

from backend.config import get_llm
from backend.embeddings import safe_str
from backend.memory import get_last_user_query
from backend.prompts import conv_prompt, gen_prompt
from backend.services.approval_service import propose_action
from backend.services.database import (
    add_memory,
    complete_task,
    create_task,
    get_overdue_tasks,
    get_relevant_memories_text,
    list_memories,
    list_tasks,
)
from backend.services.google_service import (
    check_calendar_availability,
    create_email_draft,
    find_free_meeting_slots,
    get_connection_status,
    list_calendar_events,
    read_email,
    search_emails,
    summarize_email_thread,
)
from backend.services.hybrid_retriever import determine_retrieval_k, hybrid_retriever
from backend.services.okf_retriever import (
    format_okf_context,
    is_relational_or_multihop_query,
    retrieve_okf_concepts,
)
from backend.services.query_processor import extract_document_filter, resolve_contextual_query
from backend.services.router import QueryIntent, classify_query
from backend.tools import (
    FORBIDDEN_SEARCH_TERMS,
    detect_calendar_intent,
    detect_gmail_intent,
    detect_memory_intent,
    detect_multi_intent,
    detect_task_intent,
    extract_web_search_query_and_timeframe,
    get_direct_greeting_response,
    is_web_search_continuation,
)
from backend.utils.guardrails import MAX_TOOL_CALLS_PER_TURN, redact_sensitive_output, sanitize_untrusted_context
from backend.utils.schemas import CalendarEventExtraction, EmailActionParams, RouterFallbackOutput, TaskExtraction
import backend.vector_store as vs_module
from backend.vector_store import format_docs, indexed_documents

logger = logging.getLogger("agentic_studio.graph")


class AgentState(TypedDict, total=False):
    question: str
    context: str
    answer: str
    source: str
    docs_metadata: list
    proposal: Optional[dict]
    model_name: Optional[str]
    thread_id: Optional[str]
    chat_history: Optional[str]
    user_id: Optional[str]
    doc_id: Optional[str]
    doc_ids: Optional[List[str]]
    images_meta: Optional[list]
    image_query: Optional[str]
    image_provider: Optional[str]
    requires_google_auth: Optional[bool]
    skip_llm: Optional[bool]
    prompt_mode: Optional[str]
    intent_name: Optional[str]
    sub_action: Optional[str]
    params: Optional[Dict[str, Any]]
    memories: Optional[str]


def _build_memories_text(user_id: Optional[str]) -> str:
    memories = get_relevant_memories_text(user_id=user_id)
    conn_info = get_connection_status(user_id)
    if conn_info.get("connected"):
        active_email = conn_info.get("email") or "User"
        google_ctx = (
            f"Active User Workspace: Connected to Google as {active_email} "
            "(Gmail and Google Calendar enabled and accessible via tools)."
        )
        memories = f"{memories}\n{google_ctx}" if memories else google_ctx
    return memories


def _fast_extract_calendar(text: str) -> tuple:
    """Fast 0ms regex extraction of calendar title and date/time."""
    t = text.lower()
    now = datetime.now()
    summary = None

    m_focus = re.search(
        r"(?:focusing\s+(?:in|on)|note\s+that|add\s+an?\s+note\s+(?:on|to)\s+my\s+calend[ae]r\s+that)\s+([^.,\n]+)",
        text,
        re.IGNORECASE,
    )
    if m_focus:
        summary = m_focus.group(1).strip()
    if not summary:
        m_title = re.search(r"(?:titled?|for|about|meeting\s+with)\s+([^.,\n]+)", text, re.IGNORECASE)
        if m_title:
            summary = m_title.group(1).strip()
    if not summary:
        summary = "Focus Session"

    summary = re.sub(r"^(?:today\s+|tomorrow\s+|i\s+am\s+)", "", summary, flags=re.IGNORECASE).strip()
    if summary:
        summary = summary[0].upper() + summary[1:]

    target_date = now.date()
    if "tomorrow" in t:
        target_date = (now + timedelta(days=1)).date()
    elif "day after tomorrow" in t:
        target_date = (now + timedelta(days=2)).date()

    m_time = re.search(r"\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", t)
    start_hour = min(now.hour + 1, 23)
    start_minute = 0
    if m_time:
        h = int(m_time.group(1))
        m = int(m_time.group(2)) if m_time.group(2) else 0
        meridiem = m_time.group(3)
        if meridiem == "pm" and h < 12:
            h += 12
        elif meridiem == "am" and h == 12:
            h = 0
        start_hour, start_minute = h, m

    start_dt = datetime.combine(target_date, datetime.min.time()).replace(hour=start_hour, minute=start_minute)
    end_dt = start_dt + timedelta(hours=1)
    return summary, start_dt, end_dt


def _maybe_llm_tool_fallback(state: AgentState) -> Optional[dict]:
    """
    Controlled LLM structured-output fallback ONLY when deterministic routing landed on
    GENERAL_KNOWLEDGE/UNKNOWN AND the query contains ambiguous workspace/tool hints.
    """
    import os
    if os.getenv("ENABLE_LLM_TOOL_FALLBACK", "true").lower() != "true":
        return None
    q = state["question"].strip()
    q_low = q.lower()
    ambiguous_hints = ("inbox", "gmail", "calendar", "schedule", "remind", "todo", "uploaded", "attachment")
    if not any(h in q_low for h in ambiguous_hints):
        return None
    try:
        llm = get_llm(state.get("model_name") or "gemini-2.5-flash")
        structured = llm.with_structured_output(RouterFallbackOutput)
        res: RouterFallbackOutput = structured.invoke(
            f"Classify the user request into one intent: {q}"
        )
        if res.intent == "document_rag":
            return retrieve_node(state)
        if res.intent == "gmail":
            return gmail_node(state)
        if res.intent == "calendar":
            return calendar_node(state)
        if res.intent == "task":
            return task_node(state)
        if res.intent == "memory":
            return memory_node(state)
        if res.intent == "web_search":
            return web_search_node(state)
    except Exception:
        return None
    return None


def conversation_node(state: AgentState) -> dict:
    question = state["question"]
    direct = get_direct_greeting_response(question)
    if direct:
        return {
            "answer": direct,
            "source": "Assistant",
            "context": "",
            "docs_metadata": [],
            "skip_llm": True,
        }
    fallback_out = _maybe_llm_tool_fallback(state)
    if fallback_out is not None:
        return fallback_out
    return {
        "source": "Assistant",
        "context": "",
        "docs_metadata": [],
        "prompt_mode": "conv",
        "skip_llm": False,
    }


def retrieve_node(state: AgentState) -> dict:
    question = state["question"]
    thread_id = state.get("thread_id") or ""
    chat_hist = state.get("chat_history") or ""
    user_id = state.get("user_id")
    doc_id = state.get("doc_id")
    doc_ids = state.get("doc_ids")

    last_q = get_last_user_query(thread_id) if thread_id else ""
    search_query = resolve_contextual_query(question, chat_history_str=chat_hist, last_query=last_q or "")

    # Scope document title filter strictly to the active user/guest
    if user_id is not None:
        available_doc_titles = [
            d.get("title", "") for d in indexed_documents
            if d.get("title") and d.get("user_id") == user_id
        ]
    else:
        available_doc_titles = [d.get("title", "") for d in indexed_documents if d.get("title")]

    extracted_doc = extract_document_filter(question, available_doc_titles) if available_doc_titles else None
    effective_doc_filter = doc_id or extracted_doc
    target_k = determine_retrieval_k(search_query)

    docs = hybrid_retriever.hybrid_search(
        query=search_query,
        k=target_k,
        dense_k=max(target_k * 2, 12),
        bm25_k=max(target_k * 2, 12),
        doc_filter=effective_doc_filter,
        doc_ids=doc_ids,
        user_id=user_id,
    )
    if not docs and last_q:
        docs = hybrid_retriever.hybrid_search(
            query=last_q,
            k=target_k,
            doc_filter=effective_doc_filter,
            doc_ids=doc_ids,
            user_id=user_id,
        )

    docs_meta = []
    for d in docs:
        m = d.metadata or {}
        docs_meta.append({
            "content": safe_str(d.page_content),
            "source": m.get("document_name") or m.get("source") or "Indexed Document",
            "doc_id": m.get("doc_id", "unknown"),
            "chunk_id": m.get("chunk_id", ""),
            "page_number": m.get("page_number", 1),
            "section_heading": m.get("section_heading", "General"),
            "source_location": m.get("source_location", f"Page {m.get('page_number', 1)}"),
        })

    raw_context = format_docs(docs)
    context = sanitize_untrusted_context(raw_context) if raw_context else "No matching passages were found in the uploaded documents for this query."

    if is_relational_or_multihop_query(question) or is_relational_or_multihop_query(search_query):
        okf_concepts = retrieve_okf_concepts(
            search_query,
            user_id=user_id or "default_user",
            max_concepts=2,
            max_depth=1,
        )
        if okf_concepts:
            okf_block = format_okf_context(okf_concepts)
            context = f"{context}\n\n{okf_block}" if context else okf_block
            for c in okf_concepts:
                first_src = c.get("sources", [{}])[0] if c.get("sources") else {}
                docs_meta.append({
                    "content": c["description"],
                    "source": f"OKF: {c['title']} (Graph Concept)",
                    "doc_id": f"okf-{c['slug']}",
                    "chunk_id": c["slug"],
                    "page_number": first_src.get("page_number", 1),
                    "section_heading": c["title"],
                    "source_location": f"OKF Concept ({c['status'].upper()})",
                })

    return {
        "context": context,
        "source": "Document Search",
        "docs_metadata": docs_meta,
        "prompt_mode": "gen",
        "skip_llm": False,
    }


def web_search_node(state: AgentState) -> dict:
    from backend.services.web_search_service import search_web_structured

    question = state["question"]
    thread_id = state.get("thread_id") or ""
    last_q = get_last_user_query(thread_id) if thread_id else ""
    search_query, timeframe = extract_web_search_query_and_timeframe(question)

    if is_web_search_continuation(question) and (not search_query or search_query.lower() in FORBIDDEN_SEARCH_TERMS):
        if last_q and last_q.lower() not in FORBIDDEN_SEARCH_TERMS:
            search_query = last_q

    if not search_query or search_query.lower() in FORBIDDEN_SEARCH_TERMS:
        return {
            "answer": "Could you please specify what topic you would like me to search the web for?",
            "source": "Web Search",
            "context": "",
            "docs_metadata": [],
            "skip_llm": True,
        }

    try:
        search_result = search_web_structured(search_query, max_results=5, timelimit=timeframe)
    except Exception as exc:
        logger.warning(f"[WEB_SEARCH] Provider exception: {exc}")
        search_result = {"status": "error", "results": [], "timeframe_label": None}
    if search_result.get("status") == "error" or not search_result.get("results"):
        tf_label = search_result.get("timeframe_label")
        tf_suffix = f" ({tf_label})" if tf_label else ""
        return {
            "answer": (
                f'I attempted to perform a live web search for **"{search_query}"**{tf_suffix}, '
                f"but the search provider returned no results or timed out. "
                f"Please try refining your query or check back shortly."
            ),
            "source": "Web Search",
            "context": "",
            "docs_metadata": [],
            "skip_llm": True,
        }

    results = search_result["results"]
    context = sanitize_untrusted_context(search_result["formatted_context"])
    docs_meta = [
        {
            "content": f"{r['title']}\n{r['snippet']}\nURL: {r['url']}",
            "source": r["url"] or r["title"],
            "doc_id": f"web-{i+1}",
        }
        for i, r in enumerate(results)
    ]
    return {
        "context": context,
        "source": "Web Search",
        "docs_metadata": docs_meta,
        "prompt_mode": "gen",
        "skip_llm": False,
    }


def image_search_node(state: AgentState) -> dict:
    from backend.services.image_search_service import search_web_images

    question = state["question"]
    params = state.get("params") or {}
    search_query = params.get("search_query")
    is_diagram = bool(params.get("is_diagram", False))
    needs_clarification = bool(params.get("needs_clarification", False))

    if not search_query or search_query.lower() in FORBIDDEN_SEARCH_TERMS or needs_clarification:
        return {
            "answer": "Could you please clarify who or what you would like to see an image of?",
            "source": "Image Search",
            "context": "",
            "docs_metadata": [],
            "images_meta": [],
            "skip_llm": True,
        }

    try:
        img_result = search_web_images(search_query, max_results=6, prefer_diagrams=is_diagram)
    except Exception as exc:
        logger.warning(f"[IMAGE_SEARCH] Provider exception: {exc}")
        img_result = {"images": [], "provider": "fallback"}
    images_list = img_result.get("images", [])
    has_substantive_prompt = (
        any(
            w in question.lower()
            for w in ["explain", "how does", "why is", "tell me about", "what is", "describe", "compare", "summary", "summarize"]
        )
        and len(question.split()) > 7
    )

    if has_substantive_prompt:
        return {
            "context": f"Retrieved {len(images_list)} visual references for '{search_query}'.",
            "source": "Image Search",
            "docs_metadata": [],
            "images_meta": images_list,
            "image_query": search_query,
            "image_provider": img_result.get("provider"),
            "prompt_mode": "gen",
            "skip_llm": False,
        }

    diag_label = "diagrams and visual references" if is_diagram else "images"
    if images_list:
        intro_text = (
            f"Here are the top {diag_label} retrieved for **{search_query}**:\n\n"
            "*Click on any image to open a high-resolution preview or visit the original source website.*"
        )
    else:
        intro_text = (
            f"I searched for images of **{search_query}**, but no visual results could be retrieved right now. "
            "You can try refining the keywords or conducting a broader web search."
        )
    return {
        "answer": intro_text,
        "source": "Image Search",
        "context": "",
        "docs_metadata": [],
        "images_meta": images_list,
        "image_query": search_query,
        "image_provider": img_result.get("provider"),
        "skip_llm": True,
    }


def gmail_node(state: AgentState) -> dict:
    question = state["question"]
    user_id = state.get("user_id")
    sub_action = state.get("sub_action")
    params = state.get("params") or {}
    if not sub_action:
        detected = detect_gmail_intent(question)
        sub_action = detected[0] if detected else "search_emails"
        params = detected[1] if detected else {}

    conn_status = get_connection_status(user_id)
    is_google_connected = conn_status.get("connected", False)

    if sub_action == "check_access":
        if is_google_connected:
            active_email = conn_status.get("email") or "your Google account"
            msg = (
                f"### ✦ Yes, Google Workspace is Connected\n\n"
                f"I have active access to your Gmail & Google Calendar via **{active_email}**.\n\n"
                "You can ask me to:\n"
                "- 📬 *\"Read my recent 5 emails\"*\n"
                "- 🔍 *\"Search emails for internship\"*\n"
                "- ✍️ *\"Draft a reply to my latest email\"*\n"
                "- 📅 *\"What is on my calendar today?\"*"
            )
            return {"answer": msg, "source": "Gmail", "docs_metadata": [], "skip_llm": True}
        return {
            "answer": (
                "### 🔒 Google Workspace is Not Connected Yet\n\n"
                "I do not currently have access to your Gmail inbox. "
                "Please connect your Google account below to enable reading, searching, and drafting emails:"
            ),
            "source": "Gmail",
            "docs_metadata": [],
            "requires_google_auth": True,
            "skip_llm": True,
        }

    if sub_action == "connect_gmail" or not is_google_connected:
        msg = (
            "### 🔒 Google Workspace is Not Connected\n\n"
            "I noticed you requested a Gmail operation, but your Google account is currently not connected "
            "(or your authentication token has expired).\n\n"
            "To search emails, read conversation threads, draft messages, or send updates, "
            "please connect your Google account below:"
        )
        return {
            "answer": msg,
            "source": "Gmail",
            "docs_metadata": [],
            "requires_google_auth": True,
            "skip_llm": True,
        }

    if sub_action == "send_email":
        try:
            email_params = EmailActionParams(
                to=params.get("to", ""),
                subject=params.get("subject", "Update"),
                body=(
                    f"Hi,\n\nI hope this email finds you well.\n"
                    f"I am writing regarding {str(params.get('subject', 'Update')).lower()}.\n\n"
                    f"Warm regards,\nPersonal AI Agent"
                ),
            )
        except Exception as val_err:
            return {
                "answer": f"Unable to prepare email proposal: {val_err}",
                "source": "Gmail",
                "docs_metadata": [],
                "skip_llm": True,
            }
        proposal = propose_action(
            action_type="send_email",
            summary=f"Send email to {email_params.to} with subject '{email_params.subject}'",
            payload={"to": email_params.to, "subject": email_params.subject, "body": email_params.body, "user_id": user_id},
        )
        preview_msg = (
            f'I have prepared the email for **{email_params.to}** with subject **"{email_params.subject}"**.\n\n'
            "Please review the proposed action card below and click **Approve & Execute** to send it via your connected Gmail, "
            "or **Cancel** if you'd like to adjust it."
        )
        return {
            "answer": preview_msg,
            "source": "Gmail",
            "docs_metadata": [],
            "proposal": proposal,
            "skip_llm": True,
        }

    if sub_action == "create_draft":
        to_addr = params.get("to", "team@example.com")
        res = create_email_draft(
            to=to_addr,
            subject="Draft Reply",
            body="Thank you for your message. I am following up on your request.",
            user_id=user_id,
        )
        if res.get("status") in ("not_connected", "token_expired", "error"):
            return {
                "answer": res.get("message") or "Unable to create Gmail draft.",
                "source": "Gmail",
                "docs_metadata": [],
                "requires_google_auth": res.get("status") in ("not_connected", "token_expired"),
                "skip_llm": True,
            }
        return {
            "answer": f"Draft email to **{to_addr}** has been created in your Gmail account.\n\n{res.get('message', '')}",
            "source": "Gmail",
            "docs_metadata": [],
            "skip_llm": True,
        }

    # Search or Read Emails
    query_str = params.get("query", "")
    max_res = params.get("max_results", 5)
    emails = search_emails(query=query_str, max_results=max_res, user_id=user_id)

    if emails and emails[0].get("status") == "not_connected":
        return {
            "answer": "### 🔒 Google Workspace is Not Connected\n\nPlease connect your Google account in Settings to access your Gmail.",
            "source": "Gmail",
            "docs_metadata": [],
            "requires_google_auth": True,
            "skip_llm": True,
        }

    if emails and emails[0].get("status") in ("token_expired", "error"):
        return {
            "answer": emails[0].get("message") or "Unable to retrieve emails from Gmail.",
            "source": "Gmail",
            "docs_metadata": [],
            "requires_google_auth": emails[0].get("status") == "token_expired",
            "skip_llm": True,
        }

    if not emails:
        return {
            "answer": "I checked your Gmail inbox, but found no matching emails" + (f" for **'{query_str}'**." if query_str else "."),
            "source": "Gmail",
            "docs_metadata": [],
            "skip_llm": True,
        }

    lines = []
    for idx, em in enumerate(emails, 1):
        body_content = em.get("snippet", "")
        if len(emails) <= 2 or any(k in question.lower() for k in ["full", "entire", "detail", "body", "read the email", "read that email"]):
            try:
                full_em = read_email(em.get("id"), user_id=user_id)
                if full_em and full_em.get("body"):
                    body_content = full_em.get("body")[:2500]
            except Exception:
                pass
        lines.append(
            f"### Email {idx}\n- **From:** {em.get('sender')}\n- **Subject:** {em.get('subject')}\n"
            f"- **Date:** {em.get('date')}\n- **Content:** {body_content}"
        )

    context = sanitize_untrusted_context("\n\n".join(lines))
    return {
        "context": context,
        "source": "Gmail",
        "docs_metadata": [{"content": context, "source": "Gmail", "doc_id": "gmail"}],
        "prompt_mode": "gen",
        "skip_llm": False,
    }


def calendar_node(state: AgentState) -> dict:
    question = state["question"]
    user_id = state.get("user_id")
    sub_action = state.get("sub_action")
    params = state.get("params") or {}
    if not sub_action:
        detected = detect_calendar_intent(question)
        sub_action = detected[0] if detected else "list_events"
        params = detected[1] if detected else {}

    conn_status = get_connection_status(user_id)
    if sub_action == "connect_calendar" or not conn_status.get("connected", False):
        return {
            "answer": (
                "### 🔒 Google Calendar is Not Connected\n\n"
                "I noticed you requested a Google Calendar operation, but your Google account is currently not connected "
                "(or your authentication token has expired).\n\n"
                "Please connect your Google account below to view events, check availability, or schedule meetings:"
            ),
            "source": "Google Calendar",
            "docs_metadata": [],
            "requires_google_auth": True,
            "skip_llm": True,
        }

    if sub_action == "create_event":
        instruction_text = params.get("prompt", question)
        summary, start_dt, end_dt = _fast_extract_calendar(instruction_text)
        cal_params = CalendarEventExtraction(
            summary=summary,
            start_time=start_dt.isoformat(),
            end_time=end_dt.isoformat(),
            description="",
        )
        avail = check_calendar_availability(cal_params.start_time, cal_params.end_time, user_id=user_id)
        conflict_note = ""
        if not avail.get("available", True) and avail.get("conflicts"):
            conflict_note = f"\n\n⚠️ *Conflict Warning:* Overlapping with '{avail['conflicts'][0].get('summary')}'."

        proposal = propose_action(
            action_type="create_calendar_event",
            summary=f"Schedule '{cal_params.summary}' on {start_dt.strftime('%A, %b %d at %I:%M %p')}",
            payload={
                "summary": cal_params.summary,
                "start_time": cal_params.start_time,
                "end_time": cal_params.end_time,
                "description": cal_params.description,
                "user_id": user_id,
            },
        )
        msg = (
            f"I have prepared the calendar event **{summary}** for **{start_dt.strftime('%A, %b %d from %I:%M %p')}** "
            f"to **{end_dt.strftime('%I:%M %p')}**.{conflict_note}\n\n"
            "Please review the action proposal card below and click **Approve & Execute** to save it to Google Calendar."
        )
        return {
            "answer": msg,
            "source": "Google Calendar",
            "docs_metadata": [],
            "proposal": proposal,
            "skip_llm": True,
        }

    if sub_action == "check_availability":
        slots = find_free_meeting_slots(duration_minutes=30, days_ahead=3, user_id=user_id)
        if slots and slots[0].get("status") in ("not_connected", "token_expired", "error"):
            return {
                "answer": slots[0].get("message") or "Unable to check Google Calendar availability.",
                "source": "Google Calendar",
                "docs_metadata": [],
                "requires_google_auth": slots[0].get("status") in ("not_connected", "token_expired"),
                "skip_llm": True,
            }
        lines = ["Available meeting slots in your calendar:"] + [f"- {s.get('start')} to {s.get('end')}" for s in slots]
        context = "\n".join(lines)
        return {
            "context": context,
            "source": "Google Calendar",
            "docs_metadata": [{"content": context, "source": "Google Calendar", "doc_id": "calendar"}],
            "prompt_mode": "gen",
            "skip_llm": False,
        }

    events = list_calendar_events(max_results=5, user_id=user_id)
    if events and events[0].get("status") in ("not_connected", "token_expired", "error"):
        return {
            "answer": events[0].get("message") or "Unable to fetch Google Calendar events.",
            "source": "Google Calendar",
            "docs_metadata": [],
            "requires_google_auth": events[0].get("status") in ("not_connected", "token_expired"),
            "skip_llm": True,
        }
    lines = [f"- **{ev.get('summary')}** | Start: {ev.get('start')} | End: {ev.get('end')}" for ev in events]
    context = "\n".join(lines) if lines else "No upcoming events found on your primary calendar."
    return {
        "context": context,
        "source": "Google Calendar",
        "docs_metadata": [{"content": context, "source": "Google Calendar", "doc_id": "calendar"}],
        "prompt_mode": "gen",
        "skip_llm": False,
    }


def task_node(state: AgentState) -> dict:
    question = state["question"]
    user_id = state.get("user_id")
    sub_action = state.get("sub_action")
    params = state.get("params") or {}
    if not sub_action:
        detected = detect_task_intent(question)
        sub_action = detected[0] if detected else "list_tasks"
        params = detected[1] if detected else {}

    if sub_action == "create_task":
        task_params = TaskExtraction(title=params.get("title", question)[:300])
        task = create_task(title=task_params.title, priority=task_params.priority, category=task_params.category, user_id=user_id)
        return {
            "answer": f"I've created a new task in your Task Manager:\n\n- **Task:** {task['title']}\n- **Priority:** {task['priority'].capitalize()}\n- **Status:** Pending",
            "source": "Tasks & Reminders",
            "docs_metadata": [],
            "skip_llm": True,
        }

    if sub_action == "complete_task":
        target = params.get("target", "")
        tasks = list_tasks(status="pending", user_id=user_id)
        matched = next((t for t in tasks if target.lower() in t["title"].lower()), None)
        if matched:
            complete_task(matched["id"], user_id=user_id)
            msg = f"Marked task **\"{matched['title']}\"** as completed! ✅"
        else:
            msg = f"I couldn't find an active pending task matching **'{target}'**."
        return {"answer": msg, "source": "Tasks & Reminders", "docs_metadata": [], "skip_llm": True}

    if sub_action == "list_overdue":
        overdue = get_overdue_tasks(user_id=user_id)
        if not overdue:
            msg = "You have **no overdue tasks**! All your deadlines are on track. 🎉"
        else:
            lines = ["Here are your **overdue tasks**:\n"] + [
                f"- 🔴 **{t['title']}** (Due: {t['due_date']}, Priority: {t['priority'].capitalize()})"
                for t in overdue
            ]
            msg = "\n".join(lines)
        return {"answer": msg, "source": "Tasks & Reminders", "docs_metadata": [], "skip_llm": True}

    tasks = list_tasks(user_id=user_id)
    if not tasks:
        msg = "You currently have no tasks in your Task Manager. Try saying *\"Create task to review notes tomorrow\"*."
    else:
        lines = ["Here are your current tasks:\n"]
        for t in tasks:
            icon = "✅" if t["status"] == "completed" else "⏳"
            due_str = f" *(Due: {t['due_date']})*" if t["due_date"] else ""
            lines.append(f"- {icon} **{t['title']}**{due_str} — {t['priority'].capitalize()}")
        msg = "\n".join(lines)
    return {"answer": msg, "source": "Tasks & Reminders", "docs_metadata": [], "skip_llm": True}


def memory_node(state: AgentState) -> dict:
    question = state["question"]
    user_id = state.get("user_id")
    sub_action = state.get("sub_action")
    params = state.get("params") or {}
    if not sub_action:
        detected = detect_memory_intent(question)
        sub_action = detected[0] if detected else "list_memories"
        params = detected[1] if detected else {}

    if sub_action == "add_memory":
        content = params.get("content", question)
        add_memory(content=content, user_id=user_id)
        return {
            "answer": f"Got it! I have saved that to your persistent memory:\n\n> *\"{content}\"*",
            "source": "Long-Term Memory",
            "docs_metadata": [],
            "skip_llm": True,
        }

    mems = list_memories(user_id=user_id)
    if not mems:
        msg = "You don't have any saved preferences or long-term memories yet. Try saying *\"Remember that I prefer concise bullet points\"*."
    else:
        lines = ["Here is what I remember about your preferences:\n"] + [
            f"- **[{m['category'].upper()}]** {m['content']}" for m in mems
        ]
        msg = "\n".join(lines)
    return {"answer": msg, "source": "Long-Term Memory", "docs_metadata": [], "skip_llm": True}


def orchestrate_node(state: AgentState) -> dict:
    question = state["question"]
    user_id = state.get("user_id")
    multi_type = state.get("sub_action")
    if not multi_type:
        detected = detect_multi_intent(question)
        multi_type = detected[0] if detected else "email_and_calendar"

    conn_status = get_connection_status(user_id)
    is_google_connected = conn_status.get("connected", False)

    if multi_type == "email_and_calendar":
        if not is_google_connected:
            return {
                "answer": (
                    "### 🔒 Google Workspace is Not Connected\n\n"
                    "This multi-step workflow requires access to your Gmail & Google Calendar. "
                    "Please connect your Google account below to continue:"
                ),
                "source": "Gmail & Calendar Orchestrator",
                "docs_metadata": [],
                "requires_google_auth": True,
                "skip_llm": True,
            }
        clean_q = re.sub(r"[^\w\s]", "", question)
        search_terms = " ".join(
            [w for w in clean_q.split() if w.lower() not in ["find", "the", "email", "from", "about", "project", "and", "schedule", "meeting", "tomorrow", "for", "at", "pm", "am"]][:3]
        ) or "project"
        emails = search_emails(query=search_terms, max_results=3, user_id=user_id)
        if emails and emails[0].get("status") not in ("not_connected", "token_expired", "error"):
            email_summary_ctx = "\n".join(
                [f"- From: {e.get('sender')} | Subject: {e.get('subject')}\n  Snippet: {e.get('snippet')}" for e in emails]
            )
        elif emails and emails[0].get("status") in ("token_expired", "error"):
            email_summary_ctx = emails[0].get("message") or "Unable to fetch emails from Gmail."
        else:
            email_summary_ctx = f"Email search for '{search_terms}' completed."

        now = datetime.now()
        tomorrow = now + timedelta(days=1)
        start_dt = tomorrow.replace(hour=14, minute=0, second=0, microsecond=0)
        end_dt = start_dt + timedelta(minutes=30)
        proposal = propose_action(
            action_type="create_calendar_event",
            summary=f"Project Follow-up Meeting on {start_dt.strftime('%A, %b %d at %I:%M %p')}",
            payload={
                "summary": "Project Follow-up Meeting",
                "start_time": start_dt.isoformat(),
                "end_time": end_dt.isoformat(),
                "description": f"Discussion based on recent email search for '{search_terms}'.",
                "user_id": user_id,
            },
        )
        context = f"Email Context:\n{email_summary_ctx}\n\nPrepared Calendar Proposal: {proposal['summary']}"
        return {
            "context": context,
            "source": "Gmail & Calendar Orchestrator",
            "docs_metadata": [{"content": email_summary_ctx, "source": "Gmail", "doc_id": "gmail-multi"}],
            "proposal": proposal,
            "prompt_mode": "gen",
            "skip_llm": False,
        }

    if multi_type == "morning_briefing":
        briefing_parts = []
        if is_google_connected:
            evs = list_calendar_events(max_results=5, user_id=user_id)
            if evs and evs[0].get("status") not in ("not_connected", "token_expired", "error"):
                briefing_parts.append("Upcoming Calendar Events:\n" + "\n".join([f"- {ev.get('summary')} ({ev.get('start')})" for ev in evs]))
        tasks = list_tasks(status="pending", user_id=user_id)
        if tasks:
            briefing_parts.append("Pending Tasks:\n" + "\n".join([f"- {t['title']} (Priority: {t['priority']})" for t in tasks]))
        else:
            briefing_parts.append("Pending Tasks: No pending tasks.")
        context = "\n\n".join(briefing_parts)
        return {
            "context": context,
            "source": "Executive Briefing",
            "docs_metadata": [{"content": context, "source": "Calendar & Tasks", "doc_id": "briefing"}],
            "prompt_mode": "gen",
            "skip_llm": False,
        }

    # email_and_task
    emails = search_emails(query="feedback", max_results=2, user_id=user_id) if is_google_connected else []
    summary_snippet = (
        emails[0].get("snippet", "Client requested feedback review")
        if emails and emails[0].get("status") not in ("not_connected", "token_expired", "error")
        else "Review client feedback and follow up"
    )
    task = create_task(title=f"Follow up: {summary_snippet[:60]}", priority="high", category="email", user_id=user_id)
    context = f"Found relevant email context and created Task ID {task['id']}: '{task['title']}'."
    return {
        "context": context,
        "source": "Gmail & Task Orchestrator",
        "docs_metadata": [{"content": context, "source": "Task Manager", "doc_id": "task-created"}],
        "prompt_mode": "gen",
        "skip_llm": False,
    }


def generate_node(state: AgentState) -> dict:
    if state.get("skip_llm") or state.get("answer"):
        return {}
    model_name = state.get("model_name") or "gemini-2.5-flash"
    chat_hist = state.get("chat_history") or "No prior conversational context."
    memories = state.get("memories") or _build_memories_text(state.get("user_id"))
    prompt_mode = state.get("prompt_mode") or ("conv" if not state.get("context") else "gen")

    def _invoke(llm_inst):
        if prompt_mode == "conv":
            return (conv_prompt | llm_inst | StrOutputParser()).invoke({
                "memories": memories,
                "chat_history": chat_hist,
                "question": state["question"],
            })
        return (gen_prompt | llm_inst | StrOutputParser()).invoke({
            "memories": memories,
            "chat_history": chat_hist,
            "context": state.get("context", ""),
            "question": state["question"],
        })

    try:
        answer = _invoke(get_llm(model_name))
    except Exception:
        answer = _invoke(get_llm("gemini-2.5-flash"))
    return {"answer": redact_sensitive_output(answer)}


def route_start(state: AgentState) -> str:
    intent_name = state.get("intent_name")
    if not intent_name:
        question = state["question"].strip()
        doc_count = len(vs_module.vector_store.index_to_docstore_id) if vs_module.vector_store else 0
        decision = classify_query(question, doc_count=doc_count, has_history=bool(state.get("chat_history")))
        intent_name = decision.intent.value

    mapping = {
        QueryIntent.CONVERSATIONAL.value: "conversation",
        QueryIntent.MULTI_STEP.value: "orchestrate",
        QueryIntent.GMAIL.value: "gmail",
        QueryIntent.CALENDAR.value: "calendar",
        QueryIntent.TASK.value: "tasks",
        QueryIntent.MEMORY.value: "memory",
        QueryIntent.WEB_SEARCH.value: "web_search",
        QueryIntent.IMAGE_SEARCH.value: "image_search",
        QueryIntent.DOCUMENT_RAG.value: "retrieve",
    }
    return mapping.get(intent_name, "generate")


def route_after_node(state: AgentState) -> str:
    if state.get("skip_llm") or state.get("answer"):
        return END
    return "generate"


_ROUTE_MAP = {
    "conversation": "conversation",
    "orchestrate": "orchestrate",
    "retrieve": "retrieve",
    "web_search": "web_search",
    "image_search": "image_search",
    "gmail": "gmail",
    "calendar": "calendar",
    "tasks": "tasks",
    "memory": "memory",
    "generate": "generate",
}


def _build_prep_workflow() -> StateGraph:
    wf = StateGraph(AgentState)
    wf.add_node("conversation", conversation_node)
    wf.add_node("orchestrate", orchestrate_node)
    wf.add_node("retrieve", retrieve_node)
    wf.add_node("web_search", web_search_node)
    wf.add_node("image_search", image_search_node)
    wf.add_node("gmail", gmail_node)
    wf.add_node("calendar", calendar_node)
    wf.add_node("tasks", task_node)
    wf.add_node("memory", memory_node)
    wf.add_node("generate", lambda s: {"prompt_mode": "conv", "skip_llm": False})

    wf.add_conditional_edges(START, route_start, _ROUTE_MAP)
    for node_name in _ROUTE_MAP.values():
        wf.add_edge(node_name, END)
    return wf


def _build_full_workflow() -> StateGraph:
    wf = StateGraph(AgentState)
    wf.add_node("conversation", conversation_node)
    wf.add_node("orchestrate", orchestrate_node)
    wf.add_node("retrieve", retrieve_node)
    wf.add_node("web_search", web_search_node)
    wf.add_node("image_search", image_search_node)
    wf.add_node("gmail", gmail_node)
    wf.add_node("calendar", calendar_node)
    wf.add_node("tasks", task_node)
    wf.add_node("memory", memory_node)
    wf.add_node("generate", generate_node)

    wf.add_conditional_edges(START, route_start, _ROUTE_MAP)
    for node_name in _ROUTE_MAP.values():
        if node_name == "generate":
            continue
        wf.add_conditional_edges(node_name, route_after_node, {"generate": "generate", END: END})
    wf.add_edge("generate", END)
    return wf


prep_app = _build_prep_workflow().compile()
rag_app = _build_full_workflow().compile()
