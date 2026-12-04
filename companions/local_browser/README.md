# Local browser companion 0.2.0

Provides independent `local-browser` search/extraction and `search-pipeline` (native SearXNG first; one browser fallback on failure/empty). This is not the extraction orchestrator.

Google/Yandex run concurrently in separate owned tabs, validate organic destinations and retain typed engine status. Cyrillic queries prioritize Yandex. Healthy sibling results survive challenges; query broadening is bounded and reported.

Extraction shares the explicitly configured assistant Chrome cookie context, but owns/closes its own tabs. Google/Yandex official account controls must exactly match `HERMES_BROWSER_ACCOUNT_EMAIL`; absent identity fails closed. Reddit cursor and long-text continuation state stays memory-only. Public X coverage means the certified browser-visible subset, not hidden replies.

Node resolves through `LOCAL_BROWSER_NODE` or PATH; Playwright through `HERMES_PLAYWRIGHT_MODULE` or normal module resolution/NODE_PATH. Only explicitly configured exact FakeDNS ranges are allowed for resolved public hostnames; never direct private literals.

See the repository root README for code installation, core contracts, configuration and every Python/Node test shard. Native current Hermes interaction uses `browser_exec` on `browser.cdp_url`; search/extract returns URLs/text, not live-tab handles. No operator profiles, account identifiers, proxy credentials or production cron are bundled.
