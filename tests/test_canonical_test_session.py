"""Canonical test sessions retain their marker in every session artifact."""

import pytest
from name_fleet import FLOW_BACKEND, NAMES, STEM, build_fleet
from test_session_name_launch import launch as launch
from test_session_name_launch import named

from ai_cli import session_naming
from ai_cli.session_launch.identity import _NamingRequest

pytestmark = [pytest.mark.usefixtures("registry_backend"), FLOW_BACKEND]


def test_given_marked_session_when_validated_then_identity_is_canonical():
    result = session_naming.validate_session_name("myrepo-tst-test-1", repo_alias="myrepo", host_alias="tst")
    assert result.canonical
    assert result.title == "myrepo-tst-test-1"


def test_given_marked_request_when_validated_then_it_is_accepted():
    session_naming.validate_launch_input("myrepo-tst-test-1", repo_alias="myrepo", host_alias="tst")


def test_given_test_marker_when_full_title_exceeds_limit_then_it_is_refused():
    prefix = "myrepo-tst-test-"
    name = "a" * (session_naming.MAX_SESSION_LENGTH - len(prefix))
    session_naming.validate_session_name(prefix + name, repo_alias="myrepo", host_alias="tst", names={name})
    with pytest.raises(session_naming.NamingConventionError):
        session_naming.validate_session_name(
            prefix + name + "a", repo_alias="myrepo", host_alias="tst", names={name + "a"}
        )


def test_given_test_label_when_a_named_session_is_allocated_then_marker_is_preserved(
    tmp_path, monkeypatch, launch, capsys
):
    fleet = build_fleet(tmp_path, monkeypatch)
    title = named(launch, "test", naming=_NamingRequest(custom=NAMES[4]))
    assert title == f"{STEM}-test-{NAMES[4]}"
    assert fleet.rows()[NAMES[4]]["title"] == title
    assert "automated test launch lacks" not in capsys.readouterr().err


def test_given_automated_unmarked_launch_when_allocated_then_warning_is_emitted(tmp_path, monkeypatch, launch, capsys):
    build_fleet(tmp_path, monkeypatch)
    monkeypatch.setenv("CI", "true")
    named(launch, "review", naming=_NamingRequest(custom=NAMES[4]))
    assert "automated test" in capsys.readouterr().err


@pytest.mark.parametrize("title", ["myrepo-tst-review-test-1", "myrepo-tst-probe-1"])
def test_given_misplaced_marker_when_validated_then_it_is_refused(title):
    with pytest.raises(session_naming.NamingConventionError, match="noncanonical"):
        session_naming.validate_launch_input(title, repo_alias="myrepo", host_alias="tst")
