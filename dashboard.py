"""
ComTrak Standup Dashboard — Flask backend
Run:  py dashboard.py
Open: http://localhost:5000
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
import urllib.parse
import base64
from datetime import date, datetime, timezone

from flask import Flask, jsonify, render_template, request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pr_review_agent import (
    list_all_open_prs,
    review_pr    as _review_pr,
    review_all   as _review_all,
    reject_pr    as _reject_pr,
    get_reviewer_id,
    ADO_REVIEW_PROJECTS,
    should_auto_review,
)
from reactive_agent import (
    load_events,
    append_event,
    ack_event,
    run_checks as _reactive_run,
)
from nl_agent import run_command as _nl_command
from standup_agent_1 import (
    ADO_ITERATION, ADO_ORG, ADO_PAT, ADO_PROJECT,
    get_active_iteration, set_active_iteration,
    _PKT,
    build_prompt,
    fetch_ado_work_items,
    fetch_todays_chat_updates,
    load_blocker_log,
    load_digest_history,
    load_notify_map,
    load_schedule_config,
    load_user_names,
    notify_assignees,
    parse_attendance,
    run_claude,
    save_digest,
    save_schedule_config,
    save_notify_map,
    save_user_name,
    send_digest_email,
    send_dm,
    sync_names_from_chat,
    track_blockers,
)

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False   # keep Unicode chars as-is in JSON responses

_cache: dict = {}


def _cached(key: str, ttl: int, fn):
    now = time.time()
    if key in _cache and now - _cache[key]["ts"] < ttl:
        return _cache[key]["data"]
    data = fn()
    _cache[key] = {"data": data, "ts": now}
    return data


# ── PR review cache ────────────────────────────────────────────────────────────
_PR_CACHE_FILE    = "pr_review_cache.json"
_PR_SCHEDULE_FILE = "pr_review_schedule.json"

def _load_pr_cache() -> dict:
    try:
        with open(_PR_CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"reviewed": {}, "last_run": None}

def _save_pr_cache(data: dict):
    with open(_PR_CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

def load_pr_schedule() -> dict:
    try:
        with open(_PR_SCHEDULE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"enabled": True, "interval_hours": 0, "interval_minutes": 5}

def save_pr_schedule(cfg: dict):
    with open(_PR_SCHEDULE_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def _auto_review_prs(dry_run: bool = False):
    """
    Background job: fetch all open PRs, review ones that are new or have
    a new merge commit since last review, persist results to cache.
    """
    print("  [PR-scheduler] Starting auto-review run…")
    cache = _load_pr_cache()
    reviewed_map: dict = cache.get("reviewed", {})

    try:
        prs = list_all_open_prs()
    except Exception as exc:
        print(f"  [PR-scheduler] Could not fetch PRs: {exc}")
        return

    reviewer_id = "" if dry_run else get_reviewer_id()
    run_count   = 0

    for pr in prs:
        if not should_auto_review(pr):
            continue  # only auto-review PRs from AUTO_REVIEW_AUTHORS

        pr_key     = str(pr["pullRequestId"])
        cur_commit = pr.get("lastMergeSourceCommit", {}).get("commitId", "")
        prev       = reviewed_map.get(pr_key, {})

        if prev.get("last_commit") == cur_commit and prev.get("result"):
            continue  # no new commits since last review

        try:
            result = _review_pr(
                pr["_project"], pr["_repo_id"], pr,
                reviewer_id=reviewer_id, dry_run=dry_run,
            )
            reviewed_map[pr_key] = {
                "result":      result,
                "reviewed_at": datetime.now(timezone.utc).isoformat(),
                "last_commit": cur_commit,
                "dry_run":     dry_run,
            }
            status = "approved" if result.get("approved") else "needs-changes"
            print(f"  [PR-scheduler] #{pr_key} {pr.get('title','')[:40]} → {status}")
            run_count += 1
        except Exception as exc:
            print(f"  [PR-scheduler] Error reviewing #{pr_key}: {exc}")

    cache["reviewed"]  = reviewed_map
    cache["last_run"]  = datetime.now(timezone.utc).isoformat()
    _save_pr_cache(cache)
    print(f"  [PR-scheduler] Done — {run_count} PR(s) reviewed")


# ── APScheduler ────────────────────────────────────────────────────────────────
_scheduler = None
try:
    from apscheduler.schedulers.background import BackgroundScheduler

    def _scheduled_notify():
        try:
            items   = fetch_ado_work_items()
            results = notify_assignees(items)
            sent    = sum(1 for r in results if r["sent"])
            print(f"  [scheduler] Standup reminders sent to {sent} people")
        except Exception as exc:
            print(f"  [scheduler] Error: {exc}")

    _scheduler = BackgroundScheduler(timezone=_PKT)
    _scheduler.start()

    def _apply_schedule(cfg: dict):
        """Rebuild the standup-notification cron job."""
        for job in _scheduler.get_jobs():
            if job.id == "notify":
                job.remove()
        if cfg.get("enabled"):
            _scheduler.add_job(
                _scheduled_notify, "cron",
                id="notify",
                hour=cfg.get("hour", 10),
                minute=cfg.get("minute", 0),
            )

    def _apply_pr_schedule(cfg: dict):
        """Rebuild the PR auto-review interval job (fallback sweep, reactive check handles immediacy)."""
        for job in _scheduler.get_jobs():
            if job.id == "pr_review":
                job.remove()
        if cfg.get("enabled"):
            minutes = max(5, int(cfg.get("interval_minutes", 5)))
            _scheduler.add_job(
                lambda: _auto_review_prs(dry_run=False),
                "interval", minutes=minutes, id="pr_review",
            )
            print(f"  [PR-scheduler] Fallback sweep every {minutes}min (reactive check runs every 90s)")

    def _reactive_check():
        try:
            cache   = _load_pr_cache()
            events  = _reactive_run(pr_cache=cache)
            if events:
                print(f"  [reactive] {len(events)} new event(s)")
        except Exception as exc:
            print(f"  [reactive] Error: {exc}")

        # Immediately review any new/updated PR from AUTO_REVIEW_AUTHORS
        try:
            cache        = _load_pr_cache()
            reviewed_map = cache.get("reviewed", {})
            reviewer_id  = get_reviewer_id()
            prs          = list_all_open_prs()
            reviewed_any = False
            for pr in prs:
                if not should_auto_review(pr):
                    continue
                pr_key     = str(pr["pullRequestId"])
                cur_commit = pr.get("lastMergeSourceCommit", {}).get("commitId", "")
                prev       = reviewed_map.get(pr_key, {})
                if prev.get("last_commit") == cur_commit and prev.get("result"):
                    continue  # already reviewed this commit
                author = pr.get("createdBy", {}).get("displayName", "?")
                print(f"  [reactive] New/updated PR #{pr_key} from {author} — reviewing now…")
                result = _review_pr(
                    pr["_project"], pr["_repo_id"], pr,
                    reviewer_id=reviewer_id, dry_run=False,
                )
                reviewed_map[pr_key] = {
                    "result":      result,
                    "reviewed_at": datetime.now(timezone.utc).isoformat(),
                    "last_commit": cur_commit,
                    "dry_run":     False,
                }
                status = "approved" if result.get("approved") else "needs-changes"
                print(f"  [reactive] PR #{pr_key} → {status}")
                reviewed_any = True
            if reviewed_any:
                cache["reviewed"] = reviewed_map
                cache["last_run"] = datetime.now(timezone.utc).isoformat()
                _save_pr_cache(cache)
        except Exception as exc:
            print(f"  [reactive] PR check error: {exc}")

    # Apply saved schedules on startup
    _apply_schedule(load_schedule_config())
    _apply_pr_schedule(load_pr_schedule())

    # Reactive monitoring every 90 seconds
    _scheduler.add_job(_reactive_check, "interval", seconds=90, id="reactive")

    # Kick off immediate passes in background threads on first start
    import threading
    threading.Thread(target=_auto_review_prs, kwargs={"dry_run": False}, daemon=True).start()
    threading.Thread(target=_reactive_check, daemon=True).start()

    print("  [scheduler] APScheduler ready (notify + PR auto-review + reactive monitoring)")

except ImportError:
    def _apply_schedule(cfg: dict):
        pass
    def _apply_pr_schedule(cfg: dict):
        pass
    print("  [scheduler] apscheduler not installed — pip install apscheduler to enable automation")


# ── Routes ─────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template(
        "index.html",
        today=date.today().strftime("%A, %d %B %Y"),
        sprint=get_active_iteration().split("\\")[-1],
    )


@app.route("/api/chat")
def api_chat():
    try:
        msgs = fetch_todays_chat_updates()
        return jsonify({"status": "ok", "messages": msgs, "live": bool(msgs)})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc), "messages": []})


@app.route("/api/ado")
def api_ado():
    try:
        items = _cached("ado", 300, fetch_ado_work_items)
        return jsonify({"status": "ok", "items": items})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc), "items": []})


@app.route("/api/ado/<int:item_id>/detail")
def api_ado_detail(item_id: int):
    """Full detail for a single ADO work item (for the side panel)."""
    try:
        token    = base64.b64encode(f":{ADO_PAT}".encode()).decode()
        headers  = {"Authorization": f"Basic {token}"}
        fields   = ("System.Id,System.Title,System.AssignedTo,System.State,"
                    "System.WorkItemType,System.Description,System.ChangedDate,"
                    "System.CreatedDate,System.Tags,System.AreaPath,System.IterationPath")
        proj_enc = urllib.parse.quote(ADO_PROJECT)
        url      = (f"https://dev.azure.com/{ADO_ORG}/{proj_enc}/_apis/wit/workitems/"
                    f"{item_id}?fields={fields}&api-version=7.0")
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req) as resp:
            item = json.loads(resp.read())
        f = item.get("fields", {})
        return jsonify({
            "status": "ok",
            "item": {
                "id":           item_id,
                "title":        f.get("System.Title", ""),
                "type":         f.get("System.WorkItemType", ""),
                "state":        f.get("System.State", ""),
                "assigned_to":  (f.get("System.AssignedTo") or {}).get("displayName", "Unassigned"),
                "description":  f.get("System.Description", "") or "",
                "tags":         f.get("System.Tags", "") or "",
                "changed_date": f.get("System.ChangedDate", ""),
                "created_date": f.get("System.CreatedDate", ""),
                "area":         f.get("System.AreaPath", ""),
                "iteration":    f.get("System.IterationPath", ""),
            },
        })
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/api/ado/<int:item_id>/state", methods=["PATCH"])
def update_state(item_id: int):
    new_state = (request.get_json(silent=True) or {}).get("state")
    if not new_state:
        return jsonify({"status": "error", "error": "state required"}), 400

    token    = base64.b64encode(f":{ADO_PAT}".encode()).decode()
    headers  = {"Authorization": f"Basic {token}",
                "Content-Type": "application/json-patch+json"}
    patch    = json.dumps([{"op": "add", "path": "/fields/System.State",
                            "value": new_state}]).encode()
    proj_enc = urllib.parse.quote(ADO_PROJECT)
    url      = (f"https://dev.azure.com/{ADO_ORG}/{proj_enc}/_apis/wit/workitems/"
                f"{item_id}?api-version=7.0")
    req = urllib.request.Request(url, patch, headers, method="PATCH")
    try:
        with urllib.request.urlopen(req) as resp:
            res = json.loads(resp.read())
        _cache.pop("ado", None)
        return jsonify({"status": "ok", "state": res["fields"]["System.State"]})
    except urllib.error.HTTPError as exc:
        return jsonify({"status": "error", "error": exc.read().decode()}), exc.code
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/api/digest")
def api_digest():
    try:
        chat   = fetch_todays_chat_updates()
        ado    = fetch_ado_work_items()
        prompt = build_prompt(chat, ado)
        result = run_claude(prompt)
        if result.returncode != 0:
            return jsonify({"status": "error", "error": result.stderr})
        digest_text = result.stdout
        save_digest(digest_text)
        blocker_ages = track_blockers(digest_text)
        attendance   = parse_attendance(chat)
        return jsonify({
            "status":        "ok",
            "digest":        digest_text,
            "blocker_ages":  blocker_ages,
            "attendance":    attendance,
        })
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)})


@app.route("/api/digest/history")
def api_digest_history():
    try:
        history = load_digest_history()
        return jsonify({"status": "ok", "history": [
            {"date": h["date"], "ts": h.get("ts", "")} for h in history
        ]})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/api/digest/compare")
def api_digest_compare():
    """Return today's and yesterday's digest for comparison."""
    try:
        history = load_digest_history()
        by_date = {h["date"]: h["digest"] for h in history}
        today     = date.today().isoformat()
        from datetime import timedelta
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        return jsonify({
            "status":    "ok",
            "today":     by_date.get(today, ""),
            "yesterday": by_date.get(yesterday, ""),
        })
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/api/digest/email", methods=["POST"])
def api_digest_email():
    """Email the latest saved digest to specified recipients."""
    try:
        body       = request.get_json(silent=True) or {}
        recipients = body.get("recipients", [])
        if not recipients:
            return jsonify({"status": "error", "error": "recipients required"}), 400
        history = load_digest_history()
        if not history:
            return jsonify({"status": "error", "error": "No digest saved yet — generate one first"}), 404
        latest_digest = history[-1]["digest"]
        result = send_digest_email(latest_digest, recipients)
        status = "ok" if result["sent"] else "error"
        return jsonify({"status": status, **result})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/api/attendance")
def api_attendance():
    try:
        msgs       = fetch_todays_chat_updates()
        attendance = parse_attendance(msgs)
        return jsonify({"status": "ok", "attendance": attendance})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/api/blockers/history")
def api_blockers_history():
    try:
        return jsonify({"status": "ok", "log": load_blocker_log()})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/api/schedule", methods=["GET"])
def api_get_schedule():
    return jsonify({"status": "ok", "config": load_schedule_config(),
                    "available": _scheduler is not None})


@app.route("/api/schedule", methods=["POST"])
def api_set_schedule():
    cfg = request.get_json(silent=True) or {}
    validated = {
        "enabled": bool(cfg.get("enabled", False)),
        "hour":    int(cfg.get("hour", 10)),
        "minute":  int(cfg.get("minute", 0)),
    }
    save_schedule_config(validated)
    _apply_schedule(validated)
    return jsonify({"status": "ok", "config": validated})


@app.route("/api/dm/send", methods=["POST"])
def api_dm_send():
    """Send a custom DM to a mapped assignee."""
    body    = request.get_json(silent=True) or {}
    name    = body.get("name", "").strip()
    message = body.get("message", "").strip()
    if not name or not message:
        return jsonify({"status": "error", "error": "name and message required"}), 400
    notify_map = load_notify_map()
    user_rn    = notify_map.get(name)
    if not user_rn:
        return jsonify({"status": "error",
                        "error": f"No mapping for '{name}'"}), 404
    ok = send_dm(user_rn, message)
    return jsonify({"status": "ok" if ok else "error"})


@app.route("/api/users", methods=["GET"])
def api_get_users():
    return jsonify(load_user_names())


@app.route("/api/users/<path:user_rn>", methods=["PATCH"])
def api_set_user(user_rn: str):
    name = (request.get_json(silent=True) or {}).get("name", "").strip()
    if not name:
        return jsonify({"status": "error", "error": "name required"}), 400
    save_user_name(f"users/{user_rn}", name)
    _cache.pop("chat", None)
    return jsonify({"status": "ok"})


@app.route("/api/notify", methods=["POST"])
def api_notify():
    try:
        items   = fetch_ado_work_items()
        results = notify_assignees(items)
        return jsonify({"status": "ok", "results": results})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/api/notify/by-name/<path:assignee_name>", methods=["POST"])
def api_notify_one(assignee_name: str):
    try:
        notify_map = load_notify_map()
        user_rn    = notify_map.get(assignee_name)
        if not user_rn:
            return jsonify({"status": "error",
                            "error": f"'{assignee_name}' not configured"}), 404
        items      = fetch_ado_work_items()
        user_tasks = [i for i in items if i["assigned_to"] == assignee_name]
        sprint     = get_active_iteration().split("\\")[-1]
        lines = [f"Hi {assignee_name.split()[0]}! Here are your active tasks in *{sprint}*:\n"]
        for t in user_tasks:
            lines.append(f"  • #{t['id']} [{t['state']}]  {t['title']}")
        lines.append("\nPlease share your standup update when you get a chance. Thanks!")
        ok = send_dm(user_rn, "\n".join(lines))
        return jsonify({"status": "ok" if ok else "error",
                        "name": assignee_name, "tasks": len(user_tasks)})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/api/notify/map", methods=["GET"])
def api_get_notify_map():
    try:
        notify_map  = load_notify_map()
        name_map    = load_user_names()
        items       = _cached("ado", 300, fetch_ado_work_items)
        assignees   = sorted({i["assigned_to"] for i in items})
        mappings = []
        for a in assignees:
            user_rn   = notify_map.get(a)
            chat_name = name_map.get(user_rn, "") if user_rn else ""
            mappings.append({"assignee": a, "user_rn": user_rn or "", "chat_name": chat_name})
        chat_users = sorted(
            [{"user_rn": k, "name": v} for k, v in name_map.items()],
            key=lambda x: x["name"],
        )
        return jsonify({"status": "ok", "mappings": mappings, "chat_users": chat_users})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/api/notify/map/<path:assignee_name>", methods=["PUT"])
def api_set_notify_map(assignee_name: str):
    user_rn    = (request.get_json(silent=True) or {}).get("user_rn", "").strip()
    notify_map = load_notify_map()
    if user_rn:
        notify_map[assignee_name] = user_rn
    else:
        notify_map.pop(assignee_name, None)
    save_notify_map(notify_map)
    return jsonify({"status": "ok"})


@app.route("/api/notify/test/<path:assignee_name>", methods=["POST"])
def api_notify_test(assignee_name: str):
    notify_map = load_notify_map()
    user_rn    = notify_map.get(assignee_name)
    if not user_rn:
        return jsonify({"status": "error", "error": "No mapping set"}), 404
    text = (f"🔔 Mapping test: This message verifies that *{assignee_name}* "
            f"is correctly wired in the standup dashboard. "
            f"If you received this by mistake, let Adnan know.")
    ok = send_dm(user_rn, text)
    return jsonify({"status": "ok" if ok else "error"})


@app.route("/api/sync-names", methods=["POST"])
def api_sync_names():
    try:
        name_map = sync_names_from_chat()
        _cache.pop("chat", None)
        return jsonify({"status": "ok", "resolved": len(name_map)})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/api/cache/clear", methods=["POST"])
def clear_cache():
    _cache.clear()
    return jsonify({"status": "ok"})


# ── Sprint selection ────────────────────────────────────────────────────────────

def _flatten_iterations(node: dict, parent_path: str = "") -> list:
    """Recursively flatten the ADO iteration classification node tree."""
    name = node.get("name", "")
    path = f"{parent_path}\\{name}" if parent_path else name
    results = []
    children = node.get("children", [])
    if children:
        for child in children:
            results.extend(_flatten_iterations(child, path))
    else:
        results.append({
            "name":       name,
            "path":       path,
            "start_date": node.get("attributes", {}).get("startDate"),
            "end_date":   node.get("attributes", {}).get("finishDate"),
        })
    return results


@app.route("/api/sprints")
def api_list_sprints():
    """List all iterations available in the ADO project."""
    try:
        token    = base64.b64encode(f":{ADO_PAT}".encode()).decode()
        proj_enc = urllib.parse.quote(ADO_PROJECT)
        url      = (f"https://dev.azure.com/{ADO_ORG}/{proj_enc}/_apis/wit/"
                    f"classificationNodes/iterations?$depth=10&api-version=7.0")
        req = urllib.request.Request(url, headers={"Authorization": f"Basic {token}"})
        with urllib.request.urlopen(req) as r:
            tree = json.loads(r.read())
        iterations = _flatten_iterations(tree)
        return jsonify({
            "status":     "ok",
            "iterations": iterations,
            "current":    get_active_iteration(),
        })
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/api/sprint", methods=["GET"])
def api_get_sprint():
    it = get_active_iteration()
    return jsonify({"status": "ok", "iteration": it,
                    "sprint": it.split("\\")[-1]})


@app.route("/api/sprint", methods=["POST"])
def api_set_sprint():
    iteration = (request.get_json(silent=True) or {}).get("iteration", "").strip()
    if not iteration:
        return jsonify({"status": "error", "error": "iteration required"}), 400
    set_active_iteration(iteration)
    _cache.pop("ado", None)   # force ADO data refresh on next load
    return jsonify({"status": "ok", "iteration": iteration,
                    "sprint": iteration.split("\\")[-1]})


# ── Agent Events ───────────────────────────────────────────────────────────────

@app.route("/api/events")
def api_get_events():
    days = int(request.args.get("days", 2))
    unread_only = request.args.get("unread") == "1"
    events = load_events(max_days=days)
    if unread_only:
        events = [e for e in events if not e.get("acknowledged")]
    return jsonify({"status": "ok", "events": list(reversed(events))})


@app.route("/api/events/<event_id>/ack", methods=["POST"])
def api_ack_event(event_id: str):
    ok = ack_event(event_id)
    return jsonify({"status": "ok" if ok else "not_found"})


@app.route("/api/events/run-now", methods=["POST"])
def api_reactive_run_now():
    import threading
    def _run():
        try:
            cache  = _load_pr_cache()
            events = _reactive_run(pr_cache=cache)
            print(f"  [reactive/manual] {len(events)} event(s)")
        except Exception as exc:
            print(f"  [reactive/manual] Error: {exc}")
    threading.Thread(target=_run, daemon=True).start()
    return jsonify({"status": "ok", "message": "Reactive check started"})


# ── NL Command ─────────────────────────────────────────────────────────────────

_nl_history: list = []   # simple in-process conversation memory

@app.route("/api/command", methods=["POST"])
def api_command():
    body  = request.get_json(silent=True) or {}
    text  = (body.get("message") or "").strip()
    reset = bool(body.get("reset"))
    if not text:
        return jsonify({"status": "error", "error": "message required"}), 400
    if reset:
        _nl_history.clear()
    try:
        result = _nl_command(text, history=list(_nl_history))
        # Append to history (user message + assistant response)
        _nl_history.append({"role": "user",      "content": text})
        _nl_history.append({"role": "assistant",  "content": result["response"]})
        if len(_nl_history) > 20:
            del _nl_history[:4]   # trim oldest pairs
        return jsonify({"status": "ok", **result})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/api/prs/schedule", methods=["GET"])
def api_get_pr_schedule():
    cfg   = load_pr_schedule()
    cache = _load_pr_cache()
    job   = _scheduler.get_job("pr_review") if _scheduler else None
    return jsonify({
        "status":    "ok",
        "config":    cfg,
        "available": _scheduler is not None,
        "last_run":  cache.get("last_run"),
        "next_run":  job.next_run_time.isoformat() if job and job.next_run_time else None,
    })


@app.route("/api/prs/schedule", methods=["POST"])
def api_set_pr_schedule():
    body = request.get_json(silent=True) or {}
    cfg  = {
        "enabled":          bool(body.get("enabled", True)),
        "interval_minutes": max(5, int(body.get("interval_minutes", 5))),
    }
    save_pr_schedule(cfg)
    _apply_pr_schedule(cfg)
    return jsonify({"status": "ok", "config": cfg})


@app.route("/api/prs/schedule/run-now", methods=["POST"])
def api_pr_run_now():
    """Trigger an immediate PR review pass in the background."""
    import threading
    threading.Thread(target=_auto_review_prs, kwargs={"dry_run": False}, daemon=True).start()
    return jsonify({"status": "ok", "message": "PR review started in background"})


@app.route("/api/prs/results")
def api_pr_results():
    """Return all cached PR review results."""
    cache = _load_pr_cache()
    return jsonify({
        "status":   "ok",
        "last_run": cache.get("last_run"),
        "results":  list(cache.get("reviewed", {}).values()),
    })


@app.route("/api/prs")
def api_list_prs():
    """List all open PRs across all configured review projects."""
    try:
        projects = request.args.getlist("project") or ADO_REVIEW_PROJECTS
        prs = list_all_open_prs(projects)
        return jsonify({
            "status":   "ok",
            "projects": projects,
            "prs": [{
                "pr_id":    p["pullRequestId"],
                "title":    p.get("title", ""),
                "author":   p.get("createdBy", {}).get("displayName", ""),
                "source":   p.get("sourceRefName", "").replace("refs/heads/", ""),
                "target":   p.get("targetRefName", "").replace("refs/heads/", ""),
                "project":  p["_project"],
                "repo_id":  p["_repo_id"],
                "repo":     p["_repo_name"],
                "created":  p.get("creationDate", ""),
                "pr_url": (
                    f"https://dev.azure.com/{ADO_ORG}/"
                    f"{urllib.parse.quote(p.get('_project',''))}/_git/"
                    f"{urllib.parse.quote(p.get('_repo_name',''))}"
                    f"/pullrequest/{p['pullRequestId']}"
                ),
            } for p in prs],
        })
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc), "prs": []}), 500


@app.route("/api/prs/review-all", methods=["POST"])
def api_review_all_prs():
    """AI-review every open PR across all configured projects."""
    body     = request.get_json(silent=True) or {}
    dry_run  = bool(body.get("dry_run", True))
    projects = body.get("projects") or ADO_REVIEW_PROJECTS
    try:
        results = _review_all(projects=projects, dry_run=dry_run)
        return jsonify({"status": "ok", "dry_run": dry_run, "results": results})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/api/prs/<path:project>/<repo_id>/<int:pr_id>/review", methods=["POST"])
def api_review_one_pr(project: str, repo_id: str, pr_id: int):
    """AI-review a single PR."""
    body    = request.get_json(silent=True) or {}
    dry_run = bool(body.get("dry_run", True))
    try:
        # Re-fetch PR metadata so review_pr has full context
        import urllib.parse, base64, urllib.request
        token    = base64.b64encode(f":{ADO_PAT}".encode()).decode()
        proj_enc = urllib.parse.quote(project)
        url      = (f"https://dev.azure.com/{ADO_ORG}/{proj_enc}/_apis/git/repositories/"
                    f"{repo_id}/pullrequests/{pr_id}?api-version=7.0")
        req = urllib.request.Request(url, headers={"Authorization": f"Basic {token}"})
        with urllib.request.urlopen(req) as r:
            pr = json.loads(r.read())
        pr["_project"]   = project
        pr["_repo_id"]   = repo_id
        pr["_repo_name"] = pr.get("repository", {}).get("name", "")
        reviewer_id = "" if dry_run else get_reviewer_id()
        result = _review_pr(project, repo_id, pr, reviewer_id=reviewer_id, dry_run=dry_run)
        return jsonify({"status": "ok", **result})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/api/prs/<path:project>/<repo_id>/<int:pr_id>/reject", methods=["POST"])
def api_reject_pr(project: str, repo_id: str, pr_id: int):
    """
    Manually reject a PR: cast a hard 'Rejected' ADO vote and post the flagged-issue
    comments. Requires an existing AI review result (run Review first) — this action
    posts comments for that result's issues, it doesn't re-run Claude.
    """
    cache = _load_pr_cache()
    entry = cache.get("reviewed", {}).get(str(pr_id))
    if not entry or not entry.get("result"):
        return jsonify({"status": "error", "error": "No AI review found for this PR yet — review it first."}), 400
    try:
        reviewer_id = get_reviewer_id()
        result = _reject_pr(project, repo_id, pr_id, entry["result"], reviewer_id=reviewer_id)

        entry["result"]["approved"] = False
        entry["result"]["manually_rejected"] = True
        entry["manually_rejected_at"] = datetime.now(timezone.utc).isoformat()
        cache.setdefault("reviewed", {})[str(pr_id)] = entry
        _save_pr_cache(cache)

        return jsonify({"status": "ok", "result": entry["result"], **result})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


if __name__ == "__main__":
    print("Dashboard running at http://localhost:5000")
    app.run(debug=True, port=5000)
