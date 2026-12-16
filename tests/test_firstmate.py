"""`ai c -F` launches one firstmate session per machine and refuses to guess.

The firstmate home is a per-machine state directory the environment's installer
seeds. The launcher must resolve it from the machine key, refuse a missing or unseeded
home, refuse a second chief while the first is running, write the registration other
sessions read, and only then hand off to the ordinary Claude launch with FM_HOME and the
role exported and worktree isolation off. A dry run must write nothing.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import types
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from conftest import CHIEF_PROJECT, with_environment_config
from conftest import run_cli as _run_cli
from host_naming_registry import refuse_the_hosts_naming_registry  # noqa: F401
from launch_naming import record_stopped_session

from ai_cli import firstmate as cos
from ai_cli.session_launch import launch as session_launch
from ai_cli.session_launch import remote as launch_remote
from ai_cli.transport import REMOTE_LAUNCH_REFUSED_EXIT

pytestmark = pytest.mark.usefixtures("refuse_the_hosts_naming_registry")

VALID_POLICY = '{"schema_version":1,"primary":"native","fallbacks":["agent-mail","fm-send"]}\n'


def run_cli(argv, config=None, env=None):
    """``conftest.run_cli`` with the ``[firstmate]`` settings configured."""
    return _run_cli(argv, config=with_environment_config(config), env=env)


@pytest.fixture(autouse=True)
def chief_project(tmp_path, monkeypatch):
    """The configured chief project (prefix ``hub``), registered and checked out in a temp tree.

    Every chief launches into it whatever the cwd, so the launch resolves that project by
    name and enters its directory. ``monkeypatch.chdir`` first, so the launch's own chdir is
    undone at teardown. Calls outside ``run_cli`` read the same settings.
    """
    monkeypatch.setattr("ai_cli.config.load_config", lambda *_args, **_kwargs: with_environment_config())
    monkeypatch.chdir(tmp_path)
    projects = tmp_path / "projects"
    (projects / CHIEF_PROJECT).mkdir(parents=True)
    monkeypatch.setattr("ai_cli.config._find_project_dir", lambda name, _home=None: projects / name)
    monkeypatch.setattr("ai_cli.config.get_project_aliases", lambda **_kwargs: {"hub": CHIEF_PROJECT})

    def prefix_for(name):
        from ai_cli.config import ProjectPrefixError

        if name in ("hub", CHIEF_PROJECT):
            return "hub"
        raise ProjectPrefixError(f"Unknown project {name!r}")

    monkeypatch.setattr("ai_cli.config.resolve_project_prefix_by_name", prefix_for)
    return projects / CHIEF_PROJECT


@pytest.fixture
def click_expands_like_windows(monkeypatch):
    """Make Click take its Windows-only argv expansion branch (``~`` and globs) on every OS.

    Click decides with ``os.name == "nt"`` inside ``click.core``; only that module's view of
    ``os`` is swapped, so nothing else in the process believes it is on Windows.
    """
    import click.core

    real_os = vars(click.core)["os"]
    windows_view = {k: getattr(real_os, k) for k in dir(real_os) if not k.startswith("__")}
    windows_view["name"] = "nt"
    monkeypatch.setattr(click.core, "os", types.SimpleNamespace(**windows_view))


@pytest.fixture
def seeded_home(tmp_path, monkeypatch):
    """A chief home as the installer leaves it, under an isolated XDG state root."""
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv(cos.MACHINE_KEY_ENV, "machine-key-1")
    home = state / "myhub" / "firstmate" / "machine-key-1"
    (home / "config").mkdir(parents=True)
    (home / "state").mkdir()
    (home / "config" / "message-transports.json").write_text(VALID_POLICY)
    return home


class TestResolveChiefHome:
    def test_given_machine_key_env_when_resolved_then_path_is_under_xdg_state(self, seeded_home):
        assert cos.resolve_chief_home(None, None) == seeded_home

    def test_given_explicit_key_when_resolved_then_it_wins_over_env(self, seeded_home):
        assert cos.resolve_chief_home(None, "other-key").name == "other-key"

    def test_given_explicit_home_when_resolved_then_it_wins_over_everything(self, seeded_home, tmp_path):
        assert cos.resolve_chief_home(str(tmp_path / "elsewhere"), "other-key") == tmp_path / "elsewhere"

    def test_given_no_key_anywhere_when_resolved_then_refuses_naming_the_remedy(self, monkeypatch):
        monkeypatch.delenv(cos.MACHINE_KEY_ENV, raising=False)
        with pytest.raises(cos.FirstmateError, match="machine-key"):
            cos.resolve_chief_home(None, None)

    def test_given_path_like_key_when_resolved_then_refuses(self):
        with pytest.raises(cos.FirstmateError, match="plain token"):
            cos.resolve_chief_home(None, "../escape")


class TestValidateChiefHome:
    def test_given_missing_home_when_validated_then_refuses_with_provisioning_remedy(self, tmp_path):
        with pytest.raises(cos.FirstmateError, match="does not exist"):
            cos.validate_chief_home(tmp_path / "absent")

    def test_given_home_without_policy_when_validated_then_refuses_naming_the_file(self, tmp_path):
        (tmp_path / "config").mkdir()
        with pytest.raises(cos.FirstmateError, match=r"message-transports\.json"):
            cos.validate_chief_home(tmp_path)

    def test_given_seeded_home_when_validated_then_passes(self, seeded_home):
        cos.validate_chief_home(seeded_home)


class TestRegistration:
    def test_given_no_registration_when_read_then_none(self, seeded_home):
        assert cos.read_registration(seeded_home) is None

    def test_given_malformed_registration_when_read_then_refuses(self, seeded_home):
        cos.registration_path(seeded_home).write_text("{not json")
        with pytest.raises(cos.FirstmateError, match="not JSON"):
            cos.read_registration(seeded_home)

    def test_given_first_launch_when_written_then_registry_and_registration_are_private_and_complete(self, seeded_home):
        when = datetime(2026, 9, 26, 12, 0, tzinfo=UTC)
        registration = cos.write_registration(
            seeded_home,
            native_agent_name="myproject-cos-1",
            tmux_target="c-myproject-cos-1",
            machine_key="machine-key-1",
            machine_name="workstation",
            launch_cwd="/work/myproject",
            instance_key_prefix="example-chief",
            now=when,
        )
        on_disk = json.loads(cos.registration_path(seeded_home).read_text())
        assert on_disk == registration
        assert on_disk["native_agent_name"] == "myproject-cos-1"
        assert on_disk["tmux_target"] == "c-myproject-cos-1"
        assert on_disk["session"] == "myproject-cos-1@workstation"
        assert on_disk["registered_at"] == "2026-09-26T12:00:00Z"
        assert on_disk["chief_generation"] == 1
        registry = json.loads(cos.registry_path(seeded_home).read_text())
        assert registry["schema_version"] == 2
        assert registry["firstmate_session"] == "myproject-cos-1@workstation"
        assert registry["chief_routes"]["native_agent_name"] == "myproject-cos-1"
        assert registry["chief_routes"]["route_revision"] == 1
        assert registry["chief_instance_key"] == "example-chief/machine-key-1"
        assert registry["vp_sessions"] == []
        if os.name == "posix":
            for path in (cos.registry_path(seeded_home), cos.registration_path(seeded_home)):
                assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_given_existing_registry_when_rewritten_then_generation_increments_and_vps_survive(self, seeded_home):
        cos.registry_path(seeded_home).write_text(
            json.dumps({"schema_version": 2, "chief_generation": 6, "vp_sessions": [{"vp_id": "vp/myproject/primary"}]})
        )
        cos.write_registration(
            seeded_home,
            native_agent_name="myproject-cos-2",
            tmux_target="c-myproject-cos-2",
            machine_key="machine-key-1",
            machine_name="workstation",
            launch_cwd="/work/myproject",
            instance_key_prefix="example-chief",
        )
        registry = json.loads(cos.registry_path(seeded_home).read_text())
        assert registry["chief_generation"] == 7
        assert registry["vp_sessions"] == [{"vp_id": "vp/myproject/primary"}]
        assert registry["chief_routes"]["native_agent_name"] == "myproject-cos-2"

    def test_given_registration_when_liveness_checked_then_it_is_the_tmux_probe_of_its_target(self):
        registration = {"tmux_target": "c-myproject-cos-1"}
        assert cos.registration_is_live(registration, has_session=lambda t: t == "c-myproject-cos-1")
        assert not cos.registration_is_live(registration, has_session=lambda t: False)

    def test_given_bare_registration_without_target_when_liveness_checked_then_never_live(self):
        assert not cos.registration_is_live({"tmux_target": ""}, has_session=lambda t: True)
        assert not cos.registration_is_live(None, has_session=lambda t: True)


@pytest.fixture
def chief_names(tmp_path, monkeypatch):
    """Human names on, with a local fleet registry whose only free name is ``ada``."""
    from name_fleet import build_fleet

    from ai_cli import session_naming

    own_host_id = session_naming.host_id
    (tmp_path / "fleet").mkdir()
    fleet = build_fleet(tmp_path / "fleet", monkeypatch, names=["ada"])
    monkeypatch.setattr(session_naming, "host_id", own_host_id)
    monkeypatch.setenv("AI_CLI_SESSION_NAMES", "1")
    return fleet


def _launch_patches(stack: ExitStack, live: bool, real_names: bool = False):
    """Patch the launch machinery so a chief launch resolves a plan without touching tmux or git.

    Returns the `_do_session_launch` mock, the one call the command must (or must not) reach.

    ``real_names=True`` leaves ``build_session_name`` in place and silences only the tmux
    session listing it probes, so a test can assert the naming convention the launcher
    actually produces rather than a stubbed string.
    """
    launch = stack.enter_context(patch("ai_cli.session_launch.launch._do_session_launch"))
    # The attach execs tmux and never returns; SystemExit(0) stands in for that.
    launch.attach = stack.enter_context(patch("ai_cli.session_cli.attach._do_attach", side_effect=SystemExit(0)))
    targets: list[tuple[str, dict]] = [
        ("ai_cli.firstmate.tmux_panes_all_dead", {"return_value": False}),
        ("ai_cli.session._tmux_session_names", {"return_value": []}),
        ("ai_cli.session_cli.services._ensure_dolt_server", {}),
        ("ai_cli.session_cli.install._launch_install_origin", {}),
        ("ai_cli.main._tunnel._ensure_nats_tunnel", {}),
        ("ai_cli.session.get_project_prefix", {"return_value": "myproject"}),
        ("ai_cli.firstmate.tmux_has_session", {"return_value": live}),
        ("ai_cli.config.detect_machine_profile", {"return_value": {"host_id": "workstation", "os_type": "linux"}}),
        ("ai_cli.tmux_setup.config_opts_out", {"return_value": False}),
    ]
    if not real_names:
        targets.append(
            (
                "ai_cli.session_launch.identity._resolve_session_identity",
                {"return_value": ("c-hub-chief-1", "hub-chief-1")},
            )
        )
    for target, kwargs in targets:
        stack.enter_context(patch(target, **kwargs))
    # run_cli restores os.environ on exit, so the environment the launch would inherit is
    # observable only at hand-off time: record it from inside the mock.
    seen: dict[str, str | None] = {}
    launch.side_effect = lambda **_kwargs: seen.update({k: os.environ.get(k) for k in (cos.FM_HOME_ENV, cos.ROLE_ENV)})
    launch.seen_env = seen
    return launch


class TestCosCommand:
    @pytest.mark.parametrize("dry_run", [False, True])
    def test_given_missing_host_alias_when_chief_launched_then_refuses_without_registration(self, seeded_home, dry_run):
        from ai_cli.session_naming import HostAliasError

        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            stack.enter_context(
                patch(
                    "ai_cli.session_naming.resolve_host_alias", side_effect=HostAliasError("no host alias configured")
                )
            )
            code, _out, err = run_cli(["ai", "c", "-F", *(["--dry-run"] if dry_run else [])])
            launch.assert_not_called()
        assert code == 1
        assert "no host alias configured" in err
        assert not cos.registration_path(seeded_home).exists()
        assert not cos.registry_path(seeded_home).exists()

    @pytest.mark.parametrize("command", [["c", "-F"], ["g", "-F"], ["p", "-F"], ["cx", "-F"]])
    @pytest.mark.parametrize("suffix", [[], ["review"]])
    @pytest.mark.usefixtures("chief_names")
    def test_given_host_alias_when_chief_registered_then_names_equal_the_launch_plan(
        self, seeded_home, monkeypatch, command, suffix
    ):
        from ai_cli import session_naming

        monkeypatch.setattr(session_naming, "resolve_host_alias", lambda: "box")
        real_launch = session_launch._do_session_launch
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            stack.enter_context(patch("ai_cli.session._resolve_is_remote", return_value=False))
            stack.enter_context(patch("ai_cli.session.is_current_project_resolved", return_value=True))
            stack.enter_context(patch("ai_cli.tmux_setup.tmux_present", return_value=True))
            plan = stack.enter_context(patch("ai_cli.session_launch.launch._print_launch_plan"))
            # The pi and codex engines refuse to start without their binary on PATH; a CI runner has
            # neither, and this test is about names, not about those binaries.
            real_which = shutil.which
            stack.enter_context(
                patch(
                    "shutil.which",
                    side_effect=lambda cmd, *a, **k: (
                        f"/usr/bin/{cmd}" if cmd in {"pi", "codex"} else real_which(cmd, *a, **k)
                    ),
                )
            )

            # Exercise the real launch's name resolution, stopping at its read-only plan.
            def dry_launch(**kwargs):
                kwargs["dry_run"] = True
                return real_launch(**kwargs)

            launch.side_effect = dry_launch
            code, _out, err = run_cli(["ai", *command, *suffix])
            assert code == 0, err
            plan.assert_called_once()
        registration = json.loads(cos.registration_path(seeded_home).read_text())
        expected_name = "hub-box-chief-" + ("review-" if suffix else "") + "ada"
        assert plan.call_args.kwargs["ai_name"] == expected_name
        assert registration["native_agent_name"] == plan.call_args.kwargs["ai_name"]
        assert registration["tmux_target"] == plan.call_args.kwargs["session_id"]
        assert cos.registration_is_live(
            registration, has_session=lambda target: target == plan.call_args.kwargs["session_id"]
        )

    def test_given_seeded_home_when_launched_then_registers_exports_env_and_hands_off_with_a_worktree(
        self, seeded_home, monkeypatch
    ):
        monkeypatch.delenv(cos.FM_HOME_ENV, raising=False)
        monkeypatch.delenv(cos.ROLE_ENV, raising=False)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False)
            code, _out, err = run_cli(["ai", "c", "-F"])
            assert code == 0, err
            launch.assert_called_once()
            kwargs = launch.call_args.kwargs
        assert kwargs["engine"] == "c"
        assert kwargs["name"] == "chief"
        assert kwargs["no_worktree"] is False
        assert launch.seen_env[cos.FM_HOME_ENV] == str(seeded_home)
        assert launch.seen_env[cos.ROLE_ENV] == "firstmate"
        registration = json.loads(cos.registration_path(seeded_home).read_text())
        assert registration["native_agent_name"] == "hub-chief-1"
        assert registration["tmux_target"] == "c-hub-chief-1"
        assert registration["machine_key"] == "machine-key-1"
        assert registration["machine_name"] == "workstation"
        assert "firstmate registered: agent hub-chief-1" in err

    def test_given_no_worktree_requested_when_launched_then_isolation_is_off(self, seeded_home):
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False)
            code, _out, err = run_cli(["ai", "c", "-F", "-W"])
            assert code == 0, err
            assert launch.call_args.kwargs["no_worktree"] is True

    def test_given_dry_run_when_launched_then_nothing_is_registered(self, seeded_home):
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False)
            code, _out, _err = run_cli(["ai", "c", "-F", "--dry-run"])
            assert code == 0
            assert launch.call_args.kwargs["dry_run"] is True
        assert not cos.registration_path(seeded_home).exists()
        assert not cos.registry_path(seeded_home).exists()

    def test_given_missing_home_when_launched_then_refuses_before_any_launch(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
        monkeypatch.setenv(cos.MACHINE_KEY_ENV, "machine-key-1")
        with patch("ai_cli.session_launch.launch._do_session_launch") as launch:
            code, _out, err = run_cli(["ai", "c", "-F"])
        assert code == 1
        assert "does not exist" in err
        assert "machine-key-1" in err
        launch.assert_not_called()

    def test_given_no_machine_key_when_launched_then_refuses_naming_the_env_var(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
        monkeypatch.delenv(cos.MACHINE_KEY_ENV, raising=False)
        with patch("ai_cli.session_launch.launch._do_session_launch") as launch:
            code, _out, err = run_cli(["ai", "c", "-F"])
        assert code == 1
        assert cos.MACHINE_KEY_ENV in err
        launch.assert_not_called()

    def test_given_live_chief_when_launched_again_then_attaches_to_it_and_writes_nothing(self, seeded_home):
        registration = {"schema_version": 1, "native_agent_name": "hub-chief-1", "tmux_target": "c-hub-chief-1"}
        cos.registration_path(seeded_home).write_text(json.dumps(registration))
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True)
            code, _out, err = run_cli(["ai", "c", "-F"])
            launch.assert_not_called()
            launch.attach.assert_called_once_with("c-hub-chief-1")
        assert code == 0, err
        assert "attaching to the running firstmate hub-chief-1" in err

    def test_given_live_chief_when_launched_with_split_then_it_is_split_instead_of_attached(
        self, seeded_home, monkeypatch
    ):
        registration = {"schema_version": 1, "native_agent_name": "hub-chief-1", "tmux_target": "c-hub-chief-1"}
        cos.registration_path(seeded_home).write_text(json.dumps(registration))
        monkeypatch.delenv("TERM_PROGRAM", raising=False)
        monkeypatch.delenv("LC_TERMINAL", raising=False)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True)
            code, _out, err = run_cli(["ai", "c", "-F", "-A"])
            launch.assert_not_called()
            launch.attach.assert_not_called()
        assert code == 0, err
        assert "split needs iTerm2 on macOS" in err
        assert "attach with `ai attach c-hub-chief-1`" in err
        assert "attaching to the running firstmate" not in err
        assert json.loads(cos.registration_path(seeded_home).read_text()) == registration
        assert not cos.registry_path(seeded_home).exists()

    def test_given_dead_registration_when_launched_then_re_registers_with_next_generation(self, seeded_home):
        cos.registration_path(seeded_home).write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "native_agent_name": "hub-chief-1",
                    "tmux_target": "c-hub-chief-1",
                }
            )
        )
        cos.registry_path(seeded_home).write_text(json.dumps({"schema_version": 2, "chief_generation": 3}))
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False)
            code, _out, _err = run_cli(["ai", "c", "-F"])
            launch.assert_called_once()
        assert code == 0
        assert json.loads(cos.registry_path(seeded_home).read_text())["chief_generation"] == 4

    @pytest.mark.usefixtures("chief_names")
    def test_given_positional_suffix_when_launched_then_it_names_the_session(self, seeded_home):
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "-F", "review"])
            assert code == 0, err
            assert launch.call_args.kwargs["name"] == "hub-tst-chief-review-ada"
        registration = json.loads(cos.registration_path(seeded_home).read_text())
        assert registration["native_agent_name"] == "hub-tst-chief-review-ada"
        assert registration["tmux_target"] == "c-hub-tst-chief-review-ada"

    def test_given_explicit_home_option_when_launched_then_that_home_is_used(self, tmp_path, monkeypatch):
        monkeypatch.delenv(cos.MACHINE_KEY_ENV, raising=False)
        home = tmp_path / "custom-home"
        (home / "config").mkdir(parents=True)
        (home / "config" / "message-transports.json").write_text(VALID_POLICY)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False)
            code, _out, _err = run_cli(["ai", "c", "-F", "-H", str(home), "-k", "key-x"])
            launch.assert_called_once()
        assert code == 0
        assert launch.seen_env[cos.FM_HOME_ENV] == str(home)
        assert json.loads(cos.registration_path(home).read_text())["machine_key"] == "key-x"

    def test_given_help_when_asked_then_cos_is_documented(self):
        code, out, _err = run_cli(["ai", "c", "-F", "--help"])
        assert code == 0
        assert "--machine-key" in out
        assert "--fm-home" in out
        assert "--dry-run" in out


class TestChiefFlag:
    """`--firstmate` turns any engine's session into this machine's chief session."""

    def test_given_claude_chief_when_launched_then_named_chief_with_a_worktree(
        self, seeded_home, monkeypatch, chief_names
    ):
        monkeypatch.delenv(cos.FM_HOME_ENV, raising=False)
        monkeypatch.delenv(cos.ROLE_ENV, raising=False)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "--firstmate"])
            assert code == 0, err
            kwargs = launch.call_args.kwargs
        assert kwargs["engine"] == "c"
        assert kwargs["name"] == "hub-tst-chief-ada"
        assert kwargs["no_worktree"] is False
        assert launch.seen_env[cos.FM_HOME_ENV] == str(seeded_home)
        assert launch.seen_env[cos.ROLE_ENV] == "firstmate"
        registration = json.loads(cos.registration_path(seeded_home).read_text())
        assert registration["native_agent_name"] == "hub-tst-chief-ada"
        assert registration["tmux_target"] == "c-hub-tst-chief-ada"

    def test_given_human_names_when_the_chief_launches_then_a_picked_name_follows_and_a_second_chief_is_refused(
        self, seeded_home, tmp_path, monkeypatch
    ):
        from name_fleet import build_fleet

        from ai_cli import session_naming

        own_host_id = session_naming.host_id
        (tmp_path / "fleet").mkdir()
        fleet = build_fleet(tmp_path / "fleet", monkeypatch)
        # Keep this module's host id, the one its alias registry names (alias "tst").
        monkeypatch.setattr(session_naming, "host_id", own_host_id)
        monkeypatch.setenv("AI_CLI_SESSION_NAMES", "1")
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "--firstmate"])
            assert code == 0, err
            title = launch.call_args.kwargs["name"]
        token = title.rsplit("-", 1)[-1]
        assert title == f"hub-tst-chief-{token}"
        assert fleet.rows()[token]["label"] == "chief"
        assert json.loads(cos.registration_path(seeded_home).read_text())["native_agent_name"] == title

        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True, real_names=True)
            stack.enter_context(patch("ai_cli.session._tmux_session_names", return_value=[f"c-{title}"]))
            code, _out, err = run_cli(["ai", "c", "--firstmate", "review"])
        assert code == 1
        assert "one chief per machine" in err
        assert not launch.called

    @pytest.mark.usefixtures("chief_names")
    def test_given_a_positional_suffix_when_launched_then_it_sits_between_chief_and_the_first_name(self, seeded_home):
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "--firstmate", "review"])
            assert code == 0, err
            assert launch.call_args.kwargs["name"] == "hub-tst-chief-review-ada"
        registration = json.loads(cos.registration_path(seeded_home).read_text())
        assert registration["native_agent_name"] == "hub-tst-chief-review-ada"
        assert registration["tmux_target"] == "c-hub-tst-chief-review-ada"

    @pytest.mark.usefixtures("chief_names")
    def test_given_an_unsafe_suffix_when_launched_then_it_is_sanitized_like_any_session_name(self, seeded_home):
        with ExitStack() as stack:
            _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "--firstmate", "Review/Queue"])
            assert code == 0, err
        registration = json.loads(cos.registration_path(seeded_home).read_text())
        assert registration["native_agent_name"] == "hub-tst-chief-review-queue-ada"

    @pytest.mark.parametrize("engine", ["c", "g", "p", "cx"])
    @pytest.mark.usefixtures("chief_names")
    def test_given_any_engine_when_chief_then_that_engine_launches_as_the_chief(self, engine, seeded_home):
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", engine, "-F"])
            assert code == 0, err
            kwargs = launch.call_args.kwargs
        assert kwargs["engine"] == engine
        assert kwargs["name"] == "hub-tst-chief-ada"
        registration = json.loads(cos.registration_path(seeded_home).read_text())
        assert registration["tmux_target"] == f"{engine}-hub-tst-chief-ada"

    @pytest.mark.usefixtures("chief_names")
    def test_given_no_worktree_requested_when_chief_then_isolation_is_off(self, seeded_home):
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "--firstmate", "-W"])
            assert code == 0, err
            assert launch.call_args.kwargs["no_worktree"] is True

    @pytest.mark.usefixtures("chief_names")
    def test_given_explicit_home_and_key_when_chief_then_that_home_is_used(self, tmp_path, monkeypatch):
        monkeypatch.delenv(cos.MACHINE_KEY_ENV, raising=False)
        home = tmp_path / "custom-home"
        (home / "config").mkdir(parents=True)
        (home / "config" / "message-transports.json").write_text(VALID_POLICY)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "p", "-F", "-H", str(home), "-k", "key-x"])
            assert code == 0, err
        assert launch.seen_env[cos.FM_HOME_ENV] == str(home)
        assert json.loads(cos.registration_path(home).read_text())["machine_key"] == "key-x"

    def test_given_a_live_chief_when_chief_launched_again_then_attaches_to_it(self, seeded_home):
        cos.registration_path(seeded_home).write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "native_agent_name": "hub-chief-1",
                    "tmux_target": "c-hub-chief-1",
                }
            )
        )
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True, real_names=True)
            code, _out, err = run_cli(["ai", "g", "--firstmate"])
            launch.assert_not_called()
            launch.attach.assert_called_once_with("c-hub-chief-1")
        assert code == 0, err

    def test_given_chief_options_without_chief_when_launched_then_usage_error(self, seeded_home):
        with patch("ai_cli.session_launch.launch._do_session_launch") as launch:
            code, _out, err = run_cli(["ai", "c", "-k", "machine-key-1"])
        assert code == 1
        assert "--firstmate" in err
        launch.assert_not_called()

    def test_given_an_ordinary_session_when_launched_then_nothing_is_registered(self, seeded_home, monkeypatch):
        monkeypatch.delenv(cos.ROLE_ENV, raising=False)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c"])
            assert code == 0, err
            assert launch.seen_env[cos.ROLE_ENV] is None
        assert not cos.registration_path(seeded_home).exists()

    @pytest.mark.usefixtures("chief_names")
    def test_given_dry_run_when_chief_then_nothing_is_registered(self, seeded_home):
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "--firstmate", "--dry-run"])
            assert code == 0, err
            assert launch.call_args.kwargs["dry_run"] is True
        assert not cos.registration_path(seeded_home).exists()
        assert not cos.registry_path(seeded_home).exists()

    @pytest.mark.parametrize("engine", ["c", "g", "p", "cx"])
    def test_given_help_when_asked_then_every_engine_documents_the_chief_options(self, engine):
        code, out, _err = run_cli(["ai", engine, "--help"])
        assert code == 0
        assert "--firstmate" in out
        assert "--machine-key" in out
        assert "--fm-home" in out


def test_tmux_env_forwarding_carries_the_chief_home_and_role_only_when_set():
    from ai_cli.session_launch.engine_command import build_tmux_env_flags

    flags = build_tmux_env_flags({"PATH": "/bin", "FM_HOME": "/state/chief", "AI_SESSION_ROLE": "firstmate"})
    assert "FM_HOME=/state/chief" in flags
    assert "AI_SESSION_ROLE=firstmate" in flags
    plain = build_tmux_env_flags({"PATH": "/bin"})
    assert not any(flag.startswith(("FM_HOME=", "AI_SESSION_ROLE=")) for flag in plain)
    xdg = next(flag for flag in plain if flag.startswith("XDG_STATE_HOME="))
    assert Path(xdg.split("=", 1)[1]).is_absolute()


REMOTE_CONFIG = with_environment_config(
    {
        "remote": {
            "default": "hz",
            "machines": {
                "fw": {"host": "fw.example.com", "user": "dev", "port": 22, "identity_file": "", "transport": "ssh"},
                "hz": {"host": "hz.example.com", "user": "root", "port": 22, "identity_file": "", "transport": "ssh"},
            },
        }
    }
)


def _explode(*_args, **_kwargs):
    raise AssertionError("a remote chief dispatch resolved or wrote chief state on the dispatching machine")


def _which_finding(*programs):
    """A ``shutil.which`` stand-in that finds ``programs`` and defers every other lookup.

    A CI runner may lack an engine binary or ssh (the Windows runners have no ssh on PATH),
    and the remote launch refuses without ssh before it reaches the mocked ssh runner.
    """
    real_which = shutil.which
    return lambda cmd, *a, **k: f"/usr/bin/{cmd}" if cmd in programs else real_which(cmd, *a, **k)


def _dispatcher_patches(stack: ExitStack) -> None:
    """The dispatching machine as the Mac sees it: no chief home, no host alias for this repo.

    Every chief-home call and every network call is a tripwire, so the dispatching side is
    proved to resolve, check and write nothing about the chief: that is all the remote's.
    """
    for target in (
        "ai_cli.firstmate.resolve_chief_home",
        "ai_cli.firstmate.read_registration",
        "ai_cli.firstmate.write_registration",
        "ai_cli.main.subprocess.run",
        "os.execvp",
    ):
        stack.enter_context(patch(target, side_effect=_explode))
    from ai_cli.session_naming import HostAliasError

    stack.enter_context(
        patch("ai_cli.session_naming.resolve_host_alias", side_effect=HostAliasError("no host alias here"))
    )
    stack.enter_context(patch("ai_cli.session.get_project_prefix", return_value="hub"))
    stack.enter_context(patch("ai_cli.config.get_current_project_name", return_value="myhub"))
    stack.enter_context(patch("ai_cli.direnv_setup.ensure_direnv"))
    stack.enter_context(patch("shutil.which", side_effect=_which_finding("pi", "codex", "ssh")))


class TestRemoteChief:
    """A chief runs on whichever machine it is launched on; `-R` puts it on the remote one.

    Cross-machine messaging reaches it wherever it runs, so the dispatching machine only
    plans the ssh hand-off and forwards ``--firstmate``; the remote ``ai`` owns the chief
    home, the one-chief check, the registration and the host-aliased session name.
    """

    @pytest.mark.parametrize("command", [["c", "-F"], ["g", "-F"], ["p", "-F"], ["cx", "--firstmate"]])
    def test_given_remote_machine_when_chief_dry_run_then_plan_hands_the_chief_to_that_host(
        self, command, monkeypatch, tmp_path
    ):
        monkeypatch.delenv(cos.MACHINE_KEY_ENV, raising=False)
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
        engine = command[0]
        with ExitStack() as stack:
            _dispatcher_patches(stack)
            code, out, err = run_cli(["ai", *command, "-R", "-m", "fw", "--dry-run"], config=REMOTE_CONFIG)
        assert code == 0, err
        assert "target host  dev@fw.example.com:22 (ssh)" in out
        assert f"remote cmd   ai {engine} --is-remote --project-prefix hub --project myhub --firstmate chief" in out
        assert "role         firstmate" in out
        assert not (tmp_path / "state" / "chief").exists()

    def test_given_home_options_when_remote_chief_dry_run_then_they_reach_the_remote_ai_unexpanded(
        self, monkeypatch, tmp_path, click_expands_like_windows
    ):
        """The remote machine resolves ``~`` against its own home, so the dispatcher must not.

        Run with Click's Windows argument expansion switched on, on every OS: that expansion
        is what turned ``~/chief home`` into the dispatching machine's own path before it was
        forwarded (caught by test-windows on the first push).
        """
        monkeypatch.delenv(cos.MACHINE_KEY_ENV, raising=False)
        monkeypatch.setenv("HOME", str(tmp_path / "dispatcher-home"))
        monkeypatch.setenv("USERPROFILE", str(tmp_path / "dispatcher-home"))
        with ExitStack() as stack:
            _dispatcher_patches(stack)
            code, out, err = run_cli(
                ["ai", "c", "-F", "-R", "-m", "fw", "-k", "key-x", "-H", "~/chief home", "review", "--dry-run"],
                config=REMOTE_CONFIG,
            )
        assert code == 0, err
        assert "--firstmate --machine-key key-x --fm-home '~/chief home' chief-review" in out
        assert "dispatcher-home" not in out

    @pytest.mark.parametrize(
        ("argv", "expands"),
        [
            (["c", "-F", "-H", "~/x"], False),
            (["-v", "cx"], False),
            (["migrate-transcript", "~/dest"], True),
            ([], True),
        ],
    )
    def test_given_a_command_when_windows_argv_expansion_decided_then_only_session_launches_opt_out(
        self, argv, expands
    ):
        from ai_cli.main import _windows_expand_args

        assert _windows_expand_args(argv) is expands

    @pytest.mark.usefixtures("chief_names")
    def test_given_tilde_home_when_local_chief_launched_then_it_still_expands_here(
        self, tmp_path, monkeypatch, click_expands_like_windows
    ):
        monkeypatch.delenv(cos.MACHINE_KEY_ENV, raising=False)
        home = tmp_path / "dispatcher-home"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        chief_home = home / "chief home"
        (chief_home / "config").mkdir(parents=True)
        (chief_home / "config" / "message-transports.json").write_text(VALID_POLICY)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "-F", "-k", "key-x", "-H", "~/chief home"])
            assert code == 0, err
        assert launch.seen_env[cos.FM_HOME_ENV] == str(chief_home)

    def test_given_unconfigured_remote_machine_when_chief_launched_then_refuses_before_anything(self, monkeypatch):
        monkeypatch.delenv(cos.MACHINE_KEY_ENV, raising=False)
        with ExitStack() as stack:
            _dispatcher_patches(stack)
            code, _out, err = run_cli(["ai", "c", "-F", "-R", "-m", "nope", "--dry-run"], config=REMOTE_CONFIG)
        assert code == 1
        assert "nope" in err
        assert "fw, hz" in err

    def test_given_real_dispatch_when_unnumbered_remote_chief_launched_then_the_remote_host_picks_the_chief(
        self, monkeypatch, tmp_path
    ):
        """No slot is allocated here: the next free index would be a second chief the remote refuses."""
        from conftest import _run_cli_with_args

        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
        with (
            patch("ai_cli.main.sys.platform", "linux"),
            patch("shutil.which", side_effect=_which_finding("ssh")),
            patch("ai_cli.firstmate.write_registration", side_effect=_explode),
        ):
            runner = _run_cli_with_args(["ai", "c", "-F", "-R", "-m", "fw"], REMOTE_CONFIG, capture_ssh_runner=True)
        runner.assert_called_once()
        ssh_args = runner.call_args[0][0]
        assert "dev@fw.example.com" in ssh_args
        assert "--firstmate chief )" in ssh_args[-1]

    def test_given_allocated_remote_slot_when_remote_side_runs_then_it_registers_that_slot_with_its_alias(
        self, seeded_home, monkeypatch
    ):
        from ai_cli import session_naming

        monkeypatch.delenv(cos.FM_HOME_ENV, raising=False)
        monkeypatch.setattr(session_naming, "resolve_host_alias", lambda: "fw")
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(
                ["ai", "c", "--is-remote", "--project-prefix", "hub", "--firstmate", "c-r-hub-fw-chief-1"]
            )
            assert code == 0, err
            assert launch.call_args.kwargs["name"] == "c-r-hub-fw-chief-1"
        registration = json.loads(cos.registration_path(seeded_home).read_text())
        assert registration["native_agent_name"] == "hub-fw-chief-1"
        assert registration["tmux_target"] == "c-r-hub-fw-chief-1"
        assert launch.seen_env[cos.FM_HOME_ENV] == str(seeded_home)
        assert launch.seen_env[cos.ROLE_ENV] == "firstmate"

    def test_given_live_chief_on_remote_when_remote_side_runs_then_refuses(self, seeded_home):
        cos.registration_path(seeded_home).write_text(
            json.dumps({"schema_version": 1, "native_agent_name": "hub-fw-chief-1", "tmux_target": "c-hub-fw-chief-1"})
        )
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True, real_names=True)
            code, _out, err = run_cli(
                ["ai", "c", "--is-remote", "--project-prefix", "hub", "--firstmate", "c-r-hub-fw-chief-2"]
            )
            launch.assert_not_called()
        assert code == REMOTE_LAUNCH_REFUSED_EXIT
        assert "already running" in err

    def test_given_no_host_alias_on_remote_when_remote_side_runs_then_refuses_without_registration(self, seeded_home):
        from ai_cli.session_naming import HostAliasError

        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            stack.enter_context(
                patch(
                    "ai_cli.session_naming.resolve_host_alias", side_effect=HostAliasError("no host alias configured")
                )
            )
            code, _out, err = run_cli(["ai", "c", "--is-remote", "--project-prefix", "hub", "--firstmate"])
            launch.assert_not_called()
        assert code == REMOTE_LAUNCH_REFUSED_EXIT
        assert "no host alias configured" in err
        assert not cos.registration_path(seeded_home).exists()


class TestChiefSessionName:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("", "chief"),
            ("review", "chief-review"),
            ("2", "chief-2"),
            ("chief-review", "chief-review"),
            ("hub-fw-chief-1", "hub-fw-chief-1"),
            ("c-r-hub-fw-chief-1", "c-r-hub-fw-chief-1"),
        ],
    )
    def test_given_a_name_when_chief_named_then_chief_is_never_doubled(self, name, expected):
        assert cos.chief_session_name(name) == expected


def _real_plan(stack: ExitStack, monkeypatch):
    """Run the real launch up to its read-only local plan, recording the plan and the cwd."""
    from ai_cli import session_naming

    monkeypatch.setattr(session_naming, "resolve_host_alias", lambda: "fw")
    real_launch = session_launch._do_session_launch
    launch = _launch_patches(stack, live=False, real_names=True)
    stack.enter_context(patch("ai_cli.session._resolve_is_remote", return_value=False))
    stack.enter_context(patch("ai_cli.tmux_setup.tmux_present", return_value=True))
    stack.enter_context(patch("ai_cli.direnv_setup.ensure_direnv"))
    plan = stack.enter_context(patch("ai_cli.session_launch.launch._print_launch_plan"))
    plan.side_effect = lambda **_kwargs: plan.__dict__.setdefault("cwd", Path.cwd())

    def dry_launch(**kwargs):
        kwargs["dry_run"] = True
        return real_launch(**kwargs)

    launch.side_effect = dry_launch
    return launch, plan


class TestChiefLaunchForms:
    """`ai c chief[-N]`, `ai c [N] --firstmate`, with or without -R and -p hub, are all the
    chief launch in myhub whatever the cwd: a new chief is `hub-<host-alias>-chief-<first
    name>`, and an index chief started before first names keeps `hub-<host-alias>-chief-<N>`."""

    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            (["chief"], "hub-fw-chief-ada"),
            (["chief-3"], "hub-fw-chief-3"),
            (["chief-3", "-p", "hub"], "hub-fw-chief-3"),
            (["chief", "-p", "myhub"], "hub-fw-chief-ada"),
            (["--firstmate"], "hub-fw-chief-ada"),
            (["2", "--firstmate"], "hub-fw-chief-2"),
            (["2", "-F", "-p", "hub"], "hub-fw-chief-2"),
        ],
    )
    @pytest.mark.usefixtures("chief_names")
    def test_given_a_chief_form_from_another_repo_when_dry_run_then_environment_repo_chief_slot_is_planned(
        self, argv, expected, seeded_home, chief_project, monkeypatch, tmp_path
    ):
        if expected[-1].isdigit():
            _hold_index(chief_project, expected)
        other_repo = tmp_path / "projects" / "other-repo"
        other_repo.mkdir(parents=True)
        monkeypatch.chdir(other_repo)
        with ExitStack() as stack:
            _launch, plan = _real_plan(stack, monkeypatch)
            code, _out, err = run_cli(["ai", "c", *argv])
            assert code == 0, err
            plan.assert_called_once()
        assert plan.call_args.kwargs["ai_name"] == expected
        assert plan.call_args.kwargs["session_id"] == f"c-{expected}"
        assert plan.cwd == chief_project

    @pytest.mark.parametrize("name", ["chief", "chief-3"])
    @pytest.mark.usefixtures("chief_names")
    def test_given_positional_chief_name_when_launched_then_it_registers_and_exports_like_the_flag(
        self, name, seeded_home, chief_project, monkeypatch
    ):
        from ai_cli import session_naming

        if name == "chief-3":
            _hold_index(chief_project, "hub-fw-chief-3")

        monkeypatch.setattr(session_naming, "resolve_host_alias", lambda: "fw")
        monkeypatch.delenv(cos.FM_HOME_ENV, raising=False)
        monkeypatch.delenv(cos.ROLE_ENV, raising=False)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", name])
            assert code == 0, err
            kwargs = launch.call_args.kwargs
        assert kwargs["project"] == CHIEF_PROJECT
        assert launch.seen_env[cos.FM_HOME_ENV] == str(seeded_home)
        assert launch.seen_env[cos.ROLE_ENV] == "firstmate"
        registration = json.loads(cos.registration_path(seeded_home).read_text())
        assert registration["native_agent_name"] == ("hub-fw-chief-3" if name.endswith("3") else "hub-fw-chief-ada")

    @pytest.mark.parametrize(
        ("argv", "remote_tail"),
        [
            (["chief-2", "-R"], "--firstmate chief-2"),
            (["chief", "-R", "-p", "hub"], "--firstmate chief"),
            (["2", "-R", "--firstmate"], "--firstmate chief-2"),
        ],
    )
    def test_given_a_chief_form_with_remote_when_dry_run_then_remote_environment_repo_chief_is_planned(
        self, argv, remote_tail, monkeypatch, tmp_path
    ):
        monkeypatch.delenv(cos.MACHINE_KEY_ENV, raising=False)
        monkeypatch.chdir(tmp_path)
        with ExitStack() as stack:
            _dispatcher_patches(stack)
            stack.enter_context(patch("ai_cli.config.get_current_project_name", return_value="other-repo"))
            code, out, err = run_cli(["ai", "c", *argv, "-m", "fw", "--dry-run"], config=REMOTE_CONFIG)
        assert code == 0, err
        assert f"ai c --is-remote --project-prefix hub --project myhub {remote_tail}\n" in out

    @pytest.mark.parametrize("name", ["chief-x", "chief-review", "hub-fw-chief-x"])
    def test_given_a_malformed_chief_name_without_the_flag_when_launched_then_refuses(self, name, seeded_home):
        with patch("ai_cli.session_launch.launch._do_session_launch") as launch:
            code, _out, err = run_cli(["ai", "c", name])
        assert code == 1
        assert "chief-N" in err
        launch.assert_not_called()
        assert not cos.registration_path(seeded_home).exists()

    @pytest.mark.parametrize("argv", [["chief", "-p", "other-repo"], ["--firstmate", "-p", "other-repo"]])
    def test_given_another_project_when_chief_launched_then_refuses(self, argv, seeded_home):
        with patch("ai_cli.session_launch.launch._do_session_launch") as launch:
            code, _out, err = run_cli(["ai", "c", *argv])
        assert code == 1
        assert "always launches into myhub" in err
        launch.assert_not_called()

    def test_given_a_live_chief_when_positional_chief_launched_then_refuses(self, seeded_home):
        cos.registration_path(seeded_home).write_text(
            json.dumps({"schema_version": 1, "native_agent_name": "hub-fw-chief-1", "tmux_target": "c-hub-fw-chief-1"})
        )
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True, real_names=True)
            code, _out, err = run_cli(["ai", "c", "chief-2"])
            launch.assert_not_called()
        assert code == 1
        assert "already running" in err

    def test_given_an_ordinary_name_when_launched_then_it_is_not_a_chief(self, seeded_home, monkeypatch):
        # Launched from inside a chief session, which exports both to its own shell.
        monkeypatch.setenv(cos.ROLE_ENV, cos.ROLE)
        monkeypatch.setenv(cos.FM_HOME_ENV, str(seeded_home))
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "review-2"])
            assert code == 0, err
            assert launch.seen_env[cos.ROLE_ENV] is None
            assert launch.seen_env[cos.FM_HOME_ENV] is None
        assert not cos.registration_path(seeded_home).exists()


# --- Attach / resume / create and the one naming convention ---
#
# Every chief form, with or without -r, -R and -p hub: running -> attach to the tmux
# session the registration (or tmux) names, writing nothing; tmux alive but CC exited,
# registered but not running, or a saved transcript -> relaunch under the same name;
# nothing -> create (with -r: say there is nothing to resume); another N -> refused.
# Names are c-hub-fw-chief-N locally, c-r-hub-fw-chief-N when launched from
# another machine, never prefixed twice.

REMOTE_SIDE = ["c", "--is-remote", "--project-prefix", "hub", "--project", "myhub", "--firstmate"]


def _hold_index(chief_project: Path, title: str) -> None:
    """Leave the worktree an index session started before first names still holds."""
    (chief_project / ".worktrees" / title).mkdir(parents=True, exist_ok=True)


def _register(home: Path, agent: str = "hub-fw-chief-1", target: str = "c-hub-fw-chief-1") -> dict:
    registration = {"schema_version": 1, "native_agent_name": agent, "tmux_target": target}
    cos.registration_path(home).write_text(json.dumps(registration))
    return registration


@pytest.fixture
def fw_alias(monkeypatch):
    from ai_cli import session_naming

    monkeypatch.setattr(session_naming, "resolve_host_alias", lambda: "fw")
    monkeypatch.delenv(cos.FM_HOME_ENV, raising=False)
    monkeypatch.delenv(cos.ROLE_ENV, raising=False)


class TestAttach:
    @pytest.mark.parametrize(
        "argv",
        [
            ["c", "chief-1"],
            ["c", "chief", "1"],
            ["c", "chief-1", "-p", "hub"],
            ["c", "--firstmate", "1"],
            ["c", "--firstmate"],
            ["c", "-F", "1", "-r"],
        ],
    )
    def test_given_a_running_chief_when_any_form_names_it_then_attaches_and_writes_nothing(
        self, argv, seeded_home, fw_alias
    ):
        registration = _register(seeded_home)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True, real_names=True)
            code, _out, err = run_cli(["ai", *argv])
            launch.assert_not_called()
            launch.attach.assert_called_once_with("c-hub-fw-chief-1")
        assert code == 0, err
        assert json.loads(cos.registration_path(seeded_home).read_text()) == registration
        assert not cos.registry_path(seeded_home).exists()

    def test_given_a_remote_launched_chief_when_attached_locally_then_its_registered_c_r_session_is_used(
        self, seeded_home, fw_alias
    ):
        """Measured 2026-10-13: the chief launched from the Mac runs as c-r-hub-fw-chief-1 on fw."""
        _register(seeded_home, target="c-r-hub-fw-chief-1")
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True, real_names=True)
            code, _out, err = run_cli(["ai", "c", "chief-1"])
            launch.attach.assert_called_once_with("c-r-hub-fw-chief-1")
        assert code == 0, err

    @pytest.mark.parametrize("name", ["c-r-hub-fw-chief-1", "c-hub-fw-chief-1", "chief-1", "chief"])
    def test_given_a_running_chief_when_the_remote_side_resumes_any_allocated_name_then_it_attaches(
        self, name, seeded_home, fw_alias
    ):
        """The remote `ai` receives the allocator's full name; it must never be prefixed again."""
        _register(seeded_home, target="c-r-hub-fw-chief-1")
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True, real_names=True)
            code, _out, err = run_cli(["ai", *REMOTE_SIDE, "--resume", name])
            launch.attach.assert_called_once_with("c-r-hub-fw-chief-1")
        assert code == 0, err
        assert "c-r-hub-fw-c-r" not in err

    def test_given_a_running_chief_when_dry_run_then_the_plan_is_an_attach_and_exit_zero(self, seeded_home, fw_alias):
        _register(seeded_home)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True, real_names=True)
            code, out, err = run_cli(["ai", "c", "chief-1", "--dry-run"])
            launch.attach.assert_not_called()
            launch.assert_not_called()
        assert code == 0, err
        assert "action     attach to tmux session c-hub-fw-chief-1" in out
        assert "created    nothing" in out
        assert not cos.registry_path(seeded_home).exists()

    def test_given_a_running_chief_when_another_n_is_asked_for_then_refuses_naming_the_attach_command(
        self, seeded_home, fw_alias
    ):
        _register(seeded_home)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True, real_names=True)
            code, _out, err = run_cli(["ai", "c", "chief-2"])
            launch.assert_not_called()
            launch.attach.assert_not_called()
        assert code == 1
        assert "already running" in err
        assert "`ai c chief-1`" in err
        assert "`ai c chief-1 -R -p hub`" in err

    def test_given_an_unregistered_chief_in_tmux_when_asked_for_then_attaches_and_registers_it(
        self, seeded_home, fw_alias
    ):
        """A later launch overwrote the registration and died; the real chief still runs."""
        _register(seeded_home, agent="hub-fw-chief-2", target="c-r-hub-fw-chief-2")
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            stack.enter_context(
                patch("ai_cli.session._tmux_session_names", return_value=["c-r-hub-fw-chief-1", "c-r-hub-1"])
            )
            code, _out, err = run_cli(["ai", "c", "chief-1"])
            launch.attach.assert_called_once_with("c-r-hub-fw-chief-1")
        assert code == 0, err
        registration = json.loads(cos.registration_path(seeded_home).read_text())
        assert (registration["native_agent_name"], registration["tmux_target"]) == (
            "hub-fw-chief-1",
            "c-r-hub-fw-chief-1",
        )


class TestResumeAndCreate:
    @pytest.mark.usefixtures("chief_names")
    def test_given_tmux_alive_but_cc_exited_when_launched_then_resumes_under_the_same_name(
        self, seeded_home, chief_project, fw_alias
    ):
        _register(seeded_home)
        _hold_index(chief_project, "hub-fw-chief-1")
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True, real_names=True)
            stack.enter_context(patch("ai_cli.firstmate.tmux_panes_all_dead", return_value=True))
            code, _out, err = run_cli(["ai", "c", "-F", "-r"])
            launch.attach.assert_not_called()
            kwargs = launch.call_args.kwargs
        assert code == 0, err
        assert kwargs["name"] == "chief-1"
        assert kwargs["resume"] is False
        assert "its process has exited; resuming it as chief-1" in err

    @pytest.mark.usefixtures("chief_names")
    def test_given_a_registered_chief_not_running_when_resumed_then_relaunches_it_by_name(
        self, seeded_home, chief_project, fw_alias
    ):
        _register(seeded_home, target="c-r-hub-fw-chief-1")
        _hold_index(chief_project, "hub-fw-chief-1")
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "-F", "1", "-r"])
            kwargs = launch.call_args.kwargs
        assert code == 0, err
        assert kwargs["name"] == "chief-1"
        assert kwargs["resume"] is False
        assert json.loads(cos.registration_path(seeded_home).read_text())["tmux_target"] == "c-hub-fw-chief-1"

    def test_given_a_registered_chief_stopped_without_a_worktree_when_resumed_then_it_relaunches_by_its_index(
        self, seeded_home, chief_project, fw_alias
    ):
        _register(seeded_home)
        record_stopped_session("c-hub-fw-chief-1")
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "chief-1", "-W"])
            kwargs = launch.call_args.kwargs if launch.call_args else {}
        assert code == 0, err
        assert kwargs["name"] == "chief-1"
        assert kwargs["no_worktree"] is True
        assert not (chief_project / ".worktrees").exists()
        assert json.loads(cos.registration_path(seeded_home).read_text())["native_agent_name"] == "hub-fw-chief-1"

    @pytest.mark.usefixtures("chief_names")
    def test_given_nothing_running_but_a_saved_transcript_when_resumed_then_relaunches_it(
        self, seeded_home, chief_project, fw_alias
    ):
        _hold_index(chief_project, "hub-fw-chief-1")
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            stack.enter_context(
                patch(
                    "ai_cli.session_launch.claude_resume._find_cc_session_candidates_by_title",
                    return_value=[Path("t.jsonl")],
                )
            )
            code, _out, err = run_cli(["ai", "c", "chief-1", "-r"])
            kwargs = launch.call_args.kwargs
        assert code == 0, err
        assert kwargs["name"] == "chief-1"
        assert kwargs["resume"] is False

    @pytest.mark.parametrize(
        ("argv", "exit_code", "reasons"),
        [
            (["c", "chief-1", "-r"], 2, ["no session holds index chief-1", "a new session takes a first name"]),
            (
                [*REMOTE_SIDE, "--resume", "c-r-hub-fw-chief-1"],
                REMOTE_LAUNCH_REFUSED_EXIT,
                ["no resumable chief session for hub-fw-chief-1 on workstation", "start one with `ai c chief`"],
            ),
        ],
    )
    @pytest.mark.usefixtures("chief_names")
    def test_given_nothing_at_all_when_resumed_then_says_so_last_and_writes_nothing(
        self, argv, exit_code, reasons, seeded_home, fw_alias
    ):
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            stack.enter_context(
                patch("ai_cli.session_launch.claude_resume._find_cc_session_candidates_by_title", return_value=[])
            )
            code, _out, err = run_cli(["ai", *argv])
            launch.assert_not_called()
        assert code == exit_code
        last = err.strip().splitlines()[-1]
        for reason in reasons:
            assert reason in last
        assert "start one with `ai c chief-1`" not in err
        assert "c-r-hub-fw-c-r" not in err
        assert not cos.registration_path(seeded_home).exists()

    @pytest.mark.usefixtures("chief_names")
    def test_given_nothing_at_all_when_launched_then_creates_and_registers(self, seeded_home, fw_alias):
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "chief"])
            kwargs = launch.call_args.kwargs
        assert code == 0, err
        assert kwargs["name"] == "hub-fw-chief-ada"
        assert kwargs["extra_args"] == []
        assert json.loads(cos.registration_path(seeded_home).read_text())["native_agent_name"] == "hub-fw-chief-ada"

    def test_given_names_off_when_a_new_chief_is_launched_then_it_is_refused_naming_the_setting(
        self, seeded_home, chief_project, fw_alias
    ):
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "chief"])
            launch.assert_not_called()
        assert code == 2
        assert "environment AI_CLI_SESSION_NAMES turns human session names off" in err
        assert "never an index" in err
        assert not cos.registration_path(seeded_home).exists()
        assert not (chief_project / ".worktrees").exists()

    @pytest.mark.usefixtures("chief_names")
    def test_given_nothing_at_all_when_a_numbered_chief_is_launched_then_it_is_refused_and_nothing_is_registered(
        self, seeded_home, chief_project, fw_alias
    ):
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "chief", "2"])
            launch.assert_not_called()
        assert code == 2
        assert "no session holds index chief-2" in err
        assert not cos.registration_path(seeded_home).exists()
        assert not (chief_project / ".worktrees" / "hub-fw-chief-2").exists()


class TestNaming:
    @pytest.mark.parametrize(
        ("argv", "session_id"),
        [
            (["c", "chief-1"], "c-hub-fw-chief-1"),
            (["c", "chief", "2"], "c-hub-fw-chief-2"),
            (["c", "chief-2", "-p", "hub"], "c-hub-fw-chief-2"),
            (["c", "--firstmate", "2"], "c-hub-fw-chief-2"),
            (["c", "-F", "2"], "c-hub-fw-chief-2"),
            ([*REMOTE_SIDE, "c-r-hub-fw-chief-2"], "c-r-hub-fw-chief-2"),
            ([*REMOTE_SIDE, "chief-2"], "c-r-hub-fw-chief-2"),
            ([*REMOTE_SIDE, "chief"], "c-r-hub-fw-chief-ada"),
            ([*REMOTE_SIDE, "c-hub-fw-chief-1"], "c-r-hub-fw-chief-1"),
        ],
    )
    @pytest.mark.usefixtures("chief_names")
    def test_given_every_chief_launch_form_when_planned_then_the_session_name_is_prefixed_once(
        self, argv, session_id, seeded_home, chief_project, monkeypatch
    ):
        if "--is-remote" not in argv:
            _hold_index(chief_project, session_id.removeprefix("c-"))
        with ExitStack() as stack:
            _launch, plan = _real_plan(stack, monkeypatch)
            if "--is-remote" in argv:
                stack.enter_context(patch("ai_cli.session._resolve_is_remote", return_value=True))
            code, _out, err = run_cli(["ai", *argv])
            assert code == 0, err
        assert plan.call_args.kwargs["session_id"] == session_id

    @pytest.mark.parametrize("prefix", ["c-hub-fw-", "c-r-hub-fw-", "cx-r-hub-fw-", "g-hub-"])
    @pytest.mark.parametrize("name", ["1", "chief-1", "chief", "c-r-hub-fw-chief-1", "c-hub-fw-chief-2"])
    def test_given_any_name_when_compiled_twice_then_the_second_pass_changes_nothing(self, prefix, name):
        from ai_cli.session import session_name_for

        once = session_name_for(prefix, name)
        assert session_name_for(prefix, once) == once
        assert once.count("hub-fw-") <= 1

    def test_given_a_full_remote_name_not_running_when_resolved_then_nothing_is_double_prefixed(self):
        from ai_cli.session import resolve_session

        probes: list[list[str]] = []

        def tmux(cmd, **_kwargs):
            probes.append(cmd)
            return types.SimpleNamespace(returncode=0 if "list-sessions" in cmd else 1, stdout="c-r-hub-1\n")

        with patch("subprocess.run", side_effect=tmux):
            assert resolve_session("c-r-hub-fw-", "c-r-hub-fw-chief-1") == ""
        assert not any("c-r-hub-fw-c-r" in " ".join(cmd) for cmd in probes)


class TestRemoteForms:
    @pytest.mark.parametrize(
        ("argv", "tail"),
        [
            (["c", "-F", "1", "-r"], "--firstmate --resume chief-1"),
            (["c", "chief", "1", "-r"], "--firstmate --resume chief-1"),
            (["c", "chief-1", "-r"], "--firstmate --resume chief-1"),
            (["c", "--firstmate", "1", "-r"], "--firstmate --resume chief-1"),
            (["c", "chief-1", "-p", "hub"], "--firstmate chief-1"),
        ],
    )
    def test_given_every_chief_form_with_remote_when_dry_run_then_the_same_remote_command_is_planned(
        self, argv, tail, monkeypatch
    ):
        monkeypatch.delenv(cos.MACHINE_KEY_ENV, raising=False)
        with ExitStack() as stack:
            _dispatcher_patches(stack)
            code, out, err = run_cli(["ai", *argv, "-R", "-m", "fw", "--dry-run"], config=REMOTE_CONFIG)
        assert code == 0, err
        assert f"remote cmd   ai c --is-remote --project-prefix hub --project myhub {tail}\n" in out
        assert "attach to its running chief, resume a registered chief" in out


class TestProjectOptionWins:
    @pytest.mark.usefixtures("chief_names")
    def test_given_another_repos_cwd_when_p_names_a_repo_then_that_repo_root_is_the_launch_root(
        self, seeded_home, chief_project, monkeypatch, tmp_path
    ):
        _hold_index(chief_project, "hub-fw-7")
        other_repo = tmp_path / "projects" / "other-repo"
        other_repo.mkdir(parents=True)
        monkeypatch.chdir(other_repo)
        with ExitStack() as stack:
            _launch, plan = _real_plan(stack, monkeypatch)
            from ai_cli import direnv_setup

            code, _out, err = run_cli(["ai", "c", "7", "-p", "hub"])
            assert code == 0, err
            direnv_root = direnv_setup.ensure_direnv.call_args[0][0]
        assert plan.cwd == chief_project
        assert plan.call_args.kwargs["session_id"] == "c-hub-fw-7"
        assert direnv_root == chief_project

    @pytest.mark.parametrize("argv", [["c", "chief-1", "-p", "-hub"], ["c", "7", "-p", "-hub"]])
    def test_given_a_dash_led_project_when_launched_then_the_typo_is_named(self, argv, seeded_home):
        with patch("ai_cli.session_launch.launch._do_session_launch") as launch:
            code, _out, err = run_cli(["ai", *argv])
        assert code == 1
        assert "Did you mean `-p hub`?" in err
        assert "drop -p" not in err
        launch.assert_not_called()
        assert not cos.registration_path(seeded_home).exists()

    def test_given_another_repo_with_a_chief_when_launched_then_refuses_naming_the_chief_alias(self, seeded_home):
        with patch("ai_cli.session_launch.launch._do_session_launch") as launch:
            code, _out, err = run_cli(["ai", "c", "chief-1", "-p", "other-repo"])
        assert code == 1
        assert "-p/--project other-repo names another project" in err
        assert "pass `-p hub`" in err
        launch.assert_not_called()


class TestRemoteRelaunchOfAChief:
    """`ai c chief-1 -R` from another machine, as the remote `ai` receives it.

    The dispatcher runs the remote side as ``<shell> -l -c 'ai c --is-remote ...'``. That
    shell is login but not interactive, so a machine key exported below an rc file's
    "not interactive: return" guard never reaches it. Measured on the reporting host: the
    key was unset under ``bash -l -c`` and set under ``bash -i``, so every reattach refused
    with "no machine key" and the local reconnect ladder retried that refusal ten times.
    """

    def test_given_no_machine_key_in_the_remote_shell_when_the_remote_side_launches_then_the_one_seeded_home_is_used(
        self, seeded_home, fw_alias, monkeypatch
    ):
        monkeypatch.delenv(cos.MACHINE_KEY_ENV, raising=False)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", *REMOTE_SIDE, "chief-1"])
            launch.assert_called_once()
        assert code == 0, err
        assert launch.seen_env[cos.FM_HOME_ENV] == str(seeded_home)
        registration = json.loads(cos.registration_path(seeded_home).read_text())
        assert registration["machine_key"] == "machine-key-1"

    def test_given_two_seeded_homes_and_no_machine_key_when_the_remote_side_launches_then_it_refuses_naming_both(
        self, seeded_home, fw_alias, monkeypatch
    ):
        monkeypatch.delenv(cos.MACHINE_KEY_ENV, raising=False)
        other = seeded_home.parent / "machine-key-2"
        shutil.copytree(seeded_home, other)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", *REMOTE_SIDE, "chief-1"])
            launch.assert_not_called()
        assert code == REMOTE_LAUNCH_REFUSED_EXIT
        assert "machine-key-1, machine-key-2" in err
        assert "-k/--machine-key" in err

    def test_given_a_chief_registered_under_an_older_prefix_when_relaunched_then_refuses_naming_session_migrate(
        self, seeded_home, fw_alias, chief_project
    ):
        """The host now names chiefs `hub-fw-...`; the registered one is `hub-chief-1`.

        Relaunching under the new name would open a fresh worktree and a new conversation
        and strand the old ones, while saying it resumed them.
        """
        registration = _register(seeded_home, agent="hub-chief-1", target="c-hub-chief-1")
        (chief_project / ".worktrees" / "hub-chief-1").mkdir(parents=True)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", *REMOTE_SIDE, "chief-1"])
            launch.assert_not_called()
        assert code == REMOTE_LAUNCH_REFUSED_EXIT
        assert f"ai migrate-session hub-chief-1 hub-fw-chief-1 -r {chief_project}" in err
        assert json.loads(cos.registration_path(seeded_home).read_text()) == registration
        assert not (chief_project / ".worktrees" / "hub-fw-chief-1").exists()

    def test_given_the_old_chief_already_migrated_when_relaunched_by_its_old_name_then_resumes_under_the_new_one(
        self, seeded_home, fw_alias, chief_project
    ):
        _register(seeded_home, agent="hub-chief-1", target="c-hub-chief-1")
        (chief_project / ".worktrees" / "hub-fw-chief-1").mkdir(parents=True)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", *REMOTE_SIDE, "chief-1"])
            kwargs = launch.call_args.kwargs
        assert code == 0, err
        assert kwargs["name"] == "chief-1"
        registration = json.loads(cos.registration_path(seeded_home).read_text())
        assert registration["native_agent_name"] == "hub-fw-chief-1"

    def test_given_a_local_launch_refusal_when_not_remote_then_it_still_exits_one(self, monkeypatch, fw_alias):
        monkeypatch.delenv(cos.MACHINE_KEY_ENV, raising=False)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "chief-1"])
            launch.assert_not_called()
        assert code == 1
        assert "no machine key" in err


class TestRelaunchFromBootRecipe:
    @staticmethod
    def _record(chief_project, name):
        return {
            "id": "record-1",
            "name": f"c-{name}",
            "kind": "local",
            "owning_host": "workstation",
            "boot_recipe": {
                "session_name": f"c-{name}",
                "owning_host": "workstation",
                "cwd": str(chief_project),
                "project": "myhub",
                "engine": "c",
                "options": {},
                "extra_args": [],
                "shell": "sh",
                "argv": ["ai", "c", f"c-{name}"],
            },
        }

    @staticmethod
    def _replay(record):
        from ai_cli import session_commands

        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            session_commands._launch_recipe(record, cause="remote_request")
        return launch

    def test_given_the_registered_chief_when_its_recipe_is_replayed_then_the_launch_carries_the_chief_role_and_home(
        self, seeded_home, fw_alias, chief_project
    ):
        _register(seeded_home, agent="hub-fw-chief-1", target="c-hub-fw-chief-1")
        launch = self._replay(self._record(chief_project, "hub-fw-chief-1"))
        launch.assert_called_once()
        assert launch.seen_env == {cos.FM_HOME_ENV: str(seeded_home), cos.ROLE_ENV: cos.ROLE}

    def test_given_an_ordinary_session_when_its_recipe_is_replayed_then_the_launch_carries_no_chief_role_or_home(
        self, seeded_home, fw_alias, chief_project, monkeypatch
    ):
        _register(seeded_home, agent="hub-fw-chief-1", target="c-hub-fw-chief-1")
        monkeypatch.setenv(cos.ROLE_ENV, cos.ROLE)
        monkeypatch.setenv(cos.FM_HOME_ENV, str(seeded_home))
        launch = self._replay(self._record(chief_project, "hub-fw-worker-1"))
        launch.assert_called_once()
        assert launch.seen_env == {cos.FM_HOME_ENV: None, cos.ROLE_ENV: None}

    def test_given_no_registered_chief_when_a_recipe_is_replayed_then_the_launch_carries_no_chief_role_or_home(
        self, seeded_home, fw_alias, chief_project
    ):
        launch = self._replay(self._record(chief_project, "hub-fw-chief-1"))
        launch.assert_called_once()
        assert launch.seen_env == {cos.FM_HOME_ENV: None, cos.ROLE_ENV: None}


@pytest.mark.skipif(importlib.util.find_spec("fcntl") is None, reason="POSIX-only: fcntl advisory locks")
class TestRegistryLock:
    """``ai c -F`` holds the registry lock across its whole load-change-save.

    The other writer of ``registry.json`` takes ``fcntl.flock(LOCK_EX)`` on
    ``<home>/registry.json.lock`` around each load-change-save and replaces the file whole.
    """

    def test_given_a_locked_writer_mid_change_when_chief_launched_then_it_waits_and_the_writer_change_survives(
        self, seeded_home
    ):
        import fcntl
        import threading

        registry = cos.registry_path(seeded_home)
        registry.write_text(json.dumps({"schema_version": 2, "vp_sessions": [{"vp_id": "vp/myproject/old"}]}))
        writer_has_lock = threading.Event()
        cos_loaded = threading.Event()
        writer_saved = threading.Event()
        order: list[str] = []

        def locked_writer():
            fd = os.open(seeded_home / "registry.json.lock", os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                data = json.loads(registry.read_text())
                data["vp_sessions"] = [{"vp_id": "vp/myproject/rekeyed"}]
                writer_has_lock.set()
                # An unlocked launcher loads mid-change; a locked one cannot load until release.
                cos_loaded.wait(timeout=1.0)
                tmp = registry.with_name("registry.json.writer-tmp")
                tmp.write_text(json.dumps(data))
                tmp.replace(registry)
                writer_saved.set()
                order.append("writer released")
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

        real_read = cos._read_json_object

        def observed_read(path, what):
            data = real_read(path, what)
            if path == registry:
                order.append("cos loaded")
                cos_loaded.set()
                writer_saved.wait(timeout=5.0)
            return data

        writer = threading.Thread(target=locked_writer)
        writer.start()
        assert writer_has_lock.wait(timeout=5.0)
        try:
            with ExitStack() as stack:
                _launch_patches(stack, live=False)
                stack.enter_context(patch("ai_cli.firstmate._read_json_object", side_effect=observed_read))
                code, _out, err = run_cli(["ai", "c", "-F"])
        finally:
            writer.join(timeout=10.0)
        assert code == 0, err
        assert order[:2] == ["writer released", "cos loaded"]
        final = json.loads(registry.read_text())
        assert final["vp_sessions"] == [{"vp_id": "vp/myproject/rekeyed"}]
        assert final["chief_routes"]["native_agent_name"] == "hub-chief-1"
        assert final["chief_generation"] == 1


def _config_without(key: str) -> dict:
    config = with_environment_config()
    del config["firstmate"][key]
    return config


class TestChiefSettings:
    """The names that tie a chief to one environment come from ``[firstmate]``, never code."""

    @pytest.mark.parametrize("key", ["project", "session_name", "instance_key_prefix", "homes_dir"])
    def test_given_a_required_setting_unset_when_cos_launched_then_refuses_naming_it_and_writes_nothing(
        self, key, seeded_home, monkeypatch
    ):
        config = _config_without(key)
        monkeypatch.setattr("ai_cli.config.load_config", lambda *_args, **_kwargs: config)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False)
            code, _out, err = _run_cli(["ai", "c", "-F"], config=config)
            launch.assert_not_called()
        assert code == 1
        assert f"firstmate.{key} is not set" in err
        assert not cos.registration_path(seeded_home).exists()
        assert not cos.registry_path(seeded_home).exists()

    def test_given_homes_dir_unset_when_cos_names_its_home_then_launches_without_it(self, seeded_home, monkeypatch):
        config = _config_without("homes_dir")
        monkeypatch.setattr("ai_cli.config.load_config", lambda *_args, **_kwargs: config)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False)
            code, _out, err = _run_cli(["ai", "c", "-F", "-H", str(seeded_home)], config=config)
            launch.assert_called_once()
        assert code == 0, err
        assert cos.registration_path(seeded_home).exists()

    def test_given_a_configured_instance_key_prefix_when_registered_then_the_registry_key_carries_it(
        self, seeded_home, monkeypatch
    ):
        config = with_environment_config({"firstmate": {"instance_key_prefix": "other-env-chief"}})
        monkeypatch.setattr("ai_cli.config.load_config", lambda *_args, **_kwargs: config)
        with ExitStack() as stack:
            _launch_patches(stack, live=False)
            code, _out, err = _run_cli(["ai", "c", "-F"], config=config)
        assert code == 0, err
        registry = json.loads(cos.registry_path(seeded_home).read_text())
        assert registry["chief_instance_key"] == "other-env-chief/machine-key-1"

    def test_given_an_absolute_homes_dir_when_resolved_then_it_is_used_as_given(self, tmp_path, monkeypatch):
        homes = tmp_path / "chief-homes"
        config = with_environment_config({"firstmate": {"homes_dir": str(homes)}})
        monkeypatch.setattr("ai_cli.config.load_config", lambda *_args, **_kwargs: config)
        assert cos.resolve_chief_home(None, "key-1") == homes / "key-1"

    def test_given_a_configured_session_name_when_named_positionally_then_it_is_the_chief_launch(self, monkeypatch):
        config = with_environment_config({"firstmate": {"session_name": "Lead"}})
        monkeypatch.setattr("ai_cli.config.load_config", lambda *_args, **_kwargs: config)
        assert cos.is_chief_positional("lead-2")
        assert cos.chief_session_name("review") == "lead-review"
        assert not cos.is_chief_positional("chief-2")

    def test_given_no_session_name_configured_when_a_name_is_checked_then_nothing_is_a_chief(self, monkeypatch):
        config = _config_without("session_name")
        monkeypatch.setattr("ai_cli.config.load_config", lambda *_args, **_kwargs: config)
        assert not cos.is_chief_positional("chief-1")
        assert not cos.names_a_chief("myproject-box-chief-1")


class TestRemoteChiefPaneName:
    """An unnumbered ``-R`` chief names its local pane after the session the remote host runs.

    The dispatching machine cannot compose that name (the remote host picks the chief and
    joins its own alias into the name), so the pane title, colour lease and cleanup command
    used to carry an invented one that matched no tmux session.
    """

    REMOTE_NAME = "c-r-hub-fw-chief-1"

    def _dispatch(self, monkeypatch, tmp_path, remote_session):
        from conftest import _run_cli_with_args

        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
        with (
            patch("ai_cli.main.sys.platform", "linux"),
            patch("shutil.which", side_effect=_which_finding("ssh")),
            patch("ai_cli.session_launch.remote._request_remote_chief_session", return_value=remote_session),
            patch("ai_cli.iterm2._assign_iterm2_color_slot", return_value=None) as lease,
            patch("ai_cli.iterm2._emit_iterm2_profile_setup") as profile,
        ):
            runner = _run_cli_with_args(["ai", "c", "-F", "-R", "-m", "fw"], REMOTE_CONFIG, capture_ssh_runner=True)
        return runner, lease, profile

    def test_given_remote_runs_a_chief_when_unnumbered_dispatch_then_pane_lease_and_cleanup_use_its_name(
        self, monkeypatch, tmp_path
    ):
        runner, lease, profile = self._dispatch(monkeypatch, tmp_path, self.REMOTE_NAME)

        assert profile.call_args[0][0] == self.REMOTE_NAME
        assert lease.call_args[0][0] == self.REMOTE_NAME
        assert runner.call_args[0][1] == ["ai", "internal", "cleanup-session-files", self.REMOTE_NAME]

    def test_given_remote_runs_a_chief_when_unnumbered_dispatch_then_the_remote_still_picks_the_chief(
        self, monkeypatch, tmp_path
    ):
        runner, _lease, _profile = self._dispatch(monkeypatch, tmp_path, self.REMOTE_NAME)

        assert "--firstmate chief )" in runner.call_args[0][0][-1]
        assert self.REMOTE_NAME not in runner.call_args[0][0][-1]

    def test_given_remote_cannot_name_a_chief_when_unnumbered_dispatch_then_a_placeholder_titles_the_pane(
        self, monkeypatch, tmp_path
    ):
        runner, _lease, profile = self._dispatch(monkeypatch, tmp_path, "")

        title = profile.call_args[0][0]
        assert title and title != self.REMOTE_NAME
        assert runner.call_args[0][1][-1] == title

    @pytest.mark.parametrize("reply", ["", "not json", "[]", '{"other": 1}', '{"session_id": 7}'])
    def test_given_an_unusable_reply_when_remote_chief_asked_then_it_is_no_answer(self, reply):
        from ai_cli.session_launch.remote import _request_remote_chief_session

        with patch("ai_cli.main.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = reply
            assert _request_remote_chief_session(["ssh", "host"], "zsh") == ""

    def test_given_a_failed_command_when_remote_chief_asked_then_it_is_no_answer(self):
        from ai_cli.session_launch.remote import _request_remote_chief_session

        with patch("ai_cli.main.subprocess.run") as run:
            run.return_value.returncode = 1
            run.return_value.stdout = json.dumps({"session_id": self.REMOTE_NAME})
            assert _request_remote_chief_session(["ssh", "host"], "zsh") == ""

    def test_given_ssh_cannot_start_when_remote_chief_asked_then_it_is_no_answer(self):
        from ai_cli.session_launch.remote import _request_remote_chief_session

        with patch("ai_cli.main.subprocess.run", side_effect=OSError("no ssh")):
            assert _request_remote_chief_session(["ssh", "host"], "zsh") == ""

    def test_given_chief_home_options_when_remote_chief_asked_then_they_reach_the_remote_command(self):
        import shlex

        from ai_cli.session_launch.remote import _request_remote_chief_session

        with patch("ai_cli.main.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = json.dumps({"session_id": self.REMOTE_NAME})
            answer = _request_remote_chief_session(
                ["ssh", "host"], "zsh", ["--firstmate", "--machine-key", "key-x", "--fm-home", "~/chief home"]
            )

        assert answer == self.REMOTE_NAME
        tokens = shlex.split(shlex.split(run.call_args[0][0][-1])[-1])
        assert tokens[tokens.index("resolve-chief-session") + 1 :] == [
            "--firstmate",
            "--machine-key",
            "key-x",
            "--fm-home",
            "~/chief home",
        ]

    def test_given_a_live_registered_chief_when_the_remote_side_resolves_then_it_prints_its_tmux_session(
        self, seeded_home
    ):
        registration = {"schema_version": 1, "native_agent_name": "hub-fw-chief-1", "tmux_target": self.REMOTE_NAME}
        cos.registration_path(seeded_home).write_text(json.dumps(registration))
        with patch("ai_cli.firstmate.tmux_has_session", return_value=True):
            code, out, err = run_cli(["ai", "internal", "resolve-chief-session", "--firstmate"])

        assert code == 0, err
        assert json.loads(out) == {"session_id": self.REMOTE_NAME}
        assert json.loads(cos.registration_path(seeded_home).read_text()) == registration

    def test_given_no_chief_running_when_the_remote_side_resolves_then_it_exits_one_and_writes_nothing(
        self, seeded_home
    ):
        with patch("ai_cli.session._tmux_session_names", return_value=[]):
            code, out, _err = run_cli(["ai", "internal", "resolve-chief-session"])

        assert code == 1
        assert out.strip() == ""
        assert not cos.registration_path(seeded_home).exists()


class TestExplicitChiefName:
    """`-N/--name NAME` with `-F` asks for the chief named NAME, on whichever machine it runs.

    The dispatching machine forwards the name to the remote `ai`, which attaches to the
    chief of that name, or refuses when a different chief is running, rather than
    attaching to whichever chief the machine has. Without a name the unnumbered request
    still means the machine's chief (TestAttach).
    """

    @pytest.mark.parametrize("name", ["ada", "firstmate-ada"])
    @pytest.mark.parametrize(
        ("holder", "also_current", "registered"),
        [("host-b", False, False), ("host-c", False, False), ("host-b", True, False), ("host-b", False, True)],
    )
    def test_given_a_stopped_firstmate_when_dispatched_across_hosts_then_only_the_holder_relaunches_it(
        self, name, holder, also_current, registered, seeded_home, chief_names, chief_project, monkeypatch
    ):
        import shlex
        import subprocess

        from ai_cli import config, launch_reporter, name_registry

        holder_alias = holder.replace("-", "")
        slot = name_registry.Slot(CHIEF_PROJECT, "hub", holder_alias, "firstmate", holder, "claude-code")
        title = name_registry.reserve_hand_chosen(
            chief_names.registry, "ada", slot, add=False, via="add-name", added_by="user", words=frozenset()
        ).title
        assert title == f"hub-{holder_alias}-firstmate-ada"
        expected = title
        if also_current:
            expected = f"hub-{holder_alias}-fm-ada"

            def import_current_spelling(snapshot):
                row = {
                    **snapshot.rows["ada"],
                    "label": "fm",
                    "title": expected,
                    "session_id": name_registry.new_session_id(),
                }
                return name_registry.Change({"names/fm-ada.json": name_registry.checked_row(row)}, "Import chief")

            chief_names.registry.transact(import_current_spelling)
        if holder == "host-b":
            for held_title in {title, expected}:
                (chief_project / ".worktrees" / held_title).mkdir(parents=True)
        if registered:
            _register(seeded_home, agent=title, target=f"c-r-{title}")
        before = chief_names.rows()
        dispatch_config = {
            "firstmate": {"session_name": "firstmate"},
            "remote": {"host": "host-b.example.com", "user": "user", "transport": "ssh"},
        }
        run_subprocess = subprocess.run
        launcher_profile = {"host_id": "host-a", "os_type": "macos", "host_id_source": "config"}
        remote_profile = {"host_id": "host-b", "os_type": "linux", "host_id_source": "config"}

        def on_host(argv, host="host-b"):
            previous_reporter = launch_reporter.activate(None)
            try:
                with (
                    patch("ai_cli.config.detect_machine_profile", return_value={**remote_profile, "host_id": host}),
                    patch("ai_cli.session_naming.resolve_host_alias", return_value=host.replace("-", "")),
                ):
                    return run_cli(argv, config=RENAMED)
            finally:
                launch_reporter.activate(previous_reporter)

        def remote_preflight(argv, **kwargs):
            if argv[0] != "ssh":
                return run_subprocess(argv, **kwargs)
            if argv[-1] == launch_remote._REMOTE_SHELL_PROBE_CMD:
                return subprocess.CompletedProcess(argv, 0, "/bin/sh\n", "")
            command = shlex.split(shlex.split(argv[-1])[-1].split("; ", 1)[1])
            if command[1] == "update":
                return subprocess.CompletedProcess(argv, 0, "", "")
            code, out, err = on_host(command)
            return subprocess.CompletedProcess(argv, code, out, err)

        with ExitStack() as stack:
            stack.enter_context(patch("shutil.which", side_effect=_which_finding("ssh")))
            stack.enter_context(patch("ai_cli.main.subprocess.run", side_effect=remote_preflight))
            stack.enter_context(patch("ai_cli.session_cli.services._ensure_wake_sidecar"))
            stack.enter_context(patch("ai_cli.direnv_setup.ensure_direnv"))
            stack.enter_context(patch("ai_cli.session_cli.services._ensure_dolt_server"))
            stack.enter_context(patch("ai_cli.session_cli.install._launch_install_origin"))
            stack.enter_context(patch("ai_cli.main._tunnel._ensure_nats_tunnel"))
            stack.enter_context(patch("ai_cli.session._tmux_session_names", return_value=[]))
            stack.enter_context(patch("ai_cli.config.detect_machine_profile", return_value=launcher_profile))
            stack.enter_context(
                patch("ai_cli.session_naming.host_id", side_effect=lambda: config.detect_machine_profile()["host_id"])
            )
            stack.enter_context(patch("ai_cli.session_naming.resolve_host_alias", return_value="hosta"))
            stack.enter_context(patch("ai_cli.session_naming.registered_repo_alias", return_value="hub"))
            transport = stack.enter_context(patch("ai_cli.transport.run_ssh_with_reconnect", return_value=0))
            code, _, err = run_cli(["ai", "c", name, "-p", "hub", "-R", "-F"], config=dispatch_config)
            if holder == "host-b":
                assert code == 0, err
                transport.assert_called_once()
                remote_shell = shlex.split(transport.call_args.args[0][-1])[-1]
                remote_command = shlex.split(remote_shell.split("; ai ", 1)[1])
                remote_argv = remote_command[: remote_command.index(")")]
                launch = _launch_patches(stack, live=False, real_names=True)
                code, _, err = on_host(["ai", *remote_argv])
                assert code == 0, err
                assert launch.call_args.kwargs["name"] == expected
                assert json.loads(cos.registration_path(seeded_home).read_text())["native_agent_name"] == expected
            else:
                assert code == 1, err
                assert f"remote session-name allocation failed (exit 2): ada is held by {title}@{holder}." in err
                transport.assert_not_called()
                assert not cos.registration_path(seeded_home).exists()
                hint = "ai c firstmate-ada -F"
                assert f"on {holder}, run `{hint}`" in err
                launch = _launch_patches(stack, live=False, real_names=True)
                code, _, err = on_host(shlex.split(hint), holder)
                assert code == 0, err
                assert launch.call_args.kwargs["name"] == title
        assert chief_names.rows() == before

    @pytest.mark.parametrize("name", ["ada", "chief-ada"])
    @pytest.mark.parametrize("held_here", [True, False])
    def test_given_a_stopped_named_chief_when_dispatched_then_only_its_holding_host_resumes_it(
        self, name, held_here, seeded_home, chief_names, chief_project, monkeypatch
    ):
        import shlex
        import subprocess

        from name_fleet import OTHER_HOST

        from ai_cli import name_registry, session_naming

        host = session_naming.host_id()
        holder = host if held_here else OTHER_HOST
        slot = name_registry.Slot(CHIEF_PROJECT, "hub", "box", "chief", holder, "claude-code")
        title = name_registry.reserve_hand_chosen(
            chief_names.registry, "ada", slot, add=False, via="add-name", added_by="user", words=frozenset()
        ).title
        (chief_project / ".worktrees" / title).mkdir(parents=True)
        before = chief_names.rows()
        dispatch_config = {
            **REMOTE_CONFIG,
            "firstmate": {"session_name": "chief-old", "retired_session_names": ["chief"]},
        }
        run_subprocess = subprocess.run

        def remote_preflight(argv, **kwargs):
            if argv[0] != "ssh":
                return run_subprocess(argv, **kwargs)
            if argv[-1] == launch_remote._REMOTE_SHELL_PROBE_CMD:
                return subprocess.CompletedProcess(argv, 0, "/bin/sh\n", "")
            command = shlex.split(shlex.split(argv[-1])[-1].split("; ", 1)[1])
            if command[1] == "update":
                return subprocess.CompletedProcess(argv, 0, "", "")
            code, out, err = run_cli(command, config=dispatch_config)
            return subprocess.CompletedProcess(argv, code, out, err)

        with ExitStack() as stack:
            stack.enter_context(patch("shutil.which", side_effect=_which_finding("ssh")))
            stack.enter_context(patch("ai_cli.main.subprocess.run", side_effect=remote_preflight))
            stack.enter_context(patch("ai_cli.session_cli.services._ensure_wake_sidecar"))
            stack.enter_context(patch("ai_cli.direnv_setup.ensure_direnv"))
            stack.enter_context(patch("ai_cli.session_cli.services._ensure_dolt_server"))
            stack.enter_context(patch("ai_cli.session_cli.install._launch_install_origin"))
            stack.enter_context(patch("ai_cli.main._tunnel._ensure_nats_tunnel"))
            stack.enter_context(patch("ai_cli.session._tmux_session_names", return_value=[]))
            stack.enter_context(patch("ai_cli.session_naming.resolve_host_alias", return_value="box"))
            stack.enter_context(patch("ai_cli.session_naming.registered_repo_alias", return_value="hub"))
            transport = stack.enter_context(patch("ai_cli.transport.run_ssh_with_reconnect", return_value=0))
            code, _, err = run_cli(["ai", "c", name, "-p", "hub", "-R", "-F"], config=dispatch_config)
            if held_here:
                assert code == 0, err
                transport.assert_called_once()
                remote_shell = shlex.split(transport.call_args.args[0][-1])[-1]
                remote_command = shlex.split(remote_shell.split("; ai ", 1)[1])
                remote_argv = remote_command[: remote_command.index(")")]
                launch = _launch_patches(stack, live=False, real_names=True)
                code, _, err = run_cli(["ai", *remote_argv])
                assert code == 0, err
                assert launch.call_args.kwargs["name"] == title
                assert json.loads(cos.registration_path(seeded_home).read_text())["native_agent_name"] == title
            else:
                assert code == 1, err
                assert f"ada is held by {title}@{holder}" in err
                transport.assert_not_called()
                assert not cos.registration_path(seeded_home).exists()
        assert chief_names.rows() == before

    def test_given_an_explicit_name_when_remote_chief_dispatched_then_the_name_reaches_the_remote_ai(
        self, monkeypatch, tmp_path
    ):
        import shlex

        from conftest import _run_cli_with_args

        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
        with (
            patch("ai_cli.main.sys.platform", "linux"),
            patch("ai_cli.firstmate.write_registration", side_effect=_explode),
            patch("ai_cli.session_launch.remote._request_remote_chief_session", return_value="") as asked,
            patch("shutil.which", side_effect=_which_finding("codex", "ssh")),
        ):
            runner = _run_cli_with_args(
                ["ai", "cx", "--name", "alice", "-R", "-m", "fw", "-F"], REMOTE_CONFIG, capture_ssh_runner=True
            )
        runner.assert_called_once()
        tokens = shlex.split(shlex.split(runner.call_args[0][0][-1])[-1])
        ai_end = tokens.index(")", tokens.index("--firstmate"))
        assert tokens[tokens.index("--firstmate") : ai_end] == ["--firstmate", "--name", "alice", "chief"]
        assert "allocate-session-name" not in tokens
        assert asked.call_args[0][2] == ["--firstmate", "--name", "alice"]

    @pytest.mark.parametrize("remote_side", [True, False])
    def test_given_a_different_running_chief_when_an_explicit_name_is_launched_then_it_refuses_without_attaching(
        self, remote_side, seeded_home, fw_alias
    ):
        registration = _register(seeded_home, target="c-r-hub-fw-chief-1")
        argv = [*REMOTE_SIDE, "--name", "alice", "chief"] if remote_side else ["c", "-F", "-N", "alice"]
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True, real_names=True)
            code, _out, err = run_cli(["ai", *argv])
            launch.attach.assert_not_called()
            launch.assert_not_called()
        assert code == (REMOTE_LAUNCH_REFUSED_EXIT if remote_side else 1)
        assert "already running" in err
        assert "hub-fw-chief-1" in err
        assert "chief-alice" in err
        assert json.loads(cos.registration_path(seeded_home).read_text()) == registration

    def test_given_the_named_chief_running_when_an_explicit_name_is_launched_then_it_attaches_to_it(
        self, seeded_home, fw_alias
    ):
        _register(seeded_home, agent="hub-fw-chief-alice", target="c-r-hub-fw-chief-alice")
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True, real_names=True)
            code, _out, err = run_cli(["ai", *REMOTE_SIDE, "--name", "alice", "chief"])
            launch.attach.assert_called_once_with("c-r-hub-fw-chief-alice")
        assert code == 0, err

    def test_given_a_named_chief_launched_then_stopped_when_launched_again_by_name_then_it_resumes_that_chief(
        self, seeded_home, tmp_path, monkeypatch
    ):
        """The relaunch reattaches the title the first launch reserved; it never reserves a second one."""
        from name_fleet import build_fleet

        from ai_cli import session_naming

        own_host_id = session_naming.host_id
        (tmp_path / "fleet").mkdir()
        fleet = build_fleet(tmp_path / "fleet", monkeypatch)
        monkeypatch.setattr(session_naming, "host_id", own_host_id)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "-F", "-N", "ada"])
            assert code == 0, err
            title = launch.call_args.kwargs["name"]
        assert title == "hub-tst-chief-ada"
        rows = fleet.rows()

        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_cli(["ai", "c", "-F", "-N", "ada"])
            assert code == 0, err
            launch.attach.assert_not_called()
            assert launch.call_args.kwargs["name"] == title
        assert "resuming it as chief-ada" in err
        assert fleet.rows() == rows
        assert json.loads(cos.registration_path(seeded_home).read_text())["native_agent_name"] == title

    @pytest.mark.parametrize(("name", "answers"), [("alice", False), ("bob", True)])
    def test_given_a_running_chief_when_the_remote_side_resolves_a_named_request_then_only_that_chief_answers(
        self, name, answers, seeded_home
    ):
        """The dispatcher titles its pane and keys its cleanup after the answer, so another chief is no answer."""
        _register(seeded_home, agent="hub-fw-chief-bob", target="c-r-hub-fw-chief-bob")
        with patch("ai_cli.firstmate.tmux_has_session", return_value=True):
            code, out, _err = run_cli(["ai", "internal", "resolve-chief-session", "--firstmate", "--name", name])

        assert code == (0 if answers else 1)
        if answers:
            assert json.loads(out) == {"session_id": "c-r-hub-fw-chief-bob"}
        else:
            assert out.strip() == ""


RENAMED = {"firstmate": {"session_name": "fm", "retired_session_names": ["firstmate"]}}


def run_renamed(argv):
    return run_cli(argv, config=RENAMED)


@pytest.fixture
def renamed_segment(monkeypatch):
    """The renamed settings for the calls ``run_cli`` does not patch."""
    monkeypatch.setattr("ai_cli.config.load_config", lambda *_args, **_kwargs: with_environment_config(RENAMED))


@pytest.mark.usefixtures("renamed_segment")
class TestRenamedChiefSegment:
    def test_given_a_retired_held_title_when_remote_resume_is_allocated_then_its_worktree_is_selected(
        self, chief_names, chief_project, fw_alias, monkeypatch
    ):
        from ai_cli import name_registry, session_naming

        monkeypatch.setattr(session_naming, "registered_repo_alias", lambda _path: "hub")
        slot = name_registry.Slot(CHIEF_PROJECT, "hub", "fw", "firstmate", session_naming.host_id(), "claude-code")
        title = name_registry.reserve_hand_chosen(
            chief_names.registry, "ada", slot, add=False, via="add-name", added_by="user", words=frozenset()
        ).title
        (chief_project / ".worktrees" / title).mkdir(parents=True)
        before = chief_names.rows()
        with patch("ai_cli.tmux_setup.config_opts_out", return_value=True):
            code, out, err = run_renamed(
                [
                    "ai",
                    "internal",
                    "allocate-session-name",
                    "c",
                    "hub",
                    "ada",
                    "--project",
                    CHIEF_PROJECT,
                    "--firstmate",
                    "--resume",
                ]
            )
        assert code == 0, err
        assert json.loads(out) == {"session_id": f"c-r-{title}", "ai_name": title}
        assert chief_names.rows() == before

    @pytest.mark.parametrize("engine", ["c", "g", "p", "cx"])
    @pytest.mark.parametrize("suffix", [[], ["review"]])
    @pytest.mark.parametrize("is_remote", [False, True], ids=["local", "remote"])
    @pytest.mark.usefixtures("chief_names")
    def test_given_a_renamed_segment_when_any_client_launches_the_chief_then_session_and_tmux_names_carry_it(
        self, seeded_home, monkeypatch, engine, suffix, is_remote
    ):
        from ai_cli import session_naming

        monkeypatch.setattr(session_naming, "resolve_host_alias", lambda: "box")
        real_launch = session_launch._do_session_launch
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            stack.enter_context(patch("ai_cli.session._resolve_is_remote", return_value=is_remote))
            stack.enter_context(patch("ai_cli.session.is_current_project_resolved", return_value=True))
            stack.enter_context(patch("ai_cli.tmux_setup.tmux_present", return_value=True))
            plan = stack.enter_context(patch("ai_cli.session_launch.launch._print_launch_plan"))
            real_which = shutil.which
            stack.enter_context(
                patch(
                    "shutil.which",
                    side_effect=lambda cmd, *a, **k: (
                        f"/usr/bin/{cmd}" if cmd in {"pi", "codex"} else real_which(cmd, *a, **k)
                    ),
                )
            )

            def dry_launch(**kwargs):
                kwargs["dry_run"] = True
                return real_launch(**kwargs)

            launch.side_effect = dry_launch
            code, _out, err = run_renamed(["ai", engine, "-F", *suffix])
            assert code == 0, err
        expected = "hub-box-fm-" + ("review-" if suffix else "") + "ada"
        assert plan.call_args.kwargs["ai_name"] == expected
        assert plan.call_args.kwargs["session_id"] == f"{engine}{'-r' if is_remote else ''}-{expected}"
        registration = json.loads(cos.registration_path(seeded_home).read_text())
        assert registration["native_agent_name"] == expected
        assert registration["tmux_target"] == plan.call_args.kwargs["session_id"]

    @pytest.mark.parametrize(
        "argv",
        [
            ["c", "firstmate"],
            ["c", "firstmate-ada"],
            ["c", "hub-fw-firstmate-ada"],
            ["c", "c-r-hub-fw-firstmate-ada"],
            ["c", "-F", "firstmate-review"],
            ["cx", "--firstmate", "hub-fw-firstmate-review"],
        ],
    )
    def test_given_the_retired_segment_when_a_new_session_is_named_with_it_then_the_launch_is_refused(
        self, argv, seeded_home, fw_alias
    ):
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_renamed(["ai", *argv])
            launch.assert_not_called()
        assert code == 1, err
        assert "retired" in err and "'fm'" in err
        assert "ai migrate-session" in err
        assert not cos.registration_path(seeded_home).exists()

    @pytest.mark.parametrize("argv", [["c", "fm"], ["c", "fm-ada"], ["c", "hub-fw-fm-ada"], ["c", "-F"]])
    def test_given_the_new_segment_when_named_then_it_is_the_chief_launch(self, argv, seeded_home, fw_alias):
        _register(seeded_home, agent="hub-fw-fm-ada", target="c-hub-fw-fm-ada")
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True, real_names=True)
            code, _out, err = run_renamed(["ai", *argv])
            launch.assert_not_called()
            launch.attach.assert_called_once_with("c-hub-fw-fm-ada")
        assert code == 0, err

    @pytest.mark.parametrize(
        "argv",
        [["c", "-F"], ["c", "fm"], ["c", "c-hub-fw-firstmate-ada"], ["c", "hub-fw-firstmate-ada"], ["g", "-F"]],
    )
    def test_given_a_live_chief_under_the_retired_segment_when_reached_then_it_attaches_until_migrated(
        self, argv, seeded_home, fw_alias
    ):
        registration = _register(seeded_home, agent="hub-fw-firstmate-ada", target="c-hub-fw-firstmate-ada")
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=True, real_names=True)
            code, _out, err = run_renamed(["ai", *argv])
            launch.assert_not_called()
            launch.attach.assert_called_once_with("c-hub-fw-firstmate-ada")
        assert code == 0, err
        assert json.loads(cos.registration_path(seeded_home).read_text()) == registration

    def test_given_an_unregistered_chief_running_under_the_retired_segment_when_launched_then_a_second_is_refused(
        self, seeded_home, fw_alias
    ):
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            stack.enter_context(
                patch("ai_cli.session._tmux_session_names", return_value=["c-hub-fw-firstmate-ada", "c-r-hub-fw-x-1"])
            )
            code, _out, err = run_renamed(["ai", "c", "-F", "-N", "bob"])
            launch.assert_not_called()
        assert code == 1, err
        assert "a firstmate is already running on this machine (agent 'hub-fw-firstmate-ada'" in err

    @pytest.mark.usefixtures("chief_names")
    def test_given_a_stopped_chief_under_the_retired_segment_when_relaunched_then_it_names_the_migration(
        self, seeded_home, fw_alias, chief_project
    ):
        registration = _register(seeded_home, agent="hub-fw-firstmate-ada", target="c-hub-fw-firstmate-ada")
        (chief_project / ".worktrees" / "hub-fw-firstmate-ada").mkdir(parents=True)
        with ExitStack() as stack:
            launch = _launch_patches(stack, live=False, real_names=True)
            code, _out, err = run_renamed(["ai", "c", "-F"])
            launch.assert_not_called()
        assert code == 1, err
        assert f"ai migrate-session hub-fw-firstmate-ada hub-fw-fm-ada -r {chief_project}" in err
        assert json.loads(cos.registration_path(seeded_home).read_text()) == registration
        assert not (chief_project / ".worktrees" / "hub-fw-fm-ada").exists()
