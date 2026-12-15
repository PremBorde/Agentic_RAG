from typing import Dict, Any, Optional
from backend.services.database import (
    claim_pending_action_for_execution,
    create_pending_action,
    get_pending_action,
    update_action_status,
)
from backend.services.google_service import (
    send_email_direct,
    create_calendar_event_direct,
    update_calendar_event_direct,
    delete_calendar_event_direct,
)
from backend.utils.guardrails import check_tool_execution_policy


def propose_action(action_type: str, summary: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Generates a validated action proposal requiring explicit user approval before execution."""
    allowed, reason = check_tool_execution_policy(action_type, payload)
    if not allowed:
        raise ValueError(f"Tool execution policy blocked proposal: {reason}")
    action_id = create_pending_action(action_type, summary, payload)
    return {
        "action_id": action_id,
        "action_type": action_type,
        "summary": summary,
        "payload": payload,
        "status": "pending",
    }


def execute_approved_action(action_id: str, actor_id: Optional[str] = None) -> Dict[str, Any]:
    """Atomically claims and executes a previously proposed action after user confirmation."""
    claimed, reason, action = claim_pending_action_for_execution(action_id, actor_id=actor_id)
    if not claimed or not action:
        return {"success": False, "error": reason}

    action_type = action["action_type"]
    payload = action["payload"]
    allowed, policy_reason = check_tool_execution_policy(action_type, payload)
    if not allowed:
        update_action_status(action_id, "failed", note=policy_reason, actor_id=actor_id)
        return {"success": False, "error": policy_reason}

    try:
        action_user_id = payload.get("user_id")
        if action_type == "send_email":
            result = send_email_direct(
                to=payload.get("to", ""),
                subject=payload.get("subject", ""),
                body=payload.get("body", ""),
                user_id=action_user_id,
            )
        elif action_type == "create_calendar_event":
            result = create_calendar_event_direct(
                summary=payload.get("summary", ""),
                start_time=payload.get("start_time", ""),
                end_time=payload.get("end_time", ""),
                description=payload.get("description", ""),
                attendees=payload.get("attendees"),
                user_id=action_user_id,
            )
        elif action_type == "update_calendar_event":
            result = update_calendar_event_direct(
                event_id=payload.get("event_id", ""),
                summary=payload.get("summary"),
                start_time=payload.get("start_time"),
                end_time=payload.get("end_time"),
            )
        elif action_type == "delete_calendar_event":
            result = delete_calendar_event_direct(event_id=payload.get("event_id", ""))
        else:
            update_action_status(action_id, "failed", note="Unknown action type", actor_id=actor_id)
            return {"success": False, "error": f"Unknown action type: {action_type}"}

        if result.get("status") == "success":
            update_action_status(action_id, "completed", note="Executed successfully", actor_id=actor_id)
            return {"success": True, "action_type": action_type, "result": result}

        err_note = result.get("message") or "External API execution failed"
        update_action_status(action_id, "failed", note=err_note, actor_id=actor_id)
        return {"success": False, "action_type": action_type, "error": err_note, "result": result}

    except Exception as e:
        update_action_status(action_id, "failed", note=str(e), actor_id=actor_id)
        return {"success": False, "error": str(e)}


def reject_action(action_id: str, actor_id: Optional[str] = None) -> Dict[str, Any]:
    """Rejects/cancels a pending proposed action."""
    action = get_pending_action(action_id)
    if not action:
        return {"success": False, "error": "Action not found."}
    if action["status"] != "pending":
        return {"success": False, "error": f"Cannot cancel action with status '{action['status']}'."}

    update_action_status(action_id, "cancelled", note="Cancelled by user", actor_id=actor_id)
    return {"success": True, "message": "Action cancelled by user."}
