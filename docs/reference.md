# Commands & configuration reference

Complete CLI command listing and environment variable reference for both the laptop daemon and the inbox server.

---

## Commands

Every command accepts `-p / --profile <path>` (or `STEWARD_PROFILE`, default `~/.config/steward/profile.toml`).

| Command | Purpose |
|---|---|
| `steward run [--no-watch]` | Run the unified async daemon (scheduled Watch subprocesses, planning, WebSocket sync, presses, upkeep) |
| `steward watch [cmd]` | Run one check, or `open`, `find`, `sent`, `answer`, `snooze`, `mute`, `unmute`, `mutes`, `away` |
| `steward probe [--runner ...] [--mode ...]` | Verify headless CLIs expose only allowed tools and refuse sends; record results in `steward.db` |
| `steward continue [--steward <slug>] <item_id>` | Resume or start an item's interactive CLI session in your terminal |
| `steward open <steward://url>` | URL-handler entry point; validates link and execs `steward continue` in your login shell |
| `steward setup [--yes]` | Link brain identity/skills/agents and `steward@.service`; enable `steward@<id>.service` |
| `steward doctor` | Read-only check of profile, CLIs, `gh` auth, brain, symlinks, systemd unit and inbox config |
| `steward morning [--no-pim]` | Load SSH signing key, check `gcloud`, activate morning PIM groups (requires `--extra pim`), check `m365` sign-in |
| `steward pim status\|list\|activate` | Inspect and activate Microsoft Entra PIM roles defined in the profile (requires `uv sync --extra pim`) |
| `steward brain init\|consolidate\|history\|repos` | Manage your local `~/brain` knowledge base |
| `steward leaks [--all-files] [files...]` | Pre-commit / commit-msg scan blocking personal words from your profile |
| `steward hash-password` / `steward make-token` | Generate scrypt password hashes and steward bearer tokens + `sha256` hashes for `accounts.toml` |

---

## Configuration reference

### Laptop (`profile.toml` + `STEWARD_*` env overrides)

Personal and per-steward configuration lives in `~/.config/steward/<id>.toml` (see [profile.example.toml](../profile.example.toml) for every section: `[steward]`, `[tools]`, `[owner]`, `[brain]`, `[github]`, `[mail]`, `[mailbox]`, `[alerts]`, `[requests]`, `[hours]`, `[pim]`). Environment variables override profile/default values:

| Variable | Default |
|---|---|
| `STEWARD_PROFILE` | `~/.config/steward/profile.toml` (overridden by `--profile`) |
| `STEWARD_STATE` | `[steward].state_dir` or `~/.local/state/steward/<steward.id>` |
| `STEWARD_WORKDIR` | `[brain].path` (`~/brain`) |
| `STEWARD_RUNNER` | `[tools].runner` or `copilot` (`copilot` \| `claude`) |
| `STEWARD_WORK_RUNNER` | `[tools].work_runner` or `copilot` (`copilot` \| `claude`) |
| `SNOW_INSTANCE` / `STEWARD_SNOW_INSTANCE` | `[tools].snow_instance` (optional) |
| `STEWARD_SNOW`, `STEWARD_SNOW_CONFIG`, `STEWARD_M365` | `~/.local/bin/snow`, none, `~/m365-cli/.venv/bin/m365` |
| `STEWARD_CLAUDE`, `STEWARD_COPILOT`, `STEWARD_COPILOT_HOME` | `~/.local/bin/claude`, `~/.local/bin/copilot`, `~/.copilot` |
| `STEWARD_WEB_DOMAINS` | `docs.github.com,learn.microsoft.com` |
| `STEWARD_TIMEOUT`, `STEWARD_MAX_TURNS` | `600` s, `30` turns |
| `STEWARD_WORK_TIMEOUT`, `STEWARD_WORK_TURNS` | `3600` s, `200` turns |
| `STEWARD_RUNS_PER_HOUR`, `STEWARD_RUNS_PER_DAY` | `10`, `40` |
| `STEWARD_PLANS_PER_HOUR`, `STEWARD_PLANS_PER_DAY` | `30`, `150` |
| `STEWARD_LOG_LEVEL` | `INFO` |

### Server (`STEWARD_INBOX_*` env vars)

| Variable | Default |
|---|---|
| `STEWARD_INBOX_ORIGIN` | **required** (e.g. `https://steward.example.com`) |
| `STEWARD_INBOX_SESSION_SECRET` | **required** (≥ 32 chars) |
| `STEWARD_INBOX_ACCOUNTS_FILE` | `/etc/steward/accounts.toml` |
| `STEWARD_INBOX_STATE_DB` | `/data/state.db` |
| `STEWARD_INBOX_MIRROR_DB` | `/tmp/steward-mirror.db` |
| `STEWARD_INBOX_PRESS_LIFETIME` | `600` s |
| `STEWARD_INBOX_RUN_LIFETIME` | `1200` s |
| `STEWARD_INBOX_OFFLINE_PUSH_MINUTES` | `15` min (`0` disables offline alerts) |
| `STEWARD_INBOX_SESSION_DAYS` | `30` days |
| `STEWARD_INBOX_VAPID_PRIVATE_KEY`, `_PUBLIC_KEY`, `_SUBJECT` | optional (all three or none) |
