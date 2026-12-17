"""share/paste-image.sh (SPEC §57): Ctrl+V with an image on this machine's clipboard pastes the path of the image
written on the host of the session shown; anything else sends Ctrl+V on. The host and the ui are throwaway tmux servers
(forcetest-paste-*), a fake xclip/wl-paste/ssh serves the clipboard, and a pane named `claude` logs every byte
pasted into it. Never the live sockets."""
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import time
import uuid
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PASTE_IMAGE = ROOT / "share" / "paste-image.sh"

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux")

MAX = 20 * 1024 * 1024
# on macOS the script reads the clipboard with osascript (no fake for it), so the tests that need an image from the
# fake xclip/wl-paste run where those tools are used
linux_clipboard = pytest.mark.skipif(sys.platform == "darwin", reason="macOS reads its clipboard with osascript")

# A pane whose program is named `claude` (or a version, as the native install shows on macOS, or something else) reads
# every byte the host tmux writes into it (bracketed pastes included) into a log file. It is a copy of `cat` under that
# name, in raw mode, after telling tmux it is in bracketed-paste mode, exactly as Claude Code would. Not Python: on
# macOS the framework build re-executes itself and always shows as `Python`.
PANE = "printf '\\033[?2004h'; stty raw -echo -iexten; exec {prog} >> {log}"


FAKE_XCLIP = """#!/bin/sh
echo "$*" >> "{log}"
t=""
while [ $# -gt 0 ]; do
  case "$1" in
    -t) t=$2 ;;
  esac
  shift
done
case "$t" in
  TARGETS) printf '%s' "{targets}" ;;
  image/png) cat "{png}" ;;
  image/jpeg) cat "{jpg}" ;;
esac
"""

FAKE_WLPASTE = """#!/bin/sh
echo "$*" >> "{log}"
if [ "$1" = "--list-types" ]; then printf '%s' "{types}"; exit 0; fi
t=""
while [ $# -gt 0 ]; do
  if [ "$1" = "--type" ]; then t=$2; fi
  shift
done
case "$t" in
  image/png) cat "{png}" ;;
  image/jpeg) cat "{jpg}" ;;
esac
"""

FAKE_SSH = """#!/bin/sh
# a plain-ssh host: drop -o option pairs and the destination, then the remote shell runs the rest
echo "$*" >> "{log}"
while [ $# -gt 0 ] && [ "$1" = "-o" ]; do shift 2; done
[ $# -gt 0 ] && shift
exec sh -c "$*"
"""


def _png(w=2, h=2):
    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(t, data):
        return struct.pack(">I", len(data)) + t + data + struct.pack(">I", zlib.crc32(t + data) & 0xFFFFFFFF)

    ihdr = chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
    raw = b"".join(b"\x00" + b"\x01\x02\x03" * w for _ in range(h))
    idat = chunk(b"IDAT", zlib.compress(raw))
    return sig + ihdr + idat + chunk(b"IEND", b"")


def _tmux(server, *args, check=False):
    return subprocess.run(["tmux", "-L", server, "-f", "/dev/null", *args],
                         capture_output=True, text=True, check=check)


def _poll(fn, expect, timeout=6.0, what=""):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = fn()
        if last == expect:
            return last
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what or expect!r}, last {last!r}")


@pytest.fixture
def paste_backend(tmp_path):
    tag = uuid.uuid4().hex[:10]
    ui = f"forcetest-paste-{tag}-ui"
    host = f"forcetest-paste-{tag}"
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    bindir = str(bin_)

    png = tmp_path / "p.png"
    jpg = tmp_path / "p.jpg"
    png_big = tmp_path / "pbig.png"
    png_bytes = _png()
    png.write_bytes(png_bytes)
    jpg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01fakejpeg"
    jpg.write_bytes(jpg_bytes)
    png_big.write_bytes(png_bytes + b"\x00" * (MAX + 1 - len(png_bytes)))

    spawned = []
    sockets = []
    paste_dirs = []

    def clean():
        for s in spawned:
            subprocess.run(["tmux", "-L", s, "kill-server"], capture_output=True)
        for f in sockets:
            try:
                Path(f).unlink()
            except FileNotFoundError:
                pass
        for d in paste_dirs:
            for f in Path(d).glob("force-paste-*"):
                try:
                    f.unlink()
                except FileNotFoundError:
                    pass

    def make(*, role="agent", claude=True, nested=True, display=":99", wayland=None, ssh=False,
             xclip_targets="TARGETS\nimage/png\ntext/plain\n", wl_types="image/jpeg\n",
             host_tmux=None, nested_client=None, big=False):
        host_tmux = host_tmux or (f"ssh -o BatchMode=yes fakehost tmux -L {host}" if ssh else f"tmux -L {host}")
        img = png if not big else png_big
        xlog, wllog, sshlog = (tmp_path / f"xclip-{tag}.log",
                                tmp_path / f"wl-{tag}.log", tmp_path / f"ssh-{tag}.log")
        for f in (xlog, wllog, sshlog):
            f.write_text("")
        (bin_ / "xclip").write_text(FAKE_XCLIP.format(log=xlog, targets=xclip_targets, png=img, jpg=jpg))
        (bin_ / "xclip").chmod(0o755)
        (bin_ / "wl-paste").write_text(FAKE_WLPASTE.format(log=wllog, types=wl_types, png=img, jpg=jpg))
        (bin_ / "wl-paste").chmod(0o755)
        (bin_ / "ssh").write_text(FAKE_SSH.format(log=sshlog))
        (bin_ / "ssh").chmod(0o755)

        logf = tmp_path / f"pane-{tag}.log"
        name = claude if isinstance(claude, str) else ("claude" if claude else "notclaude")
        prog = tmp_path / "progs" / name
        prog.parent.mkdir(exist_ok=True)
        if not prog.exists():
            shutil.copy(shutil.which("cat"), prog)
        hostcmd = PANE.format(prog=shlex.quote(str(prog)), log=shlex.quote(str(logf)))
        _tmux(host, "new-session", "-d", "-s", "s1", "-x", "120", "-y", "40", hostcmd, check=True)
        spawned.append(host)

        def cur_cmd():
            return _tmux(host, "display", "-p", "-t", "s1:0.0", "#{pane_current_command}").stdout.strip()

        _poll(cur_cmd, name, what="pane command")

        uicmd = (f"env -u TMUX tmux -L {host} attach -t s1" if nested
                 else PANE.format(prog=shlex.quote(str(prog)), log=shlex.quote(str(logf))))
        _tmux(ui, "new-session", "-d", "-s", "ui", "-x", "100", "-y", "30", uicmd, check=True)
        spawned.append(ui)

        nc = ""
        if nested:
            deadline = time.time() + 6.0
            while time.time() < deadline:
                out = _tmux(host, "list-clients", "-F", "#{client_name}").stdout.strip().splitlines()
                if out:
                    nc = out[0]
                    break
                time.sleep(0.05)
            assert nc, "the nested client never attached"

        wimsg = _tmux(ui, "display", "-p", "-t", "ui", "#{window_id}").stdout.strip()
        sock = _tmux(ui, "display", "-p", "-t", "ui", "#{socket_path}").stdout.strip()
        uipane = _tmux(ui, "display", "-p", "-t", "ui", "#{pane_id}").stdout.strip()
        nc_val = nested_client if nested_client is not None else nc
        for k, v in (("@force_host", "testhost"), ("@force_host_tmux", host_tmux), ("@force_nested", nc_val)):
            _tmux(ui, "set-option", "-w", "-t", wimsg, k, v, check=True)

        hsock = _tmux(host, "display", "-p", "-t", "s1", "#{socket_path}").stdout.strip()
        sockets.extend([hsock, sock])
        hdir = _tmux(host, "display", "-p", "-t", "s1", "#{d:socket_path}").stdout.strip()
        paste_dirs.append(hdir)

        return dict(ui=ui, host=host, sock=sock, win=wimsg, pane=uipane, logf=logf,
                   xlog=xlog, wllog=wllog, sshlog=sshlog, hdir=hdir,
                   preexisting=set(Path(hdir).glob("force-paste-*")),
                   png_bytes=img.read_bytes(), jpg_bytes=jpg_bytes,
                   display=display, wayland=wayland, role=role)

    def run(ctx):
        env = dict(os.environ)
        env["PATH"] = bindir + os.pathsep + env["PATH"]
        env["TMPDIR"] = str(tmp_path)
        for k in ("DISPLAY", "WAYLAND_DISPLAY", "WSL_DISTRO_NAME"):
            env.pop(k, None)
        if ctx["display"]:
            env["DISPLAY"] = ctx["display"]
        if ctx["wayland"]:
            env["WAYLAND_DISPLAY"] = ctx["wayland"]
        return subprocess.run(["sh", str(PASTE_IMAGE), ctx["sock"], ctx["win"], ctx["pane"], ctx["role"]],
                             env=env, capture_output=True, text=True, timeout=30)

    try:
        yield make, run
    finally:
        clean()


def _new_paste_files(ctx):
    return set(Path(ctx["hdir"]).glob("force-paste-*")) - ctx["preexisting"]


def _pasted_path(ctx):
    files = list(_new_paste_files(ctx))
    assert len(files) == 1, files
    return files[0]


@linux_clipboard
def test_x11_image_arrives_byte_identical_and_its_path_is_pasted(paste_backend):
    make, run = paste_backend
    ctx = make()
    run(ctx)
    f = _pasted_path(ctx)
    assert re.fullmatch(r"force-paste-\d{8}-\d{6}-\d+\.png", f.name)
    assert f.read_bytes() == ctx["png_bytes"]
    _poll(lambda: ctx["logf"].read_bytes(), b"\x1b[200~" + str(f).encode() + b"\x1b[201~", what="the pane's bytes")


@linux_clipboard
def test_wayland_is_preferred_over_x11(paste_backend):
    make, run = paste_backend
    ctx = make(wayland="wayland-0", display=":99", wl_types="image/jpeg\n")
    run(ctx)
    f = _pasted_path(ctx)
    assert f.suffix == ".jpg" and f.read_bytes() == ctx["jpg_bytes"]
    _poll(lambda: ctx["logf"].read_bytes(), b"\x1b[200~" + str(f).encode() + b"\x1b[201~", what="the pane's bytes")
    assert ctx["xlog"].read_text().strip() == ""


def test_no_image_passes_ctrl_v(paste_backend):
    make, run = paste_backend
    ctx = make(xclip_targets="TARGETS\ntext/plain\n")
    run(ctx)
    _poll(lambda: ctx["logf"].read_bytes(), b"\x16", what="the pane's bytes")
    assert not _new_paste_files(ctx)


def test_no_display_passes_ctrl_v(paste_backend):
    make, run = paste_backend
    ctx = make(display=None, wayland=None)
    run(ctx)
    _poll(lambda: ctx["logf"].read_bytes(), b"\x16", what="the pane's bytes")
    assert ctx["xlog"].read_text().strip() == ""
    assert ctx["wllog"].read_text().strip() == ""
    assert not _new_paste_files(ctx)


def test_non_agent_role_passes_ctrl_v(paste_backend):
    make, run = paste_backend
    ctx = make(role="sidebar")
    run(ctx)
    _poll(lambda: ctx["logf"].read_bytes(), b"\x16", what="the pane's bytes")
    assert ctx["xlog"].read_text().strip() == ""
    assert ctx["wllog"].read_text().strip() == ""
    assert not _new_paste_files(ctx)


@linux_clipboard
def test_native_install_named_by_its_version_gets_the_image(paste_backend):
    make, run = paste_backend
    ctx = make(claude="2.1.332")
    run(ctx)
    f = _pasted_path(ctx)
    assert f.read_bytes() == ctx["png_bytes"]
    _poll(lambda: ctx["logf"].read_bytes(), b"\x1b[200~" + str(f).encode() + b"\x1b[201~", what="the pane's bytes")


def test_pane_that_is_not_claude_passes_ctrl_v(paste_backend):
    make, run = paste_backend
    ctx = make(claude=False)
    run(ctx)
    _poll(lambda: ctx["logf"].read_bytes(), b"\x16", what="the pane's bytes")
    assert not _new_paste_files(ctx)


def test_no_nested_client_passes_ctrl_v(paste_backend):
    make, run = paste_backend
    ctx = make(nested=False)
    run(ctx)
    _poll(lambda: ctx["logf"].read_bytes(), b"\x16", what="the pane's bytes")
    assert not _new_paste_files(ctx)


@linux_clipboard
def test_plain_ssh_quotes_the_host_calls(paste_backend):
    make, run = paste_backend
    ctx = make(ssh=True)
    run(ctx)
    assert ctx["sshlog"].read_text().strip() != ""
    f = _pasted_path(ctx)
    assert f.suffix == ".png" and f.read_bytes() == ctx["png_bytes"]
    _poll(lambda: ctx["logf"].read_bytes(), b"\x1b[200~" + str(f).encode() + b"\x1b[201~", what="the pane's bytes")


@linux_clipboard
def test_over_20_mib_is_not_pasted(paste_backend):
    make, run = paste_backend
    ctx = make(big=True)
    run(ctx)
    time.sleep(0.5)
    assert not _new_paste_files(ctx)
    assert ctx["logf"].read_bytes() == b""


@pytest.mark.skipif(bool(shutil.which("xclip") or shutil.which("wl-paste")), reason="a real clipboard tool on PATH")
@linux_clipboard
def test_desktop_without_a_clipboard_tool_says_what_to_install(paste_backend):
    make, run = paste_backend
    ctx = make()
    bindir = Path(ctx["xlog"]).parent / "bin"
    for tool in ("xclip", "wl-paste"):
        (bindir / tool).unlink()
    # a detached ui shows no message: a tmux wrapper logs what the script asks it to show
    calls = Path(ctx["xlog"]).parent / "tmux-calls.log"
    (bindir / "tmux").write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\nexec {shutil.which("tmux")} "$@"\n')
    (bindir / "tmux").chmod(0o755)
    run(ctx)
    _poll(lambda: ctx["logf"].read_bytes(), b"\x16", what="Ctrl+V passed on")
    assert not _new_paste_files(ctx)
    shown = [line for line in calls.read_text().splitlines() if "display-message" in line]
    assert len(shown) == 1 and "install wl-clipboard (Wayland) or xclip (X11)" in shown[0], shown


# A Claude Code stand-in that reads the image the moment its path is pasted, as Claude Code does: it logs the size
# the file has then. Linux only (`exec -a` names the program `claude`; tmux reads that name from /proc/PID/cmdline).
READER = r"""
import os, sys, tty
tty.setraw(0)
sys.stdout.write("\033[?2004h"); sys.stdout.flush()
buf = b""
while True:
    b = os.read(0, 65536)
    if not b:
        break
    buf += b
    if b"\033[201~" in buf:
        path = buf.split(b"\033[200~", 1)[1].split(b"\033[201~", 1)[0].decode()
        with open(sys.argv[1], "a") as log:
            log.write(f"{os.path.getsize(path)}\n")
        buf = b""
"""


@linux_clipboard
@pytest.mark.skipif(shutil.which("bash") is None, reason="no bash")
def test_the_path_is_pasted_only_once_the_whole_image_is_written(paste_backend, tmp_path):
    # tmux's save-buffer is done once the file's bytes are on their way, not once they are written: a path pasted in
    # the same call reached Claude Code while the file was still short, and the API refused the cut-off image
    make, run = paste_backend
    ctx = make()
    reader = tmp_path / "reader.py"
    reader.write_text(READER)
    sizes = tmp_path / "sizes.log"
    sizes.write_text("")
    img = tmp_path / "p.png"
    img.write_bytes(ctx["png_bytes"] + os.urandom(16 * 1024 * 1024))
    want = img.stat().st_size
    cmd = f"bash -c {shlex.quote(f'exec -a claude {shlex.quote(sys.executable)} {reader} {sizes}')}"
    _tmux(ctx["host"], "respawn-pane", "-k", "-t", "s1:0.0", cmd, check=True)
    _poll(lambda: _tmux(ctx["host"], "display", "-p", "-t", "s1:0.0", "#{pane_current_command}").stdout.strip(),
          "claude", what="the reader in the pane")
    for _ in range(3):
        run(ctx)
    _poll(lambda: len(sizes.read_text().split()), 3, timeout=20, what="three pastes read")
    assert sizes.read_text().split() == [str(want)] * 3
