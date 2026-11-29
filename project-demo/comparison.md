# PHANTOM: Single-Agent vs. Multi-Agent Comparison

This document compares PHANTOM's two investigation workflows—**Single-Agent** and **Multi-Agent**—on the bundled sample database (`project/sample_data/phantom_sample.sqlite3`), and outlines the architectural advantages of the multi-agent design.

---

## 1. Architectural Comparison

| Dimension | Single-Agent (`single_agent=True`) | Multi-Agent (`Investigator -> Challenger -> Adjudicator`) |
| --- | --- | --- |
| **Workflow** | Single assessment role performs the full investigation | `open_case -> investigate -> challenge -> adjudicate -> validate -> finish` (up to 2 follow-up rounds) |
| **Role Separation** | None — one agent proposes, tests, and decides | **Investigator** forms initial hypothesis; **Challenger** probes gaps and requests missing views; **Adjudicator** weighs evidence and issues final verdict |
| **Evidence Verification** | Relies on a single pass to request/inspect views | Dedicated Challenger role explicitly checks whether `serial_registry`, `identity_flags`, `integrity_flags`, `verification_flags`, and `sensor_readings` have been tested |
| **Auditability** | 2 reasoning steps in `full_context` offline mode | 6 reasoning steps in `full_context` offline mode (distinct `hypothesis_proposed`, `challenge_raised`, and `decision_proposed` events) |
| **Risk of Premature Closure** | Higher in LLM mode (single pass may stop early) | Lower in LLM mode (bounded follow-up rounds force unresolved concerns to be checked before `finish`) |

### Why Multi-Agent is Preferred for Pharmaceutical Fraud Investigation
1. **Adversarial Self-Checking:** The Challenger role is explicitly tasked with questioning the Investigator's hypothesis and requesting additional evidence views before a batch can be cleared or flagged.
2. **Policy-Aligned Gatekeeping:** Clearing a case requires complete chronological legs, a matching registry entry, and inspected identity/integrity/verification/sensor views. The multi-agent loop enforces these checks across independent roles rather than trusting a single prompt.
3. **Structured Audit Trail:** Every handoff emits typed `InvestigationEvent` records (`investigator`, `challenger`, `adjudicator`) linked to cited `evidence_ids`, making human review faster and more transparent.

---

## 2. Sample Database Comparison (8 Batches, Offline Mode)

All 8 batches in `project/sample_data/phantom_sample.sqlite3` were evaluated using `project.compare` in **Offline (deterministic)** mode under both `full_context` (all views preloaded) and `progressive` (overview-only start, views requested on demand) profiles:

| Batch ID | Ground Truth (`fraud_events`) | Single-Agent Verdict | Multi-Agent Verdict | Steps (`full_context`: Single / Multi) | Steps (`progressive`: Single / Multi) |
| --- | --- | --- | --- | --- | --- |
| `BATCH_000000` | None | `no_fraud_detected` | `no_fraud_detected` | 2 / 6 | 12 / 12 |
| `BATCH_000001` | None | `no_fraud_detected` | `no_fraud_detected` | 2 / 6 | 12 / 12 |
| `BATCH_000002` | None | `no_fraud_detected` | `no_fraud_detected` | 2 / 6 | 12 / 12 |
| `BATCH_000003` | `counterfeit` | `suspected_fraud` (`duplicate_serial`) | `suspected_fraud` (`duplicate_serial`) | 2 / 6 | 8 / 12 |
| `BATCH_000026` | `counterfeit` | `suspected_fraud` (`duplicate_serial`) | `suspected_fraud` (`duplicate_serial`) | 2 / 6 | 8 / 12 |
| `BATCH_000101` | `unauthorized_manufacturer` | `no_fraud_detected` | `no_fraud_detected` | 2 / 6 | 12 / 12 |
| `BATCH_000102` | None | `no_fraud_detected` | `no_fraud_detected` | 2 / 6 | 12 / 12 |
| `BATCH_000143` | None | `no_fraud_detected` | `no_fraud_detected` | 2 / 6 | 12 / 12 |

> [!NOTE]
> In `--offline` mode, both workflows use the same deterministic rule engine (`offline_agent`), so verdicts match across all 8 sample batches while differing in reasoning structure and step count. To measure accuracy/F1 differences between Single-Agent and Multi-Agent, run with a configured LLM (`.env`) on the full TRACE-X validation/test splits.

---

## 3. Case Study: `BATCH_000003` (Counterfeit / `duplicate_serial`)

Command run:
```powershell
.\.venv\Scripts\python.exe -B -m project.compare --batch-id BATCH_000003 --db-path project/sample_data/phantom_sample.sqlite3 --offline
```

Output summary:
- **Case ID:** `CASE-BATCH_000003`
- **Records Evaluated:** 164 records (overview + `sensor_readings`, `serial_registry`, `identity_flags`, `integrity_flags`, `verification_flags`)

| Result | Single agent | Multi-agent workflow |
| --- | --- | --- |
| Verdict | `suspected_fraud` | `suspected_fraud` |
| Fraud type | `duplicate_serial` | `duplicate_serial` |
| Human review required | Yes | Yes |
| Reasoning summary | Audited identity flags mark `duplicate_serial` on this batch. Review the original identity records. | Audited identity flags mark `duplicate_serial` on this batch. Review the original identity records. |
| Alternative explanations | Catalogue error, Stale identity flag | Catalogue error, Stale identity flag |
| Cited evidence IDs | 14 `identity_flags` records (legs 0–3) | 14 `identity_flags` records (legs 0–3) |
| Reasoning steps | 2 | 6 |
| Workflow time | 0.007 s | 0.006 s |

---

## 4. Reproducing with an LLM & Full Dataset

To generate full-scale quantitative metrics (precision, recall, F1) with an LLM:

1. Import the full cleaned TRACE-X dataset:
   ```powershell
   .\.venv\Scripts\python.exe -B -m project.infrastructure.import_data
   ```
2. Configure `OPENAI_API_KEY` or `GOOGLE_API_KEY` in `.env` (copied from `.env.example`).
3. Run the paired evaluation on the validation split:
   ```powershell
   .\.venv\Scripts\python.exe -B -m project.evaluate_cleaned --split validation --model --limit 50 --seed 0 --profile progressive
   ```
