# Current Hermes web contracts

The maintained deployment series are in [the Hermes patch registry](https://github.com/mawlic/hermes-runtime/blob/main/UPDATE.md) (maintainer access). Do not apply a legacy patch over a newer core without checking the contracts and running tests.

[The immutable public test fixture](https://github.com/mawlic/resilient-extract/blob/4835f832ff19028d7987de64e7cbee4886bfc730/compat/hermes/web-contracts.patch) targets Hermes `a6d60eda2aa6d0bf59189a79647ca8e35600a141`. CI checks the fixture's SHA-256 before applying it to an isolated clone. It is not a deployment dependency or a version pin.

The current interaction API is browser_exec/browser-harness, not the retired browser_navigate surface. The included companion targets the web provider registry independently of interaction.
