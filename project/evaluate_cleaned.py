"""Score PHANTOM workflows on cleaned SQLite evidence using the official data splits.

Protocol for the non-trained investigation engines:
  - train: inspect behaviour and develop rules/prompts (not for final claims)
  - validation: tune views, gates, and prompts
  - test: report once after the design is frozen

Batch membership comes from pharma-fraud-detection/processed/split_assignments.parquet.
Boundary-crossing batches (excluded_boundary_batch) are never scored.
"""

import argparse
import hashlib
import json
import random
import sqlite3
import sys
import time
from collections import Counter
from functools import partial
from pathlib import Path

import pyarrow.parquet as pq

from .compare import ABLATION_VIEWS, COMPARISON_PROFILES, COMPARISON_VIEWS, compare_with_evidence
from .contracts import InvestigationRequest, Scope
from .evaluate_test import ENGINES, _score_verdict
from .infrastructure.database import DEFAULT_DB_PATH, PROCESSED_DIR, read_database
from .infrastructure.evidence import CleanedCase, ViewLimitedCase
from .multi_agent.agents import model_agent, offline_agent
from .multi_agent.graph import build_workflow
from .settings import Settings, resolve_cli_model


TARGET = "is_fraud_ground_truth"
OFFICIAL_SPLITS = ("train", "validation", "test")
DEFAULT_ASSIGNMENTS = PROCESSED_DIR / "split_assignments.parquet"
DEFAULT_BOUNDARIES = PROCESSED_DIR / "split_boundaries.json"
POLICY_CAVEATS = {
    "duplicate_serial": (
        "Release field not produced by the supplied TRACE-X generator; temporal provenance "
        "is unresolved and may include look-ahead. Kept as a temporary suspected_fraud basis."
    ),
    "seal_intact": (
        "Generator-written observation. Broken seals are created only on some unmasked "
        "tampering/theft fraud rows. Used for inconclusive escalation and human review."
    ),
    "storage_temperature_excursion": (
        "Temperature versus medicine storage_min/storage_max. Excursions trigger quality-review "
        "inconclusive outcomes; they do not independently prove deliberate fraud."
    ),
    "qr_verification_failure_rate": (
        "Batch QR fail-rate threshold remains auditable, but QR evidence alone is treated as "
        "inconclusive review, not confirmed physical-authenticity fraud."
    ),
    "policy_split": (
        "Single-agent and multi-agent use the same shared policy in the primary benchmark."
    ),
}


def build_manifest(
    *,
    split: str,
    labels: dict[str, bool],
    batch_splits: dict[str, str],
    fraud_types: dict[str, str | None],
    fraud_count: int,
    nonfraud_count: int,
    seed: int,
) -> dict:
    rng = random.Random(seed)
    pool = [batch_id for batch_id, assigned in batch_splits.items() if assigned == split and batch_id in labels]
    fraud = [batch_id for batch_id in pool if labels[batch_id]]
    nonfraud = [batch_id for batch_id in pool if not labels[batch_id]]
    if len(fraud) < fraud_count or len(nonfraud) < nonfraud_count:
        raise ValueError(
            f"Split {split!r} cannot satisfy manifest target fraud={fraud_count}, nonfraud={nonfraud_count}."
        )
    selected = rng.sample(fraud, fraud_count) + rng.sample(nonfraud, nonfraud_count)
    rng.shuffle(selected)
    return {
        "split": split,
        "seed": seed,
        "target_counts": {"fraud": fraud_count, "nonfraud": nonfraud_count},
        "batch_ids": selected,
        "cases": [
            {
                "batch_id": batch_id,
                "reference_fraud": labels[batch_id],
                "fraud_type": fraud_types.get(batch_id) if labels[batch_id] else None,
            }
            for batch_id in selected
        ],
    }


def load_manifest(path: Path) -> tuple[str, list[str]]:
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    split = payload.get("split")
    batch_ids = payload.get("batch_ids")
    if split not in OFFICIAL_SPLITS:
        raise ValueError(f"Manifest split must be one of {OFFICIAL_SPLITS}, got {split!r}.")
    if not isinstance(batch_ids, list) or not batch_ids or not all(isinstance(item, str) for item in batch_ids):
        raise ValueError("Manifest batch_ids must be a non-empty list of batch IDs.")
    return split, batch_ids


def load_batch_labels(database: sqlite3.Connection) -> dict[str, bool]:
    """Read one ground-truth fraud label per batch from fraud_events."""
    rows = database.execute(
        f"SELECT batch_id, {TARGET} FROM fraud_events ORDER BY batch_id"
    ).fetchall()
    labels = {}
    for batch_id, label in rows:
        if batch_id is None or label not in (0, 1):
            raise ValueError(f"Invalid fraud_events label for batch {batch_id!r}.")
        fraud = bool(label)
        if batch_id in labels and labels[batch_id] != fraud:
            raise ValueError(f"Conflicting labels for batch {batch_id!r}.")
        labels[batch_id] = fraud
    if not labels:
        raise ValueError("fraud_events has no usable batch labels.")
    return labels


def load_batch_splits(
    assignments_path: Path = DEFAULT_ASSIGNMENTS,
    *,
    boundaries_path: Path = DEFAULT_BOUNDARIES,
) -> dict[str, str]:
    """Map each batch to exactly one split assignment from the frozen release."""
    if boundaries_path.is_file():
        boundaries = json.loads(boundaries_path.read_text(encoding="utf-8-sig"))
        expected = boundaries.get("assignment_sha256")
        with assignments_path.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        if expected and digest != expected:
            raise ValueError(
                f"{assignments_path.name} does not match split_boundaries.json "
                f"(expected {expected}, got {digest})."
            )

    table = pq.read_table(assignments_path, columns=["batch_id", "split"])
    splits: dict[str, str] = {}
    for batch_id, split in zip(table.column("batch_id").to_pylist(), table.column("split").to_pylist(), strict=True):
        if batch_id is None or not split:
            raise ValueError(f"Invalid split assignment row for batch {batch_id!r}.")
        if batch_id in splits and splits[batch_id] != split:
            raise ValueError(f"Batch {batch_id!r} is assigned to multiple splits.")
        splits[batch_id] = split
    if not splits:
        raise ValueError("Split assignments are empty.")
    return splits


def select_batches(labels: dict[str, bool], *, limit: int | None, seed: int) -> list[str]:
    batch_ids = sorted(labels)
    if limit is None or limit >= len(batch_ids):
        return batch_ids
    if limit < 1:
        raise ValueError("--limit must be at least 1.")
    positives = [batch_id for batch_id, fraud in labels.items() if fraud]
    negatives = [batch_id for batch_id, fraud in labels.items() if not fraud]
    rng = random.Random(seed)
    # Keep fraud prevalence close to the full set when sampling.
    target_pos = max(1, round(limit * len(positives) / len(batch_ids))) if positives else 0
    target_pos = min(target_pos, limit, len(positives))
    target_neg = min(limit - target_pos, len(negatives))
    chosen = rng.sample(positives, target_pos) + rng.sample(negatives, target_neg)
    if len(chosen) < limit:
        remaining = [batch_id for batch_id in batch_ids if batch_id not in set(chosen)]
        chosen.extend(rng.sample(remaining, limit - len(chosen)))
    rng.shuffle(chosen)
    return chosen


def batches_for_split(
    labels: dict[str, bool],
    batch_splits: dict[str, str],
    split: str,
    *,
    limit: int | None = None,
    seed: int = 0,
) -> list[str]:
    """Return labelled batches that belong to one official split."""
    if split not in OFFICIAL_SPLITS:
        raise ValueError(f"Unsupported split {split!r}. Use one of {OFFICIAL_SPLITS}.")
    pool = {
        batch_id: fraud
        for batch_id, fraud in labels.items()
        if batch_splits.get(batch_id) == split
    }
    missing = sum(1 for batch_id, assigned in batch_splits.items() if assigned == split and batch_id not in labels)
    if missing:
        raise ValueError(f"{missing} {split} batches are missing fraud_events labels.")
    if not pool:
        raise ValueError(f"No labelled batches found for split {split!r}.")
    return select_batches(pool, limit=limit, seed=seed)


def load_fraud_types(database: sqlite3.Connection) -> dict[str, str | None]:
    return {
        batch_id: fraud_type
        for batch_id, fraud_type in database.execute(
            "SELECT batch_id, fraud_type FROM fraud_events"
        )
    }


def _engine_metrics(
    scores: Counter,
    *,
    total: int,
    positives: int,
    negatives: int,
    fraud_escalated: int,
    nonfraud_escalated: int,
    by_fraud_type: dict[str, Counter],
) -> dict:
    counts = {name: scores[name] for name in (
        "true_positive", "true_negative", "false_positive", "false_negative",
        "inconclusive", "human_review",
    )}
    tp, fp = counts["true_positive"], counts["false_positive"]
    precision = tp / (tp + fp) if (tp + fp) else None
    recall = tp / positives if positives else None
    f1 = (
        2 * precision * recall / (precision + recall)
        if precision is not None and recall is not None and (precision + recall)
        else None
    )
    type_metrics = {}
    for fraud_type, type_scores in sorted(by_fraud_type.items()):
        type_pos = sum(type_scores[name] for name in (
            "true_positive", "false_negative", "inconclusive_fraud",
        ))
        type_tp = type_scores["true_positive"]
        type_inc = type_scores["inconclusive_fraud"]
        type_metrics[fraud_type] = {
            "fraud_batches": type_pos,
            "true_positive": type_tp,
            "false_negative": type_scores["false_negative"],
            "inconclusive": type_inc,
            "fraud_recall": type_tp / type_pos if type_pos else None,
            "fraud_escalation_coverage": (type_tp + type_inc) / type_pos if type_pos else None,
        }
    return {
        **counts,
        "precision": precision,
        "fraud_recall": recall,
        "f1": f1,
        "false_positive_rate": counts["false_positive"] / negatives if negatives else None,
        "inconclusive_rate": counts["inconclusive"] / total if total else None,
        "reference_match_rate": (
            (counts["true_positive"] + counts["true_negative"]) / total if total else None
        ),
        "fraud_escalation_coverage": fraud_escalated / positives if positives else None,
        "human_review_rate": counts["human_review"] / total if total else None,
        "false_escalation_rate": nonfraud_escalated / negatives if negatives else None,
        "recall_by_fraud_type": type_metrics,
    }


def evaluate_cleaned(
    database: sqlite3.Connection,
    labels: dict[str, bool],
    batch_ids: list[str],
    *,
    split: str | None = None,
    run_agent=offline_agent,
    model_name: str | None = None,
    initial_views: tuple[Scope, ...] = COMPARISON_VIEWS,
    allowed_views: tuple[Scope, ...] = COMPARISON_VIEWS,
    fraud_types: dict[str, str | None] | None = None,
    continue_on_error: bool = False,
    checkpoint_path: Path | None = None,
    max_new_attempts: int | None = None,
    trace_path: Path | None = None,
) -> dict:
    """Score both workflows on the same cleaned SQLite evidence snapshot."""
    workflows = (build_workflow(run_agent, single_agent=True), build_workflow(run_agent))
    preload = tuple(initial_views)
    allowed = tuple(allowed_views)

    def load_case(batch_id: str):
        case = CleanedCase.load(database, batch_id)
        if set(allowed) == set(CleanedCase.available_views):
            return case
        return ViewLimitedCase(case, allowed)

    scores = {engine: Counter() for engine in ENGINES}
    fraud_type_scores = {engine: {} for engine in ENGINES}
    agreement = 0
    planned = len(batch_ids)
    completed_ids: list[str] = []
    failures: list[dict] = []
    disagreements: list[dict] = []
    label = f"[{split}] " if split else ""
    progress_every = 1 if model_name else 500
    types = fraud_types or {}
    resumed: dict[str, dict] = {}
    if trace_path is not None:
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        if not trace_path.exists():
            trace_path.write_text("", encoding="utf-8")
    if checkpoint_path is not None and checkpoint_path.exists():
        for line in checkpoint_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("status") == "ok" and row.get("batch_id"):
                resumed[row["batch_id"]] = row
    elif checkpoint_path is not None:
        checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        checkpoint_path.write_text("", encoding="utf-8")

    def _apply_record(record: dict) -> None:
        nonlocal agreement
        batch_id = record["batch_id"]
        reference = bool(record["reference_fraud"])
        fraud_type = record.get("fraud_type") or "unknown"
        verdicts = {
            "single_agent": record["single_agent_verdict"],
            "multi_agent": record["multi_agent_verdict"],
        }
        for engine, verdict in verdicts.items():
            bucket = _score_verdict(verdict, reference)
            scores[engine][bucket] += 1
            # Checkpoint rows may omit review flags; treat escalated verdicts as review.
            scores[engine]["human_review"] += int(
                record.get(f"{engine}_requires_human_review", verdict in {"suspected_fraud", "inconclusive"})
            )
            if reference:
                type_counter = fraud_type_scores[engine].setdefault(fraud_type, Counter())
                if bucket == "inconclusive":
                    type_counter["inconclusive_fraud"] += 1
                else:
                    type_counter[bucket] += 1
            if verdict in {"suspected_fraud", "inconclusive"}:
                scores[engine]["escalated"] += 1
                scores[engine]["escalated_fraud" if reference else "escalated_nonfraud"] += 1
        if verdicts["single_agent"] == verdicts["multi_agent"]:
            agreement += 1
        else:
            disagreements.append(record)
        completed_ids.append(batch_id)

    if not database.in_transaction:
        database.execute("BEGIN")
    new_attempts = 0
    for index, batch_id in enumerate(batch_ids, 1):
        if batch_id in resumed:
            _apply_record(resumed[batch_id])
            if index % progress_every == 0 or index == planned:
                print(f"{label}Resumed {len(completed_ids):,} of {planned:,} batches.", file=sys.stderr)
            continue
        if max_new_attempts is not None and new_attempts >= max_new_attempts:
            print(
                f"{label}Stopped after {new_attempts:,} new attempts (max_new_attempts).",
                file=sys.stderr,
            )
            break

        request = InvestigationRequest(case_id=f"CASE-{batch_id}", batch_id=batch_id)
        run = None
        last_error: Exception | None = None
        attempts = 4 if model_name else 1
        new_attempts += 1
        for attempt in range(1, attempts + 1):
            try:
                run = compare_with_evidence(
                    *workflows, request, load_case, initial_views=preload, model_name=model_name,
                )
                last_error = None
                break
            except Exception as error:  # noqa: BLE001 - model/API failures should not erase prior batches
                last_error = error
                message = f"{type(error).__name__}: {error}"
                retryable = any(token in message for token in ("429", "503", "RateLimit", "UNAVAILABLE"))
                if attempt < attempts and retryable:
                    wait_s = min(60, 5 * (2 ** (attempt - 1)))
                    print(
                        f"{label}Retry {batch_id} ({index:,}/{planned:,}) "
                        f"attempt {attempt}/{attempts} after {wait_s}s: {message}",
                        file=sys.stderr,
                    )
                    time.sleep(wait_s)
                    continue
                failure = {"batch_id": batch_id, "error": message}
                failures.append(failure)
                print(f"{label}Failed {batch_id} ({index:,}/{planned:,}): {message}", file=sys.stderr)
                if checkpoint_path is not None:
                    with checkpoint_path.open("a", encoding="utf-8") as file:
                        file.write(json.dumps({"status": "error", **failure}) + "\n")
                if not continue_on_error:
                    raise
                break
        if run is None:
            continue
        if model_name:
            time.sleep(2)

        reference = labels[batch_id]
        fraud_type = types.get(batch_id) or "unknown"
        outputs = [getattr(run, engine).report for engine in ENGINES]
        compared = [getattr(run, engine) for engine in ENGINES]
        record = {
            "status": "ok",
            "batch_id": batch_id,
            "reference_fraud": reference,
            "fraud_type": fraud_type,
            "single_agent_verdict": outputs[0].verdict,
            "multi_agent_verdict": outputs[1].verdict,
            "single_agent_requires_human_review": outputs[0].requires_human_review,
            "multi_agent_requires_human_review": outputs[1].requires_human_review,
            "single_agent_duration_seconds": compared[0].duration_seconds,
            "multi_agent_duration_seconds": compared[1].duration_seconds,
            "single_agent_reasoning_steps": compared[0].reasoning_steps,
            "multi_agent_reasoning_steps": compared[1].reasoning_steps,
        }
        if trace_path is not None:
            trace_row = {
                "batch_id": batch_id,
                "reference_fraud": reference,
                "single_agent": {
                    "verdict": outputs[0].verdict,
                    "events": [event.model_dump(mode="json") for event in run.single_agent.events],
                },
                "multi_agent": {
                    "verdict": outputs[1].verdict,
                    "events": [event.model_dump(mode="json") for event in run.multi_agent.events],
                },
            }
            with trace_path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(trace_row) + "\n")
        _apply_record(record)
        if checkpoint_path is not None:
            with checkpoint_path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(record) + "\n")
        if index % progress_every == 0 or index == planned:
            print(f"{label}Evaluated {len(completed_ids):,} of {planned:,} batches.", file=sys.stderr)

    total = len(completed_ids)
    positives = sum(labels[batch_id] for batch_id in completed_ids)
    negatives = total - positives
    metrics = {}
    for engine, scores_for_engine in scores.items():
        metrics[engine] = _engine_metrics(
            scores_for_engine,
            total=total,
            positives=positives,
            negatives=negatives,
            fraud_escalated=scores_for_engine["escalated_fraud"],
            nonfraud_escalated=scores_for_engine["escalated_nonfraud"],
            by_fraud_type=fraud_type_scores[engine],
        )
    result = {
        "mode": model_name or "offline",
        "prediction_unit": "batch",
        "evidence_source": "cleaned_sqlite",
        "available_evidence_views": list(allowed),
        "preloaded_evidence_views": list(preload),
        "policy_caveats": POLICY_CAVEATS,
        "planned_batches": planned,
        "evaluated_batches": total,
        "failed_batches": len(failures),
        "failures": failures,
        "disagreements": disagreements,
        "fraud_batches": positives,
        "non_fraud_batches": negatives,
        "matching_workflow_verdicts": agreement,
        **metrics,
    }
    if split is not None:
        result["split"] = split
    return result


def evaluate_splits(
    database: sqlite3.Connection,
    labels: dict[str, bool],
    batch_splits: dict[str, str],
    splits: tuple[str, ...],
    *,
    limit: int | None = None,
    seed: int = 0,
    run_agent=offline_agent,
    model_name: str | None = None,
    initial_views: tuple[Scope, ...] = COMPARISON_VIEWS,
    ablation: bool = False,
    profile: str = "full_context",
    continue_on_error: bool = False,
    checkpoint_path: Path | None = None,
    max_new_attempts: int | None = None,
    trace_path: Path | None = None,
) -> dict:
    """Evaluate one or more official splits and return a protocol-tagged report."""
    fraud_types = load_fraud_types(database)
    if profile not in COMPARISON_PROFILES:
        raise ValueError(f"Unknown profile {profile!r}.")
    default_preload = COMPARISON_PROFILES[profile]
    preload_views = initial_views if initial_views != COMPARISON_VIEWS else default_preload
    allowed_views = ABLATION_VIEWS if ablation else COMPARISON_VIEWS
    if profile == "full_context" and not ablation:
        preload_views = COMPARISON_VIEWS
        allowed_views = COMPARISON_VIEWS
    if profile == "progressive" and not ablation:
        preload_views = ()
        allowed_views = COMPARISON_VIEWS
    if ablation:
        preload_views = ABLATION_VIEWS
        allowed_views = ABLATION_VIEWS
    reports = {}
    for split in splits:
        pool = sum(
            1 for batch_id, assigned in batch_splits.items()
            if assigned == split and batch_id in labels
        )
        batch_ids = batches_for_split(labels, batch_splits, split, limit=limit, seed=seed)
        report = evaluate_cleaned(
            database, labels, batch_ids, split=split, run_agent=run_agent, model_name=model_name,
            initial_views=preload_views, allowed_views=allowed_views, fraud_types=fraud_types,
            continue_on_error=continue_on_error, checkpoint_path=checkpoint_path,
            max_new_attempts=max_new_attempts,
            trace_path=trace_path,
        )
        report["split_pool_batches"] = pool
        if limit is not None:
            report["sample_limit"] = limit
            report["sample_seed"] = seed
        reports[split] = report

    return {
        "protocol": {
            "train": "Inspect behaviour and develop rules or prompts. Do not use for final claims.",
            "validation": "Tune evidence views, decision gates, and prompts.",
            "test": "Report once after the design is frozen. Do not tune on this split.",
        },
        "assignment_file": DEFAULT_ASSIGNMENTS.name,
        "excluded_batches": sum(
            1 for assigned in batch_splits.values() if assigned == "excluded_boundary_batch"
        ),
        "mode": model_name or "offline",
        "evidence_source": "cleaned_sqlite",
        "evaluation_variant": "leakage_sensitive_ablation" if ablation else "current_trace_x_policy",
        "comparison_profile": profile,
        "available_evidence_views": list(allowed_views),
        "preloaded_evidence_views": list(preload_views),
        "policy_caveats": POLICY_CAVEATS,
        "splits": reports,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", type=Path)
    parser.add_argument(
        "--split",
        choices=(*OFFICIAL_SPLITS, "all"),
        default="all",
        help="Official split to score. Default: all (train, validation, test).",
    )
    parser.add_argument(
        "--assignments",
        type=Path,
        default=DEFAULT_ASSIGNMENTS,
        help="Path to split_assignments.parquet.",
    )
    parser.add_argument("--limit", type=int, help="Optional stratified sample size per selected split.")
    parser.add_argument("--seed", type=int, default=0, help="RNG seed used with --limit.")
    parser.add_argument(
        "--ablation-no-shortcuts",
        action="store_true",
        help="Disable identity/integrity/verification shortcut views (leakage-sensitive evaluation B).",
    )
    parser.add_argument("--manifest-out", type=Path, help="Optional output JSON path for a fixed evaluation manifest.")
    parser.add_argument("--manifest", type=Path, help="Optional frozen manifest JSON with exact batch_ids to evaluate.")
    parser.add_argument("--manifest-fraud", type=int, default=25, help="Fraud cases in generated manifest.")
    parser.add_argument("--manifest-nonfraud", type=int, default=25, help="Non-fraud cases in generated manifest.")
    parser.add_argument(
        "--manifest-only",
        action="store_true",
        help="Generate manifest and exit without running evaluations.",
    )
    parser.add_argument(
        "--profile",
        choices=tuple(COMPARISON_PROFILES),
        default="full_context",
        help="Evidence profile: full_context preloads all views; progressive starts from overview only.",
    )
    parser.add_argument(
        "--continue-on-error",
        action="store_true",
        help="Keep scoring after a batch fails (useful for LLM quota errors).",
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        help="Optional NDJSON path for per-batch outcomes while the run progresses.",
    )
    parser.add_argument(
        "--trace-out",
        type=Path,
        help="Optional NDJSON trace file capturing per-case event traces for both engines.",
    )
    parser.add_argument(
        "--max-new-attempts",
        type=int,
        help=(
            "Optional cap on how many not-yet-checkpointed batches to attempt in this run. "
            "Use with --checkpoint for small chunked retries."
        ),
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--offline", action="store_true",
        help="Use deterministic demo reasoning (default when --model is omitted).",
    )
    modes.add_argument(
        "--model", nargs="?", const="",
        help="Use the LLM for both workflows. Optional model id; otherwise the configured .env model.",
    )
    args = parser.parse_args()

    try:
        settings = Settings()
        use_model = args.model is not None
        if use_model:
            model_name = resolve_cli_model(
                parser, settings, offline=False, model=args.model or None,
            )
            run_agent = model_agent(
                model_name, api_key=settings.require_api_key(), provider=settings.llm_provider,
            )
        else:
            model_name = None
            run_agent = offline_agent
        db_path = args.db_path or settings.phantom_db_path or DEFAULT_DB_PATH
        batch_splits = load_batch_splits(args.assignments)
        selected = OFFICIAL_SPLITS if args.split == "all" else (args.split,)
        with read_database(db_path) as database:
            labels = load_batch_labels(database)
            fraud_types = load_fraud_types(database)
            if args.manifest_out:
                split_for_manifest = args.split if args.split in OFFICIAL_SPLITS else "validation"
                manifest = build_manifest(
                    split=split_for_manifest,
                    labels=labels,
                    batch_splits=batch_splits,
                    fraud_types=fraud_types,
                    fraud_count=args.manifest_fraud,
                    nonfraud_count=args.manifest_nonfraud,
                    seed=args.seed,
                )
                args.manifest_out.parent.mkdir(parents=True, exist_ok=True)
                args.manifest_out.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
                if args.manifest_only:
                    print(json.dumps({"manifest_out": str(args.manifest_out), "cases": len(manifest["batch_ids"])}, indent=2))
                    return
            if args.manifest:
                manifest_split, manifest_batch_ids = load_manifest(args.manifest)
                split_for_manifest = args.split if args.split in OFFICIAL_SPLITS else manifest_split
                if split_for_manifest != manifest_split:
                    raise ValueError(
                        f"Manifest split {manifest_split!r} does not match requested split {split_for_manifest!r}."
                    )
                report = evaluate_cleaned(
                    database,
                    labels,
                    manifest_batch_ids,
                    split=manifest_split,
                    run_agent=run_agent,
                    model_name=model_name,
                    initial_views=COMPARISON_PROFILES[args.profile],
                    allowed_views=COMPARISON_VIEWS,
                    fraud_types=fraud_types,
                    continue_on_error=args.continue_on_error,
                    checkpoint_path=args.checkpoint,
                    max_new_attempts=args.max_new_attempts,
                    trace_path=args.trace_out,
                )
                result = {
                    "protocol": {
                        "manifest": str(args.manifest),
                        "split": manifest_split,
                    },
                    "mode": model_name or "offline",
                    "comparison_profile": args.profile,
                    "available_evidence_views": list(COMPARISON_VIEWS),
                    "preloaded_evidence_views": list(COMPARISON_PROFILES[args.profile]),
                    "splits": {manifest_split: report},
                }
                print(json.dumps(result, indent=2))
                return
            result = evaluate_splits(
                database, labels, batch_splits, selected,
                limit=args.limit, seed=args.seed, run_agent=run_agent, model_name=model_name,
                ablation=args.ablation_no_shortcuts,
                profile=args.profile,
                continue_on_error=args.continue_on_error,
                checkpoint_path=args.checkpoint,
                max_new_attempts=args.max_new_attempts,
                trace_path=args.trace_out,
            )
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
