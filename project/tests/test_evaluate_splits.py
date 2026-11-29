import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from project.evaluate_cleaned import batches_for_split, load_batch_splits


class SplitAssignmentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.assignments = self.folder / "split_assignments.parquet"
        self.boundaries = self.folder / "split_boundaries.json"
        table = pa.table({
            "batch_id": ["A", "A", "B", "C", "D"],
            "leg": [0, 1, 0, 0, 0],
            "event_type": ["manufacturing", "sale", "manufacturing", "manufacturing", "manufacturing"],
            "split": ["train", "train", "validation", "test", "excluded_boundary_batch"],
        })
        pq.write_table(table, self.assignments)
        digest = hashlib.sha256(self.assignments.read_bytes()).hexdigest()
        self.boundaries.write_text(json.dumps({"assignment_sha256": digest}), encoding="utf-8")

    def test_loads_one_split_per_batch_and_checks_checksum(self):
        splits = load_batch_splits(self.assignments, boundaries_path=self.boundaries)
        self.assertEqual(splits, {
            "A": "train",
            "B": "validation",
            "C": "test",
            "D": "excluded_boundary_batch",
        })

    def test_rejects_checksum_mismatch(self):
        self.boundaries.write_text(json.dumps({"assignment_sha256": "0" * 64}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "does not match"):
            load_batch_splits(self.assignments, boundaries_path=self.boundaries)

    def test_batches_for_split_exclude_other_splits(self):
        splits = load_batch_splits(self.assignments, boundaries_path=self.boundaries)
        labels = {"A": False, "B": True, "C": True, "D": False}
        self.assertEqual(batches_for_split(labels, splits, "train"), ["A"])
        self.assertEqual(batches_for_split(labels, splits, "validation"), ["B"])
        self.assertEqual(batches_for_split(labels, splits, "test"), ["C"])


if __name__ == "__main__":
    unittest.main()
