# PHANTOM — Pharmaceutical Supply-Chain Fraud Investigation System

> **Team_Acension_SLIIT** · Single-Agent & Multi-Agent Fraud Investigation over **TRACE-X** Supply-Chain Evidence

PHANTOM investigates pharmaceutical batch lifecycles for counterfeiting, tampering, cold-chain breaches, and diversion. It pairs a **LangGraph investigation backend** (supporting both **Single-Agent** and **Multi-Agent** workflows) with a **FastAPI `/api/v1` service** and an interactive **React Investigation Dashboard**.

---

## Architecture at a Glance

```text
  TRACE-X SQLite DB ──▶ FastAPI (/api/v1) ──▶ React UI (Overview, Cases, Graph, Research Lab)
                             │
                             ├── Single-Agent:  One assessment role (hypothesis + verdict)
                             └── Multi-Agent:   Investigator ──▶ Challenger ──▶ Adjudicator
                                                (with bounded follow-up & evidence requests)
```

| Capability | Details |
| --- | --- |
| **Investigation Engines** | Fair benchmark paths over identical evidence (`single_agent` vs. `multi_agent`) |
| **Execution Modes** | Deterministic **Offline** mode (no API key needed) or **Live LLM** mode (OpenAI / Gemini) |
| **Evidence Views** | Overview, `sensor_readings`, `serial_registry`, `identity_flags`, `integrity_flags`, `verification_flags` |
| **Frontend UI** | Overview metrics, Data Explorer, Investigation Center (Custody Graph + Timeline + Agent Trace), Research Laboratory |

---

## Quick Start

### 1. Set up the Python environment
From the repository root (`Team_Acension_SLIIT`):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r project/requirements.txt
```

### 2. Run an Offline CLI Investigation (No API Key Required)
```powershell
.\.venv\Scripts\python.exe project/main.py
```
This runs a deterministic multi-agent investigation on `BATCH_000000` using the bundled sample database.

### 3. Run the Full Stack (FastAPI Backend + React Frontend)

**Terminal 1 — Start the FastAPI Backend:**
```powershell
$env:PHANTOM_DB_PATH="project/sample_data/phantom_extended.sqlite3"
.\.venv\Scripts\python.exe -B -m uvicorn project.api:app --reload
```
- API Docs (Swagger UI): `http://127.0.0.1:8000/docs`
- Health Check: `http://127.0.0.1:8000/health`

**Terminal 2 — Start the React Frontend (Requires Node.js 22.22+):**
```powershell
cd project\frontend
npm install
npm run dev
```
- Open **`http://localhost:5173`** in your browser.
- Ensure `project/frontend/.env.local` contains:
  ```dotenv
  VITE_API_BASE_URL=http://localhost:8000/api/v1
  VITE_ENABLE_MOCKS=false
  ```
  *(To run the frontend standalone with fictional browser mock data instead, use `npm run dev:mock`.)*

---

## Configure an LLM (Optional)

By default, PHANTOM runs in deterministic **offline** mode. To enable live LLM reasoning:

```powershell
copy .env.example .env
```

Edit `.env` with your provider credentials:

```dotenv
# Option A: Google Gemini
LLM_PROVIDER=google
GOOGLE_MODEL=gemini-2.5-flash
GOOGLE_API_KEY=your-gemini-api-key

# Option B: OpenAI
# LLM_PROVIDER=openai
# OPENAI_MODEL=gpt-4o-mini
# OPENAI_API_KEY=your-openai-api-key
```

Restart `uvicorn` after updating `.env` and verify `http://127.0.0.1:8000/health` reports `"mode": "model"`.

---

## Sample Databases

| Database | Batches | Purpose |
| --- | --- | --- |
| `project/sample_data/phantom_sample.sqlite3` | 8 | Original TRACE-X smoke-test subset (clean, counterfeit, unauthorized manufacturer) |
| `project/sample_data/phantom_extended.sqlite3` | 20 | Extended subset adding tampering, cold-chain excursions, and custody-gap cases |

To regenerate `phantom_extended.sqlite3`:
```powershell
.\.venv\Scripts\python.exe -B -m project.scripts.create_extended_sample
```

---

## Comparing Single-Agent vs. Multi-Agent

- **Compare one batch (CLI):**
  ```powershell
  .\.venv\Scripts\python.exe -B -m project.compare --batch-id BATCH_000003 --db-path project/sample_data/phantom_extended.sqlite3 --profile progressive --offline
  ```
  *(Omit `--offline` to compare using your configured `.env` LLM.)*
- **Compare in the UI:** Open **Research Laboratory** at `http://localhost:5173`, select test cases and modes, and run an experiment.
- **Read the comparison report:** See [Comparison Report](project-demo/comparison.md).

---

## Repository Structure

```text
Team_Acension_SLIIT/
├── docs/                        # Workflow, project details, and proposal
├── project/
│   ├── api.py                   # FastAPI entrypoint & CORS configuration
│   ├── v1_api.py                # /api/v1 endpoints for the React frontend
│   ├── compare.py               # Single-Agent vs. Multi-Agent CLI comparison
│   ├── main.py                  # Quick-start CLI / --serve runner
│   ├── multi_agent/             # LangGraph workflows & agent definitions
│   ├── single_agent/            # Standalone single-agent package
│   ├── infrastructure/          # SQLite loader, data importer, evidence views
│   ├── sample_data/             # Bundled SQLite & Parquet sample datasets
│   ├── scripts/                 # Helper scripts (e.g. create_extended_sample.py)
│   ├── frontend/                # React + TypeScript + Vite UI
│   └── tests/                   # Unit & integration tests
└── project-demo/                # Demo comparison report & video instructions
```

---

## Testing & Documentation

Run the backend test suite:
```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s project/tests
```

### Further Reading
- [Workflow](docs/Workflow.md)
- [Project Details](docs/PROJECT_DETAILS.md)
- [Proposal](docs/Proposal.docx)
- [Engine & Benchmark README](project/README.md)
- [Frontend README](project/frontend/README.md)
- [Comparison Report](project-demo/comparison.md)
