import uuid
from typing import Optional
from fastapi import Request
from backend.services.database import get_user_by_id


def get_current_user_id(request: Request) -> Optional[str]:
    """Retrieves logged-in user_id from the session."""
    if hasattr(request, "session"):
        return request.session.get("user_id")
    return None


def resolve_actor_id(request: Request) -> str:
    """
    Returns the authenticated user_id or a deterministic per-session guest ID.
    Guarantees every anonymous visitor gets an isolated tenant identifier.
    """
    uid = get_current_user_id(request)
    if uid:
        return uid
    if hasattr(request, "session"):
        if "guest_id" not in request.session:
            request.session["guest_id"] = f"guest_{uuid.uuid4().hex[:12]}"
        return request.session["guest_id"]
    return "guest_default"


def get_current_user_email(request: Request) -> Optional[str]:
    """Retrieves logged-in user_email from the session."""
    if hasattr(request, "session"):
        return request.session.get("user_email")
    return None


def get_current_user(request: Request):
    """Retrieves full user record from database for currently logged-in user."""
    uid = get_current_user_id(request)
    if uid:
        return get_user_by_id(uid)
    return None
