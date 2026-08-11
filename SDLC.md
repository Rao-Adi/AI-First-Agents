# SDLC Policy — AI-First Agents Tooling

This document defines the software development lifecycle for this repository
(`standup_agent_1.py`, `pr_review_agent.py`, `reactive_agent.py`, `dashboard.py`,
`nl_agent.py` and the Flask dashboard). It exists because none was previously
documented — the project grew as internal tooling without one.

## 1. Scope and honesty about what this is

This is a **lightweight, risk-proportionate internal process**, not a certified
standard. It does not claim conformance with IEC 62304, ISO 12207, GAMP5, or
21 CFR Part 11. This repo is internal engineering tooling (standup digest,
PR review, alerting, a dashboard) — it does not itself store, process, or
transmit patient/clinical data; `pr_review_agent.py` *reviews* code for other
repositories that may. If a change here (or in a repo this tooling reviews)
enters a regulated deliverable path, that change goes through the
organization's actual validated process for that system — this document does
not substitute for that.

## 2. Lifecycle stages

1. **Intake** — a change starts as an ADO work item / PR against a target repo,
   or (for this repo itself) a task tracked however the tech lead is tracking it.
2. **Implementation** — author writes the change on a branch, opens a PR.
3. **Automated review gate** — `pr_review_agent.py` reviews the PR (see §4).
4. **Human review** — the tech lead (or designated reviewer) reads the AI
   review output and the diff, and makes the actual approve/reject call.
5. **Merge** — a human completes the merge in ADO. No automation in this repo
   merges a PR on anyone's behalf.
6. **Release** — deployment is a separate, manual step outside this repo's
   control; this repo has no CD pipeline and makes no release decisions.
7. **Monitoring** — `reactive_agent.py` watches for stale PRs/tasks and silent
   team members post-merge; it raises alerts, it does not act on them.

## 3. Risk classification

Not all changes carry the same risk, and the process should not pretend they do:

| Tier | Criteria | Requirement |
|---|---|---|
| **High** | Touches patient/clinical data paths, auth/authorization, or crypto/secrets handling | Human review is mandatory regardless of AI verdict. AI "approved" is advisory only — never sufficient on its own. |
| **Standard** | Everything else that isn't High or Low | AI review + human review before merge, per §4. |
| **Low** | Docs, comments, formatting-only, test-only changes with no production code touched | AI review still runs; human review may be lighter-touch, but a human still completes the merge. |

Tier is a human judgment call at review time — the AI reviewer does not
self-assign a tier, it just reports what it finds (see §4's security/architecture
dimensions, which are the strongest signal for "this is probably High tier").

## 4. Automated review gate — what `pr_review_agent.py` actually does

This is documentation of the real, current behavior, not an aspiration:

- Reviews every PR where the configured identity (`ADO_REVIEWER_EMAIL`) is a
  reviewer, across `ADO_REVIEW_PROJECTS`. Draft PRs are skipped.
- Sends the diff to Claude (pinned to the `opus` model — `PR_REVIEW_MODEL` —
  specifically because this call can approve/vote, so it doesn't ride on
  whatever the CLI's ambient default model happens to be).
- Scores three dimensions every time: **correctness/bug**, **security**,
  **architecture**. A critical/major finding in *any* dimension blocks approval —
  security and architecture are not secondary to correctness.
- The model's raw output is validated and coerced (`_coerce_review`) before
  anything downstream trusts it — malformed fields fail closed (never approved,
  zero confidence) instead of crashing or silently defaulting to a pass.
- Approval requires: `approved: true` **and** confidence ≥ 85% **and** the diff
  was not truncated (large PRs that got cut off can never auto-approve).
- The diff content sent to the model is explicitly framed as untrusted data —
  an embedded instruction-override attempt in a PR's own file content is
  treated as a critical security finding, not obeyed.
- On a fully-approved PR targeting a QA branch, the agent flags it
  `merge_ready` and says so in its comment. **It does not call the ADO merge
  API itself.** A human completes the merge.
- One PR's review crashing doesn't stop the rest of the project's queue from
  being reviewed (`review_all` isolates failures per-PR).
- `reject_pr()` is a manual human override — a reviewer can hard-reject
  regardless of what the AI concluded.

## 5. Roles

- **Author** — opens the PR, responds to review comments.
- **Tech lead / human reviewer** (currently `adnan.aslam@dmclinical.com`) — makes
  the actual approve/reject/merge decision. The AI review is an input, not a
  delegate for this decision.
- **AI review agent** — advisory only. It can vote and comment on ADO, but per
  §4 it cannot merge, and a High-tier change requires human review regardless
  of its verdict.

## 6. Audit trail

- ADO PR comments/votes are the record of what the AI found and what it voted.
- `pr_review_cache.json` records what was reviewed, when, and the result —
  used to avoid re-reviewing an unchanged PR, and as a local history log.
- `manually_rejected` on a cached result marks a human override, distinct from
  the AI's own verdict.

## 7. Reviewing this document

This file describes an internal tooling repo's process, sized to that repo.
Update it when the actual review gate's behavior changes (§4 must stay
accurate to the code) or when risk tiers in §3 need adjusting. It is not
itself subject to a change-control board — the tech lead owns it.
