# steward

Personal work steward with a phone & desktop approval inbox.

Steward watches your work tools (Outlook, Teams, ServiceNow, GitHub, cloud alerts), drafts proposed replies or runs autonomous `@ai` tasks on your laptop, and sends them to a lightweight web inbox where you decide with one tap (**Yes**, **Note to steward**, **Investigate**, **Snooze**, **Ignore**, or **Terminal**).

**Core trust rule:** Your laptop is the only machine that holds work credentials, reads your messages, runs AI models, and sends replies. It dials **outbound** to the inbox over WebSocket (`WSS /api/ws`). The inbox server never connects into your laptop and only relays snapshots and button presses. Nothing goes out without your **Yes** (except one fixed `@ai` acknowledgement).

---

## Demo

https://github.com/user-attachments/assets/708396c7-8b6b-416d-9b74-f1fdf9ac180f

*Anonymized walkthrough: Steward checks Teams, ServiceNow, and GitHub Enterprise (`gh api`) to propose ready-to-send plans. Item `#1` posts to a ticket and replies in Teams with one tap; item `#2` (SSH host key verification) is revised from a quick note before replying.*

---

## How it works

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
        WorkDir["work/&lt;ref&gt;/<br/>(work run dirs)"]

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

### Safety at a glance

- **Read-only planning:** Planners run without send/draft/shell/file tools; prompts go over `stdin` and untrusted external text is delimited in `<<<UNTRUSTED>>>` blocks.
- **Probe-gated CLIs:** No model run starts unless the exact installed CLI version and config fingerprint passed `steward probe`.
- **At-most-once, verified sends:** Every **Yes** line is destination-checked against the item's own chat, mail, or ticket and recorded in `steward.db` (`yes_runs`) before sending.
- **Zero message text on server PVC:** Only login sessions and Web Push subscriptions are persisted on the server; open items live in ephemeral `mirror.db` and rebuild on reconnect.

---

## Local knowledge base (`~/brain`)

Steward plans and answers using a local-only, plain-Markdown git repo (`~/brain`, no remote, seeded from [brain-template/](./brain-template) via `steward brain init ~/brain`). Facts live in the layer loaded least often while still read when needed:

| Layer | Location | Loaded | Rule |
|---|---|---|---|
| **1. Identity** | `assistant/CLAUDE.md` | Every session (`~/.claude/` & `~/.copilot/`) | Under 200 lines |
| **2. Knowledge** | `index.md`, `projects/`, `systems/` | `index.md` first, then the relevant page | Lean `<name>.md` for work; provenance in `<name>.notes.md` |
| **3. Procedures** | `skills/` | Symlinked into Claude Code & Copilot CLI | Reusable workflows, scripts for deterministic parts |
| **4. Lessons** | `lessons.md` | Before coding, shared across assistants | Corrections given more than once |

Built on four agent-memory patterns (no vector store; full rules in [brain-template/MAINTAINING.md](./brain-template/MAINTAINING.md)):

- **Progressive disclosure & context discipline** ([Anthropic: context engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents), [Agent Skills](https://www.anthropic.com/engineering/equipping-agents-for-the-real-world-with-agent-skills), [agent memory](https://www.anthropic.com/research/components-of-agent-memory)) — smallest set of high-signal tokens, two-file page split, one writer per page.
- **Index-first Markdown wiki** ([Karpathy: LLM Wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)) — plain files, pointers over copies, grown from real use.
- **Lessons & offline consolidation** ([Google: ReasoningBank](https://research.google/blog/reasoningbank-enabling-agents-to-learn-from-experience/), [Always-On Memory Agent](https://github.com/GoogleCloudPlatform/generative-ai/tree/main/gemini/agents/always-on-memory-agent)) — `steward brain consolidate` distills recent sessions and `inbox/` notes into updates.
- **Human-gated self-updates** (adapted from [Hermes](https://www.turingpost.com/p/hermes)) — consolidation commits to a `consolidate/…` branch; nothing reaches `main` without review.

---

## Quick start

**Prerequisites:** Python 3.14, `uv`, and either `copilot` or `claude`. All work-tool integrations are optional per profile (`m365`, `gh`, `snow`, `pim`, `az`, `gcloud`).

```sh
# 1. Clone to ~/steward (systemd template runs from %h/steward) and install dependencies
git clone https://github.com/JersyJ/steward.git ~/steward
cd ~/steward && uv sync           # add `--extra pim` if you use `steward pim` / `steward morning`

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

# 5. Verify everything is wired up and start the daemon
uv run steward --profile ~/.config/steward/work.toml doctor
systemctl --user start steward@work.service
```

For multi-owner inbox server deployment (Kubernetes/k3s, Tailscale sharing, Web Push VAPID keys) and the `steward://` terminal URL handler, see [docs/deployment.md](./docs/deployment.md).

---

## Documentation

| Doc | Covers |
|---|---|
| [docs/architecture.md](./docs/architecture.md) | End-to-end sequence flow, data & storage map, `WSS /api/ws` protocol, safety model, known limits |
| [docs/deployment.md](./docs/deployment.md) | Multi-steward laptop setup, inbox server (k3s/Argo CD/Tailscale), Web Push VAPID, `steward://` handlers |
| [docs/reference.md](./docs/reference.md) | Full CLI commands and `STEWARD_*` / `STEWARD_INBOX_*` environment variable reference |
| [brain-template/MAINTAINING.md](./brain-template/MAINTAINING.md) | `~/brain` architecture, four-layer design, and consolidation rules |
| [PRODUCT.md](./PRODUCT.md) | Product principles, UX design, and capabilities |

---

## Development

```sh
uv sync
uvx prek@0.6.1 install          # pre-commit + commit-msg hooks (including steward leaks)
uvx prek@0.6.1 run --all-files  # ruff, codespell, gitleaks, steward leaks, ty, pytest
```

`steward leaks` refuses any commit or commit message containing personal names, addresses, domains, ids, chat refs, hosts, tenants or `private_words` from your profile.
