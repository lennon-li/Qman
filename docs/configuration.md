# Local configuration

Qman loads one profile file per CLI invocation. Selection order is `--config PATH`, `QMAN_CONFIG`, then `$XDG_CONFIG_HOME/qman/config.toml` or `~/.config/qman/config.toml`. Relative paths in the file resolve beside that file. `~/` refers to the current user's home. Keep this file private when it contains paths or login names.

## Profiles

Each `[[profiles]]` entry has a unique `id` and a `provider`. Optional `aliases` are alternate selectors. Results and SQLite bindings use the primary `id`. Use only local executable and SDK paths you trust.

| Provider | Configuration | Live behavior |
|---|---|---|
| `codex` | `home`, optional `executable` and `expected_login` | Qman checks the reviewed Codex 0.163.0 Linux x86-64 binary digest and checks the native identity around the read. An executable override still uses that digest check. The default executable path is the native standalone package under `~/.codex/packages/standalone/releases`. |
| `copilot` | `executable`, `expected_login`, optional `home` and `sdk` | Uses Node, the selected Copilot CLI, and its version-matched local SDK. Supported CLI versions are 1.0.96, 1.0.103, 1.0.105, 1.0.112, 1.0.114, and 1.0.121. The SDK default is the user's Linux x64 Copilot SDK cache. Qman checks the configured GitHub login before and after collection. |
| `claude` | optional `home`, default `~/.claude` | Reads the existing Claude Code OAuth usage meter over HTTPS without refreshing the credential. The endpoint is undocumented and the account binding is unverified. |
| `agy` | `executable`, optional `home` | Calls the configured client with `usage --json`. The JSON quota envelope from Antigravity CLI 1.5.25 is covered by the collector. Readings are client-reported, with unverified account binding. |

Qman runs live collectors only for configured profiles. Configure native sign-in separately for each profile. Qman neither initiates sign-in nor sends inference prompts. The credential stays in the native client's local storage. Keep timeouts bounded with `--deadline` and `--provider-timeout`.

## Existing databases

Set each profile `id` to its existing SQLite account ID. Keep the same native home and login for previously bound Codex accounts. Pass your existing database with `--db` or `QMAN_DB`. Cached lookups discover recorded IDs, even when a live profile is absent. Strict live reads do not open the database.

For a new Codex ledger binding, initialize the target database and run `qman --db PATH codex collect --profile ID --bind --allow-managed-refresh` after approving native renewal. Existing bindings retain their prior provider identity checks and require only `codex collect --profile ID` with consent.

## Owner-reported plans

Use `[[account_plan_facts]]` only for a configured profile and keep it in private configuration. Qman currently supports weekly academic windows and monthly AI-credit plan facts. Owner facts annotate the native windows without replacing them or asserting account-balance verification. A pricing-catalog override cannot change account-plan annotations.

```toml
[[account_plan_facts]]
provider = "codex"
profile = "work-codex"
plan_kind = "academic_research"
reset_windows = [{window = "weekly", duration_minutes = 10080}]
five_hour_window = false
source = "owner_reported"
confirmed_on = "2026-01-01"
provider_verified = false
```
