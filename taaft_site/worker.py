"""Job registry and local state for the TAAFT site.

The registry is in-memory but journaled to disk (``DATA_DIR/jobs/<id>/job.json``)
so a continuously running site survives restarts: whatever was queued or half
rendered comes back as ``queued`` and is picked up again.

Execution paths (``JOB_DISPATCH``):

- ``embedded`` — the site runs the agent itself, in a background thread
  (``taaft_site/embedded.py``). This is how ``python -m taaft_site`` works.
- ``github`` — dispatch each job to GitHub Actions (default on the cloud host).
- ``none`` — leave jobs ``queued`` for an external runner
  (``taaft_site/runner_job.py`` with ``RUNNER_MODE=poll``).
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import requests

from agent.core.errors import AgentError

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROFILE_DIR = ROOT / ".taaft_chrome_profile"
SCENE_SECONDS = 8.0
MAX_SCENES = 8
DEFAULT_SCENES = 1


def _data_dir() -> Path:
    override = os.environ.get("DATA_DIR", "").strip()
    if override:
        return Path(override)
    if Path("/app").is_dir():  # container image (Dockerfile.taaft_site)
        return Path("/app/data")
    return ROOT / "data" / "taaft_site"


DATA_DIR = _data_dir()


def profile_dir() -> Path | None:
    """Persistent real-Chrome profile, when the operator has one on this machine."""
    override = os.environ.get("TAAFT_PROFILE_DIR", "").strip()
    if override:
        return Path(override)
    return DEFAULT_PROFILE_DIR if DEFAULT_PROFILE_DIR.exists() else None


def ffmpeg(args: list[str]) -> None:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        raise AgentError(f"ffmpeg failed: {proc.stderr[-400:]}")


def extract_last_frame(clip: Path, frame: Path) -> Path:
    ffmpeg(["-sseof", "-0.2", "-i", str(clip), "-frames:v", "1", "-q:v", "2", str(frame)])
    if not frame.exists():
        raise AgentError("could not extract continuation reference frame")
    return frame


def normalize_clip(raw: Path, final: Path) -> Path:
    ffmpeg(
        [
            "-i", str(raw),
            "-t", str(SCENE_SECONDS),
            "-vf", "scale=1280:720:flags=lanczos,fps=24,tpad=stop_mode=clone:stop_duration=2",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
            "-pix_fmt", "yuv420p", "-an",
            str(final),
        ]
    )
    if not final.exists() or final.stat().st_size == 0:
        raise AgentError("normalized clip is empty")
    return final


class JobRunner:
    """Job registry; who executes a job depends on ``JOB_DISPATCH``."""

    def __init__(self) -> None:
        self.jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._active: str | None = None
        self._load_jobs()

    # ----- session management -----

    def session_path(self) -> Path:
        return DATA_DIR / "session.json"

    def auth(self) -> tuple[str, Path] | None:
        """How the agent can reach TAAFT: ('profile'|'storage_state', path)."""
        preferred = os.environ.get("TAAFT_AUTH", "").strip().lower()
        profile = profile_dir()
        if preferred == "profile" and profile is not None:
            return ("profile", profile)
        if preferred == "session":
            path = self.session_path()
            return ("storage_state", path) if path.exists() else None
        if profile is not None:
            return ("profile", profile)
        path = self.session_path()
        return ("storage_state", path) if path.exists() else None

    def session_connected(self) -> bool:
        return self.auth() is not None

    def save_session(self, payload: bytes) -> int:
        parsed = json.loads(payload.decode("utf-8"))
        if not isinstance(parsed, dict) or not parsed.get("cookies"):
            raise ValueError("storage_state JSON must contain a 'cookies' array")
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.session_path().write_bytes(payload)
        return len(payload)

    # ----- persistence -----

    def _job_dir(self, job_id: str) -> Path:
        return DATA_DIR / "jobs" / job_id

    def save_job(self, job: dict[str, Any]) -> None:
        path = self._job_dir(job["job_id"]) / "job.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".json.tmp")
        temp.write_text(json.dumps(job, indent=2), encoding="utf-8")
        os.replace(temp, path)

    def _load_jobs(self) -> None:
        base = DATA_DIR / "jobs"
        if not base.is_dir():
            return
        for path in sorted(base.glob("*/job.json")):
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(job, dict) or not job.get("job_id") or "scenes" not in job:
                continue
            if job.get("status") not in ("completed", "failed"):
                # Interrupted by a restart: re-queue, keeping finished scenes.
                job["status"] = "queued"
                for entry in job["scenes"]:
                    if entry.get("status") != "done":
                        entry["status"] = "pending"
                        entry["generation_id"] = None
            self.jobs[job["job_id"]] = job

    # ----- GitHub dispatch -----

    def _github_config(self) -> tuple[str, str]:
        repo = os.environ.get("GITHUB_REPO", "").strip()
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        if not repo or not token:
            raise AgentError("server is missing GITHUB_REPO/GITHUB_TOKEN for dispatch")
        return repo, token

    def _site_config(self) -> tuple[str, str]:
        site_url = os.environ.get("SITE_PUBLIC_URL", "").strip().rstrip("/")
        token = os.environ.get("SITE_TOKEN", "").strip()
        if not site_url or not token:
            raise AgentError("server is missing SITE_PUBLIC_URL/SITE_TOKEN for dispatch")
        return site_url, token

    def dispatch_job(self, job: dict[str, Any]) -> None:
        repo, token = self._github_config()
        site_url, site_token = self._site_config()
        resp = requests.post(
            f"https://api.github.com/repos/{repo}/dispatches",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "taaft-agent-site",
            },
            json={
                "event_type": "taaft-job",
                "client_payload": {
                    "job_id": job["job_id"],
                    "prompt": job["prompt"],
                    "scene_count": job["scene_count"],
                    "site_url": site_url,
                    "site_token": site_token,
                },
            },
            timeout=60,
        )
        if resp.status_code not in (204, 200):
            raise AgentError(f"GitHub dispatch failed: HTTP {resp.status_code} {resp.text[:200]}")

    # ----- job management -----

    def public_view(self, job: dict[str, Any]) -> dict[str, Any]:
        return job  # plain dicts already JSON-safe

    def create_job(self, prompt: str, scene_count: int, origin: str = "manual") -> dict[str, Any]:
        scene_count = max(1, min(int(scene_count), MAX_SCENES))
        job_id = uuid.uuid4().hex[:12]
        job: dict[str, Any] = {
            "job_id": job_id,
            "prompt": prompt,
            "scene_count": scene_count,
            "origin": origin,
            "status": "queued",
            "error": None,
            "created_at": time.time(),
            "scenes": [
                {"scene": i, "status": "pending", "generation_id": None, "filename": None}
                for i in range(1, scene_count + 1)
            ],
        }
        with self._lock:
            self.jobs[job_id] = job
            self.save_job(job)
        if os.environ.get("JOB_DISPATCH", "github").strip().lower() == "github":
            self.dispatch_job(job)
            job["status"] = "dispatched"
            self._active = job_id
            self.save_job(job)
        # embedded / none: the job stays "queued" until a runner claims it
        return job

    def next_queued(self) -> dict[str, Any] | None:
        """Claim the oldest queued job for in-process execution."""
        with self._lock:
            queued = sorted(
                (job for job in self.jobs.values() if job["status"] == "queued"),
                key=lambda job: job["created_at"],
            )
            if not queued:
                return None
            job = queued[0]
            job["status"] = "running"
            self._active = job["job_id"]
            self.save_job(job)
            return job

    def claim_job(self, job_id: str) -> dict[str, Any]:
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        if job["status"] != "queued":
            raise ValueError(f"job {job_id} is {job['status']}, not queued")
        job["status"] = "dispatched"
        self._active = job_id
        self.save_job(job)
        return job

    # ----- runner callbacks -----

    def update_progress(self, job_id: str, scene: int, **updates: Any) -> None:
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        with self._lock:
            entry = job["scenes"][scene - 1]
            entry.update(updates)
            if job["status"] in ("queued", "dispatched"):
                job["status"] = "running"
            self.save_job(job)

    def set_filename(self, job_id: str, scene: int, filename: str) -> None:
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        entry = job["scenes"][scene - 1]
        entry["filename"] = Path(filename).name
        self._job_dir(job_id).mkdir(parents=True, exist_ok=True)
        self.save_job(job)

    def attach_file(self, job_id: str, filename: str) -> None:
        """Mark the scene that owns ``filename`` as done."""
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        safe = Path(filename).name
        with self._lock:
            for entry in job["scenes"]:
                if safe == f"scene_{entry['scene']:02d}.mp4":
                    entry["filename"] = safe
                    entry["status"] = "done"
            self.save_job(job)

    def store_file(self, job_id: str, filename: str, payload: bytes) -> Path:
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        safe = Path(filename).name
        if not safe.endswith(".mp4"):
            raise ValueError("only mp4 files are accepted")
        path = self._job_dir(job_id) / safe
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def forget_job(self, job_id: str) -> None:
        """Drop a finished job from the registry (its directory is removed elsewhere)."""
        with self._lock:
            job = self.jobs.get(job_id)
            if job is None or job["status"] in ("queued", "running", "dispatched"):
                return
            self.jobs.pop(job_id, None)

    def complete_job(self, job_id: str, error: str | None = None) -> None:
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        with self._lock:
            if self._active == job_id:
                self._active = None
            if error:
                job["status"] = "failed"
                job["error"] = error[:600]
            else:
                job["status"] = "completed"
            self.save_job(job)
