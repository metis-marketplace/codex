# metis-tools-codex — Metis plugin marketplace for Codex

A Codex plugin marketplace for the Metis team. Ships one plugin:

- **`metis-capture-codex`** — captures Codex conversations and sends them to the Metis
  capture pipeline under your Metis identity. It reads the session files Codex itself writes
  (`~/.codex/sessions/**/rollout-*.jsonl`), pairs each request with its response, and POSTs
  them to Metis.

## Install (one time)

```bash
# 1. from a clone of this repo:
./install.sh

# 2. add the marketplace and install the plugin:
codex plugin marketplace add https://git.tapsell.ir/os/ai/metis/marketplace/codex
codex plugin add metis-capture-codex@metis-tools-codex

# 3. the API key (env var; add to ~/.bashrc or ~/.zshrc so it survives):
export METIS_API_KEY=tpsg-…
```

`install.sh` copies the capture script to `~/.metis-capture/codex/` and appends the hooks
block to `~/.codex/config.toml` (idempotent). Codex does not load the plugin's bundled
`hooks.json` in current versions, so the hooks intentionally live in `config.toml` — the
plugin's details page showing "No plugin hooks" is expected and harmless. Restart Codex after
installing.

Fallback if you don't want the env var: `~/.metis-capture-codex/config.json` with
`{"api_key": "tpsg-…"}` (chmod 600). Endpoint defaults to production; add
`"base_url": "https://api-tapsage-metis-os.staging.tpsl.ir"` for staging.

## Using it

Type these in Codex (skills, plain text or `$`-prefixed both work):

```
$metis-capture-codex:metis-status    → endpoint, key state, last send, queued data
$metis-capture-codex:metis-send      → send now, without waiting for the next reply
```

Everything else is automatic: each turn is captured after the reply ends, and failures hold
the data and retry on the next send.

## Gotchas

- **Capture must be enabled for your Metis user** — a Metis admin runs
  `POST /api/v1/user/<id>/capture?enabled=true` once. Without it sends get a coded 403.
- **Two lanes, one traffic** — if Codex also runs through the Metis aiproxy profile,
  conversations are stored twice (gateway lane + plugin lane); `sourceType` separates them
  in the query API.
- State lives at `~/.metis-capture-codex/` — separate from the Claude Code plugin.
- Windows needs Git Bash; macOS needs Python 3 once (`xcode-select --install`).
