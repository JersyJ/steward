# Deployment & client setup

Detailed setup for running multiple stewards per laptop, hosting the multi-owner inbox server, enabling Web Push, and registering the `steward://` terminal URL handler. For the basic laptop quick start, see [README.md](../README.md).

---

## Laptop extras

### Running multiple stewards on one laptop

To run a second steward on the same laptop (for example `personal`), create `~/.config/steward/personal.toml` + `personal.token` with `[steward] id = "personal"` and run:

```sh
systemctl --user enable --now steward@personal.service
```

### Interactive CLI hooks & MCP servers (optional)

If you use Claude Code interactively alongside Steward, add the ask-rules from [deploy/claude/settings.example.json](../deploy/claude/settings.example.json) to `~/.claude/settings.json` and your MCP servers from [deploy/claude/mcp.example.json](../deploy/claude/mcp.example.json) to `~/.claude.json`.

---

## Inbox server setup (multi-owner, GitOps-ready)

Create `accounts.toml` (see [accounts.example.toml](../accounts.example.toml)) with one `[users.<username>]` block per owner and one `[users.<username>.stewards.<slug>]` block per laptop/profile:

```sh
uv run steward hash-password   # scrypt hash for [users.<id>].password_hash
uv run steward make-token      # bearer token for laptop + sha256 hash for token_hash
```

### Kubernetes / container deployment (e.g. k3s + Argo CD)

- **Accounts:** Mount `accounts.toml` read-only from a `SealedSecret` at `/etc/steward/accounts.toml` (hot-reloaded automatically on file change — no pod restart required when adding users/stewards or rotating hashes).
- **Durable state:** Mount a small backed-up PVC at `/data` (`STEWARD_INBOX_STATE_DB=/data/state.db` — stores only user session generations and Web Push subscriptions, zero message text).
- **Ephemeral mirror:** Mount an `emptyDir` (`medium: Memory`) at `/tmp` (`STEWARD_INBOX_MIRROR_DB=/tmp/steward-mirror.db`).
- **Graceful shutdown:** Set `terminationGracePeriodSeconds: 15` (the container runs uvicorn with `--timeout-graceful-shutdown 10`).
- **Sharing with colleagues over Tailscale:** Expose the Steward Service as its own Tailscale node (e.g. via the Tailscale Kubernetes Operator) and share only that node via Tailscale Node Sharing or an ACL grant on TCP 443. Colleagues get isolated username/password logins and zero access to other homelab services.

### Optional Web Push (VAPID keys)

Generate a P-256 VAPID key pair and set all three `STEWARD_INBOX_VAPID_*` environment variables (or leave all three unset to disable push notifications):

```sh
uv run python -c 'import base64, sys; from cryptography.hazmat.primitives.asymmetric import ec; from cryptography.hazmat.primitives import serialization as s
key = ec.generate_private_key(ec.SECP256R1()); b = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
print("STEWARD_INBOX_VAPID_PUBLIC_KEY=" + b(key.public_key().public_bytes(s.Encoding.X962, s.PublicFormat.UncompressedPoint)))
print("STEWARD_INBOX_VAPID_PRIVATE_KEY=" + b(key.private_numbers().private_value.to_bytes(32, "big")), file=sys.stderr)'
```

---

## Open in terminal (`steward://` URL handler)

Clicking **Terminal** (`O`) on an item opens `steward://continue?steward=<slug>&item=<item_id>` in your login shell:

- **Windows (WSL):** Install [deploy/windows/steward-url.ps1](../deploy/windows/steward-url.ps1) with `@DISTRO@` and `@STEWARD@` substituted and register the `steward:` URL protocol under `HKCU\Software\Classes\steward`.
- **Linux desktop:** Install a `steward-url.desktop` handler for `x-scheme-handler/steward` running `Exec=<path>/steward open %u` with `Terminal=true`.
