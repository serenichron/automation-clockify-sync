"""Check saved Clockify entries and render the private Markdown digest."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path
import re
from statistics import median
from zoneinfo import ZoneInfo

from .classify import UNK, classify

TZ = ZoneInfo("Europe/Bucharest")
CLIENT_PREFIX = re.compile(r"^[A-Za-z0-9]{2,3}\s*[-–—:]\s*")
ISSUE_REFERENCE = re.compile(r"^\[ser-\d+\]\s*(?:[-–—:]\s*)?", re.IGNORECASE)
LEVEL = re.compile(r"(?:^|\s)level\s+([12])\b", re.IGNORECASE)
GENERIC = {
    "bugfixes",
    "misc content edits",
    "misc communication and admin",
    "asset updates",
    "course update",
    "insert page updates",
    "pm",
    "meeting",
    "call",
    "misc",
    "admin",
    "various tasks",
    "promo",
    "updates",
    "fixes",
    "research",
    "testing",
    "qa",
}
ROUTINE = re.compile(
    r"\b(daily (standup|sync|meet(?:ing)?)|stand-?up|inboxing|order check|insider|accounting|"
    r"customer support|operationals|payment report|weekly reports?|monthly report)\b"
)
REPEATED_DESCRIPTION_H = 4
LONG_ENTRY_H = 3
DAY_TOTAL_H = 10
JUMP_FACTOR = 2
VLAD_DAY_MULTIPLIER = 1.5
VLAD_MONTH_MULTIPLIER = 1.25
CROSS_CLIENT_MIN_SEC = 300
SEVERITY = ("alarmant", "insuficient", "neclar")


@dataclass(frozen=True)
class Flag:
    rule: str
    entry: dict
    kind: str
    reason: str
    question: str

    @property
    def hours(self):
        return (self.entry["sec"] or 0) / 3600


@dataclass(frozen=True)
class Report:
    start: date
    end: date
    entries_checked: int
    flags: list[Flag]

    @property
    def period(self):
        return (
            str(self.start) if self.start == self.end else f"{self.start} – {self.end}"
        )


def normalize(text):
    return " ".join((text or "").lower().split())


def load_saved_entries(directory):
    rows = []
    for path in sorted(directory.glob("entries-????-??.private.json")):
        rows.extend(json.loads(path.read_text(encoding="utf-8")))
    return rows


def work_description(description):
    work = CLIENT_PREFIX.sub("", description, count=1)
    return ISSUE_REFERENCE.sub("", work, count=1)


def entry_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def local_midnight(day):
    return datetime.combine(day, time(), TZ).astimezone(timezone.utc)


def prepare_entries(rows):
    by_id = {}
    for row in rows:
        if not row.get("start") or row["id"] in by_id:
            continue
        start = entry_time(row["start"])
        end = entry_time(row["end"]) if row.get("end") else None
        by_id[row["id"]] = {
            **row,
            "s": start,
            "e": end,
            "day": start.astimezone(TZ).date(),
            "sec": (end - start).total_seconds() if end else None,
            "user": row.get("user") or "Membru necunoscut",
        }
    return list(by_id.values())


def union_seconds(intervals):
    intervals = sorted(intervals)
    current_start, current_end = intervals[0]
    seconds = 0
    for start, end in intervals[1:]:
        if start > current_end:
            seconds += (current_end - current_start).total_seconds()
            current_start = start
        current_end = max(current_end, end)
    return seconds + (current_end - current_start).total_seconds()


def check(rows, start, end, *, now=None):
    """Check the selected local dates, using earlier entries for history."""
    now = now or datetime.now(timezone.utc)
    entries = prepare_entries(rows)
    history = defaultdict(list)
    for entry in entries:
        if entry["sec"] and entry["day"] < start:
            history[entry["user"], normalize(entry.get("desc"))].append(entry["sec"])

    selected = [
        entry
        for entry in entries
        if start <= entry["day"] <= end and entry["user"] != "Operational"
    ]
    flags = []

    def add(entry, rule, kind, reason, question):
        flags.append(Flag(rule, entry, kind, reason, question))

    descriptions = defaultdict(list)
    billed_days = defaultdict(list)
    for entry in sorted(selected, key=lambda x: (x["s"], x["id"])):
        hours = (entry["sec"] or 0) / 3600
        if entry["e"] is None:
            if (now - entry["s"]).total_seconds() > 8 * 3600:
                add(
                    entry,
                    "running_timer",
                    "alarmant",
                    "cronometru pornit de peste 8 ore",
                    "Ai uitat cronometrul pornit?",
                )
            continue

        description = normalize(entry.get("desc"))
        prefix = CLIENT_PREFIX.match(description)
        work = work_description(description)
        routine = bool(ROUTINE.search(work))
        if not entry.get("project"):
            add(
                entry,
                "missing_project",
                "insuficient",
                "fără proiect",
                "La ce client și proiect ține?",
            )
        if not description:
            add(
                entry,
                "missing_description",
                "neclar",
                "fără descriere",
                "Ce ai lucrat concret?",
            )
        elif not prefix:
            add(
                entry,
                "missing_prefix",
                "insuficient",
                "lipsește prefixul de client de 2–3 caractere",
                "Poți adăuga codul clientului?",
            )
        if description and not routine:
            question = "Ce anume (pagină, test, funcționalitate, persoană)?"
            if work in GENERIC:
                add(entry, "generic", "neclar", "descriere generică", question)
            elif len(re.findall(r"\b[^\W_]+\b", work)) < 4:
                add(
                    entry,
                    "short",
                    "neclar",
                    "descriere de cel mult trei cuvinte",
                    question,
                )
            elif (entry.get("client") or "").lower().startswith("tst") and classify(
                work
            )[1] == UNK:
                add(
                    entry,
                    "missing_initiative",
                    "insuficient",
                    "nu se vede inițiativa",
                    "Pentru ce inițiativă sau livrabil a fost?",
                )
        if description:
            descriptions[entry["user"], entry["day"], description].append(entry)
        if entry.get("billable"):
            billed_days[entry["user"], entry["day"]].append(entry)
        if hours > LONG_ENTRY_H:
            add(
                entry,
                "long_entry",
                "alarmant",
                f"o singură intrare de {hours:.1f} h",
                "Include și alte sarcini? Se poate împărți?",
            )
        durations = history[entry["user"], description]
        if len(durations) >= 3 and entry["sec"] > 1800:
            typical = median(durations)
            if typical > 0 and entry["sec"] >= JUMP_FACTOR * typical:
                add(
                    entry,
                    "jump",
                    "alarmant",
                    f"de {entry['sec'] / typical:.1f} ori mai mult decât de obicei ({typical / 60:.0f} min)",
                    "Ce a fost diferit de data asta?",
                )

    for (_, _, description), group in descriptions.items():
        levels = {
            match[1]
            for entry in group
            if (match := LEVEL.search(entry.get("project") or ""))
        }
        if levels == {"1", "2"}:
            add(
                group[0],
                "mixed_levels",
                "insuficient",
                "aceeași descriere pe Level 1 și Level 2 în aceeași zi",
                "Ce parte e Level 2 și de ce?",
            )
        hours = sum(entry["sec"] for entry in group) / 3600
        work = work_description(description)
        if hours > REPEATED_DESCRIPTION_H and not ROUTINE.search(work):
            add(
                group[0],
                "repeated_description",
                "insuficient",
                f"aceeași descriere acoperă {hours:.1f} h în aceeași zi",
                "Poți defalca operațiunile în intrări distincte?",
            )

    for (_, day), group in billed_days.items():
        check_billed_day(day, group, add)
    check_cross_client(entries, start, end, add)
    check_month(entries, start, end, add)

    alarms = Counter(flag.entry["user"] for flag in flags if flag.kind == "alarmant")
    flags.sort(
        key=lambda flag: (
            -alarms[flag.entry["user"]],
            flag.entry["user"],
            SEVERITY.index(flag.kind),
            flag.entry["s"],
        )
    )
    return Report(start, end, len(selected), flags)


def check_billed_day(day, group, add):
    total = sum(entry["sec"] for entry in group) / 3600
    if total > DAY_TOTAL_H:
        add(
            group[0],
            "long_day",
            "alarmant",
            f"{total:.1f} h facturabile în ziua {day}",
            "Sunt toate corecte?",
        )

    parallel = defaultdict(list)
    for i, first in enumerate(group):
        if first.get("me"):
            parallel[first.get("client")].append(first)
        for second in group[i + 1 :]:
            if second["s"] >= first["e"]:
                break
            overlap_end = min(first["e"], second["e"])
            overlap = (overlap_end - second["s"]).total_seconds()
            shorter = min(first["sec"], second["sec"])
            longer = max(first["sec"], second["sec"])
            duplicate = (
                (second["s"] - first["s"]).total_seconds() <= 180
                and shorter >= 1200
                and shorter / longer >= 0.6
            )
            if duplicate:
                add(
                    second,
                    "similar_entry",
                    "alarmant",
                    "aceeași oră și durată ca o altă intrare",
                    "E aceeași ședință logată de două ori?",
                )
            elif not first.get("me") and overlap >= CROSS_CLIENT_MIN_SEC:
                add(
                    second,
                    "overlap",
                    "alarmant",
                    "se suprapune cu o altă intrare",
                    "Ai lucrat la amândouă în același timp?",
                )
    for group in parallel.values():
        wall_time = union_seconds((entry["s"], entry["e"]) for entry in group)
        billed_time = sum(entry["sec"] for entry in group)
        if wall_time and billed_time / wall_time > VLAD_DAY_MULTIPLIER:
            add(
                group[0],
                "parallel_day",
                "alarmant",
                f"multiplicator de {billed_time / wall_time:.2f} pe client în ziua {day} (limita {VLAD_DAY_MULTIPLIER})",
                "Verifică sesiunile paralele.",
            )


def check_cross_client(entries, start, end, add):
    # This rule follows the actual minutes billed on each Bucharest date.
    by_day = defaultdict(list)
    for entry in entries:
        if not (
            entry.get("me")
            and entry.get("billable")
            and entry["e"]
            and entry["user"] != "Operational"
        ):
            continue
        day = max(start, entry["day"])
        last_day = min(end, entry["e"].astimezone(TZ).date())
        while day <= last_day:
            next_day = day + timedelta(days=1)
            span_start = max(entry["s"], local_midnight(day))
            span_end = min(entry["e"], local_midnight(next_day))
            if span_start < span_end:
                by_day[entry["user"], day].append((span_start, span_end, entry))
            day = next_day

    for (_, day), group in by_day.items():
        group.sort(key=lambda span: (span[2]["s"], span[2]["id"]))
        overlaps = []
        for i, (_, first_end, first) in enumerate(group):
            for second_start, second_end, second in group[i + 1 :]:
                if second_start >= first_end:
                    break
                # Apply the tolerance to the full overlap, then count its local-day portion.
                overlap = min(first["e"], second["e"]) - second["s"]
                if (
                    first.get("client") != second.get("client")
                    and overlap.total_seconds() >= CROSS_CLIENT_MIN_SEC
                ):
                    overlaps.append((second_start, min(first_end, second_end), second))
        if overlaps:
            minutes = union_seconds((begin, stop) for begin, stop, _ in overlaps) / 60
            add(
                overlaps[0][2],
                "cross_client",
                "alarmant",
                f"{minutes:.0f} min de ceas facturate la mai mulți clienți în ziua {day}",
                "Poți împărți intervalele astfel încât fiecare minut să rămână la un singur client?",
            )


def check_month(entries, start, end, add):
    month_start = end.replace(day=1)
    clients = defaultdict(lambda: defaultdict(list))
    for entry in entries:
        if (
            entry.get("me")
            and entry["e"]
            and entry.get("billable")
            and month_start <= entry["day"] <= end
        ):
            clients[entry.get("client")][entry["day"]].append(entry)
    for days in clients.values():
        latest = max(days)
        if latest < start:
            continue
        wall_time = sum(
            union_seconds((entry["s"], entry["e"]) for entry in group)
            for group in days.values()
        )
        billed_time = sum(entry["sec"] for group in days.values() for entry in group)
        if wall_time and billed_time / wall_time > VLAD_MONTH_MULTIPLIER:
            add(
                min(days[latest], key=lambda entry: entry["s"]),
                "parallel_month",
                "alarmant",
                f"multiplicator lunar de {billed_time / wall_time:.2f} pe client ({end:%m.%Y}, limita {VLAD_MONTH_MULTIPLIER})",
                "Redu sesiunile paralele în restul lunii.",
            )


def entry_reference(entry):
    # A short Clockify ID suffix lets staff find the alert in the local digest.
    return entry["id"][-8:] if re.fullmatch(r"[a-fA-F0-9]{24}", entry["id"]) else "–"


def report_description(entry):
    return (entry.get("desc") or "–")[:60].replace("|", "/")


def markdown(report, errors=()):
    totals = Counter(flag.kind for flag in report.flags)
    people = {flag.entry["user"] for flag in report.flags}
    lines = [
        f"# Verificarea pontajului, {report.period}",
        "",
        f"Intrări verificate: {report.entries_checked}. Persoane cu ceva de verificat: {len(people)}.",
        "",
        f"Semnale: {totals['alarmant']} alarmante, {totals['insuficient']} insuficiente, {totals['neclar']} neclare.",
    ]
    previous = None
    for flag in report.flags:
        entry = flag.entry
        if entry["user"] != previous:
            previous = entry["user"]
            lines += [
                "",
                f"## {previous}",
                "",
                "| Ziua și ora | Ref. | Ore | Client | Descriere | Semnal | Întrebare |",
                "|---|---|---|---|---|---|---|",
            ]
        values = (
            entry["s"].astimezone(TZ).strftime("%d.%m %H:%M"),
            entry_reference(entry),
            f"{flag.hours:.2f}",
            entry.get("client") or "–",
            report_description(entry),
            f"{flag.kind}: {flag.reason}",
            flag.question,
        )
        lines.append(
            "| "
            + " | ".join(" ".join(value.split()).replace("|", "/") for value in values)
            + " |"
        )
    if errors:
        lines += ["", f"Nu am putut citi intrările pentru: {', '.join(errors)}"]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("entries_dir", type=Path)
    parser.add_argument("start", type=date.fromisoformat)
    parser.add_argument("end", type=date.fromisoformat)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(
        markdown(check(load_saved_entries(args.entries_dir), args.start, args.end)),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
