# Clockify autopilot: status and next steps (30 November 2026)

This page records where the autopilot stands, what Vlad found wrong with the descriptions it writes, why that happens in the code, and what to do next. From this date the work moves to a coordinating agent in Multica. The brief for that agent is [multica-takeover-brief.md](multica-takeover-brief.md).

## Where things stand

| Item | State |
|---|---|
| Active release on omarchy-precision | `2122e63` (PR #25, billing caps), activated 19 Nov 2026, health `proven`. Previous release: `fc3d85e`. |
| Review cycle | `clockify-review-cycle.service` runs at 07:00, 09:30 and 12:30 Europe/Bucharest. On 30 Nov the 12:30 run used 49 CPU-minutes and ended `idle`. |
| Self-update | `clockify-review-cycle-update.service` activates `origin/master`; `clockify-review-cycle-canary.service` runs plan-only after each activation. State: `state/release-updates.json`. |
| Analyzer | `deepseek-v4.1-flash:cloud`, prompt `clockify-semantic-v18`, review prompt `clockify-semantic-review-v9`. |
| Open PRs | #23 (automatic retention for `runs/`). Recommendation on 19 Nov: not ok. A dry run deleted nothing (0 of 439 directories eligible, 12 GB) and a warm scan took 1,473 s against a 1,500 s limit. Fix: scan only new directories, and find out why nothing is eligible. |
| Daily team check (SER-2216) | Runs at 09:00 from `~/.local/share/serenichron/timesheet-check/`, outside this repo. No alert webhook is set yet; Vlad is setting up n8n. Moving it into this repo is still to do. |
| Main checkout on Precision | `~/Work/automation-clockify-sync` is on branch `deployed`, 292 commits behind `origin/master`, with uncommitted edits from August in 9 files. Production runs from the release directories, not from this checkout. Do not build on it; work in worktrees from `origin/master`. |
| Leftover worktrees | `automation-clockify-sync-wt-efficiency` and `automation-clockify-sync-wt-quota`: both clean, and both branches are already in master. They can be removed once their owner confirms. |
| Posting to Clockify | Still needs Vlad's approval for each batch. Rows stay pending until posted. |

## What Vlad found (review of 29–30 Nov proposals)

| Review key | Description written | Problem |
|---|---|---|
| `wka-b3b9d3e91e0cc65c96d6e564` | TSTP — Diagnosed 7 ELSA retirement review defects all 7 verified with 10 failing regression tests, fixes blocked by disk quota | Reports defects, failing tests and a blocker instead of the task: removing ELSA from the AI Lab, as part of Speaker Habit. Tagged *Content writing* and billed at Level 1, but it is technical prototyping (Level 2, *Technical development*). Should have been merged with `wka-44e23c7c7acf3a378d06ac43` under one shared description. |
| `wka-44e23c7c7acf3a378d06ac43` | TSTP — Reviewed ELSA retirement branch diff 7 defects on student GPT audio, allowance estimate, evidence scoping, allowlist, blind review | Same task as above, split into a separate row. Same wrong tag and level. |
| `wka-baa7d98d16d0426de60997f9` | TSTP — Implemented live dispatch Run 2 commit ef999d9 with 24 usage, settlement and closure tests | Tells a client nothing, and gives us nothing to link it to an initiative or issue. *Content writing*, Level 1. |
| `wka-3a085ec89c7c74d21208dd57` | TSTP — Reviewed live dispatch branch diff 8 defects on delayed handoff, overrun recovery, token drain, transport labels, pass claims | Same work as the row above; should be one row tied to a clearly named initiative. |
| `wka-b7524b68580d18eb1504d4a8` | MB — Sent C3 sequence email for order 39857 delivered 09:47:04 EET with SES MessageId and README line | Should say, in words the client understands, which email went to the customer and why. The delivery time to the second, the SES message ID and the README line help nobody. The order number identifies a customer. |

Vlad's request: every description should carry the ID of the Multica issue it served (the parent issue, or the child issue when the run resolved one), so that each entry can be explained and assigned to an initiative for client reports.

## How widespread it is

Unique activities in the analyzer output of 12 runs, 20–29 Nov 2026 (`runs/2026112*T*replay-*/semantic-analysis.json`):

- 533 activities.
- At least 136 (26%) contain engineering terms such as test, commit, diff, branch, defect, quota, token, dispatch or a hash. The pattern was narrow, so the real share is higher.
- 44 (8%) mention a Multica issue ID.
- 93 went to *TST Prep Level 1 / Content writing*, 49 to *TST Prep Level 2 / Technical development*, and 133 had no project.

## Why it happens (code at `2122e63`)

1. **The prompt asks for technical detail.** `scripts/semantic_analyzer.py`, around lines 1760–1773 and 1809–1810: the extractor must "preserve the evidence's concrete nouns and quantities in object and outcome", and the description is rendered as `"SC — {action} {object} {outcome}"` in 5–14 words. The `outcome` field becomes test counts, defect counts, commit hashes and blockers. The repair hint around line 515 enforces the same render. Nothing in it asks for a client-readable result.
2. **Project and tag come from the working directory, not the nature of the work.** In `routing.json`, `session_routes` sends `tstprep-com-site-codebase` to *TST Prep Level 2 / Technical development* and the broader `tstprep-com` / `tstprep.com` patterns to *TST Prep Level 1 / Content writing*. All four TSTP examples came from Codex and Claude sessions in `~/Work/tstprep.com/…` (and its `.worktrees/`) on omarchy-desktop and the MacBook, so they took the catch-all route. Level 1 or 2 is a rate decision; it should follow the type of work (taxonomy in SER-2215), not the folder.
3. **No initiative or issue link.** The analyzer output for 29–30 Nov holds no Multica issue IDs, although Multica is already an evidence source (`multica` appears in `semantic_analyzer.py`). Sessions are not tied to the issue they worked on, so there is nothing to put in the description or to group by.
4. **No grouping by task.** Each activity becomes its own proposal. A review and the fix that follows it, or several runs of one plan, stay separate rows of 2–15 minutes. Grouping per day and initiative is SER-2218 (phase 4) and has not started. On 16 Nov, 504 of 657 November proposals were under 15 minutes (SER-1411).
5. **No client-language pass.** Order numbers, message IDs and timestamps from the evidence go straight into the description. A guard for jargon, identifiers and agent wording before anything reaches the review sheet is missing.

## Description rules to implement

The Clockify description is the client's line on the invoice. It must:

1. Name the initiative and the result in the client's terms, e.g. "TSTP — Speaker Habit: removed ELSA from the AI speech lab (review and fixes) [SER-1234]".
2. Carry one Multica issue ID in square brackets at the end: the child issue the run resolved, otherwise its parent or initiative issue. When no issue can be found, flag the row for review instead of guessing.
3. Contain no test or defect counts, commit hashes, branch names, message IDs, timestamps, file names, sandbox or quota problems, or agent jargon (dispatch, run, handoff, token).
4. Contain no customer identifiers (order numbers, emails, names). Say what the email or task was for: "Sent the third onboarding email to a new customer", not the order number.
5. Keep the technical detail inside: in the review sheet's detail column and in the evidence, never in the Clockify description.
6. Choose project, level and tag from the work type and initiative: development, prototyping and code review go to Level 2 with *Technical development* or *System development*; *Content writing* only for writing content. The folder is only a hint for the client.
7. Group activities that serve the same issue on the same day into one row with one description. The grouped duration must equal the sum of its parts.

## Next steps, in order

1. **Description and classification fix** (new issue under SER-1411 or SER-2218). Change the prompt and rendering per the rules above, add the Multica issue link, make level and tag follow the work type, and add a guard that rejects jargon and identifiers. Prove it with a replay of 20–29 Nov compared before and after: the five examples above, the jargon share, the issue-ID share and the *Content writing* count. This is a behaviour change, so Vlad says ok or not ok on the replay before the merge.
2. **Grouping per day and initiative** (SER-2218), on top of step 1: no Vlad rows under 5 minutes on a full month's invoice, totals unchanged.
3. **Month close** (SER-2218): after a fixed date, late approvals go to the next month or a correction note.
4. **PR #23**: incremental scan, explain why nothing is eligible, new dry run, then ok / not ok.
5. **Daily team check into the repo** (SER-2216), once the n8n webhook exists.
6. **November report for TST Prep** (SER-2217), after November is complete in Clockify.
7. **Housekeeping**: decide what to do with the stale `deployed` checkout and its August edits, and remove the two merged worktrees with their owner's agreement.

## Rules that stay in force

- Nothing is posted to or deleted from Clockify without Vlad's approval of that batch. Duplicates are marked, never deleted.
- Inference only through `deepseek-v4.1-flash:cloud`.
- Never roll back to `05d3e7f9`.
- Fixes that meet the four gates (a failing test that the fix turns green, full suite green, an independent review with no open correctness findings, canary exit 0) may be merged without asking. Behaviour changes need Vlad's ok on the result. Either way the agent does the merge and verifies the deploy; Vlad does not merge.
- Credentials are loaded only into the process that uses them and never printed.
- No customer emails or student data in issues, comments or descriptions.
