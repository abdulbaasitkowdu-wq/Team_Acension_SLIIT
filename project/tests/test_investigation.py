import errno
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pyarrow as pa
import pyarrow.parquet as pq
from fastapi.testclient import TestClient
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from project.api import create_app
from project.compare import compare_investigations, render_markdown
from project.contracts import InvestigationReport, InvestigationRequest
from project.infrastructure.database import open_database
from project.infrastructure.evidence import EvidenceError
from project.infrastructure.import_data import import_cleaned_data
from project.multi_agent.agents import offline_agent
from project.multi_agent.contracts import Assessment, Challenge, Decision, Hypothesis
from project.multi_agent.evidence_checks import LIFECYCLE
from project.multi_agent.graph import build_workflow, investigate_batch


class InvestigationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.db_path = self.data / "cases #1.sqlite3"
        self.request = InvestigationRequest(case_id="CASE-001", batch_id="BATCH-1")
        batch = {
            "batch_id": "BATCH-1", "medicine_id": "MED-1", "manufacturer_id": "MAN-1",
            "country_of_origin": "KSA", "production_date": date(2025, 1, 1),
            "expiry_date": date(2026, 1, 1), "quantity": 10, "serial_number": "SERIAL-1",
            "lot_number": "LOT-1",
        }
        self.write(
            "batches", batch,
            {**batch, "batch_id": "BATCH-2", "production_date": date(2025, 1, 3)},
        )
        self.write(
            "medicines",
            {"medicine_id": "MED-1", "drug_type": "vaccine", "storage_min": 2,
             "storage_max": 8, "is_cold_chain": True},
        )
        self.write("entities", {"entity_id": "MAN-1", "entity_type": "manufacturer", "country": "KSA"})
        event = {
            "batch_id": "BATCH-1", "country": "KSA", "leg": 0, "event_type": "manufacturing",
            "timestamp": datetime(2025, 1, 2, 10), "qr_verified": True, "rfid_scanned": True,
            "sensor_id": "SENSOR-1", "temperature": 5.0, "humidity": 40.0, "weight": 10.0,
            "door_open": False, "battery_level": 60, "seal_intact": True,
            "is_fraud_ground_truth": True, "fraud_type": "hidden_fraud_type",
            "is_fraud_detected": True, "is_masked": True, "duplicate_serial": True,
        }
        self.write(
            "transactions",
            {**event, "event_type": "packaging", "timestamp": datetime(2025, 1, 2, 11),
             "qr_verified": False, "rfid_scanned": False},
            event,
            {**event, "batch_id": "BATCH-2"},
        )
        self.write("fraud_events", {"batch_id": "BATCH-1", "fraud_type": "hidden_fraud_type"})

    def write(self, table, *rows):
        pq.write_table(pa.Table.from_pylist(list(rows)), self.data / f"{table}.parquet")

    def run_case(self, runner):
        import_cleaned_data(self.data, self.db_path)
        return investigate_batch(build_workflow(runner), self.request, self.db_path)

    def test_roles_receive_projected_evidence_and_no_future_registry_rows(self):
        forbidden = {"is_fraud_ground_truth", "fraud_type", "is_fraud_detected", "is_masked"}
        observed = []

        def runner(output, context):
            observed.append(output)
            for evidence in context["evidence"]:
                self.assertTrue(forbidden.isdisjoint(evidence["values"]))
                if "duplicate_serial" in evidence["values"]:
                    self.assertTrue(evidence["evidence_id"].endswith(":identity_flags"))
                if "qr_verified" in evidence["values"]:
                    self.assertTrue(evidence["evidence_id"].endswith(":verification_flags"))
                self.assertNotEqual(evidence["values"].get("batch_id"), "BATCH-2")
                self.assertNotEqual(evidence["source"], "fraud_events")
            if output is Challenge:
                self.assertIn("hypothesis", context)
            if output is Hypothesis:
                if "prior_decision" in context:
                    self.assertIn("serial_registry", context["retrieved_views"])
            if output is Decision:
                self.assertIn("serial_registry", context["retrieved_views"])
                self.assertTrue(context["challenge"]["evidence_needed"])
                if "identity_flags" in context["retrieved_views"]:
                    self.assertTrue(context["evidence_checks"]["duplicate_serial_flag_ids"])
            return offline_agent(output, context)

        result = self.run_case(runner)
        self.assertEqual(observed, [Hypothesis, Challenge, Decision, Hypothesis, Challenge, Decision])
        self.assertEqual(result.report.verdict, "suspected_fraud")
        self.assertEqual(result.report.fraud_type, "duplicate_serial")
        self.assertTrue(result.report.requires_human_review)
        evidence_ids = {item.evidence_id for item in result.evidence}
        self.assertEqual({item.source for item in result.evidence}, {"batches", "medicines", "entities", "transactions"})
        self.assertTrue(set(result.report.evidence_ids) <= evidence_ids)
        self.assertTrue(all(set(event.evidence_ids) <= evidence_ids for event in result.events))
        self.assertEqual(
            [event.timestamp for event in result.events],
            sorted(event.timestamp for event in result.events),
        )

    def test_completes_after_bounded_follow_up(self):
        role_sequence = []

        def runner(output, context):
            role_sequence.append(output)
            if output is Hypothesis:
                if "prior_decision" in context:
                    self.assertIn("sensor_readings", context["retrieved_views"])
                return Hypothesis(hypothesis="Review required", summary="Review the case.",
                                  evidence_ids=[], requested_evidence=[])
            if output is Challenge:
                return Challenge(summary="Case reviewed.", alternative_explanations=[],
                                 evidence_ids=[], requested_evidence=[])
            scope = "serial_registry" if "sensor_readings" in context["retrieved_views"] else "sensor_readings"
            return Decision(
                verdict="inconclusive", fraud_type=None, summary="More evidence would help.",
                evidence_ids=[], alternative_explanations=[], requested_evidence=[scope],
            )

        result = self.run_case(runner)
        self.assertEqual(role_sequence, [Hypothesis, Challenge, Decision] * 2)
        self.assertEqual(result.events[-1].round_number, 2)
        self.assertEqual(result.report.verdict, "inconclusive")
        self.assertIn("More evidence would help", result.report.reasoning_summary)

    def test_registry_collision_flags_batch_for_review(self):
        batch = pq.read_table(self.data / "batches.parquet").to_pylist()[0]
        self.write("batches", batch, {**batch, "batch_id": "BATCH-2"})

        result = self.run_case(offline_agent)
        self.assertEqual(result.report.verdict, "suspected_fraud")
        self.assertTrue(result.report.requires_human_review)
        self.assertEqual(
            result.report.evidence_ids,
            ["batches:BATCH-1:serial_registry", "batches:BATCH-2:serial_registry"],
        )
        self.assertEqual(result.report.fraud_type, "duplicate_batch")

    def test_conflicting_serial_requires_citing_both_registrations(self):
        batch = pq.read_table(self.data / "batches.parquet").to_pylist()[0]
        self.write("batches", batch, {**batch, "batch_id": "BATCH-2"})

        def runner(output, context):
            finding = offline_agent(output, context)
            if output is Decision:
                return finding.model_copy(update={
                    "evidence_ids": ["batches:BATCH-1", "batches:BATCH-1:serial_registry"],
                })
            return finding

        result = self.run_case(runner)
        self.assertEqual(result.report.verdict, "inconclusive")
        self.assertTrue(result.report.requires_human_review)
        self.assertIn("conflicting registrations", result.report.reasoning_summary)
        self.assertIn("evidence_gate_applied", {event.event_type for event in result.events})

    def test_expected_legs_and_two_views_of_one_event_do_not_support_fraud(self):
        event = pq.read_table(self.data / "transactions.parquet").to_pylist()[0]
        start = datetime(2025, 1, 2)
        self.write("transactions", *[
            {
                **event, "leg": leg, "event_type": stage, "sensor_id": f"SENSOR-{leg}-{index}",
                "timestamp": start + timedelta(hours=index + len(LIFECYCLE) * leg),
                "duplicate_serial": False,
                "seal_intact": True,
                "qr_verified": True,
                "temperature": 5.0,
            }
            for leg in range(2)
            for index, stage in enumerate(LIFECYCLE)
        ])
        import_cleaned_data(self.data, self.db_path)

        def runner(output, context):
            if output in (Decision, Assessment):
                self.assertTrue(context["evidence_checks"]["complete_chronological_legs"])
                self.assertFalse(context["evidence_checks"]["conflicting_registration_ids"])
                self.assertFalse(context["evidence_checks"]["duplicate_serial_flag_ids"])
                self.assertFalse(context["evidence_checks"]["broken_seal_ids"])
                self.assertFalse(context["evidence_checks"]["qr_failure_ids"])
                self.assertFalse(context["evidence_checks"]["storage_excursion_ids"])
                return output(
                    verdict="suspected_fraud", fraud_type="batch_cloning",
                    evidence_basis="serial_registration_conflict",
                    evidence_ids=[
                        "transactions:BATCH-1:0:manufacturing:overview",
                        "transactions:BATCH-1:0:manufacturing:sensor_readings",
                    ],
                    alternative_explanations=[], requested_evidence=[], summary="Two views were mistaken for a conflict.",
                    objection_resolutions=[
                        {
                            "objection_id": "obj_primary",
                            "objection": "Challenge objection",
                            "resolution": "accepted",
                            "supporting_evidence_ids": [
                                "transactions:BATCH-1:0:manufacturing:overview",
                            ],
                            "explanation": "No serial conflict is present across registration records.",
                        }
                    ] if output is Decision else [],
                )
            return offline_agent(output, context)

        result = compare_investigations(
            build_workflow(runner, single_agent=True), build_workflow(runner), self.request, self.db_path,
        )
        for run in (result.single_agent, result.multi_agent):
            self.assertEqual(run.report.verdict, "no_fraud_detected")
            self.assertIsNone(run.report.fraud_type)
            self.assertIn("single matching serial registration", run.report.reasoning_summary)
            self.assertIn("evidence_gate_applied", {event.event_type for event in run.events})

    def test_duplicate_serial_identity_flag_supports_fraud(self):
        event = pq.read_table(self.data / "transactions.parquet").to_pylist()[0]
        start = datetime(2025, 1, 2)
        self.write("transactions", *[
            {
                **event, "leg": 0, "event_type": stage, "sensor_id": f"SENSOR-{index}",
                "timestamp": start + timedelta(hours=index),
                "duplicate_serial": stage == "manufacturing",
                "seal_intact": True,
                "qr_verified": True,
                "temperature": 5.0,
                "rfid_scanned": True,
            }
            for index, stage in enumerate(LIFECYCLE)
        ])

        result = self.run_case(offline_agent)
        self.assertEqual(result.report.verdict, "suspected_fraud")
        self.assertEqual(result.report.fraud_type, "duplicate_serial")
        self.assertIn("transactions:BATCH-1:0:manufacturing:identity_flags", result.report.evidence_ids)

    def test_broken_seal_supports_fraud(self):
        event = pq.read_table(self.data / "transactions.parquet").to_pylist()[0]
        start = datetime(2025, 1, 2)
        self.write("transactions", *[
            {
                **event, "leg": 0, "event_type": stage, "sensor_id": f"SENSOR-{index}",
                "timestamp": start + timedelta(hours=index),
                "duplicate_serial": False,
                "seal_intact": stage != "shipment",
                "qr_verified": True,
                "temperature": 5.0,
                "rfid_scanned": True,
            }
            for index, stage in enumerate(LIFECYCLE)
        ])

        result = self.run_case(offline_agent)
        self.assertEqual(result.report.verdict, "inconclusive")
        self.assertIsNone(result.report.fraud_type)
        self.assertTrue(result.report.requires_human_review)
        self.assertIn("transactions:BATCH-1:0:shipment:integrity_flags", result.report.evidence_ids)

    def test_storage_temperature_excursion_supports_fraud(self):
        event = pq.read_table(self.data / "transactions.parquet").to_pylist()[0]
        start = datetime(2025, 1, 2)
        self.write("transactions", *[
            {
                **event, "leg": 0, "event_type": stage, "sensor_id": f"SENSOR-{index}",
                "timestamp": start + timedelta(hours=index),
                "duplicate_serial": False,
                "seal_intact": True,
                "qr_verified": True,
                "temperature": 15.0 if stage == "shipment" else 5.0,
                "rfid_scanned": True,
            }
            for index, stage in enumerate(LIFECYCLE)
        ])

        result = self.run_case(offline_agent)
        self.assertEqual(result.report.verdict, "inconclusive")
        self.assertIsNone(result.report.fraud_type)
        self.assertIn("transactions:BATCH-1:0:shipment:sensor_readings", result.report.evidence_ids)

    def test_high_qr_failure_rate_supports_fraud(self):
        event = pq.read_table(self.data / "transactions.parquet").to_pylist()[0]
        start = datetime(2025, 1, 2)
        self.write("transactions", *[
            {
                **event, "leg": 0, "event_type": stage, "sensor_id": f"SENSOR-{index}",
                "timestamp": start + timedelta(hours=index),
                "duplicate_serial": False,
                "seal_intact": True,
                "qr_verified": index >= 5,
                "temperature": 5.0,
                "rfid_scanned": True,
            }
            for index, stage in enumerate(LIFECYCLE)
        ])

        result = self.run_case(offline_agent)
        self.assertEqual(result.report.verdict, "inconclusive")
        self.assertIsNone(result.report.fraud_type)
        self.assertTrue(any(
            evidence_id.endswith(":verification_flags") for evidence_id in result.report.evidence_ids
        ))

    def test_shared_policy_keeps_borderline_qr_consistent_between_engines(self):
        from project.compare import COMPARISON_VIEWS, compare_with_evidence
        from project.infrastructure.database import read_database
        from project.infrastructure.evidence import CleanedCase

        event = pq.read_table(self.data / "transactions.parquet").to_pylist()[0]
        start = datetime(2025, 1, 2)
        # 4/8 failures => fail-rate 0.5: below the shared QR threshold, so no fraud basis.
        self.write("transactions", *[
            {
                **event, "leg": 0, "event_type": stage, "sensor_id": f"SENSOR-{index}",
                "timestamp": start + timedelta(hours=index),
                "duplicate_serial": False,
                "seal_intact": True,
                "qr_verified": index >= 4,
                "temperature": 5.0,
                "rfid_scanned": True,
            }
            for index, stage in enumerate(LIFECYCLE)
        ])
        import_cleaned_data(self.data, self.db_path)

        with read_database(self.db_path) as database:
            database.execute("BEGIN")
            result = compare_with_evidence(
                build_workflow(offline_agent, single_agent=True),
                build_workflow(offline_agent),
                self.request,
                lambda batch_id: CleanedCase.load(database, batch_id),
                initial_views=COMPARISON_VIEWS,
            )
        self.assertEqual(result.single_agent.report.verdict, "no_fraud_detected")
        self.assertEqual(result.multi_agent.report.verdict, "no_fraud_detected")
        self.assertIsNone(result.single_agent.report.fraud_type)
        self.assertIsNone(result.multi_agent.report.fraud_type)

    def test_progressive_multi_retrieves_views_and_can_clear_when_signals_absent(self):
        from project.compare import compare_with_evidence
        from project.infrastructure.database import read_database
        from project.infrastructure.evidence import CleanedCase

        event = pq.read_table(self.data / "transactions.parquet").to_pylist()[0]
        start = datetime(2025, 1, 2)
        self.write("transactions", *[
            {
                **event, "leg": 0, "event_type": stage, "sensor_id": f"SENSOR-{index}",
                "timestamp": start + timedelta(hours=index),
                "duplicate_serial": False,
                "seal_intact": True,
                "qr_verified": True,
                "temperature": 5.0,
                "rfid_scanned": True,
            }
            for index, stage in enumerate(LIFECYCLE)
        ])
        import_cleaned_data(self.data, self.db_path)
        with read_database(self.db_path) as database:
            database.execute("BEGIN")
            result = compare_with_evidence(
                build_workflow(offline_agent, single_agent=True),
                build_workflow(offline_agent),
                self.request,
                lambda batch_id: CleanedCase.load(database, batch_id),
                initial_views=(),
            )
        self.assertEqual(result.single_agent.report.verdict, "no_fraud_detected")
        self.assertEqual(result.multi_agent.report.verdict, "no_fraud_detected")
        self.assertTrue(any(event.event_type == "evidence_retrieved" for event in result.multi_agent.events))
        self.assertGreaterEqual(
            len([event for event in result.multi_agent.events if event.event_type == "evidence_retrieved"]),
            4,
        )

    def test_missing_identity_or_integrity_views_do_not_clear_the_batch(self):
        from project.compare import ABLATION_VIEWS, compare_with_evidence
        from project.infrastructure.database import read_database
        from project.infrastructure.evidence import CleanedCase, ViewLimitedCase

        event = pq.read_table(self.data / "transactions.parquet").to_pylist()[0]
        start = datetime(2025, 1, 2)
        self.write("transactions", *[
            {
                **event, "leg": 0, "event_type": stage, "sensor_id": f"SENSOR-{index}",
                "timestamp": start + timedelta(hours=index),
                "duplicate_serial": False,
                "seal_intact": True,
                "rfid_scanned": True,
            }
            for index, stage in enumerate(LIFECYCLE)
        ])
        import_cleaned_data(self.data, self.db_path)

        with read_database(self.db_path) as database:
            database.execute("BEGIN")
            result = compare_with_evidence(
                build_workflow(offline_agent, single_agent=True),
                build_workflow(offline_agent),
                self.request,
                lambda batch_id: ViewLimitedCase(CleanedCase.load(database, batch_id), ABLATION_VIEWS),
                initial_views=ABLATION_VIEWS,
            )
        for run in (result.single_agent, result.multi_agent):
            self.assertEqual(run.report.verdict, "inconclusive")
            self.assertTrue(run.report.requires_human_review)
            self.assertIn("cannot be cleared", run.report.reasoning_summary)

    def test_rejects_unknown_citation(self):
        def runner(output, context):
            if output is Challenge:
                return offline_agent(output, context)
            return Hypothesis(hypothesis="Unverified claim", summary="Unverified claim.",
                              evidence_ids=["missing-record"], requested_evidence=[])

        with self.assertRaisesRegex(EvidenceError, "missing-record"):
            self.run_case(runner)

    def test_challenger_and_adjudicator_receive_structured_handoffs(self):
        seen = {"challenge_has_hypothesis": False, "decision_has_both": False}

        def runner(output, context):
            if output is Challenge:
                seen["challenge_has_hypothesis"] = "hypothesis" in context
            if output is Decision:
                seen["decision_has_both"] = "hypothesis" in context and "challenge" in context
            return offline_agent(output, context)

        result = self.run_case(runner)
        self.assertTrue(seen["challenge_has_hypothesis"])
        self.assertTrue(seen["decision_has_both"])
        self.assertEqual(result.events[-1].event_type, "investigation_completed")

    def test_import_preserves_rows_and_reader_is_read_only(self):
        counts = import_cleaned_data(self.data, self.db_path)
        self.assertEqual(counts, {"entities": 1, "medicines": 1, "batches": 2, "transactions": 3, "fraud_events": 1})
        with closing(open_database(self.db_path)) as database:
            label = database.execute("SELECT fraud_type FROM fraud_events").fetchone()[0]
            self.assertEqual(label, "hidden_fraud_type")
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                database.execute("DELETE FROM transactions")

    def test_database_open_error_identifies_the_file_and_sqlite_error(self):
        self.db_path.touch()
        error = sqlite3.OperationalError("unable to open database file")
        error.sqlite_errorname = "SQLITE_CANTOPEN"
        with patch("project.infrastructure.database.sqlite3.connect", side_effect=error):
            with self.assertRaises(sqlite3.OperationalError) as context:
                open_database(self.db_path)
        self.assertIn(str(self.db_path.resolve()), str(context.exception))
        self.assertIn("SQLITE_CANTOPEN", str(context.exception))

    def test_comparison_can_read_a_local_copy_when_sqlite_rejects_the_generated_path(self):
        import_cleaned_data(self.data, self.db_path)
        original_url = f"{self.db_path.resolve().as_uri()}?mode=ro"
        real_connect = sqlite3.connect
        local_paths = []

        def connect(filename, **options):
            if filename == original_url:
                error = sqlite3.OperationalError("unable to open database file")
                error.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
                raise error
            database = real_connect(filename, **options)
            local_paths.append(Path(database.execute("PRAGMA database_list").fetchone()[2]))
            return database

        with (
            patch("project.infrastructure.database.DEFAULT_DB_PATH", self.db_path),
            patch("project.infrastructure.database.sqlite3.connect", side_effect=connect),
            self.assertLogs("project.infrastructure.database", level="WARNING"),
        ):
            result = compare_investigations(
                build_workflow(offline_agent, single_agent=True), build_workflow(offline_agent),
                self.request, self.db_path,
            )

        self.assertEqual(result.batch_id, self.request.batch_id)
        self.assertEqual(len(local_paths), 1)
        self.assertNotEqual(local_paths[0].parent, self.db_path.parent)
        self.assertFalse(local_paths[0].exists())
        self.assertTrue(self.db_path.exists())

    def test_comparison_rebuilds_locally_when_reading_the_sqlite_file_is_denied(self):
        import_cleaned_data(self.data, self.db_path)
        original = self.db_path.resolve()
        original_url = f"{original.as_uri()}?mode=ro"
        real_connect = sqlite3.connect
        real_open = Path.open

        def connect(filename, **options):
            if filename == original_url:
                error = sqlite3.OperationalError("unable to open database file")
                error.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
                raise error
            return real_connect(filename, **options)

        def open_file(path, *args, **kwargs):
            if path == original:
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return real_open(path, *args, **kwargs)

        with (
            patch("project.infrastructure.database.DEFAULT_DB_PATH", original),
            patch("project.infrastructure.database.CLEANED_DATA_DIR", self.data),
            patch("project.infrastructure.database.sqlite3.connect", side_effect=connect),
            patch.object(Path, "open", open_file),
            self.assertLogs("project.infrastructure.database", level="WARNING") as logs,
        ):
            result = compare_investigations(
                build_workflow(offline_agent, single_agent=True), build_workflow(offline_agent),
                self.request, original,
            )

        self.assertEqual(result.batch_id, self.request.batch_id)
        self.assertIn("Rebuilding locally", "\n".join(logs.output))
        self.assertEqual(result.single_agent.report.verdict, "suspected_fraud")
        self.assertEqual(result.single_agent.report.fraud_type, "duplicate_serial")
        self.assertTrue(original.is_file())

    def test_failed_rebuild_preserves_existing_database(self):
        import_cleaned_data(self.data, self.db_path)
        batch = pq.read_table(self.data / "batches.parquet").to_pylist()[0]
        self.write("batches", batch, batch)

        with self.assertRaises(FileExistsError):
            import_cleaned_data(self.data, self.db_path)
        with self.assertRaises(sqlite3.IntegrityError):
            import_cleaned_data(self.data, self.db_path, replace=True)
        with closing(open_database(self.db_path)) as database:
            self.assertEqual(database.execute("SELECT COUNT(*) FROM batches").fetchone()[0], 2)

    def test_api_returns_investigation_and_openapi_schema(self):
        import_cleaned_data(self.data, self.db_path)
        with TestClient(create_app(self.db_path)) as client:
            self.assertEqual(client.get("/health").json(), {"status": "ok", "mode": "offline"})
            self.assertIn("/investigations", client.get("/openapi.json").json()["paths"])
            response = client.post("/investigations", json=self.request.model_dump())

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["report"]["case_id"], self.request.case_id)
        self.assertEqual(result["report"]["verdict"], "suspected_fraud")
        self.assertEqual(result["report"]["fraud_type"], "duplicate_serial")
        self.assertEqual(result["events"][-1]["event_type"], "investigation_completed")
        self.assertTrue(result["evidence"])

    def test_comparison_gives_every_role_the_same_label_free_evidence(self):
        import_cleaned_data(self.data, self.db_path)
        roles = []
        contexts = []

        def runner(output, context):
            roles.append(output)
            contexts.append(context)
            finding = offline_agent(output, context)
            if output is Assessment:
                return finding.model_copy(update={
                    "verdict": "inconclusive", "summary": "The single agent found an unresolved RFID scan gap.",
                    "evidence_basis": None, "fraud_type": None,
                })
            return finding

        result = compare_investigations(
            build_workflow(runner, single_agent=True), build_workflow(runner), self.request, self.db_path,
        )

        self.assertEqual(roles, [Assessment, Hypothesis, Challenge, Decision])
        self.assertNotIn("hypothesis", contexts[0])
        self.assertIn("hypothesis", contexts[2])
        shared_evidence = [record.model_dump(mode="json") for record in result.evidence]
        for context in contexts:
            self.assertEqual(context["evidence"], shared_evidence)
            self.assertEqual(
                context["retrieved_views"],
                [
                    "sensor_readings", "serial_registry", "identity_flags",
                    "integrity_flags", "verification_flags",
                ],
            )
            self.assertNotIn("hidden_fraud_type", repr(context))
            self.assertNotIn("is_fraud_ground_truth", repr(context))
            for evidence in context["evidence"]:
                if "qr_verified" in evidence["values"]:
                    self.assertTrue(evidence["evidence_id"].endswith(":verification_flags"))
        self.assertEqual(result.single_agent.reasoning_steps, 2)
        self.assertEqual(result.multi_agent.reasoning_steps, 6)
        self.assertEqual(result.single_agent.report.verdict, "inconclusive")
        self.assertEqual(result.multi_agent.report.verdict, "suspected_fraud")
        for run in (result.single_agent, result.multi_agent):
            self.assertTrue(set(run.report.evidence_ids) <= {record.evidence_id for record in result.evidence})
        markdown = render_markdown(result)
        self.assertIn("| Verdict | inconclusive | suspected_fraud |", markdown)
        self.assertIn("The single agent found an unresolved RFID scan gap.", markdown)
        self.assertIn("## Cited records", markdown)

    def test_api_compares_both_engines_and_can_run_single_agent_alone(self):
        import_cleaned_data(self.data, self.db_path)
        with TestClient(create_app(self.db_path)) as client:
            request = self.request.model_dump()
            comparison = client.post("/investigations/compare", json=request)
            single = client.post("/investigations?engine=single_agent", json=request)
            missing = client.post("/investigations/compare", json={**request, "batch_id": "unknown"})

        self.assertEqual(comparison.status_code, 200)
        self.assertEqual(single.status_code, 200)
        self.assertEqual(missing.status_code, 404)
        result = comparison.json()
        self.assertEqual(result["case_id"], self.request.case_id)
        for engine in ("single_agent", "multi_agent"):
            report = InvestigationReport.model_validate(result[engine]["report"])
            self.assertEqual(report.batch_id, self.request.batch_id)
            self.assertEqual(report.verdict, "suspected_fraud")
            self.assertEqual(report.fraud_type, "duplicate_serial")
        self.assertIn("single_agent", {event["agent"] for event in single.json()["events"]})

    def test_gemini_comparison_sends_each_role_to_google_with_a_json_schema(self):
        import_cleaned_data(self.data, self.db_path)
        model_name = "gemini-3.8-flash"
        outputs = {role.__name__: role for role in (Assessment, Hypothesis, Challenge, Decision)}
        roles = []

        def reply(request):
            self.assertEqual(request.url.host, "generativelanguage.googleapis.com")
            self.assertEqual(request.url.path, "/v1beta/openai/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer local-gemini-test-value")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], model_name)
            output = outputs[payload["response_format"]["json_schema"]["name"]]
            context = json.loads(payload["messages"][-1]["content"])
            roles.append(output)
            assessment = offline_agent(output, context)
            return httpx.Response(200, json={
                "id": "gemini-test", "object": "chat.completion", "created": 0, "model": model_name,
                "choices": [{
                    "index": 0, "finish_reason": "stop",
                    "message": {"role": "assistant", "content": assessment.model_dump_json()},
                }],
            })

        with httpx.Client(transport=httpx.MockTransport(reply)) as transport:
            with patch("langchain_openai.ChatOpenAI", side_effect=lambda **kwargs: ChatOpenAI(http_client=transport, **kwargs)):
                app = create_app(self.db_path, model_name=model_name, provider="google",
                                 api_key=SecretStr("local-gemini-test-value"))
            with TestClient(app) as client:
                response = client.post("/investigations/compare", json=self.request.model_dump())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["model"], model_name)
        self.assertEqual(roles, [Assessment, Hypothesis, Challenge, Decision])

    def test_api_distinguishes_unknown_batches_and_invalid_requests(self):
        import_cleaned_data(self.data, self.db_path)
        with TestClient(create_app(self.db_path)) as client:
            missing = client.post("/investigations", json={"case_id": "CASE-001", "batch_id": "unknown"})
            invalid = client.post("/investigations", json={"case_id": "CASE-001"})

        self.assertEqual(missing.status_code, 404)
        self.assertEqual(invalid.status_code, 422)

    def test_api_reports_missing_database_without_exposing_the_path(self):
        with TestClient(create_app(self.db_path)) as client, self.assertLogs("project.api", level="ERROR"):
            for response in (
                client.get("/health"),
                client.post("/investigations", json=self.request.model_dump()),
            ):
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json(), {"detail": "The TRACE-X evidence database is unavailable."})


if __name__ == "__main__":
    unittest.main()
