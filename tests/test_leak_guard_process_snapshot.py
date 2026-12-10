"""The session-finish leak guards survive a process that exits while its command line is read."""

from __future__ import annotations

import pytest

from tests import conftest as suite_conftest

_MID_READ_EXIT = "<built-in function proc_cmdline> returned a result with an exception set"


class _ExitedMidRead:
    pid = 4242

    def as_dict(self, attrs=None, ad_value=None):
        raise SystemError(_MID_READ_EXIT)


class _Unrelated:
    pid = 4343

    def as_dict(self, attrs=None, ad_value=None):
        values = {"pid": self.pid, "cmdline": ["sleep", "30"], "status": "sleeping", "create_time": 1.0}
        return {name: values[name] for name in attrs or values}

    def environ(self):
        return {}

    def create_time(self):
        return 1.0

    def cwd(self):
        return "/"

    def ppid(self):
        return 1


def _psutil_process_iter(attrs=None, ad_value=None):
    for proc in (_ExitedMidRead(), _Unrelated()):
        if attrs is not None:
            proc.info = proc.as_dict(attrs=attrs, ad_value=ad_value)
        yield proc


@pytest.mark.parametrize(
    "guard",
    [suite_conftest.find_surviving_pytest_processes, suite_conftest.find_surviving_pytest_circusd],
    ids=["pytest-processes", "circusd"],
)
def test_given_a_process_exits_mid_cmdline_read_when_a_leak_guard_scans_then_it_skips_that_process(
    guard, monkeypatch, tmp_path
):
    monkeypatch.setattr(suite_conftest.psutil, "process_iter", _psutil_process_iter)

    assert guard((str(tmp_path),), run_id="aipt-test-run") == []


class _EnvironmentUnreadable(_Unrelated):
    pid = 4444

    def environ(self):
        raise SystemError("<built-in function proc_environ> returned a result with an exception set")


def _psutil_process_iter_unreadable_environment(attrs=None, ad_value=None):
    for proc in (_EnvironmentUnreadable(), _Unrelated()):
        if attrs is not None:
            proc.info = proc.as_dict(attrs=attrs, ad_value=ad_value)
        yield proc


@pytest.mark.parametrize(
    "guard",
    [suite_conftest.find_surviving_pytest_processes, suite_conftest.find_surviving_pytest_circusd],
    ids=["pytest-processes", "circusd"],
)
def test_given_a_process_whose_environment_read_fails_when_a_leak_guard_scans_then_it_skips_that_process(
    guard, monkeypatch, tmp_path
):
    """macOS psutil raises SystemError, not AccessDenied, when sysctl(KERN_PROCARGS2) is refused mid-read."""
    monkeypatch.setattr(suite_conftest.psutil, "process_iter", _psutil_process_iter_unreadable_environment)

    assert guard((str(tmp_path),), run_id="aipt-test-run") == []
