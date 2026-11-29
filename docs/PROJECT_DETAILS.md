# PHANTOM — Project Details

## Problem

Pharmaceutical supply chains are vulnerable to diversion, counterfeiting, and identity abuse. Investigators need an evidence-grounded system that can clear legitimate batches, flag supported fraud, and escalate uncertain cases instead of forcing a binary guess.

## Solution

PHANTOM is an evidence-driven investigation stack over synthetic TRACE-X supply-chain data:

- Shared evidence layer (SQLite views with citation IDs)
- Shared decision policy for single-agent and multi-agent engines
- Multi-agent collaboration with Investigator, Challenger, and Adjudicator roles
- Offline deterministic mode for demos and tests; optional LLM mode via `.env`
- FastAPI service and React frontend for interactive review

## Repository layout

```text
Team_Acension_SLIIT/
├── README.md                 # quick start for organizers
├── .env.example              # model settings template (no secrets)
├── project-demo.mp4          # demo video (add at repo root when ready)
├── docs/
│   ├── Proposal.docx
│   ├── Workflow.md
│   └── PROJECT_DETAILS.md
└── project/
    ├── main.py               # organizer entry point
    ├── requirements.txt
    ├── sample_data/          # tiny bundled TRACE-X subset
    ├── api.py
    ├── multi_agent/
    ├── single_agent/
    ├── infrastructure/
    ├── frontend/
    ├── preprocessing/
    └── tests/
```

## Tech stack

- Python 3.12+ / LangGraph / Pydantic / FastAPI
- SQLite evidence store built from cleaned Parquet tables
- React + Vite frontend (`project/frontend`)
- Preprocessing notebooks under `project/preprocessing`

## Evaluation

- Offline policy/engine tests: `python -m unittest discover -s project/tests`
- Split evaluation on full data: `python -m project.evaluate_cleaned --split validation --offline`
- Side-by-side engine compare: `python -m project.compare --batch-id BATCH_000000 --offline`

## Data notes

- Full TRACE-X cleaned tables are large and are not committed to Git.
- `project/sample_data/` contains a few batches for clone-and-run smoke tests.
- Team members with the full dataset keep it under `pharma-fraud-detection/processed/` locally.
