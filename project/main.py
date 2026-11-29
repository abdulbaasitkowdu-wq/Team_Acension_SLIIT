"""Organizer entry point for PHANTOM.

Default smoke path (no API key required):

    python project/main.py

This runs one offline multi-agent investigation against the bundled sample
database and prints JSON. Use --serve to start the FastAPI docs UI.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SAMPLE_DB = Path(__file__).resolve().parent / "sample_data" / "phantom_sample.sqlite3"
DEFAULT_BATCH = "BATCH_000000"


def _default_db() -> Path:
    full = ROOT / "pharma-fraud-detection" / "processed" / "phantom.sqlite3"
    if full.is_file():
        return full
    return SAMPLE_DB


def _run_smoke(batch_id: str, db_path: Path) -> int:
    from project.contracts import InvestigationRequest
    from project.multi_agent.agents import offline_agent
    from project.multi_agent.graph import build_workflow, investigate_batch

    if not db_path.is_file():
        print(f"Database not found: {db_path}", file=sys.stderr)
        print("Expected project/sample_data/phantom_sample.sqlite3 in the repo.", file=sys.stderr)
        return 1

    request = InvestigationRequest(case_id=f"CASE-{batch_id}", batch_id=batch_id)
    try:
        result = investigate_batch(build_workflow(offline_agent), request, db_path)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"Investigation failed: {error}", file=sys.stderr)
        return 1

    print(result.model_dump_json(indent=2))
    return 0


def _serve(db_path: Path, host: str, port: int) -> int:
    import uvicorn

    from project.api import create_app

    os.environ.setdefault("PHANTOM_DB_PATH", str(db_path))
    app = create_app(db_path=db_path)
    print(f"PHANTOM API on http://{host}:{port}/docs  (db={db_path})")
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--batch-id",
        default=DEFAULT_BATCH,
        help=f"Batch to investigate (default: {DEFAULT_BATCH}).",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=None,
        help="SQLite path (default: full TRACE-X DB if present, else sample DB).",
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Start the FastAPI service instead of a one-shot investigation.",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)

    db_path = (args.db_path or _default_db()).resolve()
    if args.serve:
        return _serve(db_path, args.host, args.port)
    return _run_smoke(args.batch_id, db_path)


if __name__ == "__main__":
    raise SystemExit(main())
