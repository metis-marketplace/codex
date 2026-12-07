---
name: metis-status
description: Show metis-capture status for Codex — endpoint, API key state, last send, queued data. Use when asked about capture status, whether capture is working, or what was last sent to Metis.
---

Run this command in the shell, exactly:

```bash
python3 "$(ls -d "$HOME"/.codex/plugins/cache/metis-tools-codex/metis-capture-codex/*/ | sort -V | tail -1)capture.py" --report
```

Show the output verbatim in a code block. Do not run anything else and do not add commentary.
