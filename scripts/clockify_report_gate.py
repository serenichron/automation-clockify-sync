#!/usr/bin/env python3
"""Build a fail-closed, three-tab Clockify billing report from exact segments."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Mapping
import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import re
import sys
import tempfile
import unicodedata

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import clockify_client_editorial as editorial
from scripts.caveman_renderer import CavemanValidationError, validate_invoice_text


VERSION = "v2-13rules"
APPROVAL, DETAILS, QUARANTINE = (
    "Aprobare Facturare (Consolidat)", "Detaliu Segmente & Dovezi", "Carantină / Excepții",
)
TAB_NAMES = (APPROVAL, DETAILS, QUARANTINE)
ISSUE = re.compile(r"SER-[1-9][0-9]*")
WORD = re.compile(r"[^\W_]+(?:[-’'][^\W_]+)*")
PRIVATE_OR_TECHNICAL = re.compile(
    r"\b(?:commit|pr|merge|branch|qa|staging\d*|worktree|guard tests?|closure wrapper|"
    r"handoff|dry[- ]run|sku|message\s*id|blocked by|timed out|browser unavailable|"
    r"reproduced|quota|dispatch|cli|api|json|yaml|webhooks?|payloads?|deploys?|rollback|"
    r"automation\s*#?\d+|steps?\s*#?\d+|email\s*#?\d+|order\s*(?:id|no\.?|number|#)?\s*\d+|"
    r"comand[ăa]\s*(?:nr\.?|#)?\s*\d+|\d+\s*(?:px|pixels?|pixeli)|\d{1,2}:\d{2}:\d{2})\b",
    re.I,
)
INTERNAL = re.compile(
    r"\b(?:budget anchoring|profit margins?|minimum\s+(?:(?:acceptable|target)\s+)?profit(?:ability)?|"
    r"profit(?:ul)?\s+minim\w*|internal\s+(?:billing|invoic(?:e[sd]?|ing)|budget|pricing|reports?|"
    r"audit|negotiations?|proposal|estimates?|costs?|margins?|rate card)|drafted internally|"
    r"agency (?:margin|billing|rates?)|margin calculations?|non.billable agency|"
    r"clockify|fathom (?:transcripts?|exports?|archives?|backfill)|"
    r"(?:sav\w*|archiv\w*|proces\w*|export\w*|import\w*)\s+(?:the\s+)?(?:fathom|whatsapp)"
    r"|(?:archiv\w*|arhiv\w*|sav\w*|proces\w*|export\w*)\b[^.!?;]{0,50}"
    r"\b(?:transcript\w*|(?:call|meeting)\s+notes?|noti[țt]\w*)\b[^.!?;]{0,25}\bfathom"
    r"|import\w*\b[^.!?;]{0,30}\b(?:chats?|messages?|conversations?|conversa[țt]i\w*|mesaj\w*)"
    r"\b[^.!?;]{0,50}\bwhatsapp"
    r"|whatsapp (?:import|backfill)|session handoff|regenerat\w* pontaj\w*|"
    r"(?:factur(?:ar\w*|[aă]|i(?:i|le|lor)?)|rapoarte?|buget\w*|ofert\w*|negocier\w*)\s+intern\w*|"
    r"marj[ăa]|transcri\w*.*fathom|backfill (?:issue|ticket)|(?:issue|ticket)\b.{0,30}\bbackfill)\b",
    re.I,
)
EN_MARKERS = frozenset(
    "the and with for from into by on of updated fixed prepared improved reviewed checked "
    "completed created confirmed planned designed revised built configured corrected "
    "website course courses content delivery planning support alignment checkout campaign "
    "settings students payment updates pages page access account registration email workflow "
    "coordination reliability reporting performance hosting training materials subscribers "
    "meetings meeting release practice testing results customer orders overdue invoice invoices invoicing".split()
)
RO_MARKERS = frozenset(
    "și pentru din prin pe la către celor unei acest accesul actualizat actualizarea "
    "configurarea pregătire pregătirea îmbunătățit îmbunătățirea revizuire revizuirea "
    "verificare verificarea corectare corectarea reparare publicarea coordonarea livrarea "
    "sesiuni întâlnire întâlniri calendarul pagină pagini paginii materialele clienți "
    "clienților conținut cursanți cursurilor cursului înscriere înscrierilor funcționarea "
    "modificarea stabilirea organizarea planificarea magazinului clarificarea plăților "
    "notificărilor verificat finalizat ajustarea discuție pregătit pregătită pregătiți formularul formularele".split()
)
RO_PUBLIC_WORDS = tuple(RO_MARKERS | {
    "Acces", "Actualizări", "Calendar", "Coordonare", "Cursuri", "Formulare", "Magazin",
    "Materiale", "Mesaje", "Pagini", "Plăți", "Program", "Site", "Înscrieri", "Comunicare",
    "Funcționare", "Notificări", "Comenzi", "Asistență", "Prezentare", "Sprijin",
})
EN_PUBLIC_WORDS = ("Registration", "Practice", "Campaigns", "Course", "Courses", "Materials")
EN_LEAK = EN_MARKERS - {"email"}


def _without_diacritics(word: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFD", word) if not unicodedata.combining(char))


RO_LEAK = {_without_diacritics(word) for word in RO_MARKERS - {"pe", "la", "din"}}
INTERNAL_PREFIXES = {"SC", "ES", "Daily meetings"}
TAG_WORK = {
    "Technical development": "technical_development", "System development": "system_development",
    "Content writing": "content_writing", "Web content": "content_production",
    "Project Management": "coordination", "Mazilu — Sesiuni de lucru": "coordination",
    "Business development": "marketing", "Marketing": "marketing", "Operations": "operations",
    "Customer support": "operations", "Support": "operations", "Maintenance": "maintenance",
    "Processes": "improvement",
}


class GateError(ValueError):
    """The report cannot be read or accounted for safely."""


@dataclass(frozen=True)
class Interval:
    start: datetime
    end: datetime

    @property
    def seconds(self) -> int:
        return (self.end - self.start) // (timedelta(seconds=1))

    def overlap(self, other: Interval):
        return min(self.end, other.end) - max(self.start, other.start)


def instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None or parsed.microsecond:
        raise GateError("timestamps must have a timezone and whole-second precision")
    return parsed.astimezone(timezone.utc)


def interval(value: Mapping) -> Interval:
    start, end = instant(value["start"]), instant(value["end"])
    if end <= start:
        raise GateError("end must follow start")
    return Interval(start, end)


def language_for(prefix: str, routing: Mapping) -> tuple[str, str]:
    languages = routing.get("client_language", {})
    language = languages.get(prefix)
    if language is None:
        return "ro", "missing-client-language"
    if language not in {"ro", "en"}:
        raise GateError("routing contains an unsupported client language")
    return language, ""


def has_language(body: str, language: str) -> bool:
    words = {word.casefold() for word in WORD.findall(body)}
    if language == "en":
        return len(words & EN_MARKERS) >= 2 and not (
            {_without_diacritics(word) for word in words} & RO_LEAK or re.search(r"[ăâîșşțţ]", body, re.I)
        )
    return len(words & RO_MARKERS) >= 2 and not words & EN_LEAK


def description_rules(description: str, row: Mapping, language: str) -> list[str]:
    prefix = row.get("client")
    issue = row.get("issue")
    expected = f"{prefix} — " + (f"[{issue}] " if issue else "")
    if not description.startswith(expected):
        return ["R1_FORMAT"]
    body = description[len(expected):]
    initiative, separator, deliverable = body.partition(": ")
    if (not separator or not initiative.strip() or not deliverable.strip()
            or "[" in body or "]" in body
            or (not issue and initiative != row.get("initiative"))):
        return ["R1_FORMAT"]
    rules = []
    prose = re.sub(r"[.!?]$", "", body)
    if (not 6 <= len(WORD.findall(body)) <= 15 or len(description) > 110
            or re.search(r"[!?]|\.(?:\s|$)", prose)
            or any(unicodedata.category(char).startswith("C") for char in description)
            or sum(body.count(char) for char in ",;") > 2):
        rules.append("R2_LENGTH")
    if prefix not in INTERNAL_PREFIXES and INTERNAL.search(body):
        rules.append("R4_INTERNAL_LEAK")
    if PRIVATE_OR_TECHNICAL.search(body):
        rules.append("R3_UNSAFE_TEXT")
    else:
        try:
            validate_invoice_text(f"{prefix} — {body}", public_terms=RO_PUBLIC_WORDS if language == "ro" else EN_PUBLIC_WORDS)
            if language == "ro" and re.search(
                r"\b(?:clientul|clienta|cursantul|cursanta|destinatarul|participanta?|participantul)"
                r"\s+(?:(?:numit[ăa]?|pe nume)\s+)?[A-ZĂÂÎȘȚ][^\W\d_]+\b",
                body,
            ):
                rules.append("R3_UNSAFE_TEXT")
        except CavemanValidationError:
            rules.append("R3_UNSAFE_TEXT")
    if not has_language(body, language):
        rules.append("R13_WRONG_LANGUAGE")
    return rules


def report_routes(routing: Mapping) -> dict[tuple[str, str, str], str]:
    lifecycle = [value["activation"]["route"] for value in routing.get("client_lifecycle_routes", [])]
    result = {}
    for route in [*routing.get("session_routes", []), *routing.get("meeting_routes", []), *lifecycle]:
        if route.get("billable") is True:
            for tag in route["tag_names"]:
                result[route["prefix"], route["project_name"], tag] = route["project_suffix"]
    return result


def _snapshot_entries(snapshot: Mapping, routing: Mapping, window: Interval):
    if (snapshot.get("complete") is not True or snapshot.get("status") != "ok"
            or snapshot.get("member_id") != routing.get("clockify_user_id")
            or snapshot.get("workspace_id") != routing.get("workspace_id")):
        raise GateError("Clockify readback is incomplete or belongs to a different member")
    coverage = interval(snapshot)
    if coverage.start > window.start or coverage.end < window.end:
        raise GateError("Clockify readback does not cover the whole report")
    entries = snapshot.get("entries")
    if not isinstance(entries, list):
        raise GateError("Clockify readback is missing entries")
    return [(interval(entry), entry.get("project_id_suffix")) for entry in entries]


def segment_interval(row: Mapping) -> Interval:
    span = interval(row)
    if row.get("seconds") not in (None, "") and str(row["seconds"]) != str(span.seconds):
        raise GateError("R8_CONSERVATION: source seconds disagree with exact interval")
    return span


def read_live_clockify(rows: list[dict], routing: dict) -> dict:
    """Collect live status from the existing paginated, read-only client."""
    from scripts.clockify_sync_collect import clockify_env_candidates, fetch_clockify, load_env_file

    spans = [segment_interval(row) for row in rows]
    if not spans:
        raise GateError("a live report must contain input segments")
    start, end = min(span.start for span in spans), max(span.end for span in spans)
    if end > datetime.now(timezone.utc):
        raise GateError("live readback cannot cover future report segments")
    env = load_env_file(clockify_env_candidates(), ["CLOCKIFY_API_KEY", "CLOCKIFY_WORKSPACE_ID"])
    if env.get("CLOCKIFY_WORKSPACE_ID") != routing.get("workspace_id"):
        raise GateError("Clockify credentials do not match the billing workspace")
    snapshot = fetch_clockify(env, {**routing, "clockify_bounded_overlap": False}, start, end)
    return {
        "start": start.isoformat(), "end": end.isoformat(), "member_id": routing["clockify_user_id"],
        "workspace_id": routing["workspace_id"],
        "complete": snapshot.get("complete"), "status": snapshot.get("status"),
        "entries": [{field: entry.get(field) for field in ("start", "end", "project_id_suffix")}
                    for entry in snapshot.get("entries", [])],
    }


def _issue_rules(row: Mapping) -> list[str]:
    issue = row.get("issue")
    if issue:
        evidence = row.get("issue_evidence")
        if not ISSUE.fullmatch(issue) or not evidence or issue not in re.findall(r"(?<![\w-])SER-[1-9][0-9]*(?![\w-])", evidence):
            return ["R6_UNSUPPORTED_ISSUE"]
    elif not row.get("initiative") or row.get("issue_link") != "needs-issue-link":
        return ["R6_NEEDS_ISSUE_LINK"]
    return []


def _candidate(row: Mapping, language: str) -> tuple[str, list[str], bool]:
    description = row.get("description") or ""
    supplied_title = row.get("source_title", "")
    if supplied_title:
        title = editorial.clean_report_title(supplied_title, row["client"], row.get("issue"))
        if not row.get("issue") and not title.startswith(f"{row.get('initiative')}: "):
            title = f"{row.get('initiative')}: {title}"
        prefix = f"{row['client']} — "
        if row.get("issue"):
            prefix += f"[{row['issue']}] "
        preferred = prefix + title
        if not description_rules(preferred, row, language):
            return preferred, [], True
    rules = description_rules(description, row, language)
    # A single deterministic repair moves a matching legacy tracker suffix.
    issue = row.get("issue")
    legacy_prefix, legacy_suffix = f"{row['client']} — ", f" [{issue}]"
    if rules == ["R1_FORMAT"] and issue and description.startswith(legacy_prefix) and description.endswith(legacy_suffix):
        description = legacy_prefix + f"[{issue}] " + description[len(legacy_prefix):-len(legacy_suffix)]
        rules = description_rules(description, row, language)
    return description, rules, False


def _admission_rules(row: Mapping, routes: Mapping, language: str) -> tuple[str, list[str], bool]:
    rules = _issue_rules(row)
    prefix, project, tag = row["client"], row.get("project"), row.get("tag")
    if (tag not in TAG_WORK or prefix in INTERNAL_PREFIXES or (prefix, project, tag) not in routes
            or row.get("work_type") != TAG_WORK.get(tag)
            or editorial.conflicts_with_report_level(
                row.get("work_type", ""), project, row.get("technical_detail") or ""
            )):
        rules.append("R7_RATE_CARD")
    if prefix not in INTERNAL_PREFIXES and any(
        INTERNAL.search(row.get(field) or "") for field in ("technical_detail", "source_context", "description", "source_title")
    ):
        rules.append("R4_INTERNAL_LEAK")
    if not row.get("review_id") or not row.get("source"):
        rules.append("R8_UNBOUND_SEGMENT")
    description, wording_rules, from_title = _candidate(row, language)
    return description, sorted(set(rules + wording_rules)), from_title


def build_report(rows: list[dict], routing: Mapping, snapshot: Mapping) -> dict:
    """Partition every exact interval once, retaining all evidence in Tab 2."""
    if not rows:
        raise GateError("the report has no input segments")
    spans = [segment_interval(row) for row in rows]
    window = Interval(min(span.start for span in spans), max(span.end for span in spans))
    try:
        live = _snapshot_entries(snapshot, routing, window)
    except (AttributeError, GateError, KeyError, TypeError, ValueError):
        live = None
    routes = report_routes(routing)
    exact, review_ids = set(), set()
    meetings = defaultdict(list)
    clusters = defaultdict(list)
    details, quarantined, approved = [], [], []
    for index, (row, span) in enumerate(zip(rows, spans), start=1):
        prefix = row["client"]
        language, warning = language_for(prefix, routing)
        project = row.get("project", "")
        description, rules, from_title = _admission_rules(row, routes, language)
        review_id = row.get("review_id", "")
        suggested_issue = ""
        if not row.get("issue") and row.get("issue_candidates"):
            suggested_issue = editorial.suggest_report_issue(
                row["issue_candidates"], prefix=prefix, day=datetime.fromisoformat(row["start"]).date(),
                evidence=" ".join(row.get(field) or "" for field in ("initiative", "technical_detail")),
            )
        evidence = {
            "segment_number": index, "review_id": review_id, "client": prefix, "project": project,
            "parent_review_id": row.get("parent_review_id", ""), "tag": row.get("tag", ""),
            "start": span.start.isoformat(), "end": span.end.isoformat(), "seconds": span.seconds,
            "source": row.get("source", ""), "technical_detail": row.get("technical_detail", ""),
            "language_warning": warning, "suggested_issue": suggested_issue,
        }
        details.append(evidence)
        identities = {(span, project), (span, row.get("source_project") or project)}
        if not identities.isdisjoint(exact):
            rules.append("R10_EXACT_DUPLICATE")
        exact.update(identities)
        if review_id in review_ids:
            rules.append("R8_DUPLICATE_REVIEW_ID")
        review_ids.add(review_id)
        if (row.get("is_meeting") is True or str(row.get("is_meeting")).casefold() == "true"
                or row.get("source", "").casefold() in {"fathom", "meet", "google meet"}):
            if any(span.overlap(previous).total_seconds() * 5 > 4 * min(previous.seconds, span.seconds)
                   for previous in meetings[prefix]):
                rules.append("R10_MEETING_OVERLAP")
            meetings[prefix].append(span)
        if live is None:
            rules.append("R11_LIVE_UNVERIFIED")
        else:
            suffix = routes.get((prefix, project, row.get("tag")))
            overlaps = [(other, other_suffix) for other, other_suffix in live if span.overlap(other).total_seconds() > 0]
            if suffix and any(span == other and suffix == other_suffix for other, other_suffix in overlaps):
                rules.append("R11_ALREADY_POSTED")
            elif overlaps:
                rules.append("R11_LIVE_OVERLAP")
        if rules:
            quarantined.append({**evidence, "rule_codes": sorted(set(rules)), "gate_status": "FAIL"})
            continue
        key = (prefix, project, row.get("issue") or row["initiative"], row["work_type"])
        clusters[key].append((evidence, row, description, language, from_title))
    summary_keys = set()
    for key, members in clusters.items():
        seconds = sum(evidence["seconds"] for evidence, *_ in members)
        if seconds <= 300:
            quarantined.extend({**evidence, "rule_codes": ["R9_UNASSOCIATED_MICRO"], "gate_status": "FAIL"}
                               for evidence, *_ in members)
            continue
        # The validated title wins over alternate wording for the same key.
        _, row, description, language, _ = next(
            (member for member in members if member[4]),
            members[0],
        )
        summary_key = (key[1], description)
        if summary_key in summary_keys or len({member[1]["tag"] for member in members}) != 1:
            quarantined.extend({**evidence, "rule_codes": ["R8_INCOMPATIBLE_CLUSTER"], "gate_status": "FAIL"}
                               for evidence, *_ in members)
            continue
        summary_keys.add(summary_key)
        for evidence, *_ in members:
            evidence.update(consolidation_key=list(key), canonical_description=description)
        suggestions = {evidence["suggested_issue"] for evidence, *_ in members if evidence["suggested_issue"]}
        approved.append({
            "consolidation_key": list(key), "client": key[0], "project": key[1],
            "tag": row["tag"], "language": language, "description": description,
            "issue": row.get("issue", ""), "initiative": row.get("initiative", ""),
            "issue_link": "" if row.get("issue") else "needs-issue-link",
            "language_warning": language_for(key[0], routing)[1],
            "suggested_issue": next(iter(suggestions)) if len(suggestions) == 1 else "",
            "segment_count": len(members), "seconds": seconds,
            "clockify_live_status": "Clean", "gate_status": "PASS", "gate_version": VERSION,
        })

    violations = sum(not approval_passes(row, routing) for row in approved)
    seconds_in = sum(span.seconds for span in spans)
    seconds_out = sum(row["seconds"] for row in approved + quarantined)
    if seconds_in != seconds_out or sum(row["segment_count"] for row in approved) + len(quarantined) != len(rows):
        raise GateError("R8_CONSERVATION: exact duration or segment count differs")
    tab3 = sorted(quarantined, key=lambda row: row["segment_number"])
    return {
        "tabs": {APPROVAL: approved, DETAILS: details, QUARANTINE: tab3},
        "summary": {
            "gate_version": VERSION, "tab1_violations": violations, "total_input_rows": len(rows),
            "tab1_approved_rows": len(approved), "tab2_segment_rows": len(details),
            "tab3_quarantined_rows": len(tab3),
            "violations_by_rule": dict(sorted(Counter(rule for row in tab3 for rule in row["rule_codes"]).items())),
            "seconds_input": seconds_in, "seconds_tab1_plus_tab3": seconds_out,
            "minutes_input": seconds_in / 60, "minutes_tab1_plus_tab3": seconds_out / 60,
            "live_readback_complete": live is not None,
        },
    }


def approval_passes(row: Mapping, routing: Mapping) -> bool:
    return (
        row.get("gate_status") == "PASS" and row.get("gate_version") == VERSION
        and row.get("clockify_live_status") == "Clean"
        and type(row.get("seconds")) is int and row["seconds"] > 300
        and row.get("language") == language_for(row.get("client", ""), routing)[0]
        and row.get("client") not in INTERNAL_PREFIXES
        and (row.get("client"), row.get("project"), row.get("tag")) in report_routes(routing)
        and bool(row.get("issue") or row.get("issue_link") == "needs-issue-link")
        and isinstance(row.get("description"), str)
        and not description_rules(row["description"], row, row["language"])
    )


def load_input(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        values = list(csv.DictReader(stream)) if path.suffix.casefold() == ".csv" else json.load(stream)
    if not isinstance(values, list) or not all(isinstance(row, dict) for row in values):
        raise GateError("report input must contain segment objects")
    return values


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--routing", type=Path, default=Path("routing.json"))
    parser.add_argument("--clockify-snapshot", type=Path, help="Local captured readback for offline audit")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--report", type=Path, required=True, help="Write the structured summary")
    parser.add_argument("--tabs-output", type=Path, help="Write the three tab datasets, including private evidence")
    args = parser.parse_args(argv)
    try:
        rows = load_input(args.input)
        routing = json.loads(args.routing.read_text(encoding="utf-8"))
        snapshot = (json.loads(args.clockify_snapshot.read_text(encoding="utf-8"))
                    if args.clockify_snapshot else read_live_clockify(rows, routing))
        report = build_report(rows, routing, snapshot)
        args.report.write_text(json.dumps(report["summary"], indent=2) + "\n", encoding="utf-8")
        if args.tabs_output:
            with tempfile.TemporaryDirectory(dir=args.tabs_output.parent) as directory:
                private = Path(directory) / "tabs.json"
                private.touch(mode=0o600)
                private.write_text(json.dumps(report["tabs"], ensure_ascii=False, indent=2) + "\n",
                                   encoding="utf-8")
                private.replace(args.tabs_output)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        # Never echo source prose, credentials, or identifiers on parse failure.
        print(f"Clockify report gate could not account for the input ({type(exc).__name__})", file=sys.stderr)
        return 2
    if args.strict and (report["summary"]["tab1_violations"] or not report["summary"]["live_readback_complete"]):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
