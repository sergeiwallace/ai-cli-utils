"""tmux bootstrap: detect, install unattended, else hand back a bare-mode verdict.

The contract these tests defend is that *nothing here may take a launch down*.
tmux buys detach/reattach and a session that survives a dropped SSH connection;
losing it is a degradation, and before tmux became optional that degradation was
an exit 1 on every non-Windows host without tmux.
"""

import subprocess
import sys
from unittest.mock import MagicMock, patch

from ai_cli import tmux_setup
from ai_cli.native_deps import InstallResult


def _completed(returncode=0, stdout="tmux 3.6\n", stderr=""):
    return subprocess.CompletedProcess(args=["tmux", "-V"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_given_tmux_on_path_or_not_when_probed_then_present_and_runs_are_separate_answers():
    """On PATH and actually running are different questions.

    A hand-placed or half-installed tmux resolves and then dies on a missing
    shared library — measured on a SageMaker space, where `tmux` was on PATH and
    `tmux -V` exited 127 for want of libutempter.so.0, and `ai doctor` reported
    `OK tmux` throughout while no session could start. A probe that raises reports
    unusable, not an error, and an absent tmux is never spawned at all.

    Each row: the PATH lookup, the `tmux -V` result or exception, present, runs, probe spawned.
    """
    rows = [
        (None, _completed(), False, False, False),
        ("/usr/bin/tmux", _completed(), True, True, True),
        (
            "/home/u/.local/bin/tmux",
            _completed(returncode=127, stdout="", stderr="libutempter.so.0"),
            True,
            False,
            True,
        ),
        ("/usr/bin/tmux", OSError("bad exec"), True, False, True),
        ("/usr/bin/tmux", subprocess.TimeoutExpired(cmd="tmux", timeout=10), True, False, True),
    ]
    wrong = []
    for which, probe, present, runs, spawned in rows:
        answer = {"side_effect": probe} if isinstance(probe, Exception) else {"return_value": probe}
        with patch("shutil.which", return_value=which), patch("subprocess.run", **answer) as run:
            got = (tmux_setup.tmux_present(), tmux_setup.tmux_runs())
        probed = [c.args[0] for c in run.call_args_list]
        if got != (present, runs) or probed != ([["tmux", "-V"]] if spawned else []):
            wrong.append((which, probe, got, probed))
    assert wrong == []


class TestInstallCandidates:
    def test_given_windows_when_tmux_is_installed_then_no_unattended_candidate_runs(self):
        """psmux and a WSL/MSYS2/Cygwin tmux are installed by hand; nothing installs one unattended.

        An empty candidate list is the honest answer, and it is what makes the
        launcher fall through to bare mode on Windows without noise.
        """
        assert "win32" not in tmux_setup._INSTALLERS
        with patch.object(sys, "platform", "win32"):
            result = tmux_setup.install_tmux()
        assert result.installed is False
        assert "no unattended installer" in result.detail

    def test_rootless_managers_are_tried_before_the_ones_needing_root(self):
        """An unprivileged host is the common case for the machines that need this.

        conda/micromamba/brew can install for a normal user; apt-get and friends
        cannot, and native_deps.needs_root skips them rather than hanging on a
        password prompt. Ordering them the other way round would make the whole
        attempt a no-op on exactly those hosts.
        """
        linux = [probe for probe, _ in tmux_setup._INSTALLERS["linux"]]
        root_managers = ("apt-get", "dnf", "pacman", "zypper")
        rootless = [i for i, probe in enumerate(linux) if probe not in root_managers]
        needs_root = [i for i, probe in enumerate(linux) if probe in root_managers]
        assert rootless and needs_root, linux
        assert max(rootless) < min(needs_root), linux

    def test_every_candidate_argv_is_non_interactive(self):
        """An installer that can stop and ask a question would hang a launch."""
        non_interactive = ("-y", "--noconfirm", "--non-interactive")
        for platform, candidates in tmux_setup._INSTALLERS.items():
            for probe, argv in candidates:
                if probe == "brew":  # brew install is non-interactive by default
                    continue
                assert any(flag in argv for flag in non_interactive), (platform, argv)

    def test_given_a_manager_that_cannot_spawn_or_lands_no_binary_when_installing_then_it_is_a_failure_not_an_error(
        self,
    ):
        """Mid-launch, a raising bootstrap helper IS the outage it exists to avoid, and
        some managers exit 0 having only staged a pending install."""
        rows = [
            ({"side_effect": OSError("exec format error")}, "OSError"),
            ({"return_value": MagicMock(returncode=0, stdout="", stderr="")}, ""),
        ]
        wrong = []
        for answer, fragment in rows:
            with (
                patch.object(sys, "platform", "linux"),
                patch("shutil.which", side_effect=lambda tool: "/usr/bin/conda" if tool == "conda" else None),
                patch("subprocess.run", **answer),
            ):
                result = tmux_setup.install_tmux()
            if result.installed is not False or fragment not in result.detail:
                wrong.append((answer, result))
        assert wrong == []


def test_given_tmux_states_and_install_outcomes_when_ensured_then_the_verdict_and_notice_follow_them(capsys):
    """Each row: tmux present, the install result (None: no install attempted), the
    ensure_tmux kwargs, the verdict, and the stderr fragments (None: silent)."""
    rows = [
        (True, None, {}, True, None),
        (False, InstallResult(True, tool="micromamba"), {}, True, ["[launch] tmux: installed via micromamba"]),
        (
            False,
            InstallResult(False, detail="conda exit 1"),
            {},
            False,
            ["launching in bare mode instead", "conda exit 1"],
        ),
        (False, InstallResult(False, detail="nope"), {"quiet": True}, False, None),
        (False, None, {"auto_install": False, "quiet": True}, False, None),
    ]
    wrong = []
    for present, install_result, kwargs, installed, fragments in rows:
        with (
            patch("ai_cli.tmux_setup.tmux_present", return_value=present),
            patch("ai_cli.tmux_setup.install_tmux", return_value=install_result) as install,
        ):
            result = tmux_setup.ensure_tmux(**kwargs)
        err = capsys.readouterr().err
        notice_ok = err == "" if fragments is None else all(f in err for f in fragments)
        if result.installed is not installed or install.called is (install_result is None) or not notice_ok:
            wrong.append((present, install_result, kwargs, result, err))
    assert wrong == []


def test_given_session_configs_when_checking_use_tmux_then_only_an_explicit_false_opts_out():
    """`[session] use_tmux` is the per-machine setting, and it wins outright."""
    rows = [
        ({}, False),
        (None, False),
        ({"session": {}}, False),
        ({"session": {"use_tmux": False}}, True),
        ({"session": {"use_tmux": True}}, False),
    ]
    assert [(cfg, tmux_setup.config_opts_out(cfg)) for cfg, _ in rows] == rows


def test_given_platforms_and_install_failures_when_building_remediation_then_it_names_the_fix_and_the_cost():
    """An operator who does not know what tmux was doing cannot judge the loss, so the
    text says what bare mode costs; Windows is told about WSL, not a nonexistent native install."""
    rows = [
        (
            "linux",
            InstallResult(False, detail="apt-get needs root"),
            ["apt install tmux", "conda install -c conda-forge tmux", "use_tmux = false", "apt-get needs root"],
        ),
        ("linux", None, ["ai attach", "dropped SSH connection"]),
        ("win32", None, ["wsl --install"]),
    ]
    wrong = []
    for platform, failure, fragments in rows:
        with patch.object(sys, "platform", platform):
            text = tmux_setup.remediation(failure) if failure else tmux_setup.remediation()
        missing = [f for f in fragments if f not in text]
        if missing:
            wrong.append((platform, missing))
    assert wrong == []
