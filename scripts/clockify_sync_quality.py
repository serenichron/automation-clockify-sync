#!/usr/bin/env python3
"""Read-only quality gate for Clockify reconciliation proposals.

The quality gate never updates Google Sheets, Clockify, Multica, or any other
external system. It writes only ``quality_report.json`` in the selected run
directory unless ``--dry-run`` is used.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

try:
    from scripts import caveman_renderer, evidence_ledger
except ModuleNotFoundError:
    import caveman_renderer  # type: ignore[no-redef]
    import evidence_ledger  # type: ignore[no-redef]

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "runs"
BUCHAREST = dt.timezone(dt.timedelta(hours=3))


def load_json(path: Path) -> Any:
    return json.loads(path.read_text())


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n")


def find_run(run_id: str, runs_root: Path = RUNS) -> Path:
    if run_id == "latest":
        runs = sorted(p for p in runs_root.iterdir() if p.is_dir())
        if not runs:
            raise FileNotFoundError(f"No runs found in {runs_root}")
        return runs[-1]
    path = runs_root / run_id
    if not path.is_dir():
        raise FileNotFoundError(f"Run {run_id} not found in {runs_root}")
    return path


def get_enriched_context(run_dir: Path) -> dict[str, list[dict[str, Any]]]:
    path = run_dir / "evidence" / "enriched-context.json"
    if not path.exists():
        return {"claude_contexts": [], "hermes_contexts": [], "codex_contexts": []}
    result = load_json(path)
    result.setdefault("claude_contexts", [])
    result.setdefault("hermes_contexts", [])
    result.setdefault("codex_contexts", [])
    return result


def get_proposals(run_dir: Path) -> list[dict[str, Any]]:
    path = run_dir / "proposals.json"
    return load_json(path) if path.exists() else []


def get_routing(root: Path = ROOT) -> dict[str, Any]:
    path = root / "routing.json"
    return load_json(path) if path.exists() else {"session_routes": []}


def parse_timestamp(value: Any) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BUCHAREST)
    return parsed.astimezone(BUCHAREST)


def _provenance(proposal: dict[str, Any]) -> dict[str, Any]:
    provenance = dict(proposal.get("provenance") or {})
    nested_aliases = {
        "source_machine": "machine",
        "source_session_id": "session_id",
        "source_path": "path",
    }
    for source_key, canonical_key in nested_aliases.items():
        if provenance.get(source_key) and not provenance.get(canonical_key):
            provenance[canonical_key] = provenance[source_key]
    aliases = {
        "source_type": "source_type",
        "source_machine": "machine",
        "source_session_id": "session_id",
        "source_path": "path",
        "burst_start": "burst_start",
        "burst_end": "burst_end",
    }
    for proposal_key, provenance_key in aliases.items():
        if proposal.get(proposal_key) and not provenance.get(provenance_key):
            provenance[provenance_key] = proposal[proposal_key]
    provenance.setdefault("burst_start", proposal.get("start"))
    provenance.setdefault("burst_end", proposal.get("end"))
    return provenance


def _source_matches(context: dict[str, Any], source_type: str) -> bool:
    context_source = str(context.get("source", "")).lower()
    expected = {
        "claude": ("claude",),
        "codex": ("codex",),
        "hermes": ("hermes",),
        "hermes_legacy": ("hermes",),
    }.get(source_type.lower(), (source_type.lower(),))
    return any(token and token in context_source for token in expected)


def _context_overlap_seconds(
    context: dict[str, Any], start: dt.datetime | None, end: dt.datetime | None
) -> float:
    if not start or not end:
        return 0
    context_start = parse_timestamp(context.get("start"))
    context_end = parse_timestamp(context.get("end"))
    if not context_start or not context_end:
        timestamps = [
            parse_timestamp(message.get("_parsed_ts") or message.get("timestamp"))
            for message in context.get("user_messages", [])
        ]
        timestamps = [timestamp for timestamp in timestamps if timestamp]
        if not timestamps:
            return 0
        context_start, context_end = min(timestamps), max(timestamps)
    return max(0.0, (min(end, context_end) - max(start, context_start)).total_seconds())


def find_context_for_proposal(
    proposal: dict[str, Any], enriched: dict[str, list[dict[str, Any]]]
) -> dict[str, Any] | None:
    """Match context only by exact structured identity.

    Label-only fallback is intentionally forbidden: several sessions frequently
    share one repository label, and selecting the first such session caused
    unrelated descriptions to be copied into proposals.
    """

    provenance = _provenance(proposal)
    session_id = str(provenance.get("session_id") or "")
    source_type = str(provenance.get("source_type") or "")
    if not session_id or not source_type:
        return None

    contexts = [
        *enriched.get("claude_contexts", []),
        *enriched.get("hermes_contexts", []),
        *enriched.get("codex_contexts", []),
    ]
    exact = [
        context
        for context in contexts
        if str(context.get("session_id") or "") == session_id
        and _source_matches(context, source_type)
    ]
    if not exact:
        return None
    if len(exact) == 1:
        return exact[0]

    start = parse_timestamp(provenance.get("burst_start"))
    end = parse_timestamp(provenance.get("burst_end"))
    ranked = sorted(
        exact,
        key=lambda context: _context_overlap_seconds(context, start, end),
        reverse=True,
    )
    best_overlap = _context_overlap_seconds(ranked[0], start, end)
    if len(ranked) > 1 and best_overlap == _context_overlap_seconds(ranked[1], start, end):
        return None
    return ranked[0]


def _single_line(value: str, limit: int = 160) -> str:
    value = re.sub(r"\s+", " ", value).strip(" \t\r\n—-")
    if len(value) <= limit:
        return value
    shortened = value[: limit + 1].rsplit(" ", 1)[0]
    return f"{shortened}…"


def _plain_topic(value: str, limit: int = 120) -> str:
    value = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", value)
    value = re.sub(r"```(?:[A-Za-z0-9_+-]+)?", " ", value)
    value = re.sub(r"[`*_#]+", "", value)
    value = re.sub(r"\s*\|\s*", " / ", value)
    return _single_line(value, limit)


def _real_user_message(value: str) -> bool:
    lower = value.strip().lower()
    if not lower:
        return False
    prefixes = (
        "<command-",
        "<local-command-",
        "[tool_",
        "[image:",
        "[note:",
        "[your active task list",
        "/goal",
        "/review",
        "reply exactly ",
    )
    return not lower.startswith(prefixes)


def _messages_in_burst(
    proposal: dict[str, Any], context: dict[str, Any]
) -> list[dict[str, Any]]:
    provenance = _provenance(proposal)
    start = parse_timestamp(provenance.get("burst_start"))
    end = parse_timestamp(provenance.get("burst_end"))
    if not start or not end:
        return list(context.get("user_messages", []))
    # Include the response tail after the last user message without reaching the
    # next >30-minute burst.
    end = end + dt.timedelta(minutes=30)
    result = []
    for message in context.get("user_messages", []):
        timestamp = parse_timestamp(message.get("_parsed_ts") or message.get("timestamp"))
        if timestamp and start <= timestamp <= end:
            result.append(message)
    return result


def infer_work_from_context(
    proposal: dict[str, Any], context: dict[str, Any] | None
) -> str | None:
    if not context:
        return None
    messages = _messages_in_burst(proposal, context)
    real_messages = [
        message
        for message in messages
        if _real_user_message(str(message.get("user_message") or ""))
    ]
    if not real_messages:
        return None

    first = _single_line(str(real_messages[0].get("user_message") or ""), 140)
    # A bounded assistant response attached to the same user message is often a
    # better completion statement, but it remains only a suggestion for review.
    response = _single_line(str(real_messages[-1].get("next_assistant") or ""), 140)
    if response and len(response) > 20 and not response.lower().startswith(("failed ", "error ")):
        return response
    return first or None


def _reviewable_description_topic(description: str) -> str | None:
    """Recover a useful row-local topic without removing the review gate."""
    heading = re.search(
        r"(?i)(?:#{1,6}\s*)?\b(?:goal|task|objective)\s*:\s*"
        r"(.+?)(?=\s+(?:\*\*|__)|[\r\n]|$)",
        description,
    )
    if not heading:
        heading = re.search(
            r"(?i)(?:^|\s)/goal\s+(.+?)(?=[.\r\n]|$)", description
        )
    if heading:
        return _plain_topic(heading.group(1).strip(" :-"), 120)

    topic = description.split(" — ", 1)[-1]
    topic = topic.replace("[NEEDS REVIEW]", "", 1).strip(" :-")
    topic = re.sub(
        r"(?i)^(?:done|completed|fixed)\s*[.!:—-]+\s*", "", topic
    )
    topic = _plain_topic(topic, 120)
    if len(topic) < 20:
        return None
    if topic.lower().startswith(("unlabeled session", "here it is")):
        return None
    return topic


def _route_for_proposal(
    proposal: dict[str, Any], routes: list[dict[str, Any]]
) -> dict[str, Any] | None:
    matches = _routes_for_proposal(proposal, routes)
    return matches[0] if matches else None


def _routes_for_proposal(
    proposal: dict[str, Any], routes: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    label = str(proposal.get("source_label") or "").lower()
    project = str(proposal.get("client_project") or "").lower()
    project_suffix = str(proposal.get("clockify_project_suffix") or "")

    # Stable routed identity must win over fuzzy source-label text. Meeting
    # titles can mention Serenichron even when the routed Clockify project is a
    # client project (for example, "Serenichron × Lens of Alex").
    if project_suffix:
        matched = [
            route
            for route in routes
            if str(route.get("project_suffix") or "") == project_suffix
        ]
        if matched:
            return matched

    if project:
        matched = [
            route
            for route in routes
            if str(route.get("project_name") or "").lower() == project
        ]
        if matched:
            return matched

    return [
        route
        for route in routes
        if (pattern := str(route.get("pattern") or "").lower())
        and (pattern in label or pattern in project)
    ]


def _quality_routes(routing: dict[str, Any]) -> list[dict[str, Any]]:
    routes = [
        *routing.get("session_routes", []),
        *routing.get("meeting_routes", []),
    ]
    for lifecycle in routing.get("client_lifecycle_routes", []):
        if not isinstance(lifecycle, dict):
            continue
        activation = lifecycle.get("activation")
        if isinstance(activation, dict) and isinstance(activation.get("route"), dict):
            routes.append(activation["route"])
    expanded = [dict(route) for route in routes if isinstance(route, dict)]
    for override in routing.get("prefix_overrides", []):
        if not isinstance(override, dict):
            continue
        project_prefix = str(override.get("project_name_prefix") or "").casefold()
        alias = str(override.get("prefix") or "").strip()
        if not project_prefix or not alias:
            continue
        for route in routes:
            if not isinstance(route, dict):
                continue
            project = str(route.get("project_name") or "")
            if project.casefold().startswith(project_prefix):
                expanded.append({**route, "prefix": alias})
    return expanded


def check_prefix_match(
    proposal: dict[str, Any], routes: list[dict[str, Any]]
) -> str | None:
    matched = _routes_for_proposal(proposal, routes)
    if not matched:
        return None
    expected = sorted({str(route.get("prefix") or "SC") for route in matched})
    description = str(proposal.get("description") or "")
    if description and not description.startswith("[NEEDS REVIEW]"):
        actual = description.split(" — ", 1)[0]
        if actual not in expected:
            expectation = (
                f"'{expected[0]}'"
                if len(expected) == 1
                else "one of " + ", ".join(f"'{prefix}'" for prefix in expected)
            )
            return f"Prefix mismatch: expected {expectation}, found '{actual}'"
    return None


def _recorded_attendance_contract(proposal: dict[str, Any]) -> bool:
    """Allow factual source attendance, never an unreviewed semantic outcome."""
    provenance = _provenance(proposal)
    title = provenance.get("recorded_meeting_title")
    description = proposal.get("description")
    start, end = parse_timestamp(proposal.get("start")), parse_timestamp(proposal.get("end"))
    source_start = parse_timestamp(provenance.get("recorded_meeting_start"))
    source_end = parse_timestamp(provenance.get("recorded_meeting_end"))
    evidence_ids = provenance.get("evidence_ids")
    warnings = proposal.get("review_warnings") or []
    return bool(
        provenance.get("source_type") == "recorded_meeting"
        and provenance.get("semantic_fallback") is True
        and re.fullmatch(r"cm-[a-f0-9]{64}", str(provenance.get("canonical_meeting_id") or ""))
        and isinstance(title, str) and title and title == title.strip()
        and not any(character in title for character in "\r\n\t")
        and proposal.get("source_label") == title
        and isinstance(description, str)
        and (re.fullmatch(r"[A-Za-z][A-Za-z0-9 &-]{0,24} — Attended " + re.escape(title), description)
             or (proposal.get("invoice_editorial") and re.fullmatch(
                 r"[A-Za-z][A-Za-z0-9 &-]{0,24} — Client meeting: attended the meeting(?: \[SER-[1-9]\d*\])?",
                 description)))
        and isinstance(evidence_ids, list) and evidence_ids
        and all(re.fullmatch(r"ev-[a-f0-9]{64}", str(value)) for value in evidence_ids)
        and proposal.get("source") == [f"evidence:{value}" for value in evidence_ids]
        and start and end and source_start and source_end
        and source_start <= start < end <= source_end
        and [warning for warning in warnings if isinstance(warning, dict) and warning.get("type") == "semantic_meeting_fallback"] == [{
            "type": "semantic_meeting_fallback",
            "reason": "No usable semantic activity; recorded attendance only, no outcome inferred.",
        }]
        and not any(provenance.get(field) for field in (
            "analyzer_model", "semantic_reviewer_model", "semantic_reviewer_revision",
            "review_prompt_version", "prompt_version",
        ))
    )


def review_proposal(
    proposal: dict[str, Any],
    enriched: dict[str, list[dict[str, Any]]],
    routes: list[dict[str, Any]],
) -> dict[str, Any]:
    issues: list[str] = []
    suggestions: list[str] = []
    improved_description = None
    description = str(proposal.get("description") or "")
    flash_reviewed = bool(_provenance(proposal).get("semantic_reviewer_model"))
    recorded_attendance = _recorded_attendance_contract(proposal)
    if _provenance(proposal).get("source_type") == "recorded_meeting" and not recorded_attendance:
        issues.append("Recorded attendance fallback contract is invalid")

    unresolved_warning = {
        "type": "unresolved_routing",
        "disposition": "unresolved-routing",
        "reason_code": "no_deterministic_route",
    }
    warnings = proposal.get("review_warnings")
    unresolved_warnings = (
        [warning for warning in warnings if isinstance(warning, dict) and warning.get("type") == "unresolved_routing"]
        if isinstance(warnings, list)
        else []
    )
    has_unresolved_contract = (
        proposal.get("client_project") == ""
        or "routing_disposition" in proposal
        or bool(unresolved_warnings)
    )
    if has_unresolved_contract and not (
        proposal.get("client_project") == ""
        and proposal.get("clockify_project_suffix") == ""
        and proposal.get("tag_suffixes") == []
        and proposal.get("tag_names") == []
        and proposal.get("billable") is False
        and proposal.get("routing_disposition") == "unresolved-routing"
        and unresolved_warnings == [unresolved_warning]
    ):
        issues.append("Unresolved routing contract is invalid")

    if "invoice_editorial" in proposal:
        from scripts import clockify_client_editorial
        try:
            clockify_client_editorial.validate_row(proposal)
        except caveman_renderer.CavemanValidationError as exc:
            issues.append(f"Invoice description validation failed: {exc}")
    if proposal.get("allocation_mode") == "non_overlapping_v1":
        if not recorded_attendance and "invoice_editorial" not in proposal:
            try:
                caveman_renderer.validate_description(description)
            except caveman_renderer.CavemanValidationError as exc:
                message = f"Caveman description advisory: {exc}"
                if flash_reviewed:
                    suggestions.append(message)
                else:
                    issues.append(message)
        if not proposal.get("activity_id") or not proposal.get("workstream_id"):
            issues.append("Semantic proposal lacks stable activity/workstream identity")
        provenance_ids = (_provenance(proposal).get("evidence_ids") or [])
        if not provenance_ids:
            issues.append("Semantic proposal lacks cited evidence IDs")
        if not proposal.get("review_activity_key") or not proposal.get("allocation_segment"):
            issues.append("Semantic proposal lacks durable activity/segment identity")
        if proposal.get("rendered_description") != description:
            issues.append("Structured rendered_description does not match description")

    prefix_warning = check_prefix_match(proposal, routes)
    if prefix_warning:
        issues.append(prefix_warning)

    context = None
    if "[NEEDS REVIEW]" in description:
        context = find_context_for_proposal(proposal, enriched)
        inferred = _reviewable_description_topic(description)
        if not inferred:
            inferred = infer_work_from_context(proposal, context)
        if inferred:
            route = _route_for_proposal(proposal, routes) or {}
            improved_description = f"{route.get('prefix', 'SC')} — {_single_line(inferred, 120)}"
            suggestions.append(f"Review row-specific suggestion: {improved_description}")
        elif not _provenance(proposal).get("session_id"):
            issues.append("Missing structured session provenance; context inference disabled")
        else:
            issues.append("No exact row-specific context available to infer work")

    if any(token in description for token in ("/goal", "/review", "<command-")):
        issues.append("Description contains raw command text instead of a work summary")
    lower_description = description.casefold()
    if any(
        token in lower_description
        for token in (
            "you've hit your session limit",
            "you’ve hit your session limit",
            "you're out of usage credits",
            "you’re out of usage credits",
            "reply with exactly ",
            "permissions instructions",
        )
    ):
        issues.append("Description contains runtime or injected system noise")
    if "\n" in description:
        issues.append("Description is not single-line")
    if len(description) > 180:
        if flash_reviewed:
            suggestions.append("Description exceeds 180 characters")
        else:
            issues.append("Description exceeds 180 characters")
    start = parse_timestamp(proposal.get("start"))
    end = parse_timestamp(proposal.get("end"))
    if not start or not end or end <= start:
        issues.append("Proposal has an invalid or empty time window")
    else:
        try:
            duration = int(proposal.get("duration_minutes"))
        except (TypeError, ValueError):
            duration = 0
        wall_minutes = int((end - start).total_seconds() / 60)
        positive_recorded_seconds = (
            recorded_attendance
            and type(proposal.get("duration_seconds")) is int
            and proposal["duration_seconds"] == int((end - start).total_seconds())
            and duration == wall_minutes
        )
        if (recorded_attendance and not positive_recorded_seconds) or (
            not recorded_attendance and (duration <= 0 or duration > wall_minutes)
        ):
            issues.append("Proposal duration is invalid for its time window")

    return {
        "id": proposal.get("id"),
        "candidate_key": proposal.get("candidate_key"),
        "description": description,
        "context_match": str(context.get("session_id")) if context else None,
        "issues": issues,
        "suggestions": suggestions,
        "improved_description": improved_description,
        "has_issues": bool(issues),
        "has_suggestion": improved_description is not None,
    }


def _recorded_description_group_is_one_event(rows: list[dict[str, Any]]) -> bool:
    if len(rows) == 1:
        return True
    activity_ids = {str(row.get("activity_id") or "") for row in rows}
    review_keys = {str(row.get("review_activity_key") or "") for row in rows}
    segments = [row.get("allocation_segment") for row in rows]
    source_spans = {
        (
            parse_timestamp(_provenance(row).get("recorded_meeting_start")),
            parse_timestamp(_provenance(row).get("recorded_meeting_end")),
        )
        for row in rows
    }
    windows = [(parse_timestamp(row.get("start")), parse_timestamp(row.get("end"))) for row in rows]
    if (
        len(activity_ids) != 1 or "" in activity_ids
        or len(review_keys) != 1 or "" in review_keys
        or any(row.get("allocation_mode") != "non_overlapping_v1" for row in rows)
        or any(type(segment) is not int or segment < 1 for segment in segments)
        or len(set(segments)) != len(rows)
        or len(source_spans) != 1
        or not all(start and end and start < end for start, end in windows)
    ):
        return False
    ordered = sorted(windows)
    return all(left[1] <= right[0] for left, right in zip(ordered, ordered[1:]))


def find_duplicate_descriptions(proposals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    descriptions: dict[str, list[dict[str, Any]]] = {}
    for proposal in proposals:
        description = _single_line(str(proposal.get("description") or ""), 1000)
        if description:
            descriptions.setdefault(description, []).append(proposal)
    duplicates = []
    for description, rows in descriptions.items():
        if len(rows) <= 1:
            continue
        recorded_meetings = [
            _provenance(row).get("source_type") == "recorded_meeting" for row in rows
        ]
        if all(recorded_meetings) and all(_recorded_attendance_contract(row) for row in rows):
            by_meeting: dict[str, list[dict[str, Any]]] = {}
            for row in rows:
                by_meeting.setdefault(_provenance(row)["canonical_meeting_id"], []).append(row)
            if all(_recorded_description_group_is_one_event(group) for group in by_meeting.values()):
                # Generic attendance titles may describe distinct recordings;
                # one recording may retain non-overlapping allocation segments.
                continue
        activity_ids = {str(row.get("activity_id") or "") for row in rows}
        if len(activity_ids) == 1 and "" not in activity_ids and not any(recorded_meetings):
            # One semantic activity may need multiple non-overlapping Clockify
            # segments. Reusing its deterministic description is intentional.
            continue
        duplicates.append(
            {
                "row_ids": [str(row.get("id")) for row in rows],
                "description": description,
            }
        )
    return duplicates


def _declares_exact_proposal_overlap(
    proposal: dict[str, Any],
    counterpart: dict[str, Any],
    overlap_start: dt.datetime,
    overlap_end: dt.datetime,
) -> bool:
    """Accept only the pipeline's exact, privacy-bounded overlap warning."""
    warnings = proposal.get("review_warnings")
    if not isinstance(warnings, list):
        return False
    counterpart_id = str(counterpart.get("candidate_key") or "")
    if not re.fullmatch(r"wks-[a-f0-9]{24}", counterpart_id):
        return False
    required = {
        "type", "counterpart_id", "overlap_start", "overlap_end",
        "overlap_duration_seconds",
    }
    allowed = required | {"counterpart_project_suffix"}
    elapsed = (overlap_end - overlap_start).total_seconds()
    if not elapsed.is_integer() or elapsed <= 0:
        return False
    for warning in warnings:
        if not isinstance(warning, dict) or set(warning) - allowed or required - set(warning):
            continue
        if warning.get("type") not in {
            "meeting_proposal_overlap", "review_proposal_overlap",
        }:
            continue
        if warning.get("counterpart_id") != counterpart_id:
            continue
        start = parse_timestamp(warning.get("overlap_start"))
        end = parse_timestamp(warning.get("overlap_end"))
        if start != overlap_start or end != overlap_end:
            continue
        duration = warning.get("overlap_duration_seconds")
        if type(duration) is int and duration == int(elapsed):
            return True
    return False


def _declares_exact_existing_overlap(
    proposal: dict[str, Any],
    entry: dict[str, Any],
    entry_index: int,
    overlap_start: dt.datetime,
    overlap_end: dt.datetime,
) -> bool:
    """Accept only the pipeline's exact warning for fixed Clockify time."""
    warnings = proposal.get("review_warnings")
    if not isinstance(warnings, list):
        return False
    required = {
        "type", "counterpart_id", "overlap_start", "overlap_end",
        "overlap_duration_seconds",
    }
    allowed = required | {"counterpart_project_suffix"}
    elapsed = (overlap_end - overlap_start).total_seconds()
    if not elapsed.is_integer() or elapsed <= 0:
        return False
    entry_id = evidence_ledger._snapshot_event(
        "clockify", entry, entry_index
    ).evidence_id
    entry_suffix = entry.get("project_id_suffix")
    for warning in warnings:
        if not isinstance(warning, dict) or set(warning) - allowed or required - set(warning):
            continue
        if warning.get("type") != "existing_clockify_overlap":
            continue
        if warning.get("counterpart_id") != entry_id:
            continue
        warning_suffix = warning.get("counterpart_project_suffix")
        if entry_suffix and warning_suffix != entry_suffix:
            continue
        start = parse_timestamp(warning.get("overlap_start"))
        end = parse_timestamp(warning.get("overlap_end"))
        if start != overlap_start or end != overlap_end:
            continue
        duration = warning.get("overlap_duration_seconds")
        if type(duration) is int and duration == int(elapsed):
            return True
    return False


def find_time_overlaps(
    proposals: list[dict[str, Any]], existing: list[dict[str, Any]] | None = None
) -> list[dict[str, str]]:
    intervals = []
    for proposal in proposals:
        start = parse_timestamp(proposal.get("start"))
        end = parse_timestamp(proposal.get("end"))
        if start and end and end > start:
            intervals.append(
                (start, end, str(proposal.get("id")), "proposal", proposal, None)
            )
    for index, entry in enumerate(existing or [], 1):
        start = parse_timestamp(entry.get("start"))
        end = parse_timestamp(entry.get("end"))
        if start and end and end > start:
            intervals.append(
                (start, end, f"existing-{index}", "existing_clockify", entry, index)
            )
    intervals.sort(key=lambda row: (row[0], row[1], row[2]))
    overlaps = []
    for index, left in enumerate(intervals):
        for right in intervals[index + 1 :]:
            if right[0] >= left[1]:
                break
            if left[0] < right[1] and right[0] < left[1]:
                # Existing Clockify entries can overlap each other historically;
                # the new process owns only conflicts involving a proposal.
                if left[3] == right[3] == "existing_clockify":
                    continue
                overlap_start = max(left[0], right[0])
                overlap_end = min(left[1], right[1])
                if left[3] == right[3] == "proposal" and (
                    _declares_exact_proposal_overlap(
                        left[4], right[4], overlap_start, overlap_end
                    )
                    or _declares_exact_proposal_overlap(
                        right[4], left[4], overlap_start, overlap_end
                    )
                ):
                    continue
                # Evidence overlapping fixed Clockify time stays reviewable when
                # the proposal carries the exact warning the reviewer will see.
                if {left[3], right[3]} == {"proposal", "existing_clockify"}:
                    proposal_row, entry, entry_index = (
                        (left[4], right[4], right[5])
                        if left[3] == "proposal"
                        else (right[4], left[4], left[5])
                    )
                    if _declares_exact_existing_overlap(
                        proposal_row, entry, entry_index, overlap_start, overlap_end
                    ):
                        continue
                overlaps.append({"left": left[2], "right": right[2]})
    return overlaps


def find_duplicate_candidate_keys(
    proposals: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    keys: dict[str, list[str]] = {}
    for proposal in proposals:
        key = str(proposal.get("candidate_key") or "")
        if key:
            keys.setdefault(key, []).append(str(proposal.get("id")))
    return [
        {"candidate_key": key, "row_ids": row_ids}
        for key, row_ids in sorted(keys.items())
        if len(row_ids) > 1
    ]


def suggest_route_improvements(
    proposals: list[dict[str, Any]], routes: list[dict[str, Any]]
) -> list[str]:
    suggestions = []
    existing_patterns = {str(route.get("pattern") or "").lower() for route in routes}
    label_counts: dict[str, int] = {}
    for proposal in proposals:
        label = str(proposal.get("source_label") or "")
        if label and label.lower() not in existing_patterns:
            label_counts[label] = label_counts.get(label, 0) + 1
    for label, count in sorted(label_counts.items(), key=lambda item: (-item[1], item[0])):
        if count >= 3:
            suggestions.append(
                f"Label '{label}' appears {count} times with no exact route pattern"
            )
    return suggestions


def build_report(
    run_id: str,
    proposals: list[dict[str, Any]],
    enriched: dict[str, list[dict[str, Any]]],
    routes: list[dict[str, Any]],
    *,
    existing: list[dict[str, Any]] | None = None,
    accounting: dict[str, Any] | None = None,
) -> dict[str, Any]:
    reviews = [review_proposal(proposal, enriched, routes) for proposal in proposals]
    duplicates = find_duplicate_descriptions(proposals)
    duplicate_keys = find_duplicate_candidate_keys(proposals)
    missing_keys = [
        str(proposal.get("id"))
        for proposal in proposals
        if not proposal.get("candidate_key")
    ]
    missing_provenance = [
        str(proposal.get("id"))
        for proposal in proposals
        if not _provenance(proposal).get("session_id")
        and str(_provenance(proposal).get("source_type") or "") != "fathom"
    ]
    needs_review = sum("[NEEDS REVIEW]" in str(p.get("description") or "") for p in proposals)
    issue_count = sum(bool(review["issues"]) for review in reviews)
    time_overlaps = find_time_overlaps(proposals, existing)
    accounting_issues = []
    if accounting is not None:
        if accounting.get("allocation_mode") != "non_overlapping_v1":
            accounting_issues.append("Missing strict non-overlapping allocation mode")
        if accounting.get("external_writes") is not False:
            accounting_issues.append("Work-accounting stage did not prove external_writes=false")
        if not accounting.get("ledger_manifest", {}).get("manifest_id"):
            accounting_issues.append("Work-accounting result lacks a validated ledger manifest")
        regression = accounting.get("correction_regression")
        if isinstance(regression, dict):
            results = regression.get("results", [])
            skipped_targets = {
                (row.get("activity_id"), row.get("evidence_fingerprint"))
                for row in results
                if row.get("decision") == "skip" and row.get("status") == "pass"
                and row.get("activity_id") and row.get("evidence_fingerprint")
            }
            applied_skip_cases = {
                (row.get("id"), row.get("evidence_fingerprint"), case_id)
                for row in accounting.get("skipped", [])
                if row.get("reason") == "preserved evidence-bound skip decision"
                and not any(p.get("activity_id") == row.get("id") for p in proposals)
                for case_id in row.get("regression_case_ids", [])
            }
            failed = [row for row in results if row.get("status") == "fail"]
            # An explicit evidence-bound skip can intentionally retire an older
            # presence expectation. It cannot excuse a changed route or duration.
            unresolved = [row for row in failed if not (
                (row.get("failures") == ["reviewed activity is missing"]
                 and (row.get("activity_id"), row.get("evidence_fingerprint")) in skipped_targets)
                # Accounting applies approved skips after evaluating its saved
                # regression cases. Check the final effect, not the stale flag.
                or (row.get("decision") == "skip"
                    and row.get("failures") == ["previously skipped activity reappeared"]
                    and (row.get("activity_id"), row.get("evidence_fingerprint"),
                         row.get("regression_case_id")) in applied_skip_cases)
            )]
            if unresolved or regression.get("summary", {}).get("fail", 0) > len(failed):
                accounting_issues.append("Previously reviewed corrections failed regression checks")

    if (
        missing_keys
        or missing_provenance
        or issue_count
        or duplicates
        or duplicate_keys
        or time_overlaps
        or accounting_issues
    ):
        status = "blocked"
    elif needs_review:
        status = "review_required"
    else:
        status = "pass"

    return {
        "schema_version": 2,
        "run_id": run_id,
        "status": status,
        "external_writes": False,
        "summary": {
            "total_proposals": len(proposals),
            "needs_review": needs_review,
            "inferred_suggestions": sum(bool(r["improved_description"]) for r in reviews),
            "rows_with_issues": issue_count,
            "duplicate_description_groups": len(duplicates),
            "duplicate_candidate_key_groups": len(duplicate_keys),
            "missing_candidate_keys": len(missing_keys),
            "missing_structured_provenance": len(missing_provenance),
            "time_overlap_conflicts": len(time_overlaps),
            "accounting_contract_issues": len(accounting_issues),
        },
        "missing_candidate_key_rows": missing_keys,
        "missing_provenance_rows": missing_provenance,
        "duplicate_descriptions": duplicates,
        "duplicate_candidate_keys": duplicate_keys,
        "time_overlaps": time_overlaps,
        "accounting_contract_issues": accounting_issues,
        "route_improvement_suggestions": suggest_route_improvements(proposals, routes),
        "reviews": reviews,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id", help="Run directory name or 'latest'")
    parser.add_argument("--runs-root", type=Path, default=RUNS)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--routing", type=Path)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the quality report without writing quality_report.json",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 2 unless the quality status is pass",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        run_dir = find_run(args.run_id, args.runs_root)
    except FileNotFoundError as exc:
        print(exc)
        return 1

    proposals = get_proposals(run_dir)
    enriched = get_enriched_context(run_dir)
    routing = load_json(args.routing) if args.routing is not None else get_routing(args.root)
    routes = _quality_routes(routing)
    clockify_path = run_dir / "evidence" / "clockify-existing.json"
    existing_document = load_json(clockify_path) if clockify_path.exists() else {}
    existing = existing_document.get("entries", []) if isinstance(existing_document, dict) else []
    accounting_path = run_dir / "work-accounting-result.json"
    accounting = load_json(accounting_path) if accounting_path.exists() else None
    report = build_report(
        run_dir.name,
        proposals,
        enriched,
        routes,
        existing=existing,
        accounting=accounting,
    )

    if not args.dry_run:
        report_path = run_dir / "quality_report.json"
        write_json(report_path, report)
        print(f"Quality report written to {report_path}")
    print(json.dumps({"run_id": run_dir.name, **report["summary"], "status": report["status"]}))
    if args.strict and report["status"] != "pass":
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
