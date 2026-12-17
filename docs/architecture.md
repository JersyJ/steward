# Architecture & safety model

Deep dive into Steward's item lifecycle, data boundaries, WebSocket protocol, safety invariants, and known limits. For the high-level system overview, see [README.md](../README.md).

---

## End-to-end item flow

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

---

## Data & storage map

| Store | Location | Contents | Backed up? | Leaves laptop? |
|---|---|---|---|---|
| **Profile & token** | `~/.config/steward/<id>.toml`, `<id>.token` (`0600`) | Owner info, watched chats/mailboxes/alerts, schedule, inbox WSS URL, bearer token | Local only | Token sent only to your inbox server |
| **Knowledge base** | `~/brain` (local git, no remote) | Notes, product pages, skills, lessons, assistant instructions | Local only | Only as context inside model prompts |
| **Local state DB** | `~/.local/state/steward/<id>/steward.db` (`0600`, WAL) | Watch cursors/sources/items/answers/notices/`watch_lease`, plans, `yes_runs`, `work_runs`, sessions, `sent_log`, `model_runs`, `probes`, `outbox` | Local only | Open items, plans & notices mirror to inbox |
| **Work folders** | `~/.local/state/steward/<id>/work/<ref>/` | Working directories for `@ai` and alert work runs (pruned after 30 days) | Local only | Only branches/draft PRs pushed by work runs |
| **CLI sessions** | `~/.claude/`, `~/.copilot/` | Interactive & resumed CLI session transcripts | Local only | No |
| **Server durable DB** | `STEWARD_INBOX_STATE_DB` (`/data/state.db`) | Per-user `user_sessions` and Web Push `subscriptions` — **zero message text** | **Yes** (PVC) | Off laptop |
| **Server mirror DB** | `STEWARD_INBOX_MIRROR_DB` (`/tmp/steward-mirror.db`) | Live `steward_status`, `items`, `presses`, `notices`, `announced`, `awaiting` keyed by `steward_id` | **No** (ephemeral) | Rebuilt automatically on WS `hello` |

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

## Known limits

- **Work-run sandbox boundary:** Deny rules and `steward.workgate` block known dangerous verbs and sends, but cannot inspect arbitrary scripts or `curl` calls — keep branch protection with required reviews on `main`.
- **Untrusted work folders:** After a work run finishes, `work/<ref>/` may contain untrusted `.git/config`, hooks, or `.claude/` files; inspect them before running git or opening a normal session there.
- **WSL lifecycle:** The daemon runs only while WSL is active; when WSL stops during working hours, the inbox flags the steward offline and sends a Web Push alert.
- **Work-mode probe fingerprint:** Covers CLI version and argv/hooks, not changes inside your personal `~/.claude/` settings or plugins.
- **Bundled multi-sender mailbox items & bare mentions:** A bundled mailbox thread with multiple senders gets no auto-mail action (unclear recipient), and a Teams mention without a `[c:...]` chat ref gets a suggested reply in `note` only.
