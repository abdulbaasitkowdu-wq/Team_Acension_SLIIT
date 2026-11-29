# Team_Acension_SLIIT — PHANTOM

Pharmaceutical supply-chain fraud investigation system (single-agent + multi-agent) over TRACE-X evidence.

## Quick start (organizers)

From the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r project/requirements.txt
.\.venv\Scripts\python.exe project/main.py
```

This runs one **offline** multi-agent investigation on the bundled sample database. No API key is required.

Optional API docs UI:

```powershell
.\.venv\Scripts\python.exe project/main.py --serve
```

Then open http://127.0.0.1:8000/docs

## Configure a model (optional)

```powershell
copy .env.example .env
```

Edit `.env` with your provider keys. Offline mode still works without keys.

## Demo video

Place the recorded walkthrough at:

```text
project-demo.mp4
```

(If this file is missing from the clone, ask the team for the submission demo video.)

## Documentation

- [Workflow](docs/Workflow.md)
- [Project details](docs/PROJECT_DETAILS.md)
- [Proposal](docs/Proposal.docx)
- [Engineer README](project/README.md)

## What’s in the sample

`project/sample_data/phantom_sample.sqlite3` includes a handful of batches (fraud and non-fraud) so reviewers can clone and run without the full TRACE-X release.
