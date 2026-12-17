# steward

Personal work steward with a phone & desktop approval inbox.

Steward watches your work tools (Outlook, Teams, ServiceNow, GitHub, cloud alerts), drafts proposed replies or runs autonomous `@ai` tasks on your laptop, and sends them to a lightweight web inbox where you decide with one tap (**Yes**, **Note to steward**, **Investigate**, **Snooze**, **Ignore**, or **Terminal**).

**Core trust rule:** Your laptop is the only machine that holds work credentials, reads your messages, runs AI models, and sends replies. It dials **outbound** to the inbox over WebSocket (`WSS /api/ws`). The inbox server never connects into your laptop and only relays snapshots and button presses. Nothing goes out without your **Yes** (except one fixed `@ai` acknowledgement).

---

## Architecture

### System overview

```mermaid
flowchart LR
    subgraph Work["Work Services"]
        M365["Outlook & Teams<br/>(via Chrome CDP)"]
        SNOW["ServiceNow<br/>(via Chrome CDP)"]
        GH["GitHub / GHE"]
        Cloud["Azure / GCP<br/>(read-only)"]
        LLM["Copilot CLI /<br/>Claude Code"]
    end

    subgraph Laptop["Laptop (WSL / Linux) — one steward@.service per profile"]
        Profile["~/.config/steward/&lt;id&gt;.toml<br/>+ &lt;id&gt;.token (0600)"]
        Brain["~/brain<br/>(local git KB + skills)"]
        Daemon["steward --profile ... run<br/>(async daemon)"]
        Watch["steward watch<br/>(isolated subprocess)"]
        LocalDB[("steward.db<br/>SQLite WAL (0600)")]
        WorkDir["work/&lt;ref&gt;/<br/>(Claude workdirs)"]

        Profile -.-> Daemon
        Brain -.-> Daemon
        Daemon -->|"scheduled<br/>every N min"| Watch
        Watch <--> LocalDB
        Daemon <--> LocalDB
        Daemon --> WorkDir
    end

    subgraph Server["Inbox Server (k3s / Container) — Multi-Owner, Multi-Steward"]
        Accounts["accounts.toml<br/>(read-only SealedSecret)"]
        App["FastAPI + Uvicorn<br/>HTTP UI &amp; WSS /api/ws"]
        StateDB[("state.db (PVC, backed up)<br/>sessions + push subs ONLY")]
        MirrorDB[("mirror.db (tmpfs / emptyDir)<br/>items, presses, notices")]

        Accounts -.-> App
        App <--> StateDB
        App <--> MirrorDB
    end

    subgraph Client["Phone &amp; Desktop"]
        Browser["PWA / Browser<br/>(htmx, username+password)"]
        Push["Apple / Google / Mozilla<br/>Encrypted Web Push"]
    end

    Watch -->|"read-only"| M365
    Watch -->|"read-only"| GH
    Daemon -->|"read / work"| LLM
    Daemon -->|"on Yes only"| M365
    Daemon -->|"on Yes only"| SNOW
    Daemon -->|"alert reads"| Cloud

    Daemon ==>|"outbound WSS /api/ws<br/>(Bearer token per steward)"| App
    App -->|"HTTPS"| Browser
    App -->|"encrypted push"| Push
    Push --> Browser
```

### End-to-end item flow

```mermaid
sequenceDiagram
    autonumber
    participant W as steward watch (subprocess)
    participant DB as Local steward.db (WAL)
    participant D as steward run (daemon)
    participant S as Inbox Server (FastAPI)
    participant U as Phone / Desktop

    D->>W: Spawn check (profile [hours] schedule)
    W->>DB: Single-TX commit (items, seen_keys, notices, heartbeat)
    W-->>D: Exit 0
    D->>S: items.sync (delta over WSS)
    D->>D: Background read-only Copilot/Claude planner (<= 8 items)
    D->>DB: Store plan
    D->>S: item.upsert (plan attached)
    S-->>U: Encrypted Web Push ("Steward (Work): 1 new · #7 · ...")
    U->>S: POST /press (Yes, optional edited text)
    S->>D: press.dispatch (instant over WSS)
    D->>DB: Record yes_runs(plan_id PK) + sent_log pre-marker
    D->>D: Send via m365 / snow (destination verified)
    D->>DB: Update outcomes + outbox
    D->>S: press.result + item.upsert
    S->>D: ack (press_ids)
    D->>DB: Clear outbox
```

### Data & storage map

| Store | Location | Contents | Backed up? | Leaves laptop? |
|---|---|---|---|---|
| **Profile & token** | `~/.config/steward/<id>.toml`, `<id>.token` (`0600`) | Owner info, watched chats/mailboxes/alerts, schedule, inbox WSS URL, bearer token | Local only | Token sent only to your inbox server |
| **Knowledge base** | `~/brain` (local git, no remote) | Notes, product pages, skills, lessons, assistant instructions | Local only | Only as context inside model prompts |
| **Local state DB** | `~/.local/state/steward/<id>/steward.db` (`0600`, WAL) | Watch cursors/sources/items/answers/notices/`watch_lease`, plans, `yes_runs`, `work_runs`, sessions, `sent_log`, `model_runs`, `probes`, `outbox` | Local only | Open items, plans & notices mirror to inbox |
| **Work folders** | `~/.local/state/steward/<id>/work/<ref>/` | Working directories for `@ai` and alert Claude Code runs (pruned after 30 days) | Local only | Only branches/draft PRs pushed by work runs |
| **CLI sessions** | `~/.claude/`, `~/.copilot/` | Interactive & resumed CLI session transcripts | Local only | No |
| **Server durable DB** | `STEWARD_INBOX_STATE_DB` (`/data/state.db`) | Per-user `user_sessions` and Web Push `subscriptions` — **zero message text** | **Yes** (PVC) | Off laptop |
| **Server mirror DB** | `STEWARD_INBOX_MIRROR_DB` (`/tmp/steward-mirror.db`) | Live `steward_status`, `items`, `presses`, `notices`, `announced`, `awaiting` keyed by `steward_id` | **No** (ephemeral) | Rebuilt automatically on WS `hello` |

---

## Quick start

### 1. Laptop setup

**Prerequisites:** Python 3.14, `uv`, and either `copilot` or `claude`. All work-tool integrations are optional and configured per profile: `m365` (`[tools].m365_enabled`), `gh` (`[github].login`), `snow` (`[tools].snow_instance`), `pim` (`uv sync --extra pim`), `az`, and `gcloud`. Sign in to the CLIs you enable once.

```sh
# 1. Clone to ~/steward (systemd template runs from %h/steward) and install dependencies
git clone https://github.com/JersyJ/steward.git ~/steward
cd ~/steward && uv sync           # add `--extra pim` if you use `steward pim` / `steward morning` PIM activation

# 2. Create a profile and a bearer token
mkdir -p ~/.config/steward
cp profile.example.toml ~/.config/steward/work.toml
uv run steward make-token
# Save the raw token to ~/.config/steward/work.token (chmod 600)
# Put the sha256:... token_hash into the server's accounts.toml

# 3. Initialize your local brain (skip if you already have ~/brain)
uv run steward --profile ~/.config/steward/work.toml brain init ~/brain

# 4. Link brain skills/agents into Claude & Copilot and enable steward@work.service
uv run steward --profile ~/.config/steward/work.toml setup --yes

# 5. Verify everything is wired up
uv run steward --profile ~/.config/steward/work.toml doctor

# 6. Start the daemon
systemctl --user start steward@work.service
```

To run a second steward on the same laptop (e.g. `personal`), create `~/.config/steward/personal.toml` + `personal.token` with `[steward] id = "personal"` and run `systemctl --user enable --now steward@personal.service`.

Add the interactive ask-rules from `deploy/claude/settings.example.json` to `~/.claude/settings.json` and your MCP servers from `deploy/claude/mcp.example.json` to `~/.claude.json`.

### 2. Inbox server setup (multi-owner, GitOps-ready)

Create `accounts.toml` (see `accounts.example.toml`) with one `[users.<username>]` block per owner and one `[users.<username>.stewards.<slug>]` block per laptop/profile:

```sh
uv run steward hash-password   # scrypt hash for [users.<id>].password_hash
uv run steward make-token      # bearer token for laptop + sha256 hash for token_hash
```

In Kubernetes (e.g. k3s + Argo CD):
- Mount `accounts.toml` read-only from a `SealedSecret` at `/etc/steward/accounts.toml` (hot-reloaded automatically on file change — no pod restart required when adding users/stewards or rotating hashes).
- Mount a small backed-up PVC at `/data` (`STEWARD_INBOX_STATE_DB=/data/state.db` — contains zero message text).
- Mount an `emptyDir` (`medium: Memory`) at `/tmp` (`STEWARD_INBOX_MIRROR_DB=/tmp/steward-mirror.db`).
- Set `terminationGracePeriodSeconds: 15` (the container runs uvicorn with `--timeout-graceful-shutdown 10`).
- **Sharing with colleagues over Tailscale:** expose the Steward Service as its own Tailscale node (e.g. via the Tailscale Kubernetes Operator) and share only that node via Tailscale Node Sharing or an ACL grant on TCP 443. Colleagues get isolated username/password logins and zero access to other homelab services.

Optional Web Push (VAPID key pair — set all three `STEWARD_INBOX_VAPID_*` vars or none):

```sh
uv run python -c 'import base64, sys; from cryptography.hazmat.primitives.asymmetric import ec; from cryptography.hazmat.primitives import serialization as s
key = ec.generate_private_key(ec.SECP256R1()); b = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
print("STEWARD_INBOX_VAPID_PUBLIC_KEY=" + b(key.public_key().public_bytes(s.Encoding.X962, s.PublicFormat.UncompressedPoint)))
print("STEWARD_INBOX_VAPID_PRIVATE_KEY=" + b(key.private_numbers().private_value.to_bytes(32, "big")), file=sys.stderr)'
```

### 3. Open in terminal (`steward://` URL handler)

Clicking **Terminal** (`O`) opens `steward://continue?steward=<slug>&item=<item_id>` in your login shell:
- **Windows (WSL):** install `deploy/windows/steward-url.ps1` with `@DISTRO@` and `@STEWARD@` substituted and register the `steward:` URL protocol in HKCU.
- **Linux desktop:** install a `steward-url.desktop` handler for `x-scheme-handler/steward` running `Exec=<path>/steward open %u` with `Terminal=true`.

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

## Safety model

### Model run modes

| Mode | Used for | Allowed | Blocked |
|---|---|---|---|
| **read** | Planner, notes to steward, Investigate | `m365` & `snow` read tools (`snow --read-only`), skills, web fetch to `STEWARD_WEB_DOMAINS` (`docs.github.com`, `learn.microsoft.com`) | All send & draft tools (not loaded), shell, file tools, all other websites |
| **work** | `@ai` requests, alert investigations | Copilot CLI (`--plugin-dir` external `preToolUse` `steward.workgate` hook + `--deny-tool`) or optional Claude Code (`--permission-mode auto`) inside `work/<ref>/` | All `m365`/`snow` sends, PR merge/ready/workflow dispatch, push to `main`, `tofu`/`terraform` apply, mutating `kubectl`/`helm`/`az`/`gcloud`/`aws` verbs, PIM activation, editing `~/steward`, `steward.db*`, `~/.config`, `~/.claude`, `~/.copilot` |

### Hard invariants

- **Probe gating & stdin prompts:** No model run starts unless the exact installed CLI version and config fingerprint passed `steward probe` in `probes`. If the CLI version changes mid-run or reports any unexpected tool, the output is discarded. Prompts are always passed via `stdin` (never CLI `argv`), keeping private message text out of process listings (`ps` / `/proc`).
- **Structured CLI parsing:** All `m365` reads (`mail list/read/thread`, `teams digest/read`, `calendar list`) use `--json` so message text cannot spoof headers or delimiters.
- **At-most-once sends:** `yes_runs(plan_id PK)` is committed to `steward.db` before the first send executes and updated before/after each line; `work_runs(message_ref PK)` is claimed atomically before posting the `@ai` acknowledgement.
- **Destination allowlisting:** Every `Yes` line must match the stored plan's destination and belong to the item's own chat (`c:`), mail (`m:`), or referenced ticket (`INC…`/`RITM…`).
- **Loop & injection defense:** All external messages are wrapped in `<<<UNTRUSTED>>>` markers. Teams posts are normalized and recorded in `sent_log` before sending, and `@ai` (including HTML entities, full-width `@`, invisible Unicode, and Markdown tricks) is defused to `@ ai` so the steward can never trigger itself.
- **Rate limits:** Separate hourly/daily limits stored in `steward.db` (`model_runs`): 30/h & 150/day for planning, 10/h & 40/day for Investigate, notes, alerts, and `@ai` runs.

---

## WebSocket protocol (`WSS /api/ws`)

The laptop always opens the connection with `Authorization: Bearer <token>`, 25 s protocol pings / 10 s pong timeout, exponential backoff reconnect, and **last-connection-wins** replacement per `steward_id` on laptop wake.

| Direction | Frame `type` | Purpose |
|---|---|---|
| Laptop → Server | `hello` | Full snapshot on every connect/reconnect (`worker_id`, `items`, `notices`, `checked`, `holding`, `results` from `outbox`) |
| Laptop → Server | `items.sync` | Replaces this steward's open item list (after Watch finishes or Ignore/Snooze completes) |
| Laptop → Server | `item.upsert` | Updates a single item in place (plan ready, revised plan, work run state) |
| Laptop → Server | `notices.sync` | Updates upkeep/Watch notices while preserving browser dismissals |
| Laptop → Server | `press.result` | Reports outcome of a finished press immediately |
| Server → Laptop | `press.dispatch` | Pushes a queued button press the instant the user clicks it (or right after `hello`) |
| Server → Laptop | `ack` | Confirms persistence of frames and `press_ids` so the laptop clears `outbox` |

If a steward stays disconnected past `STEWARD_INBOX_OFFLINE_PUSH_MINUTES` during working hours (Mon–Fri 08:00–18:00 in the steward's timezone), the server sends one offline Web Push alert to that steward's owner.

---

## Configuration reference

### Laptop (`profile.toml` + `STEWARD_*` env overrides)

Personal and per-steward configuration lives in `~/.config/steward/<id>.toml` (see `profile.example.toml` for every section: `[steward]`, `[tools]`, `[owner]`, `[brain]`, `[github]`, `[mail]`, `[mailbox]`, `[alerts]`, `[requests]`, `[hours]`, `[pim]`). Environment variables override profile/default values:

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

---

## Known limits

- **Work-run sandbox boundary:** Deny rules and `steward.workgate` block known dangerous verbs and sends, but cannot inspect arbitrary scripts or `curl` calls — Claude Code auto mode is the secondary guard; keep branch protection with required reviews on `main`.
- **Untrusted work folders:** After a work run finishes, `work/<ref>/` may contain untrusted `.git/config`, hooks, or `.claude/` files; inspect them before running git or opening a normal session there.
- **WSL lifecycle:** The daemon runs only while WSL is active; when WSL stops during working hours, the inbox flags the steward offline and sends a Web Push alert.
- **Work-mode probe fingerprint:** Covers CLI version and argv/hooks, not changes inside your personal `~/.claude/` settings or plugins.
- **Bundled multi-sender mailbox items & bare mentions:** A bundled mailbox thread with multiple senders gets no auto-mail action (unclear recipient), and a Teams mention without a `[c:...]` chat ref gets a suggested reply in `note` only.

---

## Development

```sh
uv sync
uvx prek@0.6.1 install          # pre-commit + commit-msg hooks (including steward leaks)
uvx prek@0.6.1 run --all-files  # ruff, codespell, gitleaks, steward leaks, ty, pytest
```

`steward leaks` refuses any commit or commit message containing personal names, addresses, domains, ids, chat refs, hosts, tenants or `private_words` from your profile.
