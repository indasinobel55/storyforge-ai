"""FastAPI app for the TAAFT agent site.

One process serves the UI, the job API, and — with ``JOB_DISPATCH=embedded``
(``python -m taaft_site``) — the agent itself, in a background thread that runs
continuously for as long as the site is up.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from taaft_site.embedded import AgentWorker, start_agent_worker
from taaft_site.worker import DATA_DIR, JobRunner

_STATIC = Path(__file__).parent / "static"
SITE_TOKEN = os.environ.get("SITE_TOKEN", "").strip()

runner = JobRunner()
_worker: AgentWorker | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _worker
    _worker = start_agent_worker(runner)
    try:
        yield
    finally:
        if _worker is not None:
            _worker.stop()
            _worker = None


app = FastAPI(title="TAAFT Agent Site", docs_url=None, redoc_url=None, lifespan=lifespan)


class JobRequest(BaseModel):
    prompt: str
    scene_count: int = 1


class ProgressRequest(BaseModel):
    scene: int
    status: str
    generation_id: str | None = None


class CompleteRequest(BaseModel):
    error: str | None = None


def _check_token(token: str | None) -> None:
    if SITE_TOKEN and token != SITE_TOKEN:
        raise HTTPException(status_code=401, detail="invalid or missing X-Site-Token")


def _agent_status() -> dict[str, Any]:
    if _worker is not None:
        return _worker.status()
    return {
        "mode": os.environ.get("JOB_DISPATCH", "github").strip().lower(),
        "alive": False,
        "state": "disabled" if os.environ.get("JOB_DISPATCH", "") else "not-embedded",
        "auth": None,
        "job_id": None,
        "scene": None,
        "scene_count": None,
        "last_error": None,
        "idle_seconds": None,
    }


@app.get("/api/health")
def health() -> dict:
    return {
        "status": "ok",
        "session_connected": runner.session_connected(),
        "jobs": len(runner.jobs),
        "active_job": runner._active,
        "agent": _agent_status(),
    }


@app.get("/api/agent")
def agent_status() -> dict:
    return _agent_status()


@app.get("/api/session")
def session_status() -> dict:
    auth = runner.auth()
    return {
        "connected": auth is not None,
        "mode": auth[0] if auth else None,
        "agent_state": _agent_status()["state"],
    }


@app.post("/api/session")
async def upload_session(file: UploadFile = File(...), x_site_token: str | None = Header(default=None)) -> dict:
    _check_token(x_site_token)
    try:
        size = runner.save_session(await file.read())
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"invalid storage_state: {exc}") from exc
    return {"connected": True, "bytes": size, "mode": "storage_state"}


@app.post("/api/jobs")
async def create_job(body: "JobRequest", x_site_token: str | None = Header(default=None)) -> dict:
    _check_token(x_site_token)
    prompt = (body.prompt or "").strip()
    if len(prompt) < 20:
        raise HTTPException(status_code=400, detail="prompt too short (min 20 chars)")
    # With JOB_DISPATCH=none this host only holds a queue: the runner that
    # claims the job owns the TAAFT login, so a local session is not required.
    if os.environ.get("JOB_DISPATCH", "github").strip().lower() != "none" and not runner.session_connected():
        raise HTTPException(status_code=409, detail="no TAAFT session; connect an account first")
    job = runner.create_job(prompt, body.scene_count)
    return runner.public_view(job)


@app.get("/api/jobs")
def list_jobs() -> dict:
    return {"jobs": [runner.public_view(j) for j in runner.jobs.values()]}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict:
    job = runner.jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="unknown job")
    return runner.public_view(job)


@app.post("/api/jobs/{job_id}/claim")
def claim_job(job_id: str, x_site_token: str | None = Header(default=None)) -> dict:
    _check_token(x_site_token)
    try:
        job = runner.claim_job(job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="unknown job") from None
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return runner.public_view(job)


@app.get("/api/jobs/{job_id}/files/{filename}")
def job_file(job_id: str, filename: str) -> FileResponse:
    job = runner.jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="unknown job")
    safe = Path(filename).name
    if not safe.endswith(".mp4"):
        raise HTTPException(status_code=400, detail="only scene mp4 files are served")
    path = DATA_DIR / "jobs" / job_id / safe
    if not path.exists():
        raise HTTPException(status_code=404, detail="file not found")
    return FileResponse(path, media_type="video/mp4", filename=safe)


@app.get("/api/session/file")
def session_file(x_site_token: str | None = Header(default=None)) -> FileResponse:
    _check_token(x_site_token)
    path = runner.session_path()
    if not path.exists():
        raise HTTPException(status_code=404, detail="no session stored")
    return FileResponse(path, media_type="application/json", filename="session.json")


@app.post("/api/jobs/{job_id}/progress")
async def job_progress(job_id: str, body: "ProgressRequest", x_site_token: str | None = Header(default=None)) -> dict:
    _check_token(x_site_token)
    updates: dict[str, Any] = {"status": body.status}
    if body.generation_id:
        updates["generation_id"] = body.generation_id
    try:
        runner.update_progress(job_id, body.scene, **updates)
    except KeyError:
        raise HTTPException(status_code=404, detail="unknown job") from None
    return {"ok": True}


@app.post("/api/jobs/{job_id}/files/{filename}")
async def job_upload(
    job_id: str, filename: str, file: UploadFile = File(...), x_site_token: str | None = Header(default=None)
) -> dict:
    _check_token(x_site_token)
    safe = Path(filename).name
    try:
        path = runner.store_file(job_id, safe, await file.read())
        runner.attach_file(job_id, safe)
    except KeyError:
        raise HTTPException(status_code=404, detail="unknown job") from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True, "bytes": path.stat().st_size}


@app.post("/api/jobs/{job_id}/complete")
async def job_complete(job_id: str, body: "CompleteRequest", x_site_token: str | None = Header(default=None)) -> dict:
    _check_token(x_site_token)
    try:
        runner.complete_job(job_id, body.error)
    except KeyError:
        raise HTTPException(status_code=404, detail="unknown job") from None
    return {"ok": True, "status": runner.jobs[job_id]["status"]}


@app.get("/")
def index() -> FileResponse:
    return FileResponse(_STATIC / "index.html", media_type="text/html")


@app.get("/favicon.ico")
def favicon() -> JSONResponse:
    return JSONResponse(content={})
