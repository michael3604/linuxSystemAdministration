#!/usr/bin/env python3
'''
Licence:
Copyright 2026 Michael Neumeier
Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"),
to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense,
and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:
The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.
THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
DEALINGS IN THE SOFTWARE.

messages library for python scripts - the twin of lib/messages.lib.bsh, so python and bash scripts produce identical output:
  [ 2026-12-12T07:00:00Z ] INFO  text      inf(...)   stdout
  [ 2026-12-12T07:00:00Z ] VRBS  text      vrb(...)   stdout, only after set_verbose(True)
  [ 2026-12-12T07:00:00Z ] WARN  text      wrn(...)   stderr + pushover
  [ 2026-12-12T07:00:00Z ] ERRR  text      err(...)   stderr + pushover, then exit 1
Colors only on a terminal and if NO_COLOR is unset. Under systemd (stderr is the journal, checked via $JOURNAL_STREAM
and fstat as described in systemd.exec(5)) the timestamp is left out - the journal adds its own - and each line starts
with its syslog priority (<6> INFO, <7> VRBS, <4> WARN, <3> ERRR), which journald strips and stores as PRIORITY,
so e.g. journalctl -u <unit> -p warning shows only warnings and errors.
Pushover only when running without a terminal (cron, systemd),
message format "<hostname>:<script>:WARNG|ERROR:<text>", token/user key from /etc/3604/pushover/.
A failing pushover never raises; it is reported on stderr.

usage:
  import os, sys
  sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "lib"))
  from messages import inf, vrb, wrn, err, set_verbose, banner
'''

import os
import socket
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone

PUSHOVER_TOKEN_FILE = "/etc/3604/pushover/pushover.token"
PUSHOVER_USER_FILE = "/etc/3604/pushover/pushover.userkey"
PUSHOVER_URL = "https://api.pushover.net/1/messages.json"

_verbose = False


def _stderr_is_journal():
    try:
        dev, ino = (int(x) for x in os.environ.get("JOURNAL_STREAM", "").split(":"))
        st = os.fstat(sys.stderr.fileno())
    except (ValueError, OSError):
        return False
    return (st.st_dev, st.st_ino) == (dev, ino)


JOURNAL = _stderr_is_journal()

if sys.stdout.isatty() and not os.environ.get("NO_COLOR"):
    C_RESET, C_INFO, C_DEBUG, C_WARN, C_ERROR = "\033[0m", "\033[0;32m", "\033[0;36m", "\033[1;33m", "\033[1;31m"
else:
    C_RESET = C_INFO = C_DEBUG = C_WARN = C_ERROR = ""


def set_verbose(enabled):
    global _verbose
    _verbose = bool(enabled)


def is_verbose():
    return _verbose


def timestamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(args):
    return " ".join(str(a) for a in args)


def _prefix(priority):
    return f"<{priority}>" if JOURNAL else f"[ {timestamp()} ] "


def _script():
    return os.path.basename(sys.argv[0]) if sys.argv and sys.argv[0] else "python"


def _interactive():
    return sys.stdin.isatty() and sys.stdout.isatty()


def _push(level, text):
    if _interactive():
        return
    try:
        with open(PUSHOVER_TOKEN_FILE) as f:
            token = f.read().strip()
        with open(PUSHOVER_USER_FILE) as f:
            user = f.read().strip()
        data = urllib.parse.urlencode({
            "token": token, "user": user, "priority": "0",
            "message": f"{socket.gethostname()}:{_script()}:{level}:{text}",
        }).encode()
        urllib.request.urlopen(PUSHOVER_URL, data=data, timeout=15).read()
    except Exception as e:  # notification must never break the caller
        print(f"{_prefix(3)}{C_ERROR}ERRR{C_RESET} pushover failed: {e}", file=sys.stderr, flush=True)


def inf(*args):
    print(f"{_prefix(6)}{C_INFO}INFO{C_RESET} {_text(args)}", flush=True)


def vrb(*args):
    if _verbose:
        print(f"{_prefix(7)}{C_DEBUG}VRBS{C_RESET} {_text(args)}", flush=True)


def wrn(*args):
    text = _text(args)
    print(f"{_prefix(4)}{C_WARN}WARN{C_RESET} {text}", file=sys.stderr, flush=True)
    _push("WARNG", text)


def err(*args, code=1):
    text = _text(args)
    print(f"{_prefix(3)}{C_ERROR}ERRR{C_RESET} {text}", file=sys.stderr, flush=True)
    _push("ERROR", text)
    sys.exit(code)


def banner(title=""):
    '''title line when called by another script, like messages.lib.bsh (a python process does not raise SHLVL itself)'''
    if int(os.environ.get("SHLVL", "1") or 1) + 1 > 2:
        inf(f"=== === === {_script()} - {title} === === ===")
