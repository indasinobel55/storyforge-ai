"""Scene-by-scene TAAFT renderer shared by every execution path.

Extracted from ``taaft_site/runner_job.py`` so the GitHub Actions runner and
the in-process agent (``taaft_site/embedded.py``) drive the exact same
generation sequence: submit -> poll -> download -> normalize, extending each
shot from the previous one so a multi-scene job reads as one continuous film.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

import requests

from agent.core.errors import AgentError
from agent.providers.taaft import TaaftProvider
from taaft_site.worker import extract_last_frame, normalize_clip

# (scene, status, generation_id)
ProgressFn = Callable[[int, str, "str | None"], None]
# (scene, normalized clip inside work_dir)
SceneSaver = Callable[[int, Path], None]
# scene -> path of an already-rendered clip, or None
SceneLocator = Callable[[int], "Path | None"]

CONTINUITY = (
    "\n\nThis is scene {scene} of {total} of one continuous film. "
    "Keep characters, wardrobe, environment, lighting and film style consistent "
    "with the previous shot."
)

DOWNLOAD_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/140 Safari/537.36",
    "Referer": "https://www.thisagentdoesnotexist.com/",
}


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def render_job(
    *,
    job: dict[str, Any],
    provider: TaaftProvider,
    work_dir: Path,
    on_progress: ProgressFn,
    save_scene: SceneSaver,
    existing_scene: SceneLocator | None = None,
) -> None:
    """Render every pending scene of ``job`` into ``work_dir``.

    Scenes that are already done and present on disk are skipped (and reused as
    the continuation parent), so an interrupted job resumes where it stopped.
    Raises on the first scene that cannot be produced; the caller owns the
    job's terminal state.
    """
    prompt = job["prompt"]
    scene_count = int(job["scene_count"])
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    log(f"job {job['job_id']}: {scene_count} scene(s)")

    parent_id: str | None = None
    parent_clip: Path | None = None

    for scene in range(1, scene_count + 1):
        done_clip = existing_scene(scene) if existing_scene else None
        if done_clip is not None:
            parent_id = job["scenes"][scene - 1].get("generation_id")
            parent_clip = done_clip
            log(f"scene {scene} already rendered; reusing it as the continuation parent")
            continue

        scene_prompt = prompt
        if scene_count > 1:
            scene_prompt = prompt + CONTINUITY.format(scene=scene, total=scene_count)

        raw = work_dir / f"scene_{scene:02d}_raw.mp4"
        final = work_dir / f"scene_{scene:02d}.mp4"

        reference: Path | None = None
        if parent_clip is not None:
            on_progress(scene, "reference", None)
            reference = extract_last_frame(parent_clip, work_dir / f"frame_{scene - 1:02d}.png")

        generation_id: str | None = None
        if parent_id is not None:
            on_progress(scene, "extending", None)
            try:
                data = provider._sync_extend(
                    parent_id, scene_prompt, reference, provider.tier, provider.orientation
                )
                generation_id = str(data.get("id"))
            except Exception as exc:  # noqa: BLE001
                log(f"extend failed, falling back to a fresh submit: {exc}")
                generation_id = None
        if generation_id is None:
            on_progress(scene, "submitting", None)
            submit_prompt = provider.REFERENCE_PREFIX + scene_prompt if reference else scene_prompt
            data = provider._sync_submit(submit_prompt, provider.tier, provider.orientation, reference)
            generation_id = str(data.get("id"))

        on_progress(scene, "rendering", generation_id)
        done = provider._sync_status(generation_id, wait=True)
        status = str(done.get("status") or "").lower()
        if status not in {"succeeded", "success", "completed"}:
            raise AgentError(
                f"scene {scene} render failed: {str(done.get('error') or done.get('status'))[:200]}"
            )
        video_url = done.get("video_url")
        if not video_url:
            raise AgentError(f"scene {scene} finished without a video URL")

        on_progress(scene, "downloading", generation_id)
        resp = requests.get(video_url, headers=DOWNLOAD_HEADERS, timeout=300)
        resp.raise_for_status()
        raw.write_bytes(resp.content)

        on_progress(scene, "normalizing", generation_id)
        normalize_clip(raw, final)
        raw.unlink(missing_ok=True)

        on_progress(scene, "uploading", generation_id)
        save_scene(scene, final)
        on_progress(scene, "done", generation_id)

        parent_id = generation_id
        parent_clip = final
