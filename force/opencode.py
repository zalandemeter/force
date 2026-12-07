"""OpenCode sessions (SPEC §36): an OpenCode TUI in the session pane instead of Claude Code.

The TUI runs with `--port <p>` on 127.0.0.1, which serves OpenCode's HTTP API next to the TUI; the
daemon reads the session's state from it every tick:
  GET /session/status          {sessionID: {"type": "busy" | "retry"}}; absent = idle
  GET /permission, /question   pending permission prompts / questions ([{"sessionID": ...}, ...]; the
                               newer /api/permission/request and /api/question/request ({"data": [...]})
                               are read too, but OpenCode 1.19's TUI fills only the old ones)
  GET /api/session/<id>        the session (model id and variant, agent, time.updated)
  GET /session/<id>/message?limit=1   while busy: the running part, for the activity phrase
  GET /global/health           {"version": ...}: the version this TUI runs (vs. the installed binary)
The agent the TUI is on (Tab switches build/plan) shows only on its screen, in the prompt box's footer
(`┃  Build ·<model>`); the daemon reads it from there, like the other agents' mode line.
The OpenCode session id is learned from the first busy state (a new TUI has none until the first
message) and kept in the registry, so a restart resumes it with `--session`.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import config
from .activity import is_mid_turn_finding
from .claude import AgentStatus

_TIMEOUT = 0.4
# never hand out these (8000 is a common local LLM API port; the others are common dev servers)
_AVOID = {8000, 8080, 8787}


# Force-managed copy (config opencode_managed): <home>/opencode/<version>/opencode, <home>/opencode/current. The
# root lives in config.opencode_root, so the Cockpit can set it without importing this module (cli._use_opencode).
def set_managed(root) -> None:
    """Use the Force-managed copy under `root` (None: the opencode on PATH). Set once per process from
    the config (Cockpit)."""
    global _installed
    config.opencode_root = Path(root) if root else None
    _installed = (0.0, None)


def installed() -> str | None:
    """Path of the opencode binary to run: the managed copy's current version when managed (None until
    the first `force opencode-update`), else the one on PATH."""
    root = config.opencode_root
    if root is not None:
        cur = root / "current" / "opencode"
        return str(cur) if os.access(cur, os.X_OK) else None
    return shutil.which("opencode")


def free_port() -> int:
    """A free TCP port on 127.0.0.1 for the TUI's API (the kernel's choice, never one of _AVOID)."""
    for _ in range(20):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port not in _AVOID:
            return port
    raise OSError("no free port")


def argv(port: int, session: str | None, cwd: str, binary: str = "opencode") -> list[str]:
    """The pane command's final exec (OpenCode 1)."""
    a = [binary, "--port", str(port), "--hostname", "127.0.0.1"]
    if session:
        a += ["--session", session]
    return a + [cwd]


# The pane execs `sh -c` running the TUI against the server, then stops the server and exits with the TUI's
# status (OpenCode 2). The values go in as positional arguments ($1..$5) so nothing is interpolated into the
# script; only the session id may be empty, handled by the branch (SPEC §36).
_OC2_SCRIPT = (
    'if [ -n "$3" ]; then\n'
    '  "$1" --server "http://127.0.0.1:$2" --session "$3" "$4"\n'
    'else\n'
    '  "$1" --server "http://127.0.0.1:$2" "$4"\n'
    'fi\n'
    'rc=$?\n'
    'kill "$5"\n'
    'exit "$rc"\n'
)


def argv2(port: int, session: str | None, cwd: str, binary: str, server_pid: int) -> list[str]:
    """The pane command's final exec on OpenCode 2: `sh -c` runs the TUI against the server, then kills the
    server pid and exits with the TUI's exit status."""
    return ["sh", "-c", _OC2_SCRIPT, "force-opencode", binary, str(port), session or "", cwd, str(server_pid)]


def start_server(binary: str, port: int, cwd: str, env: dict, password: str,
                 timeout: float = 15.0) -> subprocess.Popen:
    """Start `opencode serve` on 127.0.0.1:`port` in `cwd` (OpenCode 2, SPEC §36) with the server password in its
    env, as a child of this process (no own process group: the pane's hangup reaches it), and wait until its
    `/api/info` answers. RuntimeError (the server killed) when it does not within `timeout` seconds."""
    server = subprocess.Popen([binary, "serve", "--port", str(port), "--hostname", "127.0.0.1"],
                              cwd=cwd, env=dict(os.environ, **env, OPENCODE_SERVER_PASSWORD=password),
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if server.poll() is not None:
            break
        if isinstance(_get(port, "/api/info", password), dict):
            return server
        time.sleep(0.1)
    try:
        server.kill()
        server.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        pass
    raise RuntimeError(f"OpenCode server did not start on port {port}")


def move_session(port: int, password: str, sid: str, directory: str) -> str | None:
    """POST /api/session/<sid>/move {"directory"} on an OpenCode 2 server: None when it answered 204, else
    the error text."""
    import urllib.error
    import urllib.request
    auth = base64.b64encode(f"opencode:{password}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/session/{sid}/move", method="POST",
                                 data=json.dumps({"directory": directory}).encode("utf-8"),
                                 headers={"Content-Type": "application/json", "Authorization": f"Basic {auth}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return None if r.status in (200, 204) else f"HTTP {r.status}"
    except urllib.error.HTTPError as ex:
        return f"HTTP {ex.code}: {ex.read().decode('utf-8', 'replace')[:300]}"
    except OSError as ex:
        return str(ex)


def new_session_id() -> str:
    """A session id OpenCode accepts and which `--session` creates when it does not exist yet (SPEC §36)."""
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    return "ses_" + "".join(secrets.choice(alphabet) for _ in range(26))


def server_password(home, port: int) -> str:
    """The HTTP basic-auth password for an OpenCode 2 server on `port`: HMAC-SHA256 of the port with the random
    key in `<home>/opencode-server.key` (created mode 0600 on first use). The registry (group-readable) never holds
    the secret; never log or print the password. OSError for an empty or unreadable key file."""
    kf = Path(home) / "opencode-server.key"
    try:
        fd = os.open(kf, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        fd = None                       # another process made it: just read it
    try:
        if fd is not None:
            with os.fdopen(fd, "wb") as f:
                f.write(os.urandom(32))
        key = kf.read_bytes()
    except OSError:
        raise OSError("cannot read the OpenCode server key")
    if not key:
        raise OSError("empty OpenCode server key")
    return hmac.new(key, str(port).encode(), hashlib.sha256).hexdigest()


_major_cache: dict[str, tuple[float, int | None]] = {}


def major_version(binary: str) -> int | None:
    """The major of `<binary> --version` ("opencode v2.4.5" -> 2, "1.18.32" -> 1), cached per path for a
    minute like `installed_version`; None on error/unparseable (treated as 1 = current behaviour)."""
    now = time.monotonic()
    hit = _major_cache.get(binary)
    if hit is not None and now - hit[0] < 60.0:
        return hit[1]
    ver = None
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=10).stdout
        m = re.search(r"\d+\.\d+\.\d+", out or "")
        if m:
            ver = int(m.group(0).split(".")[0])
    except (OSError, subprocess.TimeoutExpired):
        ver = None
    _major_cache[binary] = (now, ver)
    return ver


def _get(port: int, path: str, password: str | None = None):
    import http.client                  # here: a `force` command that never asks OpenCode does not load them
    import urllib.error
    import urllib.request
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
        if password:
            auth = base64.b64encode(f"opencode:{password}".encode("utf-8")).decode("ascii")
            req.add_header("Authorization", f"Basic {auth}")
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except (OSError, urllib.error.URLError, ValueError, http.client.HTTPException):
        return None


@dataclass(frozen=True)
class Meta:
    """What the snapshot shows besides the state."""
    model: str | None          # e.g. "deepseek-v4-flash"
    question: bool             # a pending question (vs. a permission prompt)
    variant: str | None = None  # the model variant (OpenCode's reasoning effort), "default" when none chosen
    agent: str | None = None    # "build" | "plan" | a custom agent (of the last message; the screen is newer)
    activity: str | None = None  # "running a command", "editing app.py", ... while busy
    version: str | None = None  # the version this TUI runs
    title: str | None = None    # the session's own title (OpenCode names sessions after their first message)
    reply: str | None = None    # the last assistant message's findings, as "<message id>:<count>" (SPEC §5)


_installed: tuple[float, str | None] = (0.0, None)


def installed_version(max_age: float = 60.0) -> str | None:
    """`opencode --version` of the installed binary, cached for a minute (the admin updates it)."""
    global _installed
    now = time.monotonic()
    if _installed[1] is not None and now - _installed[0] < max_age:
        return _installed[1]
    path = installed()
    ver = None
    if path:
        try:
            out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10).stdout
            m = re.search(r"\d+\.\d+\.\d+\S*", out or "")
            ver = m.group(0) if m else None
        except (OSError, subprocess.TimeoutExpired):
            ver = None
    _installed = (now, ver)
    return ver


_AGENT_RE = re.compile(r"┃\s+([A-Za-z][\w-]*)\s*·")


def screen_agent(screen: str) -> str | None:
    """The agent in the TUI's prompt-box footer (the last `┃  Build ·…` line), lowercased; None if not
    on screen (dialogs, scrolled)."""
    found = None
    for line in screen.splitlines():
        m = _AGENT_RE.search(line)
        if m:
            found = m.group(1).lower()
    return found


def _base(path) -> str | None:
    return os.path.basename(path) if isinstance(path, str) and path else None


def activity_from_parts(parts) -> str | None:
    """The common activity phrase for an assistant message's parts: its last tool part, else "writing a
    reply" for text, else "thinking" for reasoning (force/activity.py's phrases)."""
    if not isinstance(parts, list):
        return None
    for p in reversed(parts):
        if not isinstance(p, dict):
            continue
        t = p.get("type")
        if t == "tool":
            tool = str(p.get("tool") or p.get("name") or "")
            st = p.get("state") if isinstance(p.get("state"), dict) else {}
            inp = st.get("input") if isinstance(st.get("input"), dict) else {}
            f = _base(inp.get("filePath") or inp.get("path"))
            if tool in ("bash", "shell"):
                return "running a command"
            if tool == "read":
                return f"reading {f}" if f else "reading files"
            if tool in ("edit", "write", "patch", "multiedit", "apply_patch"):
                return f"editing {f}" if f else "editing files"
            if tool in ("grep", "glob", "list", "ls", "codesearch"):
                return "searching files"
            if tool == "task":
                return "delegating"
            if tool in ("webfetch", "websearch"):
                return "browsing the web"
            if tool in ("todowrite", "todoread"):
                return "planning"
            if tool == "question":
                return "asks you a question"
            return f"using {tool}" if tool else "using a tool"
        if t == "text" and (p.get("text") or "").strip():
            return "writing a reply"
        if t == "reasoning":
            return "thinking"
    return None


def reply_key(message) -> str | None:
    """The findings an assistant message has written you mid-turn (SPEC §5, unread): "<message id>:<count>" for
    its text parts that are findings (`activity.is_mid_turn_finding`) with a tool part after them, else None (narration,
    a reply that ends the turn, the user's own message)."""
    if not isinstance(message, dict):
        return None
    info = message.get("info") if isinstance(message.get("info"), dict) else message
    # 1.x: role on `info`/message, parts on `parts`; 2.x: type == "assistant", parts in `content`, id on the message
    if (info.get("role") or info.get("type")) != "assistant":
        return None
    parts = message.get("parts", message.get("content"))
    if not isinstance(parts, list):
        return None
    parts = [p for p in parts if isinstance(p, dict)]
    n = sum(1 for i, p in enumerate(parts)
            if p.get("type") == "text" and is_mid_turn_finding(str(p.get("text") or ""))
            and any(q.get("type") == "tool" for q in parts[i + 1:]))
    if not n:
        return None
    return f"{info.get('id') or ''}:{n}"


def model_label(model_id: str | None) -> str | None:
    """A short card label like Claude's "opus 5.5": the provider's id without its provider prefix, dashes as
    spaces ("deepseek-v4-flash" -> "deepseek v4 flash", "anthropic/claude-x" -> "claude x")."""
    if not model_id:
        return None
    return model_id.rsplit("/", 1)[-1].replace("-", " ").replace("_", " ").strip() or None


def _pending(port: int, paths: tuple[str, ...], sid: str | None, password: str | None = None) -> bool:
    """A pending request for the session on any of `paths`: the TUI's `/permission` and `/question` (plain
    lists; what OpenCode 1.19 fills) and the newer `/api/.../request` ({"data": [...]}, empty there)."""
    for path in paths:
        d = _get(port, path, password)
        items = d.get("data") if isinstance(d, dict) else d
        if isinstance(items, list) and any(isinstance(i, dict) and (sid is None or i.get("sessionID") == sid)
                                           for i in items):
            return True
    return False


def read_status(port, pid: int, session: str | None, since_ms: int | None = None,
               password: str | None = None) -> tuple[AgentStatus | None, Meta | None]:
    """The session's state as a AgentStatus (busy | waiting | idle, session_id = the OpenCode id or ""),
    plus Meta; (None, None) while the TUI's API does not answer (starting, or no port yet)."""
    if not port:
        return None, None
    try:
        port = int(port)
    except (TypeError, ValueError):
        return None, None
    active = _get(port, "/api/session/active", password)
    data = active.get("data") if isinstance(active, dict) else None
    if isinstance(data, dict):           # OpenCode 2 (SPEC §36): /api/session/active answers {"data": {...}}
        return _read_status2(port, pid, session, since_ms, password, data)
    status = _get(port, "/session/status", password)
    if not isinstance(status, dict):
        return None, None
    busy = [k for k, v in status.items() if isinstance(v, dict) and v.get("type") in ("busy", "retry")]
    # the API belongs to this pane's TUI alone, so a busy session is the one it shows (also after the user
    # switched sessions inside the TUI); idle, the one the registry knows
    sid = busy[0] if busy else session
    question = _pending(port, ("/question", "/api/question/request"), sid, password)
    waiting = question or _pending(port, ("/permission", "/api/permission/request"), sid, password)
    state = "waiting" if waiting else ("busy" if sid is not None and sid in busy else "idle")
    model = variant = agent = title = None
    # last activity: the session's time.updated; without a session yet, since the TUI started (so a fresh,
    # untouched session counts as idle for the upgrade step, as an idle agent session does)
    updated = since_ms if since_ms else int(time.time() * 1000)
    if sid:
        info = _get(port, f"/api/session/{sid}", password)       # {"data": {model: {id, variant}, agent, time}}
        info = info.get("data") if isinstance(info, dict) else None
        if not isinstance(info, dict):                  # older OpenCode: the session itself
            info = _get(port, f"/session/{sid}", password)
        if isinstance(info, dict):
            m = info.get("model")
            if isinstance(m, dict):
                model = m.get("id") or m.get("modelID")
                variant = m.get("variant") if isinstance(m.get("variant"), str) else None
            elif isinstance(info.get("modelID"), str):
                model = info["modelID"]
            agent = info.get("agent") if isinstance(info.get("agent"), str) else None
            title = real_title(info.get("title"))
            t = info.get("time")
            if isinstance(t, dict) and isinstance(t.get("updated"), (int, float)):
                updated = int(t["updated"])
    if model is None:
        # no session yet (a fresh TUI) or none known: the configured default model, as the other agents' cards show theirs
        cfg = _get(port, "/config", password)
        if isinstance(cfg, dict) and isinstance(cfg.get("model"), str):
            model = cfg["model"].rsplit("/", 1)[-1] or None
    act = reply = None
    if state == "busy" and sid:
        msgs = _get(port, f"/session/{sid}/message?limit=1", password)
        if isinstance(msgs, list) and msgs and isinstance(msgs[-1], dict):
            act = activity_from_parts(msgs[-1].get("parts"))
            reply = reply_key(msgs[-1])
    health = _get(port, "/global/health", password)
    version = health.get("version") if isinstance(health, dict) and isinstance(health.get("version"), str) else None
    st = AgentStatus(pid=pid, session_id=sid or "", name=None, name_source=None, status=state,
                      status_updated_ms=updated, waiting_for=None, cwd=None)
    return st, Meta(model=model, question=question, variant=variant, agent=agent, activity=act,
                    version=version, title=title, reply=reply)


def _read_status2(port: int, pid: int, session: str | None, since_ms: int | None, password: str | None,
                  data: dict) -> tuple[AgentStatus | None, Meta | None]:
    """OpenCode 2's state from the TUI's server API (SPEC §36): a session in `/api/session/active` is busy;
    pending `/api/session/<id>/permission` (or `/form`) makes it needs-you. Newest message first from
    `/api/session/<id>/message?limit=1`."""
    busy = [k for k in data.keys() if isinstance(k, str)]
    sid = busy[0] if busy else session
    question = waiting = False
    if sid:
        form = _get(port, f"/api/session/{sid}/form", password)
        flist = form.get("data") if isinstance(form, dict) else None
        question = isinstance(flist, list) and len(flist) > 0
        perm = _get(port, f"/api/session/{sid}/permission", password)
        plist = perm.get("data") if isinstance(perm, dict) else None
        waiting = question or (isinstance(plist, list) and len(plist) > 0)
    state = "waiting" if waiting else ("busy" if sid is not None and sid in busy else "idle")
    model = variant = agent = title = version = None
    updated = since_ms if since_ms else int(time.time() * 1000)
    if sid:
        info = _get(port, f"/api/session/{sid}", password)
        info = info.get("data") if isinstance(info, dict) else None
        if isinstance(info, dict):
            m = info.get("model")
            if isinstance(m, dict):
                model = m.get("id") or m.get("modelID")
                variant = m.get("variant") if isinstance(m.get("variant"), str) else None
            elif isinstance(info.get("modelID"), str):
                model = info["modelID"]
            agent = info.get("agent") if isinstance(info.get("agent"), str) else None
            title = real_title(info.get("title"))
            t = info.get("time")
            if isinstance(t, dict) and isinstance(t.get("updated"), (int, float)):
                updated = int(t["updated"])
            elif isinstance(info.get("updated"), (int, float)):
                updated = int(info["updated"])
    if model is None:
        # no session yet (or not created until the first message): the configured default model, as the other agents' cards show theirs
        md = _get(port, "/api/model/default", password)
        mdata = md.get("data") if isinstance(md, dict) else None
        if isinstance(mdata, dict) and isinstance(mdata.get("id"), str):
            model = mdata["id"]
    health = _get(port, "/api/info", password)
    if isinstance(health, dict) and isinstance(health.get("version"), str):
        version = health["version"]
    act = reply = None
    if state == "busy" and sid:
        msgs = _get(port, f"/api/session/{sid}/message?limit=1", password)
        mdata = msgs.get("data") if isinstance(msgs, dict) else None
        if isinstance(mdata, list) and mdata and isinstance(mdata[0], dict) and mdata[0].get("type") == "assistant":
            act = activity_from_parts(mdata[0].get("content"))
            reply = reply_key(mdata[0])
    st = AgentStatus(pid=pid, session_id=sid or "", name=None, name_source=None, status=state,
                      status_updated_ms=updated, waiting_for=None, cwd=None)
    return st, Meta(model=model, question=question, variant=variant, agent=agent, activity=act,
                    version=version, title=title, reply=reply)


_DEFAULT_TITLE_RE = re.compile(r"^(new|child) session\b", re.I)


def real_title(title) -> str | None:
    """An OpenCode session title that it generated from the conversation; None for its placeholder
    ("New session - 2026-…", "Child session - …") and for anything that is not a non-empty string."""
    if not isinstance(title, str) or not title.strip() or _DEFAULT_TITLE_RE.match(title.strip()):
        return None
    return title.strip()


def session_title(port, sid: str, password: str | None = None) -> str | None:
    """The session's own title (see real_title), or None."""
    try:
        port = int(port)
    except (TypeError, ValueError):
        return None
    info = _get(port, f"/api/session/{sid}", password)
    info = info.get("data") if isinstance(info, dict) else None
    if not isinstance(info, dict):                 # OpenCode 1: the session itself, not {"data": ...}
        info = _get(port, f"/session/{sid}", password)
    return real_title(info.get("title")) if isinstance(info, dict) else None


def first_message(port, sid: str, words: int = 12, password: str | None = None) -> str | None:
    """The first words of the first user message's text in the session, or None."""
    try:
        port = int(port)
    except (TypeError, ValueError):
        return None
    msgs = _get(port, f"/api/session/{sid}/message?limit=200", password)
    data = msgs.get("data") if isinstance(msgs, dict) else None
    if isinstance(data, list):                      # OpenCode 2: newest first; the oldest user message is the first
        best = None
        for m in data:
            if not isinstance(m, dict) or m.get("type") != "user":
                continue
            t = m.get("time")
            created = t.get("created") if isinstance(t, dict) else None
            text = " ".join((m.get("text") or "").split())
            if not text:
                continue
            if best is None or (created is not None and best[0] is None) or \
               (created is not None and best[0] is not None and created < best[0]):
                best = (created, text)
        if best is not None:
            return " ".join(best[1].split(" ")[:words])
    msgs = _get(port, f"/session/{sid}/message", password)
    if not isinstance(msgs, list):
        return None
    for m in msgs:
        if not isinstance(m, dict):
            continue
        info = m.get("info") if isinstance(m.get("info"), dict) else m
        if info.get("role") != "user":
            continue
        for part in m.get("parts") or ():
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str) \
                    and not part.get("synthetic"):
                text = " ".join(part["text"].split())
                if text:
                    return " ".join(text.split(" ")[:words])
    return None
