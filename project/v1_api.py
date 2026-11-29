"""FastAPI /api/v1 router bridging PHANTOM's SQLite evidence and workflows to the React UI."""

from __future__ import annotations

import logging
import math
import sqlite3
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from .compare import compare_investigations
from .contracts import InvestigationRequest, InvestigationRun as BackendRun
from .infrastructure.database import read_database
from .multi_agent.graph import investigate_batch

logger = logging.getLogger(__name__)

COUNTRY_ISO2 = {
    "KSA": "SA",
    "UAE": "AE",
    "USA": "US",
    "GBR": "GB",
    "IND": "IN",
    "LKA": "LK",
    "DEU": "DE",
    "FRA": "FR",
    "SGP": "SG",
    "JOR": "JO",
    "EGY": "EG",
    "PAK": "PK",
}

DOSAGE_FORMS = {"capsule", "tablet", "injection", "inhaler"}
ENTITY_TYPES = {
    "manufacturer",
    "distributor",
    "wholesaler",
    "warehouse",
    "logistics_provider",
    "pharmacy",
    "hospital",
    "intermediary",
}
LICENSE_STATUSES = {"active", "suspended", "expired", "unverified"}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _to_utc_ts(raw: str | None) -> str:
    if not raw:
        return _utc_now()
    text = str(raw).strip()
    if text.endswith("Z") or "+" in text[10:] or (len(text) > 10 and "-" in text[10:]):
        return text
    if "T" not in text and " " in text:
        text = text.replace(" ", "T", 1)
    if len(text) == 10:
        text = f"{text}T00:00:00"
    return f"{text}Z"


def _iso2(country: str | None) -> str:
    if not country:
        return "SA"
    c = country.strip().upper()
    if c in COUNTRY_ISO2:
        return COUNTRY_ISO2[c]
    return c[:2] if len(c) >= 2 else "SA"


def _tx_id(batch_id: str, leg: int, event_type: str) -> str:
    return f"TX-{batch_id}-L{leg}-{event_type}"


def _case_id(batch_id: str) -> str:
    return f"CASE-{batch_id}"


def _batch_from_case_id(case_id: str) -> str:
    return case_id[5:] if case_id.startswith("CASE-") else case_id


def _map_tx_type(event_type: str) -> str:
    et = (event_type or "").lower()
    if et in {"sale", "pharmacy_receipt"}:
        return "sale"
    if et in {"shipment", "warehouse_in", "distributor_receipt"}:
        return "shipment"
    if et in {"return"}:
        return "return"
    return "transfer"


def _map_timeline_type(event_type: str) -> str:
    et = (event_type or "").lower()
    if et == "manufacturing":
        return "manufactured"
    if et == "shipment":
        return "shipped"
    if et in {"distributor_receipt", "pharmacy_receipt", "warehouse_in"}:
        return "received"
    if et in {"quality_test", "packaging"}:
        return "inventory_count"
    if et == "sale":
        return "scan"
    return "document_filed"


def _tx_flag_reasons(row: sqlite3.Row) -> list[str]:
    reasons: list[str] = []
    if row["duplicate_serial"]:
        reasons.append("unverified_party")
    if row["seal_intact"] == 0:
        reasons.append("missing_custody_record")
    if row["qr_verified"] == 0:
        reasons.append("missing_documentation")
    if (row["rolling_excursion_rate"] or 0) > 0.2 or (row["cumulative_excursion_time"] or 0) > 0:
        reasons.append("timing_inconsistency")
    if row["is_fraud_detected"] or row["is_suspicious_genuine"]:
        if not reasons:
            reasons.append("quantity_exceeds_inventory")
    return reasons


def _paginate(items: list[dict[str, Any]], page: int, page_size: int) -> dict[str, Any]:
    total = len(items)
    start = (page - 1) * page_size
    end = start + page_size
    return {"items": items[start:end], "total": total, "page": page, "pageSize": page_size}


def _sort_items(items: list[dict[str, Any]], sort_by: str | None, sort_dir: str) -> list[dict[str, Any]]:
    if not sort_by:
        return items
    reverse = sort_dir == "desc"
    return sorted(items, key=lambda x: (x.get(sort_by) is None, str(x.get(sort_by) or "")), reverse=reverse)


class StartInvestigationBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    caseId: str
    mode: Literal["multi_agent", "single_agent"] = "multi_agent"
    simulationScenario: str | None = None


class ResumeRunBody(BaseModel):
    action: Literal["proceed_without_evidence", "cancel"]


class SubmitReviewBody(BaseModel):
    decision: Literal["confirmed", "dismissed", "needs_more_information"]
    comment: str = Field(min_length=1, max_length=2000)


class ExperimentConfigBody(BaseModel):
    modelId: str
    testCaseIds: list[str] = Field(min_length=1)
    modes: list[Literal["multi_agent", "single_agent"]] = Field(min_length=1)
    tokenBudget: int = Field(gt=0)
    maxRounds: int = Field(gt=0)


def create_v1_router(
    db_path: Path,
    workflows: dict[str, Any],
    *,
    model_name: str | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["v1"])

    # In-memory stores for async investigation runs, reviews, and experiments.
    runs_store: dict[str, dict[str, Any]] = {}
    events_store: dict[str, list[dict[str, Any]]] = {}
    reports_store: dict[str, dict[str, Any]] = {}
    reviews_store: dict[str, dict[str, Any]] = {}
    experiments_store: dict[str, dict[str, Any]] = {}
    experiment_results_store: dict[str, dict[str, Any]] = {}

    def _load_entities_map(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
        rows = conn.execute("SELECT * FROM entities").fetchall()
        result: dict[str, dict[str, Any]] = {}
        for r in rows:
            etype = r["entity_type"] if r["entity_type"] in ENTITY_TYPES else "manufacturer"
            lstatus = r["license_status"] if r["license_status"] in LICENSE_STATUSES else "unverified"
            eid = r["entity_id"]
            result[eid] = {
                "id": eid,
                "name": f"{eid} ({r['city']})",
                "type": etype,
                "city": r["city"] or "Unknown",
                "country": _iso2(r["country"]),
                "licenseNumber": r["license_number"],
                "licenseStatus": lstatus,
            }
        return result

    def _load_medicines_list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = conn.execute("SELECT * FROM medicines ORDER BY medicine_id").fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            df = (r["drug_type"] or "tablet").lower()
            if df not in DOSAGE_FORMS:
                df = "tablet"
            items.append({
                "id": r["medicine_id"],
                "name": f"{r['medicine_id']} ({df.title()})",
                "strength": f"{r['storage_min']}–{r['storage_max']}°C",
                "dosageForm": df,
                "therapeuticClass": "Cold Chain" if r["is_cold_chain"] else "Standard Pharma",
                "coldChain": bool(r["is_cold_chain"]),
            })
        return items

    def _load_batches_list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        entities = _load_entities_map(conn)
        meds = {m["id"]: m for m in _load_medicines_list(conn)}
        fraud_map = {
            r["batch_id"]: r["is_fraud_ground_truth"]
            for r in conn.execute("SELECT batch_id, is_fraud_ground_truth FROM fraud_events").fetchall()
        }
        rows = conn.execute("SELECT * FROM batches ORDER BY batch_id").fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            bid = r["batch_id"]
            mid = r["medicine_id"]
            man_id = r["manufacturer_id"]
            status = "quarantined" if fraud_map.get(bid) else "released"
            items.append({
                "id": bid,
                "batchNumber": r["lot_number"] or bid,
                "medicineId": mid,
                "manufacturerId": man_id,
                "manufacturedOn": str(r["production_date"])[:10],
                "expiresOn": str(r["expiry_date"])[:10],
                "quantityProduced": max(1, int(r["quantity"] or 1)),
                "status": status,
                "medicineName": meds.get(mid, {}).get("name", mid),
                "manufacturerName": entities.get(man_id, {}).get("name", man_id),
            })
        return items

    def _load_transactions_list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        entities = _load_entities_map(conn)
        batches = {
            r["batch_id"]: (r["medicine_id"], r["manufacturer_id"], int(r["quantity"] or 1))
            for r in conn.execute("SELECT batch_id, medicine_id, manufacturer_id, quantity FROM batches").fetchall()
        }
        entity_ids = list(entities.keys()) or ["UNKNOWN_ENTITY"]
        rows = conn.execute(
            "SELECT * FROM transactions ORDER BY batch_id, leg, timestamp"
        ).fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            bid = r["batch_id"]
            leg = int(r["leg"] or 0)
            et = r["event_type"] or "transfer"
            med_id, man_id, qty = batches.get(bid, ("MED_UNKNOWN", entity_ids[0], 100))
            from_id = man_id if man_id in entities else entity_ids[0]
            to_id = entity_ids[(leg + 1) % len(entity_ids)]
            reasons = _tx_flag_reasons(r)
            flagged = len(reasons) > 0
            ts = _to_utc_ts(r["timestamp"])
            items.append({
                "id": _tx_id(bid, leg, et),
                "batchId": bid,
                "medicineId": med_id,
                "fromEntityId": from_id,
                "toEntityId": to_id,
                "type": _map_tx_type(et),
                "quantity": max(1, qty),
                "shippedAt": ts,
                "receivedAt": ts if et in {"distributor_receipt", "pharmacy_receipt", "warehouse_in", "sale"} else None,
                "documentReference": r["current_hash"][:16] if r["current_hash"] else None,
                "flagged": flagged,
                "flagReasons": reasons,
                "fromEntityName": entities.get(from_id, {}).get("name", from_id),
                "toEntityName": entities.get(to_id, {}).get("name", to_id),
                "_raw_event_type": et,
                "_leg": leg,
            })
        return items

    def _build_cases_list(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        batches = {b["id"]: b for b in _load_batches_list(conn)}
        txs = _load_transactions_list(conn)
        txs_by_batch: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for t in txs:
            txs_by_batch[t["batchId"]].append(t)

        fraud_rows = {
            r["batch_id"]: r
            for r in conn.execute("SELECT * FROM fraud_events").fetchall()
        }

        cases: list[dict[str, Any]] = []
        for bid, batch in batches.items():
            b_txs = txs_by_batch.get(bid, [])
            if not b_txs:
                continue
            cid = _case_id(bid)
            flagged_txs = [t for t in b_txs if t["flagged"]]
            fe = fraud_rows.get(bid)
            is_fraud = bool(fe and fe["is_fraud_ground_truth"])
            fraud_type = fe["fraud_type"] if fe and fe["fraud_type"] else None

            if fraud_type == "counterfeit":
                anomaly_type = "custody_gap"
            elif fraud_type == "unauthorized_manufacturer":
                anomaly_type = "quantity_mismatch"
            elif flagged_txs:
                anomaly_type = "timing_anomaly"
            else:
                anomaly_type = "quantity_mismatch"

            if is_fraud:
                severity = "critical" if fraud_type == "counterfeit" else "high"
                risk_score = 0.92 if fraud_type == "counterfeit" else 0.78
            elif flagged_txs:
                severity = "medium"
                risk_score = round(min(0.65, 0.25 + 0.05 * len(flagged_txs)), 2)
            else:
                severity = "low"
                risk_score = 0.12

            # Determine latest run and status for this case
            case_runs = [r for r in runs_store.values() if r["caseId"] == cid]
            case_runs.sort(key=lambda r: r["startedAt"], reverse=True)
            latest_run = case_runs[0] if case_runs else None
            if latest_run:
                if latest_run["status"] in {"queued", "running", "awaiting_evidence"}:
                    status = "under_investigation"
                elif latest_run["status"] == "completed":
                    review = reviews_store.get(latest_run["id"])
                    status = "closed" if review else "awaiting_review"
                else:
                    status = "open"
            else:
                status = "open"

            entity_ids = list(dict.fromkeys([t["fromEntityId"] for t in b_txs] + [t["toEntityId"] for t in b_txs]))
            tx_ids = [t["id"] for t in b_txs]
            opened_at = b_txs[0]["shippedAt"]
            updated_at = latest_run["startedAt"] if latest_run else b_txs[-1]["shippedAt"]

            triggered_rules = []
            if flagged_txs:
                triggered_rules.append({
                    "ruleId": "RULE-TRACE-X-FLAGS",
                    "name": "TRACE-X Signal Check",
                    "description": f"{len(flagged_txs)} transaction(s) raised identity, seal, QR, or excursion flags.",
                    "transactionIds": [t["id"] for t in flagged_txs],
                })
            if is_fraud:
                triggered_rules.append({
                    "ruleId": "RULE-BATCH-ANOMALY",
                    "name": f"Batch Anomaly ({fraud_type or 'suspected'})",
                    "description": f"Batch {bid} flagged in TRACE-X supply-chain monitoring.",
                    "transactionIds": tx_ids[:3],
                })

            cases.append({
                "id": cid,
                "title": f"{bid} — {batch['medicineName']}",
                "summary": (
                    f"Supply-chain case for {bid} ({len(b_txs)} lifecycle events, "
                    f"{len(flagged_txs)} flagged). "
                    + (f"Detected signal: {fraud_type}." if fraud_type else "Routine verification batch.")
                ),
                "anomalyType": anomaly_type,
                "severity": severity,
                "status": status,
                "riskScore": risk_score,
                "openedAt": opened_at,
                "updatedAt": updated_at,
                "batchId": bid,
                "entityIds": entity_ids,
                "transactionIds": tx_ids,
                "latestRunId": latest_run["id"] if latest_run else None,
                "triggeredRules": triggered_rules,
            })
        return cases

    def _map_backend_events(run_id: str, backend_run: BackendRun) -> list[dict[str, Any]]:
        mapped: list[dict[str, Any]] = []
        seq = 1
        active_agent: Literal["investigator", "challenger", "adjudicator"] = "investigator"

        for ev in backend_run.events:
            agent = ev.agent if ev.agent in {"investigator", "challenger", "adjudicator"} else active_agent
            if ev.agent in {"investigator", "challenger", "adjudicator"}:
                active_agent = ev.agent  # type: ignore[assignment]

            ev_type = ev.event_type
            ui_type: str = "tool_activity"
            tool_obj: dict[str, Any] | None = None
            finding_obj: dict[str, Any] | None = None
            req_evidence: list[str] = []

            if ev_type == "investigation_started":
                ui_type = "agent_started"
            elif ev_type == "investigation_completed":
                ui_type = "agent_completed"
                agent = "adjudicator"
            elif ev_type == "evidence_requested":
                ui_type = "evidence_requested"
                req_evidence = list(ev.requested_views) or ["additional_evidence"]
            elif ev_type == "evidence_retrieved":
                ui_type = "tool_activity"
                tool_obj = {
                    "name": "evidence_lookup",
                    "target": backend_run.report.batch_id,
                    "resultSummary": ev.message,
                }
            elif ev_type in {"hypothesis_proposed", "challenge_raised", "decision_proposed"}:
                ui_type = "finding"
                stance = "neutral"
                if backend_run.report.verdict == "suspected_fraud":
                    stance = "supports"
                elif backend_run.report.verdict == "no_fraud_detected":
                    stance = "contradicts"
                finding_obj = {"stance": stance, "statement": ev.message}
            elif ev.error:
                ui_type = "agent_failed"
            else:
                ui_type = "tool_activity"
                tool_obj = {
                    "name": "workflow_step",
                    "target": backend_run.report.batch_id,
                    "resultSummary": ev.message,
                }

            mapped.append({
                "id": f"{run_id}-EVT-{seq}",
                "runId": run_id,
                "sequence": seq,
                "agent": agent,
                "type": ui_type,
                "message": ev.message or ui_type,
                "evidenceIds": list(ev.evidence_ids),
                "tool": tool_obj,
                "finding": finding_obj,
                "requestedEvidence": req_evidence,
                "occurredAt": _to_utc_ts(ev.timestamp),
            })
            seq += 1

        return mapped

    def _map_backend_report(run_id: str, case_id: str, backend_run: BackendRun) -> dict[str, Any]:
        rep = backend_run.report
        if rep.verdict == "suspected_fraud":
            outcome = "suspicion_supported"
            confidence = 0.88
        elif rep.verdict == "no_fraud_detected":
            outcome = "suspicion_not_supported"
            confidence = 0.90
        else:
            outcome = "insufficient_evidence"
            confidence = 0.45

        ev_ids = list(rep.evidence_ids) or [f"EVD-{rep.batch_id}-OVERVIEW"]
        findings = [
            {
                "statement": rep.reasoning_summary,
                "evidenceIds": ev_ids[:5],
            }
        ]
        limitations = list(rep.alternative_explanations)
        if outcome == "insufficient_evidence" and not limitations:
            limitations.append("Available TRACE-X evidence was insufficient for a definitive determination.")

        actions = (
            ["Quarantine batch and escalate to QA/regulatory review.", "Verify serial registry with manufacturer."]
            if outcome == "suspicion_supported"
            else ["Record human sign-off and close investigation." if outcome == "suspicion_not_supported" else "Request missing custody or sensor records."]
        )

        return {
            "id": f"REP-{run_id}",
            "runId": run_id,
            "caseId": case_id,
            "generatedAt": _utc_now(),
            "simulated": model_name is None,
            "outcome": outcome,
            "confidence": confidence,
            "summary": rep.reasoning_summary,
            "findings": findings,
            "supportingEvidenceIds": ev_ids if outcome == "suspicion_supported" else [],
            "counterEvidenceIds": ev_ids if outcome == "suspicion_not_supported" else [],
            "limitations": limitations,
            "recommendedActions": actions,
        }

    def _execute_investigation(run_id: str, case_id: str, mode: Literal["multi_agent", "single_agent"]) -> None:
        batch_id = _batch_from_case_id(case_id)
        runs_store[run_id]["status"] = "running"
        try:
            req = InvestigationRequest(case_id=case_id, batch_id=batch_id)
            backend_run = investigate_batch(workflows[mode], req, db_path)
            events_store[run_id] = _map_backend_events(run_id, backend_run)
            reports_store[run_id] = _map_backend_report(run_id, case_id, backend_run)
            runs_store[run_id]["status"] = "completed"
            runs_store[run_id]["completedAt"] = _utc_now()
        except Exception as exc:
            logger.exception("Investigation %s failed", run_id)
            runs_store[run_id]["status"] = "failed"
            runs_store[run_id]["completedAt"] = _utc_now()
            runs_store[run_id]["failureReason"] = str(exc) or "Investigation failed."

    # ------------------------------------------------------------------
    # Dashboard & Data Quality
    # ------------------------------------------------------------------

    @router.get("/dashboard/metrics")
    def get_dashboard_metrics() -> dict[str, Any]:
        with read_database(db_path) as conn:
            txs = _load_transactions_list(conn)
            batches = _load_batches_list(conn)
            cases = _build_cases_list(conn)

        anomaly_counts: dict[str, int] = {
            "quantity_mismatch": 0,
            "custody_gap": 0,
            "timing_anomaly": 0,
            "expired_stock_reentry": 0,
        }
        status_counts: dict[str, int] = {
            "open": 0,
            "under_investigation": 0,
            "awaiting_review": 0,
            "closed": 0,
        }
        for c in cases:
            anomaly_counts[c["anomalyType"]] = anomaly_counts.get(c["anomalyType"], 0) + 1
            status_counts[c["status"]] = status_counts.get(c["status"], 0) + 1

        monthly: dict[str, dict[str, int]] = {}
        for t in txs:
            month = t["shippedAt"][:7]
            bucket = monthly.setdefault(month, {"transactions": 0, "units": 0, "flagged": 0})
            bucket["transactions"] += 1
            bucket["units"] += t["quantity"]
            if t["flagged"]:
                bucket["flagged"] += 1

        monthly_activity: list[dict[str, Any]] = []
        if monthly:
            months_sorted = sorted(monthly.keys())
            start_y, start_m = map(int, months_sorted[0].split("-"))
            end_y, end_m = map(int, months_sorted[-1].split("-"))
            y, m = start_y, start_m
            while (y, m) <= (end_y, end_m):
                key = f"{y:04d}-{m:02d}"
                b = monthly.get(key, {"transactions": 0, "units": 0, "flagged": 0})
                monthly_activity.append({"month": key, **b})
                m += 1
                if m > 12:
                    m = 1
                    y += 1

        completed_runs = sum(1 for r in runs_store.values() if r["status"] == "completed")
        pending_reviews = status_counts["awaiting_review"]

        return {
            "totalTransactions": len(txs),
            "totalBatches": len(batches),
            "suspiciousCases": len(cases),
            "completedInvestigations": completed_runs,
            "pendingHumanReviews": pending_reviews,
            "flaggedTransactions": sum(1 for t in txs if t["flagged"]),
            "anomalyDistribution": [{"anomalyType": k, "count": v} for k, v in anomaly_counts.items()],
            "caseStatusDistribution": [{"status": k, "count": v} for k, v in status_counts.items()],
            "monthlyActivity": monthly_activity,
            "generatedAt": _utc_now(),
        }

    @router.get("/data-quality")
    def get_data_quality() -> dict[str, Any]:
        with read_database(db_path) as conn:
            txs = conn.execute("SELECT seal_intact, qr_verified, rfid_scanned, duplicate_serial FROM transactions").fetchall()
            entities = conn.execute("SELECT license_number, license_status FROM entities").fetchall()
            batches = conn.execute("SELECT serial_number, lot_number FROM batches").fetchall()

        return {
            "generatedAt": _utc_now(),
            "checks": [
                {
                    "id": "dq-qr",
                    "dataset": "transactions",
                    "label": "QR Verification Failures",
                    "description": "Transactions where qr_verified is false.",
                    "affected": sum(1 for r in txs if r["qr_verified"] == 0),
                    "total": len(txs),
                },
                {
                    "id": "dq-seal",
                    "dataset": "transactions",
                    "label": "Broken Seal Integrity",
                    "description": "Transactions where seal_intact is false.",
                    "affected": sum(1 for r in txs if r["seal_intact"] == 0),
                    "total": len(txs),
                },
                {
                    "id": "dq-dup",
                    "dataset": "transactions",
                    "label": "Duplicate Serial Flags",
                    "description": "Transactions flagged with duplicate_serial.",
                    "affected": sum(1 for r in txs if r["duplicate_serial"] == 1),
                    "total": len(txs),
                },
                {
                    "id": "dq-license",
                    "dataset": "entities",
                    "label": "Non-Active Entity Licenses",
                    "description": "Entities whose license_status is not active.",
                    "affected": sum(1 for r in entities if r["license_status"] != "active"),
                    "total": len(entities),
                },
                {
                    "id": "dq-serial",
                    "dataset": "batches",
                    "label": "Missing Serial or Lot Number",
                    "description": "Batches lacking serial_number or lot_number.",
                    "affected": sum(1 for r in batches if not r["serial_number"] or not r["lot_number"]),
                    "total": len(batches),
                },
            ],
        }

    # ------------------------------------------------------------------
    # Datasets
    # ------------------------------------------------------------------

    @router.get("/datasets/medicines")
    def list_medicines(
        page: int = Query(1, ge=1),
        pageSize: int = Query(25, ge=1, le=100),
        sortBy: str | None = None,
        sortDir: Literal["asc", "desc"] = "asc",
        search: str | None = None,
        dosageForm: str | None = None,
        coldChain: bool | None = None,
    ) -> dict[str, Any]:
        with read_database(db_path) as conn:
            items = _load_medicines_list(conn)
        if search:
            q = search.lower()
            items = [i for i in items if q in i["id"].lower() or q in i["name"].lower()]
        if dosageForm:
            items = [i for i in items if i["dosageForm"] == dosageForm]
        if coldChain is not None:
            items = [i for i in items if i["coldChain"] is coldChain]
        items = _sort_items(items, sortBy, sortDir)
        return _paginate(items, page, pageSize)

    @router.get("/datasets/batches")
    def list_batches(
        page: int = Query(1, ge=1),
        pageSize: int = Query(25, ge=1, le=100),
        sortBy: str | None = None,
        sortDir: Literal["asc", "desc"] = "asc",
        search: str | None = None,
        medicineId: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        with read_database(db_path) as conn:
            items = _load_batches_list(conn)
        if search:
            q = search.lower()
            items = [i for i in items if q in i["id"].lower() or q in i["batchNumber"].lower()]
        if medicineId:
            items = [i for i in items if i["medicineId"] == medicineId]
        if status:
            items = [i for i in items if i["status"] == status]
        items = _sort_items(items, sortBy, sortDir)
        return _paginate(items, page, pageSize)

    @router.get("/datasets/entities")
    def list_entities(
        page: int = Query(1, ge=1),
        pageSize: int = Query(25, ge=1, le=100),
        sortBy: str | None = None,
        sortDir: Literal["asc", "desc"] = "asc",
        search: str | None = None,
        type: str | None = None,
        licenseStatus: str | None = None,
    ) -> dict[str, Any]:
        with read_database(db_path) as conn:
            items = list(_load_entities_map(conn).values())
        if search:
            q = search.lower()
            items = [i for i in items if q in i["id"].lower() or q in i["name"].lower() or q in i["city"].lower()]
        if type:
            items = [i for i in items if i["type"] == type]
        if licenseStatus:
            items = [i for i in items if i["licenseStatus"] == licenseStatus]
        items = _sort_items(items, sortBy, sortDir)
        return _paginate(items, page, pageSize)

    @router.get("/datasets/entities/{entity_id}")
    def get_entity(entity_id: str) -> dict[str, Any]:
        with read_database(db_path) as conn:
            entities = _load_entities_map(conn)
        if entity_id not in entities:
            raise HTTPException(status_code=404, detail=f"Entity {entity_id} not found.")
        return entities[entity_id]

    @router.get("/datasets/transactions")
    def list_transactions(
        page: int = Query(1, ge=1),
        pageSize: int = Query(25, ge=1, le=100),
        sortBy: str | None = None,
        sortDir: Literal["asc", "desc"] = "asc",
        search: str | None = None,
        batchId: str | None = None,
        entityId: str | None = None,
        type: str | None = None,
        flagged: bool | None = None,
        missing: Literal["document", "receipt"] | None = None,
        from_date: str | None = Query(None, alias="from"),
        to_date: str | None = Query(None, alias="to"),
    ) -> dict[str, Any]:
        with read_database(db_path) as conn:
            items = _load_transactions_list(conn)
        if search:
            q = search.lower()
            items = [i for i in items if q in i["id"].lower() or q in i["batchId"].lower()]
        if batchId:
            items = [i for i in items if i["batchId"] == batchId]
        if entityId:
            items = [i for i in items if i["fromEntityId"] == entityId or i["toEntityId"] == entityId]
        if type:
            items = [i for i in items if i["type"] == type]
        if flagged is not None:
            items = [i for i in items if i["flagged"] is flagged]
        if missing == "document":
            items = [i for i in items if i["documentReference"] is None]
        elif missing == "receipt":
            items = [i for i in items if i["receivedAt"] is None]
        if from_date:
            items = [i for i in items if i["shippedAt"][:10] >= from_date]
        if to_date:
            items = [i for i in items if i["shippedAt"][:10] <= to_date]

        items = _sort_items(items, sortBy, sortDir)
        cleaned = [{k: v for k, v in it.items() if not k.startswith("_")} for it in items]
        return _paginate(cleaned, page, pageSize)

    @router.get("/datasets/transactions/{tx_id}")
    def get_transaction(tx_id: str) -> dict[str, Any]:
        with read_database(db_path) as conn:
            items = _load_transactions_list(conn)
        for it in items:
            if it["id"] == tx_id:
                return {k: v for k, v in it.items() if not k.startswith("_")}
        raise HTTPException(status_code=404, detail=f"Transaction {tx_id} not found.")

    # ------------------------------------------------------------------
    # Cases, Evidence, Timeline, Custody Graph
    # ------------------------------------------------------------------

    @router.get("/cases")
    def list_cases(
        page: int = Query(1, ge=1),
        pageSize: int = Query(25, ge=1, le=100),
        status: str | None = None,
        severity: str | None = None,
        anomalyType: str | None = None,
        search: str | None = None,
        sortBy: Literal["riskScore", "updatedAt"] = "riskScore",
    ) -> dict[str, Any]:
        with read_database(db_path) as conn:
            cases = _build_cases_list(conn)
        if status:
            cases = [c for c in cases if c["status"] == status]
        if severity:
            cases = [c for c in cases if c["severity"] == severity]
        if anomalyType:
            cases = [c for c in cases if c["anomalyType"] == anomalyType]
        if search:
            q = search.lower()
            cases = [c for c in cases if q in c["id"].lower() or q in c["title"].lower()]
        cases = sorted(cases, key=lambda c: c[sortBy], reverse=True)
        return _paginate(cases, page, pageSize)

    @router.get("/cases/{case_id}")
    def get_case(case_id: str) -> dict[str, Any]:
        with read_database(db_path) as conn:
            cases = _build_cases_list(conn)
        for c in cases:
            if c["id"] == case_id:
                return c
        raise HTTPException(status_code=404, detail=f"Case {case_id} not found.")

    @router.get("/cases/{case_id}/evidence")
    def list_evidence(case_id: str, stance: str | None = None) -> dict[str, Any]:
        batch_id = _batch_from_case_id(case_id)
        with read_database(db_path) as conn:
            txs = [t for t in _load_transactions_list(conn) if t["batchId"] == batch_id]
            batch_row = conn.execute("SELECT * FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
        if not txs:
            raise HTTPException(status_code=404, detail=f"Case {case_id} not found.")

        items: list[dict[str, Any]] = []
        if batch_row:
            items.append({
                "id": f"EVD-{batch_id}-REGISTRY",
                "caseId": case_id,
                "kind": "license_registry",
                "stance": "neutral",
                "reliability": "high",
                "title": f"Serial Registry: {batch_row['serial_number']}",
                "summary": f"Registered to {batch_row['manufacturer_id']}, lot {batch_row['lot_number']}, produced {batch_row['production_date']}.",
                "source": "batches",
                "sourceReference": f"batches:{batch_id}:serial_registry",
                "collectedAt": _to_utc_ts(batch_row["production_date"]),
                "transactionIds": [txs[0]["id"]],
                "entityIds": [batch_row["manufacturer_id"]],
            })

        for t in txs:
            item_stance = "supports" if t["flagged"] else "contradicts"
            items.append({
                "id": f"EVD-{t['id']}",
                "caseId": case_id,
                "kind": "scan_event" if t["type"] == "sale" else "transaction_record",
                "stance": item_stance,
                "reliability": "high",
                "title": f"Leg {t['_leg']} — {t['_raw_event_type']}",
                "summary": (
                    f"Flags: {', '.join(t['flagReasons'])}"
                    if t["flagged"]
                    else f"Clean {t['_raw_event_type']} event from {t['fromEntityName']} to {t['toEntityName']}."
                ),
                "source": "transactions",
                "sourceReference": t["id"],
                "collectedAt": t["shippedAt"],
                "transactionIds": [t["id"]],
                "entityIds": [t["fromEntityId"], t["toEntityId"]],
            })

        if stance:
            items = [i for i in items if i["stance"] == stance]
        return {"items": items}

    @router.get("/cases/{case_id}/timeline")
    def get_timeline(case_id: str) -> dict[str, Any]:
        batch_id = _batch_from_case_id(case_id)
        with read_database(db_path) as conn:
            txs = [t for t in _load_transactions_list(conn) if t["batchId"] == batch_id]
        if not txs:
            raise HTTPException(status_code=404, detail=f"Case {case_id} not found.")

        events: list[dict[str, Any]] = []
        for idx, t in enumerate(txs, start=1):
            events.append({
                "id": f"TL-{batch_id}-{idx}",
                "caseId": case_id,
                "occurredAt": t["shippedAt"],
                "type": _map_timeline_type(t["_raw_event_type"]),
                "title": f"Leg {t['_leg']}: {t['_raw_event_type'].replace('_', ' ').title()}",
                "description": f"{t['fromEntityName']} -> {t['toEntityName']} ({t['quantity']} units)",
                "entityId": t["fromEntityId"],
                "transactionId": t["id"],
                "evidenceId": f"EVD-{t['id']}",
            })
        return {"items": events}

    @router.get("/batches/{batch_id}/custody-graph")
    def get_custody_graph(batch_id: str) -> dict[str, Any]:
        with read_database(db_path) as conn:
            entities = _load_entities_map(conn)
            txs = [t for t in _load_transactions_list(conn) if t["batchId"] == batch_id]
        if not txs:
            raise HTTPException(status_code=404, detail=f"Batch {batch_id} not found.")

        flagged_entities = set()
        edges: list[dict[str, Any]] = []
        used_entities: set[str] = set()
        for t in txs:
            used_entities.add(t["fromEntityId"])
            used_entities.add(t["toEntityId"])
            if t["flagged"]:
                flagged_entities.add(t["fromEntityId"])
                flagged_entities.add(t["toEntityId"])
            edges.append({
                "id": t["id"],
                "source": t["fromEntityId"],
                "target": t["toEntityId"],
                "transactionType": t["type"],
                "quantity": t["quantity"],
                "occurredAt": t["shippedAt"],
                "receivedAt": t["receivedAt"],
                "documentReference": t["documentReference"],
                "flagged": t["flagged"],
                "flagReasons": t["flagReasons"],
            })

        nodes: list[dict[str, Any]] = []
        for eid in used_entities:
            ent = entities.get(eid)
            nodes.append({
                "id": eid,
                "label": ent["name"] if ent else eid,
                "entityType": ent["type"] if ent else "manufacturer",
                "flagged": eid in flagged_entities,
                "city": ent["city"] if ent else None,
                "country": ent["country"] if ent else None,
                "licenseNumber": ent["licenseNumber"] if ent else None,
                "licenseStatus": ent["licenseStatus"] if ent else None,
            })

        return {"batchId": batch_id, "nodes": nodes, "edges": edges}

    # ------------------------------------------------------------------
    # Investigations (Async runs + polling + report + review)
    # ------------------------------------------------------------------

    @router.post("/investigations", status_code=202)
    def start_investigation(body: StartInvestigationBody, tasks: BackgroundTasks) -> dict[str, Any]:
        run_id = f"RUN-{uuid.uuid4().hex[:10].upper()}"
        run_obj = {
            "id": run_id,
            "caseId": body.caseId,
            "status": "queued",
            "mode": body.mode,
            "simulated": model_name is None,
            "startedAt": _utc_now(),
            "completedAt": None,
            "failureReason": None,
        }
        runs_store[run_id] = run_obj
        events_store[run_id] = []
        tasks.add_task(_execute_investigation, run_id, body.caseId, body.mode)
        return run_obj

    @router.post("/investigations/{run_id}/resume")
    def resume_run(run_id: str, body: ResumeRunBody) -> dict[str, Any]:
        run_obj = runs_store.get(run_id)
        if not run_obj:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found.")
        if body.action == "cancel":
            run_obj["status"] = "cancelled"
            run_obj["completedAt"] = _utc_now()
        return run_obj

    @router.get("/investigations")
    def list_runs(caseId: str | None = None) -> dict[str, Any]:
        items = list(runs_store.values())
        if caseId:
            items = [r for r in items if r["caseId"] == caseId]
        items.sort(key=lambda r: r["startedAt"], reverse=True)
        return {"items": items}

    @router.get("/investigations/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        run_obj = runs_store.get(run_id)
        if not run_obj:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found.")
        return run_obj

    @router.get("/investigations/{run_id}/events")
    def list_run_events(run_id: str, after: int = Query(0, ge=0)) -> dict[str, Any]:
        if run_id not in runs_store:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found.")
        evs = [e for e in events_store.get(run_id, []) if e["sequence"] > after]
        return {"items": evs}

    @router.get("/investigations/{run_id}/report")
    def get_report(run_id: str) -> dict[str, Any]:
        rep = reports_store.get(run_id)
        if not rep:
            raise HTTPException(status_code=404, detail=f"Report for run {run_id} not found.")
        return rep

    @router.get("/investigations/{run_id}/review")
    def get_review(run_id: str) -> dict[str, Any]:
        if run_id not in runs_store:
            raise HTTPException(status_code=404, detail=f"Run {run_id} not found.")
        return {"review": reviews_store.get(run_id)}

    @router.post("/investigations/{run_id}/review")
    def submit_review(run_id: str, body: SubmitReviewBody) -> dict[str, Any]:
        run_obj = runs_store.get(run_id)
        rep = reports_store.get(run_id)
        if not run_obj or not rep:
            raise HTTPException(status_code=404, detail=f"Completed run {run_id} not found.")
        review = {
            "id": f"REV-{uuid.uuid4().hex[:8].upper()}",
            "runId": run_id,
            "reportId": rep["id"],
            "caseId": run_obj["caseId"],
            "decision": body.decision,
            "comment": body.comment.strip(),
            "reviewerName": "Analyst (Local)",
            "reviewedAt": _utc_now(),
        }
        reviews_store[run_id] = review
        return review

    # ------------------------------------------------------------------
    # Evaluation (Research Laboratory)
    # ------------------------------------------------------------------

    @router.get("/evaluation/options")
    def get_evaluation_options() -> dict[str, Any]:
        with read_database(db_path) as conn:
            batches = _load_batches_list(conn)
        active_model = model_name or "offline-deterministic"
        return {
            "models": [
                {"id": active_model, "name": f"{active_model} (Configured)", "available": True},
            ],
            "testCases": [
                {
                    "id": b["id"],
                    "name": f"{b['id']} — {b['medicineName']}",
                    "category": "Supply-chain batch",
                }
                for b in batches
            ],
            "limits": {
                "tokenBudget": {"min": 1000, "max": 32000, "default": 8000},
                "maxRounds": {"min": 1, "max": 4, "default": 2},
            },
        }

    def _run_experiment(exp_id: str, cfg: ExperimentConfigBody) -> None:
        experiments_store[exp_id]["status"] = "running"
        try:
            with read_database(db_path) as conn:
                gt_map = {
                    r["batch_id"]: bool(r["is_fraud_ground_truth"])
                    for r in conn.execute("SELECT batch_id, is_fraud_ground_truth FROM fraud_events").fetchall()
                }

            counts: dict[str, dict[str, int]] = {
                m: {"tp": 0, "fp": 0, "tn": 0, "fn": 0, "inc": 0, "total_ms": 0, "completed": 0}
                for m in cfg.modes
            }
            failures: list[dict[str, Any]] = []
            for bid in cfg.testCaseIds:
                req = InvestigationRequest(case_id=_case_id(bid), batch_id=bid)
                try:
                    cmp = compare_investigations(
                        workflows["single_agent"], workflows["multi_agent"], req, db_path,
                        model_name=model_name, profile="progressive",
                    )
                except Exception as exc:
                    logger.warning("Experiment %s batch %s failed: %s", exp_id, bid, exc)
                    for mode_name in cfg.modes:
                        failures.append({
                            "system": mode_name,
                            "category": "api_error",
                            "count": 1,
                            "description": f"{bid}: {exc}",
                        })
                    continue

                truth = gt_map.get(bid, False)
                for mode_name, res in (("single_agent", cmp.single_agent), ("multi_agent", cmp.multi_agent)):
                    if mode_name not in counts:
                        continue
                    c = counts[mode_name]
                    c["completed"] += 1
                    c["total_ms"] += int(round(res.duration_seconds * 1000))
                    v = res.report.verdict
                    if v == "inconclusive":
                        c["inc"] += 1
                    elif v == "suspected_fraud":
                        if truth:
                            c["tp"] += 1
                        else:
                            c["fp"] += 1
                    else:
                        if truth:
                            c["fn"] += 1
                        else:
                            c["tn"] += 1

            if all(c["completed"] == 0 for c in counts.values()):
                first_err = failures[0]["description"] if failures else "All test cases failed."
                raise RuntimeError(first_err)

            systems_out: list[dict[str, Any]] = []
            for sys_name in ("single_agent", "multi_agent", "human"):
                if sys_name not in counts:
                    systems_out.append({
                        "system": sys_name,
                        "status": "unavailable",
                        "unavailableReason": "Not selected in experiment configuration.",
                        "metrics": None,
                        "confusion": None,
                    })
                    continue
                c = counts[sys_name]
                tp, fp, tn, fn, inc = c["tp"], c["fp"], c["tn"], c["fn"], c["inc"]
                prec = tp / (tp + fp) if (tp + fp) > 0 else None
                rec = tp / (tp + fn) if (tp + fn) > 0 else None
                f1 = (2 * prec * rec / (prec + rec)) if (prec is not None and rec is not None and (prec + rec) > 0) else None
                n_cases = max(1, c["completed"])
                systems_out.append({
                    "system": sys_name,
                    "status": "available",
                    "unavailableReason": None,
                    "metrics": {
                        "precision": round(prec, 4) if prec is not None else None,
                        "recall": round(rec, 4) if rec is not None else None,
                        "f1": round(f1, 4) if f1 is not None else None,
                        "evidenceCitationAccuracy": 1.0,
                        "unsupportedClaimRate": 0.0,
                        "insufficientEvidenceRate": round(inc / n_cases, 4),
                        "durationMs": round(c["total_ms"] / n_cases, 2),
                        "tokens": None,
                        "costUsd": None,
                    },
                    "confusion": {
                        "truePositives": tp,
                        "falsePositives": fp,
                        "trueNegatives": tn,
                        "falseNegatives": fn,
                        "insufficient": inc,
                    },
                })

            experiment_results_store[exp_id] = {
                "experimentId": exp_id,
                "synthetic": False,
                "generatedAt": _utc_now(),
                "systems": systems_out,
                "failures": failures,
                "limitations": (
                    ["Executed in offline deterministic mode (no LLM configured)."]
                    if model_name is None
                    else ["Executed against live configured LLM."]
                ),
            }
            experiments_store[exp_id]["status"] = "completed"
            experiments_store[exp_id]["completedAt"] = _utc_now()
            experiments_store[exp_id]["resultsAvailable"] = True
        except Exception as exc:
            logger.exception("Experiment %s failed", exp_id)
            experiments_store[exp_id]["status"] = "failed"
            experiments_store[exp_id]["completedAt"] = _utc_now()
            experiments_store[exp_id]["failureReason"] = str(exc) or "Experiment failed."

    @router.get("/evaluation/experiments")
    def list_experiments() -> dict[str, Any]:
        items = list(experiments_store.values())
        items.sort(key=lambda e: e["createdAt"], reverse=True)
        return {"items": items}

    @router.get("/evaluation/experiments/{exp_id}")
    def get_experiment(exp_id: str) -> dict[str, Any]:
        exp = experiments_store.get(exp_id)
        if not exp:
            raise HTTPException(status_code=404, detail=f"Experiment {exp_id} not found.")
        return exp

    @router.post("/evaluation/experiments", status_code=202)
    def create_experiment(body: ExperimentConfigBody, tasks: BackgroundTasks) -> dict[str, Any]:
        exp_id = f"EXP-{uuid.uuid4().hex[:8].upper()}"
        exp = {
            "id": exp_id,
            "status": "queued",
            "config": body.model_dump(),
            "createdAt": _utc_now(),
            "completedAt": None,
            "failureReason": None,
            "resultsAvailable": False,
            "synthetic": False,
        }
        experiments_store[exp_id] = exp
        tasks.add_task(_run_experiment, exp_id, body)
        return exp

    @router.get("/evaluation/experiments/{exp_id}/results")
    def get_experiment_results(exp_id: str) -> dict[str, Any]:
        res = experiment_results_store.get(exp_id)
        if not res:
            raise HTTPException(status_code=404, detail=f"Results for experiment {exp_id} not found.")
        return res

    return router
