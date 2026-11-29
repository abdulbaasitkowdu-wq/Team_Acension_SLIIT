# PHANTOM Workflow

## What PHANTOM does

PHANTOM investigates pharmaceutical supply-chain batches using TRACE-X evidence. It returns one of:

- `cleared` — required inspections pass and no supported fraud basis is present
- `suspected_fraud` — a permitted fraud basis is supported by cited evidence
- `inconclusive` — evidence is incomplete, contradictory, or needs human review

## Engines

1. **Single-agent** — one investigator role assesses, retrieves evidence, and decides.
2. **Multi-agent** — Investigator → Challenger → Adjudicator with structured handoffs.

Both engines share the same evidence views and decision policy so comparisons are fair.

## Multi-agent graph

```text
open_case → investigate → challenge → adjudicate → validate → finish
```

If unresolved requests could change the outcome, the graph allows a bounded follow-up (max 2 rounds), then finishes.

## Evidence flow

1. Load batch overview (batch, medicine, manufacturer, timeline, RFID scans).
2. Agents may request additional allowlisted views (sensors, serial registry, identity/integrity/verification flags).
3. Citations are validated against returned evidence IDs.
4. The shared decision policy produces the final verdict.

## Organizer smoke path

```powershell
pip install -r project/requirements.txt
python project/main.py
```

This runs an offline multi-agent investigation on the bundled sample database (no API key).

## API path

```powershell
python project/main.py --serve
```

Open `http://127.0.0.1:8000/docs`.

## Full-data path (team machines)

1. Place cleaned TRACE-X Parquet tables under `pharma-fraud-detection/processed/cleaned/`.
2. Build SQLite: `python -m project.infrastructure.import_data --replace`
3. Run: `python -m project.multi_agent --batch-id BATCH_000000 --offline`
