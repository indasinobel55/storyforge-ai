"""The agent, running continuously inside the site process.

``python -m taaft_site`` starts uvicorn with ``JOB_DISPATCH=embedded``; the
FastAPI lifespan then starts :class:`AgentWorker` as a daemon thread. The thread
never exits on its own: it claims the oldest queued job, renders it scene by
scene through ``TaaftProvider``, journals progress into the registry, and goes
back for the next one. When the queue is empty the :class:`Autopilot` producer
puts the next story in it, so the site keeps making films with nobody at the
keyboard. A failed job never takes the site down.

One job at a time on purpose: TAAFT allows a single active generation per
account, and the extend chain needs the previous scene to be finished.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from agent.providers.taaft import TaaftProvider
from taaft_site.autopilot import Autopilot
from taaft_site.power import KeepAwake
from taaft_site.render import log, render_job
from taaft_site.worker import DATA_DIR, JobRunner


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


class AgentWorker:
    def __init__(self, runner: JobRunner) -> None:
        self.runner = runner
        self.poll_seconds = max(3, int(os.environ.get("AGENT_POLL_SECONDS", "10")))
        self.headless = _env_flag("TAAFT_HEADLESS", False)
        self.tier = os.environ.get("TAAFT_TIER", "quality").strip() or "quality"
        self.orientation = os.environ.get("TAAFT_ORIENTATION", "landscape").strip() or "landscape"
        self.job_timeout_seconds = int(os.environ.get("TAAFT_JOB_TIMEOUT", "3600"))
        self.autopilot = Autopilot(runner)
        self._awake = KeepAwake(enabled=_env_flag("KEEP_AWAKE", True))
        self._backoff_until = 0.0
        self._failures = 0
        self.state = "starting"
        self.job_id: str | None = None
        self.scene: int | None = None
        self.scene_count: int | None = None
        self.last_error: str | None = None
        self.last_activity = time.time()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ----- lifecycle -----

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="taaft-agent", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
        self.state = "stopped"

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict[str, Any]:
        auth = self.runner.auth()
        return {
            "mode": "embedded",
            "alive": self.alive,
            "state": self.state,
            "auth": auth[0] if auth else None,
            "job_id": self.job_id,
            "scene": self.scene,
            "scene_count": self.scene_count,
            "last_error": self.last_error,
            "idle_seconds": round(time.time() - self.last_activity, 1),
            "keep_awake": self._awake.active,
            "autopilot": self.autopilot.summary(),
            "retry_in": max(0, round(self._backoff_until - time.time())) or None,
        }

    # ----- loop -----

    def _loop(self) -> None:
        self._awake.start()
        log(
            f"agent worker started (poll {self.poll_seconds}s, headless={self.headless}, "
            f"keep-awake={self._awake.active})"
        )
        try:
            while not self._stop.is_set():
                try:
                    auth = self.runner.auth()
                    if auth is None:
                        self.state = "waiting-session"
                        self._sleep()
                        continue
                    job = self.runner.next_queued()
                    if job is None:
                        # While a failure backoff is running, keep showing the error.
                        self.state = "error" if self._backoff_until > time.time() else "idle"
                        if self._feed() is None:
                            self._sleep()
                        continue
                    self._run_job(job, auth)
                except Exception as exc:  # noqa: BLE001 - the site must never die with the agent
                    self.last_error = f"{type(exc).__name__}: {exc}"[:600]
                    self.state = "error"
                    log(f"agent loop error: {self.last_error}")
                    self._sleep()
        finally:
            self._awake.stop()
        log("agent worker stopped")

    def _feed(self) -> dict[str, Any] | None:
        """Let autopilot queue the next story, honouring the failure backoff."""
        if time.time() < self._backoff_until:
            return None
        try:
            return self.autopilot.feed()
        except Exception as exc:  # noqa: BLE001 - a bad story must not stop the loop
            self.last_error = f"autopilot: {type(exc).__name__}: {exc}"[:600]
            log(self.last_error)
            self._backoff_until = time.time() + 60
            return None

    def _sleep(self) -> None:
        self.last_activity = time.time()
        self._stop.wait(self.poll_seconds)

    # ----- one job -----

    def _run_job(self, job: dict[str, Any], auth: tuple[str, Path]) -> None:
        job_id = job["job_id"]
        mode, credential = auth
        self.state = "rendering"
        self.job_id = job_id
        self.scene = None
        self.scene_count = int(job["scene_count"])
        self.last_error = None
        self.last_activity = time.time()
        log(f"picked up job {job_id}: {self.scene_count} scene(s), auth={mode}")

        provider = TaaftProvider(
            enabled=True,
            storage_state_path=credential if mode == "storage_state" else None,
            profile_dir=credential if mode == "profile" else None,
            headless=self.headless,
            poll_seconds=20,
            job_timeout_seconds=self.job_timeout_seconds,
            tier=self.tier,
            orientation=self.orientation,
        )

        error: str | None = None
        try:
            with provider.session():
                render_job(
                    job=job,
                    provider=provider,
                    work_dir=DATA_DIR / "jobs" / job_id / "work",
                    on_progress=lambda scene, status, generation_id: self._progress(
                        job_id, scene, status, generation_id
                    ),
                    save_scene=lambda scene, path: self._save_scene(job_id, path),
                    existing_scene=lambda scene: self._existing_scene(job, scene),
                )
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"[:600]
            self.last_error = error
            log(f"job {job_id} failed: {error}")
        finally:
            self.runner.complete_job(job_id, error)
            if error:
                # A stale TAAFT login would otherwise be retried every minute for
                # days: 60 s, 2 min, 4 min ... capped at 30 min.
                self._failures += 1
                delay = min(60 * 2 ** (self._failures - 1), 1800)
                self._backoff_until = time.time() + delay
                log(f"backing off {delay}s after {self._failures} consecutive failure(s)")
            else:
                self._failures = 0
            log(f"job {job_id} {'failed' if error else 'completed'}")
            self.job_id = None
            self.scene = None
            self.scene_count = None
            self.state = "error" if error else "idle"
            self.last_activity = time.time()

    def _progress(self, job_id: str, scene: int, status: str, generation_id: str | None) -> None:
        self.scene = scene
        self.last_activity = time.time()
        try:
            self.runner.update_progress(
                job_id, scene, status=status, generation_id=generation_id or None
            )
        except KeyError:
            pass

    def _save_scene(self, job_id: str, path: Path) -> None:
        target = DATA_DIR / "jobs" / job_id / Path(path).name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        self.runner.attach_file(job_id, target.name)

    @staticmethod
    def _existing_scene(job: dict[str, Any], scene: int) -> Path | None:
        entry = job["scenes"][scene - 1]
        filename = entry.get("filename")
        if entry.get("status") != "done" or not filename:
            return None
        path = DATA_DIR / "jobs" / job["job_id"] / Path(filename).name
        return path if path.exists() else None


def start_agent_worker(runner: JobRunner) -> AgentWorker | None:
    """Start the embedded agent when this process is the site *and* the agent."""
    if os.environ.get("JOB_DISPATCH", "github").strip().lower() != "embedded":
        return None
    worker = AgentWorker(runner)
    worker.start()
    return worker
