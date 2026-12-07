# metis-tools-codex — Metis plugin marketplace for Codex

A Codex plugin marketplace for the Metis team. Ships one plugin:

- **`metis-capture-codex`** — captures Codex conversations and sends them to the Metis
  capture pipeline under your Metis identity. It reads the session files Codex itself writes
  (`~/.codex/sessions/**/rollout-*.jsonl`), pairs each request with its response, and POSTs
  them to Metis.

## Install (one time)

```bash
# 1. register the marketplace and install the plugin (ships the skills):
codex plugin marketplace add https://git.tapsell.ir/os/ai/metis/marketplace/codex
codex plugin add metis-capture-codex@metis-tools-codex

# 2. copy the capture script to a fixed path (the * matches the installed version):
mkdir -p ~/.metis-capture/codex
cp ~/.codex/plugins/cache/metis-tools-codex/metis-capture-codex/*/capture.py ~/.metis-capture/codex/capture.py

# 3. add the hooks to ~/.codex/config.toml (Codex ignores the plugin's bundled
#    hooks.json, so the hooks live in the config; append once):
cat >> ~/.codex/config.toml <<'EOF'

# --- metis-capture (AgentCapture): ship Codex turns to Metis ---
[hooks]
enabled = true

[[hooks.SessionStart]]
matcher = "startup|resume|clear|compact"
hooks = [{ type = "command", command = "python3 \"$HOME/.metis-capture/codex/capture.py\" --once --from-now", timeout = 60 }]

[[hooks.Stop]]
matcher = ""
hooks = [{ type = "command", command = "python3 \"$HOME/.metis-capture/codex/capture.py\" --once --announce", timeout = 40 }]

[[hooks.SubagentStop]]
matcher = ""
hooks = [{ type = "command", command = "python3 \"$HOME/.metis-capture/codex/capture.py\" --once --announce", timeout = 40 }]

[[hooks.SessionEnd]]
matcher = "logout|prompt_input_exit|other"
hooks = [{ type = "command", command = "python3 \"$HOME/.metis-capture/codex/capture.py\" --flush", timeout = 40 }]
EOF

# 4. the API key (env var; add to ~/.bashrc or ~/.zshrc so it survives):
export METIS_API_KEY=tpsg-…
```

Then restart Codex. The plugin's details page shows "No plugin hooks" — expected: the hooks
live in `config.toml` (step 3), and they do fire.

Fallback if you don't want the env var: `~/.metis-capture-codex/config.json` with
`{"api_key": "tpsg-…"}` (chmod 600). Endpoint defaults to production; add
`"base_url": "https://api-tapsage-metis-os.staging.tpsl.ir"` for staging.

## Using it

Type these in Codex (skills — plain text or `$`-prefixed both work):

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
- After a plugin update (`codex plugin add` again), re-run step 2 to refresh the script copy.
- State lives at `~/.metis-capture-codex/` — separate from the Claude Code plugin.
- Windows needs Git Bash; macOS needs Python 3 once (`xcode-select --install`).
