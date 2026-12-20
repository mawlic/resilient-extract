# Current Hermes web contracts

The maintained deployment series are in [the Hermes patch registry](https://github.com/mawlic/hermes-runtime/blob/main/UPDATE.md) (maintainer access). Do not apply a legacy patch over a newer core without checking the contracts and running tests.

[The public CI fixture](fixtures/v1.0.7-web-contracts.patch) targets the official Hermes `v1.0.7` commit `364f6582025d4c9c85690e1030924699f175b02d`. It is a frozen web-only snapshot for running provider tests without access to the production patch registry. CI verifies the SHA-256 and applies it in an isolated checkout. **Do not deploy the fixture or layer it over the common Hermes series.** The previous fixture is retained in the v2.0.4 source history.

The current interaction API is browser_exec/browser-harness, not the retired browser_navigate surface. The included companion targets the web provider registry independently of interaction.
