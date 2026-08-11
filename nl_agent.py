"""
nl_agent.py — Natural language command interpreter
DM Clinical Research | Team Standup Dashboard

Uses the Claude CLI (run_claude) to interpret free-text commands and execute
actions: answer questions, send DMs, create ADO tasks.
"""

import json
import re
import base64
import urllib.request
import urllib.parse

from standup_agent_1 import (
    ADO_ORG, ADO_PROJECT, ADO_PAT, ADO_ITERATION,
    fetch_todays_chat_updates,
    fetch_ado_work_items,
    load_notify_map,
    send_dm,
    load_digest_history,
    run_claude,
)


# ── Data gathering ─────────────────────────────────────────────────────────────

def _gather_context() -> str:
    sections = []

    try:
        msgs = fetch_todays_chat_updates()
        if msgs:
            lines = [f"  {m.get('sender','?')}: {m.get('message','')}" for m in msgs[:25]]
            sections.append("=== Today's Chat Messages ===\n" + "\n".join(lines))
        else:
            sections.append("=== Today's Chat Messages ===\n  (no messages today)")
    except Exception as e:
        sections.append(f"=== Today's Chat Messages ===\n  (unavailable: {e})")

    try:
        items = fetch_ado_work_items()
        sprint = ADO_ITERATION.split("\\")[-1] if "\\" in ADO_ITERATION else ADO_ITERATION
        total  = len(items)
        done   = sum(1 for i in items if i.get("state") in ("Resolved", "Closed", "Done"))
        lines  = [f"Sprint: {sprint}  |  {done}/{total} done"]
        for i in items[:40]:
            stale = f" [{i.get('stale_days',0)}d stale]" if i.get("stale_days", 0) >= 3 else ""
            lines.append(f"  #{i['id']} [{i['state']}] {i['title']} — {i['assigned_to']}{stale}")
        sections.append("=== ADO Sprint Board ===\n" + "\n".join(lines))
    except Exception as e:
        sections.append(f"=== ADO Sprint Board ===\n  (unavailable: {e})")

    try:
        history = load_digest_history()
        if history:
            digest = history[-1].get("digest", "")[:1500]
            sections.append(f"=== Latest AI Standup Digest ===\n{digest}")
    except Exception:
        pass

    try:
        notify_map = load_notify_map()
        sections.append("=== Configured Team Members ===\n" +
                        "\n".join(f"  {name}" for name in sorted(notify_map.keys())))
    except Exception:
        pass

    return "\n\n".join(sections)


# ── Action execution ───────────────────────────────────────────────────────────

def _exec_send_dm(person: str, message: str) -> str:
    notify_map = load_notify_map()
    user_rn    = notify_map.get(person)
    if not user_rn:
        return f"No mapping for '{person}'. Configured: {', '.join(notify_map.keys())}"
    ok = send_dm(user_rn, message)
    return f"DM sent to {person}" if ok else f"Failed to send DM to {person}"


def _exec_create_task(title: str, work_type: str = "Task",
                      assignee: str = "", priority: int = 3,
                      description: str = "") -> str:
    token    = base64.b64encode(f":{ADO_PAT}".encode()).decode()
    proj_enc = urllib.parse.quote(ADO_PROJECT)
    url      = (f"https://dev.azure.com/{ADO_ORG}/{proj_enc}/_apis/wit/workitems/"
                f"${urllib.parse.quote(work_type)}?api-version=7.0")
    patch = [
        {"op": "add", "path": "/fields/System.Title",    "value": title},
        {"op": "add", "path": "/fields/Microsoft.VSTS.Common.Priority", "value": priority},
        {"op": "add", "path": "/fields/System.IterationPath", "value": ADO_ITERATION},
    ]
    if description:
        patch.append({"op": "add", "path": "/fields/System.Description", "value": description})
    if assignee:
        patch.append({"op": "add", "path": "/fields/System.AssignedTo", "value": assignee})
    headers = {"Authorization": f"Basic {token}", "Content-Type": "application/json-patch+json"}
    try:
        req = urllib.request.Request(url, json.dumps(patch).encode(), headers, method="POST")
        with urllib.request.urlopen(req) as r:
            res = json.loads(r.read())
        return f"Created {work_type} #{res.get('id','?')}: {title}"
    except Exception as exc:
        return f"Error creating task: {exc}"


def _execute_actions(actions: list) -> list[str]:
    results = []
    for act in actions:
        atype = act.get("type", "")
        try:
            if atype == "send_dm":
                results.append(_exec_send_dm(act["person"], act["message"]))
            elif atype == "create_task":
                results.append(_exec_create_task(
                    act.get("title", "New Task"),
                    act.get("work_type", "Task"),
                    act.get("assignee", ""),
                    act.get("priority", 3),
                    act.get("description", ""),
                ))
            else:
                results.append(f"Unknown action type: {atype}")
        except Exception as exc:
            results.append(f"Action error ({atype}): {exc}")
    return results


# ── Prompt builder ─────────────────────────────────────────────────────────────

_SYSTEM = """\
You are an AI engineering manager assistant for DM Clinical Research.

Team: Abdullah Ijaz (backend), Hammad Sami (frontend Angular), Zain Ul Abdeen (frontend Angular).
Tech lead: Adnan Aslam.  Projects: ComTrak, PMM (Patient Management Module), ComForce.

You can answer questions about the team and also take actions. Available actions:
- Send a DM to a team member (person must be their full ADO display name)
- Create an ADO work item in the current sprint

When the user wants you to take an action, include a JSON block at the END of your response
(after your natural language reply), wrapped in <actions>...</actions>:

<actions>
[
  {"type": "send_dm", "person": "Hammad Sami", "message": "Hi Hammad! ..."},
  {"type": "create_task", "title": "Fix login crash", "work_type": "Bug", "assignee": "Abdullah Ijaz", "priority": 2}
]
</actions>

Rules:
- Only include <actions> if you are actually taking an action.
- Be concise. For questions, just answer directly.
- For DMs, write them in a friendly, professional tone as if from Adnan.
- priority: 1=critical, 2=high, 3=medium, 4=low
- work_type: "Task", "Bug", or "User Story"\
"""


def _build_prompt(user_input: str, history: list, context: str) -> str:
    hist_text = ""
    if history:
        pairs = []
        for msg in history[-8:]:
            role = "User" if msg.get("role") == "user" else "Assistant"
            pairs.append(f"{role}: {msg.get('content','')}")
        hist_text = "\n=== Conversation History ===\n" + "\n".join(pairs) + "\n"

    return f"""{_SYSTEM}

{hist_text}
=== LIVE TEAM DATA ===
{context}

=== USER REQUEST ===
{user_input}"""


# ── Main entry point ───────────────────────────────────────────────────────────

def run_command(user_input: str, history: list = None) -> dict:
    """
    Process a natural language command. Returns:
    {
      "response": str,    # Claude's natural-language reply
      "actions":  [str],  # human-readable descriptions of executed actions
      "tool_calls": [],   # raw action dicts that were parsed
    }
    """
    context = _gather_context()
    prompt  = _build_prompt(user_input, history or [], context)

    result  = run_claude(prompt)
    if result.returncode != 0:
        return {
            "response":   f"Error running Claude: {result.stderr[:200]}",
            "actions":    [],
            "tool_calls": [],
        }

    raw = result.stdout.strip()

    # Parse <actions>...</actions> block
    action_dicts: list = []
    actions_match = re.search(r"<actions>\s*([\s\S]*?)\s*</actions>", raw, re.IGNORECASE)
    response_text = re.sub(r"<actions>[\s\S]*?</actions>", "", raw, flags=re.IGNORECASE).strip()

    if actions_match:
        try:
            parsed = json.loads(actions_match.group(1))
            action_dicts = parsed if isinstance(parsed, list) else [parsed]
        except json.JSONDecodeError:
            pass

    executed = _execute_actions(action_dicts) if action_dicts else []

    return {
        "response":   response_text,
        "actions":    executed,
        "tool_calls": action_dicts,
    }
