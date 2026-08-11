"""
reactive_agent.py — Event-driven reactive monitoring layer
DM Clinical Research | Team Standup Dashboard

Runs as a background thread every 90 seconds. Checks five conditions,
de-duplicates via STATE_FILE, takes action when warranted, and persists
events to EVENTS_FILE.
"""

import json
import os
import re
import uuid
from datetime import datetime, timezone, timedelta

from standup_agent_1 import (
    load_notify_map,
    run_claude,
    send_dm,
    fetch_todays_chat_updates,
    fetch_ado_work_items,
)

# ── Storage ───────────────────────────────────────────────────────────────────
EVENTS_FILE = "agent_events.json"
STATE_FILE  = "reactive_state.json"

MAX_EVENTS  = 300
MAX_DAYS    = 30
MAX_SEEN_MSGS = 600

TEAM_MEMBERS = ["Hammad Sami", "Abdullah Ijaz", "Zain Ul Abdeen"]

KEYWORD_PATTERNS = [
    r"\bblocked?\b",
    r"\bcrash(?:ed|ing)?\b",
    r"can'?t\s+deploy",
    r"\burgent\b",
    r"\bbroken\b",
    r"\bfailed?\b",
    r"\bdown\b",
    r"\bhotfix\b",
]
_KEYWORD_RE = re.compile("|".join(KEYWORD_PATTERNS), re.IGNORECASE)


# ── Helpers ───────────────────────────────────────────────────────────────────
def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(ts: str) -> datetime:
    """Parse an ISO-8601 string (with or without trailing Z) into an aware UTC datetime."""
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    return datetime.fromisoformat(ts)


def _hours_since(ts: str) -> float:
    try:
        return (datetime.now(timezone.utc) - _parse_iso(ts)).total_seconds() / 3600
    except Exception:
        return 0.0


def _days_since(ts: str) -> float:
    return _hours_since(ts) / 24


def _load_json(path: str, default):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default


def _save_json(path: str, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


# ── Public event API ──────────────────────────────────────────────────────────
def load_events(max_days: int = 7) -> list:
    """Return events from EVENTS_FILE no older than max_days."""
    events = _load_json(EVENTS_FILE, [])
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_days)
    result = []
    for ev in events:
        try:
            if _parse_iso(ev.get("ts", "1970-01-01T00:00:00Z")) >= cutoff:
                result.append(ev)
        except Exception:
            result.append(ev)
    return result


def append_event(ev: dict):
    """Append ev to EVENTS_FILE; cap at MAX_EVENTS; drop entries older than MAX_DAYS."""
    events = _load_json(EVENTS_FILE, [])
    events.append(ev)

    # Drop old entries
    cutoff = datetime.now(timezone.utc) - timedelta(days=MAX_DAYS)
    events = [
        e for e in events
        if _parse_iso(e.get("ts", "1970-01-01T00:00:00Z")) >= cutoff
    ]

    # Cap size
    if len(events) > MAX_EVENTS:
        events = events[-MAX_EVENTS:]

    _save_json(EVENTS_FILE, events)


def ack_event(event_id: str) -> bool:
    """Set acknowledged=True on the matching event. Returns True if found."""
    events = _load_json(EVENTS_FILE, [])
    found = False
    for ev in events:
        if ev.get("id") == event_id:
            ev["acknowledged"] = True
            found = True
    if found:
        _save_json(EVENTS_FILE, events)
    return found


# ── Individual checks ─────────────────────────────────────────────────────────
def _check_keyword_alerts(messages: list, state: dict) -> list:
    """Scan today's messages for alert keywords. One event per matching message."""
    seen_ids: list = state.setdefault("seen_msg_ids", [])
    new_events = []

    for msg in messages:
        msg_id = msg.get("sender_id", "") + "|" + msg.get("time", "") + "|" + msg.get("message", "")[:40]
        if msg_id in seen_ids:
            continue
        seen_ids.append(msg_id)

        text = msg.get("message", "")
        if _KEYWORD_RE.search(text):
            ev = {
                "id":           str(uuid.uuid4()),
                "ts":           _now_iso(),
                "type":         "keyword_alert",
                "severity":     "warning",
                "title":        f"Keyword alert from {msg.get('sender', 'Unknown')}",
                "detail":       text[:300],
                "action_taken": None,
                "acknowledged": False,
                "sender":       msg.get("sender", ""),
                "msg_id":       msg_id,
            }
            new_events.append(ev)

    # Cap seen list
    if len(seen_ids) > MAX_SEEN_MSGS:
        state["seen_msg_ids"] = seen_ids[-MAX_SEEN_MSGS:]
    else:
        state["seen_msg_ids"] = seen_ids

    return new_events


def _check_stale_tasks(ado_items: list, state: dict) -> list:
    """Alert on Active/In QA tasks stale >= 3 days."""
    alerted: dict = state.setdefault("stale_task_alerted", {})
    cooldown_hours = 24
    new_events = []

    for item in ado_items:
        if item.get("state") not in ("Active", "In QA"):
            continue
        try:
            stale_days = int(item.get("stale_days", 0))
        except (ValueError, TypeError):
            stale_days = 0
        if stale_days < 3:
            continue

        task_id = str(item.get("id", ""))
        last_alert = alerted.get(task_id)
        if last_alert and _hours_since(last_alert) < cooldown_hours:
            continue

        alerted[task_id] = _now_iso()
        ev = {
            "id":           str(uuid.uuid4()),
            "ts":           _now_iso(),
            "type":         "stale_task",
            "severity":     "warning",
            "title":        f"Stale task #{task_id} — {item.get('title', '')[:60]}",
            "detail":       (
                f"Task #{task_id} assigned to {item.get('assigned_to', 'Unassigned')} "
                f"has been in '{item.get('state')}' for {stale_days} days."
            ),
            "action_taken": None,
            "acknowledged": False,
            "task_id":      task_id,
            "assignee":     item.get("assigned_to", "Unassigned"),
            "days_stuck":   stale_days,
        }
        new_events.append(ev)

    return new_events


def _check_silent_members(messages: list, state: dict) -> list:
    """Alert when a tracked team member has not posted for > 2 days."""
    alerted: dict = state.setdefault("silent_member_alerted", {})
    cooldown_hours = 24
    new_events = []

    # Build last-seen map from messages
    last_seen: dict = {}
    for msg in messages:
        sender = msg.get("sender", "")
        ts     = msg.get("time", "")
        if sender and ts:
            if sender not in last_seen or ts > last_seen[sender]:
                last_seen[sender] = ts

    for member in TEAM_MEMBERS:
        ts = last_seen.get(member)
        if ts:
            days_silent = _days_since(ts)
        else:
            # No message ever recorded — treat as very silent
            days_silent = 999

        if days_silent <= 2:
            continue

        last_alert = alerted.get(member)
        if last_alert and _hours_since(last_alert) < cooldown_hours:
            continue

        alerted[member] = _now_iso()
        ev = {
            "id":           str(uuid.uuid4()),
            "ts":           _now_iso(),
            "type":         "silent_member",
            "severity":     "info",
            "title":        f"No update from {member}",
            "detail":       (
                f"{member} has not posted a standup message for "
                f"{int(days_silent)} day(s)."
            ),
            "action_taken": None,
            "acknowledged": False,
            "member":       member,
            "days_silent":  int(days_silent),
        }
        new_events.append(ev)

    return new_events


def _check_sprint_risk(ado_items: list, state: dict) -> list:
    """Alert when done-ratio < 60 %. 12h cooldown."""
    cooldown_hours = 12
    new_events = []

    if not ado_items:
        return new_events

    done_states = {"Resolved", "Closed", "Done"}
    total = len(ado_items)
    done  = sum(1 for i in ado_items if i.get("state") in done_states)
    pct   = done / total

    if pct >= 0.60:
        return new_events

    last_alert = state.get("sprint_risk_alerted")
    if last_alert and _hours_since(last_alert) < cooldown_hours:
        return new_events

    state["sprint_risk_alerted"] = _now_iso()
    ev = {
        "id":           str(uuid.uuid4()),
        "ts":           _now_iso(),
        "type":         "sprint_risk",
        "severity":     "critical",
        "title":        f"Sprint at risk — only {pct:.0%} complete",
        "detail":       (
            f"{done}/{total} items done ({pct:.0%}). "
            "Sprint completion is below the 60 % threshold."
        ),
        "action_taken": None,
        "acknowledged": False,
        "pct_done":     round(pct, 4),
    }
    new_events.append(ev)
    return new_events


def _check_stale_prs(pr_cache: dict, state: dict) -> list:
    """Flag PRs that are not approved and were reviewed > 48 h ago."""
    if not pr_cache:
        return []

    alerted: dict = state.setdefault("stale_pr_alerted", {})
    cooldown_hours = 24
    new_events = []

    reviewed = pr_cache.get("reviewed", {})
    for pr_id, info in reviewed.items():
        result      = info.get("result", {})
        approved    = result.get("approved", False)
        reviewed_at = info.get("reviewed_at", "")
        author      = result.get("author", "Unknown")

        if approved or not reviewed_at:
            continue

        hours = _hours_since(reviewed_at)
        if hours < 48:
            continue

        last_alert = alerted.get(str(pr_id))
        if last_alert and _hours_since(last_alert) < cooldown_hours:
            continue

        alerted[str(pr_id)] = _now_iso()
        ev = {
            "id":           str(uuid.uuid4()),
            "ts":           _now_iso(),
            "type":         "pr_stale",
            "severity":     "warning",
            "title":        f"Stale PR #{pr_id} — awaiting approval",
            "detail":       (
                f"PR #{pr_id} by {author} has not been approved and "
                f"was last reviewed {hours:.1f} h ago."
            ),
            "action_taken": None,
            "acknowledged": False,
            "pr_id":        str(pr_id),
            "author":       author,
            "hours":        round(hours, 1),
        }
        new_events.append(ev)

    return new_events


# ── Action taking ─────────────────────────────────────────────────────────────
def _decide_action(event: dict, messages: list) -> str:
    """
    Ask Claude whether the keyword alert is a genuine blocker.
    Returns the DM text to send, or "NO_ACTION".
    """
    context_lines = []
    for msg in messages:
        if msg.get("sender") == event.get("sender"):
            context_lines.append(f'{msg["sender"]}: {msg["message"]}')
    context = "\n".join(context_lines[-5:]) or event.get("detail", "")

    prompt = (
        "You are an engineering manager assistant.\n\n"
        f"A standup monitoring system flagged this message:\n\n"
        f"\"\"\"\n{event.get('detail', '')}\n\"\"\"\n\n"
        f"Additional context from today's chat:\n{context}\n\n"
        "Is this a genuine blocker that requires immediate action?\n"
        "If yes: reply with a short friendly DM text (2-3 sentences) "
        "that a manager would send to offer help.\n"
        "If not actionable: reply with exactly the word NO_ACTION."
    )
    try:
        result = run_claude(prompt)
        text = (result.stdout or "").strip()
        return text if text else "NO_ACTION"
    except Exception as exc:
        print(f"  [reactive] _decide_action error: {exc}")
        return "NO_ACTION"


def _take_action(ev: dict, notify_map: dict, messages: list) -> str:
    """
    Determine and execute the action for a new event.
    Returns a human-readable description of what was done (or None).
    """
    ev_type  = ev.get("type")
    assignee = ev.get("assignee", "")
    member   = ev.get("member", "")

    # ── keyword_alert ─────────────────────────────────────────────────────────
    if ev_type == "keyword_alert":
        sender   = ev.get("sender", "")
        dm_text  = _decide_action(ev, messages)
        if dm_text and dm_text != "NO_ACTION":
            user_rn = notify_map.get(sender)
            if user_rn:
                ok = send_dm(user_rn, dm_text)
                return f"DM sent to {sender}: '{dm_text[:80]}...'" if ok else f"DM to {sender} failed"
            return f"No notify_map entry for {sender} — DM skipped"
        return "Claude assessed: not actionable (NO_ACTION)"

    # ── stale_task ────────────────────────────────────────────────────────────
    if ev_type == "stale_task":
        tracked = {"Hammad Sami", "Abdullah Ijaz", "Zain Ul Abdeen"}
        if assignee not in tracked:
            return f"{assignee} not in tracked members — DM skipped"
        first_name = assignee.split()[0]
        task_id    = ev.get("task_id", "?")
        state_str  = ev.get("detail", "").split("'")[1] if "'" in ev.get("detail", "") else "active"
        days       = ev.get("days_stuck", "?")
        text = (
            f"\U0001f44b Hi {first_name}! "
            f"Task #{task_id} has been in {state_str} for {days} days. "
            f"Any blockers? Let me know if you need help."
        )
        user_rn = notify_map.get(assignee)
        if user_rn:
            ok = send_dm(user_rn, text)
            return f"DM sent to {assignee}" if ok else f"DM to {assignee} failed"
        return f"No notify_map entry for {assignee} — DM skipped"

    # ── silent_member ─────────────────────────────────────────────────────────
    if ev_type == "silent_member":
        first_name = member.split()[0]
        text = (
            f"\U0001f44b Hi {first_name}! "
            f"We haven't heard from you in a few days. "
            f"Please drop a quick standup update when you get a chance. \U0001f64f"
        )
        user_rn = notify_map.get(member)
        if user_rn:
            ok = send_dm(user_rn, text)
            return f"Check-in DM sent to {member}" if ok else f"DM to {member} failed"
        return f"No notify_map entry for {member} — DM skipped"

    # ── sprint_risk & pr_stale ────────────────────────────────────────────────
    if ev_type in ("sprint_risk", "pr_stale"):
        return "Logged — visible in Agent Activity feed"

    return None


# ── Main entry point ──────────────────────────────────────────────────────────
def run_checks(pr_cache: dict = None) -> list:
    """
    Run all five reactive checks, take actions, persist events, return new events.

    Parameters
    ----------
    pr_cache : dict, optional
        PR review cache in the format:
        {"reviewed": {"pr_id": {"result": {...}, "reviewed_at": "iso", ...}}}
    """
    state = _load_json(STATE_FILE, {})

    # ── Fetch data ────────────────────────────────────────────────────────────
    try:
        messages = fetch_todays_chat_updates()
    except Exception as exc:
        print(f"  [reactive] fetch_todays_chat_updates error: {exc}")
        messages = []

    try:
        ado_items = fetch_ado_work_items()
    except Exception as exc:
        print(f"  [reactive] fetch_ado_work_items error: {exc}")
        ado_items = []

    # ── Run checks ────────────────────────────────────────────────────────────
    new_events: list = []
    new_events.extend(_check_keyword_alerts(messages, state))
    new_events.extend(_check_stale_tasks(ado_items, state))
    new_events.extend(_check_silent_members(messages, state))
    new_events.extend(_check_sprint_risk(ado_items, state))
    new_events.extend(_check_stale_prs(pr_cache or {}, state))

    # ── Take actions & persist ────────────────────────────────────────────────
    notify_map = load_notify_map()
    for ev in new_events:
        try:
            action = _take_action(ev, notify_map, messages)
            ev["action_taken"] = action
        except Exception as exc:
            ev["action_taken"] = f"Action error: {exc}"
            print(f"  [reactive] _take_action error for {ev['type']}: {exc}")

        append_event(ev)
        print(
            f"  [reactive] [{ev['severity'].upper()}] {ev['type']}: {ev['title']}"
            + (f" | action: {ev['action_taken']}" if ev.get("action_taken") else "")
        )

    _save_json(STATE_FILE, state)
    return new_events
