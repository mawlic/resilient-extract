# Changelog

## 2.0.5 / Local Browser 0.2.1

Consolidates the deployed extraction and Local Browser source into one release. Includes signed-in X evidence and resumable Reddit handling, distinguishes non-actionable browser diagnostics from human-action notices, and ships the profile-local tab janitor with the same code as its lease producers. Chromium stays on loopback; a profile can choose its own port without sharing its lease files or browser identity.

## 2.0.4

Allows the authenticated Ozon adapter to use the existing assistant-owned Chrome through an explicit validated loopback CDP endpoint. Preserves the legacy endpoint default and exact-tab ownership.

## 2.0.3

Classifies a non-200 account page without a visible challenge as a technical connection failure, not a login request. Does not invent an actionable login ticket from a403/missing account control; exact-tab cleanup and genuine login/challenge behavior remain intact.

## 2.0.2

Loads the explicit `regional_browser_host` setting, including an intentional empty value, before the legacy regional-fetch fallback. The published configuration now exercises the actual native local route.

## 2.0.1

Removes the legacy operator-specific Ozon SSH target and routing sentinel. Use `regional_browser_host: local` for the local dedicated adapter. Optional SSH requires its exact configured `HERMES_OZON_REMOTE_HOST`; missing/mismatched/unsafe destinations fail closed. Unconfigured remote cleanup remains optional only with no pending leases. Native local/authenticated adapters do not use SSH.

## 2.0.0

Consolidates reviewed unpublished extraction improvements and portable native deployment support: exact account attestation; protected cache/spill and redirect boundaries; bounded Reddit/text continuation; conservative page coverage; typed origin failures; configurable system Node/Playwright; free-safe defaults.

Includes the optional local-browser0.2.0 companion and SearXNG-first discovery router, required current-Hermes compatibility patch/tests and a separately licensed optional native Firecrawl patch queue. Discovery remains separate from extraction and interactive browsing.

Breaking defaults: no automatic managed-browser fallback, keyless budget zero, no private operator account or frozen Chrome path. Existing configurations must explicitly choose permitted optional adapters. Legacy paid-browser API compatibility is not claimed for the current Hermes core.

No account state, production destinations, private seed, browser binary or credentials are shipped. Deployment versions are test receipts, not permanent runtime freezes.
