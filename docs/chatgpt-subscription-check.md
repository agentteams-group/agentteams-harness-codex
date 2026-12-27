# ChatGPT device authorization check

## Scope

A disposable Linux ARM64 container ran the private account supervisor and a
single unprivileged test bridge. The account and member homes were separate
temporary filesystems. The host Codex login was never mounted. The bridge
requested one short answer through the App Server using ephemeral ChatGPT
authentication. No API key, gateway inference endpoint or user prompt from
Matrix was involved.

| Component | Observed result |
| --- | --- |
| Previous 0.143.0 | Login succeeded. Five models appeared. The default gpt-5.5, gpt-5.4-mini and gpt-5.3-codex returned model_not_found. The official CLI also rejected its default model directly. |
| Official 0.180.0 | Login succeeded. Nine models appeared. The App Server accepted gpt-6.3-astra, the turn context recorded that exact model and the final answer matched OK. |
| Cleanup | Both login checks returned signed out after logout. No auth file remained in either home and the disposable containers were removed. |

A catalog entry alone does not establish inference permission. The two runs
used separate authorizations. The difference does not establish that version
was the only variable.

## Limits

The 0.180.0 probe used the official CLI's app-server command via
`tests/official_app_server.sh`. It did not exercise the five custom Rust patches,
the complete Matrix task flow or the packaged Dashboard. Do not replace the
patched server with the probe wrapper in a production image. The live check
requires explicit account owner participation and consumes subscription usage.

## 0.180.0 migration checks

All five patches applied in Dockerfile order to the exact release commit
`cc8ab2ea5654c15673ca3095fee461c88429a0c3`. On Apple Silicon, Rust 1.100.0
checked the patched server and test code using the locked V8 revision as a
local checkout, the verified macOS binding and `RUSTY_V8_SKIP_DOWNLOAD=1`.
Both commands passed. Two unused imports in upstream session tests emitted
warnings. Neither command links binaries or executes Rust tests.

```sh
cargo check --locked -p codex-app-server --bin codex-app-server
cargo check --locked -p codex-core -p codex-otel --lib --profile test
```

The Python suite passed with the matching Core worktree (291 tests and
60 subtests). A network-isolated Linux container using the unmodified 0.180.0
server passed native input persistence, tool allow/deny and Manager steer/stop
against a local Responses fixture. Worker steer and stop did not pass with
that unmodified server. The managed Worker requires the patched active-turn
receipt. Keep the receipt check enabled.

## Patched Linux ARM64 check

The local ARM64 check compiled the patched App Server with Rust 1.99.1 and
the pinned Linux V8 artifacts. The runtime reused an existing Debian 12 image
layer, with the CLI, server, Harness, transport and TeamHarness assets replaced.
This check does not cover a clean release build or other architectures.

The 0.180.0 task runner emits `session_task.run` from
`codex_core::tasks::worker`. Keep that span in the trace filter so model and
tool observations retain the caller's trace ID. The request boundary is now
`op.dispatch.turn_input`. Both capture modes passed the native trace fixture.

The managed Worker, Leader and Manager all passed the in-flight supplement and
stop fixtures. The Matrix checks use run-scoped Dashboard controls. A supplement
must preserve the running tool and link the original run's completion to the
reply to the supplement. A stop must interrupt the command before its final
side effect, even after its original deadline.

The gateway check uses a separate Qwen account. It cannot certify Astra against
the patched binary. Repeat authenticated Astra inference on a release build only
with an account owner's participation.

## Offline and live fixtures

Run `bash tests/subscription_offline.sh IMAGE` against a local Python 3.11 Codex
Harness image to check signed-out behavior and Linux peer restrictions without
a network or account. The live fixture waits for an explicit trigger file
`/run/at-infer` and reports only a result classification. Never print the
challenge, login files or raw App Server errors to logs or chat.
