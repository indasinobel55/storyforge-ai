"""TAAFT job runner driven over HTTP.

Default mode (used by GitHub Actions): the job id comes from the JOB_ID env
var and a single job is rendered.

Poll mode (used by an always-on external runner): set ``RUNNER_MODE=poll``;
the process loops forever, claiming queued jobs from the site
(``POST /api/jobs/{id}/claim``) and rendering them one at a time.

The scene sequence itself lives in ``taaft_site/render.py`` so this runner and
the site's embedded agent (``taaft_site/embedded.py``) behave identically.

Poll mode also runs the story producer: with ``JOB_DISPATCH=none`` the site is
only a queue, so the :class:`Autopilot` has to live beside the renderer. It
queues the next story whenever nothing is waiting and creates jobs over the
HTTP API. Finished scenes are copied to ``RUNNER_OUTPUT_DIR`` (default
``outputs/``) before upload, because the site's storage is ephemeral.
"""

from __future__ import annotations

import shutil
import os
import time
from pathlib import Path

import requests

from agent.core.errors import AgentError
from agent.providers.taaft import TaaftProvider
from taaft_site.autopilot import Autopilot
from taaft_site.render import log, render_job as render_scenes

ROOT = Path(__file__).resolve().parents[1]
SITE_URL = os.environ["SITE_URL"].rstrip("/")
SITE_TOKEN = os.environ["SITE_TOKEN"]
WORK_BASE = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "taaft"
OUTPUT_DIR = Path(os.environ.get("RUNNER_OUTPUT_DIR", "") or ROOT / "outputs")
PROFILE_DIR = Path(os.environ.get("RUNNER_PROFILE_DIR", "") or ROOT / ".taaft_chrome_profile")


def api(method: str, path: str, **kwargs) -> requests.Response:
    headers = kwargs.pop("headers", {})
    headers["X-Site-Token"] = SITE_TOKEN
    return requests.request(method, f"{SITE_URL}{path}", headers=headers, timeout=120, **kwargs)


def progress(job_id: str, scene: int, status: str, generation_id: str | None = None) -> None:
    for attempt in range(3):
        try:
            r = api("POST", f"/api/jobs/{job_id}/progress",
                    json={"scene": scene, "status": status, "generation_id": generation_id})
            if r.status_code == 200:
                return
            log(f"progress HTTP {r.status_code}: {r.text[:200]}")
        except Exception as exc:  # noqa: BLE001
            log(f"progress failed: {exc}")
        time.sleep(5 * (attempt + 1))


def upload_file(job_id: str, scene: int, path: Path) -> None:
    for attempt in range(4):
        try:
            with open(path, "rb") as f:
                r = api("POST", f"/api/jobs/{job_id}/files/{path.name}",
                        files={"file": (path.name, f, "video/mp4")})
            if r.status_code == 200:
                return
            log(f"upload HTTP {r.status_code}: {r.text[:200]}")
        except Exception as exc:  # noqa: BLE001
            log(f"upload failed: {exc}")
        time.sleep(10 * (attempt + 1))
    raise AgentError(f"could not upload {path.name}")


def keep_local_copy(job_id: str, path: Path) -> None:
    """Archive the clip on this machine before it goes to the site.

    The site's DATA_DIR is wiped on every restart, deploy and free-tier sleep,
    so without this copy the only render of a film can disappear.
    """
    try:
        target = OUTPUT_DIR / job_id
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target / path.name)
    except Exception as exc:  # noqa: BLE001
        log(f"local copy failed for {path.name}: {exc}")


def save_scene(job_id: str, scene: int, path: Path) -> None:
    keep_local_copy(job_id, path)
    upload_file(job_id, scene, path)


def _fetch_session(work_dir: Path) -> Path:
    session_resp = api("GET", "/api/session/file")
    session_resp.raise_for_status()
    work_dir.mkdir(parents=True, exist_ok=True)
    session_path = work_dir / "session.json"
    session_path.write_bytes(session_resp.content)
    log(f"session fetched ({len(session_resp.content)} bytes)")
    return session_path


def provider_for(work_dir: Path) -> TaaftProvider:
    """Prefer the site's uploaded session, fall back to this machine's Chrome.

    A queue-only site usually has no session file: the login lives in the
    browser profile here, which is also the only place TAAFT's IP-bound
    clearance is valid.
    """
    common = {
        "enabled": True,
        "poll_seconds": 20,
        "job_timeout_seconds": 3600,
        "tier": "quality",
        "orientation": "landscape",
    }
    try:
        session_path = _fetch_session(work_dir)
    except Exception as exc:  # noqa: BLE001
        log(f"site session unavailable ({exc}); rendering with the local profile")
        return TaaftProvider(profile_dir=PROFILE_DIR, headless=False, **common)
    return TaaftProvider(storage_state_path=session_path, headless=True, **common)


def render_job(job_id: str) -> None:
    work_dir = WORK_BASE / job_id
    job = api("GET", f"/api/jobs/{job_id}").json()

    provider = provider_for(work_dir)

    error: str | None = None
    try:
        with provider.session():
            render_scenes(
                job=job,
                provider=provider,
                work_dir=work_dir,
                on_progress=lambda scene, status, generation_id: progress(
                    job_id, scene, status, generation_id
                ),
                save_scene=lambda scene, path: save_scene(job_id, scene, path),
            )
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"[:600]
        log(f"FAILED: {error}")

    for attempt in range(3):
        try:
            r = api("POST", f"/api/jobs/{job_id}/complete", json={"error": error})
            if r.status_code == 200:
                break
        except Exception as exc:  # noqa: BLE001
            log(f"complete failed: {exc}")
        time.sleep(10 * (attempt + 1))
    if error:
        raise SystemExit(1)


def claim_queued_job() -> tuple[str | None, int]:
    """Claim the oldest queued job; also report how many the site knows about."""
    try:
        listing = api("GET", "/api/jobs").json()
    except Exception as exc:  # noqa: BLE001
        log(f"job list failed: {exc}")
        return None, -1
    queued = [j for j in listing.get("jobs") or [] if j.get("status") == "queued"]
    for job in queued:
        job_id = job.get("job_id")
        if not job_id:
            continue
        try:
            r = api("POST", f"/api/jobs/{job_id}/claim")
            if r.status_code == 200:
                return job_id, len(queued)
            log(f"claim {job_id} -> HTTP {r.status_code} {r.text[:150]}")
        except Exception as exc:  # noqa: BLE001
            log(f"claim {job_id} failed: {exc}")
    return None, len(queued)


class ApiRunner:
    """Stand-in for JobRunner so Autopilot can drive a remote queue."""

    def create_job(self, prompt: str, scene_count: int, origin: str = "autopilot") -> dict:
        r = api("POST", "/api/jobs", json={"prompt": prompt, "scene_count": scene_count})
        r.raise_for_status()
        return r.json()

    def forget_job(self, job_id: str) -> None:
        return None  # the site owns its own job storage


def producer() -> Autopilot:
    """Autopilot whose cursor is kept apart from an embedded site's."""
    return Autopilot(ApiRunner(), state_path=ROOT / "data" / "runner_autopilot.json")


def poll_loop() -> None:
    log(f"poll mode: watching {SITE_URL} for queued jobs")
    autopilot = producer()
    idle_logged = False
    while True:
        job_id, known_jobs = claim_queued_job()
        if job_id is None:
            if not idle_logged:
                log("no queued jobs; idling")
                idle_logged = True
            fed = None
            # Only produce into a genuinely empty queue: if the site already
            # holds jobs we could not claim, adding more would just pile up.
            if known_jobs == 0:
                try:
                    fed = autopilot.feed()
                except Exception as exc:  # noqa: BLE001
                    log(f"autopilot feed failed: {type(exc).__name__}: {exc}"[:300])
            time.sleep(2 if fed else 30)
            continue
        idle_logged = False
        try:
            render_job(job_id)
        except Exception as exc:  # noqa: BLE001
            log(f"render_job crashed: {type(exc).__name__}: {exc}"[:400])


def main() -> None:
    if os.environ.get("RUNNER_MODE", "").strip().lower() == "poll":
        poll_loop()
        return
    render_job(os.environ["JOB_ID"])


if __name__ == "__main__":
    main()
