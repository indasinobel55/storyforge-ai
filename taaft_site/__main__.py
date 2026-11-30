"""Run the whole thing: ``python -m taaft_site``.

One uvicorn process serves the website on http://127.0.0.1:8000 and hosts the
agent as a background thread that polls for jobs forever. Ctrl+C stops both.

Environment:
  HOST / PORT          bind address (default 127.0.0.1:8000)
  DATA_DIR             job + session storage (default data/taaft_site)
  TAAFT_AUTH           "profile" (default when a profile exists) or "session"
  TAAFT_PROFILE_DIR    real-Chrome profile (default .taaft_chrome_profile)
  TAAFT_HEADLESS       "1" to hide the browser (default: visible)
  TAAFT_TIER / TAAFT_ORIENTATION   quality|fast, landscape|portrait
  AGENT_POLL_SECONDS   queue poll interval (default 10)
  AUTOPILOT            "0" to stop the agent producing its own jobs (default 1)
  KEEP_AWAKE           "0" to let Windows sleep while the agent runs (default 1)
"""

from __future__ import annotations

import os


def main() -> None:
    os.environ.setdefault("JOB_DISPATCH", "embedded")
    import uvicorn

    from taaft_site.app import app

    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    print(f"TAAFT agent site -> http://{host}:{port}  (agent embedded, running continuously)")
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
