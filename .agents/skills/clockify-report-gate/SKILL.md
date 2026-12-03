---
name: clockify-report-gate
description: Validate Clockify reconciliation, billing, and posting-preparation reports before producing, reviewing, or publishing them.
---

# Clockify report gate

Run from the root of `automation-clockify-sync` before publishing a Clockify
report to Sheets, Slack, or a client deliverable.

```bash
python3 scripts/clockify_report_gate.py --input /private/segments.json \
  --routing routing.json --strict --report /private/gate-summary.json \
  --tabs-output /private/gated-tabs.json
```

Check exit code 0, `tab1_violations == 0`, `live_readback_complete == true`,
and equality of `seconds_input` and `seconds_tab1_plus_tab3`. Use the live
Clockify read for publication. `--clockify-snapshot` supports offline audit.

Use the generated approval rows. Each must have `gate_status == "PASS"` and
`gate_version == "v2-13rules"`. Keep exact segments and evidence in the
restricted detail tab. Keep failures and rule codes in quarantine. Re-run
the gate after correcting source evidence or canonical wording.

Segment input is a JSON array or equivalent CSV with `review_id`, `start`,
`end`, `client`, `project`, `tag`, `work_type`, `description`, and `source`.
Use timezone-aware, whole-second timestamps. Include `initiative` plus
`issue_link=needs-issue-link` when the work has no evidenced issue. For linked
work, provide `issue` and its source reference in `issue_evidence`. Supply
`source_title`, `technical_detail`, and `is_meeting` from source evidence
where available.

For JSON with a verified active Multica catalog, pass `issue_candidates` with
`issue`, `client`, `title`, `active`, and `activity_date`. A unique matching
candidate within 14 days is shown for review. Keep `needs-issue-link` until
evidence establishes the link.

The Sheets publisher uses the same gate with a fresh live readback. Preview
with `scripts/clockify_sheet_publish.py --consolidated-report <segments.json>
--spreadsheet-id <id>`. The protected tabs use their fixed report titles.
Live publication requires the existing write authorization and `--enable-write`.
