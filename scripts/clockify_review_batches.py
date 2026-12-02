"""Pure packaging of already prepared proposals; no inference or publication.

The caller owns editorial review, Clockify comparison, deduplication and protected
human decisions. This helper neither performs nor claims those checks. Existing
portfolio allocation_segments preserve disjoint windows; child_review_ids and
prepared_descriptions retain their exact native review identities and wording.
No Flash validation result is manufactured. The returned activities require a
source-bound publication/approval adapter before they may be used externally.
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import re
from collections import Counter
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from scripts.clockify_sheet_publish import PublicationError, _validate_review_warning, stable_review_id

OVERLAP_REVIEW_NOTICE = (
    "Review presentation includes overlapping workstreams; summed reviewed seconds can exceed "
    "elapsed wall-clock time. This is not financial credit or certified human hours."
)

def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _time(value: Any) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\n" not in value and "\r" not in value


def _strings(value: Any) -> bool:
    return isinstance(value, list) and all(_text(item) for item in value) and len(set(value)) == len(value)


def _cited_evidence_ids(proposal: Mapping[str, Any]) -> Any:
    provenance = proposal.get("provenance")
    if isinstance(provenance, Mapping) and "evidence_ids" in provenance:
        return provenance["evidence_ids"]
    source = proposal.get("source")
    if not isinstance(source, list):
        return []
    return [item.removeprefix("evidence:") for item in source
            if isinstance(item, str) and item.startswith("evidence:")]


def accomplishment_session_key(proposal: Mapping[str, Any],
        evidence_events: Mapping[str, Mapping[str, Any]] | None = None) -> tuple[str, ...] | None:
    """Derive a unanimous ledger identity; never infer it from analyzer labels."""
    def identity(value):
        return _text(value) and value.strip().casefold() != "unknown"

    citations = _cited_evidence_ids(proposal)
    keys = set()
    if evidence_events is not None and _strings(citations) and citations:
        for evidence_id in citations:
            event = evidence_events.get(evidence_id, {})
            ref = event.get("source_ref") or {}
            machine, session = ref.get("machine"), ref.get("session_id")
            if not identity(machine):
                break
            if event.get("source_type") == "repository_events":
                root = (event.get("attributes") or {}).get("repository_root") or ref.get("repository_root")
                if not identity(root):
                    break
                keys.add(("repository", machine, root))
            elif identity(session):
                keys.add(("session", machine, session))
            else:
                break
        else:
            if len(keys) == 1:
                return next(iter(keys))
    workstream = proposal.get("workstream_id")
    return ("workstream", workstream) if _text(workstream) else None


_INVOICE_REVIEW_REASONS = frozenset({"unresolved_routing", "invalid_route_or_activity",
                                       "untagged_native_entry", "unresolved_invoice_review"})
INVOICE_REVIEW_NOTICE = "Review the component wording and billing routes before posting this group."


def _route_identity(source: Mapping[str, Any]) -> tuple[Any, ...]:
    return (source["client_project"], str(source.get("clockify_project_suffix") or ""),
            tuple(sorted(source["tag_names"])), tuple(sorted(source.get("tag_suffixes", []))),
            source["billable"])


def _activity(members: list[dict[str, Any]], *, allow_review_overlaps: bool = False) -> dict[str, Any]:
    members = sorted(members, key=lambda item: (item["start"], item["end"], item["review_id"]))
    sources = [item["proposal"] for item in members]
    descriptions = [{"review_id": item["review_id"], "description": item["description"]} for item in members]
    segments = [{"start": source["start"], "end": source["end"],
                 "duration_seconds": source["duration_seconds"],
                 "duration_minutes": source["duration_seconds"] // 60} for source in sources]
    # Bind editorial wording and exact source content. V8 also binds the ledger
    # identity so omitting its authority cannot replay a session as a workstream.
    notice = OVERLAP_REVIEW_NOTICE if allow_review_overlaps and any(
        item.get("has_review_overlap") for item in members) else None
    digest = hashlib.sha256(_canonical({
        "children": [{"review_id": item["review_id"], "proposal": item["proposal"],
                      "description": item["description"], "context": item["context"],
                      **({"session_key": item["session_key"]} if "session_key" in item else {})}
                     for item in members],
        **({"review_notice": notice} if notice else {}),
    }).encode()).hexdigest()[:24]
    first = sources[0]
    invoice = first.get("invoice_editorial")
    review_only = bool(invoice and (
        len({_route_identity(source) for source in sources}) > 1
        or any(member.get("invoice_review") for member in members)
    ))
    seconds = sum(source["duration_seconds"] for source in sources)
    confidence = {str(source.get("confidence") or "") for source in sources}
    return {
        "review_id": f"pvi-{digest}",
        "activity_id": str(first.get("activity_id") or "") if len(members) == 1 else f"review-batch-{digest}",
        "source_activity_ids": sorted({str(source.get("activity_id") or "") for source in sources}),
        "child_review_ids": [item["review_id"] for item in members],
        "child_review_warnings": [{"review_id": item["review_id"],
                                   "warnings": copy.deepcopy(item["proposal"].get("review_warnings", []))}
                                  for item in members],
        "prepared_descriptions": descriptions,
        "evidence_ids": sorted({str(value) for source in sources
                                for value in (_cited_evidence_ids(source) if "session_key" in members[0]
                                    else (source.get("provenance") or {}).get("evidence_ids", []))}),
        "allocation_segments": segments,
        "start": sources[0]["start"], "end": max(members, key=lambda item: item["end"])["proposal"]["end"],
        "duration_seconds": seconds, "duration_minutes": seconds // 60,
        "client_project": "" if review_only else first["client_project"],
        "tag_names": [] if review_only else sorted(first["tag_names"]),
        "billable": False if review_only else first["billable"],
        **({"invoice_review_only": True} if review_only else {}),
        "confidence": next(iter(confidence)) if len(confidence) == 1 else "",
        "description": "; ".join(dict.fromkeys(item["description"] for item in members)),
        "disposition": "pending",
        **({"invoice_issue": invoice["issue"], "invoice_details": [
            source["invoice_editorial"]["technical_detail"] for source in sources
        ]} if invoice else {}),
        **({"review_notice": notice} if notice else {}),
    }


def group_summary_descriptions(activities: Sequence[Mapping[str, Any]],
                               group_summaries: Mapping[str, Any]) -> dict[str, str]:
    """Validate explicit reviewed wording against complete, unchanged groups.

    This proves target/membership binding, not semantic coverage. The caller
    owns review of every child; no wording is synthesized or certified here.
    """
    if not isinstance(group_summaries, Mapping):
        raise ValueError("review group summaries must be a mapping")
    groups = {activity["review_id"]: activity for activity in activities}
    descriptions = {}
    for identity, summary in group_summaries.items():
        if not isinstance(identity, str) or identity not in groups:
            raise ValueError("review group summary targets a foreign or stale parent")
        if (not isinstance(summary, Mapping) or set(summary) != {"child_review_ids", "description"}
                or not _strings(summary["child_review_ids"])
                or summary["child_review_ids"] != groups[identity]["child_review_ids"]):
            raise ValueError("review group summary child membership differs")
        description = summary["description"]
        if (not _text(description) or description != description.strip() or not description.isprintable()
                or description.count(" — ") > 1):
            raise ValueError("review group summary is empty, multiline or concatenated wording")
        if issue := groups[identity].get("invoice_issue"):
            from scripts.caveman_renderer import validate_invoice_description
            validate_invoice_description(description, issue=issue)
        descriptions[identity] = description
    return descriptions


def deterministic_merge(activity: Mapping[str, Any],
                        proposals: Sequence[Mapping[str, Any]], *, reason: str) -> dict[str, Any]:
    """Record the representative mechanically; this is not independent review."""
    originals = {stable_review_id(source): source for source in proposals}
    children = activity["child_review_ids"]
    representative = min(children, key=lambda identity: (
        -originals[identity]["duration_seconds"], _time(originals[identity]["start"]), identity))
    return {"review_id": activity["review_id"], "child_review_ids": list(children),
            "representative_review_id": representative, "reason": reason}


def deterministic_merge_eligible(activity: Mapping[str, Any], proposals: Sequence[Mapping[str, Any]],
                                 work_contexts: Mapping[str, str]) -> bool:
    """Only completed, unqualified peers may hide behind a representative."""
    if activity.get("invoice_issue"):
        # An invoice group can always retain its exact components as review
        # only if coherent client wording could not be composed.
        return True
    from scripts.caveman_renderer import has_accomplishment_status
    representative = deterministic_merge(activity, proposals, reason="summary_rejected")["representative_review_id"]
    originals = {stable_review_id(source): source for source in proposals}
    wording = {item["review_id"]: item["description"] for item in activity["prepared_descriptions"]}
    return all(work_contexts.get(identity) == f"workstream:{originals[identity].get('workstream_id')}"
               and not has_accomplishment_status(wording[identity])
               for identity in activity["child_review_ids"] if identity != representative)


def deterministic_merge_descriptions(activities: Sequence[Mapping[str, Any]],
        proposals: Sequence[Mapping[str, Any]], merges: Sequence[Mapping[str, Any]], *,
        work_contexts: Mapping[str, str]) -> dict[str, str]:
    """Rederive merge membership, representative and wording from frozen inputs."""
    if not isinstance(merges, list):
        raise ValueError("deterministic merges must be a list")
    groups = {activity["review_id"]: activity for activity in activities}
    descriptions = {}
    for merge in merges:
        if (not isinstance(merge, Mapping) or set(merge) != {
                "review_id", "child_review_ids", "representative_review_id", "reason"}
                or not _text(merge["review_id"]) or merge["review_id"] not in groups
                or merge["review_id"] in descriptions or merge["reason"] != "summary_rejected"):
            raise ValueError("deterministic merge authority differs")
        activity = groups[merge["review_id"]]
        if (len(activity["child_review_ids"]) < 2
                or merge != deterministic_merge(activity, proposals, reason="summary_rejected")
                or not deterministic_merge_eligible(activity, proposals, work_contexts)):
            raise ValueError("deterministic merge membership or representative differs")
        if activity.get("invoice_issue"):
            from scripts.clockify_client_editorial import combine_invoice_wording, invoice_review_preview
            descriptions[merge["review_id"]] = combine_invoice_wording(activity) or invoice_review_preview(activity)
            continue
        wording = {item["review_id"]: item["description"] for item in activity["prepared_descriptions"]}
        description = wording[merge["representative_review_id"]]
        if any(value != description for value in wording.values()):
            description += " and related steps"
        descriptions[merge["review_id"]] = description
    return descriptions


def package_review_batches(
    proposals: Sequence[Mapping[str, Any]], *,
    editorial_descriptions: Mapping[str, str], work_contexts: Mapping[str, str],
    protected_ids: Iterable[str] = (), timezone: str = "Europe/Bucharest",
    wording_only_ids: Iterable[str] = (),
    materialized_correction_ids: Iterable[str] = (),
    allow_review_overlaps: bool = False,
    allow_clockify_overlaps: bool = False,
    natural_batches: bool = False,
    all_durations: bool = False,
    group_summaries: Mapping[str, Any] | None = None,
    accomplishment_batches: bool = False,
    deterministic_merges: Sequence[Mapping[str, Any]] | None = None,
    evidence_events: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Consolidate compatible sub-fifteen-minute sources to reviewable batches.

    Accumulate until at least fifteen minutes, then start the next batch. A
    trailing compatible residual joins the preceding batch. A group with less
    than fifteen minutes total stays honest; time is never invented to meet a
    presentation target. No arbitrary upper duration cap is imposed.
    Explicit ``natural_batches`` presentation instead keeps all eligible
    children in each existing day/project/tags/billable/work-context group in
    one parent. Original child windows and seconds are always retained.
    Explicit ``all_durations`` also admits positive whole-second sources of
    fifteen minutes or more; all other eligibility and grouping guards remain.
    Neither presentation option changes the historical defaults.

    Optional ``group_summaries`` maps an already derived parent ID to its exact
    ordered ``child_review_ids`` and reviewed ``description``. Only parent
    wording is replaced, after the historical identity calculation. Omission
    preserves legacy concatenation; this helper performs no semantic synthesis.

    ``work_contexts`` must contain caller-verified work identities, not labels
    synthesized from date/project. ``editorial_descriptions`` must contain the
    already prepared wording; raw source descriptions are never a fallback.
    Explicit protected IDs must include all authoritative approvals, postings
    and human corrections, even if those facts are absent from source objects.
    Only explicit, source-bound wording-only or fully materialized correction
    authority may exempt a source's human_corrected flag; neither overrides
    protected IDs or other guards. This pure helper does not derive authority.
    The default remains the historic protected-human-correction behavior.
    ``allow_review_overlaps`` preserves the historical review-proposal overlap
    policy. Separate explicit ``allow_clockify_overlaps`` authority permits
    well-formed existing Clockify overlap warnings to group without merging or
    deducting time. Meeting/unknown/malformed overlaps remain standalone under
    the new policy; all original warnings remain unchanged.

    Every input survives exactly once as a child or a retained original copy.
    Malformed/duplicate identities remain explicit retained records, never
    silently deduplicated. Retained entries are not publication-ready output.
    """
    zone = ZoneInfo(timezone)
    protected = frozenset(protected_ids)
    wording_only = frozenset(wording_only_ids)
    correction_exemptions = wording_only | frozenset(materialized_correction_ids)
    items: list[dict[str, Any]] = []
    for raw in proposals:
        source = copy.deepcopy(raw)
        reasons: list[str] = []
        review_id = None
        if not isinstance(source, Mapping):
            items.append({"proposal": source, "review_id": None,
                          "reasons": ["invalid_source"], "start": None, "end": None})
            continue
        try:
            review_id = stable_review_id(source)
            if (not re.fullmatch(r"wka-[a-f0-9]{24}-s[0-9]{2,}", review_id)
                    or type(source.get("allocation_segment")) is not int):
                raise ValueError("invalid native review identity")
        except (PublicationError, TypeError, ValueError):
            review_id = None
            reasons.append("invalid_review_identity")
        if review_id in protected:
            reasons.append("protected_review_id")
        if any(str(source.get(field) or "").strip().casefold() in {"approved", "posted"}
               for field in ("disposition", "review_status", "status")):
            reasons.append("approved_or_posted")
        if (allow_review_overlaps or allow_clockify_overlaps or natural_batches or all_durations or review_id in correction_exemptions) and any(
                str(source.get(field) or "").strip().casefold() in {"approve", "skip", "skipped", "rejected", "superseded"}
                for field in ("disposition", "review_status", "status")):
            reasons.append("protected_terminal_status")
        if source.get("human_corrected") and review_id not in correction_exemptions:
            reasons.append("human_corrected")
        provenance = source.get("provenance") or {}
        citations = (_cited_evidence_ids(source) if accomplishment_batches else
                     provenance.get("evidence_ids") if isinstance(provenance, Mapping) else None)
        if not isinstance(provenance, Mapping):
            provenance = {}
            reasons.append("invalid_provenance")
        elif not _strings(citations) or not citations:
            reasons.append("invalid_provenance")
        if (provenance.get("source_type") in {"recorded_meeting", "fathom", "calendly"}
                or provenance.get("canonical_meeting_id") or source.get("lifecycle") == "meeting"):
            reasons.append("meeting")
        if source.get("routing_disposition") == "unresolved-routing":
            reasons.append("unresolved_routing")
        warnings = source.get("review_warnings", [])
        if not isinstance(warnings, list) or any(not isinstance(w, Mapping) for w in warnings):
            reasons.append("invalid_review_warnings")
        else:
            for warning in warnings:
                if "overlap" not in str(warning.get("type") or "").casefold():
                    continue
                if (allow_review_overlaps and warning.get("type") == "review_proposal_overlap"
                        and not allow_clockify_overlaps):
                    continue  # Preserve historical v3 reconstruction exactly.
                if allow_clockify_overlaps and (warning.get("type") == "existing_clockify_overlap"
                        or allow_review_overlaps and warning.get("type") == "review_proposal_overlap"):
                    try:
                        _validate_review_warning(warning, {})
                    except PublicationError:
                        pass
                    else:
                        continue
                reasons.append("overlap_warning")
                break
        description = editorial_descriptions.get(review_id)
        context = work_contexts.get(review_id)
        if not _text(description):
            reasons.append("missing_editorial_description")
        if not _text(context):
            reasons.append("missing_work_context")
        invoice = source.get("invoice_editorial") if accomplishment_batches else None
        if invoice is not None and not isinstance(invoice, Mapping):
            reasons.append("invalid_invoice_description")
            invoice = None
        if invoice:
            from scripts import caveman_renderer, clockify_client_editorial
            try:
                clockify_client_editorial.validate_row(source)
                caveman_renderer.validate_invoice_description(description, issue=invoice["issue"])
            except (ValueError, AttributeError, KeyError, TypeError):
                reasons.append("invalid_invoice_description")
            issue = invoice.get("issue")
            session_key = ("issue", issue) if issue else None
            if not issue:
                reasons.append("missing_multica_issue")
            if any(w.get("type") in {"invoice_wording_unresolved", "invoice_route_unresolved"}
                   for w in warnings if isinstance(w, Mapping)):
                reasons.append("unresolved_invoice_review")
        else:
            session_key = accomplishment_session_key(source, evidence_events) if accomplishment_batches else None
        if accomplishment_batches and session_key is None:
            reasons.append("missing_accomplishment_workstream")
        if accomplishment_batches and not invoice and context not in {
                f"workstream:{source.get('workstream_id')}", f"advanced-workstream:{source.get('workstream_id')}"}:
            # Only the producer's source-bound lifecycle authority grants this
            # context. Native reconstruction must not promote retained work.
            reasons.append("ineligible_accomplishment_context")
        start, end = _time(source.get("start")), _time(source.get("end"))
        if start is None or end is None or end <= start:
            reasons.append("invalid_interval")
        else:
            elapsed = (end - start).total_seconds()
            seconds = source.get("duration_seconds")
            if type(seconds) is not int or seconds <= 0 or not elapsed.is_integer() or seconds != elapsed:
                reasons.append("invalid_duration_seconds")
            else:
                if seconds >= 900 and not all_durations and not (invoice and invoice.get("issue")):
                    reasons.append("not_micro_entry")
                if "duration_minutes" in source and (type(source["duration_minutes"]) is not int
                                                     or source["duration_minutes"] != seconds // 60):
                    reasons.append("inconsistent_duration_minutes")
            # An exclusive end exactly at midnight remains on the prior date.
            if start.astimezone(zone).date() != (end - dt.timedelta(microseconds=1)).astimezone(zone).date():
                reasons.append("cross_local_day")
        if (not _text(source.get("client_project")) or not _strings(source.get("tag_names"))
                or not _strings(source.get("tag_suffixes", [])) or type(source.get("billable")) is not bool
                or not _text(source.get("activity_id"))):
            reasons.append("invalid_route_or_activity")
        elif not source["tag_names"]:
            # A valid untagged native entry cannot be represented by a
            # portfolio parent, whose publication contract requires tags.
            reasons.append("untagged_native_entry")
        items.append({"proposal": source, "review_id": review_id, "reasons": reasons,
                      "start": start, "end": end, "description": description, "context": context,
                      **({"session_key": session_key} if accomplishment_batches else {}),
                      "has_review_overlap": isinstance(warnings, list) and any(
                          isinstance(w, Mapping) and w.get("type") in (
                              "review_proposal_overlap", "existing_clockify_overlap") for w in warnings)})

    counts = Counter(item["review_id"] for item in items if item["review_id"] is not None)
    for item in items:
        if counts[item["review_id"]] > 1:
            item["reasons"].append("duplicate_review_identity")
    # Check all original intervals, including sources retained for other reasons.
    spans = sorted((item for item in items if item["start"] is not None and item["end"] is not None
                    and item["end"] > item["start"]), key=lambda item: (item["start"], item["end"]))
    active: list[dict[str, Any]] = []
    for item in spans:
        active = [prior for prior in active if prior["end"] > item["start"]]
        if active:
            item["has_review_overlap"] = True
            if not allow_review_overlaps:
                item["reasons"].append("source_interval_overlap")
            for prior in active:
                prior["has_review_overlap"] = True
                if not allow_review_overlaps:
                    prior["reasons"].append("source_interval_overlap")
        active.append(item)

    grouped: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    retained = []
    for item in items:
        source = item["proposal"]
        session_key = item.get("session_key")
        issue = session_key[1] if session_key and session_key[0] == "issue" else None
        reasons = set(item["reasons"])
        blank_route = (isinstance(source, Mapping) and source.get("routing_disposition") == "unresolved-routing"
                       and source.get("client_project") == "" and source.get("clockify_project_suffix") == ""
                       and source.get("tag_names") == [] and source.get("tag_suffixes") == []
                       and source.get("billable") is False and _text(source.get("activity_id")))
        if issue and reasons <= _INVOICE_REVIEW_REASONS and (
                "invalid_route_or_activity" not in reasons or blank_route):
            item["invoice_review"] = bool(reasons)
            key = (item["start"].astimezone(zone).date().isoformat(), 1, issue)
        elif reasons:
            retained.append({"review_id": item["review_id"], "proposal": source,
                             "preparation_reasons": sorted(reasons)})
            continue
        else:
            key = (item["start"].astimezone(zone).date().isoformat(), 0, *_route_identity(source),
                   item["session_key"] if accomplishment_batches else item["context"])
        grouped.setdefault(key, []).append(item)
    activities = []
    for key in sorted(grouped):
        if accomplishment_batches and len(grouped[key]) < 2:
            item = grouped[key][0]
            retained.append({"review_id": item["review_id"], "proposal": item["proposal"],
                             "preparation_reasons": sorted(set(item["reasons"]) | {"single_accomplishment_source"})})
            continue
        if natural_batches:
            activities.append(_activity(grouped[key],
                allow_review_overlaps=allow_review_overlaps or allow_clockify_overlaps))
            continue
        partitions: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        total = 0
        for item in sorted(grouped[key], key=lambda item: (item["start"], item["end"], item["review_id"])):
            seconds = item["proposal"]["duration_seconds"]
            current.append(item)
            total += seconds
            if total >= 900:
                partitions.append(current)
                current, total = [], 0
        if current:
            if partitions:
                partitions[-1].extend(current)
            else:
                partitions.append(current)
        activities.extend(_activity(members, allow_review_overlaps=allow_review_overlaps or allow_clockify_overlaps)
                          for members in partitions)
    activities.sort(key=lambda row: (_time(row["start"]), row["review_id"]))
    if group_summaries is not None:
        descriptions = group_summary_descriptions(activities, group_summaries)
        for activity in activities:
            if activity["review_id"] in descriptions:
                activity["description"] = descriptions[activity["review_id"]]
    if deterministic_merges is not None:
        if not accomplishment_batches:
            raise ValueError("deterministic merges require accomplishment policy")
        descriptions = deterministic_merge_descriptions(activities, proposals, deterministic_merges,
                                                        work_contexts=work_contexts)
        if set(descriptions) & set(group_summaries or {}):
            raise ValueError("deterministic merges cannot claim independent summaries")
        for activity in activities:
            if activity["review_id"] in descriptions:
                if activity.get("invoice_issue"):
                    from scripts.clockify_client_editorial import combine_invoice_wording
                    if combine_invoice_wording(activity) is None:
                        activity.update(invoice_review_only=True, billable=False, client_project="", tag_names=[])
                activity["description"] = descriptions[activity["review_id"]]
                activity["summary_fallback"] = "deterministic_merge"
    retained.sort(key=lambda row: (row["review_id"] or "", _canonical(row["proposal"])))
    return {"activities": activities, "retained": retained}


def verify_package(
    package: Mapping[str, Any], *, proposals: Sequence[Mapping[str, Any]],
    work_contexts: Mapping[str, str], protected_ids: Iterable[str] = (),
    timezone: str = "Europe/Bucharest",
    wording_only_ids: Iterable[str] = (),
    materialized_correction_ids: Iterable[str] = (),
    allow_review_overlaps: bool = False,
    allow_clockify_overlaps: bool = False,
    natural_batches: bool = False,
    all_durations: bool = False,
    group_summaries: Mapping[str, Any] | None = None,
    accomplishment_batches: bool = False,
    deterministic_merges: Sequence[Mapping[str, Any]] | None = None,
    evidence_events: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Bind a prepared projection to original sources, not claimed totals.

    This proves mechanical source/segment conservation only. It does not grant
    editorial approval, source credit, or permission to publish/post anything.
    Reconstruct from frozen inputs; consumers need not trust supplied intervals
    or reread mutable source files during approval-bound execution.
    """
    if (not isinstance(package, Mapping) or set(package) != {"activities", "retained"}
            or not isinstance(package["activities"], list)
            or not isinstance(package["retained"], list)):
        raise ValueError("review batch package shape differs")
    descriptions: dict[str, str] = {}
    for activity in package["activities"]:
        if not isinstance(activity, Mapping):
            raise ValueError("review batch activity is invalid")
        prepared = activity.get("prepared_descriptions")
        if (not isinstance(prepared, list) or not prepared
                or any(not isinstance(item, Mapping)
                       or set(item) != {"review_id", "description"}
                       or not _text(item["review_id"]) or not _text(item["description"])
                       for item in prepared)
                or [item["review_id"] for item in prepared] != activity.get("child_review_ids")):
            raise ValueError("review batch prepared wording or membership differs")
        for item in prepared:
            if item["review_id"] in descriptions:
                raise ValueError("review batch child appears more than once")
            descriptions[item["review_id"]] = item["description"]
    expected = package_review_batches(
        proposals, editorial_descriptions=descriptions, work_contexts=work_contexts,
        protected_ids=protected_ids, timezone=timezone, wording_only_ids=wording_only_ids,
        materialized_correction_ids=materialized_correction_ids,
        allow_review_overlaps=allow_review_overlaps,
        allow_clockify_overlaps=allow_clockify_overlaps,
        natural_batches=natural_batches,
        all_durations=all_durations,
        group_summaries=group_summaries,
        accomplishment_batches=accomplishment_batches,
        deterministic_merges=deterministic_merges,
        evidence_events=evidence_events,
    )
    if accomplishment_batches and any(
            activity["review_id"] not in (group_summaries or {})
            and not deterministic_merge_eligible(activity, proposals, work_contexts)
            for activity in expected["activities"]):
        raise ValueError("deterministic accomplishment hides unfinished or qualified work")
    if package["activities"] != expected["activities"]:
        raise ValueError("review batch differs from original sources or preparation")
    # Unused editorial metadata can change preparation reasons, but it cannot
    # change which original source objects remain visible for preparation.
    def retained_sources(rows: list[Any]) -> Counter:
        values = []
        for row in rows:
            if (not isinstance(row, Mapping)
                    or set(row) != {"review_id", "proposal", "preparation_reasons"}
                    or not isinstance(row["preparation_reasons"], list)
                    or not row["preparation_reasons"]
                    or any(not _text(reason) for reason in row["preparation_reasons"])):
                raise ValueError("retained review source is invalid")
            values.append(_canonical({"review_id": row["review_id"], "proposal": row["proposal"]}))
        return Counter(values)
    if retained_sources(package["retained"]) != retained_sources(expected["retained"]):
        raise ValueError("review batch drops or changes retained sources")
    return copy.deepcopy(dict(package))
