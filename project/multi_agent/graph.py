"""LangGraph orchestration for PHANTOM investigations."""

import sqlite3
from datetime import datetime, timezone
from functools import partial
from operator import add
from pathlib import Path
from typing import Annotated, Callable, TypedDict
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from ..contracts import (
    EvidenceRecord,
    InvestigationEvent,
    InvestigationReport,
    InvestigationRequest,
    InvestigationRun,
    Scope,
)
from ..infrastructure.database import DEFAULT_DB_PATH, read_database
from ..infrastructure.evidence import CaseEvidence, CleanedCase, EvidenceError
from .contracts import AgentFinding, Assessment, Challenge, Decision, Hypothesis
from .evidence_checks import (
    DecisionPolicy,
    apply_policy_verdict,
    check_evidence,
    required_clearance_views,
)


MAX_ROUNDS_MULTI = 2
MAX_TURNS_SINGLE = MAX_ROUNDS_MULTI * 3


class InvestigationContext(TypedDict):
    load_case: Callable[[str], CaseEvidence]


class InvestigationState(TypedDict, total=False):
    request: InvestigationRequest
    run_id: str
    initial_views: tuple[Scope, ...]
    case: CaseEvidence
    initial_overview: list[str]
    available_views: tuple[Scope, ...]
    evidence: list[EvidenceRecord]
    evidence_registry: list[str]
    retrieved_views: list[Scope]
    requested_evidence: list[Scope]
    events: Annotated[list[InvestigationEvent], add]
    execution_events: Annotated[list[str], add]
    round_number: int
    max_rounds: int
    investigator_hypothesis: Hypothesis
    challenger_assessment: Challenge
    adjudicator_decision: Decision
    decision: Decision
    report: InvestigationReport
    token_usage: dict[str, int]
    model_invocations: int
    evidence_retrieval_count: int
    execution_errors: list[str]
    previous_rounds: list[dict]
    needs_follow_up: bool


def _event(state, agent, event_type, message, evidence_ids=None, *, requested_views=None, error=None, latency_ms=None):
    return InvestigationEvent(
        run_id=state.get("run_id"),
        case_id=state["request"].case_id,
        agent=agent,
        event_type=event_type,
        message=message,
        evidence_ids=evidence_ids or [],
        timestamp=datetime.now(timezone.utc),
        round_number=state["round_number"],
        requested_views=requested_views or [],
        latency_ms=latency_ms,
        error=error,
    )


def _dedupe_scopes(scopes: list[Scope], *, case: CaseEvidence, retrieved: list[Scope]) -> list[Scope]:
    seen: set[Scope] = set()
    ordered: list[Scope] = []
    for scope in scopes:
        if scope in seen:
            continue
        seen.add(scope)
        if scope in case.available_views and scope not in retrieved:
            ordered.append(scope)
    return ordered


def _extract_evidence_refs(value) -> list[str]:
    refs: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"evidence_ids", "supporting_evidence_ids", "contradicting_evidence_ids"} and isinstance(item, list):
                refs.extend([e for e in item if isinstance(e, str)])
            refs.extend(_extract_evidence_refs(item))
    elif isinstance(value, list):
        for item in value:
            refs.extend(_extract_evidence_refs(item))
    return refs


def _role_usage_delta(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    keys = set(before) | set(after)
    return {k: after.get(k, 0) - before.get(k, 0) for k in keys if after.get(k, 0) - before.get(k, 0)}


def _retrieve(state: InvestigationState, scopes: list[Scope]) -> dict:
    if not scopes:
        return {"requested_evidence": [], "last_retrieved_evidence_ids": []}
    evidence = list(state["evidence"])
    retrieved = list(state["retrieved_views"])
    events = []
    registry = set(state["evidence_registry"])
    case = state["case"]
    requested_raw = list(dict.fromkeys(scopes))
    requested = _dedupe_scopes(requested_raw, case=case, retrieved=retrieved)
    last_retrieved: list[str] = []
    retrieval_count = state.get("evidence_retrieval_count", 0)
    unavailable = [scope for scope in requested_raw if scope not in case.available_views]
    already_retrieved = [scope for scope in requested_raw if scope in retrieved]
    for scope in unavailable:
        events.append(
            _event(
                state,
                "workflow",
                "evidence_retrieved",
                f"Requested view {scope} is unavailable in this profile.",
                [],
                requested_views=[scope],
                error="view_unavailable",
            )
        )
    for scope in already_retrieved:
        events.append(
            _event(
                state,
                "workflow",
                "evidence_retrieved",
                f"Requested view {scope} was already retrieved earlier.",
                [],
                requested_views=[scope],
            )
        )
    for scope in requested:
        records = case.retrieve(scope)
        evidence.extend(records)
        retrieved.append(scope)
        registry.update(record.evidence_id for record in records)
        last_retrieved.extend([record.evidence_id for record in records])
        retrieval_count += 1
        events.append(
            _event(
                state,
                "workflow",
                "evidence_retrieved",
                f"Retrieved {len(records)} records for {scope}.",
                [record.evidence_id for record in records],
            )
        )
    if len({record.evidence_id for record in evidence}) != len(evidence):
        raise EvidenceError("Evidence IDs must be unique within an investigation.")
    return {
        "evidence": evidence,
        "retrieved_views": retrieved,
        "requested_evidence": requested,
        "last_retrieved_evidence_ids": list(dict.fromkeys(last_retrieved)),
        "evidence_retrieval_count": retrieval_count,
        "evidence_registry": sorted(registry),
        "events": events,
    }


def _request_events(state: InvestigationState, agent: str, scopes: list[Scope]) -> list[InvestigationEvent]:
    if not scopes:
        return []
    unique = list(dict.fromkeys(scopes))
    return [_event(state, agent, "evidence_requested", f"Requested {', '.join(unique)}.", requested_views=unique)]


def _run_role(run_agent, output, state: InvestigationState, *, policy: DecisionPolicy, **handoffs):
    started = datetime.now(timezone.utc)
    evidence = state["evidence"]
    batch_id = state["request"].batch_id
    checks = check_evidence(
        batch_id,
        evidence,
        policy=policy,
        available_views=tuple(state.get("available_views", ())),
        retrieved_views=tuple(state.get("retrieved_views", ())),
    )
    def _serialize_handoff(value):
        return value.model_dump(mode="json") if hasattr(value, "model_dump") else value

    context = {
        "batch_id": batch_id,
        "observed_through": state["case"].observed_through.isoformat(),
        "available_views": state["available_views"],
        "retrieved_views": state["retrieved_views"],
        "evidence_checks": checks.model_context(),
        "evidence": [record.model_dump(mode="json") for record in evidence],
        **{name: _serialize_handoff(finding) for name, finding in handoffs.items()},
    }
    before_usage = dict(state.get("token_usage", {}))
    raw = run_agent(output, context)
    usage = dict(before_usage)
    if isinstance(raw, dict) and "_usage" in raw and isinstance(raw["_usage"], dict):
        for key, value in raw["_usage"].items():
            if isinstance(value, int):
                usage[key] = usage.get(key, 0) + value
        raw = {k: v for k, v in raw.items() if k != "_usage"}
    finding = output.model_validate(raw)
    known = set(state["evidence_registry"])
    all_refs = set(_extract_evidence_refs(finding.model_dump(mode="json")))
    unknown = all_refs - known
    if unknown:
        raise EvidenceError(f"{output.__name__} cited unknown evidence IDs: {sorted(unknown)}.")
    elapsed_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    role_event = _event(
        state,
        "workflow",
        "decision_proposed" if output in {Assessment, Decision} else "hypothesis_proposed" if output is Hypothesis else "challenge_raised",
        f"{output.__name__} completed.",
        finding.evidence_ids,
        latency_ms=elapsed_ms,
    )
    return finding, usage, _role_usage_delta(before_usage, usage), elapsed_ms, role_event


def build_workflow(run_agent: Callable[[type[AgentFinding], dict], AgentFinding], *, single_agent: bool = False):
    max_rounds_default = MAX_TURNS_SINGLE if single_agent else MAX_ROUNDS_MULTI
    max_model_calls = MAX_TURNS_SINGLE
    """Compile a workflow with one investigator or three collaborating roles."""
    policy: DecisionPolicy = "shared"

    def open_case(state, runtime: Runtime[InvestigationContext]):
        case = runtime.context["load_case"](state["request"].batch_id)
        base_evidence = case.overview()
        initial = {
            "run_id": state.get("run_id") or f"run_{uuid4().hex}",
            "case": case,
            "available_views": case.available_views,
            "evidence": base_evidence,
            "initial_overview": [record.evidence_id for record in base_evidence],
            "evidence_registry": sorted(record.evidence_id for record in base_evidence),
            "retrieved_views": [],
            "requested_evidence": [],
            "round_number": 1,
            "max_rounds": max_rounds_default,
            "token_usage": {},
            "model_invocations": 0,
            "evidence_retrieval_count": 0,
            "execution_errors": [],
            "execution_events": [],
            "previous_rounds": [],
            "needs_follow_up": False,
        }
        start = _event(
            {**state, **initial},
            "workflow",
            "investigation_started",
            f"Loaded {len(case.transactions)} lifecycle records through {case.observed_through.isoformat()}.",
        )
        preload = _retrieve({**state, **initial}, list(state.get("initial_views", ())))
        return {**initial, **preload, "events": [start, *preload.get("events", [])]}

    def investigate(state):
        if state.get("model_invocations", 0) >= max_model_calls:
            raise EvidenceError("Model invocation budget exceeded.")
        prior = {"prior_decision": state["decision"]} if "decision" in state else {}
        if state.get("previous_rounds"):
            prior["previous_rounds"] = state["previous_rounds"][-1]
        finding, usage, _, _, role_event = _run_role(run_agent, Hypothesis, state, policy=policy, **prior)
        requests = _dedupe_scopes(finding.requested_evidence, case=state["case"], retrieved=state["retrieved_views"])
        events = [
            role_event,
            _event(state, "investigator", "hypothesis_proposed", f"{finding.hypothesis}. {finding.summary}", finding.evidence_ids),
            *_request_events(state, "investigator", requests),
        ]
        return {
            "investigator_hypothesis": finding,
            "requested_evidence": requests,
            "token_usage": usage,
            "model_invocations": state.get("model_invocations", 0) + 1,
            "events": events,
        }

    def retrieve_investigator_evidence(state):
        return _retrieve(state, state.get("requested_evidence", []))

    def challenge(state):
        if state.get("model_invocations", 0) >= max_model_calls:
            raise EvidenceError("Model invocation budget exceeded.")
        finding, usage, _, _, role_event = _run_role(
            run_agent,
            Challenge,
            state,
            policy=policy,
            hypothesis=state["investigator_hypothesis"],
        )
        objection_requests = [scope for objection in finding.objections for scope in objection.requested_evidence]
        requests = _dedupe_scopes(
            [*finding.requested_evidence, *objection_requests],
            case=state["case"],
            retrieved=state["retrieved_views"],
        )
        message = finding.summary
        if finding.evidence_needed:
            message += " Evidence needed. " + " ".join(finding.evidence_needed)
        events = [
            role_event,
            _event(state, "challenger", "challenge_raised", message, finding.evidence_ids),
            *_request_events(state, "challenger", requests),
        ]
        return {
            "challenger_assessment": finding,
            "requested_evidence": requests,
            "token_usage": usage,
            "model_invocations": state.get("model_invocations", 0) + 1,
            "events": events,
        }

    def retrieve_challenge_evidence(state):
        return _retrieve(state, state.get("requested_evidence", []))

    def adjudicate(state):
        if state.get("model_invocations", 0) >= max_model_calls:
            raise EvidenceError("Model invocation budget exceeded.")
        decision, usage, _, _, role_event = _run_role(
            run_agent,
            Decision,
            state,
            policy=policy,
            hypothesis=state["investigator_hypothesis"],
            challenge=state["challenger_assessment"],
        )
        if decision.verdict != "inconclusive" and not decision.evidence_ids:
            raise EvidenceError(f"A {decision.verdict} verdict requires cited evidence.")
        requests = _dedupe_scopes(decision.requested_evidence, case=state["case"], retrieved=state["retrieved_views"])
        events = [
            role_event,
            _event(state, "adjudicator", "decision_proposed", decision.summary, decision.evidence_ids),
            *_request_events(state, "adjudicator", requests),
        ]
        material_objections = {
            objection.objection_id
            for objection in state["challenger_assessment"].objections
            if objection.severity in {"medium", "high"}
        }
        resolution_ids = {resolution.objection_id for resolution in decision.objection_resolutions}
        missing_resolutions = material_objections - resolution_ids
        if missing_resolutions:
            raise EvidenceError(f"Adjudicator omitted resolutions for material objections: {sorted(missing_resolutions)}.")
        unknown_resolutions = resolution_ids - {objection.objection_id for objection in state["challenger_assessment"].objections}
        if unknown_resolutions:
            raise EvidenceError(f"Adjudicator referenced unknown objections: {sorted(unknown_resolutions)}.")
        return {
            "adjudicator_decision": decision,
            "decision": decision,
            "requested_evidence": requests,
            "token_usage": usage,
            "model_invocations": state.get("model_invocations", 0) + 1,
            "events": events,
        }

    def assess(state):
        if state.get("model_invocations", 0) >= max_model_calls:
            raise EvidenceError("Model invocation budget exceeded.")
        prior = {"prior_assessment": state["decision"]} if "decision" in state else {}
        if state.get("previous_rounds"):
            prior["previous_rounds"] = state["previous_rounds"][-1]
        decision, usage, _, _, role_event = _run_role(run_agent, Assessment, state, policy=policy, **prior)
        if decision.verdict != "inconclusive" and not decision.evidence_ids:
            raise EvidenceError(f"A {decision.verdict} verdict requires cited evidence.")
        requests = _dedupe_scopes(decision.requested_evidence, case=state["case"], retrieved=state["retrieved_views"])
        events = [
            role_event,
            _event(state, "single_agent", "decision_proposed", decision.summary, decision.evidence_ids),
            *_request_events(state, "single_agent", requests),
        ]
        return {
            "decision": decision,
            "requested_evidence": requests,
            "token_usage": usage,
            "model_invocations": state.get("model_invocations", 0) + 1,
            "events": events,
        }

    def retrieve_assessment_evidence(state):
        return _retrieve(state, state.get("requested_evidence", []))

    def validate(state):
        decision = state["decision"]
        request = state["request"]
        checks = check_evidence(
            request.batch_id,
            state["evidence"],
            policy=policy,
            available_views=tuple(state.get("available_views", ())),
            retrieved_views=tuple(state.get("retrieved_views", ())),
        )
        verdict, summary, evidence_ids, fraud_type = apply_policy_verdict(decision, checks)
        missing_essential: list[Scope] = [
            scope for scope in required_clearance_views()
            if checks.inspection_status_by_view.get(scope) not in {"requested_with_records", "requested_empty"}
        ]
        requested_union = list(dict.fromkeys([*decision.requested_evidence, *missing_essential]))
        unresolved_requested = _dedupe_scopes(
            requested_union,
            case=state["case"],
            retrieved=state["retrieved_views"],
        )
        needs_follow_up = (
            bool(unresolved_requested)
            and state["round_number"] < state.get("max_rounds", max_rounds_default)
        )
        if unresolved_requested and state["round_number"] >= state.get("max_rounds", max_rounds_default):
            verdict = "inconclusive"
            summary = (
                f"{summary} Additional requested evidence remained unresolved at max round budget."
            )
            fraud_type = None
        if verdict == "no_fraud_detected":
            challenger = state.get("challenger_assessment")
            high_ids = {
                objection.objection_id
                for objection in (challenger.objections if challenger else [])
                if objection.severity == "high"
            }
            unresolved_high = {
                item.objection_id
                for item in decision.objection_resolutions
                if item.objection_id in high_ids and item.resolution == "unresolved"
            }
            if unresolved_high:
                verdict = "inconclusive"
                summary = (
                    f"{summary} High-severity challenger objections remained unresolved: {', '.join(sorted(unresolved_high))}."
                )
                fraud_type = None
        events = []
        if verdict != decision.verdict and not unresolved_requested:
            events.append(
                _event(
                    state,
                    "workflow",
                    "evidence_gate_applied",
                    f"Revised {decision.verdict} to {verdict}. {summary}",
                    evidence_ids,
                )
            )
        report = InvestigationReport(
            case_id=request.case_id,
            batch_id=request.batch_id,
            verdict=verdict,
            fraud_type=fraud_type if verdict == "suspected_fraud" else None,
            evidence_ids=list(dict.fromkeys(evidence_ids)),
            alternative_explanations=decision.alternative_explanations,
            reasoning_summary=summary,
            requires_human_review=verdict != "no_fraud_detected",
        )
        return {
            "report": report,
            "needs_follow_up": needs_follow_up,
            "requested_evidence": unresolved_requested,
            "events": events,
        }

    def follow_up(state):
        history = list(state.get("previous_rounds", []))
        history.append(
            {
                "round_number": state["round_number"],
                "hypothesis": state.get("investigator_hypothesis").model_dump(mode="json") if state.get("investigator_hypothesis") else None,
                "challenge": state.get("challenger_assessment").model_dump(mode="json") if state.get("challenger_assessment") else None,
                "decision": state.get("decision").model_dump(mode="json") if state.get("decision") else None,
                "requested_evidence": state.get("requested_evidence", []),
                "newly_retrieved_evidence_ids": state.get("last_retrieved_evidence_ids", []),
            }
        )
        next_round = state["round_number"] + 1
        update = _retrieve({**state, "round_number": next_round}, state.get("requested_evidence", []))
        return {**update, "round_number": next_round, "previous_rounds": history}

    def route_after_validate(state):
        return "follow_up" if state.get("needs_follow_up") else "finish"

    def route_after_assessment_retrieve(state):
        has_new = bool(state.get("last_retrieved_evidence_ids"))
        within_budget = state["round_number"] < state.get("max_rounds", max_rounds_default)
        return "assess" if has_new and within_budget else "validate"

    def finish(state):
        report = state["report"]
        event = _event(
            state,
            "workflow",
            "investigation_completed",
            f"Verdict: {report.verdict}. {report.reasoning_summary}",
            report.evidence_ids,
        )
        return {"events": [event]}

    graph = StateGraph(InvestigationState, context_schema=InvestigationContext)
    graph.add_node("open_case", open_case)
    graph.add_node("investigate", investigate)
    graph.add_node("retrieve_investigator_evidence", retrieve_investigator_evidence)
    graph.add_node("challenge", challenge)
    graph.add_node("retrieve_challenge_evidence", retrieve_challenge_evidence)
    graph.add_node("adjudicate", adjudicate)
    graph.add_node("assess", assess)
    graph.add_node("retrieve_assessment_evidence", retrieve_assessment_evidence)
    graph.add_node("validate", validate)
    graph.add_node("follow_up", follow_up)
    graph.add_node("finish", finish)

    graph.add_edge(START, "open_case")
    if single_agent:
        graph.add_edge("open_case", "assess")
        graph.add_edge("assess", "retrieve_assessment_evidence")
        graph.add_conditional_edges(
            "retrieve_assessment_evidence",
            route_after_assessment_retrieve,
            {"assess": "assess", "validate": "validate"},
        )
        graph.add_conditional_edges("validate", route_after_validate, {"follow_up": "follow_up", "finish": "finish"})
        graph.add_edge("follow_up", "assess")
    else:
        graph.add_edge("open_case", "investigate")
        graph.add_edge("investigate", "retrieve_investigator_evidence")
        graph.add_edge("retrieve_investigator_evidence", "challenge")
        graph.add_edge("challenge", "retrieve_challenge_evidence")
        graph.add_edge("retrieve_challenge_evidence", "adjudicate")
        graph.add_edge("adjudicate", "validate")
        graph.add_conditional_edges("validate", route_after_validate, {"follow_up": "follow_up", "finish": "finish"})
        graph.add_edge("follow_up", "investigate")
    graph.add_edge("finish", END)
    return graph.compile()


def investigate_batch(
    workflow, request: InvestigationRequest, db_path: Path = DEFAULT_DB_PATH,
) -> InvestigationRun:
    """Run the workflow and return the report, its evidence, and the event trace."""
    with read_database(db_path) as database:
        # Every evidence request in this case sees the same read snapshot.
        database.execute("BEGIN")
        return investigate_in_snapshot(workflow, request, database)


def investigate_with_evidence(
    workflow, request: InvestigationRequest, load_case: Callable[[str], CaseEvidence],
    *, initial_views: tuple[Scope, ...] = (),
) -> InvestigationRun:
    """Run with an evidence loader and any available views supplied up front."""
    final = workflow.invoke(
        {"request": request, "initial_views": initial_views}, context={"load_case": load_case},
    )
    return InvestigationRun(report=final["report"], evidence=final["evidence"], events=final["events"])


def investigate_in_snapshot(workflow, request, database, *, initial_views: tuple[Scope, ...] = ()) -> InvestigationRun:
    """Run against an open SQLite read snapshot."""
    return investigate_with_evidence(
        workflow, request, partial(CleanedCase.load, database), initial_views=initial_views,
    )
