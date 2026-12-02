"""Run the daily read-only Clockify check, or replay saved entries with --dry-run."""

import argparse
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from itertools import groupby
import json
import os
from pathlib import Path
import stat
import sys
from tempfile import NamedTemporaryFile
import urllib.parse
import urllib.request

from scripts.clockify_sync_collect import clockify_env_candidates, clockify_get
from scripts.provider_env import load_env_file, merged_provider_environment

from . import team_check
from .team_check import local_midnight

HISTORY_DAYS = 60
DEFAULT_CHANNEL = "C02B9F8NTM0"
SLACK_POST_MESSAGE = "https://slack.com/api/chat.postMessage"
ROUTING_PATH = Path(__file__).resolve().parents[2] / "routing.json"


class DeliveryError(RuntimeError):
    """The configured alert endpoint did not acknowledge the request."""


def state_directory():
    return Path.home() / ".local/state/fleet-policy/timesheet-check"


def fetch(start, end):
    required = ("CLOCKIFY_API_KEY", "CLOCKIFY_WORKSPACE_ID")
    config = merged_provider_environment(
        load_env_file(clockify_env_candidates(), required),
        os.environ,
        required,
    )
    if config["_missing"]:
        raise RuntimeError("Credențialele Clockify lipsesc.")
    routing = json.loads(ROUTING_PATH.read_text(encoding="utf-8"))
    workspace = config["CLOCKIFY_WORKSPACE_ID"]
    member = routing.get("clockify_user_id")
    if not member or workspace != routing.get("workspace_id"):
        raise RuntimeError(
            "Workspace-ul Clockify sau utilizatorul de referință nu corespunde rutării."
        )
    root = f"/workspaces/{workspace}"

    def paged(path, **filters):
        page, results = 1, []
        while True:
            query = urllib.parse.urlencode({"page": page, "page-size": 500, **filters})
            batch = clockify_get(f"{root}/{path}?{query}", config)
            if not isinstance(batch, list):
                raise RuntimeError("Clockify a răspuns în format neașteptat.")
            results.extend(batch)
            if len(batch) < 500:
                return results
            page += 1

    users = paged("users", status="ALL")
    projects = {
        project["id"]: project
        for archived in ("false", "true")
        for project in paged("projects", archived=archived)
    }
    clients = {client["id"]: client["name"] for client in paged("clients")}
    tags = {tag["id"]: tag["name"] for tag in paged("tags")}
    start_time = local_midnight(start).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_time = local_midnight(end + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows, errors = [], []
    for user in users:
        user_id = user["id"]
        try:
            entries = paged(
                f"user/{user_id}/time-entries", start=start_time, end=end_time
            )
        except (OSError, ValueError, RuntimeError) as error:
            errors.append(
                f"{user.get('name') or 'Membru necunoscut'}: {type(error).__name__}"
            )
            continue
        for entry in entries:
            project = projects.get(entry.get("projectId"), {})
            rows.append(
                {
                    "id": entry["id"],
                    "user": user.get("name"),
                    "me": user_id == member,
                    "desc": entry.get("description"),
                    "project": project.get("name"),
                    "client": clients.get(project.get("clientId")),
                    "tags": [tags.get(tag, tag) for tag in entry.get("tagIds") or []],
                    "billable": entry.get("billable"),
                    "start": entry["timeInterval"]["start"],
                    "end": entry["timeInterval"].get("end"),
                    "rate": (entry.get("hourlyRate") or {}).get("amount"),
                }
            )
    return rows, errors


def write_private(path, text):
    with NamedTemporaryFile(
        dir=path.parent, encoding="utf-8", mode="w", delete=False
    ) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(text)
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def save_entries(directory, rows, start, end):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    by_month = defaultdict(list)
    for row in rows:
        by_month[row["start"][:7]].append(row)
    month = local_midnight(start).date().replace(day=1)
    last_day = (local_midnight(end + timedelta(days=1)) - timedelta(seconds=1)).date()
    while month <= last_day:
        name = f"{month:%Y-%m}"
        write_private(
            directory / f"entries-{name}.private.json",
            json.dumps(by_month[name], ensure_ascii=False),
        )
        month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)


def slack_payload(report, channel=DEFAULT_CHANNEL, errors=()):
    lines = [
        f"*Verificarea pontajului, {report.period}*",
        f"Intrări verificate: {report.entries_checked}. Semnale: {len(report.flags)}.",
    ]
    for person, flags in groupby(report.flags, key=lambda flag: flag.entry["user"]):
        name = (
            " ".join(person.split())
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        lines += ["", f"*{name}*"]
        for flag in flags:
            entry = flag.entry
            when = entry["s"].astimezone(team_check.TZ).strftime("%d.%m %H:%M")
            reference = team_check.entry_reference(entry)
            lines.append(
                f"• {when} · {flag.hours:.2f} h · #{reference} — "
                f"{flag.kind}: {flag.reason}. {flag.question}"
            )
    if errors:
        lines += [
            "",
            f":warning: Citire incompletă din Clockify pentru {len(errors)} membri.",
        ]
    return {
        "channel": channel,
        "text": "\n".join(lines),
        "parse": "none",
        "unfurl_links": False,
        "unfurl_media": False,
    }


def structured_payload(report, count, errors, message):
    return {
        "day": str(report.start),
        "entries_fetched": count,
        "flags": [
            {
                "person": flag.entry["user"],
                "days": flag.entry["day"].strftime("%d.%m"),
                "hours": f"{flag.hours:.2f}",
                "client": flag.entry.get("client") or "–",
                "description": team_check.report_description(flag.entry),
                "kind": flag.kind,
                "reason": flag.reason,
                "question": flag.question,
            }
            for flag in report.flags
        ],
        "fetch_errors": errors,
        "markdown": team_check.markdown(report),
        "slack_text": message["text"],
    }


def delivery_environment():
    env = dict(os.environ)
    env.pop("SLACK_BOT_TOKEN", None)
    slack_file = Path.home() / ".config/serenichron/slack.env"
    if slack_file.is_file():
        if stat.S_IMODE(slack_file.stat().st_mode) != 0o600:
            raise DeliveryError("Fișierul local Slack trebuie să aibă modul 600.")
        env["SLACK_BOT_TOKEN"] = load_env_file(
            [str(slack_file)], ("SLACK_BOT_TOKEN",)
        ).get("SLACK_BOT_TOKEN", "")
    return env


def post_json(url, payload, *, token=None):
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


def post_to_slack(payload, token):
    try:
        result = json.loads(post_json(SLACK_POST_MESSAGE, payload, token=token))
    except (OSError, ValueError):
        raise DeliveryError("Slack chat.postMessage nu a confirmat primirea.") from None
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise DeliveryError("Slack chat.postMessage a respins mesajul.")


def deliver(report, count, errors, env):
    if not report.flags:
        return False

    channel = env.get("SLACK_TIMESHEET_CHANNEL_ID") or DEFAULT_CHANNEL
    message = slack_payload(report, channel, errors)
    token = env.get("SLACK_BOT_TOKEN")
    slack_hook = env.get("SLACK_TIMESHEET_WEBHOOK_URL")
    alert_hook = env.get("TIMESHEET_ALERT_WEBHOOK_URL")
    if token:
        post_to_slack(message, token)
    elif slack_hook:
        try:
            post_json(
                slack_hook,
                {key: value for key, value in message.items() if key != "channel"},
            )
        except (OSError, ValueError):
            raise DeliveryError("Webhook-ul Slack nu a confirmat primirea.") from None
    if alert_hook:
        try:
            post_json(alert_hook, structured_payload(report, count, errors, message))
        except (OSError, ValueError):
            raise DeliveryError(
                "Webhook-ul de alerte nu a confirmat primirea."
            ) from None
    return bool(token or slack_hook or alert_hook)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "day",
        nargs="?",
        type=date.fromisoformat,
        help="YYYY-MM-DD (default: yesterday in Bucharest)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the Slack JSON from saved entries without sending or writing",
    )
    args = parser.parse_args(argv)
    day = args.day or datetime.now(team_check.TZ).date() - timedelta(days=1)
    start = day - timedelta(days=HISTORY_DAYS)
    state = state_directory()
    entries_dir = state / "entries"
    channel = os.environ.get("SLACK_TIMESHEET_CHANNEL_ID") or DEFAULT_CHANNEL
    if args.dry_run:
        if not any(entries_dir.glob("entries-????-??.private.json")):
            parser.error("No saved Clockify entries found.")
        first, stop = local_midnight(start), local_midnight(day + timedelta(days=1))
        rows = [
            row
            for row in team_check.load_saved_entries(entries_dir)
            if row.get("start") and first <= team_check.entry_time(row["start"]) < stop
        ]
        # Replay the regular 09:00 Bucharest run when evaluating open timers.
        replay_time = datetime.combine(day + timedelta(days=1), time(9), team_check.TZ)
        report = team_check.check(rows, day, day, now=replay_time)
        print(
            json.dumps(
                slack_payload(report, channel) if report.flags else None,
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    try:
        rows, errors = fetch(start, day)
        if errors and not rows:
            print(
                f"{day}: verificarea pontajului a eșuat. "
                f"Nu sunt intrări disponibile după erorile de citire ({len(errors)}).",
                file=sys.stderr,
            )
            return 1
        report = team_check.check(rows, day, day)
        if not errors:
            save_entries(entries_dir, rows, start, day)
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = structured_payload(
            report, len(rows), errors, slack_payload(report, channel, errors)
        )
        write_private(
            state / f"verificare-{day}.md", team_check.markdown(report, errors)
        )
        write_private(
            state / f"verificare-{day}.json",
            json.dumps(payload, ensure_ascii=False, indent=1),
        )
        posted = bool(report.flags) and deliver(
            report, len(rows), errors, delivery_environment()
        )
    except (OSError, ValueError, RuntimeError) as error:
        detail = (
            str(error) if isinstance(error, DeliveryError) else type(error).__name__
        )
        print(f"{day}: verificarea pontajului a eșuat ({detail}).", file=sys.stderr)
        return 1
    print(
        f"{day}: {report.entries_checked} intrări verificate, {len(report.flags)} semnale, "
        f"{len(errors)} erori de citire. Alertă trimisă: {'da' if posted else 'nu'}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
