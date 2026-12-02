from datetime import date, datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

from scripts.timesheet_check import daily_check, team_check


DAY = date(2026, 11, 30)
NOW = datetime(2026, 12, 1, 7, tzinfo=timezone.utc)
GOOD = "AC — Reviewed import settings and validation"


def entry(number, hour, duration, description=GOOD, **changes):
    start = datetime(2026, 11, 30, hour, tzinfo=timezone.utc)
    end = start + timedelta(hours=duration) if duration is not None else None
    return {
        "id": f"{number:024x}",
        "user": "Team member",
        "me": False,
        "project": "Example Level 1",
        "client": "Private Client",
        "desc": description,
        "billable": True,
        "start": start.isoformat(),
        "end": end.isoformat() if end else None,
        **changes,
    }


class TimesheetPolicyTests(unittest.TestCase):
    def check(self, *rows):
        return team_check.check(rows, DAY, DAY, now=NOW).flags

    def test_description_quality_checks_prefix_and_work_words(self):
        flags = self.check(
            entry(1, 7, 0.1, "Reviewed import settings and validation"),
            entry(2, 8, 0.1, "LONG — Reviewed import settings and validation"),
            entry(3, 9, 0.1, "AC — misc content edits"),
            entry(4, 10, 0.1, "AC — reviewed import settings"),
            entry(5, 11, 0.1, "AC — daily sync"),
            entry(6, 12, 0.1),
            entry(7, 13, 0.1, "AC — Course update"),
            entry(8, 14, 0.1, "AC — [SER-123] manual QA"),
            entry(9, 15, 0.1, "AC — [SER-123] daily sync"),
        )
        self.assertEqual(
            [
                (1, "missing_prefix"),
                (2, "missing_prefix"),
                (3, "generic"),
                (4, "short"),
                (7, "generic"),
                (8, "short"),
            ],
            [(int(flag.entry["id"], 16), flag.rule) for flag in flags],
        )

    def test_split_blocks_add_up_to_more_than_four_hours(self):
        flags = self.check(
            entry(1, 6, 2.5),
            entry(2, 10, 2, GOOD.lower()),
            entry(3, 13, 2, GOOD, user="Different team member"),
        )
        self.assertEqual(["repeated_description"], [flag.rule for flag in flags])
        self.assertIn("4.5 h", flags[0].reason)

    def test_four_hours_and_recurring_work_are_exempt_from_repeat_rule(self):
        self.assertEqual(
            [],
            self.check(
                entry(1, 6, 2),
                entry(2, 8, 2),
                entry(3, 11, 2.5, "AC — daily sync"),
                entry(4, 14, 2, "AC — daily sync"),
            ),
        )

    def test_level_conflict_uses_real_project_name_shape(self):
        flags = self.check(
            entry(1, 6, 1),
            entry(2, 9, 1, project="Example Level 2"),
        )
        self.assertEqual(["mixed_levels"], [flag.rule for flag in flags])

    def test_existing_time_checks_and_exact_double(self):
        history = [
            entry(
                i,
                8,
                1,
                start=f"2026-11-{20 + i:02}T08:00:00Z",
                end=f"2026-11-{20 + i:02}T09:00:00Z",
            )
            for i in range(1, 4)
        ]
        flags = self.check(
            *history,
            entry(4, 8, 2),
            entry(5, 10, 4.5, "AC — Reviewed system flows and logs"),
            entry(6, 15, 4, "AC — Updated deployment checks and docs"),
            entry(7, 20, None),
        )
        self.assertTrue(
            {"jump", "long_entry", "long_day", "running_timer"}
            <= {flag.rule for flag in flags}
        )

    def test_parallel_caps_and_cross_client_overlap_are_independent(self):
        flags = self.check(
            entry(1, 8, 2, me=True),
            entry(2, 8, 2, me=True),
            entry(3, 8, 2, me=True, client="Other Client"),
        )
        self.assertTrue(
            {"parallel_day", "parallel_month", "cross_client"}
            <= {flag.rule for flag in flags}
        )

    def test_cross_client_overlap_is_reported_on_the_day_it_occurs(self):
        rows = [
            entry(1, 21, 2, me=True),
            entry(
                2,
                22,
                1,
                me=True,
                client="Other Client",
                start="2026-11-30T22:30:00Z",
                end="2026-11-30T23:30:00Z",
            ),
        ]
        next_day = DAY + timedelta(days=1)
        for day, expected_minutes in ((DAY, []), (next_day, [30])):
            with self.subTest(day=day):
                report = team_check.check(rows, day, day, now=NOW)
                self.assertEqual(1, report.entries_checked)
                flags = [flag for flag in report.flags if flag.rule == "cross_client"]
                self.assertEqual(
                    [
                        f"{minutes} min de ceas facturate la mai mulți clienți în ziua {day}"
                        for minutes in expected_minutes
                    ],
                    [flag.reason for flag in flags],
                )

    def test_cross_client_overlap_is_split_at_local_midnight(self):
        rows = [
            entry(1, 21, 2, me=True),
            entry(
                2,
                21,
                1,
                me=True,
                client="Other Client",
                start="2026-11-30T21:45:00Z",
                end="2026-11-30T22:45:00Z",
            ),
        ]
        next_day = DAY + timedelta(days=1)
        for day, minutes in ((DAY, 15), (next_day, 45)):
            with self.subTest(day=day):
                report = team_check.check(rows, day, day, now=NOW)
                flags = [flag for flag in report.flags if flag.rule == "cross_client"]
                self.assertEqual(1, len(flags))
                self.assertIn(f"{minutes} min", flags[0].reason)

    def test_cross_client_overlap_threshold_applies_before_midnight_split(self):
        rows = [
            entry(1, 21, 2, me=True),
            entry(
                2,
                21,
                1,
                me=True,
                client="Other Client",
                start="2026-11-30T21:56:00Z",
                end="2026-11-30T22:04:00Z",
            ),
        ]
        report = team_check.check(rows, DAY, DAY + timedelta(days=1), now=NOW)
        flags = [flag for flag in report.flags if flag.rule == "cross_client"]
        self.assertEqual(2, len(flags))
        self.assertTrue(all(flag.reason.startswith("4 min") for flag in flags))


class DailyTimesheetTests(unittest.TestCase):
    def test_read_errors_with_no_entries_fail_without_overwriting_report(self):
        with TemporaryDirectory() as directory:
            state = Path(directory)
            saved = state / f"verificare-{DAY}.json"
            saved.write_text("original", encoding="utf-8")
            with (
                patch.object(daily_check, "state_directory", return_value=state),
                patch.object(
                    daily_check, "fetch", return_value=([], ["Member: HTTPError"])
                ),
                patch.object(daily_check, "deliver") as deliver,
                patch("sys.stdout", new_callable=StringIO) as stdout,
                patch("sys.stderr", new_callable=StringIO) as stderr,
            ):
                self.assertEqual(1, daily_check.main([str(DAY)]))
            deliver.assert_not_called()
            self.assertEqual("", stdout.getvalue())
            self.assertIn("erorile de citire (1)", stderr.getvalue())
            self.assertEqual([saved], list(state.iterdir()))
            self.assertEqual("original", saved.read_text(encoding="utf-8"))

    def test_empty_successful_read_still_writes_report_without_alert(self):
        with TemporaryDirectory() as directory:
            state = Path(directory)
            with (
                patch.object(daily_check, "state_directory", return_value=state),
                patch.object(daily_check, "fetch", return_value=([], [])),
                patch.object(daily_check, "deliver") as deliver,
                patch("sys.stdout", new_callable=StringIO),
            ):
                self.assertEqual(0, daily_check.main([str(DAY)]))
            deliver.assert_not_called()
            self.assertTrue((state / f"verificare-{DAY}.json").is_file())

    def test_fetch_uses_local_day_bounds_and_canonical_get(self):
        requests = []
        first_page = [
            {"id": f"user-{i}", "name": f"Team member {i}"} for i in range(500)
        ]
        extra_user = {"id": "parallel-member", "name": "Parallel member"}

        def get(path, _config):
            request = urlparse(path)
            query = parse_qs(request.query)
            requests.append((request.path, query))
            if request.path.endswith("/users"):
                return first_page if query["page"] == ["1"] else [extra_user]
            if request.path.endswith("/parallel-member/time-entries"):
                return [
                    {
                        "id": "entry",
                        "description": GOOD,
                        "timeInterval": {"start": "2026-11-30T08:00:00Z"},
                    }
                ]
            return []

        with TemporaryDirectory() as directory:
            routing = Path(directory) / "routing.json"
            routing.write_text(
                json.dumps(
                    {
                        "workspace_id": "test-workspace",
                        "clockify_user_id": "parallel-member",
                    }
                ),
                encoding="utf-8",
            )
            env = {
                "CLOCKIFY_API_KEY": "fixture-key",
                "CLOCKIFY_WORKSPACE_ID": "test-workspace",
            }
            with (
                patch.object(daily_check, "ROUTING_PATH", routing),
                patch.dict(daily_check.os.environ, env, clear=True),
                patch.object(daily_check, "load_env_file", return_value={}),
                patch.object(daily_check, "clockify_get", side_effect=get),
            ):
                rows, errors = daily_check.fetch(DAY, DAY)

        self.assertEqual([], errors)
        self.assertEqual(1, len(rows))
        self.assertTrue(rows[0]["me"])
        self.assertEqual(
            [("1",), ("2",)],
            [
                tuple(params["page"])
                for path, params in requests
                if path.endswith("/users")
            ],
        )
        self.assertEqual(
            {
                "page": ["1"],
                "page-size": ["500"],
                "start": ["2026-11-29T22:00:00Z"],
                "end": ["2026-11-30T22:00:00Z"],
            },
            requests[-1][1],
        )

    def test_slack_format_escapes_staff_name_and_excludes_client_text(self):
        report = team_check.check(
            [entry(1, 8, 1, "AC — <private|Name>", user="A & B <team>")],
            DAY,
            DAY,
            now=NOW,
        )
        payload = daily_check.slack_payload(report)
        self.assertEqual("C02B9F8NTM0", payload["channel"])
        self.assertEqual(
            "*Verificarea pontajului, 2026-11-30*\n"
            "Intrări verificate: 1. Semnale: 1.\n\n"
            "*A &amp; B &lt;team&gt;*\n"
            "• 30.11 10:00 · 1.00 h · #00000001 — neclar: descriere de cel mult trei cuvinte. "
            "Ce anume (pagină, test, funcționalitate, persoană)?",
            payload["text"],
        )
        self.assertFalse(payload["unfurl_links"])
        self.assertFalse(payload["unfurl_media"])

    def test_web_api_posts_exact_payload_with_bearer_auth(self):
        report = team_check.check([entry(1, 8, 1, "misc")], DAY, DAY, now=NOW)
        payload = daily_check.slack_payload(report, channel="C-TEST")
        with patch.object(daily_check.urllib.request, "urlopen") as post:
            post.return_value.__enter__.return_value.read.return_value = b'{"ok":true}'
            daily_check.post_to_slack(payload, "fixture-token")
            request = post.call_args.args[0]
            self.assertEqual("https://slack.com/api/chat.postMessage", request.full_url)
            self.assertEqual("POST", request.get_method())
            self.assertEqual(
                "Bearer fixture-token", request.get_header("Authorization")
            )
            self.assertEqual(payload, json.loads(request.data))

            post.return_value.__enter__.return_value.read.return_value = b'{"ok":false}'
            with self.assertRaises(daily_check.DeliveryError):
                daily_check.post_to_slack(payload, "fixture-token")

    def test_clean_day_never_posts_to_any_destination(self):
        report = team_check.check([entry(1, 8, 1)], DAY, DAY, now=NOW)
        with patch.object(daily_check.urllib.request, "urlopen") as post:
            self.assertFalse(
                daily_check.deliver(
                    report,
                    1,
                    [],
                    {
                        "SLACK_BOT_TOKEN": "fixture-token",
                        "SLACK_TIMESHEET_WEBHOOK_URL": "https://example.test/slack",
                        "TIMESHEET_ALERT_WEBHOOK_URL": "https://example.test/webhook",
                    },
                )
            )
        post.assert_not_called()

    def test_webhook_fallback_and_bot_precedence(self):
        report = team_check.check([entry(1, 8, 1, "misc")], DAY, DAY, now=NOW)
        env = {
            "SLACK_TIMESHEET_WEBHOOK_URL": "https://example.test/slack",
            "TIMESHEET_ALERT_WEBHOOK_URL": "https://example.test/webhook",
        }
        with patch.object(daily_check.urllib.request, "urlopen") as post:
            post.return_value.__enter__.return_value.read.return_value = b'{"ok":true}'
            self.assertTrue(daily_check.deliver(report, 1, [], env))
            self.assertEqual(
                ["https://example.test/slack", "https://example.test/webhook"],
                [call.args[0].full_url for call in post.call_args_list],
            )
            post.reset_mock()
            self.assertTrue(
                daily_check.deliver(
                    report, 1, [], {**env, "SLACK_BOT_TOKEN": "fixture"}
                )
            )
            self.assertEqual(
                [
                    "https://slack.com/api/chat.postMessage",
                    "https://example.test/webhook",
                ],
                [call.args[0].full_url for call in post.call_args_list],
            )

    def test_dry_run_uses_saved_entries_and_leaves_existing_state_alone(self):
        with TemporaryDirectory() as directory:
            state = Path(directory)
            entries = state / "entries"
            entries.mkdir()
            (entries / "entries-2026-11.private.json").write_text(
                json.dumps([entry(1, 8, 1, "misc")]), encoding="utf-8"
            )
            saved = state / f"verificare-{DAY}.json"
            saved.write_text("original", encoding="utf-8")
            with (
                patch.object(daily_check, "state_directory", return_value=state),
                patch.object(daily_check.urllib.request, "urlopen") as post,
                patch.object(daily_check, "delivery_environment") as credentials,
                patch("sys.stdout", new_callable=StringIO) as stdout,
            ):
                self.assertEqual(0, daily_check.main(["--dry-run", str(DAY)]))
            post.assert_not_called()
            credentials.assert_not_called()
            self.assertEqual("original", saved.read_text(encoding="utf-8"))
            self.assertEqual("C02B9F8NTM0", json.loads(stdout.getvalue())["channel"])


if __name__ == "__main__":
    unittest.main()
