"""Run a PHANTOM batch investigation and print the JSON result."""

import argparse
import sqlite3
from pathlib import Path

from ..contracts import InvestigationRequest
from ..settings import Settings, resolve_cli_model
from .agents import model_agent, offline_agent
from .graph import build_workflow, investigate_batch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-id", required=True, help="Batch ID from the cleaned TRACE-X data.")
    parser.add_argument("--case-id", help="Case ID to use in the report and trace.")
    parser.add_argument("--db-path", type=Path, help="Path to the TRACE-X SQLite database.")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--offline", action="store_true", help="Run deterministic demo agents.")
    modes.add_argument("--model", help="Override the configured model for this run.")
    args = parser.parse_args()

    try:
        settings = Settings()
        model_name = resolve_cli_model(parser, settings, offline=args.offline, model=args.model)
        run_agent = offline_agent
        if model_name:
            run_agent = model_agent(model_name, api_key=settings.require_api_key(), provider=settings.llm_provider)
        request = InvestigationRequest(case_id=args.case_id or f"CASE-{args.batch_id}", batch_id=args.batch_id)
        result = investigate_batch(build_workflow(run_agent), request, args.db_path or settings.phantom_db_path)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")

    print(result.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
