# One web runtime for independent Hermes profiles

Resilient Extract and Local Browser are released from this same tree. Do not layer the older Evo or rpi5 plugin patches over this release: the current core owns the web authorization boundary and this tree owns the providers and tab lease consumers. The optional tertiary route remains opt-in; publishing this tree does not enable paid services.

## Files in one profile

- Root provider files → `$HERMES_HOME/plugins/web/resilient_extract/`.
- `companions/local_browser/` → `$HERMES_HOME/plugins/web/local_browser/`.
- `companions/scripts/web_managed_tab.py` and `companions/scripts/web_browser_tab_janitor.py` → `$HERMES_HOME/scripts/`.

Use the profile's managed Hermes Python environment (it must be able to import `hermes_constants`), Node, and compatible Playwright. The worker uses an explicit profile-scoped `HERMES_PLAYWRIGHT_MODULE` absolute module location if set, or normal Node resolution otherwise. Do not reuse another host's path. Use the same `HERMES_HOME` and port for the plugin, companion scripts and cron interpreter.

## Browser routing and upgrade

- Assign a separate persistent Chromium, user-data directory and loopback port per profile. Set `HERMES_LOCAL_BROWSER_CDP_PORT` (decimal 1–65535) in each profile’s `.env`, including default. Set the interactive `browser.cdp_url` separately to the same `http://127.0.0.1:<port>`. The plugin does not assign ports, check other profiles’ configurations or configure Firecrawl. Ensure the mapping is one-to-one before activation.
- Authenticated Ozon uses that port too. Omit `HERMES_OZON_CDP_URL` or set the identical loopback HTTP origin. Deploy the provider, Node script, `web_tab_lease.py` and janitors together. Routed and named profiles never borrow launch browser settings, the legacy SSH/dedicated browser or disposable browser seed. Configure `HERMES_BROWSER_ACCOUNT_EMAIL`, `HERMES_BROWSER_FAKE_IP_RANGES`, `HERMES_BROWSER_SEARCH_ENGINES` and the Playwright module independently as needed. Omit account identity on profiles without that login.
- Before upgrading or changing a port, drain work and resolve outstanding leases and handoffs **on their original browser**. Never move leases. Authenticated Ozon records now live in `state/ozon-auth-browser-leases/cdp-<port>/` with separate Node ownership proofs in `targets/`. The Ozon janitor reports old unscoped parent leases as pending without replaying them. Worker/manual leases use `cdp-<port>/` for routed and named profiles even at 9224. Standalone single-profile installs retain the legacy default worker port and directory at 9224.

After separate approval, keep exactly one profile-local janitor schedule where automatic cleanup is needed. Point the job at `web_browser_tab_janitor.py`, using the managed interpreter and the profile's existing cadence/delivery policy. It closes exact leased worker targets and expired manual targets, not unrelated tabs; it defers cleanup when the desktop is under human control or target state is uncertain. It does not restart Chromium. Do not transfer accounts, cookies, browser profiles, secrets, job state or schedules between hosts.

## Acceptance

Apply to a disposable profile first. Exercise public search and extraction, the chosen loopback browser, and an expired disposable leased target alongside an unowned target; verify that only the leased target disappears. Run the Python and Node sibling suites from the installed layout. After separate activation run live canaries for the intended profile and route; do not activate an inactive gateway just to test offline source. Keep Firecrawl/package rollback and per-profile settings separate.


### Private Matrix notices without a screen link

Install the matching `mawlic/cron-runtime` `job-templates/rpi5-browser/web_profile_notices.py` first. Only the operator may opt a profile in via its private `state/web-private-notices.enabled` route pin, after checking encrypted room membership. Never copy a pin. No simultaneous legacy dispatcher or Bot Screen handoff. The profile-local queue gets a typed sign-in, verification or visible interactive CAPTCHA (search: only with no usable result). The worker still closes its own tab; no search query or browser session is transferred and there is no automatic human takeover or retry. Remove the pin to stop admission; preserve unresolved issues for reconciliation.
