"""Aggregate snapshot -> ui.state.set params mapping (pure)."""

import os
import json
import time
import unicodedata

import pytest

from aoe_github_plugin import uistate


@pytest.fixture(autouse=True)
def _restore_process_tz():
    """Reset the process timezone after each test. ``monkeypatch`` reverts the
    ``TZ`` env var but never re-runs ``time.tzset()``, so without this the tz a
    test pinned would leak into later tests until one reset it."""
    original = os.environ.get("TZ")
    yield
    if original is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = original
    time.tzset()


def _set_tz(monkeypatch, tz):
    """Pin the process local timezone so ``astimezone()`` is deterministic."""
    monkeypatch.setenv("TZ", tz)
    time.tzset()


def _pull(number=7, draft=False, title="t"):
    return {
        "number": number,
        "url": f"https://github.com/o/r/pull/{number}",
        "title": title,
        "state": "open",
        "draft": draft,
    }


def _repo(name="r", repo="o/r", branch="feature", pulls=(), error=None):
    return {
        "path": f"/ws/{name}",
        "name": name,
        "repo": repo,
        "branch": branch,
        "pulls": list(pulls),
        "error": error,
    }


def _session(session_id="s1", title="sess", repos=()):
    return {"session_id": session_id, "title": title, "project_path": "/ws", "repos": list(repos)}


def _snapshot(*sessions):
    return {"sessions": list(sessions)}


def _badge(params, sid="s1"):
    return next(p for p in params if p["slot"] == "row-badge" and p["session_id"] == sid)


def _pane(params, sid="s1"):
    return next(p for p in params if p["slot"] == "pane" and p["session_id"] == sid)


def _column(params, sid="s1"):
    return next(p for p in params if p["slot"] == "row-column" and p["session_id"] == sid)


def _sort_key(params):
    return next(p for p in params if p["slot"] == "sort-key")


def _facet(params, facet_id):
    return next(p for p in params if p["slot"] == "filter-facet" and p["id"] == facet_id)


def _global_params():
    """The session-independent pushes every snapshot leads with: the sort key and
    the filter facets."""
    return [
        {"slot": uistate.SORT_KEY_SLOT[0], "id": uistate.SORT_KEY_SLOT[1], "payload": uistate.SORT_KEY_PAYLOAD},
        *({"slot": "filter-facet", "id": fid, "payload": payload} for fid, payload in uistate.FILTER_FACETS),
    ]


def _rows(blocks):
    rows = []
    for block in blocks:
        if block.get("kind") == "row":
            rows.append(block)
        if block.get("kind") == "section":
            rows.extend(child for child in block.get("children", []) if child.get("kind") == "row")
    return rows


def test_each_session_gets_a_badge_and_a_pane_with_session_id():
    params = uistate.snapshot_ui_state_params(_snapshot(_session("s1"), _session("s2")))
    badges = {p["session_id"] for p in params if p["slot"] == "row-badge"}
    panes = {p["session_id"] for p in params if p["slot"] == "pane"}
    assert badges == {"s1", "s2"}
    assert panes == {"s1", "s2"}
    assert all("session_id" in p for p in params if p["slot"] not in {"sort-key", "filter-facet"})
    assert "session_id" not in _sort_key(params)
    assert all("session_id" not in p for p in params if p["slot"] == "filter-facet")


def test_no_global_status_bar():
    params = uistate.snapshot_ui_state_params(_snapshot(_session()))
    assert all(p["slot"] != "status-bar" for p in params)


def test_badge_item_per_pr_with_icon_tone_href():
    session = _session(
        repos=[
            _repo(name="a", pulls=[_pull(number=1)]),
            _repo(name="b", pulls=[_pull(number=2, draft=True)]),
            _repo(name="c"),  # no PR -> no badge
        ]
    )
    items = _badge(uistate.snapshot_ui_state_params(_snapshot(session)))["payload"]["items"]
    assert len(items) == 2  # the no-PR repo is omitted from the row
    assert items[0]["icon"] == "git-pull-request-arrow"
    assert items[0]["tone"] == "success"
    assert items[0]["href"] == "https://github.com/o/r/pull/1"
    assert items[1]["icon"] == "git-pull-request-draft"
    assert items[1]["tone"] == "warn"


def test_error_repo_gets_alert_badge_no_href():
    session = _session(repos=[_repo(error={"kind": "rate_limited", "hint": "rate limited"})])
    items = _badge(uistate.snapshot_ui_state_params(_snapshot(session)))["payload"]["items"]
    assert items[0]["icon"] == "circle-alert"
    assert items[0]["tone"] == "danger"
    assert "href" not in items[0]


def test_badge_items_empty_when_no_prs():
    items = _badge(uistate.snapshot_ui_state_params(_snapshot(_session(repos=[_repo()]))))["payload"]["items"]
    assert items == []


def test_badge_carries_top_level_href_to_primary_pr():
    # The `open_pr` command (open-ui-link on the row-badge) opens this href.
    session = _session(repos=[_repo(name="a", pulls=[_pull(number=7)])])
    payload = _badge(uistate.snapshot_ui_state_params(_snapshot(session)))["payload"]
    assert payload["href"] == "https://github.com/o/r/pull/7"


def test_badge_omits_href_when_no_pr():
    payload = _badge(uistate.snapshot_ui_state_params(_snapshot(_session(repos=[_repo()]))))["payload"]
    assert "href" not in payload


def test_badge_keeps_href_even_when_status_column_hidden():
    # show_column=False clears the row-column words, but the badge href (what the
    # open_pr command opens) must survive, so opening a PR never depends on the
    # status-text toggle.
    session = _session(repos=[_repo(name="a", pulls=[_pull(number=7)])])
    params = uistate.snapshot_ui_state_params(_snapshot(session), show_column=False)
    assert _badge(params)["payload"]["href"] == "https://github.com/o/r/pull/7"
    assert _column(params)["payload"] == {
        "text": "",
        "sort_value": uistate._ATTENTION_VISUAL["open"][0],
        "filter_values": ["pr:open"],
    }


def test_pane_leads_with_a_pr_selector_and_folds_repos_without_prs():
    session = _session(repos=[_repo(name="b"), _repo(name="a", pulls=[_pull(number=9, title="Add x")])])
    blocks = _pane(uistate.snapshot_ui_state_params(_snapshot(session)))["payload"]["blocks"]
    # No heading block: the dock tab already names the pane.
    assert blocks[0]["kind"] == "section"
    selector = blocks[0]["children"]
    assert [r["prefix"] for r in selector] == ["#9"]
    assert selector[0]["label"] == "Add x"
    assert selector[0]["href"] == "https://github.com/o/r/pull/9"
    assert selector[0]["sublabel"] == "feature"
    # The only PR is selected by default, and clicking a row names it by key.
    assert selector[0]["selected"] is True
    assert selector[0]["method"] == uistate.SELECT_METHOD
    assert selector[0]["params"] == {"pr": "github.com/o/r#9"}
    other = next(b for b in blocks if b.get("kind") == "section" and b.get("title") == "Other repos (1)")
    assert other["collapsed"] is True
    assert other["children"][0]["value"] == "no open PR"


def test_pane_ends_with_a_refresh_action():
    blocks = _pane(uistate.snapshot_ui_state_params(_snapshot(_session())))["payload"]["blocks"]
    action = blocks[-1]
    assert action["kind"] == "action"
    assert action["method"] == "github.refresh"
    assert action["label"] == "Refresh"


def test_pane_footer_carries_freshness_and_the_selected_verdict(monkeypatch):
    # Freshness lives in the pinned footer, not a block, so it stays visible while
    # the block list scrolls.
    _set_tz(monkeypatch, "UTC")
    session = _session(repos=[_repo(pulls=[_rich_pull(review="approved")])])
    session["freshness"] = {"refreshed_at": "2026-06-29T14:32:10Z", "stale": False}
    payload = _pane(uistate.snapshot_ui_state_params(_auth_snapshot(session)))["payload"]
    assert payload["footer"] == {
        "text": "refreshed 14:32",
        "icon": "refresh-cw",
        "value": "ready",
        "tone": "success",
    }
    assert payload["blocks"][-1]["method"] == "github.refresh"


def test_pane_footer_omits_verdict_for_stack_only_selection(monkeypatch):
    _set_tz(monkeypatch, "UTC")
    stack_only = _rich_pull(review="approved")
    stack_only.update(number=2, stack_only=True, url="https://github.com/o/r/pull/2")
    session = _session(repos=[_repo(pulls=[stack_only])])
    session["freshness"] = {"refreshed_at": "2026-06-29T14:32:10Z", "stale": False}

    payload = _pane(uistate.snapshot_ui_state_params(_auth_snapshot(session)))["payload"]

    assert payload["footer"] == {"text": "refreshed 14:32", "icon": "refresh-cw"}


def test_pane_footer_marks_stale_freshness(monkeypatch):
    _set_tz(monkeypatch, "UTC")
    session = _session(repos=[_repo()])
    session["freshness"] = {"refreshed_at": "2026-06-29T14:20:03Z", "stale": True}
    payload = _pane(uistate.snapshot_ui_state_params(_snapshot(session)))["payload"]
    # No PR in this session, so the footer carries only the refresh half.
    assert payload["footer"] == {"text": "last good refresh 14:20", "icon": "clock"}


def test_format_refreshed_at_converts_utc_to_local(monkeypatch):
    # 14:32 UTC is 10:32 in America/New_York (EDT, UTC-4) on this date.
    _set_tz(monkeypatch, "America/New_York")
    assert uistate._format_refreshed_at("2026-06-29T14:32:10Z") == "10:32"


def test_format_refreshed_at_treats_naive_stamp_as_utc(monkeypatch):
    _set_tz(monkeypatch, "America/New_York")
    assert uistate._format_refreshed_at("2026-06-29T14:32:10") == "10:32"


def test_format_refreshed_at_rejects_garbage():
    assert uistate._format_refreshed_at("not-a-timestamp") is None
    assert uistate._format_refreshed_at(None) is None


def test_pane_omits_freshness_without_timestamp():
    session = _session(repos=[_repo()])
    session["freshness"] = {"stale": False}
    payload = _pane(uistate.snapshot_ui_state_params(_snapshot(session)))["payload"]
    # Nothing to pin: no timestamp and no PR verdict, so no footer at all.
    assert "footer" not in payload
    assert payload["blocks"][-1]["method"] == "github.refresh"


def test_pane_payload_carries_title_and_default_location():
    pane = _pane(uistate.snapshot_ui_state_params(_snapshot(_session())))
    assert pane["payload"]["title"] == "GitHub"
    assert pane["payload"]["default_location"] == "right"
    # No per-pane icon: the manifest's icon_asset/icon (api_version 7) is the
    # plugin's identity, and always wins in the activity bar/dock tab.
    assert "icon" not in pane["payload"]


def test_empty_snapshot_yields_no_pushes():
    assert uistate.snapshot_ui_state_params({}) == []


def test_empty_sessions_snapshot_emits_sort_key_only():
    params = uistate.snapshot_ui_state_params({"sessions": []})
    assert params == _global_params()


def test_session_without_id_is_skipped():
    params = uistate.snapshot_ui_state_params(_snapshot(_session(session_id=None)))
    assert params == _global_params()


# --- rich (token) rendering ---


def _rich_pull(  # noqa: PLR0913, PLR0917
    state="OPEN", merged=False, review="approved", checks=None, comments=None, merge_state=None, draft=False
):
    number = 5
    return {
        "number": number,
        "url": f"https://github.com/o/r/pull/{number}",
        "title": "T",
        "state": state,
        "draft": draft,
        "merged": merged,
        "merge_state": merge_state,
        "review_state": review,
        "checks": checks,
        "comments": comments or {"unresolved": 0, "items": []},
    }


def _auth_snapshot(*sessions, present=True):
    return {"sessions": list(sessions), "version": 2, "auth": {"github.com": {"present": present}}}


def test_merged_pr_uses_purple_color_and_is_omitted_from_badge():
    session = _session(repos=[_repo(name="a", pulls=[_rich_pull(state="MERGED", merged=True)])])
    params = uistate.snapshot_ui_state_params(_auth_snapshot(session))
    # Badge: merged-only repo contributes no actionable badge.
    assert _badge(params)["payload"]["items"] == []
    # Pane: the selector row is purple with the merge icon.
    head = _rows(_pane(params)["payload"]["blocks"])[0]
    assert head["icon"] == "git-merge"
    assert head["color"] == uistate.MERGED_COLOR
    assert head["prefix"] == "#5"


def test_merged_pr_suppresses_review_checks_and_comments():
    # A merged PR is terminal: the headline says MERGED, but its historical
    # review/CI/comment data must NOT render as active badges/sections.
    checks = {"state": "failing", "runs": [{"name": "test", "state": "failing", "url": "https://ci/1"}]}
    comments = {
        "unresolved": 1,
        "items": [{"author": "al", "body": "fix", "path": "a.py", "line": 2, "url": "https://c/1", "resolved": False}],
    }
    pull = _rich_pull(state="MERGED", merged=True, review="changes-requested", checks=checks, comments=comments)
    blocks = _pane(uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=[_repo(pulls=[pull])]))))["payload"][
        "blocks"
    ]
    # The selector still lists it, and its verdict says merged.
    assert _rows(blocks)[0]["icon"] == "git-merge"
    callout = next(b for b in blocks if b.get("kind") == "callout")
    assert callout["title"] == "Merged"
    # No Review or Checks card, and no unresolved comments: all of it is history.
    titles = {b.get("title") for b in blocks if b.get("kind") == "section"}
    assert "Review" not in titles
    assert "Checks" not in titles
    assert not [b for b in blocks if b.get("kind") == "comment"]


def test_pane_renders_review_checks_and_comments():
    checks = {"state": "failing", "runs": [{"name": "test", "state": "failing", "url": "https://ci/1"}]}
    comments = {
        "unresolved": 1,
        "items": [{"author": "al", "body": "fix", "path": "a.py", "line": 2, "url": "https://c/1", "resolved": False}],
    }
    pull = _rich_pull(review="changes-requested", checks=checks, comments=comments)
    blocks = _pane(uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=[_repo(pulls=[pull])]))))["payload"][
        "blocks"
    ]
    sections = [b for b in blocks if b.get("kind") == "section"]
    # No per-reviewer data here, so the Review card degrades to the aggregate state.
    review = next(s for s in sections if s.get("title") == "Review")
    assert review["value"] == "changes requested"
    assert review["value_tone"] == "danger"
    checks_section = next(s for s in sections if s.get("title") == "Checks")
    assert checks_section["children"][0]["label"] == "test"
    assert checks_section["badges"] == [{"text": "1 failing", "tone": "danger"}]
    assert checks_section["scroll"] is True
    # The blocking reason leads the pane as a callout with an inert button.
    callout = next(b for b in blocks if b.get("kind") == "callout")
    assert callout["title"] == "Changes requested"
    assert callout["tone"] == "danger"
    assert callout["actions"][0]["disabled"] is True
    # The count pills carry the rollup state now, so the title needs no icon/tone.
    assert checks_section["children"][0]["tone"] == "danger"
    assert "icon" not in checks_section
    comments_section = next(s for s in sections if s.get("title", "").startswith("Unresolved comments"))
    comment = comments_section["children"][0]
    assert comment["kind"] == "comment"
    assert comment["author"] == "al"
    assert comment["href"] == "https://c/1"
    # The Checks card no longer folds as a whole (only its passing group does), so
    # a failing check can never be hidden behind a collapsed header. The comments
    # section still folds, and stays open because there are unresolved comments.
    assert "collapsible" not in checks_section
    assert comments_section["collapsible"] is True
    assert "collapsed" not in comments_section


@pytest.mark.parametrize("unresolved", [3, 0])
def test_capped_comments_section_says_how_many_threads_were_read(unresolved):
    pull = _rich_pull(comments={"unresolved": unresolved, "items": [], "read": 500})
    blocks = _pane(uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=[_repo(pulls=[pull])]))))["payload"][
        "blocks"
    ]
    titles = [b.get("title") for b in blocks if b.get("kind") == "section"]
    assert f"Unresolved comments: {unresolved} in the first 500 threads" in titles


@pytest.mark.parametrize(
    ("unresolved", "checks", "title"),
    [
        (0, None, "Ready to merge"),
        (0, {"state": "succeeded", "runs": [{"name": "t", "state": "succeeded", "url": "u"}]}, "Ready to merge"),
        (3, None, "3 unresolved comments"),
    ],
)
def test_capped_verdict_says_how_many_threads_were_read(unresolved, checks, title):
    pull = _rich_pull(comments={"unresolved": unresolved, "items": [], "read": 500}, checks=checks)
    callout = _callout([_repo(pulls=[pull])])
    assert callout["title"] == title
    assert "Only the first 500 review threads were read." in callout["detail"]


def test_selection_points_the_detail_at_the_chosen_pr_and_survives_nothing_else():
    a = _rich_pull(review="approved")
    a["number"] = 1
    b = _rich_pull(review="changes-requested")
    b["number"] = 2
    session = _session(repos=[_repo(pulls=[a, b])])
    snapshot = _auth_snapshot(session)

    # Default: the most-actionable PR (changes-requested outranks approved).
    default_pane = _pane(uistate.snapshot_ui_state_params(snapshot))["payload"]
    assert next(x for x in default_pane["blocks"] if x.get("kind") == "callout")["title"] == "Changes requested"

    # Choosing the other PR re-points the detail without touching the selector order.
    chosen = _pane(uistate.snapshot_ui_state_params(snapshot, selected={"s1": "github.com/o/r#1"}))["payload"]
    assert next(x for x in chosen["blocks"] if x.get("kind") == "callout")["title"] == "Ready to merge"
    selector = chosen["blocks"][0]["children"]
    assert [r["params"]["pr"] for r in selector] == ["github.com/o/r#2", "github.com/o/r#1"]
    assert [r["selected"] for r in selector] == [False, True]

    # A key naming a PR that is no longer in the snapshot falls back to the top of
    # the list rather than stranding the pane on a dead selection.
    stale = _pane(uistate.snapshot_ui_state_params(snapshot, selected={"s1": "github.com/o/r#999"}))["payload"]
    assert stale["blocks"][0]["children"][0]["selected"] is True


def test_review_card_lists_each_reviewer_with_initials():
    pull = _rich_pull(review="changes-requested")
    pull["reviewers"] = [
        {"name": "Nate Brake", "state": "approved"},
        {"name": "njbrake", "state": "changes-requested"},
    ]
    pull["review_summary"] = "changes requested"
    blocks = _pane(uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=[_repo(pulls=[pull])]))))["payload"][
        "blocks"
    ]
    review = next(b for b in blocks if b.get("kind") == "section" and b.get("title") == "Review")
    assert review["value"] == "changes requested"
    assert [(r["avatar"], r["label"], r["value"]) for r in review["children"]] == [
        ("NB", "Nate Brake", "approved"),
        ("NJ", "njbrake", "changes requested"),
    ]


def test_diff_and_linked_issues_share_a_columns_row():
    pull = _rich_pull(review="approved")
    pull["diff"] = {"added": 842, "removed": 317, "files": 18}
    pull["issues"] = [{"number": 3180, "title": "Stale daemon", "url": "https://gh/i/3180", "state": "open"}]
    blocks = _pane(uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=[_repo(pulls=[pull])]))))["payload"][
        "blocks"
    ]
    columns = next(b for b in blocks if b.get("kind") == "columns")
    diff, linked = columns["children"]
    assert diff["badges"] == [{"text": "+842", "tone": "success"}, {"text": "-317", "tone": "danger"}]
    bar = diff["children"][0]
    assert bar["kind"] == "bar"
    assert [s["value"] for s in bar["segments"]] == [842, 317]
    assert bar["caption"] == "18 files"
    assert linked["children"][0]["prefix"] == "#3180"
    assert linked["children"][0]["href"] == "https://gh/i/3180"

    # With no linked issues the Diff card is the lone column, so it spans the pane.
    pull["issues"] = []
    solo = _pane(uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=[_repo(pulls=[pull])]))))["payload"][
        "blocks"
    ]
    assert len(next(b for b in solo if b.get("kind") == "columns")["children"]) == 1


def test_activity_card_renders_timeline_rows_newest_first(monkeypatch):
    _set_tz(monkeypatch, "UTC")
    pull = _rich_pull(review="approved")
    pull["timeline"] = [
        {"kind": "commit", "text": "njbrake pushed 4f9a1c2", "at": "2026-06-29T12:04:00Z"},
        {"kind": "comment", "text": "seluj78 commented", "at": "2026-06-29T11:52:00Z"},
    ]
    blocks = _pane(uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=[_repo(pulls=[pull])]))))["payload"][
        "blocks"
    ]
    activity = next(b for b in blocks if b.get("kind") == "section" and b.get("title") == "Activity")
    assert [(r["label"], r["value"]) for r in activity["children"]] == [
        ("njbrake pushed 4f9a1c2", "12:04"),
        ("seluj78 commented", "11:52"),
    ]


def test_column_shows_pushed_since_review_as_info_not_attention():
    payload = _column_payload([_repo(pulls=[_rich_pull(review="changes-pushed")])])
    assert payload["text"] == "pushed since review"
    assert payload["tone"] == "info"
    assert payload["sort_value"] == uistate._ATTENTION_VISUAL["changes-pushed"][0]
    # Ranks below a live "changes requested" and above "awaiting review".
    assert (
        uistate._ATTENTION_VISUAL["changes-requested"][0]
        < uistate._ATTENTION_VISUAL["changes-pushed"][0]
        < uistate._ATTENTION_VISUAL["awaiting-review"][0]
    )


def test_merge_verdict_ladder_orders_blockers_by_who_can_clear_them():
    # One case per rung, so the precedence between them is pinned in one place.
    running = {"state": "running", "runs": [{"name": "Cargo Test", "state": "running"}]}
    failing = {"state": "failing", "runs": [{"name": "Clippy", "state": "failing"}]}
    unresolved = {"unresolved": 2, "items": [{"author": "a", "body": "x", "resolved": False}]}
    cases = [
        (_rich_pull(draft=True, merge_state="conflicts"), "Draft", "draft"),
        (_rich_pull(review="approved", merge_state="conflicts"), "Conflicts with base", "conflicts"),
        (_rich_pull(review="changes-requested", checks=failing), "Changes requested", "changes requested"),
        (_rich_pull(review="changes-pushed", checks=failing), "Awaiting re-review", "pushed since review"),
        (_rich_pull(review="approved", checks=failing), "1 check failing", "blocked"),
        (_rich_pull(review="approved", checks=running), "1 check running", "in progress"),
        (_rich_pull(review="approved", comments=unresolved), "2 unresolved comments", "unresolved"),
        (_rich_pull(review="approved"), "Ready to merge", "ready"),
        (_rich_pull(review="waiting"), "Awaiting review", "awaiting review"),
    ]
    for pull, title, short in cases:
        verdict = uistate._merge_verdict(pull)
        assert verdict["title"] == title, pull
        assert verdict["short"] == short, pull
    # Only the ready rung offers a live affordance, and it is a link out.
    assert uistate._merge_verdict(_rich_pull(review="approved"))["ready"] is True


def test_passing_checks_fold_into_a_collapsed_group():
    checks = {
        "state": "succeeded",
        "runs": [
            {"name": "test", "state": "succeeded", "duration": "48s"},
            {"name": "close-stale", "state": "succeeded", "skipped": True},
        ],
    }
    pull = _rich_pull(review="approved", checks=checks, comments={"unresolved": 0, "items": []})
    blocks = _pane(uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=[_repo(pulls=[pull])]))))["payload"][
        "blocks"
    ]
    checks_section = next(b for b in blocks if b.get("kind") == "section" and b.get("title") == "Checks")
    # The card itself stays open; the passes fold into a nested group so the
    # attention rows (none here) would sit above them.
    assert "collapsed" not in checks_section
    group = checks_section["children"][0]
    assert group["title"] == "1 check passing"
    assert group["collapsed"] is True
    assert group["children"][0] == {"kind": "row", "label": "test", "mono": True, "value": "48s"}
    # A skipped run counts as passing for the rollup but is listed apart from it.
    assert checks_section["children"][1]["label"] == "1 skipped"
    assert checks_section["badges"] == [
        {"text": "1 passing", "tone": "success"},
        {"text": "1 skipped", "tone": "neutral"},
    ]


def test_pane_keeps_no_pr_repos_direct_when_nothing_is_actionable():
    blocks = _pane(uistate.snapshot_ui_state_params(_snapshot(_session(repos=[_repo(name="a"), _repo(name="b")]))))[
        "payload"
    ]["blocks"]
    rows = _rows(blocks)
    assert [r["label"] for r in rows] == ["a", "b"]
    assert not [b for b in blocks if b.get("title") == "Repos without open PRs (2)"]


def test_pane_selector_ranks_open_prs_above_merged_ones():
    session = _session(
        repos=[
            _repo(
                name="merged",
                repo="o/merged",
                pulls=[{**_rich_pull(state="MERGED", merged=True), "url": "https://github.com/o/merged/pull/5"}],
            ),
            _repo(name="open", repo="o/open", pulls=[{**_pull(number=1), "url": "https://github.com/o/open/pull/1"}]),
        ]
    )
    blocks = _pane(uistate.snapshot_ui_state_params(_auth_snapshot(session)))["payload"]["blocks"]
    selector = blocks[0]["children"]
    # The open PR outranks the merged one and is what the pane details by default.
    assert [r["params"]["pr"] for r in selector] == ["github.com/o/open#1", "github.com/o/merged#5"]
    assert selector[0]["selected"] is True
    assert selector[1]["selected"] is False


def test_required_rollup_keeps_optional_failure_visible():
    checks = {
        "state": "succeeded",
        "runs": [
            {"name": "required-build", "state": "succeeded", "required": True},
            {"name": "optional-lint", "state": "failing", "required": False},
        ],
    }
    pull = _rich_pull(review="approved", checks=checks, comments={"unresolved": 0, "items": []})
    blocks = _pane(uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=[_repo(pulls=[pull])]))))["payload"][
        "blocks"
    ]
    checks_section = next(b for b in blocks if b.get("kind") == "section" and b.get("title") == "Checks")
    assert "collapsed" not in checks_section
    # The optional failure is an attention row, listed outright above the fold.
    failing = checks_section["children"][0]
    assert failing["label"] == "optional-lint"
    assert failing["tone"] == "danger"
    # The required pass folds into the passing group.
    group = checks_section["children"][1]
    assert group["title"] == "1 check passing"
    assert group["children"][0]["label"] == "required-build"


def test_check_row_sublabel_is_built_from_the_parts_it_has():
    # A StatusContext has no workflow group and no duration, so a required external
    # check has nothing to append the marker to. It must still say "required", and
    # must never ship an empty sublabel where the host expects a value or nothing.
    cases = [
        (
            {"name": "c", "state": "failing", "group": "Lint", "duration": "4s", "required": True},
            "Lint · 4s · required",
        ),
        ({"name": "c", "state": "failing", "group": "Lint", "duration": "4s", "required": False}, "Lint · 4s"),
        ({"name": "c", "state": "failing", "required": True}, "required"),
        ({"name": "c", "state": "failing", "duration": "4s", "required": True}, "4s · required"),
    ]
    for run, expected in cases:
        assert uistate._check_row(run, compact=False)["sublabel"] == expected, run
    # Nothing to say: no sublabel key at all, rather than an empty string.
    bare = uistate._check_row({"name": "c", "state": "failing", "required": False}, compact=False)
    assert "sublabel" not in bare


def test_pane_payload_stays_under_host_size_cap():
    # Detailing one selected PR bounds the pane by construction, but a single
    # pathological block (a review with hundreds of long comments) can still blow
    # the 64KB/entry host cap. It must be trimmed to fit, with the refresh action
    # and a truncation note surviving, rather than rejected and the pane blanked.
    many_comments = {
        "unresolved": 400,
        "items": [
            {"author": "a", "body": "x" * 2000, "path": f"p{i}.py", "line": i, "resolved": False} for i in range(400)
        ],
    }
    repos = [_repo(name=f"r{i}", repo=f"o/r{i}", pulls=[_rich_pull(comments=many_comments)]) for i in range(4)]
    pane = _pane(uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=repos))))
    blocks = pane["payload"]["blocks"]
    assert len(json.dumps(blocks)) <= uistate._PANE_BUDGET + 200  # under cap (+ truncation note slack)
    assert blocks[-1]["method"] == "github.refresh"
    assert any(b.get("text", "").startswith("more not shown") for b in blocks)


def test_no_token_note_shown_only_when_a_github_repo_exists():
    # github repo + no token -> a warn note banner.
    with_repo = uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=[_repo()]), present=False))
    notes = [b for b in _pane(with_repo)["payload"]["blocks"] if b.get("kind") == "note" and b.get("tone") == "warn"]
    assert len(notes) == 1
    # no github repo -> no nag.
    no_repo = uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=[_repo(repo=None)]), present=False))
    assert not [b for b in _pane(no_repo)["payload"]["blocks"] if b.get("kind") == "note" and b.get("tone") == "warn"]


# --- attention status in session rows (#36): badge + row-column ---


def _badge_items_for(repos, sid="s1", **kwargs):
    params = uistate.snapshot_ui_state_params(_auth_snapshot(_session(session_id=sid, repos=repos)), **kwargs)
    return _badge(params, sid)["payload"]["items"]


def _column_payload(repos, sid="s1"):
    params = uistate.snapshot_ui_state_params(_auth_snapshot(_session(session_id=sid, repos=repos)))
    return _column(params, sid)["payload"]


def test_each_session_gets_a_row_column():
    params = uistate.snapshot_ui_state_params(_snapshot(_session("s1"), _session("s2")))
    cols = {p["session_id"] for p in params if p["slot"] == "row-column"}
    assert cols == {"s1", "s2"}


def test_snapshot_emits_global_sort_key():
    params = uistate.snapshot_ui_state_params(_snapshot(_session()))
    assert _sort_key(params) == {
        "slot": uistate.SORT_KEY_SLOT[0],
        "id": uistate.SORT_KEY_SLOT[1],
        "payload": uistate.SORT_KEY_PAYLOAD,
    }


def test_stack_only_pulls_stay_in_pane_navigation_not_session_status():
    checked_out = _rich_pull(review="approved")
    checked_out["number"] = 1
    stack_only = _rich_pull(review="changes-requested")
    stack_only.update(number=2, stack_only=True, url="https://github.com/o/r/pull/2")
    checked_out["stack"] = [
        {"number": 1, "state": "open", "mergeable_state": "clean"},
        {"number": 2, "state": "open", "mergeable_state": "clean"},
    ]
    repo = _repo(pulls=[checked_out, stack_only])

    params = uistate.snapshot_ui_state_params(
        _auth_snapshot(_session(repos=[repo])), selected={"s1": "github.com/o/r#1"}
    )
    assert uistate._open_pulls(repo) == [checked_out]
    items = _badge(params)["payload"]["items"]
    assert all(item.get("href") != stack_only["url"] for item in items)
    column = _column(params)["payload"]
    assert "PR #1" in column["tooltip"]
    assert "PR #2" not in column["tooltip"]
    stack = next(block for block in _pane(params)["payload"]["blocks"] if block.get("title") == "Stack · PR 1 of 2")
    assert [row["params"]["pr"] for row in stack["children"][1:]] == ["github.com/o/r#1", "github.com/o/r#2"]


def test_session_pull_selection_deduplicates_stack_only_copy_and_keeps_stack():
    real = _rich_pull(review="approved")
    real.update(number=2, url="https://github.com/o/r/pull/2")
    stack_only = _rich_pull(review="changes-requested")
    stack_only.update(number=2, stack_only=True, url=real["url"])
    stack = [
        {"number": 1, "state": "open", "mergeable_state": "clean"},
        {"number": 2, "state": "open", "mergeable_state": "clean"},
    ]
    stack_only["stack"] = stack
    real_repo = _repo(name="checkout", pulls=[real])
    stack_repo = _repo(name="stack", pulls=[stack_only])

    selected = uistate._session_pulls([real_repo, stack_repo])
    assert len(selected) == 1
    selected_repo, selected_pull = selected[0]
    assert selected_repo is real_repo
    assert selected_pull["review_state"] == "approved"
    assert selected_pull["stack"] == stack

    params = uistate.snapshot_ui_state_params(
        _auth_snapshot(_session(repos=[real_repo, stack_repo])),
        selected={"s1": "github.com/o/r#2"},
    )
    blocks = _pane(params)["payload"]["blocks"]
    assert any(block.get("title") == "Stack · PR 2 of 2" for block in blocks)
    assert not any(block.get("kind") == "note" for block in blocks)


def test_badge_emits_affordance_then_only_the_top_state_chip():
    checks = {"state": "failing", "runs": [{"name": "t", "state": "failing"}]}
    comments = {"unresolved": 3, "items": [{"author": "a", "body": "x", "resolved": False}]}
    items = _badge_items_for([_repo(pulls=[_rich_pull(review="changes-requested", checks=checks, comments=comments)])])
    # The affordance, then only the winning signal: changes requested outranks
    # failing CI and unresolved comments, which would otherwise triple the strip.
    assert [i["icon"] for i in items] == ["git-pull-request-arrow", "circle-x"]
    assert [i["tone"] for i in items] == ["success", "danger"]
    assert all(i["href"] == "https://github.com/o/r/pull/5" for i in items)


def test_badge_healthy_pr_has_no_comment_chip():
    checks = {"state": "succeeded", "runs": [{"name": "t", "state": "succeeded"}]}
    items = _badge_items_for([_repo(pulls=[_rich_pull(review="approved", checks=checks)])])
    # The affordance + the approval; passing CI adds no chip of its own.
    assert [i["icon"] for i in items] == ["git-pull-request-arrow", "badge-check"]
    assert "message-square" not in [i["icon"] for i in items]


def test_badge_no_token_pr_is_chip_only():
    # No rich fields -> the PR chip alone, no review/CI/comment noise.
    items = _badge_items_for([_repo(pulls=[_pull()])])
    assert [i["icon"] for i in items] == ["git-pull-request-arrow"]


def test_badge_draft_is_chip_only_no_rich_chips():
    checks = {"state": "failing", "runs": []}
    pull = _rich_pull(review="changes-requested", checks=checks)
    pull["draft"] = True
    items = _badge_items_for([_repo(pulls=[pull])], dense_glyphs=True)
    assert [i["icon"] for i in items] == ["git-pull-request-draft"]
    assert items[0]["tone"] == "warn"
    assert items[0]["text"] == "◌"
    # Default (dense off): the draft chip carries no mark, exactly as main ships it.
    default = _badge_items_for([_repo(pulls=[pull])])
    assert [i["icon"] for i in default] == ["git-pull-request-draft"]
    assert "text" not in default[0]


def test_badge_concatenates_chips_across_repos():
    checks = {"state": "failing", "runs": []}
    repos = [
        _repo(name="a", repo="o/a", pulls=[_rich_pull(review="approved")]),
        _repo(name="b", repo="o/b", pulls=[_rich_pull(review="approved", checks=checks)]),
    ]
    icons = [i["icon"] for i in _badge_items_for(repos)]
    # a: PR + approved ; b: PR + failing CI (which outranks the approval).
    assert icons == ["git-pull-request-arrow", "badge-check", "git-pull-request-arrow", "circle-x"]


# --- author vs reviewer glyphs ---


def _reviewer_pull(**kwargs):
    pull = _rich_pull(**kwargs)
    pull["viewer_role"] = "reviewer"
    pull["viewer_review_requested"] = True
    return pull


def _selector_row(pull):
    blocks = _pane(uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=[_repo(pulls=[pull])]))))["payload"][
        "blocks"
    ]
    return _rows(blocks)[0]


def test_reviewer_pr_gets_the_plain_glyph_and_an_eye_for_its_open_request():
    # A PR the viewer is reviewing: plain PR glyph in info (not their own branch),
    # then an eye because the outstanding review is theirs to give.
    items = _badge_items_for([_repo(pulls=[_reviewer_pull(review="waiting")])])
    assert [i["icon"] for i in items] == ["git-pull-request", "eye"]
    assert [i["tone"] for i in items] == ["info", "warn"]
    assert "(reviewing)" in items[0]["tooltip"]
    assert items[1]["tooltip"].endswith("(awaiting your review)")


def test_reviewer_without_an_outstanding_request_keeps_the_shared_clock():
    # A dismissed review makes the viewer a reviewer without asking for anything:
    # the shared "awaiting review" clock stands, the eye would claim their move.
    pull = _reviewer_pull(review="waiting")
    pull["viewer_review_requested"] = False
    pull["viewer_review"] = "pending"
    items = _badge_items_for([_repo(pulls=[pull])])
    assert [i["icon"] for i in items] == ["git-pull-request", "clock"]
    assert items[1]["tone"] == "neutral"
    assert items[1]["tooltip"].endswith("(awaiting review)")


def test_authored_pr_keeps_the_arrow_and_the_waiting_clock():
    pull = _rich_pull(review="waiting")
    pull["viewer_role"] = "author"
    items = _badge_items_for([_repo(pulls=[pull])])
    assert [i["icon"] for i in items] == ["git-pull-request-arrow", "clock"]
    assert [i["tone"] for i in items] == ["success", "neutral"]
    assert items[1]["tooltip"].endswith("(awaiting review)")


def test_reviewer_review_already_submitted_is_credited_to_them():
    # Nothing is asked of them any more, so their submitted position is the signal.
    pull = _reviewer_pull(review="approved")
    pull["viewer_review"] = "approved"
    pull["viewer_review_requested"] = False
    items = _badge_items_for([_repo(pulls=[pull])])
    assert items[1]["icon"] == "badge-check"
    assert items[1]["tooltip"].endswith("(approved by you)")


def test_reviewer_asked_again_after_reviewing_gets_the_eye():
    # They submitted a position, but GitHub is asking again: the new request is
    # their work, so the eye outranks crediting the earlier review.
    pull = _reviewer_pull(review="approved")
    pull["viewer_review"] = "approved"
    items = _badge_items_for([_repo(pulls=[pull])])
    assert items[1]["icon"] == "eye"
    assert items[1]["tooltip"].endswith("(awaiting your review)")


def test_reviewer_request_owns_its_rank_and_dense_mark():
    # The eye is a rung of the ladder, so the rank the sidebar sorts on and the mark
    # the terminal paints name the request, not the PR's aggregate "approved".
    pull = _reviewer_pull(review="approved")
    pull["viewer_review"] = "approved"
    items = _badge_items_for([_repo(pulls=[pull])], dense_glyphs=True)
    assert [i["icon"] for i in items] == ["git-pull-request", "eye"]
    assert items[1]["text"] == uistate._YOUR_REVIEW_GLYPH
    params = uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=[_repo(pulls=[pull])])))
    cell = _column(params, "s1")["payload"]
    assert cell["text"] == "awaiting your review"
    assert cell["sort_value"] == uistate._ATTENTION_VISUAL["awaiting-your-review"][0]
    assert cell["sort_value"] < uistate._ATTENTION_VISUAL["approved"][0]


def test_reviewer_request_outranks_ci_and_unresolved_comments():
    # Only a blocker outranks the viewer's own request: red or unfinished CI and
    # unresolved comments do not hide the one glyph they can act on.
    checks = {"state": "failing", "runs": []}
    comments = {"unresolved": 2, "items": []}
    pull = _reviewer_pull(review="waiting", checks=checks, comments=comments)
    items = _badge_items_for([_repo(pulls=[pull])])
    assert [i["icon"] for i in items] == ["git-pull-request", "eye"]
    row = _selector_row(pull)
    assert [(b["icon"], b["tooltip"]) for b in row["badges"]] == [("eye", "awaiting your review")]


def test_reviewer_open_request_never_hides_another_reviewers_blocker():
    # A pending request of the reviewer's own does not mask a changes-requested
    # decision someone else made: the danger chip still wins.
    items = _badge_items_for([_repo(pulls=[_reviewer_pull(review="changes-requested")])])
    assert [i["icon"] for i in items] == ["git-pull-request", "circle-x"]
    assert items[1]["tone"] == "danger"


def test_selector_row_glyphs_follow_the_viewer_role():
    authored = _rich_pull(review="waiting")
    authored["viewer_role"] = "author"
    row = _selector_row(authored)
    assert (row["icon"], row["tone"]) == ("git-pull-request-arrow", "success")
    assert [(b["icon"], b["tone"], b["tooltip"]) for b in row["badges"]] == [("clock", "neutral", "awaiting review")]
    row = _selector_row(_reviewer_pull(review="waiting"))
    assert (row["icon"], row["tone"]) == ("git-pull-request", "info")
    assert [(b["icon"], b["tone"], b["tooltip"]) for b in row["badges"]] == [("eye", "warn", "awaiting your review")]


def test_badge_chips_use_single_character_marks():
    # One mark per chip, colored by tone, and only with dense_row_badge_glyphs on:
    # the terminal row paints `text` where it paints no icons, and the web chip
    # paints the mark beside its `icon` (the shape the Linear plugin's row badge
    # ships). No PR number and no words in the row; the tooltip keeps the full line.
    checks = {"state": "failing", "runs": []}
    comments = {"unresolved": 2, "items": [{"author": "a", "body": "x", "resolved": False}]}
    items = _badge_items_for(
        [_repo(name="a", pulls=[_rich_pull(review="changes-requested", checks=checks, comments=comments)])],
        dense_glyphs=True,
    )
    # The affordance plus the one winning signal (changes requested outranks the
    # failing CI and the unresolved comment, so they add no chip of their own).
    assert [i["text"] for i in items] == ["⇄", "✗"]
    assert all(len(i["text"]) == 1 for i in items)
    assert all(not i["text"].isdigit() for i in items)
    assert items[0]["tooltip"] == "a: PR #5 T"
    assert "changes requested" in items[1]["tooltip"]


def test_badge_dense_marks_cover_queue_conflict_and_error():
    # Queue, conflict and repo-error chips each carry their own mark in dense mode;
    # the error chip is the only one on a failed repo.
    queue = {"state": "queued", "position": 2}
    conflicted = _rich_pull(review="approved")
    conflicted["merge_state"] = "conflicts"
    conflicted["merge_queue"] = queue
    marks = [i["text"] for i in _badge_items_for([_repo(pulls=[conflicted])], dense_glyphs=True)]
    # The queue wins over the (stale, mid-merge) conflict signal.
    assert marks[:2] == ["⇄", "⇉"]
    assert [i["text"] for i in _badge_items_for([_repo(error={"hint": "boom"})], dense_glyphs=True)] == ["!"]


def test_dense_row_column_drops_words_but_keeps_sort_and_filters():
    # Dense mode clears the row-column words; the sort scalar and the facet values
    # survive so the sidebar can still sort and filter a row with no text.
    checks = {"state": "failing", "runs": []}
    repos = [_repo(pulls=[_rich_pull(review="changes-requested", checks=checks)])]
    params = uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=repos)), dense_glyphs=True)
    cell = _column(params, "s1")["payload"]
    assert cell["text"] == ""
    assert cell["sort_value"] == uistate._ATTENTION_VISUAL["changes-requested"][0]
    assert cell["filter_values"] == ["ci:failing", "pr:open", "review:changes-requested"]


def test_badge_payload_is_web_identical_by_default():
    # The dense marks are opt-in, so by default a chip is exactly what main ships:
    # icon, tone, tooltip and href, no text.
    items = _badge_items_for([_repo(name="a", pulls=[_rich_pull(review="approved")])])
    assert items
    for item in items:
        assert set(item) <= {"icon", "tone", "href", "tooltip"}
        assert "text" not in item


def test_glyph_tables_cover_every_visual_state():
    # A state with no glyph would fall back to a mark; the tables are pinned to the
    # visual ones so a new review/CI state cannot silently lose its mark.
    assert set(uistate._REVIEW_GLYPH) == set(uistate._REVIEW_VISUAL)
    assert set(uistate._CHECK_GLYPH) == set(uistate._CHECK_VISUAL)
    marks = (
        uistate._PR_GLYPH,
        uistate._DRAFT_GLYPH,
        uistate._QUEUE_GLYPH,
        uistate._CONFLICT_GLYPH,
        uistate._COMMENT_GLYPH,
        uistate._ERROR_GLYPH,
        # The viewer's own request lives outside the tables, so it has to be named
        # here explicitly: left out, an Ambiguous-width mark slipped through.
        uistate._YOUR_REVIEW_GLYPH,
        *uistate._REVIEW_GLYPH.values(),
        *uistate._CHECK_GLYPH.values(),
    )
    # No two chips share a mark: the row paints text plus tone only, so with a chip
    # category toggled off a lone mark has to name its own state.
    assert len(set(marks)) == len(marks)
    # Each is one narrow cell, so a mark cannot turn a row into words or break the
    # alignment in a double-width locale (Ambiguous width renders two cells there).
    for mark in marks:
        assert len(mark) == 1
        assert unicodedata.east_asian_width(mark) in {"N", "Na", "H"}, mark


def test_badge_chip_tooltips_name_repo_and_state():
    checks = {"state": "failing", "runs": []}
    items = _badge_items_for([_repo(name="a", pulls=[_rich_pull(review="changes-requested", checks=checks)])])
    tips = [i["tooltip"] for i in items]
    assert len(tips) == 2  # affordance + the one winning signal
    assert tips[0].startswith("a: PR #5")
    assert "changes requested" in tips[1]


def test_badge_chip_tooltip_keeps_the_unresolved_count():
    # The count is the useful part (base rendered "(3 unresolved)"), and the pane
    # selector already shows it: the badge must not fall back to a static label.
    pull = _rich_pull(review="approved", comments={"unresolved": 3, "items": []})
    items = _badge_items_for([_repo(name="a", pulls=[pull])])
    assert items[1]["tooltip"].endswith("(3 unresolved)")


def test_selector_strip_keeps_only_the_most_urgent_glyph():
    checks = {"state": "failing", "runs": []}
    comments = {"unresolved": 2, "items": []}
    row = _selector_row(_rich_pull(review="changes-requested", checks=checks, comments=comments))
    assert [(b["icon"], b["tone"]) for b in row["badges"]] == [("circle-x", "danger")]


def test_selector_strip_counts_unresolved_comments_in_its_one_glyph():
    row = _selector_row(_rich_pull(review="approved", comments={"unresolved": 3, "items": []}))
    assert row["badges"] == [{"icon": "message-square", "tone": "warn", "text": "3", "tooltip": "3 unresolved"}]


# --- chip-visibility settings (#36 follow-up): per-category toggles ---


def _badge_icons_with(repos, chips_on, sid="s1"):
    params = uistate.snapshot_ui_state_params(_auth_snapshot(_session(session_id=sid, repos=repos)), chips_on=chips_on)
    return [i["icon"] for i in _badge(params, sid)["payload"]["items"]]


def _column_with(repos, chips_on, sid="s1"):
    params = uistate.snapshot_ui_state_params(_auth_snapshot(_session(session_id=sid, repos=repos)), chips_on=chips_on)
    return _column(params, sid)["payload"]


def test_ci_toggle_off_hides_ci_chip():
    checks = {"state": "failing", "runs": []}
    repos = [_repo(pulls=[_rich_pull(review="approved", checks=checks)])]
    assert "circle-x" in _badge_icons_with(repos, frozenset({"review", "ci", "comments"}))
    # With CI hidden the approval becomes the winning signal.
    assert _badge_icons_with(repos, frozenset({"review", "comments"})) == ["git-pull-request-arrow", "badge-check"]


def test_review_toggle_off_hides_review_chip():
    repos = [_repo(pulls=[_rich_pull(review="changes-requested")])]
    assert _badge_icons_with(repos, frozenset({"ci", "comments"})) == ["git-pull-request-arrow"]


def test_comments_toggle_off_hides_comment_chip():
    comments = {"unresolved": 2, "items": [{"author": "a", "body": "x", "resolved": False}]}
    repos = [_repo(pulls=[_rich_pull(review="approved", comments=comments)])]
    icons = _badge_icons_with(repos, frozenset({"review", "ci"}))
    assert "message-square" not in icons
    assert icons == ["git-pull-request-arrow", "badge-check"]


def test_column_skips_disabled_category_and_falls_through():
    checks = {"state": "failing", "runs": []}
    repos = [_repo(pulls=[_rich_pull(review="changes-requested", checks=checks)])]
    # review off, ci on: the changes-requested signal is skipped, CI failing wins.
    assert _column_with(repos, frozenset({"ci"}))["text"] == "CI failing"
    # everything off: no rich signal survives, so it degrades to healthy open.
    assert _column_with(repos, frozenset())["text"] == "open PR"


def test_show_column_false_clears_status_text_but_keeps_badge():
    repos = [_repo(pulls=[_rich_pull(review="changes-requested")])]
    params = uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=repos)), show_column=False)
    # The row-column hides words but keeps the sort scalar and the facet values;
    # the badge still has chips.
    assert _column(params)["payload"] == {
        "text": "",
        "sort_value": uistate._ATTENTION_VISUAL["changes-requested"][0],
        "filter_values": ["pr:open", "review:changes-requested"],
    }
    assert _badge(params)["payload"]["items"]


def test_column_summarizes_top_attention_with_text_and_tone():
    payload = _column_payload([_repo(pulls=[_rich_pull(review="changes-requested")])])
    assert payload["text"] == "changes requested"
    assert payload["tone"] == "danger"
    assert "icon" not in payload
    assert "href" not in payload
    assert payload["sort_value"] == uistate._ATTENTION_VISUAL["changes-requested"][0]


def test_column_picks_most_urgent_repo_across_workspace():
    comments = {"unresolved": 1, "items": [{"author": "a", "body": "x", "resolved": False}]}
    repos = [
        _repo(name="a", repo="o/a", pulls=[_rich_pull(review="approved", comments=comments)]),  # unresolved
        _repo(name="b", repo="o/b", pulls=[_rich_pull(review="changes-requested")]),  # outranks
    ]
    assert _column_payload(repos)["text"] == "changes requested"


# --- filter facets: row-column filter_values + global filter-facet entries ---


def test_column_filter_values_union_every_open_pr_across_repos():
    failing = {"state": "failing", "runs": []}
    passing = {"state": "succeeded", "runs": []}
    comments = {"unresolved": 2, "items": [{"author": "a", "body": "x", "resolved": False}]}
    repos = [
        _repo(name="a", repo="o/a", pulls=[_rich_pull(review="approved", checks=passing, comments=comments)]),
        _repo(name="b", repo="o/b", pulls=[_rich_pull(review="changes-requested", checks=failing, draft=True)]),
        # A merged PR is history: its facts never reach the facets.
        _repo(name="c", repo="o/c", pulls=[_rich_pull(state="MERGED", merged=True, review="commented")]),
    ]
    # The text collapses to one winner, but the facets see every open PR, the
    # draft included (a draft still reports the CI/review state its data carries).
    assert _column_payload(repos)["filter_values"] == [
        "ci:failing",
        "ci:passing",
        "comments:unresolved",
        "pr:draft",
        "pr:open",
        "review:approved",
        "review:changes-requested",
    ]


def test_column_filter_values_ignore_chip_toggles():
    checks = {"state": "running", "runs": []}
    repos = [_repo(pulls=[_rich_pull(review="waiting", checks=checks)])]
    # Every chip category off: the text degrades to "open PR", the facts stay.
    payload = _column_with(repos, frozenset())
    assert payload["text"] == "open PR"
    assert payload["filter_values"] == ["ci:running", "pr:open", "review:waiting"]


def test_column_filter_values_include_partially_approved():
    payload = _column_payload([_repo(pulls=[_rich_pull(review="partially-approved")])])
    assert "review:partially-approved" in payload["filter_values"]
    assert "review:approved" not in payload["filter_values"]


def test_column_filter_values_map_unrecognized_ci_state_to_unknown():
    repos = [_repo(pulls=[_rich_pull(review=None, checks={"state": "weird", "runs": []})])]
    assert _column_payload(repos)["filter_values"] == ["ci:unknown", "pr:open"]


def test_column_without_pr_stays_empty_and_error_has_no_filter_values():
    assert _column_payload([_repo()]) == {}
    error = {"kind": "network", "hint": "offline"}
    payload = _column_payload([_repo(error=error)])
    assert payload["text"] == "error"
    assert "filter_values" not in payload


def test_snapshot_emits_global_filter_facets_on_the_status_column():
    params = uistate.snapshot_ui_state_params(_snapshot(_session()))
    facets = [p for p in params if p["slot"] == "filter-facet"]
    assert [f["id"] for f in facets] == [
        "github_ci",
        "github_review",
        "github_pr",
        "github_comments",
        "github_conflicts",
        "github_queue",
    ]
    assert all("session_id" not in f for f in facets)
    assert all(f["payload"]["column"] == uistate.ROW_COLUMN_SLOT[1] for f in facets)
    assert [f["payload"]["label"] for f in facets] == [
        "GitHub CI",
        "GitHub review",
        "GitHub PR",
        "GitHub comments",
        "GitHub conflicts",
        "GitHub merge queue",
    ]
    assert _facet(params, "github_ci")["payload"]["options"] == [
        {"value": "ci:passing", "label": "passing", "tone": "success"},
        {"value": "ci:failing", "label": "failing", "tone": "danger"},
        {"value": "ci:running", "label": "running", "tone": "info"},
        {"value": "ci:queued", "label": "queued", "tone": "neutral"},
        {"value": "ci:unknown", "label": "unknown", "tone": "neutral"},
    ]
    assert _facet(params, "github_review")["payload"]["options"] == [
        {"value": "review:approved", "label": "approved", "tone": "success"},
        {"value": "review:partially-approved", "label": "partially approved", "tone": "info"},
        {"value": "review:changes-requested", "label": "changes requested", "tone": "danger"},
        {"value": "review:changes-pushed", "label": "pushed since review", "tone": "info"},
        {"value": "review:commented", "label": "commented", "tone": "info"},
        {"value": "review:waiting", "label": "awaiting review", "tone": "neutral"},
    ]
    assert _facet(params, "github_pr")["payload"]["options"] == [
        {"value": "pr:open", "label": "open", "tone": "success"},
        {"value": "pr:draft", "label": "draft", "tone": "warn"},
    ]
    assert _facet(params, "github_comments")["payload"]["options"] == [
        {"value": "comments:unresolved", "label": "unresolved", "tone": "warn"},
    ]
    assert _facet(params, "github_conflicts")["payload"]["options"] == [
        {"value": "conflicts:yes", "label": "conflicts", "tone": "danger"},
    ]
    assert [o["value"] for o in _facet(params, "github_queue")["payload"]["options"]] == [
        "queue:awaiting-checks",
        "queue:locked",
        "queue:mergeable",
        "queue:queued",
        "queue:unmergeable",
    ]


def test_column_filter_values_cover_every_facet_option():
    # Every value a PR can emit is an option some facet offers, so a session is
    # never tagged with a fact the sidebar cannot select.
    offered = {o["value"] for _fid, payload in uistate.FILTER_FACETS for o in payload["options"]}
    comments = {"unresolved": 1, "items": []}
    emitted: set[str] = set()
    emitted |= uistate._pull_filter_values({**_rich_pull(), "merge_state": "conflicts"})
    for review in uistate._REVIEW_VISUAL:
        for cstate in [*uistate._CHECK_VISUAL, "weird"]:
            for draft in (False, True):
                pull = _rich_pull(review=review, checks={"state": cstate, "runs": []}, comments=comments, draft=draft)
                emitted |= uistate._pull_filter_values(pull)
    for state in [*uistate._QUEUE_VISUAL, "weird"]:
        emitted |= uistate._pull_filter_values({**_rich_pull(), "merge_queue": {"state": state, "position": 1}})
    assert emitted == offered
    assert not any(v.startswith("queue:") for v in uistate._pull_filter_values(_rich_pull()))
    assert "queue:queued" in uistate._pull_filter_values({**_rich_pull(), "merge_queue": {"state": "weird"}})


def test_column_shows_healthy_state_not_empty():
    payload = _column_payload([_repo(pulls=[_rich_pull(review="approved")])])
    assert payload["text"] == "approved"
    assert payload["tone"] == "success"


# --- merge conflicts (#80) ---


def test_conflict_outranks_review_and_ci_in_column():
    # A merge conflict is a hard blocker: it wins over changes-requested + failing
    # CI on the same PR and drives the row-column summary.
    checks = {"state": "failing", "runs": []}
    pull = _rich_pull(review="changes-requested", checks=checks, merge_state="conflicts")
    payload = _column_payload([_repo(pulls=[pull])])
    assert payload["text"] == "conflicts"
    assert payload["tone"] == "danger"
    assert payload["sort_value"] == uistate._ATTENTION_VISUAL["conflicts"][0]


def test_conflict_chip_is_ungated_by_categories():
    # Conflicts are never user-suppressible: the danger chip shows even with every
    # toggle category disabled.
    repos = [_repo(pulls=[_rich_pull(review="approved", merge_state="conflicts")])]
    assert "triangle-alert" in _badge_icons_with(repos, frozenset())


def test_merge_queue_is_visible_in_badge_column_and_verdict():
    pull = _rich_pull(review="approved", merge_state="conflicts")
    pull["merge_queue"] = {"position": 2, "state": "queued"}
    repo = _repo(pulls=[pull])
    payload = _column_payload([repo])
    assert payload["text"] == "in merge queue"
    assert payload["sort_value"] == uistate._ATTENTION_VISUAL["queue"][0]
    chips = uistate._pr_badge_chips("r", pull, frozenset({"review", "ci", "comments"}))
    assert any("position 2" in chip["tooltip"] for chip in chips)
    verdict = uistate._merge_verdict(pull)
    assert verdict["title"] == "In merge queue"
    assert verdict["detail"] == (
        "GitHub will merge this pull request when it reaches the front of the queue. It is position 2."
    )
    assert verdict["ready"] is False


def test_merge_queue_state_renders_in_pr_selector_and_links_to_queue():
    pull = _rich_pull(review="approved")
    queue_url = "https://github.com/o/r/queue/main"
    pull["merge_queue"] = {"position": 1, "state": "awaiting-checks", "url": queue_url}
    params = uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=[_repo(pulls=[pull])])))
    blocks = _pane(params)["payload"]["blocks"]
    row = _rows(blocks)[0]
    callout = next(block for block in blocks if block.get("kind") == "callout")
    assert any("awaiting merge queue checks" in badge["tooltip"] for badge in row["badges"])
    assert callout["title"] == "Awaiting merge queue checks"
    assert callout["actions"][0]["label"] == "View queue on GitHub"
    assert callout["actions"][0]["href"] == queue_url
    assert callout["actions"][0]["href"] != pull["url"]
    assert "disabled" not in callout["actions"][0]


def test_merge_queue_without_queue_url_does_not_link_to_pull():
    pull = _rich_pull(review="approved")
    pull["merge_queue"] = {"position": 1, "state": "queued"}
    action = _callout([_repo(pulls=[pull])])["actions"][0]
    assert action["disabled"] is True
    assert "href" not in action


def _callout(repos):
    blocks = _pane(uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=repos))))["payload"]["blocks"]
    return next(b for b in blocks if b.get("kind") == "callout")


def test_conflict_becomes_the_pane_verdict():
    # A conflict is a hard blocker no reviewer can clear, so it outranks the
    # changes-requested decision in the verdict.
    pull = _rich_pull(review="changes-requested", merge_state="conflicts")
    pull["base"] = "main"
    callout = _callout([_repo(pulls=[pull])])
    assert callout["title"] == "Conflicts with base"
    assert callout["detail"] == "This branch conflicts with main."
    assert callout["tone"] == "danger"


def test_clean_pr_has_no_conflict_chip_and_reads_ready():
    pull = _rich_pull(review="approved", merge_state=None)
    repos = [_repo(pulls=[pull])]
    assert "triangle-alert" not in _badge_icons_with(repos, frozenset({"review", "ci", "comments"}))
    callout = _callout(repos)
    assert callout["title"] == "Ready to merge"
    assert callout["tone"] == "success"
    # Read-only: the primary affordance links out to GitHub rather than merging.
    action = callout["actions"][0]
    assert action["variant"] == "primary"
    assert action["href"] == "https://github.com/o/r/pull/5"
    assert "disabled" not in action


def test_conflicted_draft_surfaces_on_every_surface():
    # One ladder for the chip, the words and the sort: a conflicted draft is not
    # quiet in one surface and urgent in another.
    pull = _rich_pull(draft=True, merge_state="conflicts")
    repos = [_repo(pulls=[pull])]
    assert _badge_icons_with(repos, frozenset({"review", "ci", "comments"})) == [
        "git-pull-request-arrow",
        "triangle-alert",
    ]
    cell = _column_payload(repos)
    assert cell["text"] == "conflicts"
    assert cell["sort_value"] == uistate._ATTENTION_VISUAL["conflicts"][0]
    # The verdict still opens with the draft, which is what to fix first.
    callout = _callout(repos)
    assert callout["title"] == "Draft"
    row = _rows(_pane(uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=repos))))["payload"]["blocks"])[0]
    assert any(b.get("icon") == "triangle-alert" for b in row["badges"])


def test_merged_pr_verdict_replaces_the_conflict_signal():
    # Merged PRs suppress all live detail, including a stale conflict signal.
    pull = _rich_pull(state="MERGED", merged=True, merge_state="conflicts")
    assert _callout([_repo(pulls=[pull])])["title"] == "Merged"


@pytest.mark.parametrize("host", ["github.com", "a.corp"])
def test_stack_shows_position_navigation_and_readiness_only_through_selection(host):
    selected = _rich_pull(review="approved")
    selected["number"] = 2
    selected["stack"] = [
        {
            "number": 1,
            "title": "Foundation",
            "url": f"https://{host}/o/r/pull/1",
            "state": "open",
            "mergeable_state": "clean",
            "head": "foundation",
        },
        {
            "number": 2,
            "title": "Selected",
            "url": f"https://{host}/o/r/pull/2",
            "state": "open",
            "mergeable_state": "clean",
            "head": "feature",
        },
        {
            "number": 3,
            "title": "Blocked above",
            "url": f"https://{host}/o/r/pull/3",
            "state": "open",
            "draft": True,
            "mergeable_state": "draft",
            "head": "top",
        },
    ]
    blocks = _pane(
        uistate.snapshot_ui_state_params(
            _auth_snapshot(_session(repos=[{**_repo(pulls=[selected]), "host": host}])),
            selected={"s1": f"{host}/o/r#2"},
        )
    )["payload"]["blocks"]
    stack = next(block for block in blocks if block.get("title") == "Stack · PR 2 of 3")
    rows = stack["children"]
    assert rows[0]["value"] == "Mergeable through this PR"
    assert [row["params"]["pr"] for row in rows[1:]] == [f"{host}/o/r#1", f"{host}/o/r#2", f"{host}/o/r#3"]
    assert rows[2]["selected"] is True
    assert rows[3]["value"] == "draft"


@pytest.mark.parametrize(
    ("mergeable_state", "expected", "row_tone"),
    [
        ("blocked", "Blocked at #1", "danger"),
        ("dirty", "Blocked at #1", "danger"),
        ("behind", "Mergeability unknown", "warn"),
        ("unstable", "Mergeability unknown", "warn"),
        ("has_hooks", "Mergeability unknown", "warn"),
        (None, "Mergeability unknown", "warn"),
    ],
)
def test_stack_readiness_distinguishes_hard_blocks_from_advisory_states(mergeable_state, expected, row_tone):
    pull = _rich_pull(review="approved")
    pull["number"] = 2
    pull["stack"] = [
        {"number": 1, "state": "open", "mergeable_state": mergeable_state},
        {"number": 2, "state": "open", "mergeable_state": "clean"},
    ]
    blocks = _pane(
        uistate.snapshot_ui_state_params(
            _auth_snapshot(_session(repos=[_repo(pulls=[pull])])), selected={"s1": "github.com/o/r#2"}
        )
    )["payload"]["blocks"]
    stack = next(block for block in blocks if block.get("title") == "Stack · PR 2 of 2")
    assert stack["children"][0]["value"] == expected
    assert stack["children"][1]["value_tone"] == row_tone


def test_closed_unmerged_stack_member_is_not_presented_as_open():
    closed = _rich_pull(state="CLOSED", merged=False)
    closed["stack"] = [
        {"number": 4, "state": "closed", "merged": False, "mergeable_state": "unknown"},
        {"number": 5, "state": "open", "mergeable_state": "clean"},
    ]
    closed["number"] = 4
    repo = _repo(pulls=[closed])
    params = uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=[repo])))
    row = _rows(_pane(params)["payload"]["blocks"])[0]
    assert row["icon"] == "circle-x"
    assert _badge(params)["payload"]["items"] == []
    callout = next(block for block in _pane(params)["payload"]["blocks"] if block.get("kind") == "callout")
    assert callout["title"] == "Closed"


def test_fully_merged_stack_range_is_not_described_as_mergeable():
    pull = _rich_pull(state="MERGED", merged=True)
    pull["stack"] = [
        {"number": 1, "state": "closed", "merged": True},
        {"number": 2, "state": "closed", "merged": True},
    ]
    pull["number"] = 2
    stack = uistate._stack_section(_repo(), pull)
    assert stack["children"][0]["value"] == "Already merged"


def test_column_is_empty_when_no_prs_to_clear_stale_state():
    assert _column_payload([_repo()]) == {}


def test_column_is_empty_for_merged_only_repo():
    assert _column_payload([_repo(pulls=[_rich_pull(state="MERGED", merged=True)])]) == {}


def test_column_surfaces_repo_error():
    payload = _column_payload([_repo(error={"kind": "rate_limited", "hint": "rate limited"})])
    assert payload["text"] == "error"
    assert payload["tone"] == "danger"
    assert "icon" not in payload
    assert payload["sort_value"] == uistate._ATTENTION_VISUAL["error"][0]


def test_row_degrades_without_token():
    # No rich fields (no-token shape): badge + column fall back to plain open,
    # never inventing a reviewed/healthy state they cannot see.
    params = uistate.snapshot_ui_state_params(_snapshot(_session(repos=[_repo(pulls=[_pull()])])))
    assert _badge(params)["payload"]["items"][0]["icon"] == "git-pull-request-arrow"
    assert _column(params)["payload"]["text"] == "open PR"


def _rate_limited_snapshot(budget, *, repos=None):
    repos = repos if repos is not None else [_repo(pulls=[_pull()])]
    return {"sessions": [_session(repos=repos)], "rate_limit": {"budget": budget, "seconds": 100, "reset_known": False}}


def test_pane_shows_rate_limit_note_on_background_snapshot():
    # #62: the always-on rate_limit snapshot key surfaces a warn note in the pane,
    # not only on a forced-refresh toast.
    params = uistate.snapshot_ui_state_params(_rate_limited_snapshot("graphql"))
    blocks = _pane(params)["payload"]["blocks"]
    notes = [b for b in blocks if b.get("kind") == "note"]
    assert any(b["tone"] == "warn" and "GraphQL" in b["text"] for b in notes)


def test_rate_limit_note_wording_is_budget_aware():
    def note_text(budget):
        blocks = _pane(uistate.snapshot_ui_state_params(_rate_limited_snapshot(budget)))["payload"]["blocks"]
        return next(b["text"] for b in blocks if b.get("kind") == "note")

    assert "still updates" in note_text("graphql")  # REST-driven list stays fresh
    assert "list may be stale" in note_text("rest")
    assert note_text("mixed") != note_text("graphql")


def test_no_rate_limit_note_when_clear():
    blocks = _pane(uistate.snapshot_ui_state_params(_snapshot(_session(repos=[_repo(pulls=[_pull()])]))))["payload"][
        "blocks"
    ]
    assert not [b for b in blocks if b.get("kind") == "note"]


def test_rate_limit_note_suppressed_without_github_repo():
    # A non-github checkout (repo=None) is not gated by GitHub limits, so no note.
    repos = [_repo(repo=None)]
    blocks = _pane(uistate.snapshot_ui_state_params(_rate_limited_snapshot("graphql", repos=repos)))["payload"][
        "blocks"
    ]
    assert not [b for b in blocks if b.get("kind") == "note"]


def test_auth_note_follows_selected_pr_host():
    public = {**_repo(name="public", pulls=[_rich_pull()]), "host": "github.com"}
    enterprise_pull = {**_rich_pull(), "url": "https://gh.corp/o/r/pull/5"}
    server = {**_repo(name="server", pulls=[enterprise_pull]), "host": "gh.corp"}
    snap = {
        "version": 2,
        "sessions": [_session(repos=[public, server])],
        "auth": {"github.com": {"present": True}, "gh.corp": {"present": False}},
    }

    def notes_for(repo, pull):
        selected = {"s1": uistate._pull_key(repo, pull)}
        blocks = _pane(uistate.snapshot_ui_state_params(snap, selected=selected))["payload"]["blocks"]
        return "\n".join(b.get("text", "") for b in blocks if b["kind"] == "note")

    assert "No token" not in notes_for(public, public["pulls"][0])
    note = notes_for(server, enterprise_pull)
    assert "No token for gh.corp" in note
    assert "gh auth login --hostname gh.corp" in note
    assert "GH_HOST=gh.corp" in note


def test_ghes_auth_note_with_no_pulls():
    repo = {**_repo(), "host": "gh.corp"}
    snap = {"version": 2, "sessions": [_session(repos=[repo])], "auth": {"gh.corp": {"present": False}}}
    blocks = _pane(uistate.snapshot_ui_state_params(snap))["payload"]["blocks"]
    assert any("No token for gh.corp" in b.get("text", "") for b in blocks)


@pytest.mark.parametrize("budget", ["rest", "graphql"])
def test_multi_host_rate_limit_note_uses_aggregate_wording(budget):
    snapshot = _rate_limited_snapshot(budget)
    snapshot["rate_limit"]["hosts"] = ["a.corp", "github.com"]
    blocks = _pane(uistate.snapshot_ui_state_params(snapshot))["payload"]["blocks"]
    text = next(block["text"] for block in blocks if block.get("kind") == "note")
    assert "showing cached pull request data" in text
    assert "still updates" not in text


@pytest.mark.parametrize(("budget", "expected"), [("rest", "list may be stale"), ("graphql", "still updates")])
def test_single_host_rate_limit_note_keeps_specific_wording(budget, expected):
    snapshot = _rate_limited_snapshot(budget)
    snapshot["rate_limit"]["host"] = "a.corp"
    blocks = _pane(uistate.snapshot_ui_state_params(snapshot))["payload"]["blocks"]
    text = next(block["text"] for block in blocks if block.get("kind") == "note")
    assert text.startswith("a.corp:")
    assert expected in text


def test_multi_repo_selector_disambiguates_equal_pr_numbers_and_targets_selection():
    repos = [
        _repo(name=name, repo=f"o/{name}", pulls=[{**_pull(), "url": f"https://github.com/o/{name}/pull/7"}])
        for name in ("first", "second")
    ]
    params = uistate.snapshot_ui_state_params(
        _snapshot(_session(repos=repos)), selected={"s1": "github.com/o/second#7"}
    )
    rows = [r for r in _rows(_pane(params)["payload"]["blocks"]) if r.get("method") == "github.select_pr"]
    assert [r["params"]["pr"] for r in rows] == ["github.com/o/first#7", "github.com/o/second#7"]
    assert [r["selected"] for r in rows] == [False, True]
    assert [r["href"] for r in rows] == [
        "https://github.com/o/first/pull/7",
        "https://github.com/o/second/pull/7",
    ]
    assert all(repo["repo"] in row["sublabel"] for repo, row in zip(repos, rows, strict=True))


@pytest.mark.parametrize("host", ["github.com", "a.corp"])
def test_upstream_stack_navigation_uses_destination_not_checkout_origin(host):
    pull = {
        **_pull(),
        "url": f"https://{host}/upstream/r/pull/7",
        "stack": [{"number": n, "url": f"https://{host}/upstream/r/pull/{n}", "state": "open"} for n in (6, 7)],
    }
    params = uistate.snapshot_ui_state_params(
        _auth_snapshot(_session(repos=[{**_repo(repo="alice/r", pulls=[pull]), "host": host}]))
    )
    stack = next(b for b in _pane(params)["payload"]["blocks"] if b.get("title") == "Stack · PR 2 of 2")
    rows = [row for row in stack["children"] if row.get("method") == "github.select_pr"]
    assert [row["params"]["pr"] for row in rows] == [f"{host}/upstream/r#6", f"{host}/upstream/r#7"]
    assert [row["href"] for row in rows] == [
        f"https://{host}/upstream/r/pull/6",
        f"https://{host}/upstream/r/pull/7",
    ]


def test_no_token_note_ignores_repos_of_a_mapped_account():
    mapped = {**_repo(name="a", repo="acme/a"), "account": "work"}
    unmapped = {**_repo(name="b", repo="o/b"), "account": None}

    def warn_notes(repos):
        params = uistate.snapshot_ui_state_params(_auth_snapshot(_session(repos=repos), present=False))
        return [b for b in _pane(params)["payload"]["blocks"] if b.get("kind") == "note" and b.get("tone") == "warn"]

    assert warn_notes([mapped]) == []
    assert len(warn_notes([mapped, unmapped])) == 1
