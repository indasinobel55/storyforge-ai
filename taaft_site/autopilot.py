"""Autopilot: the site never runs out of work.

The agent thread renders one job at a time. Without a producer it drops back to
``idle`` the moment the queue empties, which is exactly what "runs continuously"
must not do. :class:`Autopilot` watches the queue and, whenever it is empty,
turns the next story on disk into a job: one film, the plan's scene count, the
plan's story text plus its visual style as the prompt.

Stories come from, in order:

- ``STORY_QUEUE`` (default ``stories/queue.json``) when the operator keeps one —
  a JSON list of strings or ``{"title", "prompt", "scenes"}`` objects.
- ``plans/*.json`` and ``stories/**/plan.json`` — the story plans already in the
  repository.

When every story has been rendered once the cursor wraps and the next pass is
chapter 2, chapter 3, ... of the same series, so the site can leave producing
forever instead of asking for new input.

State (cursor, chapter, and what it produced) lives in
``DATA_DIR/autopilot.json``, so a restart neither repeats the same story nor
loses the chapter counter. Old autopilot jobs are pruned to
``AUTOPILOT_KEEP_JOBS`` so an unattended site does not fill the disk.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

from taaft_site.render import log
from taaft_site.worker import DATA_DIR, DEFAULT_SCENES, MAX_SCENES, ROOT, JobRunner


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


class Story:
    __slots__ = ("title", "prompt", "scenes")

    def __init__(self, title: str, prompt: str, scenes: int) -> None:
        self.title = title
        self.prompt = prompt
        self.scenes = max(1, min(int(scenes), MAX_SCENES))


def _queue_file() -> Path:
    override = os.environ.get("STORY_QUEUE", "").strip()
    return Path(override) if override else ROOT / "stories" / "queue.json"


def _plan_paths() -> list[Path]:
    paths: list[Path] = []
    plans = ROOT / "plans"
    if plans.is_dir():
        paths.extend(sorted(plans.glob("*.json")))
    stories = ROOT / "stories"
    if stories.is_dir():
        paths.extend(sorted(stories.rglob("plan.json")))
    return paths


def _plan_story(path: Path) -> Story | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    title = str(doc.get("title") or "").strip()
    body = str(doc.get("source") or "").strip() or str(doc.get("logline") or "").strip()
    style = str(doc.get("style") or "").strip()
    if not body:
        return None
    prompt = f"{title}\n\n{body}" if title else body
    if style:
        prompt = f"{prompt}\n\nVisual style: {style}"
    if len(prompt) < 20:
        return None
    scenes = len(doc.get("scenes") or []) or DEFAULT_SCENES
    return Story(title or path.stem, prompt, scenes)


def _queued_stories(path: Path) -> list[Story]:
    if not path.is_file():
        return []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log(f"story queue {path} is not valid JSON, ignoring it: {exc}")
        return []
    entries = doc.get("stories") if isinstance(doc, dict) else doc
    if not isinstance(entries, list):
        return []
    stories: list[Story] = []
    for item in entries:
        if isinstance(item, str) and len(item.strip()) >= 20:
            stories.append(Story(item.strip()[:60], item.strip(), DEFAULT_SCENES))
        elif isinstance(item, dict):
            prompt = str(item.get("prompt") or "").strip()
            if len(prompt) < 20:
                continue
            title = str(item.get("title") or prompt[:60]).strip()
            stories.append(Story(title, prompt, int(item.get("scenes") or DEFAULT_SCENES)))
    return stories


def load_stories() -> list[Story]:
    """The production line: operator queue first, then the repo's own plans."""
    stories = _queued_stories(_queue_file())
    seen = {story.prompt for story in stories}
    for path in _plan_paths():
        if path.stem.lower().startswith("test"):  # fixtures, not films
            continue
        story = _plan_story(path)
        if story is None or story.prompt in seen:
            continue
        seen.add(story.prompt)
        stories.append(story)
    return stories


class Autopilot:
    def __init__(
        self,
        runner: JobRunner,
        enabled: bool | None = None,
        state_path: Path | None = None,
    ) -> None:
        self.runner = runner
        self.enabled = _flag("AUTOPILOT", True) if enabled is None else enabled
        self.cooldown = max(0, int(os.environ.get("AUTOPILOT_COOLDOWN_SECONDS", "5")))
        self.keep_jobs = max(1, int(os.environ.get("AUTOPILOT_KEEP_JOBS", "40")))
        self.stories = load_stories() if self.enabled else []
        self.state_path = Path(state_path) if state_path else DATA_DIR / "autopilot.json"
        self._last_feed = 0.0
        self.cursor, self.chapter, self.produced = self._load_state()
        if self.enabled:
            log(
                f"autopilot on: {len(self.stories)} story/stories, chapter {self.chapter}, "
                f"keeping the last {self.keep_jobs} autopilot jobs"
            )

    # ----- persisted state -----

    def _load_state(self) -> tuple[int, int, list[dict[str, Any]]]:
        try:
            doc = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0, 1, []
        if not isinstance(doc, dict):
            return 0, 1, []
        produced = [item for item in doc.get("produced") or [] if isinstance(item, dict)]
        return int(doc.get("cursor") or 0), int(doc.get("chapter") or 1), produced

    def _save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.state_path.with_suffix(".json.tmp")
        temp.write_text(
            json.dumps(
                {"cursor": self.cursor, "chapter": self.chapter, "produced": self.produced},
                indent=2,
            ),
            encoding="utf-8",
        )
        os.replace(temp, self.state_path)

    # ----- reporting -----

    def summary(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "stories": len(self.stories),
            "produced": len(self.produced),
            "chapter": self.chapter,
            "next_title": self.stories[self.cursor % len(self.stories)].title if self.stories else None,
        }

    # ----- production -----

    def next_story(self) -> Story | None:
        if not self.stories:
            return None
        if self.cursor >= len(self.stories):
            # Every story rendered once: start the next chapter of the series.
            self.cursor = 0
            self.chapter += 1
        return self.stories[self.cursor]

    @staticmethod
    def _prompt(story: Story, chapter: int) -> str:
        if chapter <= 1:
            return story.prompt
        return (
            f"{story.prompt}\n\nThis is chapter {chapter} of the series: the same characters, "
            f"world, wardrobe and visual style, telling a brand-new chapter of the story."
        )

    def feed(self) -> dict[str, Any] | None:
        """Queue the next story when the queue is empty. Returns the new job."""
        if not self.enabled or not self.stories:
            return None
        if time.time() - self._last_feed < self.cooldown:
            return None
        story = self.next_story()
        if story is None:
            return None
        prompt = self._prompt(story, self.chapter)
        job = self.runner.create_job(prompt, story.scenes, origin="autopilot")
        self.produced.append(
            {
                "job_id": job["job_id"],
                "title": story.title,
                "chapter": self.chapter,
                "scenes": job["scene_count"],
                "at": time.time(),
            }
        )
        self.cursor += 1
        self._last_feed = time.time()
        self._save_state()
        log(f"autopilot queued {story.title!r} chapter {self.chapter} -> job {job['job_id']}")
        self._prune()
        return job

    def _prune(self) -> None:
        if len(self.produced) <= self.keep_jobs:
            return
        drop, self.produced = self.produced[: -self.keep_jobs], self.produced[-self.keep_jobs:]
        for item in drop:
            job_id = str(item.get("job_id") or "")
            if not job_id:
                continue
            self.runner.forget_job(job_id)
            shutil.rmtree(DATA_DIR / "jobs" / job_id, ignore_errors=True)
        self._save_state()
        log(f"autopilot pruned {len(drop)} old job(s) to keep the disk bounded")
