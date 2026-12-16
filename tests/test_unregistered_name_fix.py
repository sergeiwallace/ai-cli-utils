"""A name no registry row owns is refused with the exact commands that settle it."""

import pytest

from ai_cli import name_registry, session_title

ADOPT_ENGINE = {"claude-code": "claude", "codex": "cx", "agy": "agy", "pi": "pi"}


@pytest.mark.parametrize("short", sorted(session_title.CLIENTS))
def test_given_a_name_with_no_row_when_a_client_resumes_it_then_the_refusal_prints_both_fixes(short):
    client = session_title.CLIENTS[short]
    snapshot = name_registry.Snapshot(tip=None, rows={})

    with pytest.raises(name_registry.HandChosenRefusedError) as refusal:
        name_registry.check_reserved_client(snapshot, "alpha", client, "box-one", "myrepo")

    message = str(refusal.value)
    assert "cannot establish ownership of alpha" in message
    assert f"ai adopt-session SELECTOR -e {ADOPT_ENGINE[client]} -r REPO_ROOT -m alpha" in message
    assert f"ai {short} -p myrepo" in message
