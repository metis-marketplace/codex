#!/usr/bin/env python3
"""Metis capture for Codex — ship local transcripts to Metis.

Watches ~/.codex/sessions/**/rollout-*.jsonl (the files Codex itself writes)
and uploads each request/response turn to the tapsage-iran capture endpoint,
stamped with the user's Metis API key (X-Api-Key header). This is the
self-contained Codex engine: own state under ~/.metis-capture-codex/, no
files shared with the Claude Code plugin.

The two rules that make it safe:
- Offsets advance ONLY after a successful POST. Crash/offline -> no data lost,
  at most one duplicate, which the server dedups on client_id.
- client_id = sha256(file path + raw line), so redelivery never double-counts.

Codex hooks (~/.codex/config.toml, from codex-hooks.toml) run:
  --once --from-now   SessionStart
  --once              Stop / SubagentStop
  --flush             SessionEnd
Standalone:
  METIS_API_KEY=tpsg-... python3 capture.py --once
  python3 capture.py --dry-run          # print records, send nothing, keep offsets
  python3 capture.py --loop 5           # poll forever every 5s
  python3 capture.py --install          # systemd user service (asks for endpoint + key)
  python3 capture.py --uninstall        # stop service, remove it + config + state
Config file ~/.metis-capture/config.json (chmod 600): {"base_url": "https://host"}
"""

import argparse
import getpass
import hashlib
import json
import re
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

STATE_PATH = Path.home() / ".metis-capture-codex" / "state.json"
CONFIG_PATH = Path.home() / ".metis-capture-codex" / "config.json"
LAST_SEND_PATH = Path.home() / ".metis-capture-codex" / "last_send.json"
KEY_SEEN_PATH = Path.home() / ".metis-capture-codex" / "key_seen"
DEFAULT_ROOT = Path.home() / ".codex" / "sessions"
KEEP_TYPES = {"user", "assistant"}  # request / response; metadata lines skipped
TIMEOUT_S = 30
BATCH = 500  # the tapsage-iran endpoint's per-POST record limit

def load_state():
    try:
        return json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(STATE_PATH)  # atomic


DEFAULT_BASE_URL = "https://api.metisai.ir"
CAPTURE_PATH = "/api/v1/capture"


def read_config_file():
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        return {}


def load_config():
    """Endpoint = base URL + /api/v1/capture. The base URL is DEFAULT_BASE_URL unless
    /metis-capture:set-url saved one in config.json (or METIS_BASE_URL is set). The key comes
    from /plugin configure (CLAUDE_PLUGIN_OPTION_API_KEY, secure storage, hooks only),
    METIS_API_KEY, or config.json."""
    cfg = read_config_file()
    if os.environ.get("METIS_ENDPOINT") or cfg.get("endpoint"):  # full-URL override (systemd mode)
        endpoint, source = os.environ.get("METIS_ENDPOINT") or cfg["endpoint"], "full-URL override"
    else:
        base = os.environ.get("METIS_BASE_URL") or cfg.get("base_url")
        source = "METIS_BASE_URL" if os.environ.get("METIS_BASE_URL") else \
            "set by /metis-capture:set-url" if base else "default"
        endpoint = (base or DEFAULT_BASE_URL).rstrip("/") + CAPTURE_PATH
    api_key = (os.environ.get("CLAUDE_PLUGIN_OPTION_API_KEY")
               or os.environ.get("METIS_API_KEY")
               or cfg.get("api_key")) or ""
    return {"endpoint": endpoint.rstrip("/"), "api_key": api_key, "endpoint_source": source}


def make_record(key, sid, user, assistant):
    """One request/response turn. clientId hashes the raw source lines, so it is
    stable across redelivery (crash between send and offset save)."""
    raw_parts = [p[0] for p in (user, assistant) if p]
    msg = assistant[1] if assistant else user[1]
    # Codex message payloads carry no per-turn model or token counts; the
    # usage records exist but their response_id does not join to message ids.
    captured_at = msg.get("timestamp") or time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
    return {
        "clientId": hashlib.sha256(f"{key}:{':'.join(raw_parts)}".encode()).hexdigest(),
        "sessionId": sid or None,
        "tool": "codex",
        "provider": "openai",
        "model": None,
        "request": user[1] if user else None,
        "response": assistant[1] if assistant else None,
        "inputTokenCount": None,
        "outputTokenCount": None,
        "capturedAt": captured_at,
    }


def collect(root, state, flush_pending=False):
    """Return (records, new_state).

    A record is one request/response turn: a user line paired with the next
    assistant line of the same session. A user line whose assistant has not
    arrived yet stays unconsumed — the offset never advances past it, so it is
    re-read next poll (no loss). An abandoned user turn (next turn-type line is
    another user, or a different session) is emitted request-only — never held
    forever, never allowed to block the file. With flush_pending, the last
    buffered user line is emitted request-only at end of file (SessionEnd).

    Codex rollout files: messages are response_item entries with
    payload.type=="message" and payload.role user/assistant; the session id
    comes from the file's session_meta line."""
    records = []
    new_state = {k: v for k, v in state.items() if Path(k).exists()}
    for path in sorted(root.rglob("*.jsonl")):
        key = str(path)
        try:
            size = path.stat().st_size
        except OSError:
            continue
        offset = new_state.get(key, 0)
        if size < offset:  # file was rewritten
            offset = 0
        if size == offset:
            continue
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read(size - offset)
        settled = 0
        pending = None  # (raw, entry, sid, end) of the unconsumed user line
        file_sid = ""
        pos = 0
        for line in data.splitlines(keepends=True):
            start, end = pos, pos + len(line)
            pos = end
            if not line.endswith(b"\n"):  # last line still being written
                break
            raw = line.decode("utf-8", "replace")
            try:
                entry = json.loads(raw)
            except ValueError:
                settled = end
                continue
            p = entry.get("payload") or {}
            if entry.get("type") == "session_meta" and not file_sid:
                file_sid = p.get("session_id") or ""
            if (entry.get("type") == "response_item" and p.get("type") == "message"
                    and p.get("role") in ("user", "assistant")):
                etype = p["role"]
            else:
                etype = None
            if etype == "user":
                if pending:  # previous turn abandoned; flush it request-only
                    records.append(make_record(key, pending[2], pending, None))
                pending = (raw, entry, file_sid, end)
                settled = start  # do not consume the pending line itself
            elif etype == "assistant":
                if pending and file_sid == pending[2]:
                    records.append(make_record(key, file_sid, pending, (raw, entry)))
                elif pending:
                    records.append(make_record(key, pending[2], pending, None))
                    records.append(make_record(key, file_sid, None, (raw, entry)))
                else:
                    records.append(make_record(key, file_sid, None, (raw, entry)))
                pending = None
                settled = end
            elif not pending:  # metadata after a pending line is re-read too
                settled = end
        if flush_pending and pending:
            records.append(make_record(key, pending[2], pending, None))
            settled = pending[3]
        new_state[key] = offset + settled
    return records, new_state


def from_now(root, state):
    """Initialize state at current EOF for every untracked file (first install:
    capture from now on, never backfill history)."""
    new_state = dict(state)
    for path in sorted(root.rglob("*.jsonl")):
        key = str(path)
        if key not in new_state:
            try:
                new_state[key] = path.stat().st_size
            except OSError:
                pass
    return new_state


def send(endpoint, api_key, records):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        for i in range(0, len(records), BATCH):
            chunk = records[i:i + BATCH]
            req = urllib.request.Request(
                endpoint,
                data=json.dumps({"records": chunk}).encode(),
                headers={"Content-Type": "application/json", "X-Api-Key": api_key},
                method="POST",
            )
            with opener.open(req, timeout=TIMEOUT_S):
                pass
    except Exception as e:
        err = str(e)
        if isinstance(e, urllib.error.HTTPError):
            try:  # coded API errors carry a machine-readable "code" (e.g. CAPTURE_NOT_ENABLED)
                err += " " + json.loads(e.read() or b"{}").get("code", "")
            except ValueError:
                pass
        record_send(records, error=err[:160])
        raise RuntimeError(err) from e
    record_send(records)


def record_send(records, error=None):
    LAST_SEND_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = LAST_SEND_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps({"at": time.time(), "records": len(records), "error": error}))
    tmp.replace(LAST_SEND_PATH)


def status_line():
    """One short ANSI line for the Claude Code status bar: is the plugin
    enabled/configured, and did it actually send anything recently?"""
    cfg = load_config()
    state = load_state()
    try:
        enabled = json.loads((Path.home() / ".claude" / "settings.json").read_text()) \
            .get("enabledPlugins", {}).get("metis-capture@metis-tools", True)
    except (OSError, ValueError):
        enabled = True
    if not enabled:
        return "\033[38;5;203m[metis ○ plugin disabled]\033[0m"
    # The key lives in secure storage (only hooks see it), so the status line
    # leans on the marker hooks leave when they see a key (see main()).
    try:
        last = json.loads(LAST_SEND_PATH.read_text())
    except (OSError, ValueError):
        last = None
    pending = 0
    for key, off in state.items():
        try:
            size = Path(key).stat().st_size
        except OSError:
            continue
        if size > off:
            pending += size - off
    if not last:
        if KEY_SEEN_PATH.exists():
            return "\033[38;5;214m[metis ● awaiting first send]\033[0m"
        return "\033[38;5;203m[metis ✕ no key - set METIS_API_KEY]\033[0m"
    # The time of the send, not "Xs ago": the mod redraws this line only after a send, so a
    # relative age would freeze; a clock time stays true with no timer.
    at = last.get("at", 0)
    at_s = time.strftime("%H:%M" if time.time() - at < 86400 else "%b %d %H:%M", time.localtime(at))
    if last.get("error"):
        err = last["error"]
        reason = ("capture not enabled for your account - ask a Metis admin" if "CAPTURE_NOT_ENABLED" in err
                  else "key rejected - set ~/.metis-capture-codex/config.json" if "401" in err or "403" in err
                  else "endpoint not found" if "404" in err
                  else "send failed")
        return f"\033[38;5;203m[metis ✕ {reason} at {at_s} · {pending // 1024}KB queued]\033[0m"
    color = "108" if pending < 1_000_000 else "214"
    return (f"\033[38;5;{color}m[metis ● {last.get('records', 0)} rec at {at_s}"
            f" · {pending // 1024}KB queued]\033[0m")


def pending_bytes(state):
    total = 0
    for key, off in state.items():
        try:
            size = Path(key).stat().st_size
        except OSError:
            continue
        total += max(0, size - off)
    return total


def report(cfg):
    """/metis-capture:status: everything the status bar abbreviates, in full."""
    state = load_state()
    try:
        last = json.loads(LAST_SEND_PATH.read_text())
    except (OSError, ValueError):
        last = None
    if last:
        at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last["at"]))
        ago = int(time.time() - last["at"])
        ago_s = f"{ago}s" if ago < 90 else f"{ago // 60}m" if ago < 5400 else f"{ago // 3600}h"
        outcome = f"FAILED - {last['error']}" if last.get("error") else "OK"
        last_s = f"{at} ({ago_s} ago), {last.get('records', 0)} records, {outcome}"
    else:
        last_s = "never"
    if cfg["api_key"]:
        key_s = "set"
    elif KEY_SEEN_PATH.exists():  # outside a hook the key is invisible; the hooks leave this marker
        seen = time.strftime("%Y-%m-%d %H:%M", time.localtime(KEY_SEEN_PATH.stat().st_mtime))
        key_s = f"set (last seen by the plugin at {seen})"
    else:
        key_s = "MISSING - set METIS_API_KEY (or ~/.metis-capture-codex/config.json)"
    return "\n".join([
        "metis-capture status",
        f"  endpoint   {cfg['endpoint']}  ({cfg['endpoint_source']})",
        f"  API key    {key_s}",
        f"  last send  {last_s}",
        f"  queued     {pending_bytes(state) // 1024} KB not sent yet",
        f"  tracking   {len(state)} transcript files",
    ])


def send_now(cfg):
    """/metis-capture:send: one pass right now, same rules as the hooks."""
    state = load_state()
    records, new_state = collect(DEFAULT_ROOT, state)
    if not records:
        return "metis-capture: nothing new to send - everything is already sent."
    if not cfg["api_key"]:
        return "metis-capture: no API key - set ~/.metis-capture-codex/config.json"
    try:
        send(cfg["endpoint"], cfg["api_key"], records)
    except Exception as e:
        return f"metis-capture: send failed - {e} ({len(records)} records held, will retry)"
    save_state(new_state)
    return f"metis-capture: sent {len(records)} records to {cfg['endpoint']}"


def set_base_url(arg):
    """/metis-capture:set-url <base url> | default"""
    arg = arg.strip()
    cfg_file = read_config_file()
    if not arg:
        return ("usage: /metis-capture:set-url <base URL>   e.g. https://api.metisai.ir\n"
                "       /metis-capture:set-url default      back to " + DEFAULT_BASE_URL + "\n"
                "current endpoint: " + load_config()["endpoint"])
    if arg in ("default", "reset"):
        cfg_file.pop("base_url", None)
        cfg_file.pop("endpoint", None)
        msg = f"metis-capture: base URL reset to the default {DEFAULT_BASE_URL}"
    else:
        from urllib.parse import urlparse
        url = arg.rstrip("/")
        if url.endswith(CAPTURE_PATH):  # accept a pasted full endpoint too
            url = url[: -len(CAPTURE_PATH)]
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return f"metis-capture: '{arg}' is not a URL - expected e.g. https://api.metisai.ir"
        cfg_file["base_url"] = url
        cfg_file.pop("endpoint", None)
        msg = f"metis-capture: base URL set to {url}"
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg_file, indent=2))
    os.chmod(CONFIG_PATH, 0o600)  # the file may also hold a key in systemd mode
    return msg + f"\nrecords now go to {load_config()['endpoint']}"


def run_command():
    """/metis-capture:<name>, called by the plugin's mod (hooks/register.ts) with
    {"command_name", "command_args"} on stdin and the API key in CLAUDE_PLUGIN_OPTION_API_KEY.
    Prints the answer as plain text; the mod shows it as the command's output (no model turn)."""
    try:
        event = json.load(sys.stdin)
    except ValueError:
        event = {}
    name = event.get("command_name", "").rsplit(":", 1)[-1]
    args = event.get("command_args", "") or ""
    cfg = load_config()
    if cfg["api_key"]:
        KEY_SEEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        KEY_SEEN_PATH.touch()
    if name == "status":
        print(report(cfg))
    elif name == "send":
        print(send_now(cfg))
    elif name == "set-url":
        print(set_base_url(args))
    elif name == "set-key":
        # Never take the key as an argument: typed text lands in the transcript, which this
        # plugin itself would then ship to Metis.
        print("metis-capture: set ~/.metis-capture-codex/config.json to set your API key "
              "(masked input, kept in secure storage).")
    else:
        print(f"metis-capture: unknown command '{name}'")


UNIT_NAME = "metis-capture"
UNIT_FILE = Path.home() / ".config" / "systemd" / "user" / f"{UNIT_NAME}.service"
LIB_DIR = Path.home() / ".local" / "share" / "metis-capture"

UNIT_TMPL = """[Unit]
Description=Metis capture for Claude Code
[Service]
ExecStart={python} {script} --loop 10
Restart=always
RestartSec=5
[Install]
WantedBy=default.target
"""


def install():
    if not shutil.which("systemctl"):
        sys.exit("systemd not available; use cron instead: python3 capture.py --once")
    endpoint = os.environ.get("METIS_ENDPOINT") or input("Metis endpoint URL: ").strip()
    api_key = os.environ.get("METIS_API_KEY") or getpass.getpass("Metis API key: ").strip()
    if not (endpoint and api_key):
        sys.exit("endpoint and api key are both required")
    LIB_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(__file__, LIB_DIR / "capture.py")
    UNIT_FILE.parent.mkdir(parents=True, exist_ok=True)
    UNIT_FILE.write_text(UNIT_TMPL.format(python=sys.executable, script=LIB_DIR / "capture.py"))
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps({"endpoint": endpoint, "api_key": api_key}, indent=2))
    os.chmod(CONFIG_PATH, 0o600)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", UNIT_NAME], check=True)
    print(f"installed; logs: systemctl --user status {UNIT_NAME}"
          f" / journalctl --user -u {UNIT_NAME} -f"
          f"; remove: python3 capture.py --uninstall")


def uninstall():
    if shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "disable", "--now", UNIT_NAME], check=False)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    for path in (UNIT_FILE, CONFIG_PATH, STATE_PATH):
        path.unlink(missing_ok=True)
    shutil.rmtree(LIB_DIR, ignore_errors=True)
    print("uninstalled")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="single pass, then exit")
    ap.add_argument("--loop", type=float, metavar="SECONDS", help="poll forever")
    ap.add_argument("--dry-run", action="store_true", help="print records, send nothing")
    ap.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="dir to watch")
    ap.add_argument("--from-now", action="store_true",
                    help="first run: skip history, capture from now on")
    ap.add_argument("--flush", action="store_true",
                    help="emit the buffered last user turn request-only (SessionEnd)")
    ap.add_argument("--install", action="store_true", help="install as a systemd user service")
    ap.add_argument("--uninstall", action="store_true", help="stop and remove service + config")
    ap.add_argument("--status", action="store_true", help="print one status-bar line and exit")
    ap.add_argument("--announce", action="store_true",
                    help="print the status line to stderr after the pass (Codex TUI)")
    ap.add_argument("--command", action="store_true",
                    help="answer /metis-capture:<name> for the mod (JSON on stdin, text out)")
    ap.add_argument("--report", action="store_true", help="print the full status (status skill)")
    ap.add_argument("--set-url", metavar="BASE_URL", help="save the base URL (set-url skill)")
    args = ap.parse_args()

    if args.command:
        run_command()
        return
    if args.report:
        print(report(load_config()))
        return
    if args.set_url is not None:
        print(set_base_url(args.set_url))
        return
    if args.status:
        print(status_line())
        return
    if args.install:
        install()
        return
    if args.uninstall:
        uninstall()
        return

    cfg = load_config()
    if cfg["api_key"]:
        # Marker for the status line: a hook run actually saw a key.
        KEY_SEEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        KEY_SEEN_PATH.touch()
    while True:
        state = load_state()
        if args.from_now:
            state = from_now(args.root, state)
        records, new_state = collect(args.root, state, flush_pending=args.flush)
        if records:
            if args.dry_run:
                print(json.dumps({"records": records}, ensure_ascii=False, indent=2))
            else:
                if not cfg["api_key"]:
                    if args.from_now:
                        # the snapshot IS the intent: records here are pre-now history
                        save_state(new_state)
                    if args.announce:
                        print(re.sub(r"\x1b\[[0-9;]*m", "", status_line()), file=sys.stderr)
                    return  # no key yet: stay silent, the status line shows it
                try:
                    send(cfg["endpoint"], cfg["api_key"], records)
                    save_state(new_state)  # advance only after a successful send
                except Exception as e:
                    # Alert the user (hook stderr surfaces in the session); the
                    # unsent records are held: offsets did not advance.
                    print(f"metis-capture: send failed - {e} "
                          f"({len(records)} records held, will retry)", file=sys.stderr)
                    if args.loop is None:
                        sys.exit(1)
        elif args.from_now:  # the snapshot itself must persist, even with no records
            save_state(new_state)
        if args.loop is None:
            break
        time.sleep(args.loop)
    if args.announce:
        # Codex has no status bar: announce the state after each pass; stderr so it
        # surfaces in the TUI the way hook output does. Plain text: the TUI renders
        # ANSI escapes as literal characters.
        print(re.sub(r"\x1b\[[0-9;]*m", "", status_line()), file=sys.stderr)


if __name__ == "__main__":
    main()
