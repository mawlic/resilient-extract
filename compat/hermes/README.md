# Current Hermes web contracts

`web-contracts.patch` was verified on source a6d60eda2aa6d0bf59189a79647ca8e35600a141 with471 web tests in an independent clone. It adds only the scoped provider/authentication/cache/snapshot contracts and their tests. It does not change memory models or messaging.

Apply with `git apply --check` before `git apply`. If already applied, verify with `git apply --reverse --check`. On a newer core review/rebase only missing behavior; the tested SHA is not a deployment pin. Keep the real-home I/O guard enabled; a linked worktree may still consult protected common-Git metadata, so use an independent neutral clone for compatibility tests.

The current interaction API is browser_exec/browser-harness, not the retired browser_navigate surface. The included companion targets the web provider registry independently of interaction.
