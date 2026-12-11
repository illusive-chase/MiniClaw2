"""Subprocess entrypoint invoked by agy as a global ``PreToolUse`` hook.

agy runs it (via ``sh -c``) before every ``ask_question`` call, with the
hook payload as camelCase JSON on stdin. When the agy process was started
by MiniClaw2 the environment carries ``MINICLAW_HOOK_URL``,
``MINICLAW_HOOK_TOKEN`` and ``MINICLAW_NODE_ID``; the payload is posted to
``/hook/ask`` and the returned directive (``{"decision": "deny", "reason":
<the user's answer>}``) is echoed to stdout.

Everything else — agy started outside MiniClaw2, a backend that is down, a
malformed reply — prints nothing. agy parses hook output strictly and fails
open on an empty one, so the native ``ask_question`` behavior is left
untouched.

The file is copied next to ``~/.gemini/config/hooks.json`` and must only
depend on the standard library.
"""

from __future__ import annotations

import json
import os
import sys
from urllib import error as urlerror
from urllib import request as urlrequest


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "null")
    except (OSError, ValueError):
        return 0
    if not isinstance(payload, dict) or payload.get("hookEventName") != "PreToolUse":
        return 0
    url = os.environ.get("MINICLAW_HOOK_URL")
    token = os.environ.get("MINICLAW_HOOK_TOKEN")
    node = os.environ.get("MINICLAW_NODE_ID")
    if not (url and token and node):
        return 0
    body = json.dumps({"node_id": node, "payload": payload}).encode("utf-8")
    req = urlrequest.Request(
        url,
        data=body,
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urlrequest.urlopen(req, timeout=None) as resp:
            directive = json.loads(resp.read().decode("utf-8"))
    except (urlerror.URLError, TimeoutError, OSError, ValueError):
        return 0
    if (
        isinstance(directive, dict)
        and directive.get("decision") in {"allow", "deny"}
        and set(directive) <= {"decision", "reason"}
    ):
        sys.stdout.write(json.dumps(directive))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
