"""Inputs, evidence and results that both investigation systems can share."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue


Scope = Literal[
    "sensor_readings", "serial_registry", "identity_flags", "integrity_flags", "verification_flags",
]
Verdict = Literal["suspected_fraud", "no_fraud_detected", "inconclusive"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InvestigationRequest(Contract):
    case_id: str = Field(min_length=1)
    batch_id: str = Field(min_length=1)


class EvidenceRecord(Contract):
    evidence_id: str
    source: str
    values: dict[str, JsonValue]


class InvestigationReport(Contract):
    case_id: str
    batch_id: str
    verdict: Verdict
    fraud_type: str | None
    evidence_ids: list[str]
    alternative_explanations: list[str]
    reasoning_summary: str
    requires_human_review: bool


class InvestigationEvent(Contract):
    run_id: str | None = None
    case_id: str
    agent: Literal["workflow", "investigator", "challenger", "adjudicator", "single_agent"]
    event_type: Literal[
        "investigation_started",
        "hypothesis_proposed",
        "challenge_raised",
        "decision_proposed",
        "evidence_requested",
        "evidence_retrieved",
        "evidence_gate_applied",
        "investigation_completed",
    ]
    message: str
    evidence_ids: list[str]
    timestamp: datetime
    round_number: int
    requested_views: list[Scope] = Field(default_factory=list)
    model_usage: dict[str, int] = Field(default_factory=dict)
    latency_ms: int | None = None
    error: str | None = None


class InvestigationRun(Contract):
    report: InvestigationReport
    evidence: list[EvidenceRecord]
    events: list[InvestigationEvent]


class ComparedInvestigation(Contract):
    report: InvestigationReport
    events: list[InvestigationEvent]
    reasoning_steps: int
    duration_seconds: float


class ComparisonReport(Contract):
    case_id: str
    batch_id: str
    model: str | None
    additional_evidence_views: list[Scope]
    evidence: list[EvidenceRecord]
    single_agent: ComparedInvestigation
    multi_agent: ComparedInvestigation
