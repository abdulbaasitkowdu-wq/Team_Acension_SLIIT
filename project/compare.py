"""Compare both PHANTOM workflows on one batch and print a shared report."""

import argparse
import sqlite3
from functools import partial
from html import escape
from pathlib import Path
from time import perf_counter
from typing import Callable

from .contracts import ComparedInvestigation, ComparisonReport, InvestigationRequest, Scope
from .infrastructure.database import DEFAULT_DB_PATH, read_database
from .infrastructure.evidence import CaseEvidence, CleanedCase, EvidenceError
from .multi_agent.agents import model_agent, offline_agent
from .multi_agent.graph import build_workflow, investigate_with_evidence
from .settings import Settings, resolve_cli_model


COMPARISON_VIEWS: tuple[Scope, ...] = (
    "sensor_readings", "serial_registry", "identity_flags", "integrity_flags", "verification_flags",
)
# Leakage-sensitive ablation: exclude unresolved/synthetic shortcut views.
ABLATION_VIEWS: tuple[Scope, ...] = ("sensor_readings", "serial_registry")
REASONING_EVENTS = {"hypothesis_proposed", "challenge_raised", "decision_proposed"}
COMPARISON_PROFILES = {
    "full_context": COMPARISON_VIEWS,
    "progressive": (),
}


def compare_with_evidence(
    single_workflow, multi_workflow, request: InvestigationRequest, load_case: Callable[[str], CaseEvidence],
    *, initial_views: tuple[Scope, ...], model_name: str | None = None,
) -> ComparisonReport:
    """Compare both workflows using the same source and available evidence views."""

    def run(workflow):
        start = perf_counter()
        result = investigate_with_evidence(workflow, request, load_case, initial_views=initial_views)
        compared = ComparedInvestigation(
            report=result.report,
            events=result.events,
            reasoning_steps=sum(event.event_type in REASONING_EVENTS for event in result.events),
            duration_seconds=perf_counter() - start,
        )
        return result.evidence, compared

    evidence, single = run(single_workflow)
    multi_evidence, multi = run(multi_workflow)
    # In full-context comparisons both engines should see the same final evidence set.
    # In progressive mode, retrieval paths can diverge while permissions remain equal.
    if initial_views and evidence != multi_evidence:
        raise EvidenceError("Both workflows must receive the same original evidence for comparison.")

    return ComparisonReport(
        case_id=request.case_id,
        batch_id=request.batch_id,
        model=model_name,
        additional_evidence_views=list(initial_views),
        evidence=evidence,
        single_agent=single,
        multi_agent=multi,
    )


def compare_investigations(
    single_workflow, multi_workflow, request: InvestigationRequest,
    db_path: Path = DEFAULT_DB_PATH, *, model_name: str | None = None, profile: str = "full_context",
) -> ComparisonReport:
    """Supply the same original evidence to both workflows in one SQLite read snapshot."""
    if profile not in COMPARISON_PROFILES:
        raise ValueError(f"Unknown comparison profile {profile!r}.")
    initial_views = COMPARISON_PROFILES[profile]
    with read_database(db_path) as database:
        database.execute("BEGIN")
        return compare_with_evidence(
            single_workflow, multi_workflow, request, partial(CleanedCase.load, database),
            initial_views=initial_views, model_name=model_name,
        )


def _markdown_text(value: str) -> str:
    escaped = escape(" ".join(value.split()), quote=False)
    for character in "|`*[\\]":
        escaped = escaped.replace(character, f"&#{ord(character)};")
    return escaped


def _markdown_list(values: list[str]) -> str:
    return "<br>".join(map(_markdown_text, values)) or "None"


def render_markdown(comparison: ComparisonReport) -> str:
    single = comparison.single_agent
    multi = comparison.multi_agent
    left, right = single.report, multi.report
    rows = (
        ("Verdict", _markdown_text(left.verdict), _markdown_text(right.verdict)),
        ("Fraud type", _markdown_text(left.fraud_type or "None"), _markdown_text(right.fraud_type or "None")),
        ("Human review required", "Yes" if left.requires_human_review else "No", "Yes" if right.requires_human_review else "No"),
        ("Reasoning summary", _markdown_text(left.reasoning_summary), _markdown_text(right.reasoning_summary)),
        ("Alternative explanations", _markdown_list(left.alternative_explanations), _markdown_list(right.alternative_explanations)),
        ("Cited evidence IDs", _markdown_list(left.evidence_ids), _markdown_list(right.evidence_ids)),
        ("Reasoning steps", str(single.reasoning_steps), str(multi.reasoning_steps)),
        ("Workflow time", f"{single.duration_seconds:.3f} s", f"{multi.duration_seconds:.3f} s"),
    )
    case_id = _markdown_text(comparison.case_id)
    batch_id = _markdown_text(comparison.batch_id)
    model = _markdown_text(comparison.model) if comparison.model else "Offline (deterministic)"
    views = ", ".join(view.replace("_", " ") for view in comparison.additional_evidence_views)
    lines = [
        "# PHANTOM investigation comparison",
        "",
        f"Case **{case_id}** covers batch **{batch_id}**. Reasoning mode is **{model}**.",
        f"Both workflows received the same {len(comparison.evidence)} records from the batch overview and the following views ({views}).",
        "",
        "| Result | Single agent | Multi-agent workflow |",
        "| --- | --- | --- |",
        *(f"| {label} | {a} | {b} |" for label, a, b in rows),
        "",
        "Each reasoning step is one completed agent response. Workflow time includes evidence loading.",
    ]

    cited_ids = set(left.evidence_ids) | set(right.evidence_ids)
    if cited_ids:
        lines.extend(["", "## Cited records", "", "| Evidence ID | Recorded fields |", "| --- | --- |"])
        for record in comparison.evidence:
            if record.evidence_id in cited_ids:
                fields = ", ".join(f"{key}={value}" for key, value in record.values.items())
                lines.append(f"| {_markdown_text(record.evidence_id)} | {_markdown_text(fields)} |")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-id", required=True, help="Batch ID from the cleaned TRACE-X data.")
    parser.add_argument("--case-id", help="Case ID shared by both workflows.")
    parser.add_argument("--db-path", type=Path)
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument(
        "--profile",
        choices=tuple(COMPARISON_PROFILES),
        default="full_context",
        help="Comparison profile: full_context preloads all views; progressive starts from overview only.",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--offline", action="store_true", help="Use deterministic demo reasoning.")
    modes.add_argument("--model", help="Override the configured model for both workflows.")
    args = parser.parse_args()

    try:
        settings = Settings()
        model_name = resolve_cli_model(parser, settings, offline=args.offline, model=args.model)
        run_agent = offline_agent
        if model_name:
            run_agent = model_agent(model_name, api_key=settings.require_api_key(), provider=settings.llm_provider)
        request = InvestigationRequest(case_id=args.case_id or f"CASE-{args.batch_id}", batch_id=args.batch_id)
        result = compare_investigations(
            build_workflow(run_agent, single_agent=True), build_workflow(run_agent), request,
            args.db_path or settings.phantom_db_path, model_name=model_name, profile=args.profile,
        )
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")

    print(result.model_dump_json(indent=2) if args.format == "json" else render_markdown(result))


if __name__ == "__main__":
    main()
