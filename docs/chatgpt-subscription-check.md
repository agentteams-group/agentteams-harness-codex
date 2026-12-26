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

Run `bash tests/subscription_offline.sh IMAGE` against a local Python 3.11 Codex
Harness image to check signed-out behavior and Linux peer restrictions without
a network or account. The live fixture waits for an explicit trigger file
`/run/at-infer` and reports only a result classification. Never print the
challenge, login files or raw App Server errors to logs or chat.
