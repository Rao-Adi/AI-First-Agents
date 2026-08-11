"""
Team Standup Agent — DM Clinical Research
Tech Lead Hackathon Project | Agentic AI

Team:
  - Abdullah Ijaz     (Full Stack — Backend focus)
  - Hammad Sami       (Full Stack — Frontend Angular focus)
  - Zainulabdeen      (Frontend — Angular)

Run:   py standup_agent_1.py
Needs: pip install google-auth google-auth-oauthlib google-api-python-client
       Claude Code CLI installed and logged in (claude.ai/code)
"""

import base64
import email as _email
import email.mime.text
import json
import os
import pickle
import re
import subprocess
import tempfile
import urllib.request
import urllib.parse
from datetime import date, datetime, time as dtime, timedelta, timezone

from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

load_dotenv()   # reads .env in the working directory, if present (never commit it)

# ── Config ─────────────────────────────────────────────────────────────────────
CREDENTIALS_FILE = "client_secret_56527835351-90ik57gnj8t9bvtgrk5jeham1i481png.apps.googleusercontent.com.json"
TOKEN_FILE        = "token.pickle"
SCOPES = [
    "https://www.googleapis.com/auth/chat.spaces",
    "https://www.googleapis.com/auth/chat.spaces.readonly",
    "https://www.googleapis.com/auth/chat.messages.create",
    "https://www.googleapis.com/auth/chat.messages.readonly",
    "https://www.googleapis.com/auth/chat.memberships.readonly",
    "https://www.googleapis.com/auth/directory.readonly",
    "https://www.googleapis.com/auth/gmail.send",
]

# Azure DevOps — all values come from the environment / .env, no secrets in source.
ADO_PAT       = os.environ.get("ADO_PAT", "")
ADO_ORG       = os.environ.get("ADO_ORG",       "millsoft0745")
ADO_PROJECT   = os.environ.get("ADO_PROJECT",   "ComTrak - Backlog")
ADO_TEAM      = os.environ.get("ADO_TEAM",      "ComTrak Team")
ADO_ITERATION = os.environ.get("ADO_ITERATION", "ComTrak - Backlog\\Consolidated Comtrak Sprint 38")

if not ADO_PAT:
    print("  [config] ADO_PAT is not set — Azure DevOps features will be disabled. "
          "Set it in a local .env file (see .env.example).")

# Sprint override — written by the dashboard when the user picks a different sprint
_SPRINT_FILE = "sprint_config.json"


def get_active_iteration() -> str:
    """Return the currently selected sprint iteration path."""
    try:
        with open(_SPRINT_FILE, encoding="utf-8") as f:
            return json.load(f).get("iteration", ADO_ITERATION)
    except (FileNotFoundError, json.JSONDecodeError):
        return ADO_ITERATION


def set_active_iteration(iteration_path: str):
    with open(_SPRINT_FILE, "w", encoding="utf-8") as f:
        json.dump({"iteration": iteration_path}, f, indent=2)

CLAUDE_CMD    = r"C:\Users\adnan.aslam_dmclinic\AppData\Roaming\npm\claude.cmd"
STANDUP_SPACE_PREFIX = "ComTrak Standup Call"

# Only these ADO assignees receive scheduled standup reminder DMs
NOTIFY_TARGETS: frozenset = frozenset(
    n.strip() for n in
    os.environ.get("NOTIFY_TARGETS", "Hammad Sami,Abdullah Ijaz,Zain Ul Abdeen").split(",")
    if n.strip()
)


# ── Google Auth ────────────────────────────────────────────────────────────────
def get_credentials():
    creds = None
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE, "rb") as f:
            creds = pickle.load(f)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_FILE, "wb") as f:
            pickle.dump(creds, f)
    return creds


def get_chat_service():
    return build("chat", "v1", credentials=get_credentials())


USER_NAMES_FILE    = "user_names.json"
NOTIFY_MAP_FILE    = "notify_map.json"
DIGEST_HISTORY_FILE = "digest_history.json"
BLOCKER_LOG_FILE   = "blocker_log.json"
SCHEDULE_FILE      = "schedule_config.json"


def load_notify_map() -> dict:
    if os.path.exists(NOTIFY_MAP_FILE):
        with open(NOTIFY_MAP_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_notify_map(data: dict):
    with open(NOTIFY_MAP_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def load_user_names() -> dict:
    if os.path.exists(USER_NAMES_FILE):
        with open(USER_NAMES_FILE, encoding="utf-8") as f:
            return {k: v for k, v in json.load(f).items() if v}
    return {}


def save_user_name(user_rn: str, name: str):
    data = {}
    if os.path.exists(USER_NAMES_FILE):
        with open(USER_NAMES_FILE, encoding="utf-8") as f:
            data = json.load(f)
    data[user_rn] = name
    with open(USER_NAMES_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def sync_names_from_chat() -> dict:
    """
    Resolve all Google Chat user IDs → display names using the People API
    (people.listDirectoryPeople).  Requires People API to be enabled at
    console.cloud.google.com — the directory.readonly scope is already granted.

    Falls back gracefully if the API is not yet enabled.
    Merges into user_names.json — only fills blank entries, never overwrites
    names that were manually set.
    Returns {users/ID: display_name} for all resolved users.
    """
    creds = get_credentials()

    # ── 1. Collect all user IDs we know about from Chat spaces ──────────────
    chat_svc  = build("chat", "v1", credentials=creds)
    all_spaces = chat_svc.spaces().list(pageSize=100).execute().get("spaces", [])

    known_user_rns: set[str] = set()
    for space in all_spaces:
        try:
            page_token = None
            while True:
                kwargs = {"parent": space["name"], "pageSize": 100}
                if page_token:
                    kwargs["pageToken"] = page_token
                resp = chat_svc.spaces().members().list(**kwargs).execute()
                for m in resp.get("memberships", []):
                    rn = m.get("member", {}).get("name", "")
                    if rn.startswith("users/"):
                        known_user_rns.add(rn)
                page_token = resp.get("nextPageToken")
                if not page_token:
                    break
        except Exception:
            pass

    # ── 2. Fetch real names from People API directory ────────────────────────
    fetched: dict[str, str] = {}
    try:
        people_svc = build("people", "v1", credentials=creds)
        page_token = None
        while True:
            kwargs = {
                "readMask":  "names,emailAddresses",
                "sources":   ["DIRECTORY_SOURCE_TYPE_DOMAIN_PROFILE"],
                "pageSize":  1000,
            }
            if page_token:
                kwargs["pageToken"] = page_token
            resp = people_svc.people().listDirectoryPeople(**kwargs).execute()
            for person in resp.get("people", []):
                # person resource name is "people/ID" — map to "users/ID"
                people_rn = person.get("resourceName", "")
                user_rn   = people_rn.replace("people/", "users/")
                names     = person.get("names", [])
                display   = names[0].get("displayName", "").strip() if names else ""
                if user_rn and display:
                    fetched[user_rn] = display
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        print(f"  [sync_names] People API: resolved {len(fetched)} users")
    except Exception as exc:
        err = str(exc)
        if "SERVICE_DISABLED" in err or "has not been used" in err:
            print("  [sync_names] People API not enabled yet — "
                  "enable it at console.cloud.google.com → APIs & Services → People API")
        else:
            print(f"  [sync_names] People API error: {exc}")

    # ── 3. Merge into user_names.json (blank entries only) ───────────────────
    existing: dict = {}
    if os.path.exists(USER_NAMES_FILE):
        with open(USER_NAMES_FILE, encoding="utf-8") as f:
            existing = json.load(f)

    # Ensure every known Chat member has a slot
    for rn in known_user_rns:
        if rn not in existing:
            existing[rn] = ""

    # Fill blanks: match People API results against ALL existing IDs
    # (not just space members — user_names.json has IDs from message senders too)
    all_people = fetched.copy()
    # Also try unfiltered People API results already in fetched
    # by rebuilding fetched without the known_user_rns filter
    updated = 0
    for user_rn, display in all_people.items():
        if not existing.get(user_rn):
            existing[user_rn] = display
            updated += 1

    with open(USER_NAMES_FILE, "w", encoding="utf-8") as f:
        json.dump(existing, f, indent=2)

    print(f"  [sync_names] updated {updated} blank entries in user_names.json")
    return {k: v for k, v in existing.items() if v}


def _resolve_names(creds, user_resource_names: list) -> dict:
    """Resolve 'users/ID' → display name using user_names.json (pre-synced from Chat)."""
    return {k: v for k, v in load_user_names().items() if k in user_resource_names}


def get_standup_space() -> str:
    """Auto-detect today's standup space by name, e.g. 'ComTrak Standup Call - May 4'."""
    service = get_chat_service()
    result  = service.spaces().list(pageSize=100).execute()
    spaces  = result.get("spaces", [])

    # Try to match today's standup space (e.g. "ComTrak Standup Call - May 4")
    today_label  = str(date.today().day)          # "4" not "04"
    today_month  = date.today().strftime("%B")    # "May"
    today_suffix = f"- {today_month} {today_label}"

    for space in spaces:
        display = space.get("displayName", "")
        if STANDUP_SPACE_PREFIX in display and today_suffix in display:
            print(f"  Auto-detected standup space: {display}")
            return space["name"]

    # Fallback: pick the most recent standup space
    standup_spaces = [s for s in spaces if STANDUP_SPACE_PREFIX in s.get("displayName", "")]
    if standup_spaces:
        chosen = standup_spaces[0]
        print(f"  Using most recent standup space: {chosen.get('displayName')}")
        return chosen["name"]

    raise RuntimeError(f"No space found matching '{STANDUP_SPACE_PREFIX}'. Check STANDUP_SPACE_PREFIX.")


MONTHS = {"Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"}


def _is_relevant_space(display: str) -> bool:
    """Keep spaces with no date, or spaces dated today. Skip old dated spaces."""
    if not display:
        return False
    has_month = any(m in display for m in MONTHS)
    if not has_month:
        return True   # permanent space — always include
    today_month = date.today().strftime("%b")   # "May"
    today_day   = str(date.today().day)          # "4"
    return today_month in display and today_day in display


_PKT = timezone(timedelta(hours=5))   # Pakistan Standard Time (UTC+5)


def _is_notification_prompt(text: str) -> bool:
    """True if the message is one of our own outbound sprint-reminder notifications."""
    import re
    return bool(re.match(r"Hi \w+! Here are your active tasks in \*", text or ""))


def fetch_todays_chat_updates() -> list[dict]:
    """Fetch today's messages from group spaces + DMs with notified team members."""
    try:
        creds     = get_credentials()
        service   = build("chat", "v1", credentials=creds)
        day_start = datetime.combine(date.today(), dtime.min, tzinfo=_PKT).astimezone(timezone.utc)
        filter_str = f'createTime > "{day_start.strftime("%Y-%m-%dT%H:%M:%SZ")}"'

        all_spaces = service.spaces().list(pageSize=100).execute().get("spaces", [])

        # ── Group / named spaces (existing behaviour) ────────────────────────
        spaces_to_fetch = [
            s for s in all_spaces
            if s.get("spaceType") != "DIRECT_MESSAGE"
            and s.get("type") != "DM"
            and _is_relevant_space(s.get("displayName", ""))
        ]

        # ── DM spaces with each notified team member ─────────────────────────
        user_display = load_user_names()   # users/ID → display name
        notify_map   = load_notify_map()   # ADO name  → users/ID
        for assignee_name, user_rn in notify_map.items():
            try:
                dm_space = service.spaces().findDirectMessage(name=user_rn).execute()
                label    = user_display.get(user_rn, assignee_name)
                dm_space["displayName"] = f"DM — {label}"
                spaces_to_fetch.append(dm_space)
            except Exception:
                pass

        all_messages = []
        all_user_rns = set()

        for space in spaces_to_fetch:
            try:
                result = service.spaces().messages().list(
                    parent=space["name"],
                    filter=filter_str,
                    pageSize=200,
                ).execute()
                msgs = [
                    m for m in result.get("messages", [])
                    if (m.get("text") or "").strip()
                    and m.get("sender", {}).get("type") == "HUMAN"
                    and not _is_notification_prompt(m.get("text", ""))
                ]
                space_label = space.get("displayName") or space["name"]
                for m in msgs:
                    m["_space"] = space_label
                    all_user_rns.add(m["sender"]["name"])
                all_messages.extend(msgs)
            except Exception:
                pass

        all_messages.sort(key=lambda m: m.get("createTime", ""))

        name_map = _resolve_names(creds, list(all_user_rns))

        updates = []
        for msg in all_messages:
            user_rn = msg["sender"]["name"]
            uid     = user_rn.split("/")[-1]
            display = name_map.get(user_rn) or msg["sender"].get("displayName") or f"Unknown (…{uid[-6:]})"
            updates.append({
                "sender":    display,
                "sender_id": uid,
                "message":   (msg.get("text") or "").strip(),
                "time":      msg.get("createTime", ""),
                "space":     msg.get("_space", ""),
            })
        return updates

    except Exception as exc:
        print(f"  [Google Chat] {exc}")
        return []


# ── Azure DevOps ───────────────────────────────────────────────────────────────
def fetch_ado_work_items() -> list[dict]:
    if not ADO_PAT:
        return []

    token    = base64.b64encode(f":{ADO_PAT}".encode()).decode()
    headers  = {"Authorization": f"Basic {token}", "Content-Type": "application/json"}
    proj_enc = urllib.parse.quote(ADO_PROJECT)

    iteration = get_active_iteration()
    wiql = {
        "query": (
            "SELECT [System.Id],[System.Title],[System.AssignedTo],[System.State] "
            "FROM WorkItems "
            f"WHERE [System.TeamProject] = '{ADO_PROJECT}' "
            f"  AND [System.IterationPath] = '{iteration}' "
            "  AND [System.State] NOT IN ('Closed','Done','Removed') "
            "ORDER BY [System.AssignedTo]"
        )
    }

    url = f"https://dev.azure.com/{ADO_ORG}/{proj_enc}/_apis/wit/wiql?api-version=7.0"
    req = urllib.request.Request(url, json.dumps(wiql).encode(), headers, method="POST")
    with urllib.request.urlopen(req) as resp:
        ids = [str(i["id"]) for i in json.loads(resp.read()).get("workItems", [])]

    if not ids:
        return []

    fields     = "System.Id,System.Title,System.AssignedTo,System.State,System.WorkItemType,System.ChangedDate,System.Description,System.Tags"
    detail_url = (
        f"https://dev.azure.com/{ADO_ORG}/{proj_enc}/_apis/wit/workitems"
        f"?ids={','.join(ids[:50])}&fields={fields}&api-version=7.0"
    )
    req2 = urllib.request.Request(detail_url, headers=headers)
    with urllib.request.urlopen(req2) as resp:
        items = json.loads(resp.read()).get("value", [])

    today = datetime.now(timezone.utc)
    results = []
    for item in items:
        f = item["fields"]
        changed_raw = f.get("System.ChangedDate", "")
        stale_days = 0
        if changed_raw:
            try:
                changed_dt = datetime.fromisoformat(changed_raw.replace("Z", "+00:00"))
                stale_days = (today - changed_dt).days
            except Exception:
                pass
        results.append({
            "id":           item["id"],
            "title":        f.get("System.Title", ""),
            "assigned_to":  (f.get("System.AssignedTo") or {}).get("displayName", "Unassigned"),
            "state":        f.get("System.State", ""),
            "type":         f.get("System.WorkItemType", ""),
            "changed_date": changed_raw,
            "stale_days":   stale_days,
            "description":  f.get("System.Description", "") or "",
            "tags":         f.get("System.Tags", "") or "",
        })
    return results


# ── Digest history ────────────────────────────────────────────────────────────
def load_digest_history() -> list:
    if os.path.exists(DIGEST_HISTORY_FILE):
        with open(DIGEST_HISTORY_FILE, encoding="utf-8") as f:
            return json.load(f)
    return []


def save_digest(digest_text: str):
    history = load_digest_history()
    today   = date.today().isoformat()
    history = [h for h in history if h["date"] != today]   # replace today's entry
    history.append({"date": today, "digest": digest_text,
                    "ts": datetime.now().isoformat()})
    history = sorted(history, key=lambda x: x["date"])[-30:]  # keep 30 days
    with open(DIGEST_HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2)


# ── Blocker aging ──────────────────────────────────────────────────────────────
def load_blocker_log() -> dict:
    if os.path.exists(BLOCKER_LOG_FILE):
        with open(BLOCKER_LOG_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_blocker_log(data: dict):
    with open(BLOCKER_LOG_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def track_blockers(digest_text: str) -> dict:
    """Extract !! blocker lines from a digest, log first-seen date, return {key: days_open}."""
    log   = load_blocker_log()
    today = date.today().isoformat()
    raw_blockers = re.findall(
        r"!!\s*\[(?:HIGH|MEDIUM|LOW)\]\s*(.+?)(?=\n\s*!!|\n\s*\n|={4}|\Z)",
        digest_text, re.DOTALL | re.IGNORECASE,
    )
    ages = {}
    for b in raw_blockers:
        key = re.sub(r"\s+", " ", b.strip())[:80]
        if key not in log:
            log[key] = {"first_seen": today}
        log[key]["last_seen"] = today
        try:
            first = date.fromisoformat(log[key]["first_seen"])
            ages[key] = (date.today() - first).days
        except Exception:
            ages[key] = 0
    save_blocker_log(log)
    return ages


# ── Attendance parsing ─────────────────────────────────────────────────────────
_IN_WORDS  = {"in", "wfh", "wfo", "online", "here", "present", "joined", "available",
               "working", "morning", "hi", "good morning"}
_OUT_WORDS = {"out", "leaving", "bye", "done", "eod", "off", "heading out", "logging off"}


def parse_attendance(chat_messages: list) -> list:
    """
    Parse Punch In/Out messages → [{name, status, time, out_time}].
    Iterates ALL messages per person; latest message determines current status.
    First 'in/wfh' message time is shown as the check-in time.
    """
    punch_msgs = [
        m for m in chat_messages
        if "punch" in m.get("space", "").lower() or "in/out" in m.get("space", "").lower()
    ]
    persons: dict = {}
    for msg in punch_msgs:
        name = msg.get("sender", "")
        if not name or name.startswith("Unknown"):
            continue
        tstr = ""
        if msg.get("time"):
            try:
                dt   = datetime.fromisoformat(msg["time"].replace("Z", "+00:00"))
                tstr = dt.astimezone(_PKT).strftime("%I:%M %p")
            except Exception:
                pass
        text_lower = (msg.get("message") or "").lower().strip()
        if any(w in text_lower for w in _OUT_WORDS):
            status = "out"
        elif any(w in text_lower for w in {"wfh", "work from home", "remote"}):
            status = "wfh"
        else:
            status = "in"

        if name not in persons:
            persons[name] = {"name": name, "status": status,
                             "time": "", "out_time": "", "message": ""}

        # Track first check-in time; track last check-out time; status = latest message
        if status in ("in", "wfh") and not persons[name]["time"]:
            persons[name]["time"] = tstr
        if status == "out":
            persons[name]["out_time"] = tstr
        persons[name]["status"]  = status          # last message always wins
        persons[name]["message"] = msg.get("message", "")

    return sorted(persons.values(), key=lambda x: x.get("time", ""))


# ── Schedule config ────────────────────────────────────────────────────────────
def load_schedule_config() -> dict:
    if os.path.exists(SCHEDULE_FILE):
        with open(SCHEDULE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"enabled": False, "hour": 10, "minute": 0}


def save_schedule_config(cfg: dict):
    with open(SCHEDULE_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


# ── Digest email via Gmail API ─────────────────────────────────────────────────
def send_digest_email(digest_text: str, recipients: list[str]) -> dict:
    """Send the standup digest by email using Gmail API. Requires gmail.send scope."""
    try:
        creds   = get_credentials()
        gmail   = build("gmail", "v1", credentials=creds)
        today   = date.today().strftime("%A, %d %B %Y")
        subject = f"Standup Digest — {today}"

        # Plain-text body
        msg = _email.mime.text.MIMEText(digest_text, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"]    = "me"
        msg["To"]      = ", ".join(recipients)

        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        gmail.users().messages().send(userId="me", body={"raw": raw}).execute()
        return {"sent": True, "recipients": recipients}
    except Exception as exc:
        err = str(exc)
        if "insufficientPermissions" in err or "Request had insufficient" in err:
            return {"sent": False, "error": "Gmail scope not granted — delete token.pickle and restart to re-authorise"}
        return {"sent": False, "error": err}


# ── Google Chat DM sender ──────────────────────────────────────────────────────
def _find_or_create_dm(service, user_rn: str) -> str:
    """Return the space name for a DM with user_rn, creating it if needed."""
    try:
        space = service.spaces().findDirectMessage(name=user_rn).execute()
        return space["name"]
    except Exception:
        pass
    space = service.spaces().setup(body={
        "space": {"spaceType": "DIRECT_MESSAGE"},
        "memberships": [{"member": {"name": user_rn, "type": "HUMAN"}}],
    }).execute()
    return space["name"]


def send_dm(user_rn: str, text: str) -> bool:
    """Send a direct message to a user by their resource name (users/ID)."""
    try:
        creds   = get_credentials()
        service = build("chat", "v1", credentials=creds)
        space   = _find_or_create_dm(service, user_rn)
        service.spaces().messages().create(parent=space, body={"text": text}).execute()
        return True
    except Exception as exc:
        print(f"  [send_dm] {user_rn}: {exc}")
        return False


def notify_assignees(ado_items: list) -> list[dict]:
    """
    Send each ADO assignee a DM with their sprint tasks.
    Uses notify_map.json (explicitly configured) — never infers from user_names.json.
    Returns list of {name, sent, skipped_reason}.
    """
    notify_map = load_notify_map()   # ADO display name → users/ID

    by_person: dict[str, list] = {}
    for item in ado_items:
        by_person.setdefault(item["assigned_to"], []).append(item)

    it      = get_active_iteration()
    sprint  = it.split("\\")[-1] if "\\" in it else it
    results = []

    for assignee, tasks in sorted(by_person.items()):
        if assignee not in NOTIFY_TARGETS:
            results.append({"name": assignee, "sent": False,
                            "skipped_reason": "not in notification targets"})
            continue
        user_rn = notify_map.get(assignee)
        if not user_rn:
            results.append({"name": assignee, "sent": False,
                            "skipped_reason": "not configured — use ⚙ Notification Setup"})
            continue

        lines = [f"Hi {assignee.split()[0]}! Here are your active tasks in *{sprint}*:\n"]
        for t in tasks:
            lines.append(f"  • #{t['id']} [{t['state']}]  {t['title']}")
        lines.append("\nPlease share your standup update when you get a chance. Thanks!")

        ok = send_dm(user_rn, "\n".join(lines))
        results.append({"name": assignee, "sent": ok,
                        "skipped_reason": None if ok else "send failed"})

    return results


# ── Fallback standup data ───────────────────────────────────────────────────────
FALLBACK_UPDATES = [
    {
        "name":      "Abdullah Ijaz",
        "role":      "Full Stack Developer (Backend focus)",
        "yesterday": "Completed REST API endpoints for patient data module and wrote unit tests.",
        "today":     "Working on JWT authentication middleware and database migration scripts.",
        "blocker":   "Waiting on DB schema sign-off from product team before running migrations.",
        "notes":     "Backend API ready for frontend integration once schema is approved.",
    },
    {
        "name":      "Hammad Sami",
        "role":      "Full Stack Developer (Frontend Angular focus)",
        "yesterday": "Built patient listing component and integrated it with the mock API.",
        "today":     "Replacing mock API calls with Abdullah's real endpoints.",
        "blocker":   "Abdullah's auth middleware not deployed to dev — login flow blocked.",
        "notes":     "Angular routing and lazy loading done. Ready for E2E once auth is deployed.",
    },
    {
        "name":      "Zainulabdeen",
        "role":      "Frontend Developer (Angular)",
        "yesterday": "Completed data entry form UI with validation and responsive layout.",
        "today":     "Working on dashboard charts component using ngx-charts.",
        "blocker":   None,
        "notes":     "Form ready for review. Needs real API response shape for error handling.",
    },
]


# ── Build prompt ────────────────────────────────────────────────────────────────
def build_prompt(chat_updates: list, ado_items: list) -> str:
    today = date.today().strftime("%A, %d %B %Y")

    # Standup section
    if chat_updates:
        updates_text = "LIVE GOOGLE CHAT STANDUP MESSAGES:\n"
        for u in chat_updates:
            updates_text += f"\n{u['sender']} ({u['time'][:10]}):\n{u['message']}\n"
    else:
        updates_text = "STANDUP DATA (fallback — no Google Chat messages today):\n"
        for u in FALLBACK_UPDATES:
            updates_text += (
                f"\n{u['name']} — {u['role']}\n"
                f"  Yesterday: {u['yesterday']}\n"
                f"  Today:     {u['today']}\n"
                f"  Blocker:   {u['blocker'] or 'None'}\n"
                f"  Notes:     {u['notes']}\n"
            )

    # ADO section
    if ado_items:
        ado_text = f"\nACTIVE SPRINT TICKETS (Azure DevOps — {get_active_iteration()}):\n"
        for item in ado_items:
            ado_text += f"  [{item['id']}] {item['assigned_to']:25} [{item['state']:12}] {item['title']}\n"
    else:
        ado_text = "\nAzure DevOps board: not available.\n"

    return f"""TASK: Analyze the standup data below and output ONLY the formatted digest. No preamble, no questions, no explanations.

You are a standup agent for a clinical research software team at DM Clinical Research.

Today is {today}.

Management chain:
- Kiran & Zaryab: Managers (above the tech lead)
- Adnan Aslam: Tech Lead (reports to Kiran and Zaryab; this digest is for Adnan)

Team members:
- Abdullah Ijaz:  Full Stack, backend focus (REST APIs, database, auth)
- Hammad Sami:    Full Stack, frontend Angular (integrates with Abdullah's APIs)
- Zainulabdeen:   Frontend Angular (UI components, forms, dashboards)

{updates_text}
{ado_text}

Analyze the above and produce a structured standup digest for the tech lead. Format your response exactly like this:

================================================================
  DAILY STANDUP DIGEST  —  {today}
================================================================

Overview:
  <2-3 sentence summary of where the team stands>

Team status:
  <Name>                   <one-line status>
                           Today: <focus>
  (repeat for each member)

Blockers:
  !! [HIGH/MEDIUM/LOW] <person> — <blocker description> — depends on: <who must act>
  (list all blockers, or "None" if none)

Dependencies:
  >> <person> waiting on <person> — <what and why>
  (list all cross-team dependencies)

Your action items (tech lead):
  [ ] <specific thing you must do or decide today>
  (list all action items)

Risks:
  !  <risk to sprint if not resolved>
  (list all risks, or "None")

Ready for review / integration:
  +  <item ready for code review or testing>
  (list all, or "None")

ADO Sprint highlights:
  <2-3 sentences cross-referencing the standup updates with the active board tickets>

================================================================

Be direct and actionable. Tech lead is busy — no fluff."""


# ── Claude CLI helper ──────────────────────────────────────────────────────────
def run_claude(prompt: str, model: str = None, timeout: int = 120) -> subprocess.CompletedProcess:
    """
    Run Claude CLI with prompt via temp file (Windows stdin pipe is unreliable).
    model: CLI alias/full name (e.g. "opus") to pin the session to. None = CLI default.
    """
    tmp = None
    cmd = [CLAUDE_CMD, "-p", "--no-session-persistence"]
    if model:
        cmd += ["--model", model]
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt",
                                         delete=False, encoding="utf-8") as f:
            f.write(prompt)
            tmp = f.name
        with open(tmp, "r", encoding="utf-8") as stdin_fh:
            return subprocess.run(
                cmd,
                stdin=stdin_fh,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                cwd=os.path.expanduser("~"),
            )
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


# ── Run via Claude Code CLI ─────────────────────────────────────────────────────
def run_standup_agent():
    today = date.today().isoformat()
    print(f"\nStandup Agent  —  {today}")
    print("Collecting data...\n")

    print("  Fetching Google Chat standup messages...")
    chat_updates = fetch_todays_chat_updates()
    source = "Google Chat (live)" if chat_updates else "fallback data"
    print(f"  Source: {source} ({len(chat_updates)} message(s))" if chat_updates else "  Source: fallback data")

    print("  Fetching Azure DevOps sprint board...")
    ado_items = fetch_ado_work_items()
    print(f"  ADO: {len(ado_items)} active ticket(s) in sprint")

    print("\nRunning analysis via Claude Code...\n")
    prompt = build_prompt(chat_updates, ado_items)
    result = run_claude(prompt)

    if result.returncode != 0:
        print(f"Claude CLI error:\n{result.stderr}")
        return

    print(result.stdout)


if __name__ == "__main__":
    run_standup_agent()
