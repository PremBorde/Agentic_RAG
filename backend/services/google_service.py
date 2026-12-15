import re
import os
import json
import base64
import email
from email.mime.text import MIMEText
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from backend.utils.retry import execute_with_backoff, format_friendly_error
from backend.services.database import get_user_by_id, create_or_update_user, get_db_connection
from backend.utils.crypto import encrypt_token, decrypt_token

SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar.events"
]

DATA_DIR = os.environ.get("DATA_DIR", os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data"))
TOKEN_FILE = os.path.join(DATA_DIR, "google_tokens.json")

def get_client_config() -> Optional[Dict[str, Any]]:
    """Loads client credentials from environment variables or client_secret.json."""
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET")
    redirect_uri = os.getenv("GOOGLE_REDIRECT_URI", "http://localhost:8000/api/auth/google/callback")
    
    is_placeholder = (
        not client_id 
        or not client_secret 
        or "your_client_id_here" in str(client_id) 
        or "your_client_secret_here" in str(client_secret)
    )
    if not is_placeholder:
        return {
            "web": {
                "client_id": client_id,
                "client_secret": client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": [redirect_uri]
            }
        }
    
    # Check for client_secret.json in data or root directory
    secret_path = os.path.join(DATA_DIR, "client_secret.json")
    if not os.path.exists(secret_path):
        secret_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "client_secret.json")
    
    if os.path.exists(secret_path):
        with open(secret_path, "r", encoding="utf-8") as f:
            return json.load(f)
            
    return None

def get_oauth_url(redirect_uri: Optional[str] = None) -> Dict[str, str]:
    """Generates the OAuth 2.0 authorization URL."""
    config = get_client_config()
    if not config:
        return {
            "error": "Google OAuth is not configured. Please set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env."
        }
    
    r_uri = redirect_uri or os.getenv("GOOGLE_REDIRECT_URI", "http://localhost:8000/api/auth/google/callback")
    flow = Flow.from_client_config(
        config,
        scopes=SCOPES,
        redirect_uri=r_uri,
        autogenerate_code_verifier=False
    )
    auth_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent"
    )
    return {"url": auth_url, "state": state, "code_verifier": getattr(flow, "code_verifier", None)}

def handle_oauth_callback(code: str, redirect_uri: Optional[str] = None, code_verifier: Optional[str] = None) -> Dict[str, Any]:
    """Exchanges auth code for encrypted per-user credentials in SQLite."""
    res = exchange_code_for_user(code, redirect_uri=redirect_uri, code_verifier=code_verifier)
    if res.get("success"):
        return {"success": True, "email": res.get("email")}
    return {"success": False, "error": res.get("error", "OAuth exchange failed")}

def exchange_code_for_user(code: str, redirect_uri: Optional[str] = None, code_verifier: Optional[str] = None) -> Dict[str, Any]:
    """Exchanges OAuth authorization code, extracts user profile, encrypts tokens, and stores user in DB."""
    config = get_client_config()
    if not config:
        return {"success": False, "error": "Google OAuth configuration missing."}
    
    r_uri = redirect_uri or os.getenv("GOOGLE_REDIRECT_URI", "http://localhost:8000/api/auth/google/callback")
    try:
        flow = Flow.from_client_config(
            config,
            scopes=SCOPES,
            redirect_uri=r_uri
        )
        if code_verifier:
            flow.code_verifier = code_verifier
        flow.fetch_token(code=code, code_verifier=code_verifier)
        creds = flow.credentials

        # Verify Gmail read scope was actually granted (granular consent can omit it)
        raw_scopes = getattr(creds, "scopes", None)
        scopes_list = raw_scopes.split() if isinstance(raw_scopes, str) else (raw_scopes or [])
        granted_scopes = set(scopes_list)
        if granted_scopes and "https://www.googleapis.com/auth/gmail.readonly" not in granted_scopes:
            return {
                "success": False,
                "error": "Gmail read permission was not granted. Please disconnect, sign in again, and check all Gmail & Calendar permission boxes."
            }
        
        # Get user email
        oauth2_service = build("oauth2", "v2", credentials=creds)
        user_info = execute_with_backoff(oauth2_service.userinfo().get())
        email_addr = user_info.get("email")
        if not email_addr:
            return {"success": False, "error": "Unable to retrieve Google email address."}
            
        # Encrypt tokens with Fernet before DB persistence
        enc_access = encrypt_token(creds.token)
        enc_refresh = encrypt_token(creds.refresh_token) if creds.refresh_token else None
        expires_at = creds.expiry.isoformat() if creds.expiry else None
        
        user = create_or_update_user(
            email=email_addr,
            google_access_token=enc_access,
            google_refresh_token=enc_refresh,
            token_expires_at=expires_at
        )
        
        return {
            "success": True,
            "user_id": user["id"],
            "email": user["email"],
            "expires_at": expires_at
        }
    except Exception as e:
        print(f"[OAuth Exchange Error]: {e}")
        return {"success": False, "error": str(e)}

def get_user_credentials(user_id: Optional[str] = None) -> Optional[Credentials]:
    """Retrieves and auto-refreshes decrypted Google credentials for a specific user."""
    if not user_id:
        return None
        
    user = get_user_by_id(user_id)
    if not user:
        return None
        
    enc_access = user.get("google_access_token")
    enc_refresh = user.get("google_refresh_token")
    
    access_token = decrypt_token(enc_access) if enc_access else None
    refresh_token = decrypt_token(enc_refresh) if enc_refresh else None
    
    if not access_token and not refresh_token:
        return None
        
    cfg = get_client_config()
    client_info = cfg.get("web", {}) if cfg else {}
    client_id = client_info.get("client_id")
    client_secret = client_info.get("client_secret")
    
    creds = Credentials(
        token=access_token,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=SCOPES
    )
    
    # Auto-refresh if expired
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            # Save refreshed token encrypted
            create_or_update_user(
                email=user["email"],
                google_access_token=encrypt_token(creds.token),
                google_refresh_token=encrypt_token(creds.refresh_token),
                token_expires_at=creds.expiry.isoformat() if creds.expiry else None
            )
        except Exception as e:
            print(f"[OAuth Token Refresh Error for user {user.get('email')}]: {e}")
            try:
                conn = get_db_connection()
                conn.execute("UPDATE users SET google_access_token = NULL WHERE email = ?", (user["email"],))
                conn.commit()
                conn.close()
            except Exception:
                pass
            return None
            
    return creds

def get_gmail_service(user_id: Optional[str] = None):
    """Initializes a per-user Gmail service object."""
    creds = get_user_credentials(user_id)
    if not creds:
        return None
    return build("gmail", "v1", credentials=creds)

def get_calendar_service(user_id: Optional[str] = None):
    """Initializes a per-user Google Calendar service object."""
    creds = get_user_credentials(user_id)
    if not creds:
        return None
    return build("calendar", "v3", credentials=creds)

def get_google_credentials() -> Optional[Credentials]:
    """Loads and auto-refreshes Google credentials."""
    if not os.path.exists(TOKEN_FILE):
        return None
        
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            token_data = json.load(f)
            
        creds = Credentials(
            token=token_data.get("token"),
            refresh_token=token_data.get("refresh_token"),
            token_uri=token_data.get("token_uri"),
            client_id=token_data.get("client_id"),
            client_secret=token_data.get("client_secret"),
            scopes=token_data.get("scopes")
        )
        
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                # Save refreshed token
                token_data["token"] = creds.token
                token_data["expiry"] = creds.expiry.isoformat() if creds.expiry else None
                with open(TOKEN_FILE, "w", encoding="utf-8") as f:
                    json.dump(token_data, f, indent=2)
            except Exception as refresh_err:
                print(f"  [Google Token Refresh Failed]: {refresh_err}. Cleaning stale token to prompt re-auth.")
                try:
                    os.remove(TOKEN_FILE)
                except Exception:
                    pass
                return None
                
        return creds
    except Exception as e:
        print(f"  [Google Credentials error]: {e}")
        return None

def get_connection_status(user_id: Optional[str] = None) -> Dict[str, Any]:
    """Returns the Google connection state, user email, and token expiration for the current user."""
    # Fast local path: inspect database directly (0.05ms) without slow external HTTP requests
    if user_id:
        user = get_user_by_id(user_id)
        if user and user.get("google_access_token"):
            return {
                "connected": True,
                "email": user.get("email", "Connected"),
                "expires_at": user.get("token_expires_at")
            }
        return {"connected": False, "email": None, "expires_at": None}
    
    # If no active session, never report connected
    return {"connected": False, "email": None, "expires_at": None}

def disconnect_google(user_id: Optional[str] = None) -> bool:
    """Disconnects Google account and clears local/DB tokens."""
    try:
        conn = get_db_connection()
        if user_id:
            conn.execute("UPDATE users SET google_access_token = NULL, google_refresh_token = NULL WHERE id = ?", (user_id,))
        else:
            conn.execute("UPDATE users SET google_access_token = NULL, google_refresh_token = NULL")
        conn.commit()
        conn.close()
    except Exception:
        pass
    if os.path.exists(TOKEN_FILE):
        try:
            os.remove(TOKEN_FILE)
        except Exception:
            pass
    return True

# ─────────────────────────────────────────────────────────────────────────────
# GMAIL TOOLS
# ─────────────────────────────────────────────────────────────────────────────

def _not_connected_response(user_id: Optional[str] = None) -> Dict[str, Any]:
    """Distinguishes an expired/revoked Google session from a never-connected account."""
    if user_id:
        user = get_user_by_id(user_id)
        if user and user.get("google_refresh_token") and not user.get("google_access_token"):
            return {
                "status": "token_expired",
                "message": (
                    "🔒 **Google Session Expired**\n\n"
                    "Your Google Workspace authorization expired or was revoked. "
                    "Please reconnect your Google account using **Connect Google** above."
                )
            }
    return {
        "status": "not_connected",
        "message": "Google account not connected. Please click Sign in with Google to search emails."
    }

def _extract_email_body(payload: Dict[str, Any]) -> str:
    """Recursively extracts text/plain (or stripped text/html fallback) from a Gmail MIME payload."""
    if not payload:
        return ""
    mime_type = payload.get("mimeType", "")
    body_data = payload.get("body", {}).get("data", "")

    if mime_type == "text/plain" and body_data:
        return base64.urlsafe_b64decode(body_data).decode("utf-8", errors="ignore")

    html_fallback = ""
    for part in payload.get("parts") or []:
        part_mime = part.get("mimeType", "")
        if part_mime == "text/plain" or part_mime.startswith("multipart/"):
            text = _extract_email_body(part)
            if text:
                return text
        elif part_mime == "text/html" and not html_fallback:
            html_fallback = _extract_email_body(part)

    if mime_type == "text/html" and body_data:
        raw_html = base64.urlsafe_b64decode(body_data).decode("utf-8", errors="ignore")
        cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.DOTALL | re.IGNORECASE)
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cleaned)).strip()

    return html_fallback

def _parse_email_meta(msg_id: str, msg_data: Dict[str, Any]) -> Dict[str, Any]:
    headers = {h["name"]: h["value"] for h in msg_data.get("payload", {}).get("headers", [])}
    return {
        "id": msg_id,
        "thread_id": msg_data.get("threadId"),
        "sender": headers.get("From", "Unknown"),
        "subject": headers.get("Subject", "(No Subject)"),
        "date": headers.get("Date", ""),
        "snippet": msg_data.get("snippet", "")
    }


def search_emails(query: str = "", max_results: int = 5, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Searches emails using Gmail search syntax (e.g., 'is:unread', 'from:professor', 'internship')."""
    service = get_gmail_service(user_id)
    if not service:
        return [_not_connected_response(user_id)]
    
    try:
        results = execute_with_backoff(service.users().messages().list(userId="me", q=query, maxResults=max_results))
        messages = results.get("messages", [])
        if not messages:
            return []

        if hasattr(service, "new_batch_http_request"):
            emails_by_id: Dict[str, Dict[str, Any]] = {}
            batch_errors: List[Exception] = []

            def _on_msg(request_id, response, exception):
                if exception:
                    batch_errors.append(exception)
                    return
                if not response:
                    return
                emails_by_id[request_id] = _parse_email_meta(request_id, response)

            batch = service.new_batch_http_request(callback=_on_msg)
            for msg in messages:
                batch.add(
                    service.users().messages().get(
                        userId="me", id=msg["id"], format="metadata",
                        metadataHeaders=["From", "Subject", "Date"]
                    ),
                    request_id=msg["id"]
                )
            execute_with_backoff(batch)
            if not emails_by_id and batch_errors:
                return [{"status": "error", "message": format_friendly_error(batch_errors[0])}]
            return [emails_by_id[m["id"]] for m in messages if m["id"] in emails_by_id]

        emails = []
        for msg in messages:
            msg_data = execute_with_backoff(service.users().messages().get(userId="me", id=msg["id"], format="metadata",
                                                     metadataHeaders=["From", "Subject", "Date"]))
            emails.append(_parse_email_meta(msg["id"], msg_data))
        return emails
    except Exception as e:
        return [{"status": "error", "message": format_friendly_error(e)}]

def read_email(message_id: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    """Retrieves full email content including headers and cleaned body text."""
    service = get_gmail_service(user_id)
    if not service:
        return _not_connected_response(user_id)
    
    try:
        msg = execute_with_backoff(service.users().messages().get(userId="me", id=message_id, format="full"))
        
        headers = {h["name"]: h["value"] for h in msg.get("payload", {}).get("headers", [])}
        body_text = _extract_email_body(msg.get("payload", {})) or msg.get("snippet", "")
            
        return {
            "id": message_id,
            "thread_id": msg.get("threadId"),
            "sender": headers.get("From", ""),
            "to": headers.get("To", ""),
            "subject": headers.get("Subject", "(No Subject)"),
            "date": headers.get("Date", ""),
            "body": body_text[:4000] # Safe limit
        }
    except Exception as e:
        return {"status": "error", "message": format_friendly_error(e)}

def summarize_email_thread(thread_id: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    """Retrieves all messages in a thread for summarization."""
    service = get_gmail_service(user_id)
    if not service:
        return {"status": "not_connected", "message": "Google account not connected."}
        
    try:
        thread = execute_with_backoff(service.users().threads().get(userId="me", id=thread_id))
        messages = thread.get("messages", [])
        
        convo_snippets = []
        for msg in messages:
            headers = {h["name"]: h["value"] for h in msg.get("payload", {}).get("headers", [])}
            sender = headers.get("From", "Unknown")
            date = headers.get("Date", "")
            snippet = msg.get("snippet", "")
            convo_snippets.append(f"From: {sender} ({date})\nMessage: {snippet}")
            
        return {
            "thread_id": thread_id,
            "message_count": len(messages),
            "thread_content": "\n---\n".join(convo_snippets)
        }
    except Exception as e:
        return {"status": "error", "message": format_friendly_error(e)}

def create_email_draft(to: str, subject: str, body: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    """Creates a draft email in Gmail without sending it."""
    service = get_gmail_service(user_id)
    if not service:
        return {"status": "not_connected", "message": "Google account not connected."}
        
    try:
        message = MIMEText(body)
        message["to"] = to
        message["subject"] = subject
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode("utf-8")
        
        draft = execute_with_backoff(service.users().drafts().create(
            userId="me",
            body={"message": {"raw": raw}}
        ))
        
        return {
            "status": "success",
            "draft_id": draft.get("id"),
            "to": to,
            "subject": subject,
            "message": "Draft created successfully in Gmail."
        }
    except Exception as e:
        return {"status": "error", "message": format_friendly_error(e)}

def send_email_direct(to: str, subject: str, body: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    """Directly sends an email. IMPORTANT: Only invoke after explicit human approval."""
    service = get_gmail_service(user_id)
    if not service:
        return {"status": "not_connected", "message": "Google account not connected."}
        
    try:
        message = MIMEText(body)
        message["to"] = to
        message["subject"] = subject
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode("utf-8")
        
        sent = execute_with_backoff(service.users().messages().send(
            userId="me",
            body={"raw": raw}
        ))
        
        return {
            "status": "success",
            "message_id": sent.get("id"),
            "to": to,
            "subject": subject,
            "message": f"Email successfully sent to {to}."
        }
    except Exception as e:
        return {"status": "error", "message": format_friendly_error(e)}
        
        return {
            "status": "success",
            "message_id": sent.get("id"),
            "to": to,
            "subject": subject,
            "message": f"Email successfully sent to {to}."
        }
    except Exception as e:
        return {"status": "error", "message": format_friendly_error(e)}

# ─────────────────────────────────────────────────────────────────────────────
# GOOGLE CALENDAR TOOLS
# ─────────────────────────────────────────────────────────────────────────────

def list_calendar_events(time_min: Optional[str] = None, time_max: Optional[str] = None, max_results: int = 10, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieves upcoming Google Calendar events."""
    service = get_calendar_service(user_id)
    if not service:
        return [{
            "status": "not_connected",
            "message": "Google account not connected. Please connect your Google account in Settings."
        }]
        
    try:
        now_iso = datetime.utcnow().isoformat() + "Z"
        t_min = time_min or now_iso
        
        events_result = execute_with_backoff(service.events().list(
            calendarId="primary",
            timeMin=t_min,
            timeMax=time_max,
            maxResults=max_results,
            singleEvents=True,
            orderBy="startTime"
        ))
        
        items = events_result.get("items", [])
        events = []
        for it in items:
            start = it.get("start", {}).get("dateTime", it.get("start", {}).get("date"))
            end = it.get("end", {}).get("dateTime", it.get("end", {}).get("date"))
            attendees = [a.get("email") for a in it.get("attendees", []) if a.get("email")]
            events.append({
                "id": it.get("id"),
                "summary": it.get("summary", "(No Title)"),
                "description": it.get("description", ""),
                "start": start,
                "end": end,
                "attendees": attendees,
                "location": it.get("location", "")
            })
        return events
    except Exception as e:
        return [{"status": "error", "message": format_friendly_error(e)}]

def check_calendar_availability(start_iso: str, end_iso: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    """Checks if there is a conflict in the primary calendar between start and end times."""
    service = get_calendar_service(user_id)
    if not service:
        return {"status": "not_connected", "message": "Google account not connected."}
        
    try:
        body = {
            "timeMin": start_iso,
            "timeMax": end_iso,
            "items": [{"id": "primary"}]
        }
        res = execute_with_backoff(service.freebusy().query(body=body))
        busy_slots = res.get("calendars", {}).get("primary", {}).get("busy", [])
        is_free = len(busy_slots) == 0
        return {
            "available": is_free,
            "busy_count": len(busy_slots),
            "busy_slots": busy_slots
        }
    except Exception as e:
        return {"status": "error", "message": format_friendly_error(e)}

def find_free_meeting_slots(duration_minutes: int = 30, days_ahead: int = 3, user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Scans business hours (9 AM - 5 PM) over the next N days to find available meeting slots."""
    service = get_calendar_service(user_id)
    if not service:
        return [{"status": "not_connected", "message": "Google account not connected."}]
        
    now = datetime.now()
    available_slots = []
    
    try:
        # Check upcoming 3 days
        for day_offset in range(days_ahead):
            check_date = now.date() + timedelta(days=day_offset)
            # Skip weekends if needed, or scan 9 AM to 5 PM
            for hour in range(9, 17):
                slot_start = datetime(check_date.year, check_date.month, check_date.day, hour, 0)
                if slot_start < now:
                    continue
                slot_end = slot_start + timedelta(minutes=duration_minutes)
                
                # Check slot
                avail = check_calendar_availability(
                    slot_start.isoformat() + "Z",
                    slot_end.isoformat() + "Z",
                    user_id=user_id
                )
                if avail.get("available", False):
                    available_slots.append({
                        "start": slot_start.strftime("%Y-%m-%d %I:%M %p"),
                        "end": slot_end.strftime("%I:%M %p"),
                        "start_iso": slot_start.isoformat() + "Z",
                        "end_iso": slot_end.isoformat() + "Z"
                    })
                    if len(available_slots) >= 5:
                        return available_slots
        return available_slots
    except Exception as e:
        return [{"status": "error", "message": str(e)}]

def _format_calendar_time(dt_str: str) -> Dict[str, str]:
    """Ensures calendar start/end times conform to Google Calendar API requirements (RFC3339 or Date)."""
    clean_str = dt_str.strip()
    if re.match(r'^\d{4}-\d{2}-\d{2}$', clean_str):
        return {"date": clean_str}
    try:
        dt = datetime.fromisoformat(clean_str)
        if dt.tzinfo is None:
            local_tz = datetime.now().astimezone().tzinfo
            dt = dt.replace(tzinfo=local_tz)
        return {"dateTime": dt.isoformat()}
    except Exception:
        if "+" in clean_str or clean_str.endswith("Z"):
            return {"dateTime": clean_str}
        local_offset = datetime.now().astimezone().strftime("%z")
        if local_offset and len(local_offset) == 5:
            formatted_offset = local_offset[:3] + ":" + local_offset[3:]
            return {"dateTime": f"{clean_str}{formatted_offset}"}
        return {"dateTime": f"{clean_str}Z"}

def create_calendar_event_direct(
    summary: str,
    start_time: str,
    end_time: str,
    description: str = "",
    attendees: Optional[List[str]] = None,
    user_id: Optional[str] = None
) -> Dict[str, Any]:
    """Directly creates a calendar event. IMPORTANT: Only invoke after explicit human approval."""
    service = get_calendar_service(user_id)
    if not service:
        return {"status": "not_connected", "message": "Google account not connected."}
        
    try:
        event_body: Dict[str, Any] = {
            "summary": summary,
            "description": description,
            "start": _format_calendar_time(start_time),
            "end": _format_calendar_time(end_time)
        }
        if attendees:
            event_body["attendees"] = [{"email": a} for a in attendees]
            
        created = execute_with_backoff(service.events().insert(calendarId="primary", body=event_body))
        return {
            "status": "success",
            "event_id": created.get("id"),
            "summary": summary,
            "start": start_time,
            "end": end_time,
            "htmlLink": created.get("htmlLink"),
            "message": f"Event '{summary}' scheduled successfully."
        }
    except Exception as e:
        return {"status": "error", "message": format_friendly_error(e)}

def update_calendar_event_direct(
    event_id: str,
    summary: Optional[str] = None,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    user_id: Optional[str] = None
) -> Dict[str, Any]:
    """Updates an existing calendar event. Only invoke after explicit human approval."""
    service = get_calendar_service(user_id)
    if not service:
        return {"status": "not_connected", "message": "Google account not connected."}
        
    try:
        event = execute_with_backoff(service.events().get(calendarId="primary", eventId=event_id))
        if summary:
            event["summary"] = summary
        if start_time:
            event["start"] = {"dateTime": start_time}
        if end_time:
            event["end"] = {"dateTime": end_time}
            
        updated = execute_with_backoff(service.events().update(calendarId="primary", eventId=event_id, body=event))
        return {
            "status": "success",
            "event_id": event_id,
            "summary": updated.get("summary"),
            "message": "Calendar event updated successfully."
        }
    except Exception as e:
        return {"status": "error", "message": format_friendly_error(e)}

def delete_calendar_event_direct(event_id: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    """Deletes a calendar event. Only invoke after explicit human approval."""
    service = get_calendar_service(user_id)
    if not service:
        return {"status": "not_connected", "message": "Google account not connected."}
        
    try:
        execute_with_backoff(service.events().delete(calendarId="primary", eventId=event_id))
        return {
            "status": "success",
            "event_id": event_id,
            "message": "Calendar event deleted successfully."
        }
    except Exception as e:
        return {"status": "error", "message": format_friendly_error(e)}

