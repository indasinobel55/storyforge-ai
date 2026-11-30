from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.providers.taaft import GEN_URL, TaaftProvider

ACCOUNT = "indasinobel55@gmail.com"


def main() -> None:
    provider = TaaftProvider(
        enabled=True,
        profile_dir=Path(".taaft_chrome_profile"),
        headless=False,
        tier="quality",
    )
    chrome = provider._resolve_chrome()
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        kwargs = {"headless": False}
        if chrome:
            kwargs["executable_path"] = chrome
        context = playwright.chromium.launch_persistent_context(
            str(Path(".taaft_chrome_profile").resolve()),
            viewport={"width": 1440, "height": 1100},
            accept_downloads=True,
            args=["--disable-blink-features=AutomationControlled", "--start-maximized"],
            **kwargs,
        )
        page = context.pages[0] if context.pages else context.new_page()
        # Straight to the generator: if the stored login is gone, TAAFT shows its
        # own sign-in (Google) on this page instead of a separate login route.
        page.goto(GEN_URL, wait_until="domcontentloaded", timeout=90000)
        print(f"Sign in as {ACCOUNT} in the Chrome window that opened.")
        print(f"  url: {page.url}")
        deadline = time.time() + 600
        authed = False
        while time.time() < deadline:
            time.sleep(4)
            try:
                account = provider._api_json(page, "/api/account/?obj_type=0&obj_id=0")
                if account.get("id"):
                    email = str(account.get("email") or (account.get("user") or {}).get("email") or "")
                    print(f"Logged in! account_id: {account.get('id')}" + (f" ({email})" if email else ""))
                    authed = True
                    break
            except Exception:
                pass
        if authed:
            # Prove the generator itself is usable, not just that /api/account
            # answered - a stale session lands on accounts.google.com instead.
            page.goto(GEN_URL, wait_until="domcontentloaded", timeout=90000)
            try:
                provider._wait_for_generator(page, timeout=120)
                print("Generator page ready (prompt box present, no Cloudflare challenge).")
            except Exception as exc:  # noqa: BLE001
                print(f"WARNING: login stored but generator did not load: {exc}")
                print(f"  last url: {page.url}")
            print("Session saved to .taaft_chrome_profile - you can close the window now.")
            time.sleep(3)
        else:
            print("Timed out waiting for login (10 min). Run this script again.")
        context.close()


if __name__ == "__main__":
    main()
