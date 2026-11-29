"""Structured outputs for PHANTOM role-based investigations."""

from typing import Literal

from pydantic import Field

from ..contracts import Contract, Scope, Verdict


class AgentFinding(Contract):
    summary: str = Field(min_length=1)
    evidence_ids: list[str]
    requested_evidence: list[Scope]


class HypothesisClaim(Contract):
    claim: str = Field(min_length=1)
    supporting_evidence_ids: list[str] = Field(default_factory=list)
    contradicting_evidence_ids: list[str] = Field(default_factory=list)
    status: Literal["supported", "mixed", "weak"] = "mixed"


class Hypothesis(AgentFinding):
    hypothesis: str = Field(min_length=1)
    claims: list[HypothesisClaim] = Field(default_factory=list)
    alternative_explanations: list[str] = Field(default_factory=list)
    candidate_anomaly_types: list[str] = Field(default_factory=list)
    unresolved_questions: list[str] = Field(default_factory=list)
    investigation_limitations: list[str] = Field(default_factory=list)
    confidence_qualitative: Literal["low", "medium", "high"] = "medium"


class ChallengeObjection(Contract):
    objection_id: str = Field(min_length=1)
    objection: str = Field(min_length=1)
    challenged_claim: str | None = None
    supporting_evidence_ids: list[str] = Field(default_factory=list)
    contradicting_evidence_ids: list[str] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)
    severity: Literal["low", "medium", "high"] = "medium"
    requested_evidence: list[Scope] = Field(default_factory=list)


class Challenge(AgentFinding):
    alternative_explanations: list[str]
    evidence_needed: list[str] = Field(default_factory=list)
    objections: list[ChallengeObjection] = Field(default_factory=list)
    outcome: Literal["supports_hypothesis", "partially_supports", "insufficient_evidence", "challenges_hypothesis"] = (
        "partially_supports"
    )


class ObjectionResolution(Contract):
    objection_id: str = Field(min_length=1)
    objection: str = Field(min_length=1)
    resolution: Literal["accepted", "rejected", "partially_resolved", "unresolved"]
    supporting_evidence_ids: list[str] = Field(default_factory=list)
    explanation: str = Field(min_length=1)


class Decision(AgentFinding):
    verdict: Verdict
    fraud_type: str | None
    alternative_explanations: list[str]
    evidence_basis: Literal[
        "serial_registration_conflict",
        "duplicate_serial_flag",
        "broken_seal_flag",
        "storage_temperature_excursion",
        "qr_verification_failure_rate",
    ] | None = None
    contradicting_evidence_ids: list[str] = Field(default_factory=list)
    objection_resolutions: list[ObjectionResolution] = Field(default_factory=list)
    unresolved_issues: list[str] = Field(default_factory=list)
    decision_explanation: str = ""
    investigation_limitations: list[str] = Field(default_factory=list)
    human_review_required: bool | None = None


class Assessment(Decision):
    """The verdict from one agent examining the original evidence."""
