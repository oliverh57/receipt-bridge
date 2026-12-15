"""Connects Claude (Desktop or Code) to the running Receipt Bridge app.

Claude starts this as an MCP server over stdio. Each JSON-RPC message it
reads is posted to the app's `/mcp` endpoint (app/mcp_server.py) with the
key from `data/mcp.json`, and the answer is written back. When the app isn't
running it is opened, and the bridge waits for it.

Standard library only, so it starts quickly and runs with any Python 3.9+:

    claude mcp add --scope user receipt-bridge -- <project>/.venv/bin/python <project>/app/mcp_bridge.py
"""

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WAIT_FOR_APP = 45            # seconds for the app to open
REQUEST_TIMEOUT = 600        # a tool can wait a while for queued work

_out = threading.Lock()


def data_dir():
    """config.yaml's data_dir (default data/), read without PyYAML.
    RECEIPT_BRIDGE_DATA overrides it (the tests use it)."""
    if os.environ.get("RECEIPT_BRIDGE_DATA"):
        return os.environ["RECEIPT_BRIDGE_DATA"]
    found = "data"
    try:
        with open(os.path.join(ROOT, "config.yaml"), encoding="utf-8") as f:
            for line in f:
                if line.startswith("data_dir:"):
                    found = line.split(":", 1)[1].split("#", 1)[0].strip().strip("'\"") or "data"
                    break
    except OSError:
        pass
    found = os.path.expanduser(found)
    return found if os.path.isabs(found) else os.path.join(ROOT, found)


def settings():
    try:
        with open(os.path.join(data_dir(), "mcp.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write(message):
    line = json.dumps(message, separators=(",", ":"))
    with _out:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def log(text):
    sys.stderr.write("receipt-bridge: %s\n" % text)
    sys.stderr.flush()


class Unreachable(Exception):
    pass


def post(body):
    """The app's answer (bytes, maybe empty), or Unreachable."""
    s = settings()
    url, key = s.get("url"), s.get("key")
    if not url or not key:
        raise Unreachable("setup")
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json",
        "Authorization": "Bearer " + key})
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("error") or detail
        except ValueError:
            pass
        if exc.code in (401, 403):
            raise Unreachable(detail)
        raise Unreachable("Receipt Bridge answered %s: %s" % (exc.code, detail))
    except (urllib.error.URLError, ConnectionError, OSError) as exc:
        raise Unreachable("down: %s" % exc)


_opening = threading.Lock()


def open_app():
    """Opens Receipt Bridge (in the background) and waits for it to answer."""
    with _opening:
        log("opening Receipt Bridge")
        subprocess.run(["open", "-g", "-a", "Receipt Bridge"], capture_output=True)
        deadline = time.time() + WAIT_FOR_APP
        while time.time() < deadline:
            time.sleep(1)
            s = settings()
            if not s.get("url"):
                continue
            try:
                urllib.request.urlopen(s["url"].rsplit("/mcp", 1)[0] + "/", timeout=2).close()
                return True
            except urllib.error.HTTPError:
                return True                     # something answered
            except (urllib.error.URLError, OSError):
                continue                        # not listening yet
        return False


def forward(raw):
    try:
        message = json.loads(raw)
    except ValueError:
        write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
        return
    ids = [m.get("id") for m in (message if isinstance(message, list) else [message])
           if isinstance(m, dict) and "id" in m and "method" in m]
    body = raw.encode("utf-8")
    for attempt in (1, 2):
        try:
            answer = post(body)
            break
        except Unreachable as exc:
            why = str(exc)
            if attempt == 1 and (why.startswith("down") or why == "setup") and open_app():
                continue
            if why == "setup":
                why = ("Receipt Bridge isn't set up for Claude yet: open it, then Settings → Claude, "
                       "and move the slider to Bookkeeper, Accountant or Admin.")
            elif why.startswith("down"):
                why = "Receipt Bridge isn't running and couldn't be opened. Open it, then try again."
            for msg_id in ids:
                write({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32001, "message": why}})
            return
    if answer.strip():
        with _out:
            sys.stdout.write(answer.decode("utf-8").strip() + "\n")
            sys.stdout.flush()


def main():
    # One thread per message, so a long tool call doesn't hold up a ping or a
    # cancellation. Answers are written whole, one per line, under a lock.
    for line in sys.stdin:
        line = line.strip()
        if line:
            threading.Thread(target=forward, args=(line,), daemon=True).start()
    # stdin closed: let answers still in flight finish
    deadline = time.time() + 5
    while threading.active_count() > 1 and time.time() < deadline:
        time.sleep(0.1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
