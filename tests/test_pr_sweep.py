"""The org PR sweep ages, routes and announces open PRs; gh, fleet-liveness and git-inbox are substituted."""

import json
from datetime import UTC, datetime, timedelta

from ai_cli import pr_sweep
from ai_cli.pr_sweep import OpenPullRequest

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


def _pr(repo, number, hours, draft=False):
    return OpenPullRequest(
        repo, number, f"title {number}", f"https://x/{repo}/{number}", NOW - timedelta(hours=hours), draft
    )


def test_given_open_prs_when_swept_then_only_those_past_the_threshold_remain_oldest_first():
    rows = pr_sweep.sweep([_pr("a", 1, 30), _pr("a", 2, 3), _pr("b", 3, 50)], now=NOW, route=lambda repo: f"{repo}-s@h")

    assert [row.pull_request.key for row in rows] == ["b#3", "a#1"]
    assert [row.owner for row in rows] == ["b-s@h", "a-s@h"]
    assert [row.age_hours for row in rows] == [50, 30]


def test_given_one_repo_with_many_prs_when_swept_then_the_route_is_asked_once():
    asked = []
    pr_sweep.sweep([_pr("a", 1, 30), _pr("a", 2, 40)], now=NOW, route=lambda repo: asked.append(repo))

    assert asked == ["a"]


def test_given_owned_and_unowned_prs_when_notified_then_owners_get_theirs_and_the_alert_target_gets_the_rest(tmp_path):
    sent = []
    rows = pr_sweep.sweep(
        [_pr("a", 1, 30), _pr("a", 2, 31), _pr("nova", 3, 40)],
        now=NOW,
        route=lambda repo: None if repo == "nova" else "a-owner@host-1",
    )

    counts = pr_sweep.notify(
        rows, alert_target="lead@host-1", state_path=tmp_path / "state.json", now=NOW, send=lambda *a: sent.append(a)
    )

    assert counts == (2, 1)
    assert {target for target, _, _ in sent} == {"a-owner@host-1", "lead@host-1"}
    (alert,) = [body for target, _, body in sent if target == "lead@host-1"]
    assert "https://x/nova/3" in alert and "https://x/a/1" not in alert


def test_given_a_pr_announced_recently_when_notified_again_then_it_is_skipped_until_the_interval_passes(tmp_path):
    sent = []
    rows = pr_sweep.sweep([_pr("a", 1, 30)], now=NOW, route=lambda repo: "o@h")
    state = tmp_path / "state.json"

    pr_sweep.notify(rows, alert_target="hal@h", state_path=state, now=NOW, send=lambda *a: sent.append(a))
    pr_sweep.notify(
        rows, alert_target="hal@h", state_path=state, now=NOW + timedelta(hours=2), send=lambda *a: sent.append(a)
    )
    assert len(sent) == 1

    pr_sweep.notify(
        rows, alert_target="hal@h", state_path=state, now=NOW + timedelta(hours=25), send=lambda *a: sent.append(a)
    )
    assert len(sent) == 2


def test_given_a_pr_that_closed_when_notified_then_its_state_entry_is_dropped(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"gone#9": NOW.isoformat()}))
    rows = pr_sweep.sweep([_pr("a", 1, 30)], now=NOW, route=lambda repo: "o@h")

    pr_sweep.notify(rows, alert_target="hal@h", state_path=state, now=NOW, send=lambda *a: None)

    assert set(json.loads(state.read_text())) == {"a#1"}


def test_given_an_unowned_pr_when_the_sweep_runs_then_it_exits_nonzero_and_prints_it(monkeypatch, capsys):
    monkeypatch.setattr(pr_sweep, "list_open_pull_requests", lambda owner: [_pr("nova", 3, 40)])
    monkeypatch.setattr(pr_sweep, "route_repo", lambda repo: None)

    code = pr_sweep.run_sweep(owner="o", min_age_hours=24, alert_target="hal@h", send_notices=False, now=NOW)

    assert code == pr_sweep.EXIT_UNOWNED
    assert "NO OWNER" in capsys.readouterr().out


def test_given_gh_output_when_listing_then_each_pr_is_parsed(monkeypatch):
    payload = [
        {
            "repository": {"name": "example-repo"},
            "number": 7,
            "title": "t",
            "createdAt": "2026-12-14T10:00:00Z",
            "url": "https://x/7",
            "isDraft": True,
        }
    ]

    class Done:
        returncode = 0
        stdout = json.dumps(payload)
        stderr = ""

    monkeypatch.setattr(pr_sweep.subprocess, "run", lambda *a, **k: Done())

    (item,) = pr_sweep.list_open_pull_requests("o")

    assert (item.repo, item.number, item.is_draft) == ("example-repo", 7, True)
    assert item.created_at == datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


def test_given_the_pr_sweep_command_when_run_with_no_notify_then_it_prints_and_sends_nothing(monkeypatch):
    from click.testing import CliRunner

    from ai_cli.main import cmd_pr_sweep

    calls = []
    monkeypatch.setattr(pr_sweep, "list_open_pull_requests", lambda owner: [_pr("a", 1, 30)])
    monkeypatch.setattr(pr_sweep, "route_repo", lambda repo: "o@h")
    monkeypatch.setattr(pr_sweep, "_send", lambda *args: calls.append(args))

    result = CliRunner().invoke(cmd_pr_sweep, ["--no-notify", "--owner", "org"])

    assert result.exit_code == 0
    assert "o@h" in result.output and "https://x/a/1" in result.output
    assert calls == []


def test_given_no_alert_target_when_unowned_prs_are_found_then_nothing_is_sent_for_them(tmp_path):
    sent = []
    rows = pr_sweep.sweep([_pr("nova", 3, 40)], now=NOW, route=lambda repo: None)

    counts = pr_sweep.notify(
        rows, alert_target=None, state_path=tmp_path / "state.json", now=NOW, send=lambda *a: sent.append(a)
    )

    assert counts == (0, 1)
    assert sent == []
