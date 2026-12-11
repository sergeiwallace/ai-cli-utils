"""Interactive refused and unregistered name prompting for remote (-R) launches."""

from __future__ import annotations

import contextlib
import io
import json
import shlex
import shutil
import subprocess
from unittest.mock import MagicMock, patch

import pytest
from name_fleet import HOST, OTHER_HOST, REPO, build_fleet

from ai_cli import internal_dispatch, name_prompt
from ai_cli import name_registry as reg
from ai_cli.main import cli
from ai_cli.session_cli import chief as cli_chief
from ai_cli.session_launch import identity as launch_identity
from ai_cli.session_launch import remote as launch_remote
from ai_cli.session_launch.remote import _REMOTE_SHELL_PROBE_CMD

WORDS = frozenset({"may", "sun", "dirk", "valleys"})
OTHER_SLOT = reg.Slot(repo=REPO, repo_alias=REPO, host_alias="two", label=None, machine=OTHER_HOST, client="codex")
QUESTION = name_prompt.QUESTION
ADD_ZARA = "zara is not in the name database. Add it? [y/n, or type another name]"


def word_question(name: str) -> str:
    return f"{name} is also an English word. Use it as a name anyway? [y/n, or type another name]"


class ScriptedIO:
    """Answers prompts in sequence; None is EOF and KeyboardInterrupt is Ctrl-C."""

    def __init__(self, *answers, terminal: bool = True) -> None:
        self.answers = list(answers)
        self.terminal = terminal
        self.asked: list[str] = []
        self.said: list[str] = []

    def ask(self, prompt: str) -> str | None:
        self.asked.append(prompt)
        if not self.answers:
            raise AssertionError(f"unexpected prompt {prompt!r} with no scripted answer")
        answer = self.answers.pop(0)
        if answer is KeyboardInterrupt:
            raise KeyboardInterrupt
        return answer

    @property
    def io(self) -> name_prompt.PromptIO:
        return name_prompt.PromptIO(terminal=self.terminal, ask=self.ask, say=self.said.append)


@pytest.fixture
def remote_fleet(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_CLI_SESSION_NAMES", "1")
    monkeypatch.setattr("ai_cli.session._tmux_session_names", list)
    fleet = build_fleet(tmp_path, monkeypatch, backend="sqlite")
    monkeypatch.setattr("ai_cli.name_registry.common_words", lambda _policy, **_kw: WORDS)
    owner = fleet.projects / REPO
    owner.mkdir()
    (owner / "pyproject.toml").write_text(f'[tool.ai-cli]\ntask_prefix = "{REPO}"\n', encoding="utf-8")
    return fleet


def _keep_names(fleet) -> list[str]:
    return fleet.registry.snapshot().policy["confusable"]["keep_names"]


def _hold(fleet, name: str) -> None:
    reg.reserve_hand_chosen(
        fleet.other_machine(f"other-{name}"), name, OTHER_SLOT, add=True, via="add-name", added_by="o@two", words=WORDS
    )


def _run_remote_allocator_in_process(tokens: list[str]) -> subprocess.CompletedProcess[str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    code = 0
    with (
        patch("ai_cli.session_naming.host_id", return_value=OTHER_HOST),
        patch("ai_cli.session_naming.resolve_or_prompt_host_alias", return_value="two"),
        patch("ai_cli.tmux_setup.config_opts_out", return_value=False),
        patch("ai_cli.host_env.resolve_host_env", return_value=("inherited", OTHER_HOST)),
        patch("ai_cli.config._can_prompt", return_value=False),
        contextlib.redirect_stdout(out_buf),
        contextlib.redirect_stderr(err_buf),
    ):
        try:
            internal_dispatch.handle_internal(tokens)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return subprocess.CompletedProcess(tokens, code, out_buf.getvalue(), err_buf.getvalue())


def _allocate_against_remote(engine: str = "c"):
    def allocate(candidate: str | None, allow_override: bool) -> tuple[str, str]:
        naming = (
            launch_identity._NamingRequest(custom=candidate, allow_name=allow_override)
            if candidate is not None
            else launch_identity._NamingRequest(session_names=True)
        )
        naming_args = [*launch_identity._naming_cli_args(naming), "--project", REPO]
        real_run = _run_remote_allocator_in_process

        def fake_ssh(command, **_kwargs):
            inner = shlex.split(shlex.split(command[-1])[-1])
            return real_run(inner[inner.index("allocate-session-name") :])

        with patch("ai_cli.main.subprocess.run", side_effect=fake_ssh):
            return launch_remote._request_remote_session_allocation(
                ["ssh", "-T", "user@example.com"], engine, REPO, "", "zsh", naming_args
            )

    return allocate


def _run_remote_cli(argv: list[str], *, terminal: bool, reader: ScriptedIO | None = None):
    config = {"remote": {"host": "192.0.2.10", "user": "user", "transport": "ssh"}}
    calls: list[list[str]] = []

    def fake_ssh(command, **_kwargs):
        if command[-1] == _REMOTE_SHELL_PROBE_CMD:
            return subprocess.CompletedProcess(command, 0, "zsh\n", "")
        if "ai update" in command[-1]:
            return subprocess.CompletedProcess(command, 0, "current", "")
        inner = shlex.split(shlex.split(command[-1])[-1])
        alloc_tokens = inner[inner.index("allocate-session-name") :]
        calls.append(alloc_tokens)
        return _run_remote_allocator_in_process(alloc_tokens)

    handoff = MagicMock(return_value=0)
    stderr = io.StringIO()
    prompt_fn = (
        reader.ask
        if reader is not None
        else (lambda _prompt: (_ for _ in ()).throw(AssertionError("prompted without TTY")))
    )
    real_which = shutil.which

    def fake_which(name: str, *args, **kwargs):
        if name in {"claude", "codex", "agy", "pi", "ssh"}:
            return f"/usr/bin/{name}"
        return real_which(name, *args, **kwargs)

    with (
        patch("sys.argv", argv),
        patch("ai_cli.config.load_config", return_value=config),
        patch("ai_cli.config.get_current_project_name", return_value=REPO),
        patch("ai_cli.session.get_project_prefix", return_value=REPO),
        patch("ai_cli.config.get_project_aliases", return_value={}),
        patch("ai_cli.config.resolve_project_prefix_by_name", return_value=REPO),
        patch("ai_cli.config._can_prompt", return_value=terminal),
        patch("ai_cli.session_launch.identity._prompt_line", side_effect=prompt_fn),
        patch("ai_cli.main.shutil.which", side_effect=fake_which),
        patch("ai_cli.direnv_setup.ensure_direnv"),
        patch("ai_cli.session_cli.install.trigger_background_update"),
        patch("ai_cli.session_launch.launch._track_launch"),
        patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None),
        patch("ai_cli.iterm2._emit_iterm2_profile_setup"),
        patch("ai_cli.main.subprocess.run", side_effect=fake_ssh),
        patch("ai_cli.transport.run_ssh_with_reconnect", handoff),
        patch("sys.stderr", stderr),
        pytest.raises(SystemExit) as exc_info,
    ):
        cli()
    return exc_info.value.code, handoff, stderr.getvalue(), calls


def _remote_session_arg(handoff) -> str:
    wrapped = shlex.split(handoff.call_args[0][0][-1])[-1]
    inner = wrapped.split("{ ( ", 1)[1].split(" ) 3>&-;", 1)[0]
    return shlex.split(inner)[-1]


def test_given_structured_json_refusal_when_parsed_then_verdict_candidate_and_reason_are_returned():
    stdout = json.dumps(
        {"refused": True, "verdict": "word", "candidate": "Dirk", "reason": "dirk is an English dictionary word"}
    )

    refusal = name_prompt.parse_remote_refusal(2, stdout, "[session] dirk is an English dictionary word")

    assert refusal == name_prompt.RemoteNameRefusal(
        verdict="word", candidate="dirk", reason="dirk is an English dictionary word"
    )


@pytest.mark.parametrize(
    ("stderr", "expected_verdict"),
    [
        ("[session] dirk is an English dictionary word, which the name list leaves out", "word"),
        ("[session] zara is not in the name database; launch with --allow-name to add it", "unknown"),
        ("[session] cleo is held by myrepo-two-cleo@box-two", "refused"),
    ],
)
def test_given_legacy_remote_stderr_when_parsed_then_fallback_classifies_the_refusal(stderr, expected_verdict):
    refusal = name_prompt.parse_remote_refusal(2, "", stderr, requested_name="dirk")

    assert refusal is not None
    assert refusal.verdict == expected_verdict
    assert refusal.candidate == "dirk"
    assert not refusal.reason.startswith("[session]")


def test_given_non_refusal_exit_when_parsed_then_none_is_returned():
    assert (
        name_prompt.parse_remote_refusal(1, "", "[session] dirk is an English dictionary word", requested_name="dirk")
        is None
    )
    assert (
        name_prompt.parse_remote_refusal(2, "", "[session] --name conflicts with --no-name", requested_name="dirk")
        is None
    )


def test_given_remote_dictionary_word_and_tty_when_yes_then_word_is_kept_and_reserved_on_remote(remote_fleet):
    reader = ScriptedIO("y")

    session_id, ai_name = name_prompt.choose_remote_by_hand("dirk", io=reader.io, allocate=_allocate_against_remote())

    assert reader.asked == [word_question("dirk")]
    assert (session_id, ai_name) == (f"c-r-{REPO}-two-dirk", f"{REPO}-two-dirk")
    assert _keep_names(remote_fleet) == ["dirk"]
    assert remote_fleet.rows()["dirk"]["machine"] == OTHER_HOST != HOST


def test_given_remote_unknown_name_and_tty_when_yes_then_name_is_added_and_reserved_on_remote(remote_fleet):
    reader = ScriptedIO("y")

    session_id, ai_name = name_prompt.choose_remote_by_hand("zara", io=reader.io, allocate=_allocate_against_remote())

    assert reader.asked == [ADD_ZARA]
    assert (session_id, ai_name) == (f"c-r-{REPO}-two-zara", f"{REPO}-two-zara")
    assert "zara" in remote_fleet.registry.snapshot().manual
    assert remote_fleet.rows()["zara"]["machine"] == OTHER_HOST


def test_given_remote_dictionary_word_when_no_then_known_name_then_alternative_is_reserved(remote_fleet):
    reader = ScriptedIO("n", "cleo")

    session_id, ai_name = name_prompt.choose_remote_by_hand("dirk", io=reader.io, allocate=_allocate_against_remote())

    assert reader.asked == [word_question("dirk"), QUESTION]
    assert (session_id, ai_name) == (f"c-r-{REPO}-two-cleo", f"{REPO}-two-cleo")
    assert _keep_names(remote_fleet) == []
    assert "dirk" not in remote_fleet.rows()


def test_given_remote_dictionary_word_when_no_then_another_word_then_yes_then_second_word_is_kept(remote_fleet):
    reader = ScriptedIO("n", "sun", "y")

    session_id, ai_name = name_prompt.choose_remote_by_hand("dirk", io=reader.io, allocate=_allocate_against_remote())

    assert reader.asked == [word_question("dirk"), QUESTION, word_question("sun")]
    assert (session_id, ai_name) == (f"c-r-{REPO}-two-sun", f"{REPO}-two-sun")
    assert _keep_names(remote_fleet) == ["sun"]
    assert "dirk" not in remote_fleet.rows()


def test_given_remote_unknown_name_when_no_then_unknown_alternative_then_it_is_added_without_second_prompt(
    remote_fleet,
):
    reader = ScriptedIO("n", "zoe")

    session_id, ai_name = name_prompt.choose_remote_by_hand("zara", io=reader.io, allocate=_allocate_against_remote())

    assert reader.asked == [ADD_ZARA, QUESTION]
    assert (session_id, ai_name) == (f"c-r-{REPO}-two-zoe", f"{REPO}-two-zoe")
    assert "zoe" in remote_fleet.registry.snapshot().manual
    assert "zara" not in remote_fleet.registry.snapshot().manual


def test_given_remote_dictionary_word_when_no_then_empty_then_it_cancels_with_original_reason(remote_fleet):
    before = remote_fleet.tip()
    reader = ScriptedIO("n", "")

    with pytest.raises(name_prompt.PromptExit) as caught:
        name_prompt.choose_remote_by_hand("dirk", io=reader.io, allocate=_allocate_against_remote())

    assert caught.value.code == 2
    assert "dirk is an English dictionary word" in caught.value.message
    assert reader.asked == [word_question("dirk"), QUESTION]
    assert remote_fleet.tip() == before
    assert _keep_names(remote_fleet) == []


def test_given_remote_unknown_name_when_no_then_empty_then_it_cancels_with_original_reason(remote_fleet):
    before = remote_fleet.tip()
    reader = ScriptedIO("n", "  ")

    with pytest.raises(name_prompt.PromptExit) as caught:
        name_prompt.choose_remote_by_hand("zara", io=reader.io, allocate=_allocate_against_remote())

    assert caught.value.code == 2
    assert "zara is not in the name database" in caught.value.message
    assert remote_fleet.tip() == before


@pytest.mark.parametrize("answers", [(None,), ("n", None), (KeyboardInterrupt,), ("n", KeyboardInterrupt)])
def test_given_remote_prompt_when_eof_or_interrupt_then_it_exits_130_writing_nothing(remote_fleet, answers):
    before = remote_fleet.tip()
    reader = ScriptedIO(*answers)

    with pytest.raises(name_prompt.PromptExit) as caught:
        name_prompt.choose_remote_by_hand("dirk", io=reader.io, allocate=_allocate_against_remote())

    assert caught.value.code == 130
    assert remote_fleet.tip() == before


def test_given_remote_dictionary_word_when_auto_typed_then_remote_picks_a_free_name(remote_fleet):
    reader = ScriptedIO("auto")

    session_id, ai_name = name_prompt.choose_remote_by_hand("dirk", io=reader.io, allocate=_allocate_against_remote())

    token = ai_name.rsplit("-", 1)[-1]
    assert session_id == f"c-r-{ai_name}"
    assert token != "dirk"
    assert remote_fleet.rows()[token]["source"] == "picked"
    assert _keep_names(remote_fleet) == []


def test_given_remote_unknown_name_when_another_unknown_typed_directly_then_it_asks_before_adding(remote_fleet):
    reader = ScriptedIO("", "zoe", "y")

    session_id, ai_name = name_prompt.choose_remote_by_hand("zara", io=reader.io, allocate=_allocate_against_remote())

    assert reader.asked == [ADD_ZARA, ADD_ZARA, "zoe is not in the name database. Add it? [y/n, or type another name]"]
    assert (session_id, ai_name) == (f"c-r-{REPO}-two-zoe", f"{REPO}-two-zoe")


def test_given_remote_over_limit_unknown_name_when_yes_then_limits_are_shown_and_alternative_used(remote_fleet):
    reader = ScriptedIO("y", "bad!name", "cleo")

    session_id, ai_name = name_prompt.choose_remote_by_hand(
        "rebecca", io=reader.io, allocate=_allocate_against_remote()
    )

    assert '"rebecca" is 7 letters' in reader.said[0]
    assert '"bad!name" is not lowercase letters only.' in reader.said[1]
    assert (session_id, ai_name) == (f"c-r-{REPO}-two-cleo", f"{REPO}-two-cleo")


def test_given_remote_held_name_when_tty_then_reason_is_shown_and_alternative_reserved(remote_fleet):
    _hold(remote_fleet, "cleo")
    reader = ScriptedIO("zoe")

    session_id, ai_name = name_prompt.choose_remote_by_hand("cleo", io=reader.io, allocate=_allocate_against_remote())

    assert "cleo is held by" in reader.said[0]
    assert reader.asked == [QUESTION]
    assert (session_id, ai_name) == (f"c-r-{REPO}-two-zoe", f"{REPO}-two-zoe")


@pytest.mark.parametrize(
    ("name", "expected"), [("dirk", "English dictionary word"), ("zara", "not in the name database")]
)
def test_given_remote_refused_name_without_tty_when_allocated_then_it_exits_two_without_prompting(
    remote_fleet, name, expected
):
    before = remote_fleet.tip()
    reader = ScriptedIO(terminal=False)

    with pytest.raises(name_prompt.PromptExit) as caught:
        name_prompt.choose_remote_by_hand(name, io=reader.io, allocate=_allocate_against_remote())

    assert caught.value.code == 2
    assert expected in caught.value.message
    assert reader.asked == []
    assert remote_fleet.tip() == before


@pytest.mark.parametrize("engine", ["c", "g", "p", "cx"])
def test_given_each_engine_remote_launch_with_word_and_tty_when_yes_then_launches_in_one_command(remote_fleet, engine):
    reader = ScriptedIO("y")

    code, handoff, stderr, calls = _run_remote_cli(["ai", engine, "-R", "-N", "dirk"], terminal=True, reader=reader)

    assert code in (0, None), stderr
    assert reader.asked == [word_question("dirk")]
    assert len(calls) == 2
    assert "--allow-name" not in calls[0]
    assert "--allow-name" in calls[1]
    handoff.assert_called_once()
    assert _remote_session_arg(handoff) == f"{engine}-r-{REPO}-two-dirk"
    assert _keep_names(remote_fleet) == ["dirk"]


def test_given_remote_cli_launch_with_word_and_tty_when_no_then_alternative_launches(remote_fleet):
    reader = ScriptedIO("n", "cleo")

    code, handoff, stderr, _calls = _run_remote_cli(["ai", "c", "-R", "-N", "dirk"], terminal=True, reader=reader)

    assert code in (0, None), stderr
    handoff.assert_called_once()
    assert _remote_session_arg(handoff) == f"c-r-{REPO}-two-cleo"
    assert _keep_names(remote_fleet) == []


def test_given_remote_cli_launch_with_word_and_tty_when_no_then_empty_then_exits_two_without_handoff(remote_fleet):
    before = remote_fleet.tip()
    reader = ScriptedIO("n", "")

    code, handoff, stderr, _calls = _run_remote_cli(["ai", "c", "-R", "-N", "dirk"], terminal=True, reader=reader)

    assert code == 2
    assert "dirk is an English dictionary word" in stderr
    handoff.assert_not_called()
    assert remote_fleet.tip() == before


def test_given_remote_cli_launch_with_word_without_tty_when_run_then_exits_two_without_prompting(remote_fleet):
    before = remote_fleet.tip()

    code, handoff, stderr, calls = _run_remote_cli(["ai", "c", "-R", "-N", "dirk"], terminal=False)

    assert code == 2
    assert "dirk is an English dictionary word" in stderr
    assert len(calls) == 1
    handoff.assert_not_called()
    assert remote_fleet.tip() == before


def test_given_remote_firstmate_with_allow_name_when_prepared_then_allow_name_is_forwarded(monkeypatch):
    monkeypatch.setattr(
        cli_chief._firstmate, "required_setting", lambda key: {"project": REPO, "session_name": "chief"}[key]
    )
    options = {"name": "", "project": "", "remote": True}

    args = cli_chief._prepare_chief_launch(
        "c", "", "", options, launch_identity._NamingRequest(custom="dirk", allow_name=True)
    )

    assert "--name" in args and "dirk" in args
    assert "--allow-name" in args


def test_given_git_fleet_remote_dictionary_word_and_tty_when_yes_then_word_is_kept_and_reserved(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_CLI_SESSION_NAMES", "1")
    monkeypatch.setattr("ai_cli.session._tmux_session_names", list)
    fleet = build_fleet(tmp_path, monkeypatch, backend="git")
    monkeypatch.setattr("ai_cli.name_registry.common_words", lambda _policy, **_kw: WORDS)
    owner = fleet.projects / REPO
    owner.mkdir()
    (owner / "pyproject.toml").write_text(f'[tool.ai-cli]\ntask_prefix = "{REPO}"\n', encoding="utf-8")
    reader = ScriptedIO("y")

    session_id, ai_name = name_prompt.choose_remote_by_hand("dirk", io=reader.io, allocate=_allocate_against_remote())

    assert reader.asked == [word_question("dirk")]
    assert (session_id, ai_name) == (f"c-r-{REPO}-two-dirk", f"{REPO}-two-dirk")
    assert _keep_names(fleet) == ["dirk"]
    assert fleet.rows()["dirk"]["machine"] == OTHER_HOST
