"""Run both deterministic PHANTOM workflows over the final TRACE-X test release."""

import argparse
import hashlib
import json
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from .compare import compare_with_evidence
from .contracts import InvestigationRequest, Verdict
from .infrastructure.database import PROCESSED_DIR
from .infrastructure.evidence import PREPARED_EVENT_FIELDS, TRANSACTION_KEY, PreparedCase
from .multi_agent.agents import offline_agent
from .multi_agent.graph import build_workflow


FINAL_DATA_DIR = PROCESSED_DIR / "final"
TARGET = "is_fraud_ground_truth"
TEST_FILES = {
    "engineered": "test_engineered.parquet",
    "matrix": "test_X.parquet",
    "target": "test_target.parquet",
}
ENGINES = ("single_agent", "multi_agent")


@dataclass(frozen=True)
class TestCohort:
    events_by_batch: dict[str, list[dict]]
    reference_by_batch: dict[str, bool]
    transaction_rows: int
    matrix_columns: int


def load_test_cohort(data_dir: Path) -> TestCohort:
    """Validate the frozen artifacts and align transaction labels by key."""
    manifest = json.loads((data_dir / "manifest.json").read_text(encoding="utf-8-sig"))
    try:
        test = manifest["splits"]["test"]
        if tuple(manifest["transaction_key"]) != TRANSACTION_KEY:
            raise ValueError("The final test manifest has an unexpected transaction key.")
        expected_columns = manifest["output_features"]
        paths = {}
        for role, name in TEST_FILES.items():
            entry = test["files"][role]
            path = data_dir / name
            with path.open("rb") as file:
                checksum = hashlib.file_digest(file, "sha256").hexdigest()
            if entry["name"] != name or entry["sha256"] != checksum:
                raise ValueError(f"{name} does not match the final test manifest.")
            paths[role] = path
        matrix = pq.ParquetFile(paths["matrix"])
        engineered = pq.read_table(paths["engineered"], columns=list(PREPARED_EVENT_FIELDS))
        target = pq.read_table(paths["target"], columns=[*TRANSACTION_KEY, TARGET])
        if not (0 < engineered.num_rows == target.num_rows == matrix.metadata.num_rows == test["rows"]):
            raise ValueError("The final test artifacts have inconsistent or empty row counts.")
    except (KeyError, TypeError) as error:
        raise ValueError("The final test manifest is missing required fields.") from error

    if matrix.schema_arrow.names != expected_columns:
        raise ValueError("test_X.parquet columns do not match the manifest.")
    if not pa.types.is_timestamp(engineered.schema.field("timestamp").type):
        raise ValueError("The engineered test timestamps must be stored as native timestamps.")
    if not engineered.select(TRANSACTION_KEY).equals(target.select(TRANSACTION_KEY)):
        raise ValueError("The engineered and target transaction keys differ in content or row order.")

    events_by_batch = {}
    reference_by_batch = {}
    keys = set()
    for row, label in zip(engineered.to_pylist(), target[TARGET].to_pylist(), strict=True):
        batch_id, leg, stage = (row[field] for field in TRANSACTION_KEY)
        timestamp = row["timestamp"]
        key = batch_id, leg, stage
        if None in key or timestamp is None or key in keys or label not in (0, 1):
            raise ValueError(f"Invalid or duplicate test transaction {key!r}.")
        keys.add(key)
        fraud = bool(label)
        if reference_by_batch.setdefault(batch_id, fraud) != fraud:
            raise ValueError(f"Test labels disagree within batch {batch_id!r}.")
        row["timestamp"] = timestamp.isoformat()
        events_by_batch.setdefault(batch_id, []).append(row)
    return TestCohort(events_by_batch, reference_by_batch, engineered.num_rows, len(expected_columns))


def _score_verdict(verdict: Verdict, reference: bool) -> str:
    if verdict == "inconclusive":
        return "inconclusive"
    if verdict == "suspected_fraud":
        return "true_positive" if reference else "false_positive"
    return "false_negative" if reference else "true_negative"


def evaluate_test(cohort: TestCohort) -> dict:
    """Evaluate both workflows using final Parquet evidence and separate reference labels."""
    workflows = (build_workflow(offline_agent, single_agent=True), build_workflow(offline_agent))
    scores = {engine: Counter() for engine in ENGINES}
    agreement = 0
    events_by_batch = cohort.events_by_batch
    total = len(events_by_batch)

    def load_case(batch_id: str) -> PreparedCase:
        return PreparedCase(events_by_batch[batch_id])

    for index, batch_id in enumerate(events_by_batch, 1):
        request = InvestigationRequest(case_id=f"CASE-{batch_id}", batch_id=batch_id)
        run = compare_with_evidence(*workflows, request, load_case, initial_views=PreparedCase.available_views)
        reference = cohort.reference_by_batch[batch_id]
        outputs = [getattr(run, engine).report for engine in ENGINES]
        for engine, report in zip(ENGINES, outputs, strict=True):
            scores[engine][_score_verdict(report.verdict, reference)] += 1
            scores[engine]["human_review"] += report.requires_human_review
        agreement += outputs[0].verdict == outputs[1].verdict
        if index % 1000 == 0 or index == total:
            print(f"Evaluated {index:,} of {total:,} batches.", file=sys.stderr)

    positives = sum(cohort.reference_by_batch.values())
    negatives = total - positives
    metrics = {}
    for engine, scores_for_engine in scores.items():
        counts = {name: scores_for_engine[name] for name in (
            "true_positive", "true_negative", "false_positive", "false_negative", "inconclusive", "human_review",
        )}
        metrics[engine] = {
            **counts,
            "reference_match_rate": (counts["true_positive"] + counts["true_negative"]) / total,
            "fraud_recall": counts["true_positive"] / positives if positives else None,
            "false_positive_rate": counts["false_positive"] / negatives if negatives else None,
            "inconclusive_rate": counts["inconclusive"] / total,
        }
    return {
        "mode": "offline",
        "prediction_unit": "batch",
        "evidence_file": TEST_FILES["engineered"],
        "available_evidence_views": list(PreparedCase.available_views),
        "test_transactions": cohort.transaction_rows,
        "transformed_matrix_columns_verified": cohort.matrix_columns,
        "evaluated_batches": total,
        "fraud_batches": positives,
        "non_fraud_batches": negatives,
        "matching_workflow_verdicts": agreement,
        **metrics,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=FINAL_DATA_DIR)
    args = parser.parse_args()
    try:
        cohort = load_test_cohort(args.data_dir)
        result = evaluate_test(cohort)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
