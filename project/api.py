"""HTTP entry point for PHANTOM investigations."""

import logging
import sqlite3
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import SecretStr

from .compare import compare_investigations
from .contracts import ComparisonReport, InvestigationRequest, InvestigationRun
from .infrastructure.database import DEFAULT_DB_PATH, read_database
from .infrastructure.evidence import BatchNotFoundError
from .multi_agent.agents import model_agent, offline_agent
from .multi_agent.graph import build_workflow, investigate_batch
from .settings import ModelProvider, Settings
from .v1_api import create_v1_router


logger = logging.getLogger(__name__)


def create_app(
    db_path: Path = DEFAULT_DB_PATH, *, model_name: str | None = None,
    api_key: SecretStr | None = None, provider: ModelProvider = "openai",
) -> FastAPI:
    run_agent = offline_agent
    if model_name:
        try:
            api_key = api_key or Settings(llm_provider=provider).require_api_key()
        except ValueError as error:
            raise RuntimeError(str(error)) from error
        run_agent = model_agent(model_name, api_key=api_key, provider=provider)
    workflows = {
        "single_agent": build_workflow(run_agent, single_agent=True),
        "multi_agent": build_workflow(run_agent),
    }
    app = FastAPI(title="PHANTOM API")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Accept", "Content-Type"],
    )
    investigation_errors = {
        404: {"description": "Batch not found"},
        503: {"description": "Evidence database unavailable"},
    }

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        details = [{"field": ".".join(map(str, e["loc"][1:])), "message": e["msg"]} for e in exc.errors()]
        return JSONResponse(
            status_code=422,
            content={"error": {"code": "VALIDATION_ERROR", "message": "The request is invalid.", "details": details}},
        )

    app.include_router(create_v1_router(db_path, workflows, model_name=model_name))

    @app.exception_handler(FileNotFoundError)
    @app.exception_handler(sqlite3.Error)
    async def database_unavailable(_request: Request, error: Exception) -> JSONResponse:
        logger.error("TRACE-X database unavailable", exc_info=error)
        return JSONResponse(
            status_code=503,
            content={"detail": "The TRACE-X evidence database is unavailable."},
        )

    @app.get("/health", responses={503: {"description": "Evidence database unavailable"}})
    def health() -> dict[str, str]:
        with read_database(db_path) as database:
            database.execute("SELECT 1 FROM transactions LIMIT 1").fetchone()
        return {"status": "ok", "mode": "model" if model_name else "offline"}

    @app.post("/investigations", responses=investigation_errors)
    def run_investigation(
        request: InvestigationRequest, engine: Literal["single_agent", "multi_agent"] = "multi_agent",
    ) -> InvestigationRun:
        """Run one investigation and return its report, evidence, and activity trace."""
        try:
            return investigate_batch(workflows[engine], request, db_path)
        except BatchNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @app.post("/investigations/compare", responses=investigation_errors)
    def compare(request: InvestigationRequest) -> ComparisonReport:
        """Run both workflows on the same batch, with the same original evidence."""
        try:
            return compare_investigations(
                workflows["single_agent"], workflows["multi_agent"], request, db_path, model_name=model_name,
            )
        except BatchNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    return app


settings = Settings()
app = create_app(
    settings.phantom_db_path, model_name=settings.model_name,
    api_key=settings.api_key, provider=settings.llm_provider,
)
