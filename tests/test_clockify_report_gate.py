"""Adversarial checks for the consolidated billing publication boundary."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import clockify_report_gate as gate
from scripts import clockify_review_batch_publication as batch
from scripts import clockify_sheet_publish as publish


ROUTING = json.loads((Path(__file__).resolve().parents[1] / "routing.json").read_text())
START = datetime(2026, 11, 12, 12, tzinfo=timezone.utc)
RO = "MB — Plăți: verificarea plăților și actualizarea paginii de comandă"
EN = "TSTP — Website: Prepared course pages and updated registration settings"


def segment(*, offset=0, seconds=600, **changes):
    return {
        "client": "TSTP", "project": "TST Prep Level 2", "tag": "Technical development",
        "work_type": "technical_development", "initiative": "Website", "issue_link": "needs-issue-link",
        "review_id": f"segment-{offset}", "source": "synthetic ledger", "description": EN,
        "start": (START + timedelta(seconds=offset)).isoformat(),
        "end": (START + timedelta(seconds=offset + seconds)).isoformat(), **changes,
    }


def snapshot(*entries, **changes):
    return {
        "start": (START - timedelta(days=1)).isoformat(), "end": (START + timedelta(days=1)).isoformat(),
        "member_id": ROUTING["clockify_user_id"], "workspace_id": ROUTING["workspace_id"],
        "complete": True, "status": "ok",
        "entries": list(entries), **changes,
    }


def build(*rows, live=None):
    return gate.build_report(list(rows), ROUTING, snapshot() if live is None else live)


class GateTest(unittest.TestCase):
    def assert_quarantined(self, rule, *rows, live=None):
        output = build(*rows, live=live)
        self.assertIn(rule, output["summary"]["violations_by_rule"])
        self.assertEqual(output["summary"]["tab1_violations"], 0)
        self.assertEqual(output["summary"]["seconds_input"], output["summary"]["seconds_tab1_plus_tab3"])
        return output

    def test_r1_prefix_and_legacy_repair(self):
        self.assert_quarantined("R1_FORMAT", segment(description=EN.replace("TSTP", "LDS")))
        row = segment(
            issue="SER-9991", issue_evidence="Synthetic issue link SER-9991 ledger record",
            description=f"{EN} [SER-9991]",
        )
        self.assertEqual(build(row)["tabs"][gate.APPROVAL][0]["description"], EN.replace(" — ", " — [SER-9991] "))

    def test_r1_linked_description_requires_an_initiative_and_deliverable(self):
        for body in (
            "Reviewed course settings and confirmed access",
            ": Reviewed course settings and confirmed access",
            "Website: ",
        ):
            with self.subTest(body=body):
                row = segment(
                    issue="SER-9991", issue_evidence="Synthetic record for SER-9991",
                    description=f"TSTP — [SER-9991] {body}",
                )
                tabs = self.assert_quarantined("R1_FORMAT", row)["tabs"]
                self.assertEqual(tabs[gate.APPROVAL], [])
                self.assertEqual(len(tabs[gate.QUARANTINE]), 1)

    def test_r2_length_sentences_and_separators(self):
        for wording in (
            "Website: Updated content",
            "Website: Updated course pages. Reviewed account settings",
            "Website: Reviewed settings, access, email, and delivery",
            "Website: Reviewed supercalifragilisticexpialidocious course settings and " + "x" * 50,
        ):
            with self.subTest(wording=wording):
                self.assert_quarantined("R2_LENGTH", segment(description=f"TSTP — {wording}"))

    def test_r3_jargon_blockers_pii_and_identifiers(self):
        for fragment in ("965 pixels", "step 9200", "commit", "blocked by", "timed out",
                         "user@example.invalid", "19:32:45", "order 54007", "MessageId"):
            with self.subTest(fragment=fragment):
                self.assert_quarantined(
                    "R3_UNSAFE_TEXT", segment(description=f"TSTP — Website: Reviewed course settings and {fragment}")
                )

    def test_r4_internal_evidence_survives_clean_rewording(self):
        for text in ("Internal billing and profit margins", "Budget anchoring drafted internally",
                     "Saved Fathom transcript", "Imported WhatsApp into local ledger"):
            with self.subTest(text=text):
                self.assert_quarantined("R4_INTERNAL_LEAK", segment(technical_detail=text))

    def test_r4_indirect_internal_work_in_either_evidence_field_is_quarantined(self):
        for text in (
            "Pregătirea facturii interne a agenției",
            "Prepared internal invoicing for the agency",
            "Recalculated our minimum acceptable profit before the client call",
            "Imported chat history for the agency from WhatsApp",
            "Archived call notes from Fathom",
        ):
            for field in ("technical_detail", "source_context"):
                with self.subTest(text=text, field=field):
                    tabs = self.assert_quarantined("R4_INTERNAL_LEAK", segment(**{field: text}))["tabs"]
                    self.assertEqual(tabs[gate.APPROVAL], [])
                    self.assertEqual(len(tabs[gate.QUARANTINE]), 1)

    def test_r4_client_facing_invoice_and_meeting_work_still_qualifies(self):
        text = "Reviewed overdue invoices and archived client meeting notes"
        tabs = build(segment(technical_detail=text))["tabs"]
        self.assertEqual(len(tabs[gate.APPROVAL]), 1)
        self.assertEqual(tabs[gate.QUARANTINE], [])

    def test_r5_clean_title_wins_and_unsafe_title_cannot_replace(self):
        title = "Website: Reviewed course pages and confirmed registration settings"
        first, second = segment(), segment(offset=800, source_title=title)
        details = build(first, second)["tabs"][gate.DETAILS]
        self.assertEqual({row["canonical_description"] for row in details}, {"TSTP — " + title})
        self.assertEqual(build(segment(source_title="Website: commit reviewed"))["tabs"][gate.APPROVAL][0]["description"], EN)

    def test_r6_issue_requires_matching_evidence_or_explicit_fallback(self):
        self.assert_quarantined(
            "R6_UNSUPPORTED_ISSUE",
            segment(issue="SER-9991", issue_evidence="SER-99911",
                    description=EN.replace(" — ", " — [SER-9991] ")),
        )
        self.assert_quarantined("R6_NEEDS_ISSUE_LINK", segment(issue_link=""))
        self.assertEqual(build(segment())["tabs"][gate.APPROVAL][0]["issue_link"], "needs-issue-link")
        candidate = {"issue": "SER-9991", "client": "TSTP", "title": "Registration settings",
                     "activity_date": "2026-11-11", "active": True}
        row = segment(issue_candidates=[candidate], technical_detail="Reviewed registration settings")
        approved = build(row)["tabs"][gate.APPROVAL][0]
        self.assertEqual(approved["suggested_issue"], "SER-9991")
        self.assertNotIn("SER-9991", approved["description"])
        row["issue_candidates"].append(candidate | {"issue": "SER-9992"})
        self.assertEqual(build(row)["tabs"][gate.APPROVAL][0]["suggested_issue"], "")

    def test_r7_rate_card_and_project_client_tag_binding(self):
        self.assert_quarantined("R7_RATE_CARD", segment(project="TST Prep Level 1"))
        self.assert_quarantined("R7_RATE_CARD", segment(
            project="TST Prep Level 1", tag="Content writing", work_type="content_writing",
            technical_detail="Implemented a new course feature",
        ))
        self.assert_quarantined("R7_RATE_CARD", segment(project="MAB Food Fairy Level 2"))

    def test_r8_grouping_exact_conservation_and_evidence_binding(self):
        report = build(segment(seconds=301), segment(offset=700, seconds=89))
        approved, = report["tabs"][gate.APPROVAL]
        self.assertEqual((approved["segment_count"], approved["seconds"]), (2, 390))
        self.assertEqual(report["summary"]["seconds_input"], 390)
        self.assertEqual({tuple(row["consolidation_key"]) for row in report["tabs"][gate.DETAILS]},
                         {tuple(approved["consolidation_key"])})
        self.assert_quarantined("R8_UNBOUND_SEGMENT", segment(source=""))
        with self.assertRaisesRegex(gate.GateError, "R8_CONSERVATION"):
            build(segment(seconds=601) | {"seconds": 600})

    def test_r9_micro_segments_require_a_cluster_over_five_minutes(self):
        report = self.assert_quarantined("R9_UNASSOCIATED_MICRO", segment(seconds=300))
        self.assertEqual(report["tabs"][gate.APPROVAL], [])
        report = build(segment(seconds=300), segment(offset=500, seconds=1))
        self.assertEqual(report["tabs"][gate.APPROVAL][0]["seconds"], 301)

    def test_r10_exact_duplicate_and_more_than_eighty_percent_meeting_overlap(self):
        row = segment(is_meeting=True)
        self.assert_quarantined("R10_EXACT_DUPLICATE", row, row | {"review_id": "copy"})
        self.assert_quarantined("R10_MEETING_OVERLAP", row, segment(offset=119, is_meeting=True))
        self.assertEqual(build(row, segment(offset=120, is_meeting=True))["summary"]["tab3_quarantined_rows"], 0)

    def test_r11_live_overlap_already_posted_and_incomplete_readback(self):
        row = segment()
        suffix = gate.report_routes(ROUTING)[(row["client"], row["project"], row["tag"])]
        live = snapshot({"start": row["start"], "end": row["end"], "project_id_suffix": suffix})
        self.assert_quarantined("R11_ALREADY_POSTED", row, live=live)
        self.assert_quarantined("R11_LIVE_OVERLAP", segment(offset=1), live=live)
        self.assert_quarantined("R11_LIVE_UNVERIFIED", row, live=snapshot(complete=False))
        self.assert_quarantined("R11_LIVE_UNVERIFIED", row, live=snapshot(start=row["end"]))

    def test_r12_quarantine_and_physical_write_seam(self):
        report = build(segment(), segment(offset=800, description="bad"))
        tabs = batch.consolidated_tab_rows(report, ROUTING)
        self.assertEqual([len(tabs[title]) for title in gate.TAB_NAMES], [2, 3, 2])
        for change in ({"gate_status": "FAIL"}, {"gate_version": "v1"}, {"description": "malformed"}):
            tampered = deepcopy(report)
            tampered["tabs"][gate.APPROVAL][0].update(change)
            with self.assertRaisesRegex(publish.PublicationError, "R12"):
                batch.consolidated_tab_rows(tampered, ROUTING)
        tabs[gate.APPROVAL][1][tabs[gate.APPROVAL][0].index("Gate Status")] = "FAIL"
        with self.assertRaisesRegex(publish.PublicationError, "R12"):
            publish._write_consolidated_tabs(None, "synthetic", tabs)
        with self.assertRaisesRegex(publish.PublicationError, "R12"):
            publish.publish(None, spreadsheet_id="synthetic", sheet_title=gate.APPROVAL.lower(),
                            template_title="Proposals", rows=[["legacy"]])

    def test_r13_wrong_or_mixed_client_language_and_unknown_warning(self):
        ro = segment(client="MB", project="MAB Food Fairy Level 2", initiative="Plăți", description=RO)
        self.assertEqual(build(ro)["tabs"][gate.APPROVAL][0]["language"], "ro")
        self.assert_quarantined("R13_WRONG_LANGUAGE", ro | {"description": RO.replace("de comandă", "and checkout")})
        self.assert_quarantined("R13_WRONG_LANGUAGE", ro | {
            "description": EN.replace("TSTP — Website", "MB — Plăți")
        })
        self.assert_quarantined("R13_WRONG_LANGUAGE", segment(
            description=EN.replace("and updated registration settings", "și verificarea accesului")
        ))
        self.assertEqual(gate.language_for("unknown", ROUTING), ("ro", "missing-client-language"))
        self.assertEqual({prefix for prefix, language in ROUTING["client_language"].items() if language == "en"},
                         {"TSTP", "LDS", "RR"})

    def test_r13_rejects_mixed_language_without_opposite_language_connectives(self):
        rows = (
            segment(description="TSTP — Website: Updated course settings, am pregatit formularul necesar"),
            segment(
                client="MB", project="MAB Food Fairy Level 2", initiative="Plăți",
                description="MB — Plăți: verificarea plăților și confirmarea taxelor overdue invoices",
            ),
        )
        for row in rows:
            with self.subTest(client=row["client"]):
                tabs = self.assert_quarantined("R13_WRONG_LANGUAGE", row)["tabs"]
                self.assertEqual(tabs[gate.APPROVAL], [])
                self.assertEqual(len(tabs[gate.QUARANTINE]), 1)

    def test_cli_json_csv_and_strict_exit(self):
        for suffix, input_text in (("json", json.dumps([segment()])), ("csv", "\n".join(
            ",".join(row) for row in (list(segment()), [str(value) for value in segment().values()])
        ))):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as work:
                source, live, summary = [Path(work) / filename for filename in (f"input.{suffix}", "live.json", "report.json")]
                source.write_text(input_text)
                live.write_text(json.dumps(snapshot()))
                args = ["--input", str(source), "--clockify-snapshot", str(live), "--report", str(summary),
                        "--routing", str(Path(__file__).resolve().parents[1] / "routing.json"), "--strict"]
                self.assertEqual(gate.main(args), 0)
                self.assertEqual(json.loads(summary.read_text())["tab1_violations"], 0)
                live.write_text(json.dumps(snapshot(complete=False)))
                self.assertEqual(gate.main(args), 2)

    def test_publisher_recomputes_gate_from_live_evidence(self):
        row = segment()
        with patch.object(gate, "read_live_clockify", return_value=snapshot()) as read:
            report = publish.verify_portfolio_gates({"segments": [row]}, {}, {}, "", report_routing=ROUTING)
            read.assert_called_once_with([row], ROUTING)
        self.assertEqual(report["summary"]["tab1_approved_rows"], 1)
        with patch.object(gate, "read_live_clockify", return_value=snapshot(complete=False)):
            with self.assertRaisesRegex(publish.PublicationError, "R12"):
                publish.verify_portfolio_gates({"segments": [row]}, {}, {}, "", report_routing=ROUTING)

    def test_write_stages_then_promotes_atomically_and_readbacks(self):
        class Gateway:
            def __init__(self):
                self.sheets = {}
                self.cells = {}
                self.writes = []

            def spreadsheet(self, _spreadsheet_id):
                return {"sheets": [{"properties": props} for props in self.sheets.values()]}

            def _call(self, arguments):
                requests = json.loads(arguments[-1])["requests"]
                self.writes.append(len(requests))
                for request in requests:
                    if "addSheet" in request:
                        props = request["addSheet"]["properties"] | {"sheetId": len(self.sheets) + 1}
                        self.sheets[props["title"]] = props
                    else:
                        props = request["updateSheetProperties"]["properties"]
                        old = next(title for title, old in self.sheets.items() if old["sheetId"] == props["sheetId"])
                        self.sheets[props["title"]] = self.sheets.pop(old) | props
                        self.cells[props["title"]] = self.cells.pop(old)

            def update_values(self, _spreadsheet_id, ranges):
                for update in ranges:
                    title = update["range"].split("!")[0].strip("'")
                    self.cells.setdefault(title, []).extend(update["values"])

            def values(self, _spreadsheet_id, range_name):
                return self.cells[range_name.split("!")[0].strip("'")]

        tabs = batch.consolidated_tab_rows(build(segment(), segment(offset=800, description="bad")), ROUTING)
        gateway = Gateway()
        self.assertTrue(publish._write_consolidated_tabs(gateway, "synthetic", tabs))
        self.assertEqual(gateway.writes, [3, 3])
        self.assertEqual(gateway.cells, tabs)
        self.assertFalse(publish._write_consolidated_tabs(gateway, "synthetic", tabs))
        self.assertEqual(gateway.writes, [3, 3])
        gateway.cells[gate.APPROVAL] = [*tabs[gate.APPROVAL], ["human decision"]]
        with self.assertRaisesRegex(publish.PublicationError, "readback differs"):
            publish._write_consolidated_tabs(gateway, "synthetic", tabs)
        self.assertEqual(gateway.writes, [3, 3])
