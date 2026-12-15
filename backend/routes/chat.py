from typing import Optional
from fastapi import APIRouter, HTTPException, Request, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from backend.config import AVAILABLE_MODELS
from backend.utils.retry import format_friendly_error
from backend.utils.auth import resolve_actor_id
from backend.utils.guardrails import enforce_rate_limits, validate_user_input
from backend.graph import rag_app
from backend.memory import get_thread_context_str, record_thread_turn
from backend.services.chat_service import stream_chat_events

router = APIRouter(prefix="/api", tags=["chat"])

class QueryRequest(BaseModel):
    message: str
    model: Optional[str] = "gemini-2.5-flash"
    thread_id: Optional[str] = None
    doc_id: Optional[str] = None
    doc_ids: Optional[list[str]] = None
    message_id: Optional[str] = None
    assistant_message_id: Optional[str] = None


@router.get("/images/search")
async def search_images_endpoint(
    q: str = Query(..., min_length=1, description="Image search query"),
    limit: int = Query(6, ge=1, le=20, description="Maximum images to return"),
    diagrams: bool = Query(False, description="Prefer technical/scientific diagrams")
):
    """Direct web image search endpoint with primary and fallback providers."""
    from backend.services.image_search_service import search_web_images_async
    return await search_web_images_async(q, max_results=limit, prefer_diagrams=diagrams)

@router.get("/models")
def get_available_models():
    """Returns available Google Gemini models."""
    return {"models": AVAILABLE_MODELS}

@router.post("/chat")
def chat_sync(req: QueryRequest, request: Request):
    """Synchronous LangGraph RAG execution."""
    question = validate_user_input(req.message)
    actor_id = resolve_actor_id(request)
    enforce_rate_limits(request, actor_id)
    chat_hist = get_thread_context_str(req.thread_id)
    initial_state = {
        "question": question,
        "context": "",
        "answer": "",
        "source": "",
        "docs_metadata": [],
        "model_name": req.model,
        "thread_id": req.thread_id,
        "chat_history": chat_hist,
        "user_id": actor_id,
        "doc_id": req.doc_id,
        "doc_ids": req.doc_ids,
    }

    try:
        final_state = rag_app.invoke(initial_state)
        answer = final_state.get("answer", "")
        source = final_state.get("source", "Unknown")
        docs_meta = final_state.get("docs_metadata", [])

        if req.thread_id:
            record_thread_turn(req.thread_id, "user", question)
            record_thread_turn(req.thread_id, "assistant", answer)

        return {
            "answer": answer,
            "source": source,
            "retrieved_docs": docs_meta,
            "model_used": req.model
        }
    except Exception as e:
        msg = format_friendly_error(e)
        return {
            "answer": msg,
            "source": "System Notification",
            "retrieved_docs": []
        }

@router.post("/chat/stream")
async def chat_streaming(req: QueryRequest, request: Request):
    """Streaming LangGraph RAG execution with Server-Sent Events (SSE)."""
    question = validate_user_input(req.message)
    model_name = req.model or "gemini-2.5-flash"
    actor_id = resolve_actor_id(request)
    enforce_rate_limits(request, actor_id)

    return StreamingResponse(
        stream_chat_events(
            question, 
            model_name, 
            req.thread_id or "", 
            user_id=actor_id,
            doc_id=req.doc_id,
            doc_ids=req.doc_ids,
            message_id=req.message_id,
            assistant_message_id=req.assistant_message_id
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive"
        }
    )

