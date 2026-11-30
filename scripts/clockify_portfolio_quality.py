#!/usr/bin/env python3
"""Audit immutable-evidence and allocation integrity of a portfolio review.

The audit is deliberately read-only.  It identifies wording rows that need the
separate Flash repair stage, but never changes their descriptions itself.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import re
import statistics
import sys
from typing import Any, Mapping, Sequence

try:
    from scripts import (
        caveman_renderer,
        evidence_ledger,
        meeting_reconciliation,
        work_accounting_pipeline,
    )
except ImportError:  # pragma: no cover - direct execution fallback
    import caveman_renderer  # type: ignore[no-redef]
    import evidence_ledger  # type: ignore[no-redef]
    import meeting_reconciliation  # type: ignore[no-redef]
    import work_accounting_pipeline  # type: ignore[no-redef]


# Exact (model, revision) releases; keep in sync with semantic_analyzer.
APPROVED_FLASH_ROUTES = frozenset({
    ("deepseek-v4.1-flash:cloud", "e04da138d31e0c9468e982e1ae9503d06cb7e170caa16a90c17d931c4aa140f8"),
    ("deepseek-v4-flash:cloud", "6ca9e29c41ded618e527ee40e305ed5e4d8319b571d5b6695a30e1df65f103cc"),
    ("deepseek-v4-flash:0731-cloud", "6ca9e29c41ded618e527ee40e305ed5e4d8319b571d5b6695a30e1df65f103cc"),
})

# Current release for newly produced documents.
REQUIRED_MODEL = "deepseek-v4.1-flash:cloud"
REQUIRED_REVISION = "e04da138d31e0c9468e982e1ae9503d06cb7e170caa16a90c17d931c4aa140f8"


def is_approved_flash_route(model: Any, revision: Any) -> bool:
    return (model, revision) in APPROVED_FLASH_ROUTES
_PREFIX_RE = re.compile(r"^([A-Za-z][A-Za-z0-9 &-]{0,24}) — ")


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, value: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _parse(value: Any) -> dt.datetime:
    return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _positive_minutes(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None
    return minutes if minutes > 0 else None


def _nonnegative_minutes(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None
    return minutes if minutes >= 0 else None


def _positive_seconds(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _nonnegative_seconds(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _review_range(document: Mapping[str, Any]) -> tuple[dt.date, dt.date] | None:
    source = document.get("range")
    if not isinstance(source, Mapping):
        return None
    try:
        since = dt.date.fromisoformat(str(source.get("since") or ""))
        until = dt.date.fromisoformat(str(source.get("until") or ""))
    except ValueError:
        return None
    return (since, until) if since <= until else None


def _validated_ledger(ledger_document: Mapping[str, Any] | None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return immutable ledger events or reject anything not digest-bound."""
    if not isinstance(ledger_document, Mapping):
        raise ValueError("immutable evidence ledger is required")
    if ledger_document.get("schema_version") != evidence_ledger.SCHEMA_VERSION:
        raise ValueError("unsupported evidence ledger schema")
    raw_events = ledger_document.get("events")
    manifest_document = ledger_document.get("manifest")
    if not isinstance(raw_events, list) or not isinstance(manifest_document, Mapping):
        raise ValueError("evidence ledger requires manifest and event list")
    if not all(isinstance(event, Mapping) for event in raw_events):
        raise ValueError("evidence ledger events must be objects")
    events = [evidence_ledger.EvidenceEvent.from_document(event) for event in raw_events]
    ids = [event.evidence_id for event in events]
    if len(ids) != len(set(ids)):
        raise ValueError("evidence ledger contains duplicate evidence IDs")
    candidate_manifest = evidence_ledger.LedgerManifest.from_document(manifest_document)
    immutable = evidence_ledger.EvidenceLedger(
        tuple(events), candidate_manifest.source_inventory, candidate_manifest.timezone,
        candidate_manifest.member_identities,
    )
    immutable.validate(candidate_manifest)
    return [event.document() for event in immutable.events], immutable.manifest.document()


def _event_interval(event: Mapping[str, Any]) -> tuple[dt.datetime, dt.datetime] | None:
    """Use accounting's Bucharest-normalized source span contract."""
    start, end = work_accounting_pipeline._span(event)
    if start is None or end is None:
        return None
    return (start, end) if end > start else None


def _covers(pool: Sequence[tuple[dt.datetime, dt.datetime]], start: dt.datetime, end: dt.datetime) -> bool:
    """Return whether contiguous authoritative proposal time covers a segment."""
    cursor = start
    for pool_start, pool_end in sorted(pool):
        if pool_end <= cursor:
            continue
        if pool_start > cursor:
            return False
        cursor = max(cursor, pool_end)
        if cursor >= end:
            return True
    return False


def _coverage_exclusion(coverage: dict[str, Any], evidence_id: str, reason: str) -> None:
    coverage["excluded"] += 1
    coverage["excluded_by_reason"][reason] = coverage["excluded_by_reason"].get(reason, 0) + 1
    coverage["excluded_evidence"].append({"evidence_id": evidence_id, "reason": reason})


def _reconciled_by_existing_clockify(
    meeting: meeting_reconciliation.CanonicalMeeting,
    meeting_events: Sequence[Mapping[str, Any]],
    clockify_blocks: Sequence[Mapping[str, Any]],
) -> bool:
    """Reconcile only one exact canonical or derived cross-source identity."""
    try:
        start, end = _parse(meeting.start), _parse(meeting.end)
    except (TypeError, ValueError):
        return False
    overlapping = [
        block for block in clockify_blocks
        if work_accounting_pipeline._overlap_ratio(start, end, block["start"], block["end"]) > 0
    ]
    matching = [
        block for block in overlapping
        if work_accounting_pipeline._meeting_matches_existing_block(
            meeting,
            {"events": list(meeting_events)},
            start,
            end,
            block,
        )
    ]
    return len(matching) == 1


def _accounted_recording_ids(document: Mapping[str, Any]) -> tuple[set[str], list[dict[str, Any]]]:
    accounted: set[str] = set()
    issues: list[dict[str, Any]] = []
    for collection in ("exceptions", "omissions"):
        entries = document.get(collection, [])
        if not isinstance(entries, list):
            issues.append({"reason": f"{collection} must be a list"})
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                issues.append({"reason": f"{collection} contains a non-object entry"})
                continue
            evidence_ids = entry.get("evidence_ids")
            reason = str(entry.get("reason") or "").strip()
            if not isinstance(evidence_ids, list):
                continue
            if not reason:
                issues.append({"reason": f"{collection} evidence account has no reason"})
                continue
            for evidence_id in evidence_ids:
                value = str(evidence_id or "")
                if value:
                    accounted.add(value)
    return accounted, issues


# Existing Fathom-only review artifacts are immutable inputs. Keep this name as
# a read-only compatibility alias while all new coverage uses canonical IDs.
def _accounted_fathom_ids(document: Mapping[str, Any]) -> tuple[set[str], list[dict[str, Any]]]:
    return _accounted_recording_ids(document)


def _routing_taxonomy(routing: Mapping[str, Any] | None) -> dict[tuple[str, tuple[str, ...]], set[str]]:
    """Map exact project/tag selections to their allowed rendered prefixes."""
    if not isinstance(routing, Mapping):
        raise ValueError("canonical routing taxonomy is required")
    result: dict[tuple[str, tuple[str, ...]], set[str]] = {}
    for section in ("session_routes", "meeting_routes"):
        routes = routing.get(section, [])
        if not isinstance(routes, list):
            raise ValueError(f"routing {section} must be a list")
        for route in routes:
            if not isinstance(route, Mapping):
                raise ValueError("routing entry must be an object")
            project = str(route.get("project_name") or "").strip()
            prefix = str(route.get("prefix") or "").strip()
            raw_tags = route.get("tag_names")
            if not project or not prefix or not isinstance(raw_tags, list):
                continue
            tags = tuple(sorted(str(tag).strip() for tag in raw_tags if str(tag).strip()))
            if not tags:
                continue
            result.setdefault((project, tags), set()).add(prefix)
    for override in routing.get("prefix_overrides", []):
        if not isinstance(override, Mapping):
            raise ValueError("routing prefix override must be an object")
        project_prefix = str(override.get("project_name_prefix") or "").casefold()
        prefix = str(override.get("prefix") or "").strip()
        if not project_prefix or not prefix:
            continue
        for (project, _tags), allowed in result.items():
            if project.casefold().startswith(project_prefix):
                allowed.add(prefix)
    if not result:
        raise ValueError("canonical routing taxonomy has no usable routes")
    return result


def _row_route(row: Mapping[str, Any], review_id: str) -> tuple[str, tuple[str, ...], str] | None:
    project = str(row.get("client_project") or "").strip()
    raw_tags = row.get("tag_names")
    description = row.get("description")
    if not project or not isinstance(raw_tags, list) or not isinstance(description, str):
        return None
    tags = tuple(sorted(str(tag).strip() for tag in raw_tags if str(tag).strip()))
    match = _PREFIX_RE.match(description)
    if not tags or match is None:
        return None
    return project, tags, match.group(1)


def _proposal_routes_by_activity(
    source_proposals: Sequence[Mapping[str, Any]] | None,
) -> dict[str, set[tuple[str, tuple[str, ...]]]]:
    result: dict[str, set[tuple[str, tuple[str, ...]]]] = {}
    if source_proposals is None:
        return result
    for proposal in source_proposals:
        activity_id = str(proposal.get("activity_id") or "").strip()
        project = str(proposal.get("client_project") or "").strip()
        tags = proposal.get("tag_names")
        if not activity_id or not project or not isinstance(tags, list):
            continue
        normalized_tags = tuple(sorted(str(tag).strip() for tag in tags if str(tag).strip()))
        if normalized_tags:
            result.setdefault(activity_id, set()).add((project, normalized_tags))
    return result


def _is_zero_calendly_exclusion(
    details: Mapping[str, Any], source_events: Sequence[Mapping[str, Any]]
) -> bool:
    return (
        details.get("status") == "excluded"
        and not source_events
        and all(
            isinstance(details.get(key), int)
            and not isinstance(details.get(key), bool)
            and details.get(key) == 0
            for key in ("expected_count", "observed_count")
        )
    )


def _recording_source_inventory_issues(
    events: Sequence[Mapping[str, Any]],
    manifest: Mapping[str, Any],
    *,
    calendly_optional: bool = False,
) -> list[dict[str, Any]]:
    """Require complete inventories for every recording source actually present."""
    issues: list[dict[str, Any]] = []
    inventory = manifest.get("source_inventory")
    inventory = inventory if isinstance(inventory, Mapping) else {}
    for source in ("fathom", "calendly"):
        source_events = [event for event in events if event.get("source_type") == source]
        details = inventory.get(source)
        # An absent Calendly inventory is the pre-Calendly artifact shape. It
        # remains inspectable, but an advertised or represented source must
        # prove complete coverage before a new run can pass.
        if not isinstance(details, Mapping):
            if source_events:
                issues.append({"reason": f"{source.title()} source completeness cannot be proved"})
            continue
        if (
            source == "calendly"
            and calendly_optional
            and _is_zero_calendly_exclusion(details, source_events)
        ):
            continue
        if details.get("status") != "complete":
            issues.append({"reason": f"{source.title()} source completeness cannot be proved"})
            continue
        if (
            "expected_count" in details
            and "observed_count" in details
            and details["expected_count"] != details["observed_count"]
        ):
            issues.append({"reason": f"{source.title()} source expected and observed counts differ"})
            continue
        observed = details.get("observed_count")
        if isinstance(observed, int) and not isinstance(observed, bool) and observed != len(source_events):
            issues.append({"reason": f"{source.title()} source inventory does not match immutable ledger events"})
    return issues


def _recording_source_id(event: Mapping[str, Any]) -> str:
    source = str(event.get("source_type") or "")
    source_ref = event.get("source_ref")
    identifier = source_ref.get("source_id") if isinstance(source_ref, Mapping) else None
    return f"{source}:{identifier}" if source and identifier else ""


def canonical_recording_events(
    events: Sequence[Mapping[str, Any]], manifest: Mapping[str, Any]
) -> list[Mapping[str, Any]]:
    """Normalize local-minute Fathom spans using the immutable period timezone."""
    recordings = [
        event for event in events if event.get("source_type") in {"fathom", "calendly"}
    ]
    return meeting_reconciliation.normalize_ledger_recordings(recordings, manifest)


def _canonical_recordings(
    events: Sequence[Mapping[str, Any]], manifest: Mapping[str, Any],
) -> tuple[meeting_reconciliation.MeetingReconciliation, dict[str, Mapping[str, Any]]]:
    recording_events = [
        event for event in events if event.get("source_type") in {"fathom", "calendly"}
    ]
    source_events = {
        _recording_source_id(event): event
        for event in recording_events
    }
    if "" in source_events or len(source_events) != len(recording_events):
        raise meeting_reconciliation.MeetingReconciliationError(
            "recording source identity is missing or duplicated"
        )
    reconciliation_events = canonical_recording_events(recording_events, manifest)
    reconciliation = meeting_reconciliation.reconcile_meetings(
        [event for event in reconciliation_events if event.get("source_type") == "fathom"],
        [event for event in reconciliation_events if event.get("source_type") == "calendly"],
        vlad_identities=meeting_reconciliation.manifest_member_identities(manifest),
    )
    return reconciliation, source_events


def _recording_coverage_exclusion(
    coverage: dict[str, Any],
    meeting_id: str,
    evidence_ids: Sequence[str],
    reason: str,
) -> None:
    evidence_id = evidence_ids[0] if evidence_ids else meeting_id
    _coverage_exclusion(coverage, evidence_id, reason)
    item = coverage["excluded_evidence"][-1]
    item["canonical_meeting_id"] = meeting_id
    item["source_evidence_ids"] = list(evidence_ids)


def _recording_coverage(
    document: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    row_intervals_by_evidence: Mapping[str, Sequence[tuple[dt.datetime, dt.datetime]]],
    row_evidence_ids: set[str],
    review_range: tuple[dt.date, dt.date] | None,
    manifest: Mapping[str, Any],
    *,
    calendly_optional: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    coverage: dict[str, Any] = {
        "source_recordings": 0,
        "canonical_meetings": 0,
        "expected": 0,
        "represented": 0,
        "excluded": 0,
        "exceptions": 0,
        "missing": 0,
        "unverifiable": 0,
        "uncovered": 0,
        "missing_evidence_ids": [],
        "exception_evidence_ids": [],
        "excluded_by_reason": {},
        "excluded_evidence": [],
        "source_dispositions": {},
    }
    issues: list[dict[str, Any]] = []
    recording_events = [
        event for event in events if event.get("source_type") in {"fathom", "calendly"}
    ]
    coverage["source_recordings"] = len(recording_events)
    clockify_blocks = work_accounting_pipeline._existing_blocks(events)
    issues.extend(_recording_source_inventory_issues(
        events, manifest, calendly_optional=calendly_optional
    ))
    accounted, account_issues = _accounted_recording_ids(document)
    issues.extend(account_issues)
    try:
        reconciliation, source_events = _canonical_recordings(events, manifest)
    except meeting_reconciliation.MeetingReconciliationError as exc:
        issues.append({"reason": f"canonical meeting reconciliation failed: {exc}"})
        return coverage, issues
    coverage["canonical_meetings"] = len(reconciliation.meetings)
    exception_source_ids: set[str] = set()
    for exception in reconciliation.exceptions:
        source_ids = {
            source_id
            for source_id in [
                *exception.get("source_ids", []),
                *exception.get("candidate_source_ids", []),
            ]
            if isinstance(source_id, str) and source_id
        }
        unknown = sorted(source_ids - set(source_events))
        if not source_ids or unknown:
            issues.append({
                "reason": "canonical reconciliation exception has incomplete source coverage",
                "source_ids": sorted(source_ids),
                "unknown_source_ids": unknown,
            })
            continue
        exception_source_ids.update(source_ids)
        issues.append({
            "reason": "canonical reconciliation exception remains unresolved",
            "source_ids": sorted(source_ids),
            "exception_reason": str(exception.get("reason") or "unknown"),
        })
    for meeting in reconciliation.meetings:
        if exception_source_ids.intersection(meeting.source_ids):
            exception_source_ids.update(meeting.source_ids)

    source_dispositions: dict[str, str] = {}

    def assign_disposition(source_ids: Sequence[str], disposition: str) -> None:
        for source_id in source_ids:
            event = source_events.get(source_id)
            if event is None:
                issues.append({
                    "reason": "canonical recording disposition references an unknown source",
                    "source_id": source_id,
                })
                continue
            evidence_id = str(event.get("evidence_id") or "")
            if not evidence_id:
                issues.append({
                    "reason": "canonical recording disposition lacks immutable evidence",
                    "source_id": source_id,
                })
                continue
            previous = source_dispositions.get(source_id)
            if previous is not None and previous != disposition:
                issues.append({
                    "reason": "canonical recording has multiple dispositions",
                    "source_id": source_id,
                    "dispositions": sorted({previous, disposition}),
                })
                continue
            source_dispositions[source_id] = disposition

    assign_disposition(tuple(sorted(exception_source_ids)), "exception")
    coverage["exceptions"] = len(reconciliation.exceptions)
    coverage["exception_evidence_ids"] = sorted({
        str(source_events[source_id].get("evidence_id") or "")
        for source_id in exception_source_ids
        if source_id in source_events
    } - {""})
    if review_range is None:
        return coverage, issues
    start_day, end_day = review_range
    for meeting in reconciliation.meetings:
        meeting_id = meeting.canonical_id
        source_ids = tuple(meeting.source_ids)
        evidence_ids = tuple(
            str(source_events[source_id].get("evidence_id") or "")
            for source_id in source_ids
            if source_id in source_events
        )
        if any(source_id in exception_source_ids for source_id in source_ids):
            continue
        try:
            start, end = _parse(meeting.start), _parse(meeting.end)
        except (TypeError, ValueError):
            coverage["unverifiable"] += 1
            assign_disposition(source_ids, "unverifiable")
            issues.append({
                "reason": "canonical meeting has no valid recording window",
                "canonical_meeting_id": meeting_id,
                "evidence_ids": list(evidence_ids),
            })
            continue
        if end.date() < start_day or start.date() > end_day:
            assign_disposition(source_ids, "excluded")
            _recording_coverage_exclusion(
                coverage, meeting_id, evidence_ids, "outside_review_range"
            )
            continue
        representative = next(
            (source_events[source_id] for source_id in source_ids if source_id.startswith("fathom:")),
            source_events[source_ids[0]],
        )
        eligible, exclusion = work_accounting_pipeline._meeting_is_eligible(representative)
        if not eligible:
            assign_disposition(source_ids, "excluded")
            _recording_coverage_exclusion(
                coverage, meeting_id, evidence_ids, f"ineligible:{exclusion or 'unknown'}"
            )
            continue
        coverage["expected"] += 1
        row_intervals = [
            interval
            for evidence_id in evidence_ids
            for interval in row_intervals_by_evidence.get(evidence_id, [])
        ]
        fully_cited = set(evidence_ids).issubset(row_evidence_ids)
        if fully_cited and row_intervals and _covers(row_intervals, start, end):
            coverage["represented"] += 1
            assign_disposition(source_ids, "represented")
        elif row_intervals:
            coverage["uncovered"] += 1
            coverage["missing"] += 1
            assign_disposition(source_ids, "missing")
            coverage["missing_evidence_ids"].extend(evidence_ids)
            issues.append({
                "reason": "eligible canonical meeting interval is not covered by cited row allocation",
                "canonical_meeting_id": meeting_id,
                "evidence_ids": list(evidence_ids),
            })
        elif _reconciled_by_existing_clockify(
            meeting,
            [
                source_events[source_id]
                for source_id in source_ids
                if source_id in source_events
            ],
            clockify_blocks,
        ):
            assign_disposition(source_ids, "excluded")
            _recording_coverage_exclusion(
                coverage, meeting_id, evidence_ids, "existing_clockify_meeting_match"
            )
        elif set(evidence_ids).issubset(accounted):
            assign_disposition(source_ids, "excluded")
            _recording_coverage_exclusion(
                coverage, meeting_id, evidence_ids, "document_omission_or_exception"
            )
        else:
            coverage["missing"] += 1
            assign_disposition(source_ids, "missing")
            coverage["missing_evidence_ids"].extend(evidence_ids)
    unassigned_source_ids = sorted(set(source_events) - set(source_dispositions))
    if unassigned_source_ids:
        issues.append({
            "reason": "canonical recording has no disposition",
            "source_ids": unassigned_source_ids,
        })
    coverage["source_dispositions"] = {
        str(source_events[source_id].get("evidence_id") or ""): source_dispositions[source_id]
        for source_id in sorted(source_dispositions)
        if str(source_events[source_id].get("evidence_id") or "")
    }
    if coverage["missing"]:
        issues.append({"reason": "eligible canonical recording coverage incomplete", "count": coverage["missing"]})
    return coverage, issues


# Kept for external read-only callers that still use the old Fathom coverage
# name. New callers receive this same canonical coverage under
# ``recording_coverage``.
def _fathom_coverage(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    return _recording_coverage(*args, **kwargs)


def _source_pool_issues(
    source_proposals: Sequence[Mapping[str, Any]] | None,
    segments: Sequence[tuple[dt.datetime, dt.datetime, str]],
    document: Mapping[str, Any],
    review_range: tuple[dt.date, dt.date] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    metrics: dict[str, Any] = {
        "available": source_proposals is not None,
        "in_range_proposal_count": 0,
        "in_range_proposal_minutes": 0,
    }
    if source_proposals is None:
        return [], metrics
    pool: list[tuple[dt.datetime, dt.datetime]] = []
    issues: list[dict[str, Any]] = []
    proposal_minutes = 0
    proposal_seconds = 0
    exact_proposals = any(
        isinstance(proposal, Mapping) and "duration_seconds" in proposal
        for proposal in source_proposals
    )
    for proposal in source_proposals:
        try:
            start = _parse(proposal.get("start"))
        except (AttributeError, TypeError, ValueError):
            issues.append({"reason": "invalid authoritative source proposal window"})
            continue
        if review_range is None:
            continue
        if not review_range[0] <= start.date() <= review_range[1]:
            continue
        metrics["in_range_proposal_count"] += 1
        try:
            end = _parse(proposal.get("end"))
        except (TypeError, ValueError):
            issues.append({"reason": "invalid authoritative source proposal window"})
            continue
        minutes = (
            _nonnegative_minutes(proposal.get("duration_minutes"))
            if exact_proposals else _positive_minutes(proposal.get("duration_minutes"))
        )
        actual_seconds = int((end - start).total_seconds())
        actual_minutes = actual_seconds // 60
        seconds = proposal.get("duration_seconds")
        if (
            end <= start
            or minutes is None
            or minutes != actual_minutes
            or (exact_proposals and _positive_seconds(seconds) != actual_seconds)
        ):
            issues.append({"reason": "invalid authoritative source proposal duration"})
            continue
        pool.append((start, end))
        proposal_minutes += minutes
        proposal_seconds += actual_seconds
        metrics["in_range_proposal_minutes"] += minutes
    if exact_proposals:
        proposal_minutes = proposal_seconds // 60
        metrics["in_range_proposal_minutes"] = proposal_minutes
    for prior, current in zip(sorted(pool), sorted(pool)[1:]):
        if current[0] < prior[1]:
            issues.append({"reason": "authoritative source proposal pool overlaps"})
            break
    source_minutes = document.get("source_minutes")
    if source_minutes is not None:
        if _nonnegative_minutes(source_minutes) != proposal_minutes:
            issues.append({"reason": "source_minutes does not match authoritative proposal pool"})
    if "source_seconds" in document:
        if _nonnegative_seconds(document.get("source_seconds")) != proposal_seconds:
            issues.append({"reason": "source_seconds does not match authoritative proposal pool"})
    for start, end, review_id in segments:
        if not _covers(pool, start, end):
            issues.append({"review_id": review_id, "reason": "allocation lies outside authoritative source proposal pool"})
    return issues, metrics


def _minute_accounting_issues(
    document: Mapping[str, Any], row_total: int, segment_total: int, *, exact: bool
) -> list[dict[str, Any]]:
    """Validate the review's explicit retained-versus-excluded minute ledger."""
    issues: list[dict[str, Any]] = []
    if exact:
        fields = ("source", "review", "excluded")
        totals: dict[str, int] = {}
        for field in fields:
            minutes = _nonnegative_minutes(document.get(f"{field}_minutes"))
            seconds = _nonnegative_seconds(document.get(f"{field}_seconds"))
            if minutes is None:
                issues.append({"reason": f"missing or invalid {field}_minutes"})
            else:
                totals[f"{field}_minutes"] = minutes
            if seconds is None:
                issues.append({"reason": f"missing or invalid {field}_seconds"})
            elif minutes is not None and minutes != seconds // 60:
                issues.append({"reason": f"{field}_minutes is not derived from {field}_seconds"})
        groups = document.get("groups")
        if not isinstance(groups, list) or not all(isinstance(group, Mapping) for group in groups):
            return [*issues, {"reason": "groups must be a list of accounting objects"}]
        for index, group in enumerate(groups, 1):
            values: dict[str, int] = {}
            for field in fields:
                minutes = _nonnegative_minutes(group.get(f"{field}_minutes"))
                seconds = _nonnegative_seconds(group.get(f"{field}_seconds"))
                if minutes is None:
                    issues.append({"group": index, "reason": f"missing or invalid group {field}_minutes"})
                if seconds is None:
                    issues.append({"group": index, "reason": f"missing or invalid group {field}_seconds"})
                elif minutes is not None and minutes != seconds // 60:
                    issues.append({"group": index, "reason": f"group {field}_minutes is not derived from {field}_seconds"})
                if seconds is not None:
                    values[f"{field}_seconds"] = seconds
            reasons = group.get("exclusion_reasons")
            exceptions = _nonnegative_minutes(group.get("exceptions"))
            omissions = _nonnegative_minutes(group.get("omissions"))
            if not isinstance(reasons, list):
                issues.append({"group": index, "reason": "group exclusion_reasons must be a list"})
                reasons = []
            if exceptions is None or omissions is None:
                issues.append({"group": index, "reason": "group exception and omission counts must be nonnegative"})
            if values.get("excluded_seconds", 0) > 0:
                if not reasons:
                    issues.append({"group": index, "reason": "excluded group seconds lack evidence-backed exclusion reasons"})
                if (exceptions or 0) + (omissions or 0) <= 0:
                    issues.append({"group": index, "reason": "excluded group seconds lack exception or omission count"})
                for reason in reasons:
                    if (
                        not isinstance(reason, Mapping)
                        or reason.get("disposition") not in {"exception", "omission"}
                        or not str(reason.get("reason") or "").strip()
                        or _positive_minutes(reason.get("evidence_count")) is None
                    ):
                        issues.append({"group": index, "reason": "group exclusion reason is not evidence-backed"})
            elif reasons:
                issues.append({"group": index, "reason": "group has exclusion reasons without excluded seconds"})
        return issues
    totals: dict[str, int] = {}
    for field in ("source_minutes", "review_minutes", "excluded_minutes"):
        value = _nonnegative_minutes(document.get(field)) if field in document else None
        if value is None:
            issues.append({"reason": f"missing or invalid {field}"})
        else:
            totals[field] = value
    if len(totals) == 3:
        if totals["review_minutes"] != row_total or totals["review_minutes"] != segment_total:
            issues.append({"reason": "review_minutes does not equal row and segment minutes"})
        if totals["source_minutes"] != totals["review_minutes"] + totals["excluded_minutes"]:
            issues.append({"reason": "source_minutes does not equal review_minutes plus excluded_minutes"})
    groups = document.get("groups")
    if not isinstance(groups, list) or not all(isinstance(group, Mapping) for group in groups):
        return [*issues, {"reason": "groups must be a list of accounting objects"}]
    group_totals = {"source_minutes": 0, "review_minutes": 0, "excluded_minutes": 0}
    for index, group in enumerate(groups, 1):
        values: dict[str, int] = {}
        for field in group_totals:
            value = _nonnegative_minutes(group.get(field))
            if value is None:
                issues.append({"group": index, "reason": f"missing or invalid group {field}"})
            else:
                values[field] = value
                group_totals[field] += value
        if len(values) == 3 and values["source_minutes"] != values["review_minutes"] + values["excluded_minutes"]:
            issues.append({"group": index, "reason": "group source minutes do not balance"})
        reasons = group.get("exclusion_reasons")
        exceptions = _nonnegative_minutes(group.get("exceptions"))
        omissions = _nonnegative_minutes(group.get("omissions"))
        if not isinstance(reasons, list):
            issues.append({"group": index, "reason": "group exclusion_reasons must be a list"})
            reasons = []
        if exceptions is None or omissions is None:
            issues.append({"group": index, "reason": "group exception and omission counts must be nonnegative"})
        if values.get("excluded_minutes", 0) > 0:
            if not reasons:
                issues.append({"group": index, "reason": "excluded group minutes lack evidence-backed exclusion reasons"})
            if (exceptions or 0) + (omissions or 0) <= 0:
                issues.append({"group": index, "reason": "excluded group minutes lack exception or omission count"})
            for reason in reasons:
                if (
                    not isinstance(reason, Mapping)
                    or reason.get("disposition") not in {"exception", "omission"}
                    or not str(reason.get("reason") or "").strip()
                    or _positive_minutes(reason.get("evidence_count")) is None
                ):
                    issues.append({"group": index, "reason": "group exclusion reason is not evidence-backed"})
        elif reasons:
            issues.append({"group": index, "reason": "group has exclusion reasons without excluded minutes"})
    if len(totals) == 3 and group_totals != totals:
        issues.append({"reason": "group minute totals do not equal portfolio totals"})
    return issues


def _second_accounting_issues(
    document: Mapping[str, Any], row_total: int, segment_total: int
) -> list[dict[str, Any]]:
    """Validate exact totals when the review opts into second precision."""
    fields = ("source_seconds", "review_seconds", "excluded_seconds")
    if not any(field in document for field in fields):
        return []
    issues: list[dict[str, Any]] = []
    totals: dict[str, int] = {}
    for field in fields:
        value = _nonnegative_seconds(document.get(field))
        if value is None:
            issues.append({"reason": f"missing or invalid {field}"})
        else:
            totals[field] = value
    if len(totals) == len(fields):
        if totals["review_seconds"] != row_total or totals["review_seconds"] != segment_total:
            issues.append({"reason": "review_seconds does not equal row and segment seconds"})
        if totals["source_seconds"] != totals["review_seconds"] + totals["excluded_seconds"]:
            issues.append({"reason": "source_seconds does not equal review_seconds plus excluded_seconds"})
    groups = document.get("groups")
    if not isinstance(groups, list) or not all(isinstance(group, Mapping) for group in groups):
        return [*issues, {"reason": "groups must be a list of accounting objects"}]
    group_totals = {field: 0 for field in fields}
    for index, group in enumerate(groups, 1):
        values: dict[str, int] = {}
        for field in fields:
            value = _nonnegative_seconds(group.get(field))
            if value is None:
                issues.append({"group": index, "reason": f"missing or invalid group {field}"})
            else:
                values[field] = value
                group_totals[field] += value
        if len(values) == len(fields) and values["source_seconds"] != values["review_seconds"] + values["excluded_seconds"]:
            issues.append({"group": index, "reason": "group source seconds do not balance"})
    if len(totals) == len(fields) and group_totals != totals:
        issues.append({"reason": "group second totals do not equal portfolio totals"})
    return issues


def audit(
    document: Mapping[str, Any],
    evidence_ledger_document: Mapping[str, Any] | None = None,
    *,
    ledger_document: Mapping[str, Any] | None = None,
    source_proposals: Sequence[Mapping[str, Any]] | None = None,
    routing: Mapping[str, Any] | None = None,
    calendly_optional: bool = False,
) -> dict[str, Any]:
    """Return a fail-closed integrity report without changing the review."""
    if evidence_ledger_document is not None and ledger_document is not None:
        raise ValueError("provide one immutable evidence ledger document")
    evidence_ledger_document = ledger_document or evidence_ledger_document
    structural: list[dict[str, Any]] = []
    semantic_repairs: list[dict[str, Any]] = []
    rows = document.get("activities", []) if isinstance(document, Mapping) else []
    if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
        return {
            "schema_version": 3,
            "status": "blocked",
            "external_writes": False,
            "coverage_warnings": [],
            "structural_issues": [{"reason": "activities must be a list of objects"}],
            "semantic_repair_rows": [],
            "recording_coverage": {"source_recordings": 0, "canonical_meetings": 0, "expected": 0, "represented": 0, "excluded": 0, "exceptions": 0, "missing": 0, "unverifiable": 0, "missing_evidence_ids": [], "exception_evidence_ids": [], "excluded_by_reason": {}, "excluded_evidence": [], "source_dispositions": {}},
            "fathom_coverage": {"source_recordings": 0, "canonical_meetings": 0, "expected": 0, "represented": 0, "excluded": 0, "exceptions": 0, "missing": 0, "unverifiable": 0, "missing_evidence_ids": [], "exception_evidence_ids": [], "excluded_by_reason": {}, "excluded_evidence": [], "source_dispositions": {}},
        }
    review_range = _review_range(document)
    if review_range is None:
        structural.append({"reason": "invalid review range"})
    events: list[dict[str, Any]] = []
    manifest: dict[str, Any] = {}
    try:
        events, manifest = _validated_ledger(evidence_ledger_document)
    except (TypeError, ValueError) as exc:
        structural.append({"reason": f"immutable evidence ledger invalid: {exc}"})

    if not is_approved_flash_route(document.get("model"), document.get("revision")):
        structural.append({"reason": "document model and revision are not an approved Flash release"})

    ids: set[str] = set()
    row_evidence_ids: set[str] = set()
    row_intervals_by_evidence: dict[str, list[tuple[dt.datetime, dt.datetime]]] = {}
    intervals: list[tuple[dt.datetime, dt.datetime, str]] = []
    durations: list[int] = []
    segment_total = 0
    row_seconds_total = 0
    segment_seconds_total = 0
    exact_accounting = (
        any(
            field in document
            for field in ("source_seconds", "review_seconds", "excluded_seconds")
        )
        or any(
            "duration_seconds" in row
            or any(
                isinstance(segment, Mapping) and "duration_seconds" in segment
                for segment in (
                    row.get("allocation_segments")
                    if isinstance(row.get("allocation_segments"), list)
                    else []
                )
            )
            for row in rows
        )
        or any(
            isinstance(proposal, Mapping) and "duration_seconds" in proposal
            for proposal in (source_proposals or [])
        )
    )
    try:
        taxonomy = _routing_taxonomy(routing) if routing is not None else {}
    except ValueError as exc:
        taxonomy = {}
        structural.append({"reason": str(exc)})
    proposal_routes = _proposal_routes_by_activity(source_proposals)
    for row in rows:
        review_id = str(row.get("review_id") or "")
        if not review_id or review_id in ids:
            structural.append({"review_id": review_id, "reason": "missing or duplicate review ID"})
        ids.add(review_id)
        evidence_ids = row.get("evidence_ids")
        normalized_ids: list[str] = []
        if not isinstance(evidence_ids, list) or not evidence_ids:
            structural.append({"review_id": review_id, "reason": "missing evidence provenance"})
        else:
            normalized_ids = [str(value or "") for value in evidence_ids]
            if "" in normalized_ids or len(normalized_ids) != len(set(normalized_ids)):
                structural.append({"review_id": review_id, "reason": "duplicate or empty evidence ID in row"})
            unknown = sorted(set(normalized_ids) - {event.get("evidence_id") for event in events})
            if unknown:
                structural.append({"review_id": review_id, "reason": "row evidence absent from immutable ledger", "evidence_ids": unknown})
            row_evidence_ids.update(normalized_ids)
        project = str(row.get("client_project") or "").strip()
        tags = row.get("tag_names")
        if not project or not isinstance(tags, list) or not tags or any(not str(tag).strip() for tag in tags):
            structural.append({"review_id": review_id, "reason": "missing project or tag provenance"})
        if routing is not None:
            route = _row_route(row, review_id)
            if route is None:
                structural.append({"review_id": review_id, "reason": "description lacks an exact route prefix/project/tag selection"})
            elif route[2] not in taxonomy.get((route[0], route[1]), set()):
                structural.append({"review_id": review_id, "reason": "description prefix/project/tag route is absent from canonical routing taxonomy"})
            source_activity_ids = row.get("source_activity_ids")
            if not isinstance(source_activity_ids, list) or not source_activity_ids:
                structural.append({"review_id": review_id, "reason": "missing source activity route provenance"})
            else:
                source_ids = [str(value or "") for value in source_activity_ids]
                if "" in source_ids or len(source_ids) != len(set(source_ids)):
                    structural.append({"review_id": review_id, "reason": "invalid source activity route provenance"})
                source_routes = set().union(*(proposal_routes.get(value, set()) for value in source_ids))
                if len(source_routes) != 1:
                    structural.append({"review_id": review_id, "reason": "cited source proposals have mixed, missing, or unknown routes"})
                elif route is not None and (route[0], route[1]) != next(iter(source_routes)):
                    structural.append({"review_id": review_id, "reason": "row route differs from cited source proposal route"})
        if not is_approved_flash_route(
            row.get("semantic_reviewer_model"), row.get("semantic_reviewer_revision")
        ):
            structural.append({"review_id": review_id, "reason": "row model and revision are not an approved Flash release"})
        if row.get("validation_status") != "flash_validated":
            structural.append({
                "review_id": review_id,
                "reason": "row lacks successful Flash portfolio validation",
            })
        description = row.get("description")
        try:
            if "invoice_issue" in row:
                caveman_renderer.validate_invoice_description(description, issue=row["invoice_issue"])
            else:
                caveman_renderer.validate_description(
                    description, max_words=24,
                    allow_compact_technical_slashes=True,
                    allow_compact_technical_underscores=True,
                )
                if len(description.split()) > 24:
                    raise caveman_renderer.CavemanValidationError("description exceeds accepted 24-word maximum")
        except (AttributeError, caveman_renderer.CavemanValidationError) as exc:
            semantic_repairs.append({
                "review_id": review_id,
                "reason": f"description requires Flash wording repair: {exc}",
                "description": description if isinstance(description, str) else "",
            })
        segments = row.get("allocation_segments")
        if not isinstance(segments, list) or not segments:
            structural.append({"review_id": review_id, "reason": "missing allocation segments"})
            segments = []
        row_segment_minutes = 0
        row_segment_seconds = 0
        segment_exactness: list[bool] = []
        parsed_segments: list[tuple[dt.datetime, dt.datetime]] = []
        for segment in segments:
            if not isinstance(segment, Mapping):
                structural.append({"review_id": review_id, "reason": "invalid allocation segment"})
                segment_exactness.append(False)
                continue
            try:
                start, end = _parse(segment.get("start")), _parse(segment.get("end"))
            except (TypeError, ValueError):
                structural.append({"review_id": review_id, "reason": "invalid allocation segment"})
                continue
            actual_seconds = int((end - start).total_seconds())
            actual_minutes = actual_seconds // 60
            seconds = segment.get("duration_seconds")
            segment_exact = seconds is not None
            segment_exactness.append(segment_exact)
            minutes = (
                _nonnegative_minutes(segment.get("duration_minutes"))
                if segment_exact else _positive_minutes(segment.get("duration_minutes"))
            )
            if exact_accounting and seconds is None:
                structural.append({"review_id": review_id, "reason": "missing allocation segment duration_seconds"})
            if (
                end <= start
                or minutes is None
                or minutes != actual_minutes
                or (seconds is not None and _positive_seconds(seconds) != actual_seconds)
            ):
                structural.append({"review_id": review_id, "reason": "invalid allocation segment"})
                continue
            if review_range is not None and not (review_range[0] <= start.date() <= review_range[1] and review_range[0] <= end.date() <= review_range[1]):
                structural.append({"review_id": review_id, "reason": "allocation outside review range"})
            row_segment_minutes += minutes
            row_segment_seconds += actual_seconds
            segment_total += minutes
            segment_seconds_total += actual_seconds
            parsed_segments.append((start, end))
            intervals.append((start, end, review_id))
        row_exact = "duration_seconds" in row
        exact_row = exact_accounting or row_exact or any(segment_exactness)
        all_segments_exact = (
            bool(segments)
            and len(segment_exactness) == len(segments)
            and all(segment_exactness)
        )
        if (row_exact or any(segment_exactness)) and (
            not row_exact or not all_segments_exact
        ):
            structural.append({
                "review_id": review_id,
                "reason": "mixed exact and legacy allocation segment durations",
            })
        for evidence_id in normalized_ids if isinstance(evidence_ids, list) else []:
            row_intervals_by_evidence.setdefault(evidence_id, []).extend(parsed_segments)
        duration = (
            _nonnegative_minutes(row.get("duration_minutes"))
            if exact_row else _positive_minutes(row.get("duration_minutes"))
        )
        if exact_row and (duration is None or duration != row_segment_seconds // 60):
            structural.append({"review_id": review_id, "reason": "duration is not derived from segment seconds"})
        elif not exact_row and (duration is None or duration != row_segment_minutes):
            structural.append({"review_id": review_id, "reason": "duration does not match segments"})
        else:
            durations.append(duration)
        if row_exact and _positive_seconds(row.get("duration_seconds")) != row_segment_seconds:
            structural.append({"review_id": review_id, "reason": "duration seconds do not match segments"})
        elif row_exact:
            row_seconds_total += row_segment_seconds
        elif exact_row:
            structural.append({"review_id": review_id, "reason": "missing row duration_seconds"})
        if parsed_segments and (row.get("start") is not None or row.get("end") is not None):
            try:
                row_start = _parse(row.get("start"))
                row_end = _parse(row.get("end"))
            except (TypeError, ValueError):
                structural.append({"review_id": review_id, "reason": "invalid row bounds"})
                continue
            if (
                row_start != min(start for start, _ in parsed_segments)
                or row_end != max(end for _, end in parsed_segments)
            ):
                structural.append({"review_id": review_id, "reason": "row bounds do not match allocation segments"})
    intervals.sort()
    overlaps = []
    for prior, current in zip(intervals, intervals[1:]):
        if current[0] < prior[1]:
            overlaps.append({"first_review_id": prior[2], "second_review_id": current[2], "first_end": prior[1].isoformat(), "second_start": current[0].isoformat()})
    if overlaps:
        structural.append({"reason": "allocation overlaps", "count": len(overlaps)})
    row_total = sum(durations)
    structural.extend(
        _minute_accounting_issues(
            document, row_total, segment_total, exact=exact_accounting
        )
    )
    structural.extend(
        _second_accounting_issues(document, row_seconds_total, segment_seconds_total)
    )
    if source_proposals is not None and not all(isinstance(row, Mapping) for row in source_proposals):
        structural.append({"reason": "authoritative source proposals must be objects"})
        source_pool = {"available": True, "in_range_proposal_count": 0, "in_range_proposal_minutes": 0}
    else:
        source_issues, source_pool = _source_pool_issues(
            source_proposals, intervals, document, review_range
        )
        structural.extend(source_issues)
    coverage, recording_issues = _recording_coverage(
        document,
        events,
        row_intervals_by_evidence,
        row_evidence_ids,
        review_range,
        manifest,
        calendly_optional=calendly_optional,
    )
    structural.extend(recording_issues)
    calendly_inventory = (
        manifest.get("source_inventory", {}).get("calendly")
        if isinstance(manifest.get("source_inventory"), Mapping)
        else None
    )
    coverage_warnings = []
    if (
        calendly_optional
        and isinstance(calendly_inventory, Mapping)
        and _is_zero_calendly_exclusion(
            calendly_inventory,
            [event for event in events if event.get("source_type") == "calendly"],
        )
    ):
        coverage_warnings.append({
            "source": "calendly", "reason": "Calendly explicitly excluded"
        })
    fragmentation = {
        "row_count": len(rows),
        "total_minutes": row_total,
        "median_minutes": statistics.median(durations) if durations else 0,
        "rows_at_most_5_minutes": sum(value <= 5 for value in durations),
        "rows_at_most_10_minutes": sum(value <= 10 for value in durations),
    }
    return {
        "schema_version": 3,
        "status": "blocked" if structural else "needs_semantic_repair" if semantic_repairs else "pass",
        "external_writes": False,
        "coverage_warnings": coverage_warnings,
        "structural_issues": structural,
        "semantic_repair_rows": semantic_repairs,
        "overlaps": overlaps,
        "fragmentation": fragmentation,
        "recording_coverage": coverage,
        "fathom_coverage": coverage,
        "source_proposal_coverage": source_pool,
        "ledger": {"manifest_id": manifest.get("manifest_id"), "event_count": manifest.get("event_count")} if manifest else None,
        "exceptions": len(document.get("exceptions", [])) if isinstance(document.get("exceptions", []), list) else None,
        "omissions": len(document.get("omissions", [])) if isinstance(document.get("omissions", []), list) else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("portfolio_review", type=Path)
    parser.add_argument("--evidence-ledger", type=Path, required=True)
    parser.add_argument("--source-proposals", type=Path)
    parser.add_argument("--routing", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--calendly-optional",
        action="store_true",
        help="Accept only an explicit zero-event Calendly exclusion as coverage debt",
    )
    args = parser.parse_args(argv)
    try:
        proposals = _read(args.source_proposals) if args.source_proposals else None
        report = audit(
            _read(args.portfolio_review), _read(args.evidence_ledger),
            source_proposals=proposals, routing=_read(args.routing),
            calendly_optional=args.calendly_optional,
        )
        _write(args.output, report)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"clockify portfolio quality: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "pass" else 2


if __name__ == "__main__":
    raise SystemExit(main())
