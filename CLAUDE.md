# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running the Agent

```bash
py standup_agent_1.py
```

**First run** opens a browser for Google OAuth consent, then asks you to pick a standup space. The choice is saved to `standup_space.txt` for subsequent runs.

### Dependencies

```bash
pip install python-dotenv google-auth google-auth-oauthlib google-api-python-client
```

Note: this app does not call the Anthropic API directly. Every Claude call (`run_claude()` in
`standup_agent_1.py`) shells out to the locally installed **Claude Code CLI** — there is no
`anthropic` SDK dependency and no API key.

### Environment variables

Copy `.env.example` to `.env` and fill in real values — `.env` is git-ignored and loaded
automatically via `python-dotenv` (see `load_dotenv()` at the top of `standup_agent_1.py`).
Never hardcode secrets as fallback defaults in source.

| Variable | Purpose |
|---|---|
| `ADO_PAT` | Azure DevOps Personal Access Token |
| `ADO_ORG` | Azure DevOps organisation name |
| `ADO_PROJECT` | Azure DevOps project name |
| `ADO_TEAM` | Azure DevOps team name |
| `ADO_ITERATION` | Active sprint iteration path (can also be changed at runtime via the dashboard's sprint picker, stored in `sprint_config.json`) |
| `NOTIFY_TARGETS` | Comma-separated ADO display names allowed to receive scheduled standup DMs |
| `ADO_REVIEWER_EMAIL` | Identity the PR review agent uses to find PRs where it's a reviewer |
| `ADO_REVIEW_PROJECTS` | Comma-separated ADO project names the PR review agent scans |

ADO integration is live but silently skipped (fetches return empty) until `ADO_PAT` is set.

## SDLC

This repo follows the lightweight process defined in `SDLC.md` — read it before
changing `pr_review_agent.py`'s review/approval/merge logic in particular, since
that file documents the actual current gate behavior (risk tiers, what blocks
approval, why merging is a human-only action) and should stay accurate to the code.

## Architecture

Single-file agentic application (`standup_agent_1.py`). Claude acts as the reasoning engine, calling tools in a loop until it produces the final digest.

### Data flow

```
Google Chat space  →  fetch_todays_chat_updates()  ─┐
                                                      ├─→  get_team_updates tool result
FALLBACK_UPDATES (static dict, used if Chat empty)  ─┘

Azure DevOps API   →  fetch_ado_work_items()        →  get_ado_board tool result

Both results → Claude (claude-sonnet-4-6) → flag_blocker / detect_dependency → send_digest → printed digest
```

### Key sections

| Section | Lines | Purpose |
|---|---|---|
| Google Chat auth | `get_chat_service()` | OAuth2 flow; token cached in `token.pickle` |
| Space selection | `get_standup_space()` | Interactive first-time picker; saved to `standup_space.txt` |
| Chat fetching | `fetch_todays_chat_updates()` | Lists today's human messages from the standup space |
| ADO fetching | `fetch_ado_work_items()` | WIQL query for current sprint items; no-op until PAT is set |
| Fallback data | `FALLBACK_UPDATES` | Static standup data used when Chat has no messages |
| Tool schemas | `tools` list | Defines what Claude can call |
| `execute_tool()` | Routes tool calls to Python functions and prints side effects |
| `run_standup_agent()` | Core agentic loop |

### Google Chat message parsing

The agent receives raw Chat messages (`{"sender": "...", "message": "..."}`) and Claude parses them free-form — no rigid standup template required from team members.

### Current model

`claude-sonnet-4-6`. Available alternatives: `claude-opus-4-7` (smarter, higher cost), `claude-haiku-4-5-20251001` (fastest, lowest cost).

## Credential files (do not commit)

| File | Purpose |
|---|---|
| `.env` | ADO PAT and other config, loaded via `python-dotenv` (copy from `.env.example`) |
| `client_secret_*.json` | Google OAuth2 client credentials |
| `token.pickle` | Cached Google OAuth token (auto-generated on first run) |
| `standup_space.txt` | Saved Google Chat space ID (auto-generated on first run) |

All of the above are listed in `.gitignore`.
