---
name: metis-send
description: Send captured Codex conversations to Metis now, without waiting for the next reply. Use when asked to send or flush capture data.
---

Run this command in the shell, exactly:

```bash
python3 "$(ls -d "$HOME"/.codex/plugins/cache/metis-tools-codex/metis-capture-codex/*/ | sort -V | tail -1)capture.py" --once --announce
```

Show the output verbatim in a code block. Do not run anything else and do not add commentary.
