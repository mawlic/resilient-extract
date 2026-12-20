# Resilient Extract 2.0.5

[Unified web runtime and profile-local tab janitor](companions/DEPLOYMENT.md).

A Hermes **URL-reading provider**, with an optional local-browser/search companion.
Discovery, reading and interaction remain separate:

- `web_search`: native SearXNG first, one local Google/Yandex browser fallback on empty/failure.
- `web_extract`: classified per-URL Firecrawl/local-browser routing, authentication and coverage policy.
- Current Hermes `browser_exec`: interactive work in its own task tab on the configured CDP browser.

The local browser and Firecrawl renderer are different browser contexts. Never pass login cookies to Firecrawl, a public fallback or a paid provider.

## What changed in 2.0

- Portable system/environment Node and Playwright resolution; no operator home or frozen Chrome binary.
- Optional reproducible companion in `companions/local_browser`, including `search-pipeline`.
- Exact configurable account attestation, protected cache/spill isolation, snapshot/text and Reddit cursor continuation contracts.
- Per-URL backend/attempt provenance, terminal origin errors, conservative full/partial/unverified coverage.
- Exact opt-in router FakeDNS ranges, not blanket private-network access.
- Managed/billable browser fallback and keyless recovery default to **zero**; paid adapters are optional code, not part of the default chain.


## Compatibility

This repository owns the extraction provider, the optional local-browser companion, and their installation and tests. The maintained Hermes core and native Firecrawl patch series are separate from this plugin; see [Hermes core compatibility](compat/hermes/README.md) and [native Firecrawl compatibility](compat/firecrawl/README.md).

The current native interaction tool is `browser_exec`, backed by the free local browser-harness engine. This is not Browser Use Cloud. Older optional `BrowserFallbackAdapter` code uses a previous Hermes surface and is not enabled or certified for the current core.

## Installation from a clean clone

Prerequisites: a working current Hermes source install, Node 22+ with Playwright, an assistant-owned persistent sandboxed Chrome/CDP endpoint, a local Firecrawl API, and optionally native SearXNG. No cloud account is required.

Clone to a durable, Git-tracked source directory:

```bash
git clone https://github.com/mawlic/resilient-extract.git resilient_extract
cd resilient_extract
export RELEASE_DIR="$PWD"
export HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
# Set this to the actual Hermes source checkout, not a guessed venv.
export HERMES_REPO="$HOME/.hermes/hermes-agent"
```

Review the [required core contracts](compat/hermes/README.md) first. Use a compatible Hermes release or the maintained core series. The pinned legacy fixture remains available for reproducible tests, not as an update to apply to an arbitrary installation.

Install the standard local plugin directories (code only; existing config, Vault, profiles, cookies and state are not copied):

```bash
mkdir -p "$HERMES_HOME/plugins/web/resilient_extract" "$HERMES_HOME/plugins/web/local_browser" "$HERMES_HOME/scripts"
cp "$RELEASE_DIR"/*.py "$RELEASE_DIR"/*.js "$RELEASE_DIR/plugin.yaml" "$HERMES_HOME/plugins/web/resilient_extract/"
cp -R "$RELEASE_DIR/tests" "$HERMES_HOME/plugins/web/resilient_extract/"
cp -R "$RELEASE_DIR/companions/local_browser/." "$HERMES_HOME/plugins/web/local_browser/"
install -m 700 "$RELEASE_DIR/companions/scripts/web_managed_tab.py" "$HERMES_HOME/scripts/web_managed_tab.py"
hermes plugins enable web/local_browser
hermes plugins enable web/resilient_extract
```

Keep the source clone for updates; review local changes before repeating code installation. Do not use this copy step over unclassified local customizations. The extract plugin can also be installed through Hermes's Git plugin installer, but that does **not** separately install/configure its optional companion or apply core contracts.

Merge this example into your own configuration; do not replace an existing profile wholesale:

```yaml
web:
  backend: firecrawl
  search_backend: search-pipeline
  extract_backend: resilient-extract
  keyless_fallback: false
  authenticated_extract_domains: [google.com, google.ru, yandex.ru, yandex.kz, ya.ru, ozon.ru]
  resilient_extract:
    primary_backend: firecrawl
    secondary_backend: local-browser
    tertiary_backend: ""
    max_browser_fallbacks_per_call: 0
    max_keyless_fallbacks_per_call: 0
    regional_browser_host: local  # explicit local dedicated-Ozon opt-in, never an SSH hop
    regional_fetch_host: ""
    regional_fetch_domains: []
    prefer_secondary_domains: [reddit.com, x.com, yandex.ru, ya.ru, ozon.ru, cbr.ru]
browser:
  cloud_provider: local
  cdp_url: http://127.0.0.1:9224
```

Set non-secret runtime locations in the profile `.env` as appropriate:

```dotenv
FIRECRAWL_API_URL=http://127.0.0.1:3002
SEARXNG_URL=http://127.0.0.1:8080
HERMES_PLAYWRIGHT_MODULE=/opt/firecrawl/src/apps/playwright-service-ts/node_modules/playwright
HERMES_LOCAL_BROWSER_CDP_PORT=9224  # example only; match this profile’s browser.cdp_url
HERMES_BROWSER_SEARCH_ENGINES=google,yandex
# Replace with the actual assistant account; missing/wrong identity fails closed.
HERMES_BROWSER_ACCOUNT_EMAIL=assistant@example.invalid
```

Do not put passwords, OTPs, API secrets, browser profiles or cookies into the repository. Use the exact-origin Vault flow to sign in; cookie import or an HTTP200 alone does not attest an account. Account recovery/profile/browser-sync changes are not part of sign-in.

For an explicitly trusted FakeDNS router only, configure both core `security.fake_ip_ranges` and `HERMES_BROWSER_FAKE_IP_RANGES` with the exact supported ranges `198.18.0.0/15,2001:2::/48`. Direct literals, unrelated private addresses, mixed-private answers and unsafe redirects remain blocked. The optional renderer patch additionally requires explicit public hostname roots; see `compat/firecrawl/README.md`.

## Reading and coverage contracts

- Each URL succeeds/fails independently; useful siblings survive a failed batch member.
- Results retain `backend_used`, `attempted_backends` and classified fallback reasons. Search provenance is under `data.search_backend` / `data.attempted_backends`.
- `coverage=full` is scoped to the certified page/browser-visible subset, not every page in a catalog or hidden comments. Substantive but uncertified text remains `unverified`; excerpts, paywalls and missing pagination never become full by length alone.
- Google/Yandex protected reading requires a fresh official account control in the same persistent context. `auth_state=verified_session` differs from `anonymous_fallback`.
- Reddit uses the signed-in browser only. RSS is discovery, never comments. Displayed counters are diagnostics, not accessible-body targets. A bounded cursor pass can return `reddit_continuation_token`; resume the exact same URL until exhausted or honestly partial.
- Canonical public X posts use an ID/body census of visible posts/replies; login-gated omitted conversation stays explicit. Dynamic discussions bypass shared full-result caching.
- Long browser text exposes `next_content_offset` and `content_snapshot`. Follow contiguous offsets with the exact URL/snapshot until absent; restart on snapshot/total drift. Protected text is not spilled to shared disk.
- An origin404/410 is terminal missing content, not a reason to walk paid vendors. A diagnostic error-page body is not a successful article.
- Google News resolution hands off a validated public publisher URL for a separate extraction, never protected Google body/cookies.
- Optional Reuters syndication or FT index previews retain attribution and partial labels; they do not bypass subscriptions.

## Ozon and optional host adapters

The authenticated Ozon adapter uses an explicitly owned loopback Chrome endpoint and exact-tab leases. In a multiplex gateway or named profile, set a distinct `HERMES_LOCAL_BROWSER_CDP_PORT` in **each** profile (including the launch profile). The optional `HERMES_OZON_CDP_URL` must match `http://127.0.0.1:<port>` exactly; conflicting or absent profile ports fail closed. Only standalone single-profile installs without a configured local browser port retain the independent loopback override and legacy `:9228` default. See [deployment and lease migration](companions/DEPLOYMENT.md); a cleared public product is **not** account access. Failed attestation requires a durable sanitized outbox event before any explicitly anonymous public fallback. Configure your own `human_action_target` and `human_action_novnc_url` plus an independently owned dispatcher; no room IDs, production cron or notifications are installed by this repository.

### Storefront attestation (required for signed-in Ozon reads)

Use the profile's persistent Chrome. Sign in interactively, confirm the expected
account at `https://www.ozon.ru/my/main`, and verify that the visible profile
header and cabinet avatar agree. The `/my/` Ozon ID route may require separate
SSO and is not the storefront session probe. Do not visit SSO, click logout or
export cookies to test this. The reader uses a new background tab, read-only
origin rules, personal menu controls and a profile-local display marker. It also
checks the target header before returning any content.

Provision `$HERMES_HOME/state/ozon-storefront-<port>.sha256` only in the intended
profile after confirming the account. Use a regular owner-only file (0600), no
symlinks. Its content is the lowercase hexadecimal SHA-256 of the UTF-8 lowercase
first name, one space and lowercase surname initial with a final dot, excluding
the notification badge. Hash the text without a trailing newline; a newline after
the digest is allowed. Treat even this digest as private. It is a display-label
cross-check, not a unique identifier or credential. Do not copy it to another
profile or auto-enroll from the first navigation. An absent, changed or unreadable
marker, incomplete controls or mismatched target fails closed (`session_unverified`
in the worker), not a request for a new login. A deliberate account change needs
fresh owner verification and a new local marker.

For the legacy single-browser worker at `4835f83`, keep its lease and cleanup
contract. From this repository produce the two-file backport with
`git diff -U1 21ba7e4 <storefront-fix-commit> -- ozon_authenticated.js tests/ozon_authenticated.test.js`
and use `git apply -C1 --check` then `git apply -C1` in a clean staging copy of that
baseline. Test both Node suites before deployment. Do not replace a multiplex
worker with the legacy one. Each read launches a fresh Node process.

The single-profile-only disposable public adapter accepts only its five-cookie non-login seed schema. It never takes login cookies from the persistent profile. It needs an explicitly provisioned private anonymous seed and, for headed use, the appropriate display/Xauthority environment. `HERMES_OZON_CHROME`, `HERMES_OZON_PROXY` and `HERMES_OZON_PUBLIC_SEED` are deployment choices, not bundled state. Optional remote SSH adapters default off and require exact `HERMES_OZON_REMOTE_HOST` opt-in; local mode never needs an SSH identity. Sharing a router is not a new geographical exit.

## Tests and updates

Run against the installed sibling layout (the browser outbox deliberately imports its installed extraction peer). Run Python suites separately to avoid their standalone provider-module fixtures colliding:

```bash
(cd "$HERMES_HOME/plugins/web/resilient_extract" && PYTHONPATH="$HERMES_REPO" python -m pytest -q tests)
(cd "$HERMES_HOME/plugins/web/local_browser" && PYTHONPATH="$HERMES_REPO" python -m pytest -q tests)
(cd "$HERMES_HOME/plugins/web/resilient_extract" && NODE_PATH=/path/to/node_modules node --test tests/*.test.js)
(cd "$HERMES_HOME/plugins/web/local_browser" && NODE_PATH=/path/to/node_modules node --test tests/*.test.js tests/*.cjs)
git diff --check
```

Use Hermes's installed **test** environment for these commands. CI provisions an immutable legacy core fixture and runs every plugin shard. That fixture does not certify compatibility with newer Hermes releases. A clean clone outside the protected live Hermes home avoids test-guard metadata false positives without weakening that guard.

After a code/config change, verify real installed `web_search` / `web_extract` and native `browser_exec` against actual pages, authentication, continuations and tab cleanup. Never restart a production gateway from its own session; target staging tests do not authorize gateway cutover. Upstream releases and dependency lockfiles advance through review, build, regression/live tests and controlled promotion; no unattended updater is added here.
