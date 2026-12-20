# One web runtime for independent Hermes profiles

Resilient Extract and Local Browser are released from this same tree. Do not layer the older Evo or rpi5 plugin patches over this release: the current core owns the web authorization boundary and this tree owns the providers and tab lease consumers. The optional tertiary route remains opt-in; publishing this tree does not enable paid services.

## Files in one profile

- Root provider files → `$HERMES_HOME/plugins/web/resilient_extract/`.
- `companions/local_browser/` → `$HERMES_HOME/plugins/web/local_browser/`.
- `companions/scripts/web_managed_tab.py` and `companions/scripts/web_browser_tab_janitor.py` → `$HERMES_HOME/scripts/`.

Use the profile's managed Hermes Python environment (it must be able to import `hermes_constants`), Node, and compatible Playwright. The worker uses an explicit profile-scoped `HERMES_PLAYWRIGHT_MODULE` absolute module location if set, or normal Node resolution otherwise. Do not reuse another host's path. Use the same `HERMES_HOME` and optional `HERMES_LOCAL_BROWSER_CDP_PORT` (integer, default 9224) for the plugin, companion scripts and cron interpreter. The port selects only the profile's local `127.0.0.1` Chromium; it is not a URL or remote access setting. Nondefault ports have independent lease directories. Drain pending work and clear/resolve handoffs normally before changing the port; never move lease files to a different browser. The port setting does not configure the separate Ozon adapter, Firecrawl service, or Hermes's general interactive browser.

After separate approval, keep exactly one profile-local janitor schedule where automatic cleanup is needed. Point the job at `web_browser_tab_janitor.py`, using the managed interpreter and the profile's existing cadence/delivery policy. It closes exact leased worker targets and expired manual targets, not unrelated tabs; it defers cleanup when the desktop is under human control or target state is uncertain. It does not restart Chromium. Do not transfer accounts, cookies, browser profiles, secrets, job state or schedules between hosts.

## Acceptance

Apply to a disposable profile first. Exercise public search and extraction, the chosen loopback browser, and an expired disposable leased target alongside an unowned target; verify that only the leased target disappears. Run the Python and Node sibling suites from the installed layout. After separate activation run live canaries for the intended profile and route; do not activate an inactive gateway just to test offline source. Keep Firecrawl/package rollback and per-profile settings separate.
