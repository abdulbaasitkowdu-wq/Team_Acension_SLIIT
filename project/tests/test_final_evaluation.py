import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq

from project.evaluate_test import TARGET, TEST_FILES, evaluate_test, load_test_cohort
from project.infrastructure.evidence import PREPARED_EVENT_FIELDS, TRANSACTION_KEY
from project.multi_agent.agents import offline_agent
from project.multi_agent.evidence_checks import LIFECYCLE


class FinalTestCohortTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.events = [
            {"batch_id": "A", "leg": 0, "event_type": "manufacturing", "timestamp": datetime(2025, 9, 2)},
            {"batch_id": "A", "leg": 0, "event_type": "sale", "timestamp": datetime(2025, 9, 3)},
            {"batch_id": "B", "leg": 0, "event_type": "manufacturing", "timestamp": datetime(2025, 9, 4)},
        ]

    def write_release(self, *, reverse_target=False, labels=(0, 0, 1)):
        targets = [
            {key: event[key] for key in TRANSACTION_KEY} | {TARGET: label}
            for event, label in zip(self.events, labels, strict=True)
        ]
        if reverse_target:
            targets.reverse()
        engineered = [
            {**dict.fromkeys(PREPARED_EVENT_FIELDS), **event, "rfid_scanned": True, "humidity": 45.2, TARGET: label}
            for event, label in zip(self.events, labels, strict=True)
        ]
        tables = {
            "engineered": pa.Table.from_pylist(engineered),
            "matrix": pa.table({"numeric__weight": [float(index) for index in range(1, len(self.events) + 1)]}),
            "target": pa.Table.from_pylist(targets),
        }
        files = {}
        for role, name in TEST_FILES.items():
            path = self.folder / name
            pq.write_table(tables[role], path)
            files[role] = {"name": name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        manifest = {
            "transaction_key": TRANSACTION_KEY,
            "output_features": tables["matrix"].column_names,
            "splits": {"test": {"rows": len(self.events), "files": files}},
        }
        (self.folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def test_groups_the_processed_rows_into_batches(self):
        self.write_release()
        cohort = load_test_cohort(self.folder)
        self.assertEqual(cohort.transaction_rows, 3)
        self.assertEqual(cohort.matrix_columns, 1)
        self.assertEqual(cohort.reference_by_batch, {"A": False, "B": True})
        self.assertEqual(len(cohort.events_by_batch["A"]), 2)

    def test_identical_row_counts_do_not_hide_misaligned_labels(self):
        self.write_release(reverse_target=True)
        with self.assertRaisesRegex(ValueError, "transaction keys differ"):
            load_test_cohort(self.folder)

    def test_inconsistent_batch_labels_are_rejected(self):
        self.write_release(labels=(0, 1, 1))
        with self.assertRaisesRegex(ValueError, "labels disagree within batch"):
            load_test_cohort(self.folder)

    def test_reordered_unkeyed_matrix_does_not_match_manifest(self):
        self.write_release()
        pq.write_table(pa.table({"numeric__weight": [3.0, 2.0, 1.0]}), self.folder / TEST_FILES["matrix"])
        with self.assertRaisesRegex(ValueError, "test_X.parquet does not match"):
            load_test_cohort(self.folder)

    def test_evaluation_uses_only_prepared_event_evidence(self):
        self.events = [
            {
                "batch_id": "A", "leg": 0, "event_type": stage,
                "timestamp": datetime(2025, 9, 2) + timedelta(hours=index),
            }
            for index, stage in enumerate(LIFECYCLE)
        ]
        self.write_release(labels=(1,) * len(self.events))
        received = []

        def runner(output, context):
            received.append(output)
            self.assertTrue(context["evidence_checks"]["complete_chronological_legs"])
            self.assertIsNone(context["evidence_checks"]["matching_registration_id"])
            self.assertEqual(context["available_views"], ("sensor_readings",))
            self.assertEqual({item["source"] for item in context["evidence"]}, {"test_engineered"})
            self.assertTrue(any(item["values"].get("humidity") == 45.2 for item in context["evidence"]))
            self.assertNotIn(TARGET, repr(context))
            return offline_agent(output, context)

        with (
            patch("sqlite3.connect", side_effect=AssertionError("The final test evaluator opened SQLite")),
            patch("project.evaluate_test.offline_agent", side_effect=runner),
        ):
            report = evaluate_test(load_test_cohort(self.folder))

        self.assertEqual(len(received), 4)
        self.assertEqual(report["evidence_file"], "test_engineered.parquet")
        self.assertEqual(report["fraud_batches"], 1)
        for engine in ("single_agent", "multi_agent"):
            self.assertEqual(report[engine]["inconclusive"], 1)
            self.assertEqual(report[engine]["false_negative"], 0)
