# PHANTOM investigation engines and API

PHANTOM uses two fair benchmark paths over the same evidence and policy:

- `single_agent`: one assessment role performs the full investigation.
- `multi_agent`: Investigator -> Challenger -> Adjudicator, with explicit structured handoffs.

The multi-agent graph runs `open_case -> investigate -> challenge -> adjudicate -> validate -> finish` with bounded follow-up (max 2 rounds) when unresolved requests could materially change the result.

## Build the SQLite database

From the repository root in PowerShell, install the dependencies and import the cleaned TRACE-X tables.

```powershell
python -m venv project/.venv
& .\project\.venv\Scripts\python.exe -m pip install -r project/requirements.txt
& .\project\.venv\Scripts\python.exe -B -m project.infrastructure.import_data
```

The importer copies the five tables in `pharma-fraud-detection/processed/cleaned` to `pharma-fraud-detection/processed/phantom.sqlite3`. It verifies row counts and key relationships and adds indexes for the batch timeline and serial searches. Use `--replace` to refresh the database after regenerating the cleaned files. The importer also accepts `--data-dir` and `--db-path` for custom locations.

## Configure the shared model

Edit `.env` next to the repository's top-level README. If the file is missing, copy `.env.example` there first.

```dotenv
LLM_PROVIDER=openai
OPENAI_MODEL=your-model-id
OPENAI_API_KEY=your-api-key
```

For Gemini, create a key in Google AI Studio and use the Google provider settings in the same file. [Gemini API keys](https://aistudio.google.com/docs/api-key)

```dotenv
LLM_PROVIDER=google
GOOGLE_MODEL=gemini-3.8-flash
GOOGLE_API_KEY=your-gemini-api-key
```

The comparison, PHANTOM API, multi-agent CLI, and standalone single-agent app all read this file regardless of the working directory. Shell environment values take precedence. `PHANTOM_MODEL` remains supported as an alias for `OPENAI_MODEL`.

## Run a case

```powershell
& .\project\.venv\Scripts\python.exe -B -m project.multi_agent --batch-id BATCH_000000 --offline
```

The engine reads the default SQLite database. Pass `--db-path` to point it to another imported database. The command prints a JSON report, its underlying evidence, and the structured activity trace.

If SQLite cannot open the generated database, PHANTOM tries a read-only copy in the current process's temporary directory. When the source file denies read access, PHANTOM builds the temporary database from the cleaned Parquet tables. The temporary database is removed when the run ends.

`--offline` exercises the workflow with deterministic roles on the real cleaned data. Omit the flag to use the configured model. Pass `--model YOUR_MODEL_ID` to override the model for that run. Model mode sends each role's allowlisted case evidence to the provider.

## Compare one batch

```powershell
& .\project\.venv\Scripts\python.exe -B -m project.compare --batch-id BATCH_000045 --offline
```

The Markdown report shows the same fields side by side for both engines, followed by the cited records. Add `--format json` for each engine's activity trace and the complete evidence used by both. See the [example report](../project-demo/comparison.md).

By default (`--profile full_context`), comparison preloads all allowlisted views for both engines from one SQLite read snapshot. Use `--profile progressive` to start from overview-only and let each engine request additional views under the same permissions and limits. Omit `--offline` to use the same configured model for both workflows.

## Evaluate agents on train / validation / test

The investigation engines do not fit weights, but scoring still follows the frozen TRACE-X split assignments so development, tuning, and final reporting stay separate.

```powershell
# Full official splits (shared policy, full-context profile)
& .\project\.venv\Scripts\python.exe -B -m project.evaluate_cleaned --split all --profile full_context

# One split only
& .\project\.venv\Scripts\python.exe -B -m project.evaluate_cleaned --split validation --profile full_context
& .\project\.venv\Scripts\python.exe -B -m project.evaluate_cleaned --split test --profile full_context

# Optional stratified sample per split while iterating
& .\project\.venv\Scripts\python.exe -B -m project.evaluate_cleaned --split all --limit 1000 --seed 0

# LLM mode (uses ROLE_INSTRUCTIONS). Prefer a small --limit; full splits are expensive.
& .\project\.venv\Scripts\python.exe -B -m project.evaluate_cleaned --split train --model --limit 20 --seed 0 --profile full_context

# Fixed 50-case manifest for paired model benchmark setup (25 fraud / 25 non-fraud)
& .\project\.venv\Scripts\python.exe -B -m project.evaluate_cleaned --split validation --manifest-out project-demo/experiment_manifest.json --manifest-fraud 25 --manifest-nonfraud 25 --manifest-only
```


Protocol:

- **train** — inspect behaviour and develop rules or prompts; not for final claims
- **validation** — tune evidence views, decision gates, and prompts
- **test** — report once after the design is frozen; do not tune on this split

Batch membership comes from `pharma-fraud-detection/processed/split_assignments.parquet` (checksum-checked against `split_boundaries.json`). Boundary-crossing batches are excluded. Labels come from SQLite `fraud_events` and are used only for scoring.

## Evaluate the final processed Parquet test split

```powershell
& .\project\.venv\Scripts\python.exe -B -m project.evaluate_test
```

The evaluator runs both deterministic workflows locally using the final release folder. It groups the prepared transaction rows into batches and prints batch-level metrics as JSON. `--data-dir` accepts another final release folder.

- `test_engineered.parquet` supplies the lifecycle records, observations, and engineered history as agent evidence.
- `test_target.parquet` aligns by transaction key and supplies one reference label per batch for scoring.
- `test_X.parquet` is the encoded transaction feature matrix for a trained classifier. The evaluator checks its checksum, row count, and feature order against `manifest.json`.

The final Parquet release has no serial registration or identity-flag evidence. Under the current decision rule, that Parquet-only run sends these cases to review as inconclusive. Prefer `evaluate_cleaned --split test` for registry-backed agent metrics on the same test batches.

## Run the FastAPI service

From the repository root, start the service after installing `project/requirements.txt` and building the database.

```powershell
& .\project\.venv\Scripts\python.exe -B -m uvicorn project.api:app
```

Open [the API docs](http://127.0.0.1:8000/docs) to try requests. `GET /health` checks the database. `POST /investigations` accepts `case_id` and `batch_id` and returns the report, evidence, and activity trace once the workflow finishes. It defaults to the multi-agent workflow. Set `?engine=single_agent` for the single-agent workflow. `POST /investigations/compare` accepts the same body and returns both results with their shared evidence.

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/investigations -ContentType 'application/json' -Body '{"case_id":"CASE-001","batch_id":"BATCH_000000"}'
```

The service reads the shared model configuration at startup and runs offline when no model is configured. Set `PHANTOM_DB_PATH` if the imported database is in a different location.

## Evidence and integration

- The first view combines the batch, medicine, manufacturer, lifecycle timeline, and recorded RFID scans.
- Agents can request sensor readings (including `temperature`), a serial registry lookup, `identity_flags` (`duplicate_serial`), `integrity_flags` (`seal_intact`), or `verification_flags` (`qr_verified`). The registry lookup uses batch records with a production date on or before the case's last recorded event.
- Current shared suspected-fraud bases: registry conflict and `duplicate_serial_flag`.
- `seal_intact`, QR failure, and temperature excursions escalate to inconclusive review/human review in this policy; they are not standalone suspected-fraud proofs.
- Provenance caveat: `duplicate_serial` may include look-ahead in release fields.
- The database retains the cleaned source tables for evaluation. Agent-facing SQL excludes fraud labels and unaudited derived signals. QR is available only through `verification_flags`, not the default overview.
- Clearing a case requires complete chronological legs, a matching registry entry, inspected identity/integrity/verification/sensor views, and no supported fraud basis.
- Leakage-sensitive ablation: `python -B -m project.evaluate_cleaned --split validation --ablation-no-shortcuts` keeps sensors + registry only. Missing essential inspections does **not** clear a batch; the gate returns `inconclusive`.
- `project.contracts` provides shared request, report, evidence, and event models. The UI can consume `InvestigationRun.events` and resolve citations against `InvestigationRun.evidence`.

Run integration tests from the repository root.

```powershell
& .\project\.venv\Scripts\python.exe -B -m unittest discover -s project/tests
```
