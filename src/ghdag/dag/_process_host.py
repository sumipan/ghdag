"""Local and SSH subprocess launch and process-group control for DAG tasks."""

from __future__ import annotations

import logging
import os
import shlex
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from ghdag.core.engine_spec import ENGINE_SPECS, InputMode, launch_env_names
from ghdag.core.exceptions import ConfigError
from ghdag.dag._nodes import NodeSpec

logger = logging.getLogger(__name__)

WRAPPER_STARTED_MARKER = b"ghdag-wrap: started\n"
QUOTA_REPORTS_BEGIN_MARKER = b"ghdag-quota-reports: begin\n"
QUOTA_REPORTS_END_MARKER = b"ghdag-quota-reports: end\n"
TASK_RECORDS_BEGIN_MARKER = b"ghdag-task-records: begin\n"
TASK_RECORDS_END_MARKER = b"ghdag-task-records: end\n"
ENV_TASK_UUID = "GHDAG_TASK_UUID"

_SSH_ARGV: list[str] = [
    "ssh",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=5",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=4",
]


@dataclass(frozen=True)
class NodeInputs:
    files: tuple[tuple[Path, str], ...]
    command: str


@dataclass(frozen=True)
class PushError:
    message: str
    unreachable: bool


class NodeInputError(ConfigError):
    code = "NODE_INPUT_INVALID"

    def __init__(self, path: str, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(reason, hint=f"check the node input file {path}")


def _resolve_against(path_str: str, base_dir: str) -> str:
    if os.path.isabs(path_str):
        return path_str
    return os.path.join(base_dir, path_str)


def _normalize_rel(path_str: str, base_dir: str) -> tuple[Path, str]:
    base_real = os.path.realpath(base_dir)
    file_real = os.path.realpath(_resolve_against(path_str, base_dir))
    rel = os.path.relpath(file_real, base_real)
    if rel.startswith("..") or os.path.isabs(rel):
        raise NodeInputError(path_str, "path outside base directory")
    if "\n" in rel or "\0" in rel:
        raise NodeInputError(path_str, "invalid relative path")
    return Path(file_real), rel


def node_rel_path(path_str: str, base_dir: str) -> str:
    """Return the path of a local file as delivered under the node workdir."""
    return _normalize_rel(path_str, base_dir)[1]


_REDO_ENV_PREFIX = "GHDAG_REDO_"
_REDO_PATH_KEYS = ("GHDAG_REDO_REASON_PATH", "GHDAG_REDO_PREVIOUS_RESULT")


def _redo_env_prefix(redo_env: Mapping[str, str]) -> str:
    """Shell ``export`` that puts ``GHDAG_REDO_*`` in the node task environment.

    Relative paths are made absolute against the node workdir (the wrapper's
    ``$PWD`` when the command starts).
    """
    parts: list[str] = []
    for key in sorted(redo_env):
        if not key.startswith(_REDO_ENV_PREFIX) or not key[len(_REDO_ENV_PREFIX):].isidentifier():
            continue
        value = redo_env[key]
        if key in _REDO_PATH_KEYS and not os.path.isabs(value):
            parts.append(f'{key}="$PWD"/{shlex.quote(value)}')
        else:
            parts.append(f"{key}={shlex.quote(value)}")
    if not parts:
        return ""
    return f"export {' '.join(parts)}; "


def _engine_env_prefix(engine_env: Mapping[str, str]) -> str:
    """Shell ``export`` for engine launch variables (identifier names only)."""
    parts = [
        f"{key}={shlex.quote(engine_env[key])}"
        for key in sorted(engine_env)
        if key.isidentifier()
    ]
    if not parts:
        return ""
    return f"export {' '.join(parts)}; "


def _read_non_empty(path: Path) -> None:
    if not path.is_file():
        raise NodeInputError(str(path), "file not found")
    data = path.read_bytes()
    if not data:
        raise NodeInputError(str(path), "file is empty")
    if b"\0" in data:
        raise NodeInputError(str(path), "file contains NUL")


def plan_node_inputs(
    command: str,
    engine: str | None,
    dep_result_paths: Sequence[str],
    base_dir: str,
) -> NodeInputs:
    """Plan files to push to a node and the rewritten launch command."""
    by_rel: dict[str, Path] = {}
    command_out = command

    for dep_path in dep_result_paths:
        if not dep_path:
            continue
        candidate = Path(_resolve_against(dep_path, base_dir))
        if not candidate.is_file():
            continue
        data = candidate.read_bytes()
        if not data:
            continue
        if b"\0" in data:
            raise NodeInputError(dep_path, "file contains NUL")
        resolved, rel = _normalize_rel(dep_path, base_dir)
        by_rel[rel] = resolved

    spec = ENGINE_SPECS.get(engine) if engine else None
    if spec is not None and spec.input_mode == InputMode.ARGV:
        parts = shlex.split(command)
        if parts:
            order_path = parts[-1]
            resolved, rel = _normalize_rel(order_path, base_dir)
            _read_non_empty(resolved)
            by_rel[rel] = resolved
            parts[-1] = rel
            command_out = shlex.join(parts)

    files = tuple((by_rel[rel], rel) for rel in sorted(by_rel))
    return NodeInputs(files=files, command=command_out)


def build_push_receiver_script() -> str:
    """Return bash that reads framed files from stdin onto the node workdir.

    Only bash 3.2 builtins and POSIX tools are used (no ``read -N``), so the
    receiver runs on macOS nodes as well.
    """
    return (
        'cd -- "$1" || exit 125; '
        "export LC_ALL=C; "
        "while IFS= read -r p; do "
        '[ -z "$p" ] && break; '
        'case "$p" in /*|*..*) '
        'echo "ghdag-push: refused path: $p" >&2; exit 1;; esac; '
        "IFS= read -r n || exit 1; "
        "case \"$n\" in ''|*[!0-9]*) "
        'echo "ghdag-push: bad size for $p: $n" >&2; exit 1;; esac; '
        'd="${p%/*}"; '
        'if [ "$d" != "$p" ]; then mkdir -p -- "$d" || exit 1; fi; '
        'dd of="$p" bs=1 count="$n" 2>/dev/null || exit 1; '
        '[ "$(wc -c < "$p" | tr -d \' \')" = "$n" ] || { '
        'echo "ghdag-push: short read for $p" >&2; exit 1; }; '
        "done"
    )


def split_wrapper_marker(stderr: bytes) -> tuple[bool, bytes]:
    """Detect the remote wrapper started marker and strip it from *stderr*."""
    if WRAPPER_STARTED_MARKER in stderr:
        cleaned = stderr.replace(WRAPPER_STARTED_MARKER, b"", 1)
        return True, cleaned
    return False, stderr


def _split_marked_block(
    stderr: bytes, begin: bytes, end: bytes,
) -> tuple[bytes, list[bytes]]:
    """Extract non-empty lines between *begin* and *end*, keeping outer stderr."""
    idx = stderr.rfind(begin)
    if idx == -1:
        return stderr, []
    before = stderr[:idx]
    if before.endswith(b"\n"):
        before = before[:-1]
    block = stderr[idx + len(begin) :]
    end_idx = block.find(end)
    if end_idx == -1:
        body = block
        after = b""
    else:
        body = block[:end_idx]
        after = block[end_idx + len(end) :]
    lines = [line for line in body.splitlines() if line.strip()]
    if not after:
        return before, lines
    tail = after.lstrip(b"\n")
    if before:
        if not before.endswith(b"\n"):
            before = before + b"\n"
        return before + tail, lines
    return tail, lines


def split_quota_reports(stderr: bytes) -> tuple[bytes, list[bytes]]:
    """Extract quota report lines from the tail of remote *stderr*."""
    return _split_marked_block(
        stderr, QUOTA_REPORTS_BEGIN_MARKER, QUOTA_REPORTS_END_MARKER,
    )


def split_task_records(stderr: bytes) -> tuple[bytes, list[bytes]]:
    """Extract task record JSONL lines from remote *stderr*."""
    return _split_marked_block(
        stderr, TASK_RECORDS_BEGIN_MARKER, TASK_RECORDS_END_MARKER,
    )


def _stderr_tail(stderr: bytes, lines: int = 3) -> str:
    """Return the last *lines* lines of *stderr* joined by `` | ``."""
    text = stderr.decode("utf-8", errors="replace").strip()
    if not text or lines <= 0:
        return ""
    return " | ".join(text.splitlines()[-lines:])


def build_push_argv(node: NodeSpec) -> list[str]:
    """Build argv for ``ssh`` to run the push receiver on *node*."""
    wrapper = build_push_receiver_script()
    remote_parts = [
        "bash",
        "-c",
        shlex.quote(wrapper),
        "ghdag-push",
        shlex.quote(node.workdir),
    ]
    remote = " ".join(remote_parts)
    return [*_SSH_ARGV, node.ssh, remote]


def build_release_argv(node: NodeSpec, rels: Sequence[str]) -> list[str]:
    """Build argv for ``ssh`` to remove pushed files from *node*."""
    if not rels:
        return []
    quoted = " ".join(shlex.quote(rel) for rel in rels)
    remote = f"cd -- {shlex.quote(node.workdir)} && rm -f -- {quoted}"
    return [*_SSH_ARGV, node.ssh, remote]


def _encode_push_payload(files: Sequence[tuple[Path, str]]) -> bytes:
    chunks: list[bytes] = []
    for path, rel in files:
        data = path.read_bytes()
        header = f"{rel}\n{len(data)}\n".encode()
        chunks.append(header)
        chunks.append(data)
    return b"".join(chunks)

@dataclass(frozen=True)
class StdinRedirect:
    """A ``< file`` stdin redirect found in a command string."""

    path: str  # the redirect target with shell quoting removed
    start: int  # index of the "<" in the command
    end: int  # index just after the target word in the command


_WORD_END = frozenset(" \t\n;|&<>()")


def _read_redirect_word(command: str, pos: int) -> tuple[str, int] | None:
    """Read one shell word at *pos*; ``None`` when a quote is not closed."""
    out: list[str] = []
    n = len(command)
    i = pos
    while i < n:
        ch = command[i]
        if ch in _WORD_END:
            break
        if ch == "\\":
            if i + 1 >= n:
                out.append(ch)
                i += 1
                continue
            out.append(command[i + 1])
            i += 2
        elif ch == "'":
            close = command.find("'", i + 1)
            if close < 0:
                return None
            out.append(command[i + 1 : close])
            i = close + 1
        elif ch == '"':
            i += 1
            while True:
                if i >= n:
                    return None
                c = command[i]
                if c == '"':
                    i += 1
                    break
                if c == "\\" and i + 1 < n:
                    out.append(command[i + 1])
                    i += 2
                else:
                    out.append(c)
                    i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out), i


def find_stdin_redirect(command: str) -> StdinRedirect | None:
    """Find the first ``< file`` stdin redirect, honoring shell quoting.

    Here-documents and here-strings, a ``<`` inside quotes or escaped with a
    backslash, and ``<`` without following blanks are not redirects.
    """
    n = len(command)
    i = 0
    while i < n:
        ch = command[i]
        if ch == "\\":
            i += 2
        elif ch == "'":
            close = command.find("'", i + 1)
            if close < 0:
                return None
            i = close + 1
        elif ch == '"':
            i += 1
            while True:
                if i >= n:
                    return None
                if command[i] == "\\":
                    i += 2
                elif command[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
        elif ch == "<":
            run_end = i
            while run_end < n and command[run_end] == "<":
                run_end += 1
            if run_end - i > 1 or run_end >= n or command[run_end] not in " \t":
                i = run_end
                continue
            word_start = run_end
            while word_start < n and command[word_start] in " \t":
                word_start += 1
            word = _read_redirect_word(command, word_start)
            if word is None:
                return None
            path, end = word
            if end == word_start or not path:
                i = max(end, word_start)
                continue
            return StdinRedirect(path=path, start=i, end=end)
        else:
            i += 1
    return None


def replace_stdin_path(command: str, redirect: StdinRedirect, new_path: str) -> str:
    """Return *command* with the redirect target replaced by *new_path*."""
    return (
        command[: redirect.start]
        + "< "
        + shlex.quote(new_path)
        + command[redirect.end :]
    )


def split_stdin_redirect(command: str) -> tuple[str, str | None]:
    """Split a leading stdin redirect from *command* if present."""
    redirect = find_stdin_redirect(command)
    if redirect is None:
        return command, None
    return command[: redirect.start] + command[redirect.end :], redirect.path


def build_wrapper_script() -> str:
    """Return the remote bash wrapper executed via ``bash -c`` on the node."""
    return (
        'echo "ghdag-wrap: started" >&2; '
        'cd -- "$1" || exit 125; '
        'mkdir -p .ghdag || exit 125; '
        'f=".ghdag/$2.pgid"; '
        'qv=".ghdag/$2.quota-view.json"; '
        'qr=".ghdag/$2.quota-reports.jsonl"; '
        'tr=".ghdag/$2.records.jsonl"; '
        'rm -f "$qr"; '
        'export GHDAG_TASK_RECORDS="$(pwd)/$tr"; '
        'if [ -f "$qv" ]; then export GHDAG_QUOTA_VIEW="$(pwd)/$qv"; fi; '
        "exec 3>&2 2>/dev/null; "
        "set -m; "
        'if [ -n "$3" ]; then '
        'GHDAG_TASK_UUID="$2" GHDAG_PREVIOUS_ATTEMPT="$3" bash -o pipefail -c "$4" 2>&3 3>&- & '
        "else "
        'GHDAG_TASK_UUID="$2" bash -o pipefail -c "$4" 2>&3 3>&- & '
        "fi; "
        "pid=$!; "
        "set +m; "
        'echo "$pid" > "$f"; '
        'wait "$pid"; rc=$?; '
        'if [ -f "$tr" ] && [ -s "$tr" ]; then '
        '{ printf "\\n" >&3; '
        'printf "ghdag-task-records: begin\\n" >&3; '
        'cat "$tr" >&3; '
        'printf "ghdag-task-records: end\\n" >&3; '
        '} && rm -f "$tr"; '
        'fi; '
        'if [ -f "$qr" ] && [ -s "$qr" ]; then '
        'printf "\\n" >&3; '
        'printf "ghdag-quota-reports: begin\\n" >&3; '
        'cat "$qr" >&3; '
        'printf "ghdag-quota-reports: end\\n" >&3; '
        "fi; "
        'rm -f "$f" "$qr" "$qv" "${qv}.lock"; '
        'exit "$rc"'
    )


_GUI_LAUNCHER_SCRIPT = r"""[ "$(launchctl managername 2>/dev/null)" = Aqua ] && exec /bin/bash -c "$3"
umask 077
cd -- "$1" || exit 125
base="$PWD/.ghdag/gui"; pgid_file="$PWD/.ghdag/$2.pgid"; id="$2-$$"; dir="$base/$id"
domain="gui/$(id -u)"; prefix="ghdag.task."
mkdir -p "$base" || exit 125
find "$base" -mindepth 1 -maxdepth 1 -type d -mmin +1440 | while IFS= read -r old; do
  launchctl print "$domain/$prefix${old##*/}" >/dev/null 2>&1 || rm -rf "$old"
done
mkdir "$dir" || exit 125
cleanup() { launchctl bootout "$domain/$prefix$id" >/dev/null 2>&1; rm -rf "$dir"; }
stop() {
  pgid=$(cat "$pgid_file" 2>/dev/null) && kill -TERM -- "-$pgid" 2>/dev/null
  cleanup; exit 143
}
trap stop TERM INT HUP
cat > "$dir/in"; : > "$dir/out"; : > "$dir/err"
printf '%s\n' "$3" > "$dir/cmd.sh"
cat > "$dir/run.sh" <<'RUN'
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
cd "$HOME" || exit 125
/bin/bash "$1/cmd.sh"
echo $? > "$1/rc.tmp"; mv "$1/rc.tmp" "$1/rc"
RUN
cat > "$dir/job.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>Label</key><string>$prefix$id</string>
<key>ProgramArguments</key><array><string>/bin/bash</string><string>$dir/run.sh</string><string>$dir</string></array>
<key>StandardInPath</key><string>$dir/in</string>
<key>StandardOutPath</key><string>$dir/out</string>
<key>StandardErrorPath</key><string>$dir/err</string>
<key>RunAtLoad</key><true/>
</dict></plist>
PLIST
if ! launchctl bootstrap "$domain" "$dir/job.plist"; then
  echo "ghdag-gui: cannot start a job in the GUI session (is the user logged in?)" >&2
  rm -rf "$dir"; exit 96
fi
out=0; err=0
pump() {
  size=$(($(wc -c < "$dir/out")))
  [ "$size" -gt "$out" ] && tail -c +$((out+1)) "$dir/out" | head -c $((size-out)) && out=$size
  size=$(($(wc -c < "$dir/err")))
  [ "$size" -gt "$err" ] && tail -c +$((err+1)) "$dir/err" | head -c $((size-err)) >&2 && err=$size
}
ticks=0
while [ ! -f "$dir/rc" ]; do
  if [ $((ticks % 5)) -eq 0 ]; then
    parent=$(ps -o ppid= -p $$ | tr -d ' ')
    [ -n "$parent" ] && [ "$parent" != "$PPID" ] && stop
    if ! launchctl print "$domain/$prefix$id" >/dev/null 2>&1 && [ ! -f "$dir/rc" ]; then
      pump; echo "ghdag-gui: job ended without an exit code" >&2; cleanup; exit 95
    fi
  fi
  pump; sleep 0.2; ticks=$((ticks+1))
done
pump; rc=$(cat "$dir/rc"); cleanup; exit "$rc"
"""


def build_ssh_argv(
    node: NodeSpec,
    uuid: str,
    command: str,
    previous_attempt: str | None,
    redo_env: Mapping[str, str] | None = None,
    engine_env: Mapping[str, str] | None = None,
) -> list[str]:
    """Build argv for ``ssh`` to run *command* on *node*.

    ``redo_env`` (``GHDAG_REDO_*``) and ``engine_env`` (engine launch
    variables) are exported to the task command on the node.
    """
    wrapper = build_wrapper_script()
    if engine_env:
        command = _engine_env_prefix(engine_env) + command
    if redo_env:
        command = _redo_env_prefix(redo_env) + command
    remote_parts = [
        "bash",
        "-c",
        shlex.quote(wrapper),
        "ghdag-wrap",
        shlex.quote(node.workdir),
        shlex.quote(uuid),
        shlex.quote(previous_attempt or ""),
        shlex.quote(command),
    ]
    remote = " ".join(remote_parts)
    if node.session == "gui":
        remote = shlex.join(
            [
                "/bin/bash",
                "-c",
                _GUI_LAUNCHER_SCRIPT,
                "ghdag-gui",
                node.workdir,
                uuid,
                remote,
            ]
        )
    return [*_SSH_ARGV, node.ssh, remote]


def build_remote_signal_argv(
    node: NodeSpec,
    uuid: str,
    sig: signal.Signals,
) -> list[str]:
    """Build argv for ``ssh`` to signal a remote process group."""
    sig_name = "TERM" if sig == signal.SIGTERM else "KILL"
    pgid_file = f"{node.workdir}/.ghdag/{uuid}.pgid"
    remote = (
        f"f={shlex.quote(pgid_file)}; "
        'pgid=$(cat "$f" 2>/dev/null) || exit 1; '
        f"kill -{sig_name} -- -\"$pgid\""
    )
    return [*_SSH_ARGV, node.ssh, remote]


def _with_pid_file(argv: Sequence[str], pid_file: Path) -> list[str]:
    """Wrap *argv* so the started process claims *pid_file* with its own pid.

    The redirect runs under noclobber, so an existing file makes the wrapper
    exit with 75 instead of running the command.  The wrapper stays alive
    until the command ends and records its exit status atomically in the
    ``.exit`` file next to *pid_file*.  The wrapper re-raises the signal only
    when ``rc - 128`` is a real signal number.
    """
    script = (
        'set -C; printf "%s\\n" "$$" > "$0" || exit 75; set +C\n'
        'e=$1; shift\n'
        '"$@"; rc=$?\n'
        'printf "%s\\n" "$rc" > "$e.tmp" && mv -f "$e.tmp" "$e"\n'
        'if [ "$rc" -gt 128 ] && kill -l "$((rc - 128))" >/dev/null 2>&1; then kill -"$((rc - 128))" "$$"; fi\n'
        'exit "$rc"'
    )
    return [
        "/bin/sh",
        "-c",
        script,
        str(pid_file),
        str(pid_file.with_suffix(".exit")),
        *argv,
    ]


class LocalProcessHost:
    """Start task subprocesses and signal their process groups on the local machine."""

    def start(
        self,
        command: str,
        *,
        cwd: str | None,
        env: dict[str, str],
        capture_stdout: bool,
        pid_file: Path | None = None,
    ) -> subprocess.Popen[bytes]:
        argv = ["bash", "-o", "pipefail", "-c", command]
        if pid_file is not None:
            argv = _with_pid_file(argv, pid_file)
        return subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            start_new_session=True,
            stdout=subprocess.PIPE if capture_stdout else None,
        )

    def terminate_tree(self, proc: subprocess.Popen[bytes]) -> None:
        self._signal_tree(proc, signal.SIGTERM)

    def kill_tree(self, proc: subprocess.Popen[bytes]) -> None:
        self._signal_tree(proc, signal.SIGKILL)

    def group_exists(self, pgid: int) -> bool:
        """Return True if any process in the group is still alive."""
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def terminate_group(self, pgid: int) -> None:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass  # group already exited; nothing to signal
        except PermissionError:
            logger.warning(
                "killpg(%s, SIGTERM) denied; check that the runner user may signal this process group",
                pgid,
                exc_info=True,
            )

    def kill_group(self, pgid: int) -> None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # group already exited; nothing to signal
        except PermissionError:
            logger.warning(
                "killpg(%s, SIGKILL) denied; check that the runner user may signal this process group",
                pgid,
                exc_info=True,
            )

    def group_id(self, pid: int) -> int | None:
        try:
            return os.getpgid(pid)
        except OSError:
            return None

    def _signal_tree(self, proc: subprocess.Popen[bytes], sig: signal.Signals) -> None:
        """Send *sig* to the task process group, falling back to the leader only."""
        pgid = proc.pid
        runner_pgid = os.getpgrp()
        if isinstance(pgid, int) and pgid == runner_pgid:
            logger.warning(
                "Refusing to signal runner process group %s; falling back to leader"
                "; child processes of the task may keep running, stop them by hand",
                pgid,
            )
        elif isinstance(pgid, int):
            try:
                os.killpg(pgid, sig)
                return
            except ProcessLookupError:
                return
            except OSError:
                logger.warning(
                    "Failed to signal process group %s with %s; falling back to leader"
                    "; child processes of the task may keep running, stop them by hand",
                    pgid,
                    sig,
                    exc_info=True,
                )
        if proc.poll() is not None:
            return
        if sig == signal.SIGKILL:
            proc.kill()
        else:
            proc.terminate()


class SshProcessHost:
    """Launch tasks on a remote host via SSH and signal remote process groups."""

    def __init__(self, node: NodeSpec) -> None:
        self._node = node
        self._local = LocalProcessHost()
        self._pid_to_uuid: dict[int, str] = {}
        self._uuid_to_rels: dict[str, frozenset[str]] = {}
        self._rel_refcount: dict[str, int] = {}

    @property
    def node(self) -> NodeSpec:
        return self._node

    def start(
        self,
        command: str,
        *,
        cwd: str | None,
        env: dict[str, str],
        capture_stdout: bool,
        pid_file: Path | None = None,
    ) -> subprocess.Popen[bytes]:
        body, stdin_path = split_stdin_redirect(command)
        uuid = env[ENV_TASK_UUID]
        previous_attempt = env.get("GHDAG_PREVIOUS_ATTEMPT")
        redo_env = {k: v for k, v in env.items() if k.startswith(_REDO_ENV_PREFIX)}
        engine_env = {k: env[k] for k in launch_env_names() if k in env}
        argv = build_ssh_argv(
            self._node, uuid, body, previous_attempt, redo_env, engine_env=engine_env
        )
        stdin_opened = None
        if stdin_path is not None:
            base = Path(cwd) if cwd else Path()
            file_path = Path(stdin_path) if Path(stdin_path).is_absolute() else base / stdin_path
            stdin_opened = open(file_path, "rb")
            stdin_arg: int | IO[Any] = stdin_opened
        else:
            stdin_arg = subprocess.DEVNULL
        if pid_file is not None:
            argv = _with_pid_file(argv, pid_file)
        proc = subprocess.Popen(
            argv,
            stdin=stdin_arg,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=dict(os.environ),
            start_new_session=True,
            stdout=subprocess.PIPE if capture_stdout else None,
        )
        if stdin_opened is not None:
            stdin_opened.close()
        if isinstance(proc.pid, int):
            self._pid_to_uuid[proc.pid] = uuid
        return proc

    def push_inputs(
        self,
        uuid: str,
        files: Sequence[tuple[Path, str]],
    ) -> PushError | None:
        """Push *files* to the node; return an error on failure."""
        if not files:
            return None
        argv = build_push_argv(self._node)
        payload = _encode_push_payload(files)
        try:
            completed = subprocess.run(
                argv,
                input=payload,
                timeout=60,
                capture_output=True,
                env=dict(os.environ),
            )
        except subprocess.TimeoutExpired:
            path = str(files[0][0])
            return PushError(
                message=(
                    f"cannot deliver {path} to node {self._node.name}: "
                    "ssh timed out after 60s"
                ),
                unreachable=False,
            )
        except OSError as exc:
            path = str(files[0][0])
            return PushError(
                message=(
                    f"cannot deliver {path} to node {self._node.name}: {exc}"
                ),
                unreachable=False,
            )
        if completed.returncode != 0:
            path = str(files[0][0])
            reason = (
                f"cannot deliver {path} to node {self._node.name}: "
                f"ssh exited {completed.returncode}"
            )
            tail = _stderr_tail(completed.stderr or b"")
            message = f"{reason}: {tail}" if tail else reason
            return PushError(
                message=message,
                unreachable=completed.returncode == 255,
            )
        rels = frozenset(rel for _path, rel in files)
        self._uuid_to_rels[uuid] = rels
        for rel in rels:
            self._rel_refcount[rel] = self._rel_refcount.get(rel, 0) + 1
        return None

    def release_inputs(self, uuid: str) -> None:
        """Remove node files pushed for *uuid* that no other task still holds."""
        rels = self._uuid_to_rels.pop(uuid, frozenset())
        if not rels:
            return
        to_remove: list[str] = []
        for rel in rels:
            count = self._rel_refcount.get(rel, 0) - 1
            if count <= 0:
                self._rel_refcount.pop(rel, None)
                to_remove.append(rel)
            else:
                self._rel_refcount[rel] = count
        if not to_remove:
            return
        argv = build_release_argv(self._node, to_remove)
        if not argv:
            return
        try:
            completed = subprocess.run(
                argv,
                timeout=10,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                env=dict(os.environ),
            )
        except (subprocess.TimeoutExpired, OSError):
            logger.warning(
                "release_inputs failed for task %s on node %s; check SSH connectivity",
                uuid,
                self._node.name,
                exc_info=True,
            )
            return
        if completed.returncode != 0:
            logger.warning(
                "release_inputs non-zero exit for task %s on node %s (rc=%s)"
                "; check the ghdag install and free disk space on that node",
                uuid,
                self._node.name,
                completed.returncode,
            )

    def signal_remote(self, uuid: str, sig: signal.Signals) -> bool:
        """Signal the remote process group for *uuid*."""
        try:
            completed = subprocess.run(
                build_remote_signal_argv(self._node, uuid, sig),
                timeout=10,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                env=dict(os.environ),
            )
        except (subprocess.TimeoutExpired, OSError):
            logger.warning(
                "signal_remote failed for task %s on node %s; check SSH connectivity",
                uuid,
                self._node.name,
                exc_info=True,
            )
            return False
        if completed.returncode != 0:
            logger.warning(
                "signal_remote non-zero exit for task %s on node %s (rc=%s)"
                "; check on that node whether the task process still runs and stop it by hand",
                uuid,
                self._node.name,
                completed.returncode,
            )
            return False
        return True

    def terminate_tree(self, proc: subprocess.Popen[bytes]) -> None:
        uuid = self._uuid_for_proc(proc)
        if uuid is not None:
            self.signal_remote(uuid, signal.SIGTERM)
        self._local._signal_tree(proc, signal.SIGTERM)

    def kill_tree(self, proc: subprocess.Popen[bytes]) -> None:
        uuid = self._uuid_for_proc(proc)
        if uuid is not None:
            self.signal_remote(uuid, signal.SIGKILL)
        self._local._signal_tree(proc, signal.SIGKILL)

    def group_exists(self, pgid: int) -> bool:
        return self._local.group_exists(pgid)

    def terminate_group(self, pgid: int) -> None:
        self._local.terminate_group(pgid)

    def kill_group(self, pgid: int) -> None:
        self._local.kill_group(pgid)

    def group_id(self, pid: int) -> int | None:
        return self._local.group_id(pid)

    def _uuid_for_proc(self, proc: subprocess.Popen[bytes]) -> str | None:
        if not isinstance(proc.pid, int):
            return None
        return self._pid_to_uuid.get(proc.pid)
