# Optional native Firecrawl patch queue

The maintained native Firecrawl series and update instructions are in [the Firecrawl patch registry](https://github.com/mawlic/firecrawl-runtime) (maintainer access). The [immutable public compatibility snapshot](https://github.com/mawlic/resilient-extract/blob/4835f832ff19028d7987de64e7cbee4886bfc730/compat/firecrawl/native-runtime.patch) is for the tested upstream Firecrawl v2.11.895 cohort, not an instruction to freeze upgrades. Upstream Firecrawl's documented quickstart is Compose; native systemd lifecycle/security integration is operator-maintained.

The patch retains native Chromium sandboxing, private listeners, API-only heap budgeting, bounded self-hosted inline admission with response-disconnect cancellation, renderer SIGTERM shutdown and opt-in narrow FakeDNS. Build against the selected upstream lockfiles, run its regression tests and a real queued scrape before promotion. The API/renderer have separate anonymous state; no assistant profile is mounted into them.

For trusted router FakeDNS only, set TRUSTED_FAKE_DNS_RANGES to exact198.18.0.0/15 and/or2001:2::/48 and TRUSTED_FAKE_DNS_HOSTS to the explicitly approved public hostname roots. Literals, mixed-private DNS and broad ranges remain refused; DNS pinning remains intact. Do not set global ALLOW_LOCAL_WEBHOOKS=true.

The patch includes changes derived from Firecrawl's AGPL-3.0-licensed source and is distributed under that license for those derivatives. See https://github.com/firecrawl/firecrawl/blob/v2.11.895/LICENSE and retain upstream notices. The parent plugin's MIT manifest does not relicense Firecrawl. No vendor binaries, lockfile rewrites, generated credentials or service state are included.
