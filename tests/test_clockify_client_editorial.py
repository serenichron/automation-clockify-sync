import unittest

from scripts import caveman_renderer, clockify_client_editorial as editorial


class ClientDescriptionTests(unittest.TestCase):
    def test_exact_suffix_rendered_from_evidence(self):
        self.assertEqual(
            caveman_renderer.render_invoice_description(
                "TSTP", "Speaker Habit", "reviewed the removal of ELSA from the AI speech lab",
                issue="SER-1234"),
            "TSTP — Speaker Habit: reviewed the removal of ELSA from the AI speech lab [SER-1234]",
        )
        with self.assertRaises(caveman_renderer.CavemanValidationError):
            caveman_renderer.render_invoice_description(
                "TSTP", "Speaker Habit", "fixed the speech lab [SER-9999]", issue="SER-1234")

    def test_internal_and_customer_details_fail_closed(self):
        for detail in (
            "seven defects", "10 failing regression tests", "commit ef999d9",
            "branch main", "SES MessageId", "09:47:04 EET", "README line", "fix.py",
            "disk quota", "sandbox failure", "live dispatch", "Run 2", "delayed handoff",
            "token drain", "order 39857", "customer@example.invalid", "Jane Example",
            "customer jane example", "recipient was Jane", "sent it to jane example", "sent for 39857",
            "read report.pdf",
        ):
            with self.subTest(detail=detail), self.assertRaises(caveman_renderer.CavemanValidationError):
                caveman_renderer.render_invoice_description(
                    "TSTP", "Speaker Habit", f"reviewed {detail}", issue=None)

    def test_masks_lowercase_name_across_editor_fields_and_rejects_it_on_output(self):
        for result in ("helped alex smith with onboarding", "met with alex smith about onboarding"):
            with self.assertRaises(caveman_renderer.CavemanValidationError):
                caveman_renderer.render_invoice_description("MB", "customer onboarding", result, issue=None)
        for obj in ("alex smith", "customer alex smith"):
            activity = {"action": "Helped", "object": obj, "outcome": "with onboarding"}
            payload = editorial.editor_input(activity, "MB", editorial.IssueLink(None))
            self.assertNotIn("alex smith", str(payload))
            self.assertIn("onboarding", str(payload))

    def test_rejects_possessive_and_collaborator_names_in_invoice_wording(self):
        for result in (
            "updated alex smith's onboarding preferences",
            "updated alex smith’s onboarding preferences",
            "worked alongside alex smith to improve onboarding",
        ):
            with self.subTest(result=result), self.assertRaises(caveman_renderer.CavemanValidationError):
                caveman_renderer.render_invoice_description("MB", "customer onboarding", result, issue=None)

    def test_masks_possessive_and_collaborator_names_before_editorial_inference(self):
        for activity, remaining in (
            ({"outcome": "updated alex smith's onboarding preferences"}, "onboarding preferences"),
            ({"action": "worked alongside", "object": "alex smith", "outcome": "to improve onboarding"},
             "to improve onboarding"),
        ):
            with self.subTest(activity=activity):
                work = editorial.editor_input(activity, "MB", editorial.IssueLink(None))["work"]
                self.assertNotIn("alex smith", work)
                self.assertIn("[person removed]", work)
                self.assertIn(remaining, work)

    def test_masks_and_rejects_possessive_names_after_confirmation(self):
        for result, name in (
            ("confirmed alex smith's new delivery address", "alex smith"),
            ("confirmed alex's new delivery address", "alex"),
            ("logged alex smith’s new delivery address", "alex smith"),
        ):
            with self.subTest(result=result):
                with self.assertRaises(caveman_renderer.CavemanValidationError):
                    caveman_renderer.render_invoice_description("MB", "customer onboarding", result, issue=None)
                payload = editorial.editor_input({"outcome": result}, "MB", editorial.IssueLink(None))
                self.assertNotIn(name, payload["work"])
                self.assertIn("[person removed]", payload["work"])
                self.assertIn("new delivery address", payload["work"])
        caveman_renderer.render_invoice_description(
            "MB", "customer onboarding", "confirmed the customer's new delivery address", issue=None,
        )

    def test_rejects_lowercase_beneficiary_names_in_invoice_wording(self):
        for result in (
            "verified payment for alex smith",
            "verified refund for alex smith",
            "prepared a welcome pack for ana popescu after checkout",
        ):
            with self.subTest(result=result), self.assertRaises(caveman_renderer.CavemanValidationError):
                caveman_renderer.render_invoice_description("MB", "Customer onboarding", result, issue=None)

    def test_masks_lowercase_beneficiary_names_before_editorial_inference(self):
        for activity, expected in (
            ({"outcome": "verified payment for alex smith"}, "verified payment for [person removed]"),
            ({"action": "verified", "object": "payment for alex smith", "outcome": "after checkout"},
             "verified payment for [person removed] after checkout"),
            ({"outcome": "verified refund for alex smith"}, "verified refund for [person removed]"),
            ({"action": "prepared", "object": "a welcome pack",
              "outcome": "for ana popescu after checkout"},
             "prepared a welcome pack for [person removed] after checkout"),
        ):
            with self.subTest(activity=activity):
                work = editorial.editor_input(activity, "MB", editorial.IssueLink(None))["work"]
                self.assertEqual(work, expected)

    def test_preserves_anonymous_beneficiaries_and_purposes(self):
        for result in (
            "sent the third onboarding email to a new customer",
            "verified payment for a new customer",
            "verified payment for hosting services",
            "verified refund for a new customer",
            "prepared onboarding materials for review",
            "prepared onboarding materials for further review",
            "prepared onboarding materials for two site updates",
            "prepared notes for clarity and easier review",
            "checked the setup for AI work",
            "prepared the files for production packaging",
        ):
            with self.subTest(result=result):
                self.assertEqual(caveman_renderer.render_invoice_description(
                    "MB", "Customer onboarding", result, issue=None), f"MB — Customer onboarding: {result}")
                work = editorial.editor_input({"outcome": result}, "MB", editorial.IssueLink(None))["work"]
                self.assertEqual(work, result)


class EvidenceLinkTests(unittest.TestCase):
    @staticmethod
    def event(identity, *, session="a", role="user", text="", **attrs):
        return {"evidence_id": identity, "source_type": "codex_sessions_event",
                "source_ref": {"machine": "host", "session_id": session},
                "attributes": {"role": role, "content": text, **attrs}}

    @staticmethod
    def issue(key, identity=None):
        return {"evidence_id": "issue-" + key, "source_type": "multica",
                "source_ref": {"source_id": identity or key}, "attributes": {"key": key}}

    def test_denies_negated_and_uncorroborated_issue_keys(self):
        for statement, inventory in (
            ("This is not issue SER-999999.", []),
            ("This is not issue SER-999999.", [self.issue("SER-999999")]),
            ("Implement SER-999999.", []),
        ):
            with self.subTest(statement=statement, inventory=bool(inventory)):
                index = editorial.IssueEvidence([self.event("task", text=statement), *inventory])
                self.assertIsNone(index.resolve(["task"]).issue)

    def test_informational_issue_status_does_not_link_cited_work(self):
        issue = self.issue("SER-999999")
        issue["source_type"] = "multica_issue_identity"
        issue["attributes"]["title"] = "Payroll calculations"
        for text in (
            "Fixed onboarding alerts. FYI issue SER-999999 was closed last week.",
            "Fixed onboarding alerts. Issue SER-999999 was closed last week.",
        ):
            with self.subTest(text=text):
                index = editorial.IssueEvidence([issue, self.event("work", text=text)])
                self.assertIsNone(index.resolve(["work"], "fixed onboarding alerts").issue)

    def test_explicit_work_and_fyi_in_one_citation_keep_the_work_issue(self):
        events = [
            self.issue("SER-21"), self.issue("SER-999999"),
            self.event("work", text="Fixed the onboarding alerts for issue SER-21. "
                                   "FYI issue SER-999999 was closed last week."),
        ]
        index = editorial.IssueEvidence(events)
        self.assertEqual(index.resolve(["work"], "fixed onboarding alerts").issue, "SER-21")

    def test_typed_issue_mention_requires_consistent_key_and_uuid(self):
        key = "SER-999999"
        uuid = "00000000-0000-0000-0000-000000000001"
        other_uuid = "00000000-0000-0000-0000-000000000002"
        issues = [self.issue(key, uuid), self.issue("SER-999998", other_uuid)]
        for issue in issues:
            issue["source_type"] = "multica_issue_identity"
        for target, expected in ((uuid, key), (other_uuid, None), ("invalid-uuid", None)):
            with self.subTest(target=target):
                item = self.event("work", text=f"Review [{key}](mention://issue/{target}).")
                link = editorial.IssueEvidence([*issues, item]).resolve(["work"], "fixed onboarding alerts")
                self.assertEqual(link.issue, expected)
                if expected is None:
                    self.assertEqual(link.evidence_ids, ())

    def test_invalid_mention_does_not_obscure_an_independent_work_issue(self):
        events = [
            self.issue("SER-21", "00000000-0000-0000-0000-000000000001"),
            self.issue("SER-42", "00000000-0000-0000-0000-000000000002"),
            self.event("work", text="Review [SER-21](mention://issue/00000000-0000-0000-0000-000000000002). "
                                   "Implement issue SER-42."),
        ]
        link = editorial.IssueEvidence(events).resolve(["work"])
        self.assertEqual(link.issue, "SER-42")

    def test_child_preferred_using_structured_parent_and_unrelated_issue_ignored(self):
        events = [
            self.event("task", text="Implement SER-21. Parent issue SER-20."),
            self.event("other", session="b", text="Implement SER-99."),
            {"evidence_id": "child", "source_type": "multica",
             "source_ref": {"source_id": "child-id"},
             "attributes": {"key": "SER-21", "parent_issue_id": "parent-id"}},
            {"evidence_id": "parent", "source_type": "multica",
             "source_ref": {"source_id": "parent-id"}, "attributes": {"key": "SER-20"}},
        ]
        index = editorial.IssueEvidence(events)
        self.assertEqual(index.resolve(["task"]).issue, "SER-21")
        self.assertIsNone(index.resolve(["unseen"]).issue)

    def test_branch_scope_and_no_guess_from_agent_memory(self):
        events = [
            self.issue("SER-1855"),
            self.event("task", text="Code review of branch feat/ser-1855-retire-elsa."),
            self.event("review", role="assistant", text="Reviewed the removal."),
            self.event("memory", session="b", role="assistant", text="rg SER-2124 MEMORY.md"),
        ]
        index = editorial.IssueEvidence(events)
        self.assertEqual(index.resolve(["review"]).issue, "SER-1855")
        self.assertIsNone(index.resolve(["memory"]).issue)

    def test_unrelated_issue_mentioned_in_same_session_is_not_a_link(self):
        events = [
            self.issue("SER-2307"),
            self.event("task", text="The FunnelKit side cart has Multica issue SER-2307."),
            self.event("cleanup", role="assistant", text="Removed unused WordPress plugins."),
        ]
        index = editorial.IssueEvidence(events)
        self.assertIsNone(index.resolve(["cleanup"], "removed inactive WordPress plugins").issue)
        self.assertEqual(index.resolve(["cleanup"], "reviewed the FunnelKit side cart").issue, "SER-2307")

    def test_cited_report_needs_an_explicit_link_and_matching_work(self):
        events = [self.event("report", role="assistant",
            text="Updated speech feedback timing in [SER-42](mention://issue/11111111-2222-3333-4444-555555555555).")]
        index = editorial.IssueEvidence([*events, self.issue("SER-42", "11111111-2222-3333-4444-555555555555")])
        self.assertEqual(index.resolve(["report"], "updated speech feedback timing").issue, "SER-42")
        self.assertIsNone(index.resolve(["report"], "updated onboarding page design").issue)

    def test_native_ledger_projection_preserves_the_link_and_corroboration(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from scripts import clockify_review_batch_publication as publication

        events = [self.issue("SER-77"), self.event("task", text="Review branch feat/ser-77-speech."),
                  self.event("review", role="assistant", text="Reviewed speech improvements.")]
        expected = editorial.IssueEvidence(events).resolve(["review"])
        self.assertEqual(expected.issue, "SER-77")
        self.assertIn("issue-SER-77", expected.evidence_ids)
        with TemporaryDirectory() as temporary:
            source = Path(temporary)
            path = source / "evidence" / "evidence-ledger.json"
            path.parent.mkdir()
            path.write_text(json.dumps({"events": events}))
            projected = publication._session_grouping_events(publication.artifact_handle(path), source)
        self.assertEqual(editorial.IssueEvidence(projected.values()).resolve(["review"]), expected)

    def test_two_sessions_link_only_via_shared_reviewed_commit(self):
        events = [
            self.issue("SER-77"),
            self.event("review", text="Code review of branch feat/ser-77-speech (commit a1b2c3d)."),
            self.event("implement", session="b", role="assistant", text="Implemented the speech feature in commit a1b2c3d."),
            self.event("unrelated", session="c", role="assistant", text="Implemented in commit e9f8a7b."),
        ]
        index = editorial.IssueEvidence(events)
        self.assertEqual(index.resolve(["implement"]).issue, "SER-77")
        self.assertIsNone(index.resolve(["unrelated"]).issue)


class InvoiceProposalTests(unittest.TestCase):
    @staticmethod
    def routes():
        technical = {"prefix": "TSTP", "project_name": "TST Prep Level 2", "project_suffix": "bc17f7",
                     "tag_names": ["Technical development"], "tag_suffixes": ["35aa9b54"], "billable": True}
        writing = {"prefix": "TSTP", "project_name": "TST Prep Level 1", "project_suffix": "319d88",
                   "tag_names": ["Content writing"], "tag_suffixes": ["2c078325"], "billable": True}
        return technical, writing, {"session_routes": [technical, writing]}

    def test_development_prototyping_and_code_review_take_level_two(self):
        technical, folder, routing = self.routes()
        for proof in ("Implemented the speech lab", "Prototyped the onboarding interface", "Code review of the speech lab",
                      "wrote a script to send an onboarding email"):
            with self.subTest(proof=proof):
                route, warning = editorial.select_work_route(folder, "content_writing", proof, routing)
                self.assertIsNone(warning)
                self.assertEqual((route["project_name"], route["tag_names"]),
                                 (technical["project_name"], technical["tag_names"]))

    def test_writing_a_function_that_sends_email_routes_to_technical_development(self):
        technical, writing, routing = self.routes()
        route, warning = editorial.select_work_route(
            writing, "content_writing", "wrote a function to send an onboarding email", routing,
        )
        self.assertEqual((route["project_name"], route["tag_names"]),
                         (technical["project_name"], technical["tag_names"]))
        self.assertIsNone(warning)

    def test_writing_is_distinguished_from_sending_an_email(self):
        from scripts.clockify_sheet_publish import proposal_row
        _, folder, routing = self.routes()
        for text in ("Wrote onboarding email copy", "Wrote a video script for a campaign"):
            self.assertEqual(editorial.select_work_route(folder, "content_writing", text, routing)[0], folder)
        route, description, detail, warnings = editorial.prepare_activity(
            {"action": "Sent", "object": "onboarding email", "outcome": "with SES MessageId"},
            folder, internal_description="TSTP — Sent onboarding email with SES MessageId",
            decision={"initiative": "customer onboarding", "result": "sent the third onboarding email",
                      "work_type": "operations"},
            link=editorial.IssueLink(None), routing=routing,
        )
        self.assertEqual(route["tag_names"], [])
        self.assertFalse(route["billable"])
        self.assertNotIn("SES", description)
        self.assertIn("SES MessageId", detail["technical_detail"])
        self.assertIn("invoice_issue_unresolved", {warning["type"] for warning in warnings})
        proposal = {"review_activity_key": "wka-" + "a" * 24, "allocation_segment": 1,
                    "client_project": "", "clockify_project_suffix": "", "tag_names": [], "tag_suffixes": [],
                    "billable": False, "routing_disposition": "unresolved-routing", "review_warnings": warnings,
                    "description": description, "invoice_editorial": detail,
                    "start": "2026-11-29T10:00:00+02:00", "end": "2026-11-29T10:02:00+02:00",
                    "duration_seconds": 120, "duration_minutes": 2}
        sheet_row = proposal_row(proposal, "test")
        self.assertEqual(sheet_row[8], description)
        self.assertIn("SES MessageId", sheet_row[12])

    def test_same_local_day_and_issue_cross_session_group_conserves_exact_seconds(self):
        import datetime as dt
        from scripts.clockify_review_batches import package_review_batches
        from scripts.clockify_sheet_publish import stable_review_id, portfolio_row
        from scripts.work_accounting_pipeline import _proposal
        technical, _, _ = self.routes()

        def proposal(number, timestamp, seconds, issue):
            start = dt.datetime.fromisoformat(timestamp)
            activity = {"activity_id": f"activity-{number}", "workstream_id": f"session-{number}",
                        "invoice_editorial": {"contract": editorial.CONTRACT, "issue": issue,
                            "issue_evidence_ids": [f"issue-proof-{number}"],
                            "technical_detail": "Internal work details"}}
            return _proposal(activity, technical, caveman_renderer.render_invoice_description(
                "TSTP", "Speaker Habit", "reviewed the speech lab", issue=issue),
                start, start + dt.timedelta(seconds=seconds), [f"evidence-{number}"], 1)

        rows = [
            proposal(1, "2026-11-29T08:00:00+00:00", 79, "SER-23"),
            proposal(2, "2026-11-29T09:00:00+00:00", 94, "SER-23"),
            proposal(3, "2026-11-29T22:00:00+00:00", 81, "SER-23"),
            proposal(4, "2026-11-29T10:00:00+00:00", 77, "SER-24"),
        ]
        packaged = package_review_batches(
            rows, editorial_descriptions={stable_review_id(row): row["description"] for row in rows},
            work_contexts={stable_review_id(row): "issue:" + row["invoice_editorial"]["issue"] for row in rows},
            accomplishment_batches=True, natural_batches=True, all_durations=True,
        )
        self.assertEqual(len(packaged["activities"]), 1)
        group = packaged["activities"][0]
        self.assertEqual(group["duration_seconds"], 173)
        self.assertEqual(group["duration_seconds"], sum(s["duration_seconds"] for s in group["allocation_segments"]))
        self.assertEqual(len(packaged["retained"]), 2)
        self.assertTrue(group["description"].endswith(" [SER-23]"))
        self.assertIn("Internal work details", portfolio_row(group, "test")[12])

        # Two financial routes still appear in one dated issue row, but they
        # cannot inherit another child's route or be submitted to Clockify.
        from scripts.clockify_native_sheet_post import NativePostError, _group_payloads
        _, writing, _ = self.routes()
        rows[1].update(client_project=writing["project_name"],
                       clockify_project_suffix=writing["project_suffix"],
                       tag_names=writing["tag_names"], tag_suffixes=writing["tag_suffixes"])
        mixed = package_review_batches(
            rows, editorial_descriptions={stable_review_id(row): row["description"] for row in rows},
            work_contexts={stable_review_id(row): "issue:" + row["invoice_editorial"]["issue"] for row in rows},
            accomplishment_batches=True, natural_batches=True, all_durations=True,
        )["activities"]
        self.assertEqual(len(mixed), 1)
        self.assertTrue(mixed[0]["invoice_review_only"])
        self.assertEqual(mixed[0]["duration_seconds"], 173)
        self.assertEqual(portfolio_row(mixed[0], "test")[4:6], ["", ""])
        with self.assertRaisesRegex(NativePostError, "requires wording or billing route review"):
            _group_payloads(mixed[0], {"billable": True})

    def test_speaker_habit_combines_build_review_and_remaining_work(self):
        technical, _, routing = self.routes()
        facts = [
            ("Diagnosed", "ELSA retirement", "blocked"),
            ("Reviewed", "ELSA retirement branch", "completed"),
            ("Implemented", "ELSA retirement stage", "completed"),
            ("Implemented", "live dispatch", "completed"),
            ("Reviewed", "live dispatch branch", "completed"),
        ]
        descriptions = []
        for action, obj, lifecycle in facts:
            with self.subTest(action=action, object=obj):
                route, caption, _, warnings = editorial.prepare_activity(
                    {"action": action, "object": obj, "lifecycle": lifecycle}, technical,
                    internal_description=f"TSTP — {action} {obj} with 7 defects",
                    decision={"work_type": "content_writing"}, link=editorial.IssueLink("SER-23", ("proof",)),
                    routing=routing,
                )
                self.assertEqual(route["tag_names"], ["Technical development"])
                self.assertFalse(warnings)
                descriptions.append({"description": caption})
        caption = editorial.combine_invoice_wording(
            {"invoice_issue": "SER-23", "prepared_descriptions": descriptions})
        self.assertEqual(caption, "TSTP — Speaker Habit: implemented and reviewed ELSA removal changes and "
                         "identified remaining work and built and reviewed how the AI speech lab "
                         "assigns work and tracks completion [SER-23]")
