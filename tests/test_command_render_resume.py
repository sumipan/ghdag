"""Tests for render_exec_command and inject_resume (command strings are only split, never run,
except in test_argv_engine_runs_order_path_with_space_and_quote)."""

from __future__ import annotations

import dataclasses
import shlex
import subprocess

import pytest

from ghdag.core.capabilities import (
    DANGEROUS_FULL_ACCESS,
    READONLY_OBSERVE,
    TEXT_ONLY,
    WEB_RESEARCH,
    Permission,
)
from ghdag.core.command import inject_resume, render_exec_command
from ghdag.core.engine_spec import ENGINE_SPECS, InputMode
from ghdag.core.exceptions import ConfigError

CLAUDE = ENGINE_SPECS["claude"]
CURSOR = ENGINE_SPECS["cursor"]
CODEX = ENGINE_SPECS["codex"]
SHELL = ENGINE_SPECS["shell"]
NDJSON = dataclasses.replace(CLAUDE, input_mode=InputMode.STDIN_NDJSON)
ORDER = "/tmp/order.md"
SID = "sess-1"


def render(spec, **kw):
    kw.setdefault("order_path", ORDER)
    kw.setdefault("model", "m1")
    return render_exec_command(spec, **kw)


def argv(cmd):
    return shlex.split(cmd)


def value_after(tokens, flag):
    return tokens[tokens.index(flag) + 1]


# --- 1. render_exec_command per engine -------------------------------------


def test_claude_trailing_order_prompt_then_model_then_extra():
    t = argv(render(CLAUDE))
    assert t[0] == "claude"
    assert t.index("-p") < t.index("--model")
    assert value_after(t, "--model") == "m1"
    assert t[-2:] == ["<", ORDER]
    assert "--dangerously-skip-permissions" in t  # permission None -> danger_flag


def test_cursor_leading_order_model_then_prompt_and_danger():
    t = argv(render(CURSOR))
    assert t[0] == "cursor-agent"
    assert t.index("--model") < t.index("-p")
    assert t.index("--force") < t.index("--output-format")


def test_model_omitted_drops_model_flag():
    assert "--model" not in argv(render(CLAUDE, model=None))


def test_permission_replaces_danger_flag():
    t = argv(render(CLAUDE, permission=TEXT_ONLY))
    assert "--dangerously-skip-permissions" not in t
    assert value_after(t, "--permission-mode") == "default"


def test_dangerous_full_access_emits_bypass_flags():
    assert "--force" in argv(render(CURSOR, permission=DANGEROUS_FULL_ACCESS))
    assert "--dangerously-bypass-approvals-and-sandbox" in argv(
        render(CODEX, permission=DANGEROUS_FULL_ACCESS)
    )


@pytest.mark.parametrize("spec", [CLAUDE, CURSOR])
def test_resume_flag_engines(spec):
    t = argv(render(spec, resume_session_id=SID))
    assert value_after(t, "--resume") == SID


def test_resume_subcommand_codex():
    t = argv(render(CODEX, resume_session_id=SID))
    i = t.index("exec")
    assert t[i : i + 3] == ["exec", "resume", SID]
    assert "-" not in t[:i + 3]


def test_no_resume_without_session_id():
    assert "--resume" not in argv(render(CLAUDE))
    assert "resume" not in argv(render(CODEX))


def test_isolation_args_claude_and_codex():
    assert "--disable-slash-commands" in argv(render(CLAUDE, isolation=True))
    assert "--disable-slash-commands" not in argv(render(CLAUDE))
    t = argv(render(CODEX, isolation=True))
    assert t[t.index("-c") + 1] == "skills.include_instructions=false"
    assert "-c" not in argv(render(CODEX))


def test_dedupe_drops_stream_format_and_companion_verbose():
    t = argv(render(CLAUDE, permission=dataclasses.replace(TEXT_ONLY, output_format="json")))
    assert t.count("--output-format") == 1
    assert value_after(t, "--output-format") == "json"
    assert "stream-json" not in t
    assert "--verbose" not in t


def test_stream_permission_keeps_single_stream_format():
    t = argv(render(CLAUDE, permission=dataclasses.replace(TEXT_ONLY, stream=True)))
    assert t.count("--output-format") == 1
    assert t.count("--verbose") == 1


def test_codex_flags_not_duplicated():
    t = argv(render(CODEX, permission=TEXT_ONLY))
    assert t.count("--json") == 1
    assert t.count("--skip-git-repo-check") == 1


def test_cursor_readonly_sandbox_and_codex_readonly():
    t = argv(render(CURSOR, permission=READONLY_OBSERVE))
    assert value_after(t, "--sandbox") == "enabled"
    t = argv(render(CODEX, permission=READONLY_OBSERVE))
    assert value_after(t, "-s") == "read-only"


def test_claude_readonly_uses_plan_mode():
    t = argv(render(CLAUDE, permission=READONLY_OBSERVE))
    assert value_after(t, "--permission-mode") == "plan"


def test_shell_argv_engine_appends_order_path():
    t = argv(render(SHELL, model=None))
    assert t[0] == "bash"
    assert t[-1] == ORDER
    assert "<" not in t


# --- 2. allowed tools / web search -------------------------------------------


def _allowed(cmd):
    return value_after(argv(cmd), "--allowed-tools").split(",")


def test_web_search_default_tool_list():
    assert set(_allowed(render(CLAUDE, permission=WEB_RESEARCH))) == {
        "WebFetch", "WebSearch", "Read", "Grep", "Glob",
    }


def test_web_search_merges_given_tools_without_duplicates():
    perm = dataclasses.replace(WEB_RESEARCH, allowed_tools=("Read", "WebSearch", "Read"))
    tools = _allowed(render(CLAUDE, permission=perm))
    assert tools == ["Read", "WebSearch", "WebFetch"]


def test_tools_without_web_search_pass_through():
    perm = dataclasses.replace(TEXT_ONLY, allowed_tools=("Read",))
    assert _allowed(render(CLAUDE, permission=perm)) == ["Read"]


def test_no_allowed_tools_without_web_search_and_tools():
    assert "--allowed-tools" not in argv(render(CLAUDE, permission=TEXT_ONLY))


def test_disallowed_tools_joined():
    t = argv(render(CLAUDE, permission=TEXT_ONLY))
    assert value_after(t, "--disallowed-tools") == ",".join(TEXT_ONLY.disallowed_tools)


def test_codex_search_arg_before_subcommand_only_with_web_search():
    t = argv(render(CODEX, permission=WEB_RESEARCH))
    assert t.index("--search") < t.index("exec")
    assert "--search" not in argv(render(CODEX, permission=TEXT_ONLY))
    assert "--search" not in argv(render(CODEX))


# --- container sandbox ---------------------------------------------------------


def test_container_sandbox_wraps_cli():
    perm = Permission(sandbox="container", container_image="img:1")
    t = argv(render(CLAUDE, permission=perm))
    assert t[0] == "docker"
    assert "img:1" in t
    assert t.index("img:1") < t.index("claude")
    assert t[-2:] == ["<", ORDER]


# --- 3. inject_resume ---------------------------------------------------------


def test_inject_after_later_of_prompt_and_model_claude():
    cmd = render(CLAUDE)  # -p then --model
    t = argv(inject_resume(CLAUDE, cmd, SID))
    i = t.index("--model")
    assert t[i + 1 : i + 4] == ["m1", "--resume", SID]


def test_inject_after_prompt_when_it_is_later_cursor():
    cmd = render(CURSOR)  # --model then -p
    t = argv(inject_resume(CURSOR, cmd, SID))
    i = t.index("-p")
    assert t[i + 1 : i + 3] == ["--resume", SID]


def test_inject_before_redirect_when_no_prompt_or_model():
    out = inject_resume(CLAUDE, "claude --foo < in.md", SID)
    assert argv(out) == ["claude", "--foo", "--resume", SID, "<", "in.md"]


def test_inject_at_end_without_redirect():
    assert argv(inject_resume(CLAUDE, "claude --foo", SID)) == [
        "claude", "--foo", "--resume", SID,
    ]


def test_inject_codex_rewrites_exec_dash():
    t = argv(inject_resume(CODEX, render(CODEX), SID))
    i = t.index("exec")
    assert t[i : i + 3] == ["exec", "resume", SID]
    assert "-" not in t


def test_inject_ndjson_after_model_on_right_of_pipe():
    cmd = render(NDJSON)
    out = inject_resume(NDJSON, cmd, SID)
    left, _, right = out.rpartition(" | ")
    assert "--resume" not in left
    t = argv(right)
    i = t.index("--model")
    assert t[i + 1 : i + 4] == ["m1", "--resume", SID]


@pytest.mark.parametrize(
    "spec,cmd",
    [
        (CLAUDE, "claude -p --resume 'old' < in.md"),
        (CURSOR, "cursor-agent --resume=old -p < in.md"),
        (CODEX, "codex exec resume 'old' --json < in.md"),
        (NDJSON, "python -m x < in.md | claude --model 'm' --resume 'old'"),
    ],
)
def test_inject_existing_resume_unchanged(spec, cmd):
    assert inject_resume(spec, cmd, SID) == cmd


# --- 4. nothing to inject --------------------------------------------------------


def test_inject_unsupported_engine_unchanged():
    cmd = render(SHELL, model=None)
    assert inject_resume(SHELL, cmd, SID) == cmd


@pytest.mark.parametrize(
    "cmd",
    [
        "claude --model 'm'",  # no pipe
        "python -m x < in.md | claude -p",  # pipe but no model on the right
    ],
)
def test_inject_ndjson_missing_pipe_or_model_unchanged(cmd):
    assert inject_resume(NDJSON, cmd, SID) == cmd


def test_inject_codex_without_expected_subcommand_unchanged():
    cmd = "codex run --json < in.md"
    assert inject_resume(CODEX, cmd, SID) == cmd


# --- 5. unsupported combinations ---------------------------------------------------


def _code(exc_info):
    return exc_info.value.code


def test_container_with_argv_engine_rejected():
    perm = Permission(sandbox="container", container_image="img")
    with pytest.raises(ConfigError) as ei:
        render(SHELL, permission=perm)
    assert _code(ei) == "PERMISSION_INVALID"


def test_container_with_ndjson_rejected():
    perm = Permission(sandbox="container", container_image="img")
    with pytest.raises(ConfigError) as ei:
        render(NDJSON, permission=perm)
    assert _code(ei) == "PERMISSION_INVALID"


def test_container_without_image_rejected():
    with pytest.raises(ConfigError) as ei:
        render(CLAUDE, permission=Permission(sandbox="container"))
    assert _code(ei) == "PERMISSION_INVALID"


@pytest.mark.parametrize(
    "spec,perm",
    [
        (CLAUDE, Permission(sandbox="readonly", permission_mode="acceptEdits")),
        (CURSOR, Permission(sandbox="readonly", permission_mode="bypassPermissions")),
        (CODEX, Permission(sandbox="readonly", permission_mode="bypassPermissions")),
    ],
)
def test_readonly_conflicts_rejected(spec, perm):
    with pytest.raises(ConfigError) as ei:
        render(spec, permission=perm)
    assert _code(ei) == "PERMISSION_INVALID"


@pytest.mark.parametrize(
    "ref",
    ["nocolon", ":func", "mod:", "ghdag.no_such_module_x:f", "ghdag.core.command:no_such_attr"],
)
def test_bad_permission_flag_builder_ref(ref):
    spec = dataclasses.replace(CLAUDE, permission_flag_builder=ref)
    with pytest.raises(ConfigError) as ei:
        render(spec, permission=TEXT_ONLY)
    assert _code(ei) == "ENGINE_SPEC_INVALID"


def test_non_callable_permission_flag_builder_ref():
    spec = dataclasses.replace(
        CLAUDE, permission_flag_builder="ghdag.core.command:_RESUME_ALREADY_CODEX"
    )
    with pytest.raises(ConfigError) as ei:
        render(spec, permission=TEXT_ONLY)
    assert _code(ei) == "ENGINE_SPEC_INVALID"


# --- 6. order paths with spaces and quotes -------------------------------------------

AWKWARD = ["/tmp/my dir/o.md", "/tmp/it's/o.md", '/tmp/a"b/o.md']


@pytest.mark.parametrize("path", AWKWARD)
@pytest.mark.parametrize("spec", [CLAUDE, CURSOR, CODEX])
def test_order_path_single_argument_redirect(spec, path):
    t = argv(render(spec, order_path=path))
    assert t[-2:] == ["<", path]


@pytest.mark.parametrize("path", AWKWARD)
def test_order_path_single_argument_ndjson_pipe(path):
    cmd = render(NDJSON, order_path=path)
    left, _, right = cmd.partition(" | ")
    t = argv(left)
    assert t[-2:] == ["<", path]
    assert argv(right)[0] == "claude"


def test_order_path_single_argument_argv_engine():
    t = argv(render(SHELL, model=None, order_path="/tmp/my dir/o.md"))
    assert t[-1] == "/tmp/my dir/o.md"


def test_argv_engine_runs_order_path_with_space_and_quote(tmp_path):
    d = tmp_path / "it's a dir"
    d.mkdir()
    path = d / "o.md"
    path.write_text('printf done > "$(dirname "$0")/marker"\n')
    cmd = render_exec_command(SHELL, order_path=str(path), model=None)
    r = subprocess.run(["bash", "-o", "pipefail", "-c", cmd], check=False)
    assert r.returncode == 0
    assert (d / "marker").read_text() == "done"


def test_argv_engine_plain_order_path_unchanged():
    assert (
        render_exec_command(SHELL, order_path="/tmp/order.md", model=None)
        == "bash -o pipefail /tmp/order.md"
    )


@pytest.mark.parametrize("listed", [(), ("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS",)])
def test_container_passes_claude_launch_env_name_once(listed):
    perm = Permission(sandbox="container", container_image="img:1", container_env=listed)
    cmd = render(CLAUDE, permission=perm)
    t = argv(cmd)
    pairs = [(a, b) for a, b in zip(t, t[1:]) if a == "-e"]
    assert pairs.count(("-e", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS")) == 1
    assert "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1" not in cmd
    assert perm.container_env == listed
