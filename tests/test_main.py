"""Drive the worker as a subprocess over stdio, like the host will."""

import os
import sys
import json
import queue
import threading
import subprocess

import httpx
import pytest

from aoe_github_plugin import main
from aoe_github_plugin.auth import TokenEnvironment
from aoe_github_plugin.client import GitHubClient


def _run(*lines):
    """Run the worker and return (responses, pushes).

    responses are replies to the requests we sent (``result``/``error``);
    pushes are the worker-initiated ``ui.state.set`` requests. cwd is a
    non-repo dir so the startup push fail-softs without a network call, and the
    poll thread is disabled so output is deterministic.
    """
    proc = subprocess.run(
        [sys.executable, "-m", "aoe_github_plugin.main"],
        input="".join(line + "\n" for line in lines),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
        cwd="/",
        env={**os.environ, "AOE_GITHUB_UI_REFRESH_SECS": "0"},
    )
    msgs = [json.loads(out) for out in proc.stdout.splitlines() if out.strip()]
    responses = [m for m in msgs if "result" in m or "error" in m]
    pushes = [m for m in msgs if m.get("method") == "ui.state.set"]
    return responses, pushes


def test_unknown_method_returns_method_not_found():
    responses, _ = _run(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "github.nope"}))
    assert len(responses) == 1
    assert responses[0]["error"]["code"] == -32601


def test_notification_produces_no_response():
    responses, _ = _run(json.dumps({"jsonrpc": "2.0", "method": "github.status"}))
    assert responses == []


def test_status_is_failsoft_outside_a_repo():
    # path "/" is not a git checkout; status must always return a structured
    # result, never an error (issue #1667 fail-soft requirement).
    responses, _ = _run(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "github.status",
                "params": {"args": {"path": "/"}},
            }
        )
    )
    assert len(responses) == 1
    result = responses[0]["result"]
    assert isinstance(result, dict)
    assert isinstance(result["summary"], str)
    assert result["pulls"] == []


def test_open_outside_a_repo_returns_error():
    # "/" has no github.com remote; github.open surfaces a typed error.
    responses, _ = _run(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "github.open",
                "params": {"args": {"path": "/"}},
            }
        )
    )
    assert len(responses) == 1
    assert responses[0]["error"]["code"] == -32000


def test_startup_without_a_host_pushes_nothing():
    # No input: sessions.list gets no reply (EOF), so there are no sessions and
    # thus no per-session badges/panes to push. The UI is push-only per session;
    # there is no global slot.
    _, pushes = _run()
    assert pushes == []


# --- rate-limit notification on forced refresh (issue #20) ---


def _runtime_with_snapshot(monkeypatch, snapshot):
    """A Runtime whose build_snapshot returns ``snapshot`` (when forced) and a
    capture sink for the messages it sends."""
    sent = []
    rt = main.Runtime(send=sent.append)
    rt.call_host = lambda _method, params, **_kw: {"value": None if params.get("key") == "owner_accounts" else True}

    def fake_build_snapshot(sessions, force=False, **_kwargs):
        out = {"sessions": [], "version": 2, "auth": {"github.com": {"present": True}}}
        if force and snapshot.get("rate_limit_notice") is not None:
            out["rate_limit_notice"] = snapshot["rate_limit_notice"]
        return out

    monkeypatch.setattr(main.refresh, "build_snapshot", fake_build_snapshot)
    return rt, sent


def _notifies(sent):
    return [m for m in sent if m.get("method") == "ui.notify"]


def test_forced_refresh_emits_one_notify_with_countdown(monkeypatch):
    rt, sent = _runtime_with_snapshot(monkeypatch, {"rate_limit_notice": {"seconds": 1800, "reset_known": True}})
    rt.run_refresh(sessions=[], force=True)
    notifies = _notifies(sent)
    assert len(notifies) == 1
    params = notifies[0]["params"]
    assert params["tone"] == "warning"
    assert params["title"] == "GitHub rate limited"
    assert "Resets in" in params["body"]


def test_forced_refresh_unknown_reset_is_generic(monkeypatch):
    rt, sent = _runtime_with_snapshot(monkeypatch, {"rate_limit_notice": {"seconds": 60, "reset_known": False}})
    rt.run_refresh(sessions=[], force=True)
    notifies = _notifies(sent)
    assert len(notifies) == 1
    assert "Resets in" not in notifies[0]["params"]["body"]


def test_background_refresh_emits_no_notify(monkeypatch):
    rt, sent = _runtime_with_snapshot(monkeypatch, {"rate_limit_notice": {"seconds": 1800, "reset_known": True}})
    rt.run_refresh(sessions=[], force=False)
    assert _notifies(sent) == []


def test_resolve_chip_flags_defaults_all_on():
    # No host answer (None) -> every category stays on, so nothing is hidden by
    # accident when the setting is unset or the host does not reply.
    rt = main.Runtime(send=lambda _m: None)
    rt.call_host = lambda *_a, **_kw: None
    assert rt.resolve_chip_flags() == frozenset({"review", "ci", "comments"})


def test_resolve_chip_flags_respects_disabled_setting():
    rt = main.Runtime(send=lambda _m: None)
    off = {"show_ci_status"}
    rt.call_host = lambda _method, params, **_kw: {"value": params["key"] not in off}
    assert rt.resolve_chip_flags() == frozenset({"review", "comments"})


def test_resolve_include_snoozed_defaults_off():
    # Polling a parked row spends GitHub quota, so snoozed sessions are skipped
    # unless the user opts in; an unset/unsupported setting keeps the default.
    rt = main.Runtime(send=lambda _m: None)
    rt.call_host = lambda *_a, **_kw: None
    assert rt.resolve_include_snoozed() is False


def test_resolve_include_snoozed_respects_the_setting():
    rt = main.Runtime(send=lambda _m: None)
    rt.call_host = lambda _method, params, **_kw: {"value": params["key"] == main.INCLUDE_SNOOZED_SETTING_KEY}
    assert rt.resolve_include_snoozed() is True


def test_resolve_dense_glyphs_defaults_off():
    # The dense row is opt-in: an unset or unsupported setting keeps main's payload
    # (icons plus tooltips, no marks, status words shown).
    rt = main.Runtime(send=lambda _m: None)
    rt.call_host = lambda *_a, **_kw: None
    assert rt.resolve_dense_glyphs() is False


def test_dense_glyphs_setting_reaches_the_ui_mapper(monkeypatch):
    seen = []

    def spy_snapshot_params(_snapshot, **kwargs):
        seen.append(kwargs["dense_glyphs"])
        return []

    monkeypatch.setattr(main.uistate, "snapshot_ui_state_params", spy_snapshot_params)
    rt = main.Runtime(send=lambda _m: None)
    rt._push_snapshot({"sessions": []})
    rt._dense_glyphs = True
    rt._push_snapshot({"sessions": []})
    assert seen == [False, True]


def test_required_checks_setting_reaches_refresh(monkeypatch):
    seen = []

    def spy_build_snapshot(sessions, **kwargs):
        seen.append(kwargs["settings"].required_checks_only)
        return {"sessions": [], "version": 2, "auth": {"github.com": {"present": True}}}

    monkeypatch.setattr(main.refresh, "build_snapshot", spy_build_snapshot)
    rt = main.Runtime(send=lambda _m: None)
    rt._required_checks_only = True
    rt.call_host = lambda _method, params, **_kw: {"value": None if params.get("key") == "owner_accounts" else True}
    rt.run_refresh(sessions=[])
    assert seen == [True]


def test_ignore_bot_approval_recommendations_setting_reaches_refresh(monkeypatch):
    seen = []

    def spy_build_snapshot(sessions, **kwargs):
        seen.append(kwargs["settings"].ignore_bot_approval_recommendations)
        return {"sessions": [], "version": 2, "auth": {"github.com": {"present": True}}}

    monkeypatch.setattr(main.refresh, "build_snapshot", spy_build_snapshot)
    rt = main.Runtime(send=lambda _m: None)
    # Opt-in: enabling the setting (config returns True) must reach SnapshotSettings.
    rt.call_host = lambda _method, params, **_kw: {"value": None if params.get("key") == "owner_accounts" else True}
    rt.run_refresh(sessions=[])
    assert seen == [True]


# --- archived/trashed sessions are skipped, snoozed only on request (#41) ---


def _list_sessions_with(reply, *, include_snoozed=False):
    """list_sessions over a stubbed host reply and ``config.get`` answer."""
    rt = main.Runtime(send=lambda _m: None)

    def fake_call_host(method, params, **_kw):
        if method == main.CONFIG_GET:
            return {"value": include_snoozed}
        return reply

    rt.call_host = fake_call_host
    return rt.list_sessions()


def _flagged_sessions_reply():
    return {
        "sessions": [
            {"id": "active", "project_path": "/a"},
            {"id": "arch", "project_path": "/b", "archived": True, "snoozed": False},
            {"id": "snoozed", "project_path": "/c", "archived": False, "snoozed": True},
        ]
    }


def test_list_sessions_drops_archived_and_snoozed_by_default():
    # Archived and snoozed are inactive by default; only active sessions survive so
    # the network refresh never spends GitHub quota on them.
    assert [s["id"] for s in _list_sessions_with(_flagged_sessions_reply())] == ["active"]


def test_list_sessions_keeps_snoozed_when_opted_in():
    # A snoozed row is still on screen (sunk, not hidden) and the host keeps serving
    # its badge/column, so opting in must keep it in the refresh set. Archived stays
    # dropped either way.
    assert [s["id"] for s in _list_sessions_with(_flagged_sessions_reply(), include_snoozed=True)] == [
        "active",
        "snoozed",
    ]


def test_list_sessions_keeps_sessions_when_flags_absent():
    # A host that predates the flags (#2504) omits them; every session is polled
    # as before, no accidental pruning.
    reply = {"sessions": [{"id": "s1", "project_path": "/a"}, {"id": "s2", "project_path": "/b"}]}
    assert [s["id"] for s in _list_sessions_with(reply)] == ["s1", "s2"]


def test_include_snoozed_is_re_resolved_on_every_list_sessions():
    # The host writes settings without restarting the worker, so the opt-in must
    # be re-read per call; a value pinned at startup would never flip.
    flipped = {"on": False}

    def fake_call_host(method, params, **_kw):
        if method == main.CONFIG_GET:
            return {"value": flipped["on"]}
        return _flagged_sessions_reply()

    rt = main.Runtime(send=lambda _m: None)
    rt.call_host = fake_call_host
    assert [s["id"] for s in rt.list_sessions()] == ["active"]
    flipped["on"] = True
    assert [s["id"] for s in rt.list_sessions()] == ["active", "snoozed"]


def test_failed_config_get_keeps_snoozed_sessions_when_opted_in():
    # A transient host failure must not read as "the user turned the opt-in off":
    # dropping the snoozed ids changes the session topology, so reconciliation would
    # run a full refresh and prune the parked rows' slots only to repaint them next
    # tick. The last value wins, and the host is still asked to keep them.
    replies = {"value": True}
    excluded: list = []

    def fake_call_host(method, params, **_kw):
        if method == main.CONFIG_GET:
            return replies
        excluded.append(set(params["exclude"]))
        return _flagged_sessions_reply()

    rt = main.Runtime(send=lambda _m: None)
    rt.call_host = fake_call_host
    assert [s["id"] for s in rt.list_sessions()] == ["active", "snoozed"]
    replies.clear()  # failed/malformed config.get from here on
    assert [s["id"] for s in rt.list_sessions()] == ["active", "snoozed"]
    assert "snoozed" not in excluded[-1]


def test_list_sessions_passes_its_timeout_to_the_setting_read():
    # The reconciliation list's 0.5s deadline must cover the per-call config.get too, or a
    # wedged host stalls the tick for the 10s default and then for the list call.
    timeouts = []

    def fake_call_host(method, params, timeout=None):
        if method == main.CONFIG_GET:
            timeouts.append(timeout)
            return {"value": True}
        return {"sessions": [{"id": "s1", "project_path": "/a"}]}

    rt = main.Runtime(send=lambda _m: None)
    rt.call_host = fake_call_host
    rt.list_sessions(main.SESSION_LIST_TIMEOUT)
    assert timeouts == [main.SESSION_LIST_TIMEOUT]


def _requested_exclude(include_snoozed):
    """The `exclude` list the worker sends the host for one list_sessions call."""
    captured = {}

    def fake_call_host(method, params, timeout=None):
        if method == main.CONFIG_GET:
            return {"value": include_snoozed}
        captured["method"] = method
        captured["params"] = params
        return {"sessions": [{"id": "s1", "project_path": "/a"}]}

    rt = main.Runtime(send=lambda _m: None)
    rt.call_host = fake_call_host
    rt.list_sessions()
    assert captured["method"] == main.SESSIONS_LIST
    return set(captured["params"]["exclude"])


def test_list_sessions_requests_server_side_exclude():
    # The worker asks the host to drop archived/snoozed/trashed server-side, so a
    # workspace with hundreds of trashed sessions never enumerates them and cannot
    # exhaust the host's per-plugin UI-state quota.
    assert _requested_exclude(include_snoozed=False) == {"archived", "snoozed", "trashed"}


def test_list_sessions_drops_only_archived_server_side_when_opted_in():
    # With snoozed sessions kept, the host must not filter them out before the
    # worker sees them; archived/trashed stay excluded.
    assert _requested_exclude(include_snoozed=True) == {"archived", "trashed"}


def test_snoozed_session_keeps_its_row_badge_and_row_column_when_opted_in(monkeypatch):
    # The host stores and serves row state for a snoozed session, so an opted-in
    # refresh must still push both row slots for it instead of blanking a parked
    # row's PR state. The opt-in arrives through config.get, the way the host
    # writes it, and the snoozed session must actually reach build_snapshot
    # (otherwise the slot assertion below would pass with the feature off).
    sent: list = []
    seen: list = []
    rt = main.Runtime(send=sent.append)

    def fake_call_host(method, params, **_kw):
        if method == main.CONFIG_GET:
            return {"value": None if params.get("key") == "owner_accounts" else True}
        return {"sessions": [{"id": "s1", "project_path": "/a", "archived": False, "snoozed": True}]}

    rt.call_host = fake_call_host

    def spy_build_snapshot(sessions, **_kwargs):
        seen.append([s.get("id") for s in sessions])
        return _two_pr_snapshot()

    monkeypatch.setattr(main.refresh, "build_snapshot", spy_build_snapshot)

    rt.run_refresh(force=True)

    assert seen == [["s1"]]
    slots = {
        m["params"]["slot"] for m in sent if m["method"] == main.UI_STATE_SET and m["params"].get("session_id") == "s1"
    }
    assert {"row-badge", "row-column"} <= slots


def test_snoozed_session_never_reaches_build_snapshot_by_default(monkeypatch):
    # End-to-end: without the opt-in a snoozed session triggers no network work.
    seen = []

    def spy_build_snapshot(sessions, force=False, **_kwargs):
        seen.append([s.get("id") for s in sessions])
        return {"sessions": [], "auth": {"present": True}}

    monkeypatch.setattr(main.refresh, "build_snapshot", spy_build_snapshot)
    rt = main.Runtime(send=lambda _m: None)
    rt.call_host = lambda *_a, **_kw: {
        "sessions": [
            {"id": "active", "project_path": "/a"},
            {"id": "snoozed", "project_path": "/b", "snoozed": True},
        ],
        "value": None,
    }
    rt.run_refresh()
    assert seen == [["active"]]


def test_archived_session_never_reaches_build_snapshot(monkeypatch):
    # End-to-end: an archived session in the host reply triggers zero network
    # work, it is filtered before build_snapshot, which is what does the HTTP.
    seen_sessions = []

    def spy_build_snapshot(sessions, force=False, **_kwargs):
        seen_sessions.append([s.get("id") for s in sessions])
        return {"sessions": [], "version": 2, "auth": {"github.com": {"present": True}}}

    monkeypatch.setattr(main.refresh, "build_snapshot", spy_build_snapshot)
    rt = main.Runtime(send=lambda _m: None)
    rt.call_host = lambda *_a, **_kw: {
        "sessions": [
            {"id": "active", "project_path": "/a"},
            {"id": "arch", "project_path": "/b", "archived": True},
        ],
        "value": None,
    }
    rt.run_refresh()
    assert seen_sessions == [["active"]]


def test_run_refresh_passes_ignore_submodules_setting(monkeypatch):
    seen = []

    def spy_build_snapshot(_sessions, **kwargs):
        seen.append(kwargs["settings"].ignore_submodules)
        return {"sessions": [], "version": 2, "auth": {"github.com": {"present": True}}}

    monkeypatch.setattr(main.refresh, "build_snapshot", spy_build_snapshot)
    rt = main.Runtime(send=lambda _m: None)
    rt._ignore_submodules = False
    rt.call_host = lambda _method, params, **_kw: {"value": None if params.get("key") == "owner_accounts" else False}
    rt.run_refresh(sessions=[])
    assert seen == [False]


def test_default_network_interval_is_120():
    # Network tick default sized for the rate-limit budget (#22). The local
    # reconciliation tick is a separate, smaller constant.
    assert main.DEFAULT_REFRESH_SECS == 120
    assert main.SESSION_RECONCILE_SECS == 30
    assert main.SESSION_RECONCILE_SECS < main.DEFAULT_REFRESH_SECS


def test_network_jitter_is_positive_and_bounded():
    # Disabled polling: no jitter.
    assert main._network_jitter(0) == 0.0
    cap = min(main.NETWORK_JITTER_MAX, 120 * main.NETWORK_JITTER_FRAC)
    for _ in range(200):
        j = main._network_jitter(120)
        assert 0.0 <= j <= cap  # never negative (must not poll faster than configured)
    # The cap holds for a large interval too (absolute ceiling, not just a fraction).
    assert main._network_jitter(100000) <= main.NETWORK_JITTER_MAX


def _fake_per_session_params(monkeypatch):
    """build_snapshot + snapshot_ui_state_params stubs that emit one row-badge +
    pane per session in the list passed to build_snapshot, so a test can assert
    exactly which sessions were refreshed."""
    monkeypatch.setattr(main.refresh, "build_snapshot", lambda sessions, **_k: {"sessions": sessions})
    monkeypatch.setattr(
        main.uistate,
        "snapshot_ui_state_params",
        lambda snap, **_k: [
            {"slot": slot, "id": slot_id, "session_id": s["id"], "payload": {"text": "x"}}
            for s in snap["sessions"]
            for slot, slot_id in (main.uistate.ROW_BADGE_SLOT, main.uistate.ROW_COLUMN_SLOT, main.uistate.PANE_SLOT)
        ],
    )


def test_github_refresh_captures_session_target():
    rt = main.Runtime(send=lambda _m: None)
    rt.handle_inbound({"method": "github.refresh", "params": {"session_id": "s1"}})
    assert rt.refresh_due is True
    assert rt._refresh_target == "s1"
    # No / non-string session id falls back to a full refresh.
    rt.handle_inbound({"method": "github.refresh", "params": {}})
    assert rt._refresh_target is None
    rt.handle_inbound({"method": "github.refresh", "params": {"session_id": 5}})
    assert rt._refresh_target is None


def test_scoped_refresh_targets_only_the_clicked_session(monkeypatch):
    sent: list = []
    rt = main.Runtime(send=sent.append)
    rt.pushed_session_ids = {"s1", "s2"}
    rt.call_host = lambda _method, params, **_kw: {"value": None if params.get("key") == "owner_accounts" else True}
    _fake_per_session_params(monkeypatch)

    rt.run_refresh(sessions=[{"id": "s1"}, {"id": "s2"}], force=True, only_session="s1")

    sets = {x["params"]["session_id"] for x in sent if x["method"] == "ui.state.set"}
    removes = [x for x in sent if x["method"] == "ui.state.remove"]
    # Only the clicked session is fetched and pushed; the other is untouched, not
    # pruned, so its slots keep showing.
    assert sets == {"s1"}
    assert removes == []
    assert rt.pushed_session_ids == {"s1", "s2"}


def test_full_refresh_still_prunes_vanished(monkeypatch):
    # The unscoped path is unchanged: a session that drops out is pruned.
    sent: list = []
    rt = main.Runtime(send=sent.append)
    rt.pushed_session_ids = {"s1", "gone"}
    rt.call_host = lambda _method, params, **_kw: {"value": None if params.get("key") == "owner_accounts" else True}
    _fake_per_session_params(monkeypatch)

    rt.run_refresh(sessions=[{"id": "s1"}], force=True)

    removes = {x["params"]["session_id"] for x in sent if x["method"] == "ui.state.remove"}
    assert removes == {"gone"}
    assert rt.pushed_session_ids == {"s1"}


def test_pr_less_session_removes_row_column_not_empty_set(monkeypatch):
    # A session whose repos have no open PRs and no error yields an empty
    # row-column payload from the pure mapper (issue #66). It must dispatch as a
    # ui.state.remove (which clears any stale cell), never a ui.state.set with an
    # empty payload, which the host rejects with `missing field text`.
    sent: list = []
    rt = main.Runtime(send=sent.append)
    rt.call_host = lambda _method, params, **_kw: {"value": None if params.get("key") == "owner_accounts" else True}
    snapshot = {
        "sessions": [{"session_id": "s1", "repos": [{"name": "r", "repo": "o/r", "pulls": []}]}],
        "version": 2,
        "auth": {"github.com": {"present": True}},
    }
    monkeypatch.setattr(main.refresh, "build_snapshot", lambda _sessions, **_k: snapshot)

    rt.run_refresh(sessions=[{"id": "s1"}], force=True)

    columns = [m for m in sent if m["params"].get("slot") == "row-column"]
    assert columns, "expected a row-column push for the session"
    for m in columns:
        assert not (m["method"] == "ui.state.set" and not m["params"]["payload"]), (
            "empty row-column must not be a ui.state.set (host rejects missing text)"
        )
    assert any(m["method"] == "ui.state.remove" for m in columns), "empty row-column should clear via ui.state.remove"


def _two_pr_snapshot():
    def pull(number, review):
        return {
            "number": number,
            "url": f"https://github.com/o/r/pull/{number}",
            "title": f"T{number}",
            "state": "OPEN",
            "draft": False,
            "merged": False,
            "review_state": review,
            "comments": {"unresolved": 0, "items": []},
        }

    return {
        "sessions": [
            {
                "session_id": "s1",
                "repos": [
                    {"name": "r", "repo": "o/r", "branch": "b", "pulls": [pull(1, "approved"), pull(2, "waiting")]}
                ],
            }
        ],
        "version": 2,
        "auth": {"github.com": {"present": True}},
    }


def _pane_callout(messages):
    pane = [m for m in messages if m["params"].get("slot") == "pane"][-1]
    return next(b for b in pane["params"]["payload"]["blocks"] if b.get("kind") == "callout")


def test_select_pr_repaints_from_cache_without_a_network_refresh(monkeypatch):
    # Picking a PR only changes which one the pane details, so it must repaint from
    # the snapshot already on screen: a refresh here would spend GitHub quota on
    # every click, and the click's spinner only needs the UI revision to move.
    sent: list = []
    rt = main.Runtime(send=sent.append)
    rt.call_host = lambda _method, params, **_kw: {"value": None if params.get("key") == "owner_accounts" else True}
    monkeypatch.setattr(main.refresh, "build_snapshot", lambda _sessions, **_k: _two_pr_snapshot())
    rt.run_refresh(sessions=[{"id": "s1"}], force=True)
    # Default selection is the most-actionable PR (awaiting review beats approved).
    assert _pane_callout(sent)["title"] == "Awaiting review"

    sent.clear()
    rt.handle_inbound({"method": main.SELECT_PR_METHOD, "params": {"session_id": "s1", "pr": "github.com/o/r#1"}})

    assert rt._selected_pr == {"s1": "github.com/o/r#1"}
    assert rt.refresh_due is False, "selecting a PR must not schedule a network refresh"
    assert _pane_callout(sent)["title"] == "Ready to merge"


def test_select_pr_ignores_a_malformed_click_and_acks_it(monkeypatch):
    sent: list = []
    rt = main.Runtime(send=sent.append)
    rt.call_host = lambda _method, params, **_kw: {"value": None if params.get("key") == "owner_accounts" else True}
    monkeypatch.setattr(main.refresh, "build_snapshot", lambda _sessions, **_k: _two_pr_snapshot())
    rt.run_refresh(sessions=[{"id": "s1"}], force=True)
    sent.clear()

    for params in (
        {"session_id": "s1"},
        {"pr": "github.com/o/r#1"},
        {"session_id": 5, "pr": "github.com/o/r#1"},
        {"session_id": "s1", "pr": ""},
    ):
        rt.handle_inbound({"method": main.SELECT_PR_METHOD, "params": params})
    assert rt._selected_pr == {}
    assert sent == [], "a malformed selection changes nothing and repaints nothing"

    # The method itself is still a known request, so a host that sends it with an
    # id gets a result rather than an unknown-method error.
    assert main.dispatch(main.SELECT_PR_METHOD, {}) == {"accepted": True}


# --- instant repaint from a persisted snapshot on restart (#63) ---


def test_replay_cached_pushes_only_live_sessions_marked_stale(tmp_path, monkeypatch):
    # A session that vanished while the daemon was down is filtered out (no ghost
    # row), and the replayed row is marked stale so it does not claim freshness.
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    main.refresh.save_snapshot(
        {
            "sessions": [
                {"session_id": "s1", "freshness": {"refreshed_at": "t", "stale": False}, "repos": []},
                {"session_id": "gone", "repos": []},
            ],
            "version": 2,
            "owner_accounts": [],
            "auth": {"github.com": {"present": True}},
        }
    )
    seen = {}

    def fake_params(snapshot, **_kw):
        seen["ids"] = [s["session_id"] for s in snapshot["sessions"]]
        seen["stale"] = [s.get("freshness", {}).get("stale") for s in snapshot["sessions"]]
        return [
            {"session_id": s["session_id"], "slot": "row-badge", "payload": {"items": []}} for s in snapshot["sessions"]
        ]

    monkeypatch.setattr(main.uistate, "snapshot_ui_state_params", fake_params)
    sent = []
    rt = main.Runtime(send=sent.append)
    rt._owner_accounts = ()
    rt._replay_cached([{"id": "s1", "project_path": "/a"}])
    assert seen["ids"] == ["s1"]
    assert seen["stale"] == [True]
    pushes = [m for m in sent if m["method"] == "ui.state.set"]
    assert [p["params"]["session_id"] for p in pushes] == ["s1"]
    assert rt.pushed_session_ids == {"s1"}


@pytest.mark.parametrize("mapping", [(), (("acme", "home"),), None])
def test_snapshot_of_previous_mapping_is_not_replayed(tmp_path, monkeypatch, mapping):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    main.refresh.save_snapshot(
        {
            "version": 2,
            "owner_accounts": [["acme", "work"]],
            "sessions": [{"session_id": "s1", "repos": [{"repo": "acme/r", "pulls": [{"number": 7}]}]}],
        }
    )
    sent = []
    rt = main.Runtime(send=sent.append)
    rt._owner_accounts = mapping
    rt._replay_cached([{"id": "s1"}])
    assert sent == []
    assert rt._last_snapshot is None


def test_legacy_snapshot_without_mapping_provenance_never_replays(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    main.refresh.save_snapshot({"version": 2, "sessions": [{"session_id": "s1", "repos": []}]})
    rt = main.Runtime(send=lambda _m: None)
    rt._owner_accounts = ()
    rt._replay_cached([{"id": "s1"}])
    assert rt._last_snapshot is None


def test_replay_cached_without_cache_is_noop(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    sent = []
    rt = main.Runtime(send=sent.append)
    rt._replay_cached([{"id": "s1", "project_path": "/a"}])
    assert sent == []
    assert rt.pushed_session_ids == set()


def test_full_refresh_persists_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    snap = {"sessions": [{"session_id": "s1", "repos": []}], "version": 2, "auth": {"github.com": {"present": True}}}
    monkeypatch.setattr(main.refresh, "build_snapshot", lambda *_a, **_kw: snap)
    monkeypatch.setattr(main.uistate, "snapshot_ui_state_params", lambda *_a, **_kw: [])
    rt = main.Runtime(send=lambda _m: None)
    rt.call_host = lambda _method, params, **_kw: {"value": None if params.get("key") == "owner_accounts" else True}
    rt.run_refresh(sessions=[{"id": "s1"}])
    assert main.refresh.load_snapshot() == {**snap, "owner_accounts": []}


def test_scoped_refresh_does_not_persist(tmp_path, monkeypatch):
    # A scoped (single-pane) refresh is partial; it must not overwrite the full
    # aggregate cache used for the next restart's repaint.
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    snap = {"sessions": [{"session_id": "s1", "repos": []}], "version": 2, "auth": {"github.com": {"present": True}}}
    monkeypatch.setattr(main.refresh, "build_snapshot", lambda *_a, **_kw: snap)
    monkeypatch.setattr(main.uistate, "snapshot_ui_state_params", lambda *_a, **_kw: [])
    rt = main.Runtime(send=lambda _m: None)
    rt.call_host = lambda _method, params, **_kw: {"value": None if params.get("key") == "owner_accounts" else True}
    rt.run_refresh(sessions=[{"id": "s1"}], only_session="s1")
    assert main.refresh.load_snapshot() is None


def test_startup_replays_cached_before_network(monkeypatch):
    # Acceptance #1: the cached repaint happens before the (network) refresh.
    order = []
    rt = main.Runtime(send=lambda _m: None, stdin=iter([]))
    rt.call_host = lambda _method, params, **_kw: {"value": None if params.get("key") == "owner_accounts" else True}
    rt.list_sessions = lambda *_a, **_kw: [{"id": "s1", "project_path": "/a"}]
    monkeypatch.setattr(rt, "_replay_cached", lambda _sessions: order.append("replay"))
    monkeypatch.setattr(rt, "run_refresh", lambda *_a, **_kw: order.append("refresh"))
    rt.run()
    assert order == ["replay", "refresh"]


def test_select_pr_survives_a_drifted_cached_snapshot(monkeypatch):
    # handle_inbound wraps only its dispatch call, and run() does not wrap
    # handle_inbound, so an unguarded raise here would end the main loop and freeze
    # every session's pane. A drifted cached snapshot (a truthy non-dict `error`,
    # which the mapper reads with .get) is a reachable source of one.
    sent: list = []
    rt = main.Runtime(send=sent.append)
    rt.call_host = lambda _method, params, **_kw: {"value": None if params.get("key") == "owner_accounts" else True}
    monkeypatch.setattr(main.refresh, "build_snapshot", lambda _sessions, **_k: _two_pr_snapshot())
    rt.run_refresh(sessions=[{"id": "s1"}], force=True)
    rt._last_snapshot = {
        "sessions": [{"session_id": "s1", "repos": [{"name": "r", "repo": "o/r", "error": "not-a-dict"}]}],
        "version": 2,
        "auth": {"github.com": {"present": True}},
    }
    sent.clear()

    rt.handle_inbound({"method": main.SELECT_PR_METHOD, "params": {"session_id": "s1", "pr": "github.com/o/r#1"}})

    # The click is absorbed: the selection is still recorded, nothing was pushed,
    # and crucially no exception escaped to the caller.
    assert rt._selected_pr == {"s1": "github.com/o/r#1"}
    assert not [m for m in sent if m["method"] == "ui.state.set"]


def test_runtime_reuses_trust_until_manual_refresh(monkeypatch):

    class Env(TokenEnvironment):
        def __init__(self):
            self.names = ["a.corp"]
            self.reads = 0

        def gh_config_hosts(self):
            self.reads += 1
            return self.names

    env = Env()
    rt = main.Runtime(send=lambda _m: None, env=env)
    rt.call_host = lambda _method, params, **_kw: {"value": None if params.get("key") == "owner_accounts" else True}
    captured = []

    def build(sessions, **kwargs):
        captured.append(kwargs["trusted"])
        return {"version": 2, "sessions": [], "auth": {}}

    monkeypatch.setattr(main.refresh, "build_snapshot", build)
    rt.run_refresh([])
    env.names = ["b.corp"]
    rt.run_refresh([])
    assert env.reads == 1
    assert set(captured[-1]) == {"github.com", "a.corp"}
    rt.run_refresh([], force=True)
    assert env.reads == 2
    assert set(captured[-1]) == {"github.com", "b.corp"}
    env.names = None
    rt.run_refresh([], force=True)
    assert set(captured[-1]) == {"github.com", "b.corp"}

    def status(path, **kwargs):
        assert kwargs["trusted"] is rt.trusted_hosts
        assert kwargs["env"] is env
        return {"host": "b.corp"}

    monkeypatch.setattr(main.handlers, "github_status", status)
    sent = []
    rt.send = sent.append
    rt.handle_inbound({"jsonrpc": "2.0", "id": 42, "method": "github.status"})
    assert sent[-1]["result"]["host"] == "b.corp"


def test_stack_navigation_repoints_pane_without_host_checkout_rpc():
    stack = [
        {
            "number": 1,
            "title": "Base",
            "url": "https://github.com/o/r/pull/1",
            "state": "open",
            "mergeable_state": "clean",
        },
        {
            "number": 2,
            "title": "Top",
            "url": "https://github.com/o/r/pull/2",
            "state": "open",
            "mergeable_state": "clean",
        },
    ]
    pulls = [
        {"number": member["number"], "url": member["url"], "title": member["title"], "state": "open", "stack": stack}
        for member in stack
    ]
    snapshot = {
        "sessions": [{"session_id": "s1", "repos": [{"repo": "o/r", "name": "r", "pulls": pulls}]}],
        "version": 2,
        "auth": {"github.com": {"present": True}},
    }
    sent = []
    rt = main.Runtime(send=sent.append)
    rt._push_snapshot(snapshot)
    sent.clear()

    rt.handle_inbound({"method": main.SELECT_PR_METHOD, "params": {"session_id": "s1", "pr": "github.com/o/r#2"}})

    pane = next(
        message["params"]["payload"]
        for message in sent
        if message["method"] == "ui.state.set" and message["params"]["slot"] == "pane"
    )
    assert rt._selected_pr == {"s1": "github.com/o/r#2"}
    assert (
        next(block["title"] for block in pane["blocks"] if block.get("title", "").startswith("Stack"))
        == "Stack · PR 2 of 2"
    )


def test_reconciliation_refreshes_changed_workspace_repos_without_new_session(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    source = tmp_path / "source"
    subprocess.run(["git", "init", "-q", str(source)], check=True, capture_output=True)
    rt = main.Runtime(send=lambda _m: None)
    rt.call_host = lambda *_a, **_kw: None
    rt._owner_accounts = ()  # previously acknowledged empty mapping
    session = {"id": "s1", "project_path": "/missing", "workspace_repos": []}
    rt.run_refresh(sessions=[session])
    session["workspace_repos"] = [{"source_path": str(source), "branch": "feature"}]
    rt.list_sessions = lambda *_a, **_kw: [session]
    rt._next_poll = 0
    rt._service_ticks()
    assert rt._last_snapshot["sessions"][0]["repos"][0]["path"] == str(source)

    session["workspace_repos"][0]["branch"] = "next"
    refreshed = []
    original = rt.run_refresh

    def record_refresh(*args, **kwargs):
        refreshed.append(True)
        original(*args, **kwargs)

    monkeypatch.setattr(rt, "run_refresh", record_refresh)
    rt._next_poll = 0
    rt._service_ticks()
    assert refreshed == [True]

    assert rt._last_snapshot["sessions"][0]["repos"][0]["branch"] == "next"
    rt._next_poll = 0
    rt._service_ticks()
    assert refreshed == [True]


def _reconciliation_runtime(monkeypatch, sessions):
    now = [100.0]
    sent = []
    lists = []
    monkeypatch.setattr(main.time, "monotonic", lambda: now[0])
    rt = main.Runtime(send=sent.append)
    rt.call_host = lambda _method, params, **_kw: {
        "value": None if params.get("key") == main.OWNER_ACCOUNTS_SETTING_KEY else False
    }
    _fake_per_session_params(monkeypatch)
    monkeypatch.setattr(main.refresh, "save_snapshot", lambda _snapshot: None)
    rt.run_refresh(sessions=[{"id": "old"}])
    sent.clear()
    rt._next_poll = now[0] + main.SESSION_RECONCILE_SECS

    def list_sessions(timeout):
        assert timeout == main.SESSION_LIST_TIMEOUT
        lists.append(now[0])
        return sessions

    rt.list_sessions = list_sessions
    return rt, now, sent, lists


def _lifecycle_event(kind, session_id="old", **params):
    return {
        "jsonrpc": "2.0",
        "method": main.SESSION_LIFECYCLE_CHANGED,
        "params": {"kind": kind, "session_id": session_id, **params},
    }


def test_lifecycle_burst_reconciles_once_without_trusting_summaries(monkeypatch):
    rt, now, sent, lists = _reconciliation_runtime(monkeypatch, [{"id": "new"}])
    rt.handle_inbound(_lifecycle_event("deleted"))
    first_deadline = now[0] + main.SESSION_EVENT_COALESCE_SECS
    now[0] += 0.1
    rt.handle_inbound(_lifecycle_event("created", "new", summary={"id": "not-authoritative"}))
    rt.handle_inbound(_lifecycle_event("archived"))
    assert rt._session_event_due == first_deadline
    assert rt._wait_timeout() == pytest.approx(first_deadline - now[0])
    rt._service_ticks()
    assert lists == []
    assert sent == []  # notifications have no response and do not mutate UI directly
    now[0] = first_deadline
    rt._service_ticks()
    assert lists == [first_deadline]
    assert rt.pushed_session_ids == {"new"}
    assert {m["params"]["session_id"] for m in sent if m["method"] == main.UI_STATE_REMOVE} == {"old"}
    assert rt._session_event_due is None
    assert rt._next_poll == first_deadline + main.SESSION_RECONCILE_SECS


def test_idle_reconciliation_does_not_refresh_unchanged_topology(monkeypatch):
    rt, now, sent, lists = _reconciliation_runtime(monkeypatch, [{"id": "old"}])
    # No sessions.list RPCs during the 2s ticks of the former implementation.
    for _ in range(14):
        now[0] += 2
        rt._service_ticks()
    assert lists == []
    now[0] += 2
    rt._service_ticks()
    assert lists == [130.0]
    assert sent == []
    assert rt._next_poll == 160.0


def test_lifecycle_event_during_list_is_not_lost(monkeypatch):
    rt, now, sent, lists = _reconciliation_runtime(monkeypatch, [{"id": "old"}])
    first_list = rt.list_sessions

    def list_with_event(timeout):
        result = first_list(timeout)
        rt.handle_inbound(_lifecycle_event("created", "new"))
        return result

    rt.list_sessions = list_with_event
    rt.handle_inbound(_lifecycle_event("renamed"))
    now[0] += main.SESSION_EVENT_COALESCE_SECS
    rt._service_ticks()
    assert sent == []
    assert rt._session_event_due == now[0] + main.SESSION_EVENT_COALESCE_SECS
    rt.list_sessions = first_list
    now[0] += main.SESSION_EVENT_COALESCE_SECS
    rt._service_ticks()
    assert len(lists) == 2
    assert rt._session_event_due is None


@pytest.mark.parametrize("background_enabled", [True, False])
def test_refresh_requested_during_host_rpc_wakes_loop_immediately(monkeypatch, background_enabled):
    now = 100.0
    monkeypatch.setattr(main.time, "monotonic", lambda: now)
    refreshes = []
    sent = []

    def host(message):
        sent.append(message)
        if message.get("method") == main.CONFIG_GET:
            rt.inbox.put({"jsonrpc": "2.0", "id": 2, "method": "github.refresh", "params": {"session_id": "second"}})
            rt.inbox.put({"jsonrpc": "2.0", "id": message["id"], "result": {"value": False}})

    rt = main.Runtime(send=host)
    if background_enabled:
        rt._interval = 120
        rt._next_network = rt._next_suggestions = now + 120
        rt._next_poll = now + main.SESSION_RECONCILE_SECS

    def refresh(_sessions=None, *, force=False, only_session=None):
        refreshes.append((force, only_session))
        if only_session == "first":
            assert rt.call_host(main.CONFIG_GET, {"key": main.INCLUDE_SNOOZED_SETTING_KEY}) == {"value": False}

    monkeypatch.setattr(rt, "run_refresh", refresh)
    rt.handle_inbound({"jsonrpc": "2.0", "id": 1, "method": "github.refresh", "params": {"session_id": "first"}})
    rt._service_ticks()
    # The second click was acknowledged and consumed by the first refresh's RPC.
    # No queued message can wake the loop; even with all background ticks off,
    # its pending manual refresh must be serviced without waiting.
    assert refreshes == [(True, "first")]
    assert any(msg.get("id") == 2 and "result" in msg for msg in sent)
    assert rt.inbox.empty()
    assert rt.refresh_due
    assert rt._wait_timeout() == 0.0
    rt._service_ticks()
    assert refreshes == [(True, "first"), (True, "second")]
    assert not rt.refresh_due
    assert rt._wait_timeout() == (main.SESSION_RECONCILE_SECS if background_enabled else None)


def test_failed_reconciliation_keeps_ui_and_retries(monkeypatch):
    rt, now, sent, lists = _reconciliation_runtime(monkeypatch, None)
    rt.handle_inbound(_lifecycle_event("deleted"))
    now[0] += main.SESSION_EVENT_COALESCE_SECS
    rt._service_ticks()
    assert len(lists) == 1
    assert rt.pushed_session_ids == {"old"}
    assert sent == []
    assert rt._next_poll == now[0] + main.SESSION_RETRY_SECS
    now[0] += main.SESSION_RETRY_SECS
    rt.list_sessions = lambda _timeout: []
    rt._service_ticks()
    assert rt.pushed_session_ids == set()
    assert len(sent) == 3
    assert rt._next_poll == now[0] + main.SESSION_RECONCILE_SECS


@pytest.mark.parametrize(
    "event",
    [
        _lifecycle_event("deleted"),
        {"method": main.PLUGIN_SETTINGS_CHANGED, "params": {"changed_keys": [main.INCLUDE_SNOOZED_SETTING_KEY]}},
    ],
)
def test_lifecycle_events_do_not_enable_disabled_background_polling(monkeypatch, event):
    rt, now, sent, lists = _reconciliation_runtime(monkeypatch, [])
    rt._next_poll = None
    rt.handle_inbound(event)
    now[0] += main.SESSION_EVENT_COALESCE_SECS
    rt._service_ticks()
    assert rt._wait_timeout() is None
    assert lists == []
    assert sent == []
    assert rt._session_event_due is None
    # If background polling is ever enabled on this worker, it must not
    # immediately reconcile a stale event received while it was disabled.
    rt._next_poll = now[0] + main.SESSION_RECONCILE_SECS
    rt._service_ticks()
    assert lists == []
    assert rt._wait_timeout() == main.SESSION_RECONCILE_SECS


def test_include_snoozed_setting_change_invalidates_session_list(monkeypatch):
    rt, now, sent, lists = _reconciliation_runtime(monkeypatch, [])
    rt.handle_inbound({"method": main.PLUGIN_SETTINGS_CHANGED, "params": {"changed_keys": ["unrelated"]}})
    assert rt._session_event_due is None
    rt.handle_inbound(
        {"method": main.PLUGIN_SETTINGS_CHANGED, "params": {"changed_keys": [main.INCLUDE_SNOOZED_SETTING_KEY]}}
    )
    now[0] += main.SESSION_EVENT_COALESCE_SECS
    rt._service_ticks()
    assert len(lists) == 1
    assert rt.pushed_session_ids == set()
    assert len(sent) == 3


class _StartupLifecycleHost:
    def __init__(self, interval, mapping_known):
        self.interval = interval
        self.mapping_known = mapping_known
        self.stdin = queue.Queue()
        self.sent = []
        self.lists = []
        self.mapping_reads = []

    def _reply(self, message, result):
        self.stdin.put(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}))

    def _config(self, message):
        key = message["params"]["key"]
        result = None
        if key == main.OWNER_ACCOUNTS_SETTING_KEY:
            self.mapping_reads.append(message)
            result = {"value": None} if self.mapping_known else None
        elif key == main.REFRESH_SETTING_KEY:
            result = {"value": self.interval}
            # Queue the event while the startup interval RPC is awaiting its
            # answer: it must wake the loop only if polling is enabled.
            self.stdin.put(json.dumps(_lifecycle_event("deleted")))
            self.stdin.put(json.dumps(_lifecycle_event("created", "new")))
        self._reply(message, result)
        if key == main.REFRESH_SETTING_KEY and not self.interval:
            self.stdin.put(None)
        elif key == main.OWNER_ACCOUNTS_SETTING_KEY and not self.mapping_known and len(self.mapping_reads) == 3:
            # Unknown mapping forbids a UI push. End after the ordinary mapping read.
            self.stdin.put(None)

    def __call__(self, message):
        self.sent.append(message)
        method = message.get("method")
        if method == main.CONFIG_GET:
            self._config(message)
        elif method == main.SESSIONS_LIST:
            self.lists.append(message)
            self._reply(message, {"sessions": [{"id": "old" if len(self.lists) == 1 else "new"}]})
        elif method == main.UI_STATE_REMOVE:
            if (message["params"]["slot"], message["params"]["id"]) == main.uistate.PANE_SLOT:
                self.stdin.put(None)
        elif method != main.UI_STATE_SET:
            self._reply(message, None)


def _startup_lifecycle_run(monkeypatch, interval, mapping_known):
    """Exercise the stdio queue, actual host RPCs and the normal worker loop."""
    host = _StartupLifecycleHost(interval, mapping_known)
    _fake_per_session_params(monkeypatch)
    if not mapping_known:
        monkeypatch.setattr(main.refresh, "build_snapshot", lambda *_a, **_kw: pytest.fail("unknown account routing"))
    monkeypatch.setattr(main.refresh, "load_snapshot", lambda: None)
    monkeypatch.setattr(main.refresh, "save_snapshot", lambda _snapshot: None)
    monkeypatch.setattr(main.Runtime, "_refresh_suggestions", lambda _self: None)
    monkeypatch.setattr(main.Runtime, "_publish_checks", lambda _self: None)
    monkeypatch.setattr(main, "SESSION_EVENT_COALESCE_SECS", 0.01)

    rt = main.Runtime(send=host, stdin=iter(host.stdin.get, None))
    # Terminate even when an implementation loses the event and would otherwise
    # wait for the 30s reconciliation deadline.
    watchdog = threading.Timer(3.0, lambda: host.stdin.put(None))
    watchdog.start()
    try:
        rt.run()
    finally:
        watchdog.cancel()
    return rt, host.sent, host.lists, host.mapping_reads


@pytest.mark.parametrize("interval", [120, 0])
@pytest.mark.parametrize("mapping_known", [True, False])
def test_worker_loop_handles_startup_lifecycle_notifications(monkeypatch, interval, mapping_known):
    rt, sent, lists, mapping_reads = _startup_lifecycle_run(monkeypatch, interval, mapping_known)
    assert rt._session_event_due is None
    assert len(lists) == (2 if interval else 1)
    assert len(mapping_reads) == (3 if interval else 2)
    if not mapping_known:
        assert rt._owner_accounts is None
        assert rt.pushed_session_ids == set()
        assert not any(m["method"] in {main.UI_STATE_SET, main.UI_STATE_REMOVE} for m in sent)
    elif interval:
        assert rt.pushed_session_ids == {"new"}
        assert {m["params"]["session_id"] for m in sent if m["method"] == main.UI_STATE_REMOVE} == {"old"}
    else:
        assert rt.pushed_session_ids == {"old"}
        assert not any(m["method"] == main.UI_STATE_REMOVE for m in sent)


def test_session_topology_changes_with_worktree_path():
    def topology(worktree):
        repo = {"source_path": "/src/a", "branch": "b", "worktree_path": worktree}
        return main.Runtime._session_topology([{"id": "s1", "project_path": "/ws", "workspace_repos": [repo]}])

    assert topology("/ws/a") != topology("/ws/other")


@pytest.mark.parametrize("host", ["github.com", "gh.corp"])
def test_rpc_status_and_open_keep_cli_discovery_on_public_github(tmp_path, monkeypatch, host):
    subprocess.run(["git", "init", "-q", "-b", "feature", str(tmp_path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "init",
        ],
        check=True,
    )
    for name, repo in (("origin", "alice/r"), ("upstream", "upstream/r")):
        subprocess.run(["git", "-C", str(tmp_path), "remote", "add", name, f"https://{host}/{repo}.git"], check=True)

    class Env(TokenEnvironment):
        def gh_config_hosts(self):
            return ["gh.corp"]

        def env_var(self, key):
            return {"GH_TOKEN": "public-token", "GH_HOST": "gh.corp", "GH_ENTERPRISE_TOKEN": "enterprise-token"}.get(
                key
            )

        def gh_available(self):
            return False

    cli_calls = []
    monkeypatch.setattr(
        main.handlers.gh_cache, "gh_pr_repository", lambda path: cli_calls.append(path) or ("supplement", "r")
    )
    requests = []
    destination = "supplement" if host == "github.com" else "upstream"
    prefix = "" if host == "github.com" else "/api/v3"
    url = f"https://{host}/{destination}/r/pull/7"

    def respond(request):
        requests.append(request)
        assert request.url.host == ("api.github.com" if host == "github.com" else host)
        assert request.headers["Authorization"] == (
            "Bearer public-token" if host == "github.com" else "Bearer enterprise-token"
        )
        assert request.url.params["head"] == "alice:feature"
        pulls = [
            {
                "number": 7,
                "html_url": url,
                "title": "upstream change",
                "state": "open",
                "draft": False,
                "head": {"ref": "feature", "repo": {"name": "r", "owner": {"login": "alice"}}},
            }
        ]
        return httpx.Response(200, json=pulls if request.url.path == f"{prefix}/repos/{destination}/r/pulls" else [])

    def client(**kwargs):
        return GitHubClient(**{**kwargs, "transport": httpx.MockTransport(respond)})

    monkeypatch.setattr(main.handlers, "GitHubClient", client)
    sent = []
    runtime = main.Runtime(send=sent.append, env=Env())
    runtime._owner_accounts = ()  # host previously returned an empty mapping
    for request_id, method in ((10, "github.status"), (11, "github.open")):
        runtime.handle_inbound(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": {"args": {"path": str(tmp_path)}}}
        )
    replies = {message["id"]: message for message in sent}
    assert replies[10]["result"]["pulls"], replies
    assert replies[10]["result"]["pulls"][0]["url"] == url
    assert replies[10]["result"]["summary"] == f"{destination}/r: PR #7 open for feature"
    assert replies[10]["result"]["host"] == host
    assert replies[11]["result"] == {"url": url, "kind": "pull"}
    assert cli_calls == ([str(tmp_path)] if host == "github.com" else [])
    if host != "github.com":
        assert all("/supplement/" not in request.url.path for request in requests)


def _owner_accounts_from(reply):
    rt = main.Runtime(send=lambda _m: None)
    rt.call_host = lambda *_a, **_kw: reply
    return rt.resolve_owner_accounts()


def test_owner_accounts_reads_rows_in_order():
    rows = [
        {"id": "a", "owner": "acme-corp", "gh_account": "work-acct"},
        {"id": "b", "owner": "hobby-org", "gh_account": "home-acct"},
    ]
    assert _owner_accounts_from({"value": rows}) == (
        ("acme-corp", "work-acct"),
        ("hobby-org", "home-acct"),
    )


def test_mapping_timeout_never_replays_private_repository_requests_with_default_account(monkeypatch):
    seen, sent = [], []
    rt = main.Runtime(send=sent.append)
    monkeypatch.setattr(
        main, "dispatch", lambda method, _params, **kwargs: seen.append((method, kwargs["accounts"])) or {}
    )

    def no_reply(_method, _params, **_kw):
        for number, method in enumerate(("github.status", "github.open"), 1):
            rt.handle_inbound({"jsonrpc": "2.0", "id": number, "method": method, "params": {}})

    rt.call_host = no_reply
    rt.load_owner_accounts()
    assert seen == []
    assert sent[0]["result"]["error"]["kind"] == "owner_accounts_unavailable"
    assert sent[1]["error"]["data"]["kind"] == "owner_accounts_unavailable"


def test_mapping_timeout_does_not_repeat_config_reads_on_reconciliation(monkeypatch):
    calls = []
    rt = main.Runtime(send=lambda _m: None)
    sessions = [{"id": "s1", "project_path": "/repo"}]
    rt.call_host = lambda _method, params, **_kw: calls.append(params["key"])
    rt.run_refresh(sessions)
    assert calls == ["owner_accounts"]
    monkeypatch.setattr(rt, "list_sessions", lambda *_a, **_kw: sessions)
    rt._next_poll = 0
    rt._service_ticks()
    assert calls == ["owner_accounts"]


def test_mapping_can_recover_after_failed_startup_without_default_lookup(monkeypatch):
    seen, sent = [], []
    rt = main.Runtime(send=sent.append)
    rt.call_host = lambda *_a, **_kw: None
    monkeypatch.setattr(
        main, "dispatch", lambda method, _params, **kwargs: seen.append((method, kwargs["accounts"])) or {}
    )
    monkeypatch.setattr(main.refresh, "build_snapshot", lambda *_a, **_kw: {"sessions": [], "auth": {}})
    rt.load_owner_accounts()
    rt.handle_inbound({"id": 1, "method": "github.status"})
    assert seen == []
    rt.call_host = lambda _method, params, **_kw: {
        "value": [{"owner": "private-org", "gh_account": "work"}] if params.get("key") == "owner_accounts" else None
    }
    rt.run_refresh([])
    rt.handle_inbound({"id": 2, "method": "github.status"})
    assert seen == [("github.status", (("private-org", "work"),))]


def test_delayed_mapping_reply_is_used_before_replaying_held_requests(monkeypatch):
    seen, sent = [], []
    rt = main.Runtime(send=sent.append)
    monkeypatch.setattr(
        main, "dispatch", lambda method, _params, **kwargs: seen.append((method, kwargs["accounts"])) or {}
    )
    rows = [{"owner": "private-org", "gh_account": "work"}]

    def send(message):
        if message.get("method") == "config.get":
            rt.inbox.put({"jsonrpc": "2.0", "id": 1, "method": "github.status", "params": {}})
            rt.inbox.put({"jsonrpc": "2.0", "id": 2, "method": "github.open", "params": {}})
            # This reply reaches the host queue only after the old half-second limit.
            threading.Timer(0.6, lambda: rt.inbox.put({"id": message["id"], "result": {"value": rows}})).start()
        else:
            sent.append(message)

    rt.send = send
    rt.load_owner_accounts()
    assert seen == [("github.status", (("private-org", "work"),)), ("github.open", (("private-org", "work"),))]
    assert [response["id"] for response in sent] == [1, 2]


def test_owner_accounts_unanswered_setting_is_not_empty():
    assert _owner_accounts_from(None) is None
    assert _owner_accounts_from({}) is None
    assert _owner_accounts_from({"value": "malformed"}) is None
    assert _owner_accounts_from({"value": None}) == ()


def test_owner_accounts_failed_read_keeps_the_last_mapping():
    rt = main.Runtime(send=lambda _m: None)
    rt._owner_accounts = (("acme-corp", "work-acct"),)
    rt.call_host = lambda *_a, **_kw: None
    assert rt.resolve_owner_accounts() == (("acme-corp", "work-acct"),)


def test_owner_accounts_null_value_clears_the_mapping():
    rt = main.Runtime(send=lambda _m: None)
    rt._owner_accounts = (("acme-corp", "work-acct"),)
    rt.call_host = lambda *_a, **_kw: {"value": None}
    assert rt.resolve_owner_accounts() == ()


def test_owner_accounts_skips_half_filled_and_malformed_rows():
    rows = [
        {"id": "a", "owner": "acme-corp"},
        {"id": "b", "gh_account": "home-acct"},
        {"id": "c", "owner": "  ", "gh_account": "home-acct"},
        {"id": "d", "owner": "eliraz", "gh_account": 7},
        "not-a-row",
        {"id": "e", "owner": " hobby-org ", "gh_account": " home-acct "},
    ]
    assert _owner_accounts_from({"value": rows}) == (("hobby-org", "home-acct"),)


def test_owner_accounts_first_row_for_an_owner_wins():
    rows = [
        {"id": "a", "owner": "hobby-org", "gh_account": "home-acct"},
        {"id": "b", "owner": "HOBBY-org", "gh_account": "other-acct"},
    ]
    assert _owner_accounts_from({"value": rows}) == (("hobby-org", "home-acct"),)


def test_owner_accounts_reach_refresh(monkeypatch):
    seen = []

    def spy_build_snapshot(sessions, **kwargs):
        seen.append(kwargs["settings"].owner_accounts)
        return {"sessions": [], "auth": {"present": True}}

    monkeypatch.setattr(main.refresh, "build_snapshot", spy_build_snapshot)
    rt = main.Runtime(send=lambda _m: None)
    rows = [{"id": "a", "owner": "hobby-org", "gh_account": "home-acct"}]
    rt.call_host = lambda _method, params, **_kw: (
        {"value": rows} if params.get("key") == "owner_accounts" else {"value": True}
    )
    rt.run_refresh(sessions=[])
    assert seen == [(("hobby-org", "home-acct"),)]


def test_a_lookup_that_arrives_while_the_mapping_loads_waits_for_it(monkeypatch):
    seen = []
    monkeypatch.setattr(main, "dispatch", lambda _method, _params, **kwargs: seen.append(kwargs["accounts"]) or {})
    rt = main.Runtime(send=lambda _m: None)
    rows = [{"id": "a", "owner": "hobby-org", "gh_account": "home-acct"}]

    def call_host(_method, _params, **_kw):
        rt.handle_inbound({"jsonrpc": "2.0", "id": 1, "method": "github.status", "params": {}})
        return {"value": rows}

    rt.call_host = call_host
    rt.load_owner_accounts()
    assert seen == [(("hobby-org", "home-acct"),)]


class _NoGhEnv(TokenEnvironment):
    def gh_config_hosts(self):
        return []

    def env_var(self, key):
        return None

    def gh_available(self):
        return False


def _accounts_runtime(rows):
    rt = main.Runtime(send=lambda _m: None, env=_NoGhEnv())
    state = {"rows": rows}
    rt.call_host = lambda _method, params, **_kw: (
        {"value": state["rows"]} if params.get("key") == "owner_accounts" else {"value": True}
    )
    return rt, state


@pytest.mark.parametrize(
    ("method", "handler"),
    [("github.status", "github_status"), ("github.open", "github_open")],
)
def test_rpc_handlers_receive_the_runtimes_owner_accounts(monkeypatch, method, handler):
    monkeypatch.setattr(main.refresh, "build_snapshot", lambda *_a, **_kw: {"version": 2, "sessions": [], "auth": {}})
    rt, state = _accounts_runtime([{"id": "a", "owner": "hobby-org", "gh_account": "home-acct"}])
    calls = []

    def spy(path, **kwargs):
        calls.append(kwargs)
        return {}

    monkeypatch.setattr(main.handlers, handler, spy)
    sent = []
    rt.send = sent.append

    rt.run_refresh([])
    rt.handle_inbound({"jsonrpc": "2.0", "id": 1, "method": method})
    assert calls[-1]["accounts"] == (("hobby-org", "home-acct"),)
    assert calls[-1]["trusted"] is rt.trusted_hosts
    assert calls[-1]["env"] is rt.env

    state["rows"] = [{"id": "b", "owner": "acme-corp", "gh_account": "work-acct"}]
    rt.run_refresh([])
    rt.handle_inbound({"jsonrpc": "2.0", "id": 2, "method": method})
    assert calls[-1]["accounts"] == (("acme-corp", "work-acct"),)


def test_rpc_handlers_get_no_accounts_when_the_setting_is_empty(monkeypatch):
    rt, _ = _accounts_runtime(None)
    seen = []
    monkeypatch.setattr(main.handlers, "github_status", lambda _path, **kw: seen.append(kw) or {})
    rt.send = lambda _m: None
    rt.load_owner_accounts()

    rt.handle_inbound({"jsonrpc": "2.0", "id": 1, "method": "github.status"})

    assert seen[-1]["accounts"] == ()


def test_dispatch_forwards_accounts_to_the_handlers(monkeypatch):
    seen = {}
    monkeypatch.setattr(main.handlers, "github_status", lambda _path, **kw: seen.setdefault("status", kw) and {})
    monkeypatch.setattr(main.handlers, "github_open", lambda _path, **kw: seen.setdefault("open", kw) and {})
    accounts = (("hobby-org", "home-acct"),)

    main.dispatch("github.status", {}, accounts=accounts)
    main.dispatch("github.open", {}, accounts=accounts)

    assert seen["status"]["accounts"] == accounts
    assert seen["open"]["accounts"] == accounts


def test_startup_reads_owner_accounts_before_the_first_refresh(monkeypatch):
    rows = [{"id": "a", "owner": "hobby-org", "gh_account": "home-acct"}]
    rt, _ = _accounts_runtime(rows)
    rt.stdin = iter([])
    rt.list_sessions = lambda *_a, **_kw: []
    seen = []
    monkeypatch.setattr(rt, "run_refresh", lambda *_a, **_kw: seen.append(rt._owner_accounts))
    monkeypatch.setattr(rt, "_refresh_suggestions", lambda *_a, **_kw: None)
    monkeypatch.setattr(rt, "_publish_checks", lambda *_a, **_kw: None)

    rt.run()

    assert seen == [(("hobby-org", "home-acct"),)]


@pytest.mark.parametrize(
    ("startup_lists", "interval", "delay"),
    [
        ([None, None], 120, main.SESSION_RETRY_SECS),
        ([None, []], 120, main.SESSION_RECONCILE_SECS),
        ([[]], 120, main.SESSION_RECONCILE_SECS),
        ([None, None], 0, None),
    ],
)
def test_startup_reconciliation_deadline_matches_session_list_outcome(monkeypatch, startup_lists, interval, delay):
    # Drive the actual startup and initial host RPCs, without sleeping or
    # contacting GitHub. Exit at the first event-loop wait.
    now = 100.0
    sent = []
    rt = main.Runtime(send=sent.append)
    replies = iter(startup_lists)
    lists = []
    monkeypatch.setattr(rt, "_read_stdin", lambda: None)
    monkeypatch.setattr(main.time, "monotonic", lambda: now)
    monkeypatch.setattr(
        rt,
        "call_host",
        lambda _method, params, **_kw: {
            "value": None if params.get("key") == main.OWNER_ACCOUNTS_SETTING_KEY else False
        },
    )
    monkeypatch.setattr(rt, "_refresh_suggestions", lambda: None)
    monkeypatch.setattr(rt, "_publish_checks", lambda: None)
    monkeypatch.setattr(rt, "resolve_interval", lambda: interval)
    monkeypatch.setattr(main.refresh, "load_snapshot", lambda: None)
    monkeypatch.setattr(main.refresh, "save_snapshot", lambda _snapshot: None)
    _fake_per_session_params(monkeypatch)

    def list_sessions(*_args):
        reply = next(replies)
        lists.append(reply)
        return reply

    monkeypatch.setattr(rt, "list_sessions", list_sessions)
    monkeypatch.setattr(rt.inbox, "get", lambda **_kwargs: main._EOF)
    rt.run()
    assert lists == startup_lists
    assert rt._next_poll == (now + delay if delay is not None else None)
