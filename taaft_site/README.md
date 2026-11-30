# TAAFT agent site

A single-process website that hosts the TAAFT video agent. Start it and the
agent runs continuously inside it: it renders each job scene by scene
(submit → extend → download → ffmpeg-normalize), serves the finished clips, and
when the queue empties the **autopilot** queues the next story by itself — the
site keeps making films with nobody at the keyboard. Close the process and it
stops; the queue is journaled, so a restart resumes unfinished jobs.

```bash
python -m taaft_site          # http://127.0.0.1:8000
```

## How it fits together

| Module | Role |
| --- | --- |
| `app.py` | FastAPI routes, starts/stops the agent in the app lifespan |
| `embedded.py` | `AgentWorker` — the continuous loop (one job at a time) |
| `autopilot.py` | the producer: turns stories on disk into jobs so the queue never idles |
| `power.py` | keeps Windows awake while the agent runs (`KEEP_AWAKE`) |
| `render.py` | the scene sequence, shared with the HTTP runner |
| `worker.py` | job registry, on-disk journal, session/auth resolution, ffmpeg helpers |
| `runner_job.py` | alternative execution: GitHub Actions, or poll mode against a remote site |
| `static/index.html` | the single page UI |

Execution mode comes from `JOB_DISPATCH`:

- `embedded` (what `python -m taaft_site` sets) — the site *is* the agent.
- `github` — dispatch jobs to GitHub Actions; the site only collects results.
  Not usable in practice: TAAFT's Cloudflare blocks datacenter IPs.
- `none` — leave jobs queued for `RUNNER_MODE=poll python -m taaft_site.runner_job`
  running on another machine.

## Autopilot (continuous generation)

With nothing in the queue the agent would idle, which is not "runs
continuously". Autopilot fills the gap: every time the queue is empty it takes
the next story and creates a job from it — the plan's story text plus its
visual style as the prompt, and its scene count (max 8).

Stories come from `stories/queue.json` (optional, operator-owned: a JSON list of
prompt strings or `{"title", "prompt", "scenes"}` objects), then from
`plans/*.json` and `stories/**/plan.json` in the repo. When every story has been
rendered once the cursor wraps and the next pass is *chapter 2, chapter 3, …* of
the same series, so the line never runs dry.

- Progress lives in `DATA_DIR/autopilot.json` (cursor, chapter, what it made), so
  a restart continues instead of starting over.
- Old autopilot jobs are pruned to the last `AUTOPILOT_KEEP_JOBS` (clips deleted
  too), so an unattended site does not fill the disk.
- After a failed job the producer backs off before queueing the next one —
  60 s, 2 min, 4 min, … capped at 30 min — instead of machine-gunning a broken
  session; the first successful job resets it. The wait is shown in the UI and
  in `/api/agent` as `retry_in`.
- It only runs in `embedded` mode, and only when a session exists.
- **It spends the account's TAAFT credits without asking.** Stop it with
  `AUTOPILOT=0` and the site goes back to rendering only what you submit.

`KEEP_AWAKE=1` (default) also stops Windows from suspending while the agent is
running; the display may still turn off, which does not interrupt rendering.

## TAAFT session

The agent needs a logged-in account. Two options:

1. **Local Chrome profile (default).** If `.taaft_chrome_profile/` exists (as on
   the operator's PC after `scripts/taaft_login.py`), the agent launches real
   Chrome with it, headful, and reuses the existing login and Cloudflare trust.
2. **Uploaded storage_state.** POST a Playwright `storage_state` JSON to
   `/api/session` (the UI has the form). Used when there is no profile.

Force one with `TAAFT_AUTH=profile|session`.

## Environment

| Var | Default | Meaning |
| --- | --- | --- |
| `HOST` / `PORT` | `127.0.0.1` / `8000` | bind address |
| `DATA_DIR` | `data/taaft_site` (`/app/data` in the container) | jobs, clips, session |
| `SITE_TOKEN` | empty | when set, required as `X-Site-Token` on write routes |
| `TAAFT_PROFILE_DIR` | `.taaft_chrome_profile` | real-Chrome profile |
| `TAAFT_AUTH` | auto | `profile` or `session` |
| `TAAFT_HEADLESS` | `0` | `1` to hide the browser |
| `TAAFT_TIER` / `TAAFT_ORIENTATION` | `quality` / `landscape` | generator settings |
| `TAAFT_JOB_TIMEOUT` | `3600` | seconds to wait for one generation |
| `AGENT_POLL_SECONDS` | `10` | queue poll interval |
| `AUTOPILOT` | `1` | `0` to render only submitted jobs |
| `STORY_QUEUE` | `stories/queue.json` | extra stories to produce first |
| `AUTOPILOT_COOLDOWN_SECONDS` | `5` | minimum gap between autopilot jobs |
| `AUTOPILOT_KEEP_JOBS` | `40` | autopilot jobs kept on disk |
| `KEEP_AWAKE` | `1` | keep Windows awake while the agent runs |

## API

`GET /api/health`, `GET /api/agent` (worker state, current job/scene, last error,
autopilot progress, keep-awake),
`GET/POST /api/session`, `POST /api/jobs`, `GET /api/jobs[/{id}]`,
`GET /api/jobs/{id}/files/{scene}.mp4`.

## Note

`taaft_site` drives an account's own UI with a browser. It is intended for a
single operator running their own account locally; see
`TAAFT_INTEGRATION_FEASIBILITY.md` before exposing automated access to other
people's accounts.
