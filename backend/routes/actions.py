from fastapi import APIRouter, HTTPException, Request
from backend.services.approval_service import execute_approved_action, reject_action
from backend.services.database import get_pending_action
from backend.utils.auth import resolve_actor_id

router = APIRouter(prefix="/api/actions", tags=["Human Approvals"])


def _verify_action_owner(action: dict, request: Request) -> None:
    actor_id = resolve_actor_id(request)
    action_user_id = action.get("payload", {}).get("user_id")
    if action_user_id and action_user_id != actor_id:
        raise HTTPException(status_code=403, detail="Access denied: action belongs to another user")


@router.get("/{action_id}")
def get_action_details(action_id: str, request: Request):
    """Retrieves status and details of a proposed action."""
    action = get_pending_action(action_id)
    if not action:
        raise HTTPException(status_code=404, detail="Action not found")
    _verify_action_owner(action, request)
    return action


@router.post("/{action_id}/approve")
def approve_action(action_id: str, request: Request):
    """Executes a proposed action upon explicit user confirmation."""
    action = get_pending_action(action_id)
    if not action:
        raise HTTPException(status_code=404, detail="Action not found")
    _verify_action_owner(action, request)

    result = execute_approved_action(action_id)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "Execution failed"))
    return result


@router.post("/{action_id}/reject")
def cancel_action(action_id: str, request: Request):
    """Cancels a proposed action."""
    action = get_pending_action(action_id)
    if not action:
        raise HTTPException(status_code=404, detail="Action not found")
    _verify_action_owner(action, request)

    result = reject_action(action_id)
    return result
