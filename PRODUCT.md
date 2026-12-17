# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

Technical operators (platform / cloud engineers handling GitHub, ServiceNow tickets, Teams, mail, and cloud
alerts). Multiple owners can share one inbox server (`accounts.toml`), and each owner can connect multiple
stewards (for example `work` and `personal`), so labels stay clear without private shorthand. Operators know
refs (`c:`, `p:`, `m:`), ticket numbers (`INC`, `RITM`), GitHub logins, and agent CLIs.

Used in two situations: on the phone, away from the laptop, deciding quickly what happens to new work; and
in a desktop browser next to a terminal, where an item opens directly in a Copilot CLI or Claude Code
session via `steward://continue`.

## Product Purpose

The Steward inbox shows the work Steward Watch found (Teams chats and mentions, the support mailbox, the
operator's own inbox, alerts, `@ai` requests, GitHub, and deployment items) with the steward's plan for each,
and lets the operator decide with one tap: **Yes** (run the plan; for an alert, the read-only
investigation), **Note to steward** (Investigate, a preset, or a custom instruction that replaces the plan with
a revised one), **Snooze**, **Ignore**, **Copy**, or **Terminal** (`steward://continue`). The laptop does all
reading, planning, and sending; the inbox is the live relay between phone and desktop.

Success: the operator can tell in seconds what an item is, what the steward suggests, and exactly what Yes
will do, and can inspect the original messages when the summary is not enough.

## Positioning

The laptop daemon plans each batch of new items with one read-only agent run (Copilot CLI by default, or
Claude Code), using the operator's local knowledge base, skills, and read-only lookups, so a plan is often
ready to send as written. The inbox is the decision point for that steward, not a general chat client.

## Operating Context

- Each laptop runs one async daemon (`steward --profile <path> run`, via `steward@.service`) backed by a local
  SQLite WAL database (`steward.db`), spawning isolated `steward watch` subprocesses on the profile's schedule.
- The laptop dials **outbound** to the inbox over WebSocket (`WSS /api/ws`) with a per-steward Bearer token;
  the inbox pushes button presses instantly (`press.dispatch`) and sends Web Push alerts for new items or
  when a steward goes offline during working hours.
- The inbox runs on a small Kubernetes / container host behind HTTPS (for example Traefik + Tailscale) with
  username/password (`scrypt`) authentication, hot-reloaded `accounts.toml`, a small backed-up durable DB
  (`state.db`: sessions and push subscriptions only — zero message text), and an ephemeral in-memory mirror
  DB (`mirror.db`).
- Text from other people (mails, chats, tickets) is untrusted data and is always shown as such.

## Capabilities and Constraints

- A plan has a summary (`about`), the steward's note, and up to six "On Yes" lines: each names its kind (send
  to Teams, reply to mail, save a mail draft, post to a ticket), its real destination, and the full text.
- Lines go only to the item's own chat or mail, or to a ticket the item names; the laptop re-checks this
  before sending.
- **Yes sends at once**: no second confirmation, so the item shows exactly what will be sent and where
  before the tap, and each line's outcome after it. A plan runs at most once (`yes_runs(plan_id PK)`);
  doing more requires a note for a new plan.
- The operator may edit a line's text or uncheck **Include** to skip a line before Yes; edited text is sent
  as written and logged in `steward.db`.
- One busy press per item: queued, running, then done or failed.
- Raw messages, Investigate results, work-run reports, and refs sit in detail tabs, closed by default; on a
  wide desktop they open in a side column.
- Item text is untrusted and escaped; no script runs from item content. Plans render a safe Markdown subset
  for Teams and mail lines and plain text for tickets.
- Technical: FastAPI, Jinja2, htmx (vendored), one compact CSS file, one small script, CSP `'self'`, no
  frontend build step.
- An alert shows its posts and has one fixed line: a read-only investigation on the laptop that sends
  nothing.
- A compact, dismissible notices strip above the list shows Steward Watch's morning/evening summaries and
  problems (failed source, expired login, crash); dismissals persist per user.
- After a Yes, a note to the steward lists which lines already went out, so a revised plan does not repeat
  them.

## Product Principles

1. The decision comes first: what it is, what the steward suggests, what Yes does.
2. Never ambiguous about sending: what goes out, to whom, is visible before the tap.
3. The agent's words and other people's words are always visibly different.
4. Detail on demand: raw messages and gathered context are one click away, never in the way.
5. The same state and responsive layout across phone and desktop, with multi-steward filtering when an owner
   connects more than one steward.

## Design

Dark only, Tokyo Night palette, with green for Done, blue for Running, orange for Needs you, and red for
failures. A thin notices strip sits above the list, with a coloured kind badge. The list is grouped into
Needs you, Running, and Done. The item view puts the summary first, then the On Yes lines, then one row of
buttons on desktop, with visible keyboard shortcuts.

## Accessibility & Inclusion

Touch targets sized for a phone used one-handed; text readable without zoom; every shortcut also has a
visible button.
