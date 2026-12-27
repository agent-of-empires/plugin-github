"""Multi-session refresh: discovery, aggregation, dedup, ETag, backoff.

Discovery uses real temp git repos (cheap); GitHub lookups use a MockTransport.
"""

import os
import json
import time
import logging
import threading
import subprocess
from types import SimpleNamespace
from datetime import datetime
from datetime import timezone
from datetime import timedelta

import httpx
import pytest

from aoe_github_plugin import lookup
from aoe_github_plugin import graphql
from aoe_github_plugin import refresh
from aoe_github_plugin import uistate
from aoe_github_plugin import handlers
from aoe_github_plugin.auth import TokenEnvironment
from aoe_github_plugin.hosts import GitHubHost
from aoe_github_plugin.client import GitHubClient
from aoe_github_plugin.errors import ApiError
from aoe_github_plugin.errors import RateLimitedError
from aoe_github_plugin.utils.gitctx import remote_owner_repos


class _Env(TokenEnvironment):
    """Resolves a fixed token via env, never touching gh (rich GraphQL path)."""

    def env_var(self, key):
        return "tok" if key == "GITHUB_TOKEN" else None

    def gh_available(self):
        return False

    def gh_auth_token(self, hostname="github.com"):
        raise AssertionError("gh must not be consulted")


class _NoToken(TokenEnvironment):
    """No token anywhere: exercises the REST open-PR fallback path."""

    def env_var(self, key):
        return None

    def gh_available(self):
        return False

    def gh_auth_token(self, hostname="github.com"):
        raise AssertionError("gh must not be consulted")


def _git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True)


def _make_repo(path, remote="https://github.com/o/r.git", branch="feature"):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@t")
    _git(path, "config", "user.name", "t")
    _git(path, "commit", "-q", "--allow-empty", "-m", "init")
    _git(path, "checkout", "-q", "-b", branch)
    _git(path, "remote", "add", "origin", remote)


def _make_submodule(parent, name):
    source = parent.parent / f"{name}_source"
    _make_repo(source, remote=f"https://github.com/o/{name}.git")
    _git(parent, "-c", "protocol.file.allow=always", "submodule", "add", str(source), name)
    return parent / name


def _configured_remotes(path, trusted, host):
    """Every remote the checkout configured on ``host``, origin first.

    The autouse patch is origin-only; tests about another configured remote
    replace just that patch, leaving the shared ``gh`` discovery stub installed.
    """
    return [item[1:] for item in remote_owner_repos(path, trusted) if item[0].name == host]


@pytest.fixture(autouse=True)
def _clear_cache(monkeypatch):
    # Polling fixtures model a plain origin-only checkout; test_lookup exercises
    # the real resolver against real remotes.
    def _plain(path, trusted, host):
        # Refresh reads remotes through its own timed ``_git`` now, so the
        # resolver it used to call is no longer a refresh attribute. Use the
        # gitctx resolver directly: it returns the real configured remotes.
        return [item[1:] for item in remote_owner_repos(path, trusted)[:1] if item[0].name == host]

    monkeypatch.setattr(refresh, "_remote_repos", _plain)

    def _reset():
        refresh._etag_cache.clear()
        refresh._graphql_cache.clear()
        refresh._stack_cache.clear()
        refresh._stack_unsupported.clear()
        refresh._stack_backoff.clear()
        refresh._session_refresh_cache.clear()
        refresh._backoff.clear()
        refresh._graphql_budget.clear()
        refresh._backoff["github.com"]["rest"].update({"until": 0.0, "reset_known": False})
        refresh._backoff["github.com"]["graphql"].update({"until": 0.0, "reset_known": False})
        refresh._graphql_budget["github.com"].update({"remaining": None, "valid_until": None})
        refresh._retry_cooldown.clear()
        refresh._truncated_until.clear()
        refresh._needs_full.clear()
        refresh._numbered_pull_cache.clear()

    _reset()
    yield
    _reset()


def test_discovery_finds_child_checkouts_not_plain_dirs(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "repo_a")
    (ws / "not_a_repo").mkdir()
    found = {p.rsplit("/", 1)[-1] for p in refresh.discover_checkouts(str(ws))}
    assert found == {"repo_a"}


def test_discovery_workspace_root_repo_does_not_report_children(tmp_path):
    # If the workspace root is itself one repo, its subdirs are part of it, not
    # separate checkouts.
    ws = tmp_path / "single"
    _make_repo(ws)
    (ws / "src").mkdir()
    found = list(refresh.discover_checkouts(str(ws)))
    assert found == [str(ws)]


def test_discovery_ignores_child_submodules_when_enabled(tmp_path):
    ws = tmp_path / "ws"
    _make_repo(ws)
    submodule = _make_submodule(ws, "dep")
    found = set(refresh.discover_checkouts(str(ws), ignore_submodules=True))
    assert found == {str(ws)}
    found_with_submodules = set(refresh.discover_checkouts(str(ws), ignore_submodules=False))
    assert found_with_submodules == {str(ws), str(submodule)}


def test_discovery_keeps_normal_child_checkouts_when_ignoring_submodules(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "repo_a")
    found = {p.rsplit("/", 1)[-1] for p in refresh.discover_checkouts(str(ws), ignore_submodules=True)}
    assert found == {"repo_a"}


def test_discovery_keeps_workspace_root_submodule(tmp_path):
    superproject = tmp_path / "super"
    _make_repo(superproject)
    submodule = _make_submodule(superproject, "ws")
    assert refresh.discover_checkouts(str(submodule), ignore_submodules=True) == [str(submodule)]


def _transport(pulls, etag='W/"v1"', capture=None):
    def handler(request):
        if capture is not None:
            capture.append(request)
        if request.url.path.endswith("/stacks"):
            return httpx.Response(404, json={"message": "Not Found"})
        if request.headers.get("If-None-Match") == etag:
            return httpx.Response(304)
        return httpx.Response(200, headers={"ETag": etag}, json=pulls)

    return httpx.MockTransport(handler)


def _pull(number=12, draft=False, branch="feature", repo="r", owner="o"):
    return {
        "number": number,
        "html_url": f"https://github.com/{owner}/{repo}/pull/{number}",
        "title": "t",
        "state": "open",
        "draft": draft,
        "head": {"ref": branch, "repo": {"name": repo, "owner": {"login": owner}}},
    }


def test_build_snapshot_aggregates_a_session(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "repo_a")
    sessions = [{"id": "s1", "title": "sess", "project_path": str(ws)}]
    snap = refresh.build_snapshot(sessions, env=_NoToken(), transport=_transport([_pull()]))
    assert len(snap["sessions"]) == 1
    repos = snap["sessions"][0]["repos"]
    assert len(repos) == 1
    assert repos[0]["repo"] == "o/r"
    assert repos[0]["pulls"][0]["number"] == 12
    assert repos[0]["error"] is None


def test_gh_destination_supplements_snapshot_matching(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _make_repo(repo)
    monkeypatch.setattr(refresh.gh_cache, "gh_pr_repository", lambda _path: ("upstream", "r"))

    def handler(request):
        if request.url.path == "/repos/upstream/r/pulls":
            return httpx.Response(200, json=[{**_pull(), "html_url": "https://github.com/upstream/r/pull/12"}])
        return httpx.Response(200, json=[])

    snapshot = refresh.build_snapshot(
        [{"id": "s", "project_path": str(repo)}], env=_NoToken(), transport=httpx.MockTransport(handler)
    )
    result = snapshot["sessions"][0]["repos"][0]
    assert result["repo"] == "o/r"
    assert result["pulls"][0]["url"] == "https://github.com/upstream/r/pull/12"


def test_gh_failure_removes_unconfigured_destination_from_snapshot(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    _make_repo(repo)
    monkeypatch.setattr(refresh.gh_cache, "gh_pr_repository", lambda _path: ("upstream", "r"))

    def handler(request):
        if request.url.path == "/repos/upstream/r/pulls":
            return httpx.Response(200, json=[{**_pull(), "html_url": "https://github.com/upstream/r/pull/12"}])
        return httpx.Response(200, json=[])

    sessions = [{"id": "s", "project_path": str(repo)}]
    transport = httpx.MockTransport(handler)
    first = refresh.build_snapshot(sessions, env=_NoToken(), transport=transport)
    assert first["sessions"][0]["repos"][0]["pulls"][0]["number"] == 12

    def failure(_path):
        raise refresh.gh_cache.GhDiscoveryError

    monkeypatch.setattr(refresh.gh_cache, "gh_pr_repository", failure)
    second = refresh.build_snapshot(sessions, env=_NoToken(), transport=transport, force=True)
    assert second["sessions"][0]["repos"][0]["pulls"] == []


def test_gh_destination_cache_respects_expiry_force_and_backoff(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(refresh.gh_cache, "gh_pr_repository", lambda path: calls.append(path) or ("upstream", "r"))
    now = [1000.0]
    monkeypatch.setattr(refresh.time, "monotonic", lambda: now[0])

    assert refresh._gh_destination(str(tmp_path), "feature", host="github.com", force=False) == ("upstream", "r")
    assert refresh._gh_destination(str(tmp_path), "feature", host="github.com", force=False) == ("upstream", "r")
    assert len(calls) == 1
    refresh._gh_destination(str(tmp_path), "feature", host="github.com", force=True)
    assert len(calls) == 2
    refresh._backoff["github.com"]["rest"]["until"] = 2000.0
    now[0] = 1400.0
    assert refresh._gh_destination(str(tmp_path), "feature", host="github.com", force=True) == ("upstream", "r")
    assert len(calls) == 2
    refresh._backoff["github.com"]["rest"]["until"] = 0.0
    refresh._gh_destination(str(tmp_path), "feature", host="github.com", force=False)
    assert len(calls) == 3
    refresh._gh_destination(str(tmp_path), "other", host="github.com", force=False)
    assert len(calls) == 4


def test_gh_destination_discards_cached_result_on_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(refresh.gh_cache, "gh_pr_repository", lambda _path: ("upstream", "r"))
    path = str(tmp_path)
    assert refresh._gh_destination(path, "feature", host="github.com", force=True) == ("upstream", "r")

    def failure(_path):
        raise refresh.gh_cache.GhDiscoveryError

    monkeypatch.setattr(refresh.gh_cache, "gh_pr_repository", failure)
    assert refresh._gh_destination(path, "feature", host="github.com", force=True) is None
    assert refresh._gh_destination(path, "feature", host="github.com", force=False) is None
    monkeypatch.setattr(refresh.gh_cache, "gh_pr_repository", lambda _path: None)
    assert refresh._gh_destination(path, "feature", host="github.com", force=True) is None
    assert refresh._gh_destination(path, "feature", host="github.com", force=False) is None


def test_gh_failure_cooldown_avoids_repeated_calls(tmp_path, monkeypatch):
    calls = []

    def failure(path):
        calls.append(path)
        raise refresh.gh_cache.GhDiscoveryError

    monkeypatch.setattr(refresh.gh_cache, "gh_pr_repository", failure)
    path = str(tmp_path)
    assert refresh._gh_destination(path, "feature", host="github.com", force=False) is None
    assert refresh._gh_destination(path, "feature", host="github.com", force=False) is None
    assert len(calls) == 1
    refresh._gh_destination(path, "feature", host="github.com", force=True)
    assert len(calls) == 2


def test_gh_cache_bounds_success_and_failure_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(refresh.gh_cache, "MAX_ENTRIES", 2)
    monkeypatch.setattr(refresh.gh_cache, "gh_pr_repository", lambda _path: None)
    for branch in ("one", "two", "three"):
        refresh._gh_destination(str(tmp_path), branch, host="github.com", force=False)
    assert len(refresh.gh_cache._cache) == 2

    def failure(_path):
        raise refresh.gh_cache.GhDiscoveryError

    monkeypatch.setattr(refresh.gh_cache, "gh_pr_repository", failure)
    for branch in ("four", "five", "six"):
        refresh._gh_destination(str(tmp_path), branch, host="github.com", force=False)
    assert len(refresh.gh_cache._failures) == 2


def test_tokenless_refresh_skips_native_stack_requests(tmp_path):
    # Shared repo identity fetches open PRs once and makes no anonymous stack calls.
    ws1 = tmp_path / "w1"
    ws2 = tmp_path / "w2"
    ws1.mkdir()
    ws2.mkdir()
    _make_repo(ws1 / "r")
    _make_repo(ws2 / "r")
    captured = []
    sessions = [
        {"id": "s1", "project_path": str(ws1)},
        {"id": "s2", "project_path": str(ws2)},
    ]
    refresh.build_snapshot(sessions, env=_NoToken(), transport=_transport([_pull()], capture=captured))
    assert sum(request.url.path.endswith("/pulls") for request in captured) == 1
    assert sum(request.url.path.endswith("/stacks") for request in captured) == 0


def test_etag_304_reuses_cached_pulls(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    transport = _transport([_pull(number=99)])
    first = refresh.build_snapshot(sessions, env=_NoToken(), transport=transport)
    assert first["sessions"][0]["repos"][0]["pulls"][0]["number"] == 99
    # Second refresh: server answers 304 (cache hit); pulls come from cache.
    second = refresh.build_snapshot(sessions, env=_NoToken(), transport=transport)
    assert second["sessions"][0]["repos"][0]["pulls"][0]["number"] == 99


def test_backoff_serves_cached_and_skips_http(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    # Seed the cache, then trip backoff: the next refresh must not hit HTTP.
    refresh.build_snapshot(sessions, env=_NoToken(), transport=_transport([_pull(number=5)]))
    refresh._backoff["github.com"]["rest"]["until"] = time.monotonic() + 60
    captured = []

    def boom(request):
        captured.append(request)
        raise AssertionError("HTTP must not be called during backoff")

    snap = refresh.build_snapshot(sessions, env=_NoToken(), transport=httpx.MockTransport(boom))
    assert captured == []
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 5


def test_non_github_checkout_is_benign(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "local", remote="git@gitlab.com:o/r.git")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    snap = refresh.build_snapshot(sessions, env=_NoToken(), transport=_transport([]))
    repo = snap["sessions"][0]["repos"][0]
    assert repo["repo"] is None
    assert repo["error"] is None
    assert repo["pulls"] == []


def test_no_token_marks_auth_absent(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    snap = refresh.build_snapshot(sessions, env=_NoToken(), transport=_transport([_pull()]))
    assert snap["auth"]["github.com"]["present"] is False


def test_successful_basic_refresh_records_freshness(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    monkeypatch.setattr(refresh, "_utc_now_iso", lambda: "2026-06-29T14:32:10Z")

    snap = refresh.build_snapshot(sessions, env=_NoToken(), transport=_transport([_pull()]))

    assert snap["sessions"][0]["freshness"] == {
        "refreshed_at": "2026-06-29T14:32:10Z",
        "stale": False,
    }


def test_unchanged_basic_refresh_advances_freshness(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    times = iter(["2026-06-29T14:00:00Z", "2026-06-29T14:05:00Z"])
    monkeypatch.setattr(refresh, "_utc_now_iso", lambda: next(times))
    transport = _transport([_pull(number=99)])

    refresh.build_snapshot(sessions, env=_NoToken(), transport=transport)
    second = refresh.build_snapshot(sessions, env=_NoToken(), transport=transport)

    assert second["sessions"][0]["freshness"] == {
        "refreshed_at": "2026-06-29T14:05:00Z",
        "stale": False,
    }


def test_backoff_cached_basic_refresh_keeps_prior_freshness(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    times = iter(["2026-06-29T14:00:00Z", "2026-06-29T14:05:00Z"])
    monkeypatch.setattr(refresh, "_utc_now_iso", lambda: next(times))

    refresh.build_snapshot(sessions, env=_NoToken(), transport=_transport([_pull(number=5)]))
    refresh._backoff["github.com"]["rest"]["until"] = time.monotonic() + 60
    snap = refresh.build_snapshot(
        sessions, env=_NoToken(), transport=httpx.MockTransport(lambda _request: httpx.Response(500))
    )

    assert snap["sessions"][0]["freshness"] == {
        "refreshed_at": "2026-06-29T14:00:00Z",
        "stale": True,
    }


# --- rich GraphQL path (token present) ---


def _graphql_kind(request):
    """Which GraphQL document a fixture request carries, read from its variables.

    Ownership discovery sends ``branch``/``cursor``; a by-number detail fetch
    sends ``number``; the batched rich/digest documents send ``b0``/``b1``/...
    """
    if not request.url.path.endswith("/graphql"):
        return None
    try:
        variables = json.loads(request.content.decode()).get("variables", {})
    except (ValueError, AttributeError):
        return "rich"
    if "branch" in variables:
        return "discover"
    if "number" in variables:
        return "detail"
    return "rich"


def _is_graphql(request):
    """True for any GraphQL request (discovery, detail, rich or digest)."""
    return _graphql_kind(request) is not None


def _detail_number(request) -> int:
    """The PR number a DETAIL_QUERY asks for, so a transport can answer it."""
    return json.loads(request.content)["variables"]["number"]


def _owned(*numbers, branch="feature", head=("o", "r")):
    """A discovery response proving these PR numbers are this checkout's own.

    Tests that inject GraphQL *failures* still need discovery to succeed: if it
    failed, the fallback would answer first and the path under test never runs.
    """
    return httpx.Response(
        200,
        json={
            "data": {
                "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                "repository": {
                    "pullRequests": {
                        "nodes": [
                            {
                                "number": n,
                                "state": "OPEN",
                                "headRefName": branch,
                                "headRepository": {"name": head[1], "owner": {"login": head[0]}},
                            }
                            for n in numbers
                        ],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    }
                },
            }
        },
    )


def _passthrough(request, nodes, *, remaining=5000):
    """Answer the ownership rungs (discovery, by-number detail) from the same
    nodes a fixture's branch page carries.

    A fixture whose rich page is empty gates everything out, and a fixture whose
    discovery omits a PR forces a detail fetch it did not script; keeping both
    rungs derived from one node list means every fixture stays internally
    consistent without each one re-implementing them.
    """
    variables = json.loads(request.content.decode()).get("variables", {})
    present = [n for n in nodes or [] if isinstance(n, dict)]
    rate = {"cost": 1, "remaining": remaining, "resetAt": "x"}
    if "branch" in variables:
        return httpx.Response(
            200,
            json={
                "data": {
                    "rateLimit": rate,
                    "repository": {
                        "pullRequests": {
                            # ``DISCOVER_QUERY`` selects ``state``, and only an
                            # OPEN node is recoverable by number, so discovery
                            # must report it the way the real server does.
                            "nodes": [
                                {k: n.get(k) for k in ("number", "state", "headRefName", "headRepository")}
                                for n in present
                            ],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                        }
                    },
                }
            },
        )
    match = next((n for n in present if n.get("number") == variables.get("number")), None)
    return httpx.Response(200, json={"data": {"rateLimit": rate, "repository": {"pullRequest": match}}})


def _gql_node(number=7, state="OPEN", merged=False, draft=False, decision="APPROVED"):
    return {
        "id": f"PR_{number}",
        "number": number,
        "title": "t",
        "url": f"https://github.com/o/r/pull/{number}",
        "state": state,
        "isDraft": draft,
        "merged": merged,
        "reviewDecision": decision,
        "headRefName": "feature",
        "headRepository": {"name": "r", "owner": {"login": "o"}},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "statusCheckRollup": {
                            "state": "SUCCESS",
                            "contexts": {
                                "nodes": [
                                    {
                                        "__typename": "CheckRun",
                                        "name": "test",
                                        "status": "COMPLETED",
                                        "conclusion": "SUCCESS",
                                        "detailsUrl": "https://ci/test",
                                    }
                                ]
                            },
                        }
                    }
                }
            ]
        },
        "reviews": {"nodes": []},
        "reviewThreads": {
            # The real queries always select pageInfo, so a final page is what a
            # fixture with one page of threads means.
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [
                {
                    "isResolved": False,
                    "path": "a.py",
                    "line": 3,
                    "comments": {"nodes": [{"author": {"login": "al"}, "bodyText": "fix this", "url": "https://c/1"}]},
                }
            ],
        },
    }


def _alias_repo(request, by_branch):
    """Build the batched-query ``repository`` from the posted variables: one
    aliased connection (``b0``/``b1``/...) per requested branch. ``by_branch`` maps
    a branch name to its PR nodes; a missing branch yields an empty connection."""
    variables = json.loads(request.content.decode()).get("variables", {})
    repo = {}
    for alias, branch in variables.items():
        if alias.startswith("b"):
            repo[alias] = {"nodes": by_branch.get(branch, [])}
    return repo


def _rich_transport(nodes, *, etag='W/"v1"', remaining=5000, errors=None, gql=None, branch="feature"):  # noqa: PLR0913
    """Combined transport for the token path: a REST conditional probe (GET) then
    a batched GraphQL query (POST). The REST probe answers 304 when the caller
    already holds ``etag`` (no change), else 200 with a one-PR list (changed). The
    GraphQL response aliases ``nodes`` under whichever branch(es) the query asked
    for. ``gql`` is an optional capture list for the GraphQL requests."""

    def handler(request):
        if _is_graphql(request):
            kind = _graphql_kind(request)
            if kind in {"discover", "detail"}:
                # Both rungs are answered from the same nodes this transport
                # fronts (see ``_passthrough``), so gating never diverges.
                return _passthrough(request, nodes, remaining=remaining)
            if gql is not None:
                gql.append(request)
            if errors is not None:
                return httpx.Response(200, json={"errors": errors})
            body = {
                "data": {
                    "rateLimit": {"cost": 1, "remaining": remaining, "resetAt": "x"},
                    "repository": _alias_repo(request, {branch: nodes}),
                }
            }
            return httpx.Response(200, json=body)
        if request.headers.get("If-None-Match") == etag:
            return httpx.Response(304)
        # The REST list mirrors the rich nodes this transport fronts, so a warm
        # rich cache describes the same open PRs (see ``_same_pull_set``). With no
        # nodes it still lists one PR: the "rich saw nothing, REST sees one"
        # divergence the fallback tests exercise.
        listed = [_pull(number=n["number"]) for n in nodes] or [_pull()]
        return httpx.Response(200, headers={"ETag": etag}, json=listed)

    return httpx.MockTransport(handler)


def test_graphql_path_parses_rich_fields(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=_rich_transport([_gql_node()]))
    assert snap["auth"]["github.com"]["present"] is True
    pull = snap["sessions"][0]["repos"][0]["pulls"][0]
    assert pull["review_state"] == "approved"
    assert pull["checks"]["state"] == "succeeded"
    assert pull["checks"]["runs"][0] == {"name": "test", "state": "succeeded", "url": "https://ci/test"}
    assert pull["comments"]["unresolved"] == 1
    assert pull["comments"]["items"][0]["author"] == "al"


def test_graphql_path_parses_merge_queue_state(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    node = _gql_node()
    node["mergeQueueEntry"] = {"position": 3, "state": "QUEUED"}
    snap = refresh.build_snapshot(
        [{"id": "s1", "project_path": str(ws)}],
        env=_Env(),
        transport=_rich_transport([node]),
    )
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["merge_queue"] == {"position": 3, "state": "queued"}


def test_queued_pull_uses_active_refresh_ceiling():
    assert refresh._is_active([{"merged": False, "merge_queue": {"position": 2, "state": "queued"}}])


def test_forced_rich_refresh_advances_freshness_when_data_unchanged(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    times = iter(["2026-06-29T14:00:00Z", "2026-06-29T14:05:00Z"])
    monkeypatch.setattr(refresh, "_utc_now_iso", lambda: next(times))
    transport = _rich_transport([_gql_node(number=7)])

    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    second = refresh.build_snapshot(sessions, env=_Env(), transport=transport, force=True)

    assert second["sessions"][0]["freshness"] == {
        "refreshed_at": "2026-06-29T14:05:00Z",
        "stale": False,
    }


def test_unchanged_rich_refresh_advances_freshness(tmp_path, monkeypatch):
    # A background (non-forced) tick whose REST probe returns 304 confirms the
    # cached rich data is current, so the freshness stamp must advance. Before
    # the fix it only advanced on a forced refresh and looked frozen here.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    times = iter(["2026-06-29T14:00:00Z", "2026-06-29T14:05:00Z"])
    monkeypatch.setattr(refresh, "_utc_now_iso", lambda: next(times))
    transport = _rich_transport([_gql_node(number=7)])

    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    second = refresh.build_snapshot(sessions, env=_Env(), transport=transport)

    assert second["sessions"][0]["freshness"] == {
        "refreshed_at": "2026-06-29T14:05:00Z",
        "stale": False,
    }


def test_backoff_cached_rich_refresh_keeps_prior_freshness(tmp_path, monkeypatch):
    # A backoff-served rich cache was never validated against GitHub, so it must
    # keep the prior stamp and read as stale, not advance like a real 304.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    times = iter(["2026-06-29T14:00:00Z", "2026-06-29T14:05:00Z"])
    monkeypatch.setattr(refresh, "_utc_now_iso", lambda: next(times))
    transport = _rich_transport([_gql_node(number=7)])

    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    refresh._backoff["github.com"]["rest"]["until"] = time.monotonic() + 60
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)

    assert snap["sessions"][0]["freshness"] == {
        "refreshed_at": "2026-06-29T14:00:00Z",
        "stale": True,
    }


def test_session_freshness_advances_on_confirmed_current_304():
    fingerprint = (("github.com", "o", "r", "feature"),)
    results = [{"pulls": [{"number": 1}], "_fresh": False, "_stale": False}]
    out = refresh._session_freshness("s1", fingerprint, results, "2026-06-29T14:05:00Z")
    assert out == {"refreshed_at": "2026-06-29T14:05:00Z", "stale": False}


def test_session_freshness_advances_on_confirmed_current_zero_prs():
    # A repo with zero open PRs, confirmed current via 304 (_fresh=False on the
    # rich-cache branch, _stale=False). The dropped not-pulls heuristic used to
    # wrongly mark this stale and freeze the stamp.
    fingerprint = (("github.com", "o", "r", "feature"),)
    results = [{"pulls": [], "_fresh": False, "_stale": False}]
    out = refresh._session_freshness("s1", fingerprint, results, "2026-06-29T14:05:00Z")
    assert out == {"refreshed_at": "2026-06-29T14:05:00Z", "stale": False}


def test_session_freshness_keeps_prior_when_stale():
    fingerprint = (("github.com", "o", "r", "feature"),)
    refresh._session_refresh_cache["s1"] = {"fingerprint": fingerprint, "refreshed_at": "2026-06-29T14:00:00Z"}
    results = [{"pulls": [{"number": 1}], "_fresh": False, "_stale": True}]
    out = refresh._session_freshness("s1", fingerprint, results, "2026-06-29T14:05:00Z")
    assert out == {"refreshed_at": "2026-06-29T14:00:00Z", "stale": True}


def test_graphql_merged_pull_flagged(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    snap = refresh.build_snapshot(
        sessions, env=_Env(), transport=_rich_transport([_gql_node(state="MERGED", merged=True)])
    )
    pull = snap["sessions"][0]["repos"][0]["pulls"][0]
    assert pull["merged"] is True
    assert pull["state"] == "MERGED"


def _expire_graphql_cache():
    """Age every cached GraphQL entry past the DIGEST ceiling (but not the hard
    full ceiling) so the next refresh revalidates even on a REST 304."""
    for entry in refresh._graphql_cache.values():
        entry["fetched_at"] -= refresh.GRAPHQL_DIGEST_STALE + 1
        entry["validated_at"] -= refresh.GRAPHQL_DIGEST_STALE + 1


def test_rest_304_with_fresh_cache_skips_graphql(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    gql = []
    transport = _rich_transport([_gql_node(number=7)], gql=gql)
    # First load: REST reports a change (no cached etag), so GraphQL fires once.
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1
    # Steady state: REST answers 304 and the rich cache is fresh, so NO GraphQL.
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 7


def test_rest_change_triggers_graphql(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    refresh.build_snapshot(sessions, env=_Env(), transport=_rich_transport([_gql_node(number=7)]))
    # A changed PR list (different etag -> REST 200) re-fires GraphQL on the next tick.
    gql = []
    snap = refresh.build_snapshot(
        sessions, env=_Env(), transport=_rich_transport([_gql_node(number=8)], etag='W/"v2"', gql=gql)
    )
    assert len(gql) == 1
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 8


def test_stale_cache_triggers_graphql_on_304(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    refresh.build_snapshot(sessions, env=_Env(), transport=_rich_transport([_gql_node(number=7)]))
    _expire_graphql_cache()
    # REST still answers 304 (unchanged list), but the rich cache is past the
    # digest ceiling and the data really changed (number 7 -> 9): the cheap
    # digest detects the mismatch and the full query fires in the same refresh.
    gql = []
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=_rich_transport([_gql_node(number=9)], gql=gql))
    assert [_is_full_query(r) for r in gql] == [False, True]  # digest first, then rich
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 9


def test_force_refetches_graphql_on_304(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    refresh.build_snapshot(sessions, env=_Env(), transport=_rich_transport([_gql_node(number=7)]))
    # A user-clicked refresh (force=True) re-queries even when REST reports 304
    # and the cache is fresh, surfacing live data over the cached pull.
    gql = []
    snap = refresh.build_snapshot(
        sessions, env=_Env(), transport=_rich_transport([_gql_node(number=8)], gql=gql), force=True
    )
    assert len(gql) == 1
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 8


def test_a_failed_thread_revalidation_is_not_recovered_by_a_rest_304(tmp_path):
    """A full fetch whose thread tail never arrived is a NEW answer that could not
    be published, so the older cache it leaves behind is not revalidated data: a
    later REST 304 (which confirms only the open-PR set) must not serve it as
    current, and only a complete fetch may clear that state."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    # Seed a complete rich answer, with its own freshness stamp.
    seeded = refresh.build_snapshot(sessions, env=_Env(), transport=_rich_transport([_gql_node(number=7)]))
    stamp = seeded["sessions"][0]["freshness"]["refreshed_at"]
    assert seeded["sessions"][0]["freshness"]["stale"] is False

    gql = []

    def handler(request):
        if _is_graphql(request):
            variables = json.loads(request.content.decode()).get("variables", {})
            if "cursor" in variables:
                # The thread continuation never answers: the pull is shown, but
                # its unresolved count is short of the truth.
                return httpx.Response(200, json={"data": {"node": None}})
            if _graphql_kind(request) in {"discover", "detail"}:
                return _passthrough(request, [_gql_node(number=7)])
            if gql is not None:
                gql.append(request)
            short = {
                **_gql_node(number=7),
                "reviewThreads": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}},
            }
            body = {
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                    "repository": _alias_repo(request, {"feature": [short]}),
                }
            }
            return httpx.Response(200, json=body)
        if request.headers.get("If-None-Match") == 'W/"v1"':
            return httpx.Response(304)
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=7)])

    transport = httpx.MockTransport(handler)
    # A forced refresh spends the full query, whose thread tail fails.
    failed = refresh.build_snapshot(sessions, env=_Env(), transport=transport, force=True)
    assert [_is_full_query(r) for r in gql] == [True]
    assert failed["sessions"][0]["freshness"]["stale"] is True
    assert failed["sessions"][0]["freshness"]["refreshed_at"] == stamp

    # Steady state: REST answers 304 and the cache still looks fresh, so before
    # this fix the retained entry was served as current and the stamp advanced
    # with no GraphQL request at all.
    steady = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert steady["sessions"][0]["freshness"]["stale"] is True
    assert steady["sessions"][0]["freshness"]["refreshed_at"] == stamp

    # Once the retry cooldown lapses the pending revalidation is spent, not
    # forgotten: the 304 still cannot stand in for a complete thread read.
    refresh._retry_cooldown.clear()
    retried = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert [_is_full_query(r) for r in gql] == [True, True]
    assert retried["sessions"][0]["freshness"]["stale"] is True


def test_required_check_mode_uses_separate_rich_cache(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    node = _gql_node(number=7)
    node["baseRef"] = {
        "branchProtectionRule": {
            "requiresStatusChecks": True,
            "requiredStatusCheckContexts": ["test"],
            "requiredStatusChecks": [],
        }
    }
    node["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = {
        "state": "FAILURE",
        "contexts": {
            "nodes": [
                {
                    "__typename": "CheckRun",
                    "name": "optional-lint",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://ci/lint",
                },
                {
                    "__typename": "CheckRun",
                    "name": "test",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "detailsUrl": "https://ci/test",
                },
            ]
        },
    }
    gql = []
    transport = _rich_transport([node], gql=gql)
    default_snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1
    assert default_snap["sessions"][0]["repos"][0]["pulls"][0]["checks"]["state"] == "failing"
    required_snap = refresh.build_snapshot(
        sessions,
        env=_Env(),
        transport=transport,
        settings=refresh.SnapshotSettings(required_checks_only=True),
    )
    assert len(gql) == 2
    assert required_snap["sessions"][0]["repos"][0]["pulls"][0]["checks"]["state"] == "succeeded"


def test_ignore_bot_approval_recommendations_uses_separate_rich_cache(tmp_path):
    # Toggling the opt-in setting (off default -> on) changes the rich-cache key's
    # fifth component, so the second refresh must re-query and re-normalize rather
    # than serving a cached pull stuck with the previous setting's review state.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    node = _gql_node(number=7, decision=None)
    rec = {
        "state": "COMMENTED",
        "body": "Recommendation: Approve",
        "author": {"login": "reviewbot", "__typename": "Bot"},
    }
    node["reviews"] = {"nodes": [rec]}
    node["reviewThreads"] = {"nodes": []}
    gql = []
    transport = _rich_transport([node], gql=gql)
    off = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1
    assert off["sessions"][0]["repos"][0]["pulls"][0]["review_state"] == "commented"
    on = refresh.build_snapshot(
        sessions,
        env=_Env(),
        transport=transport,
        settings=refresh.SnapshotSettings(ignore_bot_approval_recommendations=True),
    )
    assert len(gql) == 2  # setting toggle = fresh full query, not a cached pull
    assert on["sessions"][0]["repos"][0]["pulls"][0]["review_state"] == "waiting"


def test_stack_attachment_preserves_native_order_and_mergeability():
    stack = {"pull_requests": [{"number": 11}, {"number": 12}, {"number": 13}]}
    details = {
        11: {
            "number": 11,
            "html_url": "https://github.com/o/r/pull/11",
            "title": "base",
            "state": "open",
            "merged_at": None,
            "draft": False,
            "mergeable_state": "clean",
            "head": {"ref": "base"},
            "base": {"ref": "main"},
        },
        12: {
            "number": 12,
            "html_url": "https://github.com/o/r/pull/12",
            "title": "selected",
            "state": "open",
            "merged_at": None,
            "draft": False,
            "mergeable_state": "clean",
            "head": {"ref": "middle"},
            "base": {"ref": "base"},
        },
        13: {
            "number": 13,
            "html_url": "https://github.com/o/r/pull/13",
            "title": "top",
            "state": "open",
            "merged_at": None,
            "draft": True,
            "mergeable_state": "draft",
            "head": {"ref": "top"},
            "base": {"ref": "middle"},
        },
    }

    def handler(request):
        if request.url.path.endswith("/stacks"):
            return httpx.Response(200, json=[stack])
        if "/pulls/" in request.url.path:
            return httpx.Response(200, json=details[int(request.url.path.rsplit("/", 1)[1])])
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=12)])

    key = ("github.com", "o", "r", "feature")
    results = {key: {"pulls": [_pull(number=12)]}}
    with refresh.GitHubClient(token="token", transport=httpx.MockTransport(handler)) as client:
        refresh._attach_stacks(client, [key], results, force=False)

    pulls = results[key]["pulls"]
    selected = next(pull for pull in pulls if pull["number"] == 12)
    assert [pull["number"] for pull in selected["stack"]] == [11, 12, 13]
    assert [pull["number"] for pull in pulls] == [12, 11, 13]
    assert selected["stack"][1]["mergeable_state"] == "clean"


def test_native_stacks_keep_host_and_repository_identity():
    calls = []
    tokens = {"api.github.com": "public", "a.corp": "only-a", "b.corp": "only-b"}

    def handler(request):
        calls.append(request)
        assert request.headers["Authorization"] == f"Bearer {tokens[request.url.host]}"
        assert request.headers["X-GitHub-Api-Version"] == "2026-03-10"
        if request.url.path.endswith("/stacks"):
            return httpx.Response(200, json=[{"pull_requests": [{"number": 12}]}])
        return httpx.Response(200, json={"number": 12, "title": request.url.host, "state": "open"})

    for host in (GitHubHost.dotcom(), GitHubHost.enterprise("a.corp"), GitHubHost.enterprise("b.corp")):
        for repo in ("r", "other"):
            key = (host.name, "o", repo, "feature")
            api_host = "api.github.com" if host.kind == "dotcom" else host.name
            with refresh.GitHubClient(
                host=host, token=tokens[api_host], transport=httpx.MockTransport(handler)
            ) as client:
                pulls = refresh._fetch_stack(client, key, 12)
                assert pulls is not None
                assert pulls[0]["title"] == api_host
                assert pulls[0]["url"] == f"{host.web_base}/o/{repo}/pull/12"
                assert refresh._fetch_stack(client, key, 12) == pulls
    assert [(r.url.host, r.url.path) for r in calls] == [
        ("api.github.com", "/repos/o/r/stacks"),
        ("api.github.com", "/repos/o/r/pulls/12"),
        ("api.github.com", "/repos/o/other/stacks"),
        ("api.github.com", "/repos/o/other/pulls/12"),
        ("a.corp", "/api/v3/repos/o/r/stacks"),
        ("a.corp", "/api/v3/repos/o/r/pulls/12"),
        ("a.corp", "/api/v3/repos/o/other/stacks"),
        ("a.corp", "/api/v3/repos/o/other/pulls/12"),
        ("b.corp", "/api/v3/repos/o/r/stacks"),
        ("b.corp", "/api/v3/repos/o/r/pulls/12"),
        ("b.corp", "/api/v3/repos/o/other/stacks"),
        ("b.corp", "/api/v3/repos/o/other/pulls/12"),
    ]


@pytest.mark.parametrize("failure_status", [404, 429])
def test_native_stack_failure_does_not_gate_another_host(failure_status):
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(failure_status if request.url.host == "a.corp" else 200, json=[])

    for name in ("a.corp", "b.corp"):
        host = GitHubHost.enterprise(name)
        with refresh.GitHubClient(host=host, token="token", transport=httpx.MockTransport(handler)) as client:
            stack = refresh._fetch_stack(client, (name, "o", "r", "feature"), 12)
            assert stack == (None if name == "a.corp" else [])
    assert calls == ["a.corp", "b.corp"]


def test_stack_cache_ttl_and_evicted_members():
    key = ("github.com", "o", "r", 12)
    old_stack = [{"number": 12}, {"number": 11}]
    refresh._cache_stack(key, old_stack, 100.0)
    assert refresh._stack_cache[("github.com", "o", "r", 11)]["ttl"] == refresh.STACK_CACHE_TTL

    new_stack = [{"number": 12}, {"number": 13}]
    refresh._cache_stack(key, new_stack, 200.0)

    assert ("github.com", "o", "r", 11) not in refresh._stack_cache
    assert refresh._stack_cache[("github.com", "o", "r", 13)]["pulls"] is new_stack


def test_stack_404_is_cached_per_repo_and_retried_after_ttl(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(refresh.time, "monotonic", lambda: now[0])
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(404, json={"message": "Not Found"})

    with refresh.GitHubClient(transport=httpx.MockTransport(handler)) as client:
        assert refresh._fetch_stack(client, ("github.com", "o", "r", "feature"), 12) is None
        assert refresh._fetch_stack(client, ("github.com", "o", "r", "feature"), 13) is None
        assert len(requests) == 1

        now[0] += refresh.STACK_UNSUPPORTED_TTL
        assert refresh._fetch_stack(client, ("github.com", "o", "r", "feature"), 13) is None

    assert len(requests) == 2


def test_missing_stack_member_does_not_mark_stack_endpoint_unsupported():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/stacks"):
            number = int(request.url.params["pull_request"])
            return httpx.Response(200, json=[{"pull_requests": [{"number": number}]}])
        return httpx.Response(404, json={"message": "Not Found"})

    with refresh.GitHubClient(transport=httpx.MockTransport(handler)) as client:
        assert refresh._fetch_stack(client, ("github.com", "o", "r", "feature"), 12) is None
        assert refresh._fetch_stack(client, ("github.com", "o", "r", "feature"), 13) is None

    assert [request.url.path for request in requests] == [
        "/repos/o/r/stacks",
        "/repos/o/r/pulls/12",
        "/repos/o/r/stacks",
        "/repos/o/r/pulls/13",
    ]
    assert refresh._stack_unsupported == {}


def test_failed_stack_refresh_keeps_snapshot_freshness_stale():
    key = ("github.com", "o", "r", "feature")
    cached_pulls = [{"number": 12, "state": "open", "mergeable_state": "clean"}]
    refresh._stack_cache[("github.com", "o", "r", 12)] = {
        "pulls": cached_pulls,
        "fetched_at": 0.0,
        "retry_at": 0.0,
        "ttl": 1.0,
        "stale": False,
    }
    fresh_stamp = "2026-10-01T12:00:00Z"
    assert refresh._session_freshness("s1", (key,), [{}], fresh_stamp) == {
        "refreshed_at": fresh_stamp,
        "stale": False,
    }
    result = {"pulls": [{"number": 12}]}

    def handler(_request):
        return httpx.Response(500, json={"message": "server error"})

    with refresh.GitHubClient(transport=httpx.MockTransport(handler)) as client:
        refresh._attach_stacks(client, [key], {key: result}, force=False)

    assert result["pulls"][0]["stack"] == cached_pulls
    assert refresh._session_freshness("s1", (key,), [result], "2026-10-01T12:05:00Z") == {
        "refreshed_at": fresh_stamp,
        "stale": True,
    }


def test_stack_cache_revalidates_on_forced_refresh():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=[])

    with refresh.GitHubClient(transport=httpx.MockTransport(handler)) as client:
        assert refresh._fetch_stack(client, ("github.com", "o", "r", "feature"), 12) == []
        assert refresh._fetch_stack(client, ("github.com", "o", "r", "feature"), 12) == []
        assert refresh._fetch_stack(client, ("github.com", "o", "r", "feature"), 12, force=True) == []

    assert len(requests) == 2
    assert all(request.url.params["pull_request"] == "12" for request in requests)


def test_stack_fetch_obeys_rest_backoff_and_uses_stale_cache():
    key = ("github.com", "o", "r", 12)
    stale = [{"number": 12, "state": "open"}]
    refresh._stack_cache[key] = {"pulls": stale, "fetched_at": 0.0, "retry_at": 0.0, "ttl": 1.0}
    refresh._backoff["github.com"]["rest"]["until"] = time.monotonic() + 60
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=[])

    with refresh.GitHubClient(transport=httpx.MockTransport(handler)) as client:
        assert refresh._fetch_stack(client, ("github.com", "o", "r", "feature"), 12) == stale
    assert requests == []


def test_stack_rate_limit_arms_stack_backoff_without_primary_backoff():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(429, json={"message": "rate limited"})

    with refresh.GitHubClient(transport=httpx.MockTransport(handler)) as client:
        assert refresh._fetch_stack(client, ("github.com", "o", "r", "feature"), 12) is None
        assert refresh._fetch_stack(client, ("github.com", "o", "r", "feature"), 13) is None

    assert len(requests) == 1
    assert refresh._stack_backoff["github.com"] > time.monotonic()
    assert refresh._backoff["github.com"]["rest"]["until"] == 0.0


@pytest.mark.parametrize(
    ("status", "payload"),
    [(200, {"malformed": True}), (500, {"message": "server error"})],
)
def test_cold_failed_stack_fetch_cools_down_and_retries_after_ttl(monkeypatch, status, payload):
    now = [100.0]
    monkeypatch.setattr(refresh.time, "monotonic", lambda: now[0])
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status, json=payload)

    with refresh.GitHubClient(transport=httpx.MockTransport(handler)) as client:
        for _ in range(3):
            assert refresh._fetch_stack(client, ("github.com", "o", "r", "feature"), 12) is None
        assert len(requests) == 1
        assert refresh._stack_cache[("github.com", "o", "r", 12)]["pulls"] is None

        now[0] += refresh.STACK_CACHE_TTL
        assert refresh._fetch_stack(client, ("github.com", "o", "r", "feature"), 12) is None

    assert len(requests) == 2


def test_failed_stack_refresh_preserves_stale_positive_cache():
    key = ("github.com", "o", "r", 12)
    stale = [{"number": 12, "state": "open"}]
    refresh._stack_cache[key] = {"pulls": stale, "fetched_at": 0.0, "retry_at": 0.0, "ttl": 1.0}

    def handler(_request):
        return httpx.Response(500, json={"message": "server error"})

    with refresh.GitHubClient(transport=httpx.MockTransport(handler)) as client:
        assert refresh._fetch_stack(client, ("github.com", "o", "r", "feature"), 12) == stale


def test_graphql_rate_limit_serves_stale(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    # Seed the cache with a good result, then age it past the ceiling.
    refresh.build_snapshot(sessions, env=_Env(), transport=_rich_transport([_gql_node(number=42)]))
    _expire_graphql_cache()
    # Next refresh hits a GraphQL secondary rate limit: serve the cached pull and arm backoff.
    snap = refresh.build_snapshot(
        sessions,
        env=_Env(),
        transport=_rich_transport([], errors=[{"type": "RATE_LIMITED", "message": "slow down"}]),
    )
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 42
    assert refresh._backoff["github.com"]["graphql"]["until"] > time.monotonic()


def test_discovery_rate_limited_envelope_is_not_an_empty_census():
    # A 200 RATE_LIMITED envelope carries no repository, which used to read as an
    # authoritative "no owned PRs" page. It must instead be reported unknown (so
    # the caller serves fallback rather than caching an empty result), flagged
    # rate-limited, and its spend must still be recorded.
    def handler(_request):
        return httpx.Response(
            200,
            json={
                "data": {"rateLimit": {"cost": 1, "remaining": 4000, "resetAt": "x"}},
                "errors": [{"type": "RATE_LIMITED", "message": "slow down"}],
            },
        )

    observed: list[dict] = []
    with refresh.GitHubClient(transport=httpx.MockTransport(handler)) as client:
        nodes, complete, rate_limited = lookup.discover_pages(client, "o", "r", "feature", observe=observed.append)
    assert nodes == []
    assert complete is False  # unknown, never an empty census
    assert rate_limited is True  # caller arms the shared gate
    assert observed == [{"cost": 1, "remaining": 4000, "resetAt": "x"}]  # spend recorded


@pytest.mark.parametrize("host", ["github.com", "a.corp"])
def test_discovery_envelope_serves_stale_and_arms_backoff(tmp_path, host):
    # End to end: a rate-limited discovery keeps the cached answer instead of
    # publishing an empty pull list, and the next tick is gated.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r", remote=f"https://{host}/o/r.git")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    env = _Env() if host == "github.com" else _MultiHostEnv()
    refresh.build_snapshot(sessions, env=env, transport=_rich_transport([_gql_node(number=42)]))
    _expire_graphql_cache()
    refresh._graphql_budget[host].update({"remaining": None, "valid_until": None})
    # Only a backed-off probe still needs discovery. The branch page carries
    # only foreign same-name PRs, so ownership must go through discovery, which
    # this fixture rate-limits.
    refresh._backoff[host]["rest"]["until"] = time.monotonic() + 60
    foreign = {**_gql_node(number=42), "headRepository": {"name": "r", "owner": {"login": "stranger"}}}

    def handler(request):
        if _is_graphql(request) and json.loads(request.content)["variables"].get("branch"):
            return httpx.Response(
                200,
                json={
                    "data": {"rateLimit": {"cost": 1, "remaining": 4000, "resetAt": "x"}},
                    "errors": [{"type": "RATE_LIMITED", "message": "slow down"}],
                },
            )
        if _is_graphql(request):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 4000, "resetAt": "x"},
                        "repository": _alias_repo(request, {"feature": [foreign]}),
                    }
                },
            )
        if request.headers.get("If-None-Match") == 'W/"v1"':
            return httpx.Response(304)
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=42)])

    snap = refresh.build_snapshot(sessions, env=env, transport=httpx.MockTransport(handler))
    assert [p["number"] for p in snap["sessions"][0]["repos"][0]["pulls"]] == [42]  # stale, not empty
    assert refresh._backoff[host]["graphql"]["until"] > time.monotonic()
    assert refresh._graphql_budget[host]["remaining"] == 4000

    other = "a.corp" if host == "github.com" else "github.com"
    assert refresh._backoff[other]["graphql"]["until"] == 0.0
    assert refresh._graphql_budget[other]["remaining"] is None


def test_graphql_failure_falls_back_to_basic_pulls(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    # First load (no rich cache): REST returns a basic pull, GraphQL errors out.
    # The basic REST pull is served rather than blanking the repo.
    snap = refresh.build_snapshot(
        sessions,
        env=_Env(),
        transport=_rich_transport([_gql_node(number=12)], errors=[{"message": "boom"}]),
    )
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 12


def test_graphql_keeps_partial_data_with_rate_limit_error(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]

    # A GraphQL 200 carrying BOTH repository data and a RATE_LIMITED error: keep
    # the data, but still arm the backoff for the next refresh.
    def handler(request):
        if not _is_graphql(request):
            return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull()])
        if _graphql_kind(request) == "discover":
            return _owned(99)
        body = {
            "data": {
                "rateLimit": {"cost": 1, "remaining": 10, "resetAt": "x"},
                "repository": _alias_repo(request, {"feature": [_gql_node(number=99)]}),
            },
            "errors": [{"type": "RATE_LIMITED", "message": "slow down"}],
        }
        return httpx.Response(200, json=body)

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler))
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 99
    assert refresh._backoff["github.com"]["graphql"]["until"] > time.monotonic()


# --- rate-limit notice (issue #20) ---


def test_forced_refresh_during_backoff_emits_one_notice(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    times = iter(["2026-06-29T14:00:00Z", "2026-06-29T14:05:00Z", "2026-06-29T14:06:00Z"])
    monkeypatch.setattr(refresh, "_utc_now_iso", lambda: next(times))
    refresh.build_snapshot(sessions, env=_Env(), transport=_rich_transport([_gql_node(number=42)]))
    _expire_graphql_cache()
    # A GraphQL secondary rate limit on a forced refresh: serve stale + announce.
    rl = _rich_transport([], errors=[{"type": "RATE_LIMITED", "message": "slow down"}])
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=rl, force=True)
    notice = snap.get("rate_limit_notice")
    assert notice is not None
    assert notice["reset_known"] is False  # errors-only response carries no resetAt
    assert snap["sessions"][0]["freshness"] == {
        "refreshed_at": "2026-06-29T14:00:00Z",
        "stale": True,
    }
    # A second forced refresh in the same window must not re-announce.
    snap2 = refresh.build_snapshot(sessions, env=_Env(), transport=rl, force=True)
    assert "rate_limit_notice" not in snap2


def test_background_refresh_never_emits_notice(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    # Block BOTH budgets so no HTTP fires (a graphql-only backoff would leave the
    # REST probe free to run, #62).
    refresh._backoff["github.com"]["rest"].update({"until": time.monotonic() + 300, "reset_known": True})
    refresh._backoff["github.com"]["graphql"].update({"until": time.monotonic() + 300, "reset_known": True})

    def boom(request):
        raise AssertionError("HTTP must not be called during backoff")

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(boom), force=False)
    assert "rate_limit_notice" not in snap


@pytest.mark.parametrize(("first_api", "second_api"), [("rest", "graphql"), ("graphql", "rest")])
def test_one_host_notice_does_not_suppress_an_overlapping_host(monkeypatch, first_api, second_api):
    now = [1000.0]
    monkeypatch.setattr(refresh.time, "monotonic", lambda: now[0])
    refresh._set_backoff(first_api, host="a.corp")
    first = refresh._forced_rate_limit_notice(force=True)["rate_limit_notice"]
    assert (first["host"], first["budget"]) == ("a.corp", first_api)

    now[0] = 1010.0
    refresh._set_backoff(second_api, host="b.corp")
    # Let A expire while B's overlapping window remains active: B still deserves a notice.
    now[0] = 1061.0
    second = refresh._forced_rate_limit_notice(force=True).get("rate_limit_notice")
    assert second is not None
    assert (second["host"], second["budget"]) == ("b.corp", second_api)
    assert second["seconds"] == pytest.approx(9.0)
    assert refresh._forced_rate_limit_notice(force=True) == {}


def test_forced_refresh_announces_only_one_unannounced_host_at_a_time(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(refresh.time, "monotonic", lambda: now[0])
    refresh._set_backoff("rest", host="a.corp")
    now[0] = 1010.0
    refresh._set_backoff("graphql", host="b.corp")
    assert refresh._forced_rate_limit_notice(force=False) == {}
    assert refresh._rate_limit_status()["hosts"] == ["a.corp", "b.corp"]

    first = refresh._forced_rate_limit_notice(force=True)["rate_limit_notice"]
    assert first.get("host") == "b.corp"
    assert first["budget"] == "graphql"
    # Announcing B must neither consume A nor hide either host from the pane.
    assert refresh._rate_limit_status()["hosts"] == ["a.corp", "b.corp"]
    second = refresh._forced_rate_limit_notice(force=True)["rate_limit_notice"]
    assert (second["host"], second["budget"]) == ("a.corp", "rest")
    assert refresh._forced_rate_limit_notice(force=True) == {}


def test_host_new_window_rearms_notice_while_another_host_remains_limited(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(refresh.time, "monotonic", lambda: now[0])
    refresh._set_backoff("rest", host="a.corp")
    refresh._forced_rate_limit_notice(force=True)
    now[0] = 1010.0
    refresh._set_backoff("graphql", host="b.corp")
    refresh._forced_rate_limit_notice(force=True)
    now[0] = 1061.0
    refresh._set_backoff("graphql", host="a.corp")
    notice = refresh._forced_rate_limit_notice(force=True).get("rate_limit_notice")
    assert notice is not None
    assert (notice["host"], notice["budget"]) == ("a.corp", "graphql")
    assert refresh._forced_rate_limit_notice(force=True) == {}


def test_same_host_overlapping_budgets_share_one_notice_window(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(refresh.time, "monotonic", lambda: now[0])
    refresh._set_backoff("rest", host="a.corp")
    assert refresh._forced_rate_limit_notice(force=True)["rate_limit_notice"]["host"] == "a.corp"
    now[0] = 1010.0
    refresh._set_backoff("graphql", host="a.corp")
    assert refresh._forced_rate_limit_notice(force=True) == {}
    now[0] = 1061.0
    refresh._set_backoff("rest", host="a.corp")
    assert refresh._forced_rate_limit_notice(force=True) == {}
    now[0] = 1122.0
    refresh._set_backoff("graphql", host="a.corp")
    assert refresh._forced_rate_limit_notice(force=True)["rate_limit_notice"]["host"] == "a.corp"


def test_known_reset_marks_notice_reset_known(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    reset_at = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()

    # 200 with data but a near-spent budget and a real resetAt: arms a known reset.
    def handler(request):
        if not _is_graphql(request):
            return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull()])
        if _graphql_kind(request) == "discover":
            return _owned(99)
        body = {
            "data": {
                "rateLimit": {"remaining": 10, "resetAt": reset_at},
                "repository": _alias_repo(request, {"feature": [_gql_node(number=7)]}),
            }
        }
        return httpx.Response(200, json=body)

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler), force=True)
    notice = snap.get("rate_limit_notice")
    assert notice is not None
    assert notice["reset_known"] is True
    assert notice["seconds"] > 0


# --- cross-key GraphQL batching (#25) ---


def _batched_handler(by_branch, *, gql=None, etag='W/"v1"'):
    """Token-path transport whose GraphQL response aliases per-branch nodes from
    ``by_branch`` (keyed by branch name), so several same-repo branches resolve
    from one batched query."""
    by_branch = {branch: [{**node, "headRefName": branch} for node in nodes] for branch, nodes in by_branch.items()}

    def handler(request):
        if _is_graphql(request):
            variables = json.loads(request.content.decode()).get("variables", {})
            if "branch" in variables:
                branch = variables.get("branch")
                return _passthrough(request, by_branch.get(branch, []))
            if gql is not None:
                gql.append(request)
            body = {
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                    "repository": _alias_repo(request, by_branch),
                }
            }
            return httpx.Response(200, json=body)
        if request.headers.get("If-None-Match") == etag:
            return httpx.Response(304)
        # The REST list must agree with the rich set: a warm rich cache is only
        # served while both describe the same open PRs, and the 304 path serves
        # whatever this first response cached.
        branch = request.url.params.get("head", ":feature").split(":", 1)[1]
        return httpx.Response(
            200,
            headers={"ETag": etag},
            json=[_pull(number=node["number"], branch=branch) for node in by_branch.get(branch, [])],
        )

    return httpx.MockTransport(handler)


def test_same_repo_branches_share_one_graphql_query(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "a", branch="b1")
    _make_repo(ws / "b", branch="b2")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    gql = []
    transport = _batched_handler({"b1": [_gql_node(number=1)], "b2": [_gql_node(number=2)]}, gql=gql)
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    # Two branches of one repo collapse into ONE batched GraphQL query, not two,
    # and each alias normalizes back to its own branch.
    assert len(gql) == 1
    nums = sorted(r["pulls"][0]["number"] for r in snap["sessions"][0]["repos"] if r["pulls"])
    assert nums == [1, 2]


def test_partial_alias_failure_isolates_to_its_key(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "a", branch="b1")
    _make_repo(ws / "b", branch="b2")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    # Seed both branches' rich cache (numbers 1 and 2).
    seeds = {"b1": [_gql_node(number=1)], "b2": [_gql_node(number=2)]}
    refresh.build_snapshot(sessions, env=_Env(), transport=_batched_handler(seeds))

    # Forced refresh where the b2-branch alias (b1, by sorted order) errors via
    # errors[].path while the b1-branch alias (b0) returns fresh data. The REST
    # probe answers 304 (open-PR list unchanged), so the failed alias keeps its
    # stale RICH cache rather than dropping to the basic pulls (#33 only prefers
    # basic when REST reports a change).
    def handler(request):
        if _is_graphql(request):
            kind = _graphql_kind(request)
            if kind == "discover":
                # Discovery sees each branch's own PR plus the one its good
                # alias produced, so a failing alias cannot blank that key.
                branch = json.loads(request.content.decode())["variables"]["branch"]
                return _owned(*(1, 11) if branch == "b1" else (2,), branch=branch)
            if kind == "detail":
                # Rich pages carry both owned PRs, so nothing is missing from
                # the page: a detail fetch here would mean the recovery path
                # over-fetched, which the empty answer surfaces.
                return httpx.Response(200, json={"data": {"rateLimit": {"remaining": 5000}, "repository": None}})
            body = {
                "data": {
                    "rateLimit": {"remaining": 5000, "resetAt": "x"},
                    "repository": {
                        "b0": {
                            "nodes": [
                                {**_gql_node(number=1), "headRefName": "b1"},
                                {**_gql_node(number=11), "headRefName": "b1"},
                            ]
                        },
                        "b1": None,
                    },
                },
                "errors": [{"type": "SERVICE", "message": "boom", "path": ["repository", "b1"]}],
            }
            return httpx.Response(200, json=body)
        # REST probes report each branch's open-PR set, including the PR its rich
        # alias produced (#11 for b1), so one ETag covers both branches without
        # the probe reporting a change between them.
        branch = request.url.params.get("head", ":x").split(":", 1)[1]
        numbers = [11] if branch == "b1" else [n["number"] for n in seeds.get(branch, [])]
        listed = [_pull(number=n, branch=branch) for n in numbers]
        if request.headers.get("If-None-Match") == 'W/"v1"':
            return httpx.Response(304)
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=listed)

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler), force=True)
    by_branch = {r["branch"]: r for r in snap["sessions"][0]["repos"]}
    # b1's own alias (b0) answered, publishing the PRs it owns (#1 and #11)
    # before b1's alias failed; the failed alias must not blank that key.
    assert sorted(p["number"] for p in by_branch["b1"]["pulls"]) == [1, 11]
    # b2's alias failed and it has no prior rich cache, so it serves its own
    # basic REST pulls only: the sibling's data never leaks across keys.
    assert [p["number"] for p in by_branch["b2"]["pulls"]] == [2]
    assert by_branch["b1"]["error"] is None
    assert by_branch["b2"]["error"] is None


def test_branch_page_off_the_rich_page_is_recovered_by_number(tmp_path):
    # The rich documents ask for ``first: 3`` of a branch's PRs. When discovery
    # proves an owned PR exists but the page did not carry it, the PR is fetched
    # by number: an empty result would silently hide a real PR behind a cached
    # "no PR" answer, which is exactly the data loss #129 must not reintroduce.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    own = _gql_node(number=1)
    crowded = [_gql_node(number=n) for n in (2, 3, 4)]  # fill ``first: 3``

    def handler(request):
        if _is_graphql(request):
            kind = _graphql_kind(request)
            if kind == "discover":
                return _owned(1, 2, 3, 4)
            if kind == "detail":
                number = json.loads(request.content.decode())["variables"]["number"]
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "rateLimit": {"remaining": 5000, "resetAt": "x"},
                            "repository": {"pullRequest": own if number == 1 else None},
                        }
                    },
                )
            body = {
                "data": {
                    "rateLimit": {"remaining": 5000, "resetAt": "x"},
                    "repository": _alias_repo(request, {"feature": crowded}),
                }
            }
            return httpx.Response(200, json=body)
        # The probe lists the owned PR the page omits (a real
        # ``head=owner:branch`` probe always would), so REST coverage fails and
        # discovery is what recovers it.
        listed = [_pull(1), *[_pull(n["number"]) for n in crowded]]
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=listed)

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler))
    numbers = sorted(p["number"] for p in snap["sessions"][0]["repos"][0]["pulls"])
    assert 1 in numbers  # recovered, though the bounded page omitted it
    assert numbers == [1, 2, 3, 4]


def test_omitted_merged_pr_is_not_recovered_by_number(tmp_path):
    """Only OPEN PRs are recovered from past the bounded page. The rich page
    carries merged PRs as historical entries on its own; recovering every
    omitted merged PR would spend one serial detail query each, every tick."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    crowded = [_gql_node(number=n) for n in (2, 3, 4)]
    details: list[int] = []

    def owned_with_merged(*numbers):
        response = _owned(*numbers)
        payload = json.loads(response.content)
        for node in payload["data"]["repository"]["pullRequests"]["nodes"]:
            if node["number"] == 5:
                node["state"] = "MERGED"
        return httpx.Response(200, json=payload)

    def handler(request):
        if _is_graphql(request):
            kind = _graphql_kind(request)
            if kind == "discover":
                return owned_with_merged(2, 3, 4, 5)  # PR 5 is an omitted MERGED PR
            if kind == "detail":
                details.append(_detail_number(request))
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "rateLimit": {"remaining": 5000, "resetAt": "x"},
                            "repository": {"pullRequest": _gql_node(number=details[-1])},
                        }
                    },
                )
            # The page omits one open PR the REST probe lists (foreign
            # same-name PRs fill ``first: 3``), so REST coverage fails and
            # discovery runs: only then is the OPEN-only recovery filter
            # observable on the omitted MERGED PR 5.
            page_nodes = [
                *crowded[:2],
                {**_gql_node(number=99), "headRepository": {"name": "r", "owner": {"login": "stranger"}}},
            ]
            body = {
                "data": {
                    "rateLimit": {"remaining": 5000, "resetAt": "x"},
                    "repository": _alias_repo(request, {"feature": page_nodes}),
                }
            }
            return httpx.Response(200, json=body)
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(n["number"]) for n in crowded])

    # A backed-off probe keeps its cached list, which is the only state that
    # still needs discovery: only then is the OPEN-only recovery filter
    # observable on the omitted MERGED PR 5.
    refresh._etag_cache[("github.com", "o", "r", "feature", "o", "r")] = {
        "etag": 'W/"v1"',
        "pulls": refresh._trim([_pull(n["number"]) for n in crowded]),
    }
    refresh._backoff["github.com"]["rest"]["until"] = time.monotonic() + 60

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler))
    numbers = sorted(p["number"] for p in snap["sessions"][0]["repos"][0]["pulls"])
    assert 5 not in numbers  # the omitted merged PR was not fetched by number
    assert 5 not in details  # and no detail query was spent on it


def test_many_branches_chunk_into_multiple_queries(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    count = refresh.MAX_GRAPHQL_ALIASES + 2
    for i in range(count):
        _make_repo(ws / f"r{i}", branch=f"feat{i}")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    gql = []
    refresh.build_snapshot(sessions, env=_Env(), transport=_batched_handler({}, gql=gql))
    # More branches than the alias cap split across multiple serial queries.
    assert len(gql) == 2


# --- state-aware staleness (#26) ---


def _running_node(number=7):
    node = _gql_node(number=number, decision=None)
    node["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = {
        "state": "PENDING",
        "contexts": {
            "nodes": [
                {"__typename": "CheckRun", "name": "ci", "status": "IN_PROGRESS", "conclusion": None, "detailsUrl": "u"}
            ]
        },
    }
    return node


def _age_cache(seconds):
    for entry in refresh._graphql_cache.values():
        entry["fetched_at"] -= seconds
        entry["validated_at"] -= seconds


def test_active_ci_refreshes_before_the_300s_ceiling(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    gql = []
    transport = _rich_transport([_running_node(7)], gql=gql)
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1
    # Past the short active ceiling but far under 300s; REST still 304. A running
    # check means the cache is active, so GraphQL re-fires to catch the CI result.
    _age_cache(refresh.GRAPHQL_ACTIVE_DIGEST_STALE + 1)
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 2
    assert not _is_full_query(gql[-1])  # active-ceiling revalidation is the cheap digest, not the rich query


def test_terminal_state_holds_cache_until_the_300s_ceiling(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    gql = []
    transport = _rich_transport([_gql_node(number=7)], gql=gql)  # SUCCESS check, approved -> terminal
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1
    # Same age, but a terminal cache is not active, so the short ceiling does not
    # apply and a 304 holds the cache (no GraphQL) until the 300s ceiling.
    _age_cache(refresh.GRAPHQL_ACTIVE_DIGEST_STALE + 1)
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1


def test_waiting_review_is_not_treated_as_active(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    node = _gql_node(number=7, decision=None)
    node["commits"]["nodes"] = []  # no checks -> checks is None
    node["reviewThreads"]["nodes"] = []  # no unresolved threads -> review_state waiting
    gql = []
    transport = _rich_transport([node], gql=gql)
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1
    # Awaiting review (no running CI) is NOT active: it must not burn a GraphQL
    # query every tick, so the short ceiling does not apply.
    _age_cache(refresh.GRAPHQL_ACTIVE_DIGEST_STALE + 1)
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1


# --- reviewThreads pagination (#28) ---


def _thread(path, body, resolved=False):
    return {
        "isResolved": resolved,
        "path": path,
        "line": 1,
        "comments": {"nodes": [{"author": {"login": "al"}, "bodyText": body, "url": f"https://c/{path}"}]},
    }


def test_review_threads_paginate_beyond_the_first_page(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    base = _gql_node(number=7)
    base["reviewThreads"] = {
        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
        "nodes": [_thread("a.py", "first")],
    }

    def handler(request):
        if _is_graphql(request):
            if _graphql_kind(request) == "discover":
                return _owned(7)
            query = json.loads(request.content.decode())["query"]
            if "$id: ID!" in query:  # follow-up page for one PR
                page = {
                    "data": {
                        "rateLimit": {"remaining": 5000, "resetAt": "x"},
                        "node": {
                            "reviewThreads": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [_thread("b.py", "second")],
                            }
                        },
                    }
                }
                return httpx.Response(200, json=page)
            body = {
                "data": {
                    "rateLimit": {"remaining": 5000, "resetAt": "x"},
                    "repository": _alias_repo(request, {"feature": [base]}),
                }
            }
            return httpx.Response(200, json=body)
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull()])

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler))
    comments = snap["sessions"][0]["repos"][0]["pulls"][0]["comments"]
    # Both pages' unresolved comments surface, not just the first page.
    assert comments["unresolved"] == 2
    assert [c["path"] for c in comments["items"]] == ["a.py", "b.py"]


def test_thread_pagination_stops_and_backs_off_on_rate_limit(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    base = _gql_node(number=7)
    base["reviewThreads"] = {
        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
        "nodes": [_thread("a.py", "first")],
    }

    def handler(request):
        if _is_graphql(request):
            if _graphql_kind(request) == "discover":
                return _owned(7)
            query = json.loads(request.content.decode())["query"]
            if "$id: ID!" in query:  # follow-up page hits a secondary rate limit
                return httpx.Response(200, json={"errors": [{"type": "RATE_LIMITED", "message": "slow down"}]})
            body = {
                "data": {
                    "rateLimit": {"remaining": 5000, "resetAt": "x"},
                    "repository": _alias_repo(request, {"feature": [base]}),
                }
            }
            return httpx.Response(200, json=body)
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull()])

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler))
    comments = snap["sessions"][0]["repos"][0]["pulls"][0]["comments"]
    # The first page survives (never blanked) and the rate limit arms the backoff.
    assert comments["unresolved"] == 1
    assert [c["path"] for c in comments["items"]] == ["a.py"]
    assert refresh._backoff["github.com"]["graphql"]["until"] > time.monotonic()
    assert snap["sessions"][0].get("freshness") is None


def test_a_short_thread_tail_keeps_the_pull_but_not_a_current_stamp(tmp_path):
    """The unresolved count comes from every thread page, so a tail that never
    arrived leaves the pull on the row yet must not be published as current."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    base = _gql_node(number=7)
    base["reviewThreads"] = {
        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
        "nodes": [_thread("a.py", "first")],
    }

    def handler(request):
        if _is_graphql(request):
            if _graphql_kind(request) == "discover":
                return _owned(7)
            query = json.loads(request.content.decode())["query"]
            if "$id: ID!" in query:  # the tail page never arrives
                return httpx.Response(502)
            body = {
                "data": {
                    "rateLimit": {"remaining": 5000, "resetAt": "x"},
                    "repository": _alias_repo(request, {"feature": [base]}),
                }
            }
            return httpx.Response(200, json=body)
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull()])

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler))

    assert [pull["number"] for pull in snap["sessions"][0]["repos"][0]["pulls"]] == [7]
    # A short tail undercounts unresolved comments, so no current stamp is claimed.
    assert snap["sessions"][0].get("freshness") is None


def test_a_thread_read_stopped_at_the_cap_is_cached_as_current(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    now = [time.monotonic()]
    monkeypatch.setattr(refresh.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(refresh, "MAX_REVIEW_THREADS", 1)
    node = _gql_node(number=7)
    node["reviewThreads"] = {
        "totalCount": 2,
        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
        "nodes": [_thread("a.py", "first")],
    }
    gql = []
    transport = _rich_transport([node], gql=gql)

    first = refresh.build_snapshot(sessions, env=_Env(), transport=transport)["sessions"][0]
    assert (first.get("freshness") or {}).get("stale") is False
    assert first["repos"][0]["pulls"][0]["comments"].get("read") == 1

    gql.clear()
    now[0] += refresh.GRAPHQL_RETRY_COOLDOWN + 1
    second = refresh.build_snapshot(sessions, env=_Env(), transport=transport)["sessions"][0]
    assert not any(_is_full_query(request) for request in gql)
    assert second["freshness"]["stale"] is False


def test_an_errored_thread_page_still_reads_the_pages_after_it(tmp_path):
    """A field error on one page is partial data, not the end of the connection:
    the later pages still hold comments the row has to count."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    base = _gql_node(number=7)
    base["reviewThreads"] = {
        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
        "nodes": [_thread("a.py", "first")],
    }
    pages = []

    def handler(request):
        if _is_graphql(request):
            if _graphql_kind(request) == "discover":
                return _owned(7)
            query = json.loads(request.content.decode())["query"]
            if "$id: ID!" in query:
                pages.append(1)
                tail = {
                    "rateLimit": {"remaining": 5000, "resetAt": "x"},
                    "node": {
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": len(pages) == 1, "endCursor": "c2"},
                            "nodes": [_thread(f"{len(pages)}.py", "more")],
                        }
                    },
                }
                if len(pages) == 1:  # this page errors but still offers the next
                    return httpx.Response(200, json={"data": tail, "errors": [{"message": "boom"}]})
                return httpx.Response(200, json={"data": tail})
            body = {
                "data": {
                    "rateLimit": {"remaining": 5000, "resetAt": "x"},
                    "repository": _alias_repo(request, {"feature": [base]}),
                }
            }
            return httpx.Response(200, json=body)
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull()])

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler))
    comments = snap["sessions"][0]["repos"][0]["pulls"][0]["comments"]

    assert [c["path"] for c in comments["items"]] == ["a.py", "1.py", "2.py"]
    # Part of the answer was errored, so it still cannot claim to be current.
    assert snap["sessions"][0].get("freshness") is None


def test_graphql_backoff_does_not_block_rest_probe(tmp_path):
    # The core of #62: with only the GraphQL budget exhausted, the cheap REST
    # probe must still run and discover the branch's open PR. GraphQL must not be
    # contacted (its gate is armed), and the REST gate must stay clear.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    refresh._backoff["github.com"]["graphql"]["until"] = time.monotonic() + 300

    def handler(request):
        if _is_graphql(request):
            raise AssertionError("GraphQL must not be called while its budget is backed off")
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=77)])

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler))
    # The PR is discovered via REST (basic shape) rather than hidden as "no open PR".
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 77
    assert refresh._backoff["github.com"]["rest"]["until"] <= time.monotonic()  # REST budget never gated


def test_rest_probe_pages_past_another_repo_sharing_the_branch(tmp_path):
    # #130 review: ``head=owner:branch`` matches the branch in every repository
    # that owner has, so another repo's PRs can fill the first page and hide this
    # checkout's PR. The probe pages past them, and a result that needed a second
    # page stores no ETag, since a 304 on page one would claim the rest unchanged.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    pages = []

    def handler(request):
        if not request.url.path.endswith("/pulls"):
            return httpx.Response(404)
        if request.headers.get("If-None-Match"):
            raise AssertionError("a paginated probe must not validate with page one's ETag")
        page = int(request.url.params.get("page", "1"))
        pages.append(page)
        # Page one's ETag must not end up stored: the short second page holds a
        # PR page one cannot validate, so the next tick has to re-read both.
        if page == 1:
            return httpx.Response(
                200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=n, repo="other") for n in range(100)]
            )
        return httpx.Response(200, headers={"ETag": 'W/"v2"'}, json=[_pull(number=12)])

    transport = httpx.MockTransport(handler)
    snap = refresh.build_snapshot(sessions, env=_NoToken(), transport=transport)
    repo = snap["sessions"][0]["repos"][0]
    assert [p["number"] for p in repo["pulls"]] == [12]
    assert pages == [1, 2]

    key = ("github.com", *lookup.pull_keys([("o", "r")], "feature")[0])
    assert refresh._etag_cache[key] == {"etag": None, "pulls": repo["pulls"]}

    # The next tick re-reads every page instead of trusting a one-page 304.
    refresh.build_snapshot(sessions, env=_NoToken(), transport=transport)
    assert pages == [1, 2, 1, 2]


class _PagingClient:
    """REST probe stub whose scripted answers are consumed one request at a time."""

    def __init__(self, answers, host=None):
        self.host = host or GitHubHost.dotcom()
        self.answers = list(answers)
        self.calls = []

    def _next(self, label):
        self.calls.append(label)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def get_json_conditional(self, path, params, etag):
        return self._next(("conditional", etag))

    def get_json(self, path, params):
        return self._next(("page", params.get("page")))


@pytest.mark.parametrize("host", ["github.com", "a.corp"])
def test_rest_probe_arms_backoff_when_a_later_page_is_rate_limited(host):
    # A rate limit on page two is still a rate limit: it must arm the REST gate
    # and must not leave a partial list behind as this key's cached pulls.
    key = (host, *lookup.pull_keys([("o", "r")], "feature")[0])
    client = _PagingClient(
        [
            (200, 'W/"v1"', [_pull(number=n, repo="other") for n in range(100)]),
            RateLimitedError(),
        ],
        host=GitHubHost.dotcom() if host == "github.com" else GitHubHost.enterprise(host),
    )
    changed, pulls, fresh = refresh._rest_probe(client, key)
    assert (changed, pulls, fresh) == (True, [], False)
    assert refresh._backoff[host]["rest"]["until"] > time.monotonic()
    assert key not in refresh._etag_cache

    other = "a.corp" if host == "github.com" else "github.com"
    assert refresh._backoff[other]["rest"]["until"] == 0.0


def test_rest_probe_keeps_last_complete_list_when_a_later_page_fails():
    # One blip on page two must not replace a complete cached list with page
    # one's partial one: an owned PR on page two would disappear from every
    # fallback until pagination happened to succeed again.
    key = ("github.com", *lookup.pull_keys([("o", "r")], "feature")[0])
    owned = _pull(number=12)
    assert refresh._rest_probe(_PagingClient([(200, 'W/"v1"', [owned])]), key) == (
        True,
        refresh._trim([owned]),
        True,
    )
    cached = dict(refresh._etag_cache[key])

    failed = _PagingClient(
        [
            (200, 'W/"v2"', [_pull(number=n, repo="other") for n in range(100)]),
            ApiError(502, "boom"),
        ]
    )
    assert refresh._rest_probe(failed, key) == (False, cached["pulls"], False)
    assert refresh._etag_cache[key] == cached


def test_changed_rest_overrides_stale_empty_rich_cache(tmp_path):
    # #33 / #62 residual: a branch whose rich cache is EMPTY (GraphQL previously
    # saw no PR) gets a PR opened while GraphQL is rate-limited. The REST probe
    # reports the list changed, so the fresh basic pulls win over the stale empty
    # rich cache instead of the pane showing "no open PR".
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    # Seed: GraphQL returns no nodes -> rich cache is [] for this branch.
    refresh.build_snapshot(sessions, env=_Env(), transport=_rich_transport([]))
    # Now a PR exists: REST returns it under a NEW etag (changed), GraphQL is rate
    # limited. Forced so the staleness gate does not short-circuit the fetch.
    rl = _rich_transport([], errors=[{"type": "RATE_LIMITED", "message": "slow down"}], etag='W/"v2"')
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=rl, force=True)
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 12


def test_snapshot_reports_active_rate_limit_regardless_of_force(tmp_path):
    # #62 surfacing: build_snapshot carries the current backoff state so the pane
    # can show a note on a background (force=False) refresh, not only when forced.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    refresh._backoff["github.com"]["graphql"]["until"] = time.monotonic() + 300

    snap = refresh.build_snapshot(
        sessions, env=_Env(), transport=httpx.MockTransport(lambda _r: httpx.Response(304)), force=False
    )
    assert snap["rate_limit"]["budget"] == "graphql"


def test_snapshot_omits_rate_limit_when_clear(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    snap = refresh.build_snapshot(sessions, env=_NoToken(), transport=_transport([_pull()]))
    assert "rate_limit" not in snap


# --- snapshot persistence for instant repaint on restart (#63) ---


def test_save_load_snapshot_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    snap = {"sessions": [{"session_id": "s1", "repos": []}], "version": 2, "auth": {"github.com": {"present": True}}}
    refresh.save_snapshot(snap)
    assert refresh._snapshot_cache_path().parent == tmp_path / "agent-of-empires" / "github-plugin"
    assert refresh.load_snapshot() == snap


def test_save_snapshot_skips_empty_sessions(tmp_path, monkeypatch):
    # A transient "no sessions" blip must not erase a useful cache.
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    refresh.save_snapshot({"version": 2, "sessions": [{"session_id": "s1", "repos": []}]})
    refresh.save_snapshot({"sessions": []})
    assert refresh.load_snapshot()["sessions"] == [{"session_id": "s1", "repos": []}]


def test_load_snapshot_missing_returns_none(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert refresh.load_snapshot() is None


def test_load_snapshot_corrupt_returns_none(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    path = refresh._snapshot_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert refresh.load_snapshot() is None


def test_load_snapshot_wrong_shape_returns_none(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    path = refresh._snapshot_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"sessions": "nope"}), encoding="utf-8")
    assert refresh.load_snapshot() is None


# --- two-tier digest refresh (#69) ---


def _is_full_query(request):
    """The rich query carries the PRConnection fragment; the digest does not."""
    return b"PRConnection" in request.content


def test_expired_ceiling_with_unchanged_data_sends_no_full_query(tmp_path):
    # The #69 reproduce: a background tick past the freshness ceiling where
    # GitHub reports nothing changed must NOT spend a full-cost rich query.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    gql = []
    transport = _rich_transport([_gql_node(number=7)], gql=gql)
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1  # cold fill is the full query
    _expire_graphql_cache()
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    full = [r for r in gql[1:] if _is_full_query(r)]
    assert full == []  # unchanged data revalidates via the cheap digest only
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 7


def test_digest_match_advances_freshness_and_rearms_window(tmp_path, monkeypatch):
    # A digest match is a revalidation: the freshness stamp advances and the
    # digest window re-arms, so the immediately following tick sends nothing.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    times = iter(["2026-06-29T14:00:00Z", "2026-06-29T14:05:00Z", "2026-06-29T14:06:00Z"])
    monkeypatch.setattr(refresh, "_utc_now_iso", lambda: next(times))
    gql = []
    transport = _rich_transport([_gql_node(number=7)], gql=gql)
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    _expire_graphql_cache()
    second = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 2  # cold full + one digest
    assert second["sessions"][0]["freshness"] == {"refreshed_at": "2026-06-29T14:05:00Z", "stale": False}
    third = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 2  # window re-armed: no GraphQL at all
    assert third["sessions"][0]["freshness"] == {"refreshed_at": "2026-06-29T14:06:00Z", "stale": False}


def test_full_ceiling_bypasses_digest(tmp_path):
    # Past the HARD full ceiling the rich query fires directly, no digest probe:
    # the digest cannot see everything the pane renders (comment edits, per-check
    # churn under an unchanged rollup), so its false negatives must be bounded.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    gql = []
    transport = _rich_transport([_gql_node(number=7)], gql=gql)
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    for entry in refresh._graphql_cache.values():
        entry["fetched_at"] -= refresh.GRAPHQL_FULL_MAX_STALE + 1
        entry["validated_at"] -= refresh.GRAPHQL_FULL_MAX_STALE + 1
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert [_is_full_query(r) for r in gql] == [True, True]


def test_digest_validation_does_not_reset_full_ceiling(tmp_path):
    # Digest matches keep bumping validated_at, but fetched_at only moves on a
    # real full query; once the hard ceiling passes, the full query fires even
    # though every digest matched.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    gql = []
    transport = _rich_transport([_gql_node(number=7)], gql=gql)
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    _expire_graphql_cache()
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)  # digest match
    assert [_is_full_query(r) for r in gql] == [True, False]
    for entry in refresh._graphql_cache.values():
        entry["fetched_at"] -= refresh.GRAPHQL_FULL_MAX_STALE + 1  # only the FULL clock ages
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert [_is_full_query(r) for r in gql] == [True, False, True]


def test_failed_full_after_digest_mismatch_cools_down(tmp_path):
    # The #69 anti-burn-loop: digest mismatch promotes to a full query; the full
    # query fails with a non-rate error; the next tick must serve stale instead
    # of re-spending digest + full every tick until the cooldown passes.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    refresh.build_snapshot(sessions, env=_Env(), transport=_rich_transport([_gql_node(number=7)]))

    gql = []

    def handler(request):
        if _is_graphql(request):
            if _graphql_kind(request) == "discover":
                # Discovery returns numbers only; the rich/digest fixtures below
                # are the authority on head identity. It sees exactly the PR the
                # digest page carries, so no by-number recovery interleaves with
                # the digest -> full sequence under test.
                return _owned(7)
            gql.append(request)
            if _is_full_query(request):
                return httpx.Response(500, text="boom")
            body = {
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                    # Same owned PR as the cache, but its head moved: a genuine
                    # digest mismatch that must promote to the full query. Adding
                    # a foreign PR here instead would make discovery demand a
                    # by-number recovery, which would mask the tier under test.
                    "repository": _alias_repo(request, {"feature": [{**_gql_node(number=7), "headRefOid": "moved"}]}),
                }
            }
            return httpx.Response(200, json=body)
        if request.headers.get("If-None-Match") == 'W/"v1"':
            return httpx.Response(304)
        # The REST page mirrors the rich nodes this transport fronts (#7), so
        # the conditional probe reports no change: this tick is driven by the
        # aged digest clock, not by a REST-detected PR-set change.
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=7)])

    transport = httpx.MockTransport(handler)
    # Keep the rich entry validated *recently* (only the digest clock ages), so
    # the classifier routes this tick to the cheap digest rather than a direct
    # full query. Its signature differs (no owned PRs) and promotes to the full
    # query, which then fails.
    for entry in refresh._graphql_cache.values():
        entry["validated_at"] = entry["fetched_at"] - refresh.GRAPHQL_DIGEST_STALE - 1
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    # Digest mismatch, then the promoted full query failed. Ownership discovery
    # runs per digest alias and asks for omitted PRs by number, so those
    # documents interleave; the branch-page tier under test is digest -> full.
    assert [_is_full_query(r) for r in gql] == [False, True]
    variables = [json.loads(r.content.decode())["variables"] for r in gql]
    assert all("b0" in v for v in variables)  # both are branch-page documents
    assert variables[0] == variables[1] == {"owner": "o", "repo": "r", "b0": "feature"}
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 7  # stale cache served
    _expire_graphql_cache()
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 2  # cooldown: no digest, no full retry this tick
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 7


def test_budget_pressure_stretches_ceilings(tmp_path):
    # A low last-seen remaining (below BUDGET_PRESSURE_REMAINING but above the
    # backoff floor) stretches the background ceilings, so an age that would
    # normally trigger the digest no longer does.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    gql = []
    transport = _rich_transport([_gql_node(number=7)], gql=gql, remaining=600)
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1
    _expire_graphql_cache()  # past the 1x ceiling, well under the 4x one
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1  # pressure multiplier held the window shut


def test_budget_multiplier_resets_after_window(tmp_path):
    now = time.monotonic()
    refresh._graphql_budget["github.com"].update({"remaining": 600, "valid_until": now + 60})
    assert refresh._budget_multiplier(now, host="github.com") == refresh.BUDGET_PRESSURE_MULTIPLIER
    assert refresh._budget_multiplier(now + 61, host="github.com") == 1.0  # window reset, budget refilled
    assert refresh._graphql_budget["github.com"]["remaining"] is None


def test_graphql_cost_is_logged_per_query(tmp_path, caplog):
    # The #69 telemetry gap: rateLimit.cost used to be selected and discarded.
    # Every query now logs kind/cost/remaining so a spend regression is visible.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    transport = _rich_transport([_gql_node(number=7)])
    with caplog.at_level(logging.INFO, logger="aoe_github_plugin.refresh"):
        refresh.build_snapshot(sessions, env=_Env(), transport=transport)
        _expire_graphql_cache()
        refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    kinds = [r.getMessage() for r in caplog.records if "graphql host=" in r.getMessage()]
    assert any("kind=full" in m and "cost=1" in m and "remaining=5000" in m for m in kinds)
    assert any("kind=digest" in m for m in kinds)


def test_failed_digest_cools_down_instead_of_requerying(tmp_path):
    # #71: a digest query that fails with a non-rate error must not re-digest
    # every tick. Seed a rich cache, age it, then fail every digest.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    refresh.build_snapshot(sessions, env=_Env(), transport=_rich_transport([_gql_node(number=7)]))
    _expire_graphql_cache()

    gql = []

    def handler(request):
        if _is_graphql(request):
            gql.append(request)
            return httpx.Response(500, text="boom")  # only the digest fires here
        if request.headers.get("If-None-Match") == 'W/"v1"':
            return httpx.Response(304)
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull()])

    transport = httpx.MockTransport(handler)
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1  # one digest attempt
    assert not _is_full_query(gql[0])
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 7  # stale cache served
    _expire_graphql_cache()
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1  # cooldown held: no second digest


def test_digest_discovery_failure_serves_cache_without_full_query(tmp_path):
    # The digest tier decides ownership by discovery, so a discovery failure
    # leaves the digest page unproven. That is a digest-tier failure like the
    # others: serve the stale cache, never promote to the full query. Promoting
    # would spend a full-query point on every failed discovery.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    refresh.build_snapshot(sessions, env=_Env(), transport=_rich_transport([_gql_node(number=7)]))
    _expire_graphql_cache()
    # Only a backed-off probe still needs discovery, and its cached list is the
    # last good answer rather than this tick's census.
    refresh._backoff["github.com"]["rest"]["until"] = time.monotonic() + 60

    gql = []

    def handler(request):
        if _is_graphql(request):
            kind = _graphql_kind(request)
            if kind == "discover":
                return httpx.Response(500, text="boom")
            gql.append(request)
            if _is_full_query(request):
                return httpx.Response(200, json={"data": {"rateLimit": {"remaining": 5000}, "repository": {}}})
            # A well-formed digest page that does NOT carry the owned PR (only
            # a foreign same-name head), so the REST probe's #7 is missing from
            # it: discovery must run, and it is the only failure in play, with no
            # null-repository short circuit, no malformed alias.
            foreign = {**_gql_node(number=7), "headRepository": {"name": "r", "owner": {"login": "stranger"}}}
            body = {
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                    "repository": _alias_repo(request, {"feature": [foreign]}),
                }
            }
            return httpx.Response(200, json=body)
        if request.headers.get("If-None-Match") == 'W/"v1"':
            return httpx.Response(304)
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull()])

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler))
    assert [r for r in gql if _is_full_query(r)] == []  # no full-query point spent
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 7  # stale cache served


def test_cold_key_full_failure_cools_down(tmp_path):
    # #71: a cold key (no rich cache) whose full query keeps failing must also
    # cool down, not retry the full query on every tick. The old per-entry
    # full_retry_at could not reach cold keys.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]

    gql = []

    def handler(request):
        if _is_graphql(request):
            gql.append(request)
            return httpx.Response(500, text="boom")
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull()])

    transport = httpx.MockTransport(handler)
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1  # one full attempt from cold
    assert _is_full_query(gql[0])
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 12  # basic REST pull served
    # Force a change so the classifier would otherwise re-queue (changed=True):
    # the cooldown must still hold it back on a background tick.
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1  # cooldown held: no second full query


def test_forced_refresh_bypasses_cooldown(tmp_path):
    # A user-clicked (force) refresh must attempt a live query even while a key
    # is cooling down from a prior failure.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    gql = []

    def handler(request):
        if _is_graphql(request):
            gql.append(request)
            return httpx.Response(500, text="boom")
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull()])

    transport = httpx.MockTransport(handler)
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert len(gql) == 1  # cooling down
    refresh.build_snapshot(sessions, env=_Env(), transport=transport, force=True)
    assert len(gql) == 2  # force bypassed the cooldown


# --- bounded parallel fan-out (#70) ---


def test_rest_probes_run_parallel_within_bound(tmp_path):
    # Eight distinct repos probe concurrently on the pool: strictly more than
    # one in flight at once (the fan-out is real), never more than the bound,
    # and every repo still resolves its own pulls correctly.
    ws = tmp_path / "ws"
    ws.mkdir()
    for i in range(8):
        _make_repo(ws / f"r{i}", remote=f"https://github.com/o/r{i}.git")
    sessions = [{"id": "s1", "project_path": str(ws)}]

    lock = threading.Lock()
    state = {"inflight": 0, "max": 0}

    def handler(request):
        with lock:
            state["inflight"] += 1
            state["max"] = max(state["max"], state["inflight"])
        time.sleep(0.05)
        with lock:
            state["inflight"] -= 1
        repo = request.url.path.split("/")[3]
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(repo=repo)])

    snap = refresh.build_snapshot(sessions, env=_NoToken(), transport=httpx.MockTransport(handler))
    assert state["max"] > 1
    assert state["max"] <= refresh.REST_PROBE_WORKERS
    repos = snap["sessions"][0]["repos"]
    assert len(repos) == 8
    assert all(r["pulls"][0]["number"] == 12 for r in repos)


def test_parallel_discovery_output_matches_serial_shape(tmp_path):
    # The pooled discovery/identity path must produce the same per-session repo
    # entries (paths, names, repos, branches) as the serial implementation did.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "a", remote="https://github.com/o/a.git", branch="b1")
    _make_repo(ws / "b", remote="https://github.com/o/b.git", branch="b2")
    (ws / "plain").mkdir()  # not a checkout; must not appear
    sessions = [{"id": "s1", "project_path": str(ws)}]
    snap = refresh.build_snapshot(sessions, env=_NoToken(), transport=_transport([_pull()]))
    repos = snap["sessions"][0]["repos"]
    # Discovery order follows os.scandir (filesystem-dependent), the same for the
    # serial and pooled paths; assert the SET of entries, not their order.
    assert sorted((r["name"], r["repo"], r["branch"]) for r in repos) == [
        ("a", "o/a", "b1"),
        ("b", "o/b", "b2"),
    ]


class _MultiHostEnv(TokenEnvironment):
    def env_var(self, key):
        return {"GH_TOKEN": "public", "GH_ENTERPRISE_TOKEN": "only-a", "GH_HOST": "a.corp"}.get(key)

    def gh_config_hosts(self):
        return ["a.corp", "b.corp"]

    def gh_available(self):
        return True

    def gh_auth_token(self, hostname="github.com"):
        assert hostname == "b.corp"
        return True, "only-b", ""


def test_three_host_refresh_isolates_credentials_and_caches(tmp_path):
    ws = tmp_path / "ws"
    for host in ("github.com", "a.corp", "b.corp"):
        _make_repo(ws / host, remote=f"git@{host}:o/r.git")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    calls = []
    tokens = {"api.github.com": "public", "a.corp": "only-a", "b.corp": "only-b"}
    numbers = {"api.github.com": 1, "a.corp": 2, "b.corp": 3}

    def handler(request):
        name = request.url.host
        calls.append(request)
        assert request.headers["Authorization"] == f"Bearer {tokens[name]}"
        if request.url.path.endswith("/stacks"):
            return httpx.Response(404, json={"message": "Not Found"})
        if request.method == "POST":
            node = _gql_node(number=numbers[name])
            node["url"] = f"https://{name}/o/r/pull/{numbers[name]}"
            return httpx.Response(
                200,
                json={
                    "data": {"rateLimit": {"remaining": 5000}, "repository": _alias_repo(request, {"feature": [node]})}
                },
            )
        if "If-None-Match" in request.headers:
            assert request.headers["If-None-Match"] == name
            return httpx.Response(304)
        return httpx.Response(200, headers={"ETag": name}, json=[_pull(numbers[name])])

    transport = httpx.MockTransport(handler)
    snap = refresh.build_snapshot(sessions, env=_MultiHostEnv(), transport=transport)
    assert snap["version"] == 2
    assert snap["auth"] == {name: {"present": True} for name in ("github.com", "a.corp", "b.corp")}
    assert {r["host"]: r["pulls"][0]["number"] for r in snap["sessions"][0]["repos"]} == {
        "github.com": 1,
        "a.corp": 2,
        "b.corp": 3,
    }
    assert len(refresh._etag_cache) == len(refresh._graphql_cache) == 3
    again = refresh.build_snapshot(sessions, env=_MultiHostEnv(), transport=transport)
    assert [r["pulls"] for r in again["sessions"][0]["repos"]] == [r["pulls"] for r in snap["sessions"][0]["repos"]]
    assert len([r for r in calls if r.method == "POST"]) == 3
    assert len([r for r in calls if not r.url.path.endswith("/stacks")]) == 9
    assert sorted(r.url.host for r in calls if r.url.path.endswith("/stacks")) == ["a.corp", "api.github.com", "b.corp"]


def test_one_hosts_rate_limit_does_not_gate_others(tmp_path):
    ws = tmp_path / "ws"
    for host in ("a.corp", "b.corp"):
        _make_repo(ws / host, remote=f"https://{host}/o/r")

    def handler(request):
        if request.url.host == "a.corp":
            return httpx.Response(429)
        if request.method == "POST":
            return httpx.Response(200, json={"data": {"repository": _alias_repo(request, {"feature": [_gql_node(7)]})}})
        return httpx.Response(200, json=[_pull(7)])

    snap = refresh.build_snapshot(
        [{"id": "s", "project_path": str(ws)}], env=_MultiHostEnv(), transport=httpx.MockTransport(handler), force=True
    )
    by_host = {r["host"]: r for r in snap["sessions"][0]["repos"]}
    assert by_host["a.corp"]["error"]["kind"] == "rate_limited"
    assert by_host["b.corp"]["pulls"][0]["number"] == 7
    assert snap["rate_limit_notice"]["host"] == "a.corp"


@pytest.mark.parametrize("order", [("a.corp", "b.corp"), ("b.corp", "a.corp")])
def test_budget_and_freshness_are_per_host(order):
    now = time.monotonic()
    for host in order:
        refresh._observe_rate_limit(
            {"remaining": 100 if host == "a.corp" else 5000}, host=host, kind="full", repo="o/r", aliases=1
        )
    assert refresh._budget_multiplier(now, host="a.corp") == 4
    assert refresh._budget_multiplier(now, host="b.corp") == 1
    assert refresh._budget_multiplier(now, host="c.corp") == 1
    rich = {
        "pulls": [],
        "fetched_at": now - refresh.GRAPHQL_FULL_MAX_STALE - 1,
        "validated_at": now - refresh.GRAPHQL_DIGEST_STALE - 1,
    }
    for stale in (refresh._digest_stale, refresh._full_stale):
        assert not stale(rich, now, host="a.corp")
        assert stale(rich, now, host="b.corp")
    refresh._graphql_budget["a.corp"]["valid_until"] = now - 1
    assert refresh._budget_multiplier(now, host="a.corp") == 1
    assert refresh._graphql_budget["b.corp"]["remaining"] == 5000


def test_legacy_snapshot_rejected(tmp_path, monkeypatch):
    cache = tmp_path / "snapshot.json"
    monkeypatch.setattr(refresh, "_snapshot_cache_path", lambda: cache)
    cache.write_text(json.dumps({"sessions": [], "auth": {"present": True}}))
    assert refresh.load_snapshot() is None


def test_ghes_partial_mergeable_error_keeps_basic_pr(tmp_path):
    ws = tmp_path / "ws"
    _make_repo(ws, remote="https://a.corp/o/r")

    def handler(request):
        assert request.url.host == "a.corp"
        if request.method == "GET":
            return httpx.Response(200, json=[_pull(77)])
        return httpx.Response(
            200,
            json={
                "data": {"repository": _alias_repo(request, {"feature": [_gql_node(77)]})},
                "errors": [
                    {"message": "mergeable is unavailable", "path": ["repository", "b0", "nodes", 0, "mergeable"]}
                ],
            },
        )

    snap = refresh.build_snapshot(
        [{"id": "s", "project_path": str(ws)}], env=_MultiHostEnv(), transport=httpx.MockTransport(handler)
    )
    repo = snap["sessions"][0]["repos"][0]
    assert repo["error"] is None
    assert repo["pulls"][0]["number"] == 77
    assert "checks" not in repo["pulls"][0]
    assert next(iter(refresh._retry_cooldown))[0] == "a.corp"


def test_uncached_ghes_repo_under_rest_backoff_names_own_host(tmp_path):
    ws = tmp_path / "ws"
    _make_repo(ws, remote="https://a.corp/o/r")
    refresh._backoff["a.corp"]["rest"]["until"] = time.monotonic() + 60
    transport = httpx.MockTransport(lambda _request: pytest.fail("backoff must skip HTTP"))
    snap = refresh.build_snapshot([{"id": "s", "project_path": str(ws)}], env=_MultiHostEnv(), transport=transport)
    error = snap["sessions"][0]["repos"][0]["error"]
    assert error["kind"] == "rate_limited"
    assert "gh auth login --hostname a.corp" in error["hint"]
    assert "GH_HOST=a.corp" in error["hint"]


@pytest.mark.parametrize("authenticated", [False, True])
def test_healthy_host_starts_fetching_while_enterprise_host_is_offline(authenticated):
    public = GitHubHost.dotcom()
    enterprise = GitHubHost.enterprise("a.corp")
    keys = {(host.name, "o", "r", "feature") for host in (public, enterprise)}
    healthy_started = threading.Event()
    observed_concurrency = []

    def handler(request):
        if request.url.host == "a.corp":
            observed_concurrency.append(healthy_started.wait(timeout=2))
            raise httpx.ConnectError("enterprise server offline", request=request)
        healthy_started.set()
        if request.method == "POST":
            return httpx.Response(200, json={"data": {"repository": _alias_repo(request, {"feature": [_gql_node(7)]})}})
        return httpx.Response(200, json=[_pull(7)])

    results, linked, present = refresh._fetch_all(
        {key: [key[1:3]] for key in keys},
        _MultiHostEnv() if authenticated else _NoToken(),
        httpx.MockTransport(handler),
        trusted={host.name: host for host in (public, enterprise)},
    )
    assert observed_concurrency == [True]
    assert results[("a.corp", "o", "r", "feature")]["error"]["kind"] == "network"
    assert results[("github.com", "o", "r", "feature")]["pulls"][0]["number"] == 7
    assert linked == {}
    assert present == {"a.corp": authenticated, "github.com": authenticated}
    assert list(present) == ["a.corp", "github.com"]
    assert list(results) == sorted(keys)


@pytest.mark.parametrize("host", ["github.com", "a.corp", "b.corp"])
def test_workspace_metadata_uses_session_branches_not_source_head(tmp_path, host):
    source = tmp_path / "source"
    _make_repo(source, remote=f"git@{host}:o/r.git", branch="unrelated")
    sessions = [
        {
            "id": branch,
            "project_path": str(tmp_path / "unavailable-workspace"),
            "workspace_repos": [{"source_path": str(source), "branch": branch}],
        }
        for branch in ("session-a", "session-b")
    ]
    requests = []

    def handler(request):
        assert request.url.host == ("api.github.com" if host == "github.com" else host)
        assert request.url.path == ("" if host == "github.com" else "/api/v3") + "/repos/o/r/pulls"

        if request.url.path.endswith("/stacks"):
            return httpx.Response(404, json={"message": "Not Found"})
        branch = request.url.params["head"].split(":", 1)[1]
        requests.append(branch)
        return httpx.Response(200, json=[_pull(number=1 if branch == "session-a" else 2, branch=branch)])

    snap = refresh.build_snapshot(
        sessions,
        env=_NoToken(),
        transport=httpx.MockTransport(handler),
        trusted={host: GitHubHost.dotcom() if host == "github.com" else GitHubHost.enterprise(host)},
    )
    assert sorted(requests) == ["session-a", "session-b"]
    assert [
        (s["repos"][0]["repo"], s["repos"][0]["branch"], s["repos"][0]["pulls"][0]["number"]) for s in snap["sessions"]
    ] == [("o/r", "session-a", 1), ("o/r", "session-b", 2)]

    assert [s["repos"][0]["host"] for s in snap["sessions"]] == [host, host]


def test_workspace_metadata_is_authoritative_and_isolates_repo_errors(tmp_path):
    ws = tmp_path / "workspace"
    _make_repo(ws / "unattached", remote="https://github.com/o/unattached.git")
    source = tmp_path / "source"
    other = tmp_path / "other"
    local = tmp_path / "local"
    _make_repo(source, remote="https://github.com/o/first.git")
    _make_repo(other, remote="https://github.com/o/second.git")
    _make_repo(local, remote="https://example.org/o/local.git")
    alias = tmp_path / "alias"
    alias.symlink_to(source, target_is_directory=True)
    session = {
        "id": "s1",
        "project_path": str(ws),
        "workspace_repos": [{"source_path": str(path), "branch": "session"} for path in (source, alias, other, local)],
    }

    def handler(request):
        if "/second/" in request.url.path:
            return httpx.Response(404, json={"message": "Not Found"})
        assert "/first/" in request.url.path
        return httpx.Response(200, json=[_pull(branch="session", repo="first")])

    snap = refresh.build_snapshot([session], env=_NoToken(), transport=httpx.MockTransport(handler))
    repos = snap["sessions"][0]["repos"]
    assert [r["repo"] for r in repos] == ["o/first", "o/second", None]
    assert repos[0]["pulls"][0]["number"] == 12
    assert repos[0]["error"] is None
    assert repos[1]["pulls"] == []
    assert repos[1]["error"] is not None
    assert repos[2]["pulls"] == []
    assert repos[2]["error"] is None


@pytest.mark.parametrize("metadata", [None, [], [{}], [{"source_path": ""}], [None, {"source_path": 42}]])
def test_unusable_workspace_metadata_preserves_checkout_discovery(tmp_path, metadata):
    _make_repo(tmp_path / "repo")
    snap = refresh.build_snapshot(
        [{"id": "s1", "project_path": str(tmp_path / "repo"), "workspace_repos": metadata}],
        env=_NoToken(),
        transport=_transport([_pull()]),
    )
    repo = snap["sessions"][0]["repos"][0]
    assert (repo["repo"], repo["branch"], repo["pulls"][0]["number"]) == ("o/r", "feature", 12)


@pytest.mark.parametrize("branch", [None, "", 42, False, "missing"])
def test_workspace_metadata_without_branch_falls_back_to_discovered_head(tmp_path, branch):
    workspace = tmp_path / "workspace"
    source = tmp_path / "source"
    _make_repo(workspace, branch="session-branch")
    _make_repo(source, remote="https://github.com/o/source.git", branch="source-branch")
    metadata = {"source_path": str(source)}
    if branch != "missing":
        metadata["branch"] = branch
    snapshot = refresh.build_snapshot(
        [
            {
                "id": "s1",
                "project_path": str(workspace),
                "workspace_repos": [metadata],
            }
        ],
        env=_NoToken(),
        transport=_transport([_pull()]),
    )
    repos = snapshot["sessions"][0]["repos"]
    assert [(repo["path"], repo["repo"], repo["branch"]) for repo in repos] == [
        (str(workspace), "o/r", "session-branch"),
    ]


@pytest.mark.parametrize("stale_kind", ["missing", "plain_directory", "repo_subdirectory"])
def test_stale_workspace_paths_fall_back_to_checkout_discovery(tmp_path, stale_kind):
    workspace = tmp_path / "workspace"
    _make_repo(workspace, branch="workspace-branch")
    stale = tmp_path / "stale"
    if stale_kind == "plain_directory":
        stale.mkdir()
    elif stale_kind == "repo_subdirectory":
        stale = workspace / "nested"
        stale.mkdir()
    snapshot = refresh.build_snapshot(
        [
            {
                "id": "s1",
                "project_path": str(workspace),
                "workspace_repos": [{"source_path": str(stale), "branch": "stale-branch"}],
            }
        ],
        env=_NoToken(),
        transport=_transport([_pull(branch="workspace-branch")]),
    )
    repos = snapshot["sessions"][0]["repos"]
    assert [(r["path"], r["repo"], r["branch"]) for r in repos] == [
        (str(workspace), "o/r", "workspace-branch"),
    ]
    assert repos[0]["pulls"][0]["number"] == 12


def test_mixed_workspace_paths_keep_valid_worktrees_authoritative(tmp_path):
    workspace = tmp_path / "workspace"
    _make_repo(workspace, remote="https://github.com/o/unattached.git")
    source = tmp_path / "source"
    _make_repo(source, remote="https://github.com/o/attached.git", branch="source-branch")
    worktree = tmp_path / "worktree"
    _git(source, "worktree", "add", "-b", "worktree-branch", str(worktree))
    alias = tmp_path / "alias"
    alias.symlink_to(worktree, target_is_directory=True)
    plain = tmp_path / "plain"
    plain.mkdir()
    requests = []
    snapshot = refresh.build_snapshot(
        [
            {
                "id": "s1",
                "project_path": str(workspace),
                "workspace_repos": [
                    {"source_path": str(path), "branch": "session-branch"}
                    for path in (tmp_path / "missing", plain, worktree, alias)
                ],
            }
        ],
        env=_NoToken(),
        transport=_transport([_pull(branch="session-branch", repo="attached")], capture=requests),
    )
    repos = snapshot["sessions"][0]["repos"]
    assert [(r["path"], r["repo"], r["branch"]) for r in repos] == [
        (str(worktree), "o/attached", "session-branch"),
    ]
    assert repos[0]["pulls"][0]["number"] == 12
    assert [(r.url.path, r.url.params.get("head"), r.url.params.get("pull_request")) for r in requests] == [
        ("/repos/o/attached/pulls", "o:session-branch", None),
    ]


def _worktree_session(tmp_path, *, stored="stale-branch", **extra):
    source = tmp_path / "source"
    _make_repo(source, branch="unrelated")
    worktree = tmp_path / "worktree"
    _git(source, "worktree", "add", "-b", "live-branch", str(worktree))
    entry = {"source_path": str(source), "branch": stored, "worktree_path": str(worktree), **extra}
    return worktree, {"id": "s1", "project_path": str(tmp_path / "unavailable"), "workspace_repos": [entry]}


def test_worktree_path_reads_live_branch_not_stored_branch(tmp_path):
    worktree, session = _worktree_session(tmp_path)
    requests = []
    snapshot = refresh.build_snapshot([session], env=_NoToken(), transport=_transport([_pull()], capture=requests))
    repos = snapshot["sessions"][0]["repos"]
    assert [(r["path"], r["repo"], r["branch"]) for r in repos] == [(str(worktree), "o/r", "live-branch")]
    assert [r.url.params["head"] for r in requests] == ["o:live-branch"]


def test_worktree_path_detached_head_queries_no_branch(tmp_path):
    worktree, session = _worktree_session(tmp_path)
    _git(worktree, "checkout", "-q", "--detach")
    requests = []
    snapshot = refresh.build_snapshot([session], env=_NoToken(), transport=_transport([_pull()], capture=requests))
    repos = snapshot["sessions"][0]["repos"]
    assert [(r["repo"], r["branch"]) for r in repos] == [("o/r", None)]
    assert requests == []


def test_invalid_worktree_path_never_falls_back_to_source_and_stored_branch(tmp_path):
    _, session = _worktree_session(tmp_path)
    session["workspace_repos"][0]["worktree_path"] = str(tmp_path / "missing")
    requests = []
    snapshot = refresh.build_snapshot([session], env=_NoToken(), transport=_transport([_pull()], capture=requests))
    assert snapshot["sessions"][0]["repos"] == []
    assert requests == []


def test_fallback_pulls_withholds_rich_when_probe_set_diverges():
    # The _fallback_pulls half of the truncation-window thread: a cooldown (or
    # any GraphQL failure) that follows a changed probe, then a later 304 with
    # changed=False, must not keep serving a rich list describing the OLD set.
    rich = {"pulls": [{"url": "u1"}]}
    assert refresh._fallback_pulls({"basic": [{"url": "u1"}], "rich": rich, "changed": False})["pulls"] == [
        {"url": "u1"}
    ]
    assert refresh._fallback_pulls({"basic": [{"url": "u2"}], "rich": rich, "changed": False})["pulls"] == [
        {"url": "u2"}
    ]
    # A changed probe with a differing open-PR set prefers REST, as #33 requires.
    assert refresh._fallback_pulls({"basic": [{"url": "u2"}], "rich": rich, "changed": True})["pulls"] == [
        {"url": "u2"}
    ]


def test_fallback_pulls_serves_rich_when_changed_but_same_pull_set():
    # `changed` is True on nearly every single-page REST 200 (the ETag flips), so
    # it alone must not drop the cached rich data when the open-PR set agrees.
    rich = {"pulls": [{"url": "u1", "checks": {}}]}
    result = refresh._fallback_pulls({"basic": [{"url": "u1"}], "rich": rich, "changed": True})
    assert result["pulls"] == rich["pulls"]
    assert result["_stale"] is True
    assert result["_fresh"] is False


def test_fallback_pulls_serves_basic_when_changed_and_pull_set_differs():
    rich = {"pulls": [{"url": "uA"}]}
    # #33: REST sees no open PR, rich still lists A.
    assert refresh._fallback_pulls({"basic": [], "rich": rich, "changed": True})["pulls"] == []
    # #62: REST discovered a PR B that the rich entry lacks.
    both = [{"url": "uA"}, {"url": "uB"}]
    assert refresh._fallback_pulls({"basic": both, "rich": rich, "changed": True})["pulls"] == both


def test_cooldown_after_changed_probe_serves_rest_on_diverged_304(tmp_path):
    # End-to-end for the same gap through build_snapshot: seed a rich entry for
    # PR 1, then a changed probe (PR 2) plus a failed query arms the cooldown.
    # The next tick answers 304 with changed=False; the stale rich list must not
    # come back, while the preserved rich entry still backs a later failure.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    refresh.build_snapshot(sessions, env=_Env(), transport=_rich_transport([_gql_node(number=1)]))

    def diverged(request):
        if _is_graphql(request):
            return httpx.Response(200, json={"errors": [{"message": "boom"}]})
        if request.headers.get("If-None-Match") == 'W/"v2"':
            return httpx.Response(304)
        return httpx.Response(200, headers={"ETag": 'W/"v2"'}, json=[_pull(number=2)])

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(diverged), force=True)
    assert [p["number"] for p in snap["sessions"][0]["repos"][0]["pulls"]] == [2]
    assert "checks" not in snap["sessions"][0]["repos"][0]["pulls"][0]  # basic REST shape, not rich
    # The rich entry survived, so it is still available as a last-resort cache.
    assert (
        refresh._graphql_cache[("github.com", "o", "r", "feature", "o", "r", False, False)]["pulls"][0]["number"] == 1
    )

    def agreeing(request):
        if _is_graphql(request):
            return httpx.Response(200, json={"errors": [{"message": "boom"}]})
        return httpx.Response(304)

    # Same cached probe list (ETag 304, unchanged set) -> the rich shape returns.
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(agreeing))
    assert len(snap["sessions"][0]["repos"][0]["pulls"]) == 1


def test_cooldown_arming_logs_reason_and_error_summary(tmp_path, caplog):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]

    def failing(request):
        if _is_graphql(request):
            return httpx.Response(200, json={"errors": [{"message": "boom " + "x" * 400}]})
        return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=1)])

    with caplog.at_level(logging.WARNING, logger="aoe_github_plugin.refresh"):
        refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(failing))
    armed = [r.getMessage() for r in caplog.records if "graphql retry cooldown armed" in r.getMessage()]
    assert len(armed) == 1
    assert "reason=full query null repository errors=boom" in armed[0]
    assert "seconds=300" in armed[0]
    assert "x" * 300 not in armed[0]  # the error summary is truncated
    assert refresh._retry_cooldown


def test_run_chunked_exception_logs_traceback_and_arms_cooldown(caplog):
    key = ("github.com", "o", "r", "feature", "o", "r")
    pending = {key: {"cache_key": (*key, False, False)}}
    out: dict = {}

    def boom(chunk):
        raise ValueError("parse blew up")

    with caplog.at_level(logging.WARNING, logger="aoe_github_plugin.refresh"):
        refresh._run_chunked(pending, boom, out)
    assert any(r.exc_info and "parse blew up" in str(r.exc_info[1]) for r in caplog.records)
    assert any("reason=unexpected ValueError" in r.getMessage() for r in caplog.records)
    assert pending[key]["cache_key"] in refresh._retry_cooldown
    assert out[key]["error"]["kind"] == "internal"


def test_fallback_rich_set_ignores_merged_pulls():
    # The rich query returns OPEN and MERGED pulls (the pane renders merged
    # ones); the REST probe only ever lists open ones. A cached merged pull must
    # not look like a divergence, or a still-correct rich result is withheld.
    rich = {"pulls": [{"url": "u1", "merged": False}, {"url": "u9", "merged": True}]}
    pending = {"basic": [{"url": "u1"}], "rich": rich, "changed": False}
    assert refresh._same_pull_set(pending["basic"], rich) is True
    # The rich entry is served (it carries the merged pull), not the REST list.
    fallback = refresh._fallback_pulls(pending)
    assert {p["url"] for p in fallback["pulls"]} == {"u1", "u9"}
    # A genuinely open pull that REST does not list is still a divergence.
    assert refresh._same_pull_set([{"url": "u2"}], rich) is False


def test_failed_query_keeps_rich_result_while_only_merged_pulls_differ(tmp_path):
    # End-to-end: seed rich data for an open PR plus a merged one, then make
    # every GraphQL call fail. The 304 probe agrees on the open set, so the
    # cached rich result must be served rather than the merged-less REST shape.
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    nodes = [_gql_node(number=1), _gql_node(number=9, state="MERGED", merged=True)]
    transport = _rich_transport(nodes)
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    cached = refresh._graphql_cache[("github.com", "o", "r", "feature", "o", "r", False, False)]
    assert {p["number"] for p in cached["pulls"]} == {1, 9}

    def down(request):
        if _is_graphql(request):
            # No ``data``: the repo-level error path that arms the cooldown.
            return httpx.Response(200, json={"errors": [{"message": "boom"}]})
        return httpx.Response(304)

    # The failed query goes through `_resolve_null_repository` -> the rich
    # fallback for this tick. The probe's open set (PR 1) agrees with the rich
    # entry's open subset, so the rich result is still correct and must be kept.
    down_transport = httpx.MockTransport(down)
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=down_transport, force=True)
    pulls = snap["sessions"][0]["repos"][0]["pulls"]
    # The REST probe only lists open PR 1; PR 9 survives solely because the
    # rich cache was served instead of the basic fallback.
    assert [p["number"] for p in pulls] == [1, 9]


# --- Review regressions: page-proved completeness, bounded remotes, detail ----


def test_final_page_skips_discovery(tmp_path):
    """``hasNextPage: false`` is the server proving the page final, so head
    filtering is the whole answer. Discovery costs a serial round trip per key
    per tick, so it must not run here: a digest tick for a short page goes from
    ~11 requests (1 batch + 10 discoveries) back to 1, and stays exact."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    kinds: list[str] = []

    def handler(request):
        if not _is_graphql(request):
            return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=7)])
        kind = _graphql_kind(request)
        kinds.append(kind)
        if kind in {"rich", "digest"}:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                        "repository": {"b0": {"nodes": [_gql_node(number=7)], "pageInfo": {"hasNextPage": False}}},
                    }
                },
            )
        raise AssertionError(f"unexpected graphql document: {kind}")

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler), force=True)

    assert "discover" not in kinds  # the final page already proved ownership
    assert [p["number"] for p in snap["sessions"][0]["repos"][0]["pulls"]] == [7]


def test_stale_probe_page_still_runs_discovery(tmp_path):
    """The complement: a page that is NOT final and does not carry the owned
    open PR cannot prove ownership by itself. A REST list served from cache
    during backoff is not this tick's census either (a PR opened since is
    missing from it), so the freshness gate must force discovery rather than
    accept the page on a trivially-covered stale set."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    kinds: list[str] = []
    foreign = {**_gql_node(number=99), "headRepository": {"name": "r", "owner": {"login": "stranger"}}}

    # Nothing was known before the backoff, so the cached set is empty and the
    # page "covers" it: only the freshness gate can tell them apart.
    refresh._etag_cache[("github.com", "o", "r", "feature", "o", "r")] = {"etag": 'W/"v1"', "pulls": []}
    refresh._backoff["github.com"]["rest"]["until"] = time.monotonic() + 60

    def handler(request):
        if not _is_graphql(request):
            raise AssertionError("a backed-off REST probe must not reach the API")
        kind = _graphql_kind(request)
        kinds.append(kind)
        if kind == "discover":
            return _owned(7)
        if kind == "detail":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                        "repository": {"pullRequest": _gql_node(number=7)},
                    }
                },
            )
        if kind in {"rich", "digest"}:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                        "repository": {"b0": {"nodes": [foreign], "pageInfo": {"hasNextPage": True}}},
                    }
                },
            )
        raise AssertionError(f"unexpected graphql document: {kind}")

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler), force=True)

    assert "discover" in kinds
    # The owned PR REST listed but the page omitted arrives by number, not as
    # an empty result.
    assert [p["number"] for p in snap["sessions"][0]["repos"][0]["pulls"]] == [7]


def test_remotes_unreadable_falls_back_to_origin(monkeypatch, tmp_path):
    """An unreadable remote list must still search origin, not raise: the origin
    is ``key[:2]``, so there is always a destination to query."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r", remote="https://github.com/solo/only.git")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    probed: list[str] = []

    # Ask the real resolver instead of the autouse origin-only patch; the read is
    # what this test breaks, and the shared ``gh`` discovery stub stays installed.
    monkeypatch.setattr(refresh, "_remote_repos", lambda _path, _trusted, _host: [])  # the read that failed

    def handler(request):
        probed.append(request.url.path)
        return httpx.Response(200, json=[_pull(number=5, repo="only", owner="solo")])

    snap = refresh.build_snapshot(sessions, env=_NoToken(), transport=httpx.MockTransport(handler))

    assert probed
    assert "/repos/solo/only/pulls" in probed[0]
    assert snap["sessions"][0]["repos"][0]["pulls"][0]["number"] == 5


def test_remote_read_uses_the_timed_git_helper(monkeypatch, tmp_path):
    """Refresh must read remotes through its bounded ``_git``: a checkout on a
    stalled mount cannot be allowed to block a refresh worker indefinitely."""
    calls: list[tuple[str, ...]] = []

    def fake_git(path, *args):
        calls.append(args)
        if args == ("remote",):
            return "origin\nupstream"
        if args == ("remote", "get-url", "origin"):
            return "https://github.com/me/fork.git"
        if args == ("remote", "get-url", "upstream"):
            return "https://github.com/up/stream.git"
        return None

    # Restore the real resolver first: the autouse fixture stubs it out for the
    # origin-only polling fixtures, which would bypass ``_git`` entirely.
    monkeypatch.undo()
    monkeypatch.setattr(refresh, "_git", fake_git)

    assert refresh._remote_repos(str(tmp_path), {"github.com": GitHubHost.dotcom()}, "github.com") == [
        ("me", "fork"),
        ("up", "stream"),
    ]
    assert calls[0] == ("remote",)  # the bounded helper, not gitctx's untimed one


def _node_with_stale_block():
    node = _gql_node(number=7, decision="CHANGES_REQUESTED")
    node["headRefOid"] = "newhead"
    node["latestReviews"] = {
        "nodes": [{"state": "CHANGES_REQUESTED", "author": {"login": "rev"}, "commit": {"oid": "oldhead"}}]
    }
    node["decidedReviews"] = {
        "nodes": [{"state": "CHANGES_REQUESTED", "author": {"login": "rev"}, "commit": {"oid": "oldhead"}}]
    }
    return node


def test_detail_query_normalises_the_same_rich_fields_as_the_branch_page():
    """A PR fetched by number must not be normalised from partial data. Both
    documents select the shared ``PRNode`` fragment, so a stale blocking review
    reads ``changes-pushed`` exactly as it does on the branch page."""
    from_page = graphql.normalize_connection({"nodes": [_node_with_stale_block()]})[0]
    assert from_page["review_state"] == "changes-pushed"
    assert [r["name"] for r in from_page["reviewers"]] == ["rev"]

    # The drift the review caught: every one of these is read by the normaliser
    # and was absent from the hand-copied detail body.
    assert "...PRNode" in graphql.DETAIL_QUERY
    for field in ("latestReviews", "decidedReviews", "closingIssuesReferences", "workflowRun", "PullRequestCommit"):
        assert field in graphql.DETAIL_QUERY


def _final_page(nodes):
    return httpx.Response(
        200,
        json={
            "data": {
                "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                "repository": {"b0": {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}},
            }
        },
    )


def _branch_page_transport(head_oid, *, log, fail_full=False, promoted_crowded=False, digest_crowded=False):
    """A key whose rich entry moves its head, so the aged digest genuinely
    mismatches and promotes to the full query: the only path that can re-spend
    a discovery request the digest already made.

    ``promoted_crowded`` makes the FULL page non-final while the digest page
    stays final. Only the proven-ownership handoff can then skip discovery:
    ``_needs_discovery`` on the full page alone would say yes.

    ``digest_crowded`` fills the digest page with a foreign same-name node
    instead of the owned PR, so the REST probe's open set is missing from it
    and the digest tier must discover; that proof is what the promotion
    reuses.
    """

    def page(nodes, crowded):
        info = {"hasNextPage": crowded, "endCursor": "c" if crowded else None}
        return httpx.Response(
            200,
            json={
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                    "repository": {"b0": {"nodes": nodes, "pageInfo": info}},
                }
            },
        )

    def handler(request):
        if not _is_graphql(request):
            if request.headers.get("If-None-Match") == 'W/"v1"':
                return httpx.Response(304)
            return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=7)])
        kind = _graphql_kind(request)
        full = _is_full_query(request)
        log.append(("full" if full else "digest", kind))
        if kind == "discover":
            return _owned(7)
        if kind == "detail":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                        "repository": {"pullRequest": {**_gql_node(number=7), "headRefOid": head_oid}},
                    }
                },
            )
        node = {**_gql_node(number=7), "headRefOid": head_oid}
        if full:
            return httpx.Response(500, text="boom") if fail_full else page([node], crowded=promoted_crowded)
        if digest_crowded:
            # A digest page full of foreign same-name PRs: it does not carry
            # the owned PR the REST probe lists, so ownership must go through
            # discovery, and that proof is what the promotion reuses.
            node = {**node, "headRepository": {"name": "r", "owner": {"login": "stranger"}}}
        return page([node], crowded=digest_crowded)

    return httpx.MockTransport(handler)


def test_promoted_crowded_page_reuses_digest_ownership(tmp_path):
    """A final digest page proves the owned set without a lookup, so a promotion
    to a CROWDED rich page reuses it rather than paying a serial discovery the
    digest tier already made unnecessary. Rich detail still comes from the full
    document, never from the digest's signature-only nodes."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]

    refresh.build_snapshot(sessions, env=_Env(), transport=_branch_page_transport("old", log=[]))
    _expire_graphql_cache()  # digest clock only: the entry re-classifies as a digest

    log = []
    snap = refresh.build_snapshot(
        sessions, env=_Env(), transport=_branch_page_transport("moved", log=log, promoted_crowded=True)
    )

    assert log == [("digest", "rich"), ("full", "rich")]  # no discovery at all
    pull = snap["sessions"][0]["repos"][0]["pulls"][0]
    # The rich document, not the digest's signature-only nodes, supplies detail.
    assert pull["review_state"] == "approved"
    assert [run["name"] for run in pull["checks"]["runs"]] == ["test"]
    assert pull["comments"]["items"][0]["path"] == "a.py"


def test_reused_ownership_fetches_owned_pr_absent_from_crowded_page(tmp_path):
    """Reuse must not equate "not on this page" with "not owned". The REST probe
    names PR 8 while the crowded rich page's ``first: 3`` carries only PR 7, so
    the digest tier fetches 8 by number; the promotion then reuses that proved
    node rather than silently dropping a real PR or paying for it twice."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]

    log = []
    detail_numbers = []
    phase = {"head": "old"}

    def page(nodes):
        return httpx.Response(
            200,
            json={
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                    "repository": {"b0": {"nodes": nodes, "pageInfo": {"hasNextPage": True, "endCursor": "c"}}},
                }
            },
        )

    def handler(request):
        if not _is_graphql(request):
            if request.headers.get("If-None-Match") == 'W/"v1"':
                return httpx.Response(304)
            return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=7), _pull(number=8)])
        kind = _graphql_kind(request)
        log.append(("full" if _is_full_query(request) else "digest", kind))
        if kind == "discover":
            return _owned(7, 8)  # proves PR 8, which the branch page never carries
        if kind == "detail":
            number = _detail_number(request)
            detail_numbers.append(number)
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                        "repository": {"pullRequest": _gql_node(number=number)},
                    }
                },
            )
        return page([{**_gql_node(number=7), "headRefOid": phase["head"]}])

    transport = httpx.MockTransport(handler)
    seeded = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert 7 in [p["number"] for p in seeded["sessions"][0]["repos"][0]["pulls"]]

    _expire_graphql_cache()  # digest clock only: the entry re-classifies as a digest
    log.clear()
    detail_numbers.clear()  # the seed may already have fetched 8; measure only this tick
    phase["head"] = "moved"  # genuine mismatch, so the key promotes

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)

    # The digest page was crowded and rested on a FRESH probe, so it fetched #8
    # by number with no lookup at all. The promotion reuses that proved node:
    # one by-number fetch for the tick, and PR 8 still arrives.
    assert ("digest", "discover") not in log
    assert ("full", "rich") in log
    assert detail_numbers == [8]
    assert sorted(p["number"] for p in snap["sessions"][0]["repos"][0]["pulls"]) == [7, 8]


def test_reused_ownership_does_not_recover_omitted_merged_pr(tmp_path):
    """The promotion's ``digest_owned`` reuse path filters omitted PRs on its
    own, so pin it separately from ``_owned_connection``.

    The crowded digest page's head filter proves PR 8 is this checkout's and
    MERGED (the REST probe's open #7 sits on the page, so no lookup is needed),
    and it reaches the reuse branch's proven set; the promoted rich page has
    moved on and lists only PR 7. Recovering PR 8 by number would spend a serial
    detail query every tick on a PR the page itself never needed to show, while
    keeping OPEN recovery for genuinely hidden PRs."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]

    detail_numbers = []
    phase = {"head": "old"}

    def page(nodes, has_next=True):
        return httpx.Response(
            200,
            json={
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                    "repository": {"b0": {"nodes": nodes, "pageInfo": {"hasNextPage": has_next, "endCursor": "c"}}},
                }
            },
        )

    def handler(request):
        if not _is_graphql(request):
            if request.headers.get("If-None-Match") == 'W/"v1"':
                return httpx.Response(304)
            return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=7)])
        kind = _graphql_kind(request)
        if kind == "discover":
            response = _owned(7, 8)
            payload = json.loads(response.content)
            for node in payload["data"]["repository"]["pullRequests"]["nodes"]:
                if node["number"] == 8:
                    node["state"] = "MERGED"
            return httpx.Response(200, json=payload)
        if kind == "detail":
            detail_numbers.append(_detail_number(request))
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                        "repository": {"pullRequest": _gql_node(number=detail_numbers[-1])},
                    }
                },
            )
        # The digest tier always sees both PRs (PR 8 MERGED, head OID moved, so the
        # signature mismatches and promotes). The full page lists both while
        # seeding and only PR 7 after promotion, so the proven MERGED PR 8 is
        # omitted from ``kept`` on the reuse path.
        stale = [_gql_node(number=7), _gql_node(number=8, state="MERGED", merged=True)]
        digest_nodes = [
            {**_gql_node(number=7), "headRefOid": "moved"},
            {**_gql_node(number=8, state="MERGED", merged=True), "headRefOid": "moved"},
        ]
        if _is_full_query(request):
            return page(stale if phase["head"] == "old" else [_gql_node(number=7)])
        return page(digest_nodes)

    transport = httpx.MockTransport(handler)
    seeded = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert sorted(p["number"] for p in seeded["sessions"][0]["repos"][0]["pulls"]) == [7, 8]

    _expire_graphql_cache()
    detail_numbers.clear()  # measure only the promoted tick
    phase["head"] = "moved"  # genuine mismatch, so the key promotes

    refresh.build_snapshot(sessions, env=_Env(), transport=transport)

    assert 8 not in detail_numbers  # never fetched by number past the page


def test_unproved_crowded_promotion_still_discovers(tmp_path):
    """Control for the test above: same crowded promoted page, but the REST
    probe is served from cache during backoff, so it is not a census and the
    digest page has to discover ownership."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]

    refresh.build_snapshot(sessions, env=_Env(), transport=_branch_page_transport("old", log=[]))
    _expire_graphql_cache()
    # A backed-off probe answers from the ETag cache, so its open set cannot
    # stand in for this tick's census.
    refresh._backoff["github.com"]["rest"]["until"] = time.monotonic() + 60

    log = []
    snap = refresh.build_snapshot(
        sessions,
        env=_Env(),
        transport=_branch_page_transport("moved", log=log, promoted_crowded=True, digest_crowded=True),
    )

    # The digest page was crowded, so IT must discover. That run is complete, so
    # the promotion reuses it: exactly one lookup for the tick, never two.
    assert log.count(("digest", "discover")) == 1
    assert ("full", "rich") in log
    assert [p["number"] for p in snap["sessions"][0]["repos"][0]["pulls"]] == [7]


def test_failed_promoted_query_serves_stale_without_respending_discovery(tmp_path):
    """A promoted full query that fails changes nothing: the tick already
    resolved ownership from the digest's final page, so the failure serves the
    last-good result and spends no discovery request re-deriving it.

    Scope note: this asserts ONE tick. The proof is carried by the in-memory key
    entry, not a persistent store, and the next tick's digest re-establishes it,
    so there is no cross-tick saving to observe at the transport."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]

    refresh.build_snapshot(sessions, env=_Env(), transport=_branch_page_transport("old", log=[]))
    _expire_graphql_cache()

    # The digest page is final (so it records the proof) while the promoted rich
    # page is crowded, so only that proof can skip discovery. The full query
    # then fails: nothing is published and the retry cooldown arms.
    log = []
    transport = _branch_page_transport("moved", log=log, fail_full=True, promoted_crowded=True)
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)

    assert [state for state, _kind in log if state == "full"] == ["full"]  # it did promote
    assert not any(state == "discover" for state, _kind in log)  # proof reused, not re-bought
    assert [p["number"] for p in snap["sessions"][0]["repos"][0]["pulls"]] == [7]  # stale served
    assert refresh._retry_cooldown, "the failed full query must have armed a cooldown"


def test_every_key_searched_when_destinations_are_empty(monkeypatch, tmp_path):
    """``pull_keys`` seeds the origin itself, so an empty destination list can
    never leave a key with no candidate to index (the ``IndexError`` that would
    abort every session's snapshot). Both a token and tokenless tick must still
    return the origin PR, and the shared key is fetched once."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r", remote="https://github.com/me/fork.git")
    sessions = [{"id": "s1", "project_path": str(ws)}]

    # Directly: no remotes still yields exactly the origin key, no duplicates.
    keys = lookup.pull_keys(lookup.repositories(("me", "fork"), []), "feature")
    assert keys == [("me", "fork", "feature", "me", "fork")]
    assert lookup.pull_keys(lookup.repositories(("me", "fork"), [("up", "stream"), ("up", "stream")]), "feature") == [
        ("me", "fork", "feature", "me", "fork"),
        ("up", "stream", "feature", "me", "fork"),
    ]

    monkeypatch.setattr(refresh, "_remote_repos", lambda _path, _trusted, _host: [])  # every destination read fails

    for env in (_NoToken(), _Env()):
        probed: list[tuple[str, str]] = []

        def handler(request, _probed=probed):
            _probed.append((request.method, request.url.path))
            if request.url.path == "/graphql":
                node = {
                    **_gql_node(number=7),
                    "headRepository": {"name": "fork", "owner": {"login": "me"}},
                    "headRepositoryOwner": {"login": "me"},
                }
                return _final_page([node])
            if request.url.path.endswith("/stacks"):
                return httpx.Response(200, json={"stacks": []})
            return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=7, repo="fork", owner="me")])

        snap = refresh.build_snapshot(sessions, env=env, transport=httpx.MockTransport(handler))
        assert snap["sessions"][0]["repos"][0]["error"] is None
        assert [p["number"] for p in snap["sessions"][0]["repos"][0]["pulls"]] == [7]
        assert [path for _m, path in probed if path.endswith("/pulls")] == ["/repos/me/fork/pulls"]


def test_rest_covered_crowded_page_serves_rich_without_discovery(tmp_path):
    """An owned open PR already on the head-filtered crowded page is the full
    answer when the REST probe lists exactly those PRs. Discovery on this name
    can never complete (foreign same-name PRs exhaust its page bound), so
    running it would discard the rich nodes the page already returned and
    serve the basic REST shape for the whole truncation window, on both the
    full and the digest tier."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    kinds: list[str] = []

    def handler(request):
        if not _is_graphql(request):
            return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=7)])
        kinds.append(_graphql_kind(request))
        if kinds[-1] == "discover":
            # Never proves completeness: the server always reports another page.
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                        "repository": {
                            "pullRequests": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c"}}
                        },
                    }
                },
            )
        # Crowded, yet the owned PR is on it: the case where discovery could
        # never complete but must not be needed.
        return httpx.Response(
            200,
            json={
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                    "repository": {
                        "b0": {"nodes": [_gql_node(number=7)], "pageInfo": {"hasNextPage": True, "endCursor": "c"}}
                    },
                }
            },
        )

    transport = httpx.MockTransport(handler)
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    pull = snap["sessions"][0]["repos"][0]["pulls"][0]
    assert pull["number"] == 7
    assert pull["checks"]["state"] == "succeeded"  # rich fields, not the REST shape
    assert "discover" not in kinds  # REST coverage proved the page complete
    assert refresh._truncated_until == {}  # nothing was withheld from the cache

    # The digest tier takes the same shortcut: revalidation without discovery.
    _expire_graphql_cache()
    kinds.clear()
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    pull = snap["sessions"][0]["repos"][0]["pulls"][0]
    assert "discover" not in kinds
    assert pull["checks"]["state"] == "succeeded"
    assert refresh._truncated_until == {}
    assert refresh._graphql_cache  # the entry is still served, not discarded


def test_failed_detail_fetch_serves_rest_without_caching_absence(tmp_path):
    """A DETAIL_QUERY failure must not become a fresh, authoritative cache
    entry that omits the owned OPEN PR the REST probe proved exists: the tick
    serves the owner-scoped REST list (which has it), records nothing, and
    remembers the failure as a short retry instead of a confirmed absence."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    detail_calls: list[int] = []
    foreign = {**_gql_node(number=99), "headRepository": {"name": "r", "owner": {"login": "stranger"}}}

    def handler(request):
        if not _is_graphql(request):
            return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=42)])
        kind = _graphql_kind(request)
        if kind == "discover":
            return _owned(42)
        if kind == "detail":
            detail_calls.append(_detail_number(request))
            return httpx.Response(500, text="boom")
        # Crowded page without the owned PR, so discovery runs and its proved
        # #42 needs the detail fetch that fails below.
        return httpx.Response(
            200,
            json={
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                    "repository": {"b0": {"nodes": [foreign], "pageInfo": {"hasNextPage": True, "endCursor": "c"}}},
                }
            },
        )

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler))
    repo = snap["sessions"][0]["repos"][0]
    assert detail_calls == [42]  # attempted exactly once
    assert [p["number"] for p in repo["pulls"]] == [42]  # served from REST, not hidden
    assert repo["error"] is None
    assert refresh._graphql_cache == {}  # no fresh cache records the absence
    assert refresh._retry_cooldown != {}  # transient: a short retry, not the 30 min window
    assert refresh._truncated_until == {}


def test_discovery_http_rate_limit_arms_backoff_and_serves_rest(tmp_path):
    """Discovery runs after the chunk's main request has returned, so an HTTP
    rate limit there must not escape the chunk handlers: that would degrade
    every remaining key to an ``internal`` error and never arm the GraphQL
    gate. Instead the gate arms and this key serves REST/stale."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    foreign = {**_gql_node(number=99), "headRepository": {"name": "r", "owner": {"login": "stranger"}}}

    # Only a backed-off probe still needs discovery, so arm the REST gate and
    # seed the cached list the blocked probe answers with.
    refresh._etag_cache[("github.com", "o", "r", "feature", "o", "r")] = {
        "etag": 'W/"v1"',
        "pulls": refresh._trim([_pull(number=7)]),
    }
    refresh._backoff["github.com"]["rest"]["until"] = time.monotonic() + 60

    def handler(request):
        if not _is_graphql(request):
            raise AssertionError("a backed-off REST probe must not reach the API")
        if _graphql_kind(request) == "discover":
            return httpx.Response(
                403,
                headers={"X-RateLimit-Remaining": "0"},
                json={"message": "API rate limit exceeded"},
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                    "repository": {"b0": {"nodes": [foreign], "pageInfo": {"hasNextPage": True, "endCursor": "c"}}},
                }
            },
        )

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler))
    repo = snap["sessions"][0]["repos"][0]
    assert repo["error"] is None  # not a degraded "internal" failure
    assert [p["number"] for p in repo["pulls"]] == [7]  # REST/stale served
    assert refresh._backoff["github.com"]["graphql"]["until"] > time.monotonic()  # the gate armed
    # A rate-limited attempt is a transient failure: a short retry, not the
    # long window reserved for a page that will truncate the same way.
    assert refresh._retry_cooldown != {}
    assert refresh._truncated_until == {}


def test_owned_pr_off_crowded_page_fetched_by_number_without_discovery(tmp_path):
    """The owned open PR pushed off a crowded page is fetched by number, not
    discovered: REST already named it, and discovery on a name with more
    same-name PRs than its page bound can never complete. Both tiers take the
    by-number path, so a long-lived crowded branch keeps its rich data instead
    of serving the REST shape forever."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    kinds: list[str] = []
    foreign = {**_gql_node(number=99), "headRepository": {"name": "r", "owner": {"login": "stranger"}}}

    def handler(request):
        if not _is_graphql(request):
            if request.headers.get("If-None-Match") == 'W/"v1"':
                return httpx.Response(304)
            return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=42)])
        kind = _graphql_kind(request)
        kinds.append(kind)
        if kind == "discover":
            # Never proves completeness: the server always reports another page.
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                        "repository": {
                            "pullRequests": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c"}}
                        },
                    }
                },
            )
        if kind == "detail":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                        "repository": {"pullRequest": _gql_node(number=_detail_number(request))},
                    }
                },
            )
        # Crowded, and the owned PR is not on it: foreign same-name PRs filled
        # ``first: 3``.
        return httpx.Response(
            200,
            json={
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                    "repository": {"b0": {"nodes": [foreign], "pageInfo": {"hasNextPage": True, "endCursor": "c"}}},
                }
            },
        )

    transport = httpx.MockTransport(handler)
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    pull = snap["sessions"][0]["repos"][0]["pulls"][0]
    assert pull["number"] == 42
    assert pull["checks"]["state"] == "succeeded"  # rich fields, not the REST shape
    assert "discover" not in kinds
    assert refresh._truncated_until == {}
    assert refresh._retry_cooldown == {}

    # The digest tier renders the same answer without discovery: the 304 says
    # the REST list still names #42.
    _expire_graphql_cache()
    kinds.clear()
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    pull = snap["sessions"][0]["repos"][0]["pulls"][0]
    assert pull["number"] == 42
    assert pull["checks"]["state"] == "succeeded"
    assert "discover" not in kinds
    assert "detail" in kinds  # fetched by number again, still no discovery
    assert refresh._truncated_until == {}


def test_discovery_page_bound_on_cache_served_probe_cools_short(tmp_path):
    """A discovery that exhausts its page bound is normally a page certain to
    truncate the same way, but only this tick's live probe can establish that:
    a backoff-served probe cannot say whether the crowding is still there. That
    tick cools on the short retry instead of withholding the rich shape for the
    long window on top of an already stale REST list."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    kinds: list[str] = []
    foreign = {**_gql_node(number=99), "headRepository": {"name": "r", "owner": {"login": "stranger"}}}

    refresh._etag_cache[("github.com", "o", "r", "feature", "o", "r")] = {
        "etag": 'W/"v1"',
        "pulls": refresh._trim([_pull(number=7)]),
    }
    refresh._backoff["github.com"]["rest"]["until"] = time.monotonic() + 60

    def handler(request):
        if not _is_graphql(request):
            raise AssertionError("a backed-off REST probe must not reach the API")
        kinds.append(_graphql_kind(request))
        if kinds[-1] == "discover":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                        "repository": {
                            "pullRequests": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c"}}
                        },
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                    "repository": {"b0": {"nodes": [foreign], "pageInfo": {"hasNextPage": True, "endCursor": "c"}}},
                }
            },
        )

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler))
    repo = snap["sessions"][0]["repos"][0]
    assert [p["number"] for p in repo["pulls"]] == [7]  # the REST list still lists it
    assert repo["error"] is None
    assert refresh._truncated_until == {}  # no long window without a live census
    assert refresh._retry_cooldown != {}  # the short retry instead


def test_discovery_page_bound_on_fresh_probe_arms_truncation_window(tmp_path):
    """With this tick's REST probe live, a discovery that exhausts its page bound
    is a page certain to truncate the same way, so the full query cools for the
    long window while the fresh REST census is served. It is not a per-key
    transient failure."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    kinds: list[str] = []

    def handler(request):
        if not _is_graphql(request):
            return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=7)])
        kinds.append(_graphql_kind(request))
        if kinds[-1] == "discover":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                        "repository": {
                            "pullRequests": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c"}}
                        },
                    }
                },
            )
        # The page names an owned OPEN PR the probe does not list, so the two
        # sources disagree and identity discovery has to arbitrate.
        return httpx.Response(
            200,
            json={
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                    "repository": {
                        "b0": {
                            "nodes": [_gql_node(number=5)],
                            "pageInfo": {"hasNextPage": True, "endCursor": "c"},
                        }
                    },
                }
            },
        )

    snap = refresh.build_snapshot(sessions, env=_Env(), transport=httpx.MockTransport(handler))
    repo = snap["sessions"][0]["repos"][0]
    assert [p["number"] for p in repo["pulls"]] == [7]  # the fresh REST census is served
    assert repo["error"] is None
    assert refresh._truncated_until != {}  # certain to truncate again: long window
    assert refresh._retry_cooldown == {}


def test_digest_ownership_truncation_arms_retry_cooldown(tmp_path):
    """An unproven digest tick bumps nothing and holds no marker, so without a
    cooldown the very next network tick re-spends the same serial discovery
    pages: on a crowded name that is a permanent burn. The digest tier cools the
    key instead, and the next tick spends no query at all."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    sessions = [{"id": "s1", "project_path": str(ws)}]
    kinds: list[str] = []
    foreign = {**_gql_node(number=99), "headRepository": {"name": "r", "owner": {"login": "stranger"}}}
    phase = {"crowded": False}

    def page(nodes, crowded):
        return httpx.Response(
            200,
            json={
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                    "repository": {"b0": {"nodes": nodes, "pageInfo": {"hasNextPage": crowded, "endCursor": "c"}}},
                }
            },
        )

    def handler(request):
        if not _is_graphql(request):
            if request.headers.get("If-None-Match") == 'W/"v1"':
                return httpx.Response(304)
            return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[_pull(number=7)])
        kinds.append(_graphql_kind(request))
        if kinds[-1] == "discover":
            # Never proves completeness: the server always reports another page.
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                        "repository": {
                            "pullRequests": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c"}}
                        },
                    }
                },
            )
        return page([_gql_node(number=7)] if not phase["crowded"] else [foreign], crowded=phase["crowded"])

    transport = httpx.MockTransport(handler)
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)  # seed the rich cache

    _expire_graphql_cache()
    refresh._backoff["github.com"]["rest"]["until"] = time.monotonic() + 60  # a cached probe is not a census
    phase["crowded"] = True
    kinds.clear()
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)

    assert "discover" in kinds
    assert refresh._retry_cooldown != {}  # cooled, so the next tick cannot re-spend it
    assert refresh._truncated_until == {}
    assert [p["number"] for p in snap["sessions"][0]["repos"][0]["pulls"]] == [7]

    # The cooldown gates both tiers: the next tick spends no GraphQL query.
    kinds.clear()
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    assert kinds == []


@pytest.mark.parametrize("authenticated", [False, True])
def test_ghes_forks_keep_host_destination_and_head_identity(tmp_path, monkeypatch, authenticated):
    # Real remotes: the same owner/branch can be pushed from different repos on each server.
    monkeypatch.undo()
    sessions = []
    for host in ("a.corp", "b.corp"):
        for head_repo in ("fork", "other"):
            path = tmp_path / host / head_repo
            _make_repo(path, remote=f"https://{host}/me/{head_repo}.git")
            _git(path, "remote", "add", "upstream", f"git@{host}:up/stream.git")
            _git(path, "remote", "add", "cross-host", "https://github.com/forbidden/remote.git")
            _git(path, "remote", "add", "untrusted", "https://untrusted.corp/forbidden/remote.git")
            sessions.append({"id": f"{host}/{head_repo}", "project_path": str(path)})
    requests = []
    tokens = {"a.corp": "only-a", "b.corp": "only-b"}

    def owned_node(host, head_repo, number):
        return {
            **_gql_node(number),
            "url": f"https://{host}/up/stream/pull/{number}",
            "headRepository": {"name": head_repo, "owner": {"login": "me"}},
        }

    def handler(request):
        requests.append(request)
        host = request.url.host
        assert host in ("a.corp", "b.corp")
        assert request.headers.get("Authorization") == (f"Bearer {tokens[host]}" if authenticated else None)
        nodes = [owned_node(host, "fork", 7), owned_node(host, "other", 8)]
        if request.method == "POST":
            variables = json.loads(request.content)["variables"]
            found = nodes if (variables["owner"], variables["repo"]) == ("up", "stream") else []
            return httpx.Response(200, json={"data": {"repository": _alias_repo(request, {"feature": found})}})
        if request.url.path.endswith("/stacks"):
            return httpx.Response(404, json={"message": "Not Found"})
        found = nodes if request.url.path == "/api/v3/repos/up/stream/pulls" else []
        return httpx.Response(
            200,
            headers={"ETag": host},
            json=[
                {**_pull(node["number"], owner="me", repo=node["headRepository"]["name"]), "html_url": node["url"]}
                for node in found
            ],
        )

    transport = httpx.MockTransport(handler)
    env = _MultiHostEnv() if authenticated else _NoToken()
    trusted = {host: GitHubHost.enterprise(host) for host in ("a.corp", "b.corp")}
    trusted["github.com"] = GitHubHost.dotcom()
    for _ in range(2):
        snap = refresh.build_snapshot(sessions, env=env, transport=transport, trusted=trusted)
        assert snap["auth"] == {"a.corp": {"present": authenticated}, "b.corp": {"present": authenticated}}
        for session in snap["sessions"]:
            host, head_repo = session["session_id"].split("/")
            repo = session["repos"][0]
            assert repo["error"] is None
            assert repo["host"] == host
            assert repo["repo"] == f"me/{head_repo}"
            assert [p["url"] for p in repo["pulls"]] == [
                f"https://{host}/up/stream/pull/{7 if head_repo == 'fork' else 8}"
            ]
    assert all("/forbidden/" not in r.url.path for r in requests)
    assert all("forbidden" not in r.content.decode() for r in requests if r.method == "POST")


def _numbered_detail(  # noqa: PLR0913 - the staged failures a caller may combine
    request, *, node, detail_status=None, detail_body=None, remaining=5000, by_number=None
):
    """The by-number detail answer, or the failure the fixture staged for it."""
    if detail_status is not None:
        return httpx.Response(detail_status, json={"message": "boom"})
    if detail_body is not None:
        return httpx.Response(200, json=detail_body)
    answer = node if by_number is None else by_number.get(_detail_number(request))
    return httpx.Response(
        200,
        json={
            "data": {
                "rateLimit": {"cost": 1, "remaining": remaining, "resetAt": "x"},
                "repository": {"pullRequest": answer},
            }
        },
    )


def _numbered_rest(request, *, rest_status=None, rest_status_by_head=None, rest_pulls=None):
    """The REST side: a staged failure, a pull detail answer, or an empty branch probe."""
    head = (request.url.params.get("head") or "").split(":")[-1]
    status = (rest_status_by_head or {}).get(head, rest_status)
    if status is not None:
        return httpx.Response(status, json={"message": "boom"})
    tail = request.url.path.rsplit("/", 1)[-1]
    if rest_pulls is not None and tail.isdigit() and int(tail) in rest_pulls:
        return httpx.Response(200, json=rest_pulls[int(tail)])
    return httpx.Response(200, headers={"ETag": 'W/"v1"'}, json=[])


def _numbered_transport(  # noqa: PLR0913 - one knob per failure a fixture needs to stage
    node,
    requests,
    *,
    detail_status=None,
    detail_body=None,
    stack=(),
    remaining=5000,
    rest_status=None,
    threads_page=None,
    branch_nodes=None,
    by_number=None,
    rest_status_by_head=None,
    rest_pulls=None,
):
    """Token path for a ``pr-<n>`` checkout: no PR carries the local branch name,
    while the by-number detail query answers ``node`` (``None`` for no PR).

    ``detail_status`` or ``detail_body`` fails that query instead, ``remaining``
    is the detail response's budget report, ``rest_status`` fails the branch-keyed
    REST probe (an origin error), ``threads_page`` answers the follow-up
    review-threads query, and ``stack`` is what the stack endpoint reports for any
    pull request. ``branch_nodes`` maps a branch to the PRs its branch-keyed query
    reports, and ``by_number`` answers the detail query per number, for the cases
    where one repository holds several PRs at once.
    """

    def detail(request):
        return _numbered_detail(
            request,
            node=node,
            detail_status=detail_status,
            detail_body=detail_body,
            remaining=remaining,
            by_number=by_number,
        )

    def rest(request):
        return _numbered_rest(
            request, rest_status=rest_status, rest_status_by_head=rest_status_by_head, rest_pulls=rest_pulls
        )

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("/stacks"):
            return httpx.Response(200, json=[{"pull_requests": [{"number": n} for n in stack]}])
        if not _is_graphql(request):
            return rest(request)
        if "$id: ID!" in json.loads(request.content.decode()).get("query", ""):
            return httpx.Response(200, json={"data": {"rateLimit": {"remaining": 5000}, **(threads_page or {})}})
        if _graphql_kind(request) == "detail":
            return detail(request)
        return httpx.Response(
            200,
            json={
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                    "repository": {
                        alias: {"nodes": conn["nodes"], "pageInfo": {"hasNextPage": False, "endCursor": None}}
                        for alias, conn in _alias_repo(request, branch_nodes or {}).items()
                    },
                }
            },
        )

    return httpx.MockTransport(handler)


def _detail_requests(requests):
    return [r for r in requests if _is_graphql(r) and _graphql_kind(r) == "detail"]


def _numbered_session(tmp_path, branch):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r", branch=branch)
    return [{"id": "s1", "project_path": str(ws)}]


def test_pr_number_branch_resolves_its_pull_by_number(tmp_path):
    """A worktree checked out as `pr-5058` sits on no branch the PR has, so the
    branch lookups are empty; the number in the name is the only handle."""
    node = _gql_node(number=5058)
    node["headRefName"] = "fix/5054-indeterminate-resume-probe"
    requests = []
    snap = refresh.build_snapshot(
        _numbered_session(tmp_path, "pr-5058"), env=_Env(), transport=_numbered_transport(node, requests)
    )
    repo = snap["sessions"][0]["repos"][0]
    assert repo["error"] is None
    assert [pull["number"] for pull in repo["pulls"]] == [5058]
    assert [r for r in _detail_requests(requests) if _detail_number(r) == 5058]


def test_pr_number_branch_without_a_pull_stays_empty(tmp_path):
    """A number that is not a PR of this repository adds nothing."""
    requests = []
    snap = refresh.build_snapshot(
        _numbered_session(tmp_path, "pr-9999"), env=_Env(), transport=_numbered_transport(None, requests)
    )
    assert snap["sessions"][0]["repos"][0]["pulls"] == []


# --- a Session started from one of this plugin's suggestions -------------------------


def _suggested_session(tmp_path, suggestion, branch="feature"):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r", branch=branch)
    return [{"id": "s1", "project_path": str(ws), "suggestion": suggestion}]


def _linked(source_url="https://github.com/o/r/pull/42", provider="agent-of-empires.github"):
    return {"provider_id": provider, "id": "abc", "source_url": source_url}


def test_a_suggestion_session_shows_the_pull_it_was_started_for(tmp_path):
    """A Session started from a review suggestion sits on a branch the PR does not
    have, and the PR's head is a colleague's fork, so neither branch lookup nor the
    head-ownership rule of a `pr-<n>` checkout can find it: the link names it."""
    node = _gql_node(number=42)
    node["headRefName"] = "their/fix"
    node["headRepository"] = {"name": "r", "owner": {"login": "them"}}
    requests = []
    snap = refresh.build_snapshot(
        _suggested_session(tmp_path, _linked()), env=_Env(), transport=_numbered_transport(node, requests)
    )
    repo = snap["sessions"][0]["repos"][0]
    assert repo["error"] is None
    assert [pull["number"] for pull in repo["pulls"]] == [42]
    assert [r for r in _detail_requests(requests) if _detail_number(r) == 42]


@pytest.mark.parametrize(
    "suggestion",
    [
        _linked(provider="acme.linear"),
        _linked(source_url="https://github.com/o/r/issues/42"),
        _linked(source_url="https://example.com/o/r/pull/42"),
        {"provider_id": "agent-of-empires.github", "id": "abc"},
    ],
)
def test_only_this_plugins_pull_urls_are_read(tmp_path, suggestion):
    """Another provider's item, an issue, or a foreign host says nothing about a PR,
    and costs no query."""
    requests = []
    snap = refresh.build_snapshot(
        _suggested_session(tmp_path, suggestion),
        env=_Env(),
        transport=_numbered_transport(_gql_node(number=42), requests),
    )
    assert snap["sessions"][0]["repos"][0]["pulls"] == []
    assert _detail_requests(requests) == []


def test_a_suggestion_sessions_pull_reaches_the_session_list_glyphs(tmp_path):
    """The point of binding the link: the Session's row carries the PR's badge and
    the words column every other PR-backed Session gets, with no branch of its own
    to find it by."""
    node = _gql_node(number=42)
    node["headRepository"] = {"name": "r", "owner": {"login": "them"}}
    snap = refresh.build_snapshot(
        _suggested_session(tmp_path, _linked()), env=_Env(), transport=_numbered_transport(node, [])
    )
    params = uistate.snapshot_ui_state_params(snap)
    badge = next(p for p in params if p["slot"] == "row-badge")
    assert badge["payload"]["href"] == "https://github.com/o/r/pull/42"
    # Every chip of the row belongs to that PR: the affordance plus its state chips.
    assert badge["payload"]["items"]
    assert {item["href"] for item in badge["payload"]["items"]} == {"https://github.com/o/r/pull/42"}
    column = next(p for p in params if p["slot"] == "row-column")
    assert column["payload"]["text"]


def test_a_link_to_another_repository_adds_no_pull(tmp_path):
    """The Session's own checkouts are all a linked PR may join; a pull in some
    other repository is not this row's, so nothing is invented for it -- and the
    lookup it would need is never spent."""
    requests = []
    snap = refresh.build_snapshot(
        _suggested_session(tmp_path, _linked(source_url="https://github.com/other/r/pull/42")),
        env=_Env(),
        transport=_numbered_transport(_gql_node(number=42), requests),
    )
    assert snap["sessions"][0]["repos"][0]["pulls"] == []
    assert _detail_requests(requests) == []


def test_a_link_to_the_upstream_repository_joins_a_fork_checkout(tmp_path, monkeypatch):
    """A workspace whose origin is a fork still covers its configured upstream (an
    ordinary upstream lookup searches it), so the upstream PR it was started for
    belongs on that row."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r", remote="https://github.com/me/fork.git")
    _git(ws / "r", "remote", "add", "upstream", "https://github.com/o/r.git")
    # Replace the autouse origin-only patch only: this test is about a configured
    # upstream, and the shared ``gh`` discovery stub has to stay installed.
    monkeypatch.setattr(refresh, "_remote_repos", _configured_remotes)
    sessions = [{"id": "s1", "project_path": str(ws), "suggestion": _linked()}]
    linked_pull = _gql_node(number=42)
    linked_pull["headRepository"] = {"name": "r", "owner": {"login": "them"}}
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=_numbered_transport(linked_pull, []))
    repo = snap["sessions"][0]["repos"][0]
    assert repo["repo"] == "me/fork"
    assert [pull["number"] for pull in repo["pulls"]] == [42]


def test_a_detached_fork_checkout_still_covers_its_upstream(tmp_path, monkeypatch):
    """A detached checkout has no branch key, so its coverage cannot come from the
    keyed destinations: the upstream it configured still has to count."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r", remote="https://github.com/me/fork.git")
    _git(ws / "r", "remote", "add", "upstream", "https://github.com/o/r.git")
    _git(ws / "r", "checkout", "--detach", "HEAD")
    monkeypatch.setattr(refresh, "_remote_repos", _configured_remotes)
    sessions = [{"id": "s1", "project_path": str(ws), "suggestion": _linked()}]
    linked_pull = _gql_node(number=42)
    linked_pull["headRepository"] = {"name": "r", "owner": {"login": "them"}}
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=_numbered_transport(linked_pull, []))
    assert [pull["number"] for pull in snap["sessions"][0]["repos"][0]["pulls"]] == [42]


def test_repository_coverage_is_read_per_checkout_not_per_query_key():
    """Two worktrees of one origin share a query key but can configure different
    remotes; neither may lend its destinations to the other."""
    key = ("github.com", "me", "fork", "feature")
    ident = {
        (os.path.realpath("/a"), "feature"): ("github.com", "me/fork", key),
        (os.path.realpath("/b"), "feature"): ("github.com", "me/fork", key),
    }
    remotes = {(os.path.realpath("/a"), "feature"): [("o", "r")]}
    covered = refresh._session_repositories(ident, remotes, [("/a", "feature"), ("/b", "feature")])
    assert ("github.com", "o/r") in covered[0]
    assert ("github.com", "o/r") not in covered[1]
    assert ("github.com", "me/fork") in covered[1]


def test_a_stale_checkout_copy_yields_to_the_links_fresh_one(tmp_path):
    """The two lookups cache independently: when the checkout can only serve its
    cached copy and the link answered afresh, the row shows the fresh answer."""
    by_branch = _gql_node(number=42)
    by_branch["title"] = "from-branch"
    by_link = _gql_node(number=42)
    by_link["title"] = "from-link"
    by_link["headRepository"] = {"name": "r", "owner": {"login": "them"}}
    sessions = _suggested_session(tmp_path, _linked())
    refresh.build_snapshot(
        sessions,
        env=_Env(),
        transport=_numbered_transport(None, [], branch_nodes={"feature": [by_branch]}, by_number={42: by_link}),
    )

    snap = refresh.build_snapshot(
        sessions,
        env=_Env(),
        transport=_numbered_transport(
            None,
            [],
            branch_nodes={"feature": [by_branch]},
            by_number={42: by_link},
            rest_status_by_head={"feature": 500},
        ),
        force=True,
    )

    pulls = snap["sessions"][0]["repos"][0]["pulls"]
    assert [pull["number"] for pull in pulls] == [42]
    assert pulls[0]["title"] == "from-link"


def test_a_checkouts_own_record_beats_the_links_copy_of_the_same_pull(tmp_path):
    """The link has its own cache, so its copy of a PR can be older than the one the
    checkout's branch lookup just refreshed; the row keeps the checkout's."""
    by_branch = _gql_node(number=42)
    by_branch["title"] = "from-branch"
    by_link = _gql_node(number=42)
    by_link["title"] = "from-link"
    by_link["headRepository"] = {"name": "r", "owner": {"login": "them"}}
    snap = refresh.build_snapshot(
        _suggested_session(tmp_path, _linked()),
        env=_Env(),
        transport=_numbered_transport(None, [], branch_nodes={"feature": [by_branch]}, by_number={42: by_link}),
    )
    pulls = snap["sessions"][0]["repos"][0]["pulls"]
    assert [pull["number"] for pull in pulls] == [42]
    assert pulls[0]["title"] == "from-branch"


def _two_repo_workspace(tmp_path, first_branch):
    """Two Sessions, each checking out its own worktree of github.com/o/r."""
    one = tmp_path / "one"
    one.mkdir()
    _make_repo(one / "r", branch=first_branch)
    two = tmp_path / "two"
    two.mkdir()
    _make_repo(two / "r", branch="feature")
    return [
        {"id": "checkout", "project_path": str(one)},
        {"id": "linked", "project_path": str(two), "suggestion": _linked()},
    ]


def _repo(snapshot, session_id):
    return next(session["repos"][0] for session in snapshot["sessions"] if session["session_id"] == session_id)


def _session(snapshot, session_id):
    return next(session for session in snapshot["sessions"] if session["session_id"] == session_id)


def test_a_suggestion_link_does_not_read_a_pr_named_checkouts_result(tmp_path):
    """`pr-42` as a local branch and o/r#42 named by a link are two identities
    spelled the same way: the checkout's own branch match must not stand in for
    the linked PR, and the link's answer must not stand in for the checkout."""
    checkout_pull = _gql_node(number=99)
    checkout_pull["headRefName"] = "pr-42"
    linked_pull = _gql_node(number=42)
    linked_pull["headRefName"] = "their/fix"
    linked_pull["headRepository"] = {"name": "r", "owner": {"login": "them"}}
    snap = refresh.build_snapshot(
        _two_repo_workspace(tmp_path, "pr-42"),
        env=_Env(),
        transport=_numbered_transport(
            None, [], branch_nodes={"pr-42": [checkout_pull]}, by_number={99: checkout_pull, 42: linked_pull}
        ),
    )
    assert [pull["number"] for pull in _repo(snap, "checkout")["pulls"]] == [99]
    assert [pull["number"] for pull in _repo(snap, "linked")["pulls"]] == [42]


def test_a_link_does_not_answer_for_a_pr_named_checkout(tmp_path):
    """The link lookup may accept a fork-headed PR; a checkout named `pr-42`
    cannot prove it owns one, so that answer must not become its row."""
    fork = _gql_node(number=42)
    fork["headRefName"] = "their/fix"
    fork["headRepository"] = {"name": "r", "owner": {"login": "them"}}
    snap = refresh.build_snapshot(
        _two_repo_workspace(tmp_path, "pr-42"), env=_Env(), transport=_numbered_transport(fork, [])
    )
    assert _repo(snap, "checkout")["pulls"] == []
    assert [pull["number"] for pull in _repo(snap, "linked")["pulls"]] == [42]


def test_a_linked_pull_reads_with_the_configured_display_verdicts(tmp_path):
    """A PR found through a link and the same PR found through a branch must read
    the same: an ignored bot commenter still downgrades it."""
    node = _gql_node(number=42, decision=None)
    node["headRepository"] = {"name": "r", "owner": {"login": "them"}}
    node["reviews"] = {
        "nodes": [{"state": "COMMENTED", "body": "hi", "author": {"login": "coderabbitai", "__typename": "Bot"}}]
    }
    node["reviewThreads"] = {"nodes": []}
    transport = _numbered_transport(node, [])
    here = tmp_path / "here"
    here.mkdir()
    plain = refresh.build_snapshot(_suggested_session(here, _linked()), env=_Env(), transport=transport)
    assert _repo(plain, "s1")["pulls"][0]["review_state"] == "commented"
    there = tmp_path / "there"
    there.mkdir()
    quiet = refresh.build_snapshot(
        _suggested_session(there, _linked()),
        env=_Env(),
        transport=transport,
        settings=refresh.SnapshotSettings(ignored_commenters=graphql.parse_ignored_commenters("coderabbitai")),
    )
    assert _repo(quiet, "s1")["pulls"][0]["review_state"] == "waiting"


def test_a_linked_pull_only_joins_an_entry_on_its_own_host():
    """A public link says nothing about an enterprise checkout that happens to
    name the same ``owner/repo``."""
    entry = {"host": "a.corp", "repo": "o/r", "pulls": []}
    key = ("github.com", "o", "r", "pr-42")
    merged = refresh._merge_suggested_pull(
        [refresh._RepoRow(entry, {("a.corp", "o/r")}, stale=False)],
        key,
        {key: {"pulls": [_pull(42, owner="them")]}},
        refresh.DEFAULT_SNAPSHOT_SETTINGS,
    )
    assert merged is False
    assert entry["pulls"] == []


def test_a_failed_link_lookup_keeps_the_session_stale(tmp_path):
    """The PR a Session was started for must not read as current just because the
    branch lookups succeeded: its own lookup never answered."""
    snap = refresh.build_snapshot(
        _suggested_session(tmp_path, _linked()),
        env=_Env(),
        transport=_numbered_transport(_gql_node(number=42), [], detail_status=502),
    )
    assert snap["sessions"][0]["repos"][0]["pulls"] == []
    assert "freshness" not in snap["sessions"][0]


def test_a_pr_that_is_a_stack_member_shows_directly_once_it_is_linked(tmp_path):
    """The link names a PR the checkout's stack already carries as a pointer; the
    direct record must replace it, or the row shows the PR it was started for as
    nothing at all (`stack_only` records are not row pulls)."""
    stack_head = _gql_node(number=99)
    stack_head["headRefName"] = "pr-99"
    linked_pull = _gql_node(number=42)
    linked_pull["headRepository"] = {"name": "r", "owner": {"login": "them"}}
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r", branch="pr-99")
    sessions = [{"id": "s1", "project_path": str(ws), "suggestion": _linked()}]
    snap = refresh.build_snapshot(
        sessions,
        env=_Env(),
        transport=_numbered_transport(
            None,
            [],
            stack=(99, 42),
            by_number={99: stack_head, 42: linked_pull},
            rest_pulls={99: _pull(99), 42: _pull(42)},
        ),
    )
    pulls = {pull["number"]: pull for pull in snap["sessions"][0]["repos"][0]["pulls"]}
    assert set(pulls) == {99, 42}
    assert pulls[42].get("stack_only") is not True
    assert pulls[42]["stack"]


def test_a_link_shows_a_pull_whose_head_repository_failed_to_load(tmp_path):
    """A link names its pull instead of owning it, so an errored ``headRepository``
    is no reason to throw away an otherwise usable answer."""
    node = _gql_node(number=42)
    node["headRefName"] = "their/fix"
    node["headRepository"] = None
    body = {
        "data": {
            "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
            "repository": {"pullRequest": node},
        },
        "errors": [{"message": "headRepository: timeout"}],
    }
    snap = refresh.build_snapshot(
        _suggested_session(tmp_path, _linked()), env=_Env(), transport=_numbered_transport(None, [], detail_body=body)
    )
    repo = snap["sessions"][0]["repos"][0]
    assert [pull["number"] for pull in repo["pulls"]] == [42]
    assert "freshness" not in snap["sessions"][0]  # partial data is shown, not claimed


def test_a_detached_checkout_can_still_resolve_its_link(tmp_path):
    """A detached checkout has a repository but no branch key, so it contributes no
    branch destination; the link is resolved by the repository it names."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r")
    _git(ws / "r", "checkout", "--detach", "HEAD")
    sessions = [{"id": "s1", "project_path": str(ws), "suggestion": _linked()}]
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=_numbered_transport(_gql_node(number=42), []))
    assert [pull["number"] for pull in snap["sessions"][0]["repos"][0]["pulls"]] == [42]


def _row(entry, *, stale=False, stale_ids=frozenset()):
    return refresh._RepoRow(entry, set(), stale, set(stale_ids))


def test_duplicate_pulls_across_rows_keep_the_freshest_record():
    """The pane shows a pull once, so the row order must not decide between an
    older record and the one a checkout just answered with."""
    held = {"pulls": [{"url": "u", "title": "older", "stack": ["s"]}], "error": None}
    fresh = {"pulls": [{"url": "u", "title": "fresh"}], "error": None}

    rows = [_row(held, stale=True, stale_ids={id(held["pulls"][0])}), _row(fresh)]
    refresh._dedupe_session_pulls(rows)

    assert held["pulls"] == []
    assert fresh["pulls"][0]["title"] == "fresh"
    assert fresh["pulls"][0]["stack"] == ["s"], "the stack map stays with the record"


def test_a_freshened_record_in_a_stale_row_still_wins():
    """A row whose checkout answer was cached can still hold a record a fresh link
    lookup just replaced, and that record must not lose to the cached one."""
    held = {"pulls": [{"url": "u", "title": "older"}], "error": None}
    other = {"pulls": [{"url": "u", "title": "cached"}], "error": None}

    rows = [_row(held, stale=True), _row(other, stale=True, stale_ids={id(other["pulls"][0])})]
    refresh._dedupe_session_pulls(rows)

    assert other["pulls"] == []
    assert held["pulls"][0]["title"] == "older"


def test_a_pull_only_an_upstream_fallback_returned_keeps_its_staleness():
    """The origin answering does not make an upstream remote's cached copy current,
    so aggregation records which pulls came from the stale side."""
    origin = ("github.com", "o", "r", "main")
    upstream = ("github.com", "up", "r", "main")
    fetched = {
        origin: {"pulls": [{"url": "a"}], "_stale": False},
        upstream: {"pulls": [{"url": "b"}], "_stale": True},
    }

    result = refresh._checkout_results({origin: [origin, upstream]}, fetched)[origin]

    assert result["_stale"] is False
    assert result["_cached_urls"] == {"b"}


def test_a_stale_origin_names_no_cached_record_when_upstream_answered():
    """An empty set is a real answer: the origin being stale says nothing about the
    pull the upstream just returned."""
    origin = ("github.com", "o", "r", "main")
    upstream = ("github.com", "up", "r", "main")
    fetched = {
        origin: {"pulls": [], "_stale": True},
        upstream: {"pulls": [{"url": "b"}], "_stale": False},
    }

    result = refresh._checkout_results({origin: [origin, upstream]}, fetched)[origin]
    entry = {"pulls": result["pulls"]}

    assert result["_cached_urls"] == set()
    assert refresh._stale_record_ids(entry, stale=True, cached_urls=result["_cached_urls"]) == set()


def test_a_numbered_fallback_names_its_records_as_cached():
    """A failed numbered revalidation keeps its pull, and must say so: otherwise the
    record reads as answered like a fresh lookup."""
    cached = refresh._numbered_result({"pulls": [{"url": "a"}], "stale": True})
    answered = refresh._numbered_result({"pulls": [{"url": "a"}], "stale": False})

    assert cached is not None
    assert cached.result["_cached_urls"] == {"a"}
    assert answered is not None
    assert "_cached_urls" not in answered.result


def test_a_fresh_upstream_record_is_not_marked_cached_by_a_stale_origin():
    """Per-checkout freshness says the row is stale; per record, only what no source
    answered fresh is."""
    origin = ("github.com", "o", "r", "main")
    upstream = ("github.com", "up", "r", "main")
    fetched = {
        origin: {"pulls": [{"url": "a"}], "_stale": True},
        upstream: {"pulls": [{"url": "b"}], "_stale": False},
    }

    result = refresh._checkout_results({origin: [origin, upstream]}, fetched)[origin]
    entry = {"pulls": result["pulls"]}
    cached = refresh._stale_record_ids(entry, stale=True, cached_urls=result.get("_cached_urls"))

    assert [pull["url"] for pull in entry["pulls"] if id(pull) in cached] == ["a"]


def test_a_stale_promotion_does_not_displace_a_fresh_direct_record():
    """Promoting a stack pointer with a cached link answer leaves a *cached* record
    in a fresh row, so the current CI/review state another row holds still wins."""
    promoted = {"pulls": [{"url": "u", "title": "cached"}], "error": None}
    direct = {"pulls": [{"url": "u", "title": "current"}], "error": None}

    rows = [_row(promoted, stale_ids={id(promoted["pulls"][0])}), _row(direct)]
    refresh._dedupe_session_pulls(rows)

    assert promoted["pulls"] == []
    assert direct["pulls"][0]["title"] == "current"


def test_a_stale_link_answer_promotes_a_pointer_as_a_cached_record():
    entry = {"pulls": [{"url": "u", "stack_only": True}], "error": None}
    row = refresh._RepoRow(entry, {("github.com", "o/r")}, stale=False)

    refresh._place_linked_pull(row, {"u": {"url": "u", "title": "cached"}}, linked_stale=True)

    assert row.entry["pulls"][0]["title"] == "cached"
    assert row.served_stale(row.entry["pulls"][0]) is True


def test_a_direct_record_outranks_a_stack_pointer_across_rows():
    """A pointer is not a row pull at all, so it never displaces the direct record
    some other worktree holds -- even when that worktree served a cached answer."""
    pointer = {"pulls": [{"url": "u", "title": "pointer", "stack_only": True}], "error": None}
    direct = {"pulls": [{"url": "u", "title": "direct", "stack": ["s"]}], "error": None}

    refresh._dedupe_session_pulls([_row(pointer), _row(direct, stale=True)])

    assert pointer["pulls"] == []
    assert direct["pulls"][0]["title"] == "direct"
    assert direct["pulls"][0]["stack"] == ["s"]


def test_stack_transfer_copies_rather_than_rewriting_the_shared_record():
    """Pull objects come from the caches, so handing over a stack map must not
    rewrite the record another Session's assembly may be reading."""
    shared = {"url": "u", "title": "kept"}
    winner = {"pulls": [shared], "error": None}
    loser = {"pulls": [{"url": "u", "stack_only": True, "stack": ["s"]}], "error": None}

    refresh._dedupe_session_pulls([_row(winner), _row(loser)])

    assert shared.get("stack") is None
    assert winner["pulls"][0] is not shared
    assert winner["pulls"][0]["stack"] == ["s"]


def test_a_singleton_stack_does_not_replace_a_longer_one():
    """A stack map that only names the pull itself says nothing the record does not
    already know, so it must not overwrite a real stack."""
    kept = {"pulls": [{"url": "u", "stack": ["self", "parent"]}], "error": None}
    dropped = {"pulls": [{"url": "u", "stack_only": True, "stack": ["self"]}], "error": None}

    refresh._dedupe_session_pulls([_row(kept), _row(dropped)])

    assert kept["pulls"][0]["stack"] == ["self", "parent"]


def test_an_unrelated_field_error_does_not_hide_a_foreign_head(tmp_path):
    """Ownership is decided by the head the answer carried: a field error on
    something else must not turn a confirmed foreign pull into an unresolved one."""
    foreign = {**_gql_node(number=42), "headRepository": {"name": "r", "owner": {"login": "stranger"}}}
    body = {
        "data": {
            "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
            "repository": {"pullRequest": foreign},
        },
        "errors": [{"message": "Field 'mergeable' doesn't exist"}],
    }

    snap = refresh.build_snapshot(
        _numbered_session(tmp_path, "pr-42"), env=_Env(), transport=_numbered_transport(None, [], detail_body=body)
    )

    row = snap["sessions"][0]["repos"][0]
    assert row["pulls"] == []
    assert row["error"] is None
    assert (snap["sessions"][0].get("freshness") or {}).get("stale") is not True


class _ThreadPageClient:
    """A client whose detail query answers, but whose thread pages stop early."""

    host = SimpleNamespace(name="github.com")

    def __init__(self, node, page, errors=None):
        self.node = node
        self.page = page
        self.errors = errors

    def post_graphql(self, query, variables):
        if "$id: ID!" in query:
            answer = {"data": {"rateLimit": {"remaining": 5000}, **self.page}}
            if self.errors is not None:
                answer["errors"] = self.errors
            return answer
        return {
            "data": {
                "rateLimit": {"cost": 1, "remaining": 5000, "resetAt": "x"},
                "repository": {"pullRequest": self.node},
            }
        }


def test_a_thread_page_that_does_not_complete_marks_the_pull_stale():
    """A pull's unresolved count comes from every thread page, so a page that never
    arrived cannot be published as a current answer."""
    node = {
        **_gql_node(number=42),
        "reviewThreads": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}},
    }
    client = _ThreadPageClient(node, {"node": {"reviewThreads": {"pageInfo": {"hasNextPage": True}, "nodes": []}}})

    entry = refresh._numbered_entry(
        client,
        ("github.com", "o", "r", "pr-42"),
        42,
        flags=refresh._NormalizeFlags(required_checks_only=False, ignore_bot_approval_recommendations=False),
    )

    assert entry is not None
    assert entry["stale"] is True
    assert [pull["number"] for pull in entry["pulls"]] == [42]


def test_a_thread_page_past_the_cap_leaves_the_pull_current():
    """The cap bounds the requests, so stopping at it is all that will be read,
    not a failed read to retry."""
    node = {
        **_gql_node(number=42),
        "reviewThreads": {
            "nodes": [{"isResolved": True}] * refresh.MAX_REVIEW_THREADS,
            "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
        },
    }
    client = _ThreadPageClient(node, {"node": {"reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []}}})

    entry = refresh._numbered_entry(
        client,
        ("github.com", "o", "r", "pr-42"),
        42,
        flags=refresh._NormalizeFlags(required_checks_only=False, ignore_bot_approval_recommendations=False),
    )

    assert entry is not None
    assert entry["stale"] is False
    assert [pull["number"] for pull in entry["pulls"]] == [42]


def test_a_pending_thread_page_with_no_cursor_marks_the_pull_stale():
    """A connection that claims another page we have no cursor for is truncated,
    not exhausted, so the pull it produces cannot be published as current."""
    node = {
        **_gql_node(number=42),
        "reviewThreads": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": None}},
    }
    client = _ThreadPageClient(node, {"node": {"reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []}}})

    entry = refresh._numbered_entry(
        client,
        ("github.com", "o", "r", "pr-42"),
        42,
        flags=refresh._NormalizeFlags(required_checks_only=False, ignore_bot_approval_recommendations=False),
    )

    assert entry is not None
    assert entry["stale"] is True
    assert [pull["number"] for pull in entry["pulls"]] == [42]


def test_a_thread_page_without_a_page_info_marks_the_pull_stale():
    """An answer whose ``pageInfo`` never arrived says nothing about whether more
    threads exist, so it cannot be read as an exhausted connection."""
    node = {
        **_gql_node(number=42),
        "reviewThreads": {"nodes": []},
    }
    client = _ThreadPageClient(node, {"node": {"reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []}}})

    entry = refresh._numbered_entry(
        client,
        ("github.com", "o", "r", "pr-42"),
        42,
        flags=refresh._NormalizeFlags(required_checks_only=False, ignore_bot_approval_recommendations=False),
    )

    assert entry is not None
    assert entry["stale"] is True
    assert [pull["number"] for pull in entry["pulls"]] == [42]


@pytest.mark.parametrize(
    ("cap", "page_info"),
    [
        (500, {"hasNextPage": False}),
        (1, {"hasNextPage": True, "endCursor": "c2"}),
    ],
    ids=["exhausted", "capped"],
)
def test_a_thread_page_that_answers_with_errors_marks_the_pull_stale(monkeypatch, cap, page_info):
    """Usable nodes on an errored page are partial data: they stay on the pull, but
    they cannot be published as the whole thread answer."""
    node = {
        **_gql_node(number=42),
        "reviewThreads": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}},
    }
    monkeypatch.setattr(refresh, "MAX_REVIEW_THREADS", cap)
    client = _ThreadPageClient(
        node,
        {"node": {"reviewThreads": {"pageInfo": page_info, "nodes": [{"isResolved": False}]}}},
        errors=[{"message": "threads failed"}],
    )

    entry = refresh._numbered_entry(
        client,
        ("github.com", "o", "r", "pr-42"),
        42,
        flags=refresh._NormalizeFlags(required_checks_only=False, ignore_bot_approval_recommendations=False),
    )

    assert entry is not None
    assert entry["stale"] is True
    assert [pull["number"] for pull in entry["pulls"]] == [42]


def test_an_equal_copy_on_a_clean_row_is_the_one_kept():
    """A row with an error is skipped by the badge, so keeping its copy would drop
    the pull out of the status even though a clean row holds the same one."""
    errored = {"pulls": [{"url": "u", "title": "same"}], "error": "boom"}
    clean = {"pulls": [{"url": "u", "title": "same"}], "error": None}

    refresh._dedupe_session_pulls([_row(errored), _row(clean)])

    assert errored["pulls"] == []
    assert len(clean["pulls"]) == 1


def test_a_link_does_not_copy_a_pull_another_worktree_already_shows(tmp_path):
    """Two worktrees of one repository are two rows and one pane: a copy of a pull a
    row already resolved would only shadow it, so the link adds nothing there."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "a", branch="feature")
    _make_repo(ws / "b", branch="fix42")
    sessions = [{"id": "s1", "project_path": str(ws), "suggestion": _linked()}]
    by_branch = _gql_node(number=42)
    by_branch["title"] = "fresh"
    by_branch["headRefName"] = "fix42"
    by_link = _gql_node(number=42)
    by_link["title"] = "older"
    by_link["headRepository"] = {"name": "r", "owner": {"login": "them"}}
    snap = refresh.build_snapshot(
        sessions,
        env=_Env(),
        transport=_numbered_transport(None, [], branch_nodes={"fix42": [by_branch]}, by_number={42: by_link}),
    )
    rows = {row["name"]: row for row in snap["sessions"][0]["repos"]}
    assert len(rows["a"]["pulls"]) == 0
    assert rows["b"]["pulls"][0]["title"] == "fresh"


def test_a_linked_pull_survives_a_lost_token(tmp_path):
    """An auth failure is not a miss: the last answer stays on the row, marked
    stale, so the Session neither blanks nor claims it is current."""
    sessions = _suggested_session(tmp_path, _linked())
    node = _gql_node(number=42)
    node["headRepository"] = {"name": "r", "owner": {"login": "them"}}
    refresh.build_snapshot(sessions, env=_Env(), transport=_numbered_transport(node, []))

    snap = refresh.build_snapshot(sessions, env=_NoToken(), transport=_transport([]), force=True)

    assert [pull["number"] for pull in snap["sessions"][0]["repos"][0]["pulls"]] == [42]
    assert snap["sessions"][0]["freshness"]["stale"] is True


def test_a_link_without_a_token_claims_no_freshness(tmp_path):
    """Without a token the link cannot be looked up at all, so the Session must not
    read as current on the PR it was started for."""
    snap = refresh.build_snapshot(_suggested_session(tmp_path, _linked()), env=_NoToken(), transport=_transport([]))
    assert snap["sessions"][0]["repos"][0]["pulls"] == []
    assert "freshness" not in snap["sessions"][0]


def test_a_pr_named_checkout_keeps_its_own_verdict_beside_its_link(tmp_path):
    """The same `pr-42` checkout and #42 link collapse to one fingerprint key, so
    both results must still count: a failed checkout lookup cannot be hidden by a
    link that answered, nor the other way around."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r", branch="pr-42")
    sessions = [{"id": "s1", "project_path": str(ws), "suggestion": _linked()}]
    fork = _gql_node(number=42)
    fork["headRepository"] = {"name": "r", "owner": {"login": "them"}}
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=_numbered_transport(fork, [], rest_status=500))
    repo = snap["sessions"][0]["repos"][0]
    assert [pull["number"] for pull in repo["pulls"]] == [42]
    # The resolved pull is what the row shows; the failed checkout lookup only
    # keeps the Session from claiming its data is current.
    assert repo["error"] is None
    assert "freshness" not in snap["sessions"][0]


def test_a_linked_session_does_not_inherit_another_sessions_checkout_failure(tmp_path):
    """A link whose number happens to match another Session's `pr-42` checkout is
    still only this Session's own dependency: that checkout's failure is not its
    failure, and its own successful lookups still count."""
    fork = _gql_node(number=42)
    fork["headRepository"] = {"name": "r", "owner": {"login": "them"}}
    snap = refresh.build_snapshot(
        _two_repo_workspace(tmp_path, "pr-42"),
        env=_Env(),
        transport=_numbered_transport(fork, [], rest_status_by_head={"pr-42": 500}),
    )
    assert "freshness" not in _session(snap, "checkout")
    linked = _session(snap, "linked")
    assert linked["freshness"]["stale"] is False
    assert [pull["number"] for pull in linked["repos"][0]["pulls"]] == [42]


def test_two_sessions_linked_to_one_pull_query_it_once(tmp_path):
    """One refresh resolves each distinct link once, however many Sessions name it.

    The shared outcome is the *empty* one here: a forced refresh bypasses the
    numbered cache, so nothing but the per-refresh reuse stops the second Session
    from paying for the same answer again.
    """
    sessions = []
    for name in ("one", "two"):
        ws = tmp_path / name
        ws.mkdir()
        _make_repo(ws / "r")
        sessions.append({"id": name, "project_path": str(ws), "suggestion": _linked()})
        requests = []
    snap = refresh.build_snapshot(sessions, env=_Env(), transport=_numbered_transport(None, requests), force=True)
    assert len(_detail_requests(requests)) == 1
    for session in snap["sessions"]:
        assert session["repos"][0]["pulls"] == []


def test_plain_branch_never_queries_by_number(tmp_path):
    """Only a `pr-<n>` name triggers the fallback; a normal branch spends nothing."""
    requests = []
    refresh.build_snapshot(
        _numbered_session(tmp_path, "feature"), env=_Env(), transport=_numbered_transport(_gql_node(), requests)
    )
    assert _detail_requests(requests) == []


def test_failed_numbered_revalidation_keeps_the_pull_but_marks_it_stale(tmp_path, monkeypatch):
    """Unvalidated data must not pass as current: a failing by-number re-check
    serves the last known pull as stale and leaves the stamp where it was."""
    node = _gql_node(number=5058)
    node["headRefName"] = "fix/5054-indeterminate-resume-probe"
    sessions = _numbered_session(tmp_path, "pr-5058")
    times = iter(["2026-06-29T14:00:00Z", "2026-06-29T14:05:00Z"])
    monkeypatch.setattr(refresh, "_utc_now_iso", lambda: next(times))
    requests = []
    refresh.build_snapshot(sessions, env=_Env(), transport=_numbered_transport(node, requests))

    snap = refresh.build_snapshot(
        sessions,
        env=_Env(),
        transport=_numbered_transport(node, requests, detail_status=502),
        force=True,
    )

    assert [pull["number"] for pull in snap["sessions"][0]["repos"][0]["pulls"]] == [5058]
    assert snap["sessions"][0]["freshness"] == {"refreshed_at": "2026-06-29T14:00:00Z", "stale": True}


def test_numbered_pull_cache_tracks_normalization_settings(tmp_path):
    """A verdict computed under other settings must not survive a toggle."""
    node = _gql_node(number=5058)
    node["headRefName"] = "fix/5054-indeterminate-resume-probe"
    sessions = _numbered_session(tmp_path, "pr-5058")
    requests = []
    transport = _numbered_transport(node, requests)
    refresh.build_snapshot(sessions, env=_Env(), transport=transport)
    refresh.build_snapshot(
        sessions, env=_Env(), transport=transport, settings=refresh.SnapshotSettings(required_checks_only=True)
    )
    assert len(_detail_requests(requests)) == 2


def test_unresolved_numbered_branch_is_not_requeried_every_tick(tmp_path):
    """A number that resolves to nothing is an answer, cached for the window, so
    a misnamed worktree cannot spend a detail query on every refresh."""
    requests = []
    sessions = _numbered_session(tmp_path, "pr-9999")
    transport = _numbered_transport(None, requests)
    for _ in range(3):
        snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
        assert snap["sessions"][0]["repos"][0]["pulls"] == []
    assert len(_detail_requests(requests)) == 1


def test_numbered_graphql_error_envelope_keeps_the_last_known_pull(tmp_path, monkeypatch):
    """A 200 carrying an execution error nulls the pull; that is a failed answer,
    not GitHub saying the PR is gone, so the known pull must survive as stale."""
    node = _gql_node(number=5058)
    node["headRefName"] = "fix/5054-indeterminate-resume-probe"
    sessions = _numbered_session(tmp_path, "pr-5058")
    times = iter(["2026-06-29T14:00:00Z", "2026-06-29T14:05:00Z"])
    monkeypatch.setattr(refresh, "_utc_now_iso", lambda: next(times))
    requests = []
    refresh.build_snapshot(sessions, env=_Env(), transport=_numbered_transport(node, requests))

    snap = refresh.build_snapshot(
        sessions,
        env=_Env(),
        transport=_numbered_transport(
            node,
            requests,
            detail_body={"data": {"repository": None}, "errors": [{"message": "boom"}]},
        ),
        force=True,
    )

    assert [pull["number"] for pull in snap["sessions"][0]["repos"][0]["pulls"]] == [5058]
    assert snap["sessions"][0]["freshness"] == {"refreshed_at": "2026-06-29T14:00:00Z", "stale": True}


def test_numbered_partial_response_with_errors_still_shows_its_pull(tmp_path):
    """A usable pull that arrives alongside an error is partial data, not a
    failure: dropping it would blank a pull GitHub did tell us about."""
    node = _gql_node(number=5058)
    node["headRefName"] = "fix/5054-indeterminate-resume-probe"
    node["reviewThreads"] = {"nodes": [], "totalCount": 0, "pageInfo": {"hasNextPage": False}}
    requests = []
    snap = refresh.build_snapshot(
        _numbered_session(tmp_path, "pr-5058"),
        env=_Env(),
        transport=_numbered_transport(
            node,
            requests,
            detail_body={"data": {"repository": {"pullRequest": node}}, "errors": [{"message": "threads failed"}]},
        ),
    )
    assert [pull["number"] for pull in snap["sessions"][0]["repos"][0]["pulls"]] == [5058]


def test_numbered_partial_response_is_not_claimed_as_a_confirmed_verdict(tmp_path):
    """An errored nullable field must not become an authoritative verdict: a failed
    ``reviewDecision`` normalises to ``commented``, so the pull is shown stale
    rather than published (and cached) as a current answer."""
    node = _gql_node(number=5058)
    node["headRefName"] = "fix/5054-indeterminate-resume-probe"
    node["reviewThreads"] = {"nodes": [], "totalCount": 0, "pageInfo": {"hasNextPage": False}}
    node["reviewDecision"] = None
    requests = []
    snap = refresh.build_snapshot(
        _numbered_session(tmp_path, "pr-5058"),
        env=_Env(),
        transport=_numbered_transport(
            node,
            requests,
            detail_body={
                "data": {"repository": {"pullRequest": node}},
                "errors": [{"message": "reviewDecision failed", "path": ["repository", "pullRequest"]}],
            },
        ),
    )
    repo = snap["sessions"][0]["repos"][0]
    assert [pull["number"] for pull in repo["pulls"]] == [5058]
    # The errored answer confirms nothing, so the session's stamp must not advance.
    assert snap["sessions"][0].get("freshness") is None


def test_cold_failed_numbered_lookup_is_not_reported_fresh(tmp_path):
    """With nothing cached, a failed lookup must still read as unknown rather than
    as a confirmed absence of the pull."""
    requests = []
    snap = refresh.build_snapshot(
        _numbered_session(tmp_path, "pr-5058"),
        env=_Env(),
        transport=_numbered_transport(None, requests, detail_status=502),
    )
    repo = snap["sessions"][0]["repos"][0]
    assert repo["pulls"] == []
    assert snap["sessions"][0].get("freshness") is None


def test_numbered_pull_receives_stack_enrichment(tmp_path):
    """The by-number pull runs after the branch stack pass, so it needs its own:
    without it a numbered checkout never shows the stack map."""
    node = _gql_node(number=5058)
    node["headRefName"] = "fix/5054-indeterminate-resume-probe"
    requests = []
    snap = refresh.build_snapshot(
        _numbered_session(tmp_path, "pr-5058"),
        env=_Env(),
        transport=_numbered_transport(node, requests),
    )
    pull = snap["sessions"][0]["repos"][0]["pulls"][0]
    assert pull["stack"] == []
    assert any(request.url.path.endswith("/stacks") for request in requests)


def test_numbered_pull_is_reused_across_refreshes(tmp_path):
    """The by-number lookup is cached, so a background tick does not re-spend it."""
    node = _gql_node(number=5058)
    node["headRefName"] = "fix/5054-indeterminate-resume-probe"
    requests = []
    transport = _numbered_transport(node, requests)
    sessions = _numbered_session(tmp_path, "pr-5058")
    for _ in range(2):
        snap = refresh.build_snapshot(sessions, env=_Env(), transport=transport)
        assert [pull["number"] for pull in snap["sessions"][0]["repos"][0]["pulls"]] == [5058]
    assert len(_detail_requests(requests)) == 1


def test_low_remaining_budget_still_keeps_the_numbered_pull(tmp_path):
    """A low budget paces the next attempt; it must not discard the pull this
    attempt already fetched, which would cache an empty answer for a cold key."""
    node = _gql_node(number=5058)
    node["headRefName"] = "fix/5054-indeterminate-resume-probe"
    requests = []
    snap = refresh.build_snapshot(
        _numbered_session(tmp_path, "pr-5058"),
        env=_Env(),
        transport=_numbered_transport(node, requests, remaining=10),
    )
    assert [pull["number"] for pull in snap["sessions"][0]["repos"][0]["pulls"]] == [5058]
    assert snap["sessions"][0]["freshness"]["stale"] is False


def test_numbered_partial_with_a_null_head_repository_keeps_the_last_known_pull(tmp_path, monkeypatch):
    """An errored node can arrive without its head repository. Ownership is then
    unprovable, so that must not be cached as a confirmed miss."""
    node = _gql_node(number=5058)
    node["headRefName"] = "fix/5054-indeterminate-resume-probe"
    sessions = _numbered_session(tmp_path, "pr-5058")
    times = iter(["2026-06-29T14:00:00Z", "2026-06-29T14:05:00Z"])
    monkeypatch.setattr(refresh, "_utc_now_iso", lambda: next(times))
    requests = []
    refresh.build_snapshot(sessions, env=_Env(), transport=_numbered_transport(node, requests))

    snap = refresh.build_snapshot(
        sessions,
        env=_Env(),
        transport=_numbered_transport(
            node,
            requests,
            detail_body={
                "data": {"repository": {"pullRequest": {**node, "headRepository": None}}},
                "errors": [{"message": "headRepository failed"}],
            },
        ),
        force=True,
    )

    assert [pull["number"] for pull in snap["sessions"][0]["repos"][0]["pulls"]] == [5058]
    assert snap["sessions"][0]["freshness"] == {"refreshed_at": "2026-06-29T14:00:00Z", "stale": True}


def test_numbered_detail_paginates_review_threads(tmp_path):
    """The by-number path normalises a detail node too, so it needs the same
    review-thread tail the branch-keyed path loads first."""
    node = _gql_node(number=5058)
    node["headRefName"] = "fix/5054-indeterminate-resume-probe"
    node["reviewThreads"] = {
        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
        "nodes": [_thread("a.py", "first")],
    }
    requests = []
    snap = refresh.build_snapshot(
        _numbered_session(tmp_path, "pr-5058"),
        env=_Env(),
        transport=_numbered_transport(
            node,
            requests,
            threads_page={
                "node": {
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [_thread("b.py", "second")],
                    }
                }
            },
        ),
    )
    comments = snap["sessions"][0]["repos"][0]["pulls"][0]["comments"]
    assert comments["unresolved"] == 2
    assert [c["path"] for c in comments["items"]] == ["a.py", "b.py"]


def test_numbered_pull_does_not_erase_an_origin_error_with_nothing_to_show(tmp_path):
    """The branch-keyed lookup's error is this checkout's only signal. A numbered
    lookup that also fails must not replace it with a blank result."""
    requests = []
    snap = refresh.build_snapshot(
        _numbered_session(tmp_path, "pr-5058"),
        env=_Env(),
        transport=_numbered_transport(None, requests, rest_status=500, detail_status=502),
    )
    repo = snap["sessions"][0]["repos"][0]
    assert repo["pulls"] == []
    assert repo["error"] is not None


def test_numbered_pull_replaces_an_origin_error_when_it_resolves(tmp_path):
    """With a pull in hand there is real data to show, so the stale origin error
    does not hold the row back."""
    node = _gql_node(number=5058)
    node["headRefName"] = "fix/5054-indeterminate-resume-probe"
    requests = []
    snap = refresh.build_snapshot(
        _numbered_session(tmp_path, "pr-5058"),
        env=_Env(),
        transport=_numbered_transport(node, requests, rest_status=500),
    )
    repo = snap["sessions"][0]["repos"][0]
    assert repo["error"] is None
    assert [pull["number"] for pull in repo["pulls"]] == [5058]


_ETAG = 'W/"v1"'
_TOKEN_NUMBERS = {"default-tok": 1, "work-tok": 2, "home-tok": 3, "corp-tok": 4}
_WORK_ONLY = refresh.SnapshotSettings(owner_accounts=(("acme", "work"),))


class _AccountsEnv(TokenEnvironment):
    def __init__(self, defaults=None, accounts=None):
        self.defaults = {"github.com": "default-tok"} if defaults is None else defaults
        self.accounts = {} if accounts is None else accounts
        self.calls = []

    def env_var(self, key):
        return None

    def gh_available(self):
        return True

    def gh_auth_token(self, hostname="github.com", user=None):
        self.calls.append((hostname, user))
        token = self.defaults.get(hostname) if user is None else self.accounts.get(user)
        if token is None:
            return False, "", f"no oauth token found for {hostname}"
        return True, f"{token}\n", ""


def _identity_transport(requests, *, empty_owners=(), limit=None, limited=("work-tok",), rejected=()):

    def handler(request):  # noqa: PLR0911
        bearer = request.headers.get("Authorization", "").removeprefix("Bearer ")
        variables = json.loads(request.content)["variables"] if request.method == "POST" else {}
        number = variables.get("number") or _TOKEN_NUMBERS.get(bearer, 9)
        parts = request.url.path.split("/")
        if "repos" in parts:
            owner, repo = parts[parts.index("repos") + 1 : parts.index("repos") + 3]
        else:
            owner, repo = variables.get("owner", ""), variables.get("repo", "")
        is_stack = request.url.path.endswith("/stacks")
        kind = "stack" if is_stack else "graphql" if request.method == "POST" else "rest"
        requests.append(SimpleNamespace(host=request.url.host, owner=owner.lower(), kind=kind, bearer=bearer))
        if bearer in rejected:
            return httpx.Response(401)
        is_limited = bearer in limited and limit is not None
        if is_stack:
            return httpx.Response(429) if is_limited and limit == "stack" else httpx.Response(200, json=[])
        empty = owner.lower() in empty_owners
        node = _gql_node(number=number)
        node["url"] = f"https://{request.url.host}/{owner}/{repo}/pull/{number}"
        node["headRepository"] = {"name": repo, "owner": {"login": owner}}
        nodes = [] if empty else [node]
        if kind == "rest":
            if is_limited and limit == "rest":
                return httpx.Response(429)
            if request.headers.get("If-None-Match") == _ETAG:
                return httpx.Response(304)
            listed = [] if empty else [_pull(number, owner=owner, repo=repo)]
            return httpx.Response(200, headers={"ETag": _ETAG}, json=listed)
        if _graphql_kind(request) in {"discover", "detail"}:
            return _passthrough(request, nodes)
        if is_limited and limit == "graphql":
            return httpx.Response(200, json={"errors": [{"type": "RATE_LIMITED", "message": "slow down"}]})
        remaining = 10 if is_limited and limit == "budget" else 5000
        body = {
            "data": {
                "rateLimit": {"cost": 1, "remaining": remaining, "resetAt": "x"},
                "repository": _alias_repo(request, {"feature": nodes}),
            }
        }
        return httpx.Response(200, json=body)

    return httpx.MockTransport(handler)


def _accounts_sessions(tmp_path, *remotes):
    ws = tmp_path / "ws"
    for position, remote in enumerate(remotes):
        _make_repo(ws / f"r{position}", remote=remote)
    return [{"id": "s1", "project_path": str(ws)}]


def _rows_by_repo(snap):
    return {repo["repo"].lower(): repo for repo in snap["sessions"][0]["repos"]}


def _tokens_by_owner(requests):
    owners = {}
    for request in requests:
        owners.setdefault(request.owner, set()).add(request.bearer)
    return owners


def test_empty_owner_accounts_keeps_one_token_per_host(tmp_path):
    sessions = _accounts_sessions(tmp_path, "https://github.com/acme/r.git", "https://github.com/o/r.git")
    env = _AccountsEnv(accounts={"work": "work-tok"})
    requests = []
    snap = refresh.build_snapshot(
        sessions,
        env=env,
        transport=_identity_transport(requests),
        settings=refresh.SnapshotSettings(owner_accounts=()),
    )
    assert env.calls == [("github.com", None)]
    assert {request.bearer for request in requests} == {"default-tok"}
    rows = _rows_by_repo(snap)
    assert [rows[name]["account"] for name in ("acme/r", "o/r")] == [None, None]
    assert snap["auth"]["github.com"]["present"] is True


def test_gh_destination_uses_explicit_base_owner_and_isolates_remapped_accounts(tmp_path, monkeypatch):
    checkout = tmp_path / "repo"
    _make_repo(checkout, remote="https://github.com/origin/r.git")
    _git(checkout, "remote", "add", "upstream", "https://github.com/other/r.git")
    calls = []

    def lookup(_path, *, token=None, repository=None, head=None):
        calls.append((token, repository, head))
        return repository

    monkeypatch.setattr(refresh.gh_cache, "gh_pr_repository", lookup)
    path = str(checkout)
    env = _AccountsEnv(accounts={"work": "work-tok", "home": "home-tok"})
    accounts = (("origin", "work"), ("other", "home"))

    def resolve(mapping):
        return refresh._gh_destination(
            path, "feature", host="github.com", force=False, accounts=mapping, origin=("origin", "r"), env=env
        )

    # gh would implicitly prefer the upstream; without local proof, skip it.
    assert resolve(accounts) is None
    assert calls == []
    # A configured parent that is not a remote is still safe with an explicit target and selector.
    _git(checkout, "config", "remote.origin.gh-resolved", "other/parent")
    assert resolve(accounts) == ("other", "parent")
    assert resolve(accounts) == ("other", "parent")
    assert calls == [("home-tok", ("other", "parent"), ("origin", "feature"))]
    assert resolve((("origin", "work"), ("other", "work"))) == ("other", "parent")
    assert calls[-1] == ("work-tok", ("other", "parent"), ("origin", "feature"))
    assert resolve((("origin", "work"), ("other", "missing"))) is None
    assert len(calls) == 2  # never fall back to the default token


def test_failed_remapped_account_does_not_expose_another_accounts_cached_pulls(tmp_path):
    sessions = _accounts_sessions(tmp_path, "https://github.com/acme/r.git")
    transport = _identity_transport([])
    refresh.build_snapshot(
        sessions, env=_AccountsEnv(accounts={"work": "work-tok"}), transport=transport, settings=_WORK_ONLY
    )
    snap = refresh.build_snapshot(
        sessions,
        env=_AccountsEnv(),
        transport=transport,
        settings=refresh.SnapshotSettings(owner_accounts=(("acme", "home"),)),
        force=True,
    )
    row = _rows_by_repo(snap)["acme/r"]
    assert row["pulls"] == []
    assert row["error"]["kind"] == "account_token"
    assert row["account"] == "home"


def test_mapped_owners_share_one_identity_and_fetch_with_its_token(tmp_path):
    sessions = _accounts_sessions(
        tmp_path,
        "https://github.com/acme/r.git",
        "https://github.com/Acme-Labs/r.git",
        "https://github.com/o/r.git",
    )
    env = _AccountsEnv(accounts={"Work": "work-tok"})
    requests = []
    settings = refresh.SnapshotSettings(owner_accounts=(("Acme", "Work"), ("ACME-LABS", "work")))
    snap = refresh.build_snapshot(sessions, env=env, transport=_identity_transport(requests), settings=settings)
    assert _tokens_by_owner(requests) == {
        "acme": {"work-tok"},
        "acme-labs": {"work-tok"},
        "o": {"default-tok"},
    }
    assert {request.kind for request in requests if request.bearer == "work-tok"} == {"rest", "graphql", "stack"}
    assert len(env.calls) == 2
    assert env.calls.count(("github.com", "Work")) == 1
    rows = _rows_by_repo(snap)
    assert {name: row["account"] for name, row in rows.items()} == {
        "acme/r": "Work",
        "acme-labs/r": "Work",
        "o/r": None,
    }
    assert {name: row["pulls"][0]["number"] for name, row in rows.items()} == {
        "acme/r": 2,
        "acme-labs/r": 2,
        "o/r": 1,
    }


def test_failed_account_stale_duplicate_cannot_replace_fresh_pull_in_checkout():
    origin = ("github.com", "o", "r", "o", "feature")
    upstream = ("github.com", "acme", "r", "o", "feature")
    key = ("github.com", "o", "r", "feature")
    url = "https://github.com/acme/r/pull/7"
    result = refresh._checkout_results(
        {key: [origin, upstream]},
        {
            origin: {"pulls": [{"url": url, "title": "fresh"}], "_fresh": True, "_stale": False},
            upstream: {
                "pulls": [{"url": url, "title": "stale"}],
                "_fresh": False,
                "_stale": True,
                "error": {"kind": "account_token"},
            },
        },
    )[key]
    assert result["pulls"] == [{"url": url, "title": "fresh"}]
    assert result["_cached_urls"] == set()
    assert "error" not in result


def test_transient_mapped_token_failure_keeps_only_its_cached_pulls_and_error(tmp_path):
    sessions = _accounts_sessions(tmp_path, "https://github.com/acme/r.git", "https://github.com/o/r.git")
    requests = []
    transport = _identity_transport(requests)
    refresh.build_snapshot(
        sessions, env=_AccountsEnv(accounts={"work": "work-tok"}), transport=transport, settings=_WORK_ONLY
    )
    before = len(requests)
    snap = refresh.build_snapshot(sessions, env=_AccountsEnv(), transport=transport, settings=_WORK_ONLY, force=True)
    rows = _rows_by_repo(snap)
    assert [pull["number"] for pull in rows["acme/r"]["pulls"]] == [2]
    assert rows["acme/r"]["error"]["kind"] == "account_token"
    assert [pull["number"] for pull in rows["o/r"]["pulls"]] == [1]
    assert rows["o/r"]["error"] is None
    assert snap["sessions"][0]["freshness"]["stale"] is True
    assert not [request for request in requests[before:] if request.owner == "acme"]


def test_mapped_origin_without_a_token_never_falls_back_to_the_default_token(tmp_path):
    sessions = _accounts_sessions(tmp_path, "https://github.com/acme/r.git", "https://github.com/o/r.git")
    requests = []
    snap = refresh.build_snapshot(
        sessions, env=_AccountsEnv(), transport=_identity_transport(requests), settings=_WORK_ONLY
    )
    assert [request for request in requests if request.owner == "acme"] == []
    rows = _rows_by_repo(snap)
    assert rows["acme/r"]["account"] == "work"
    assert rows["acme/r"]["pulls"] == []
    assert rows["acme/r"]["error"]["kind"] == "account_token"
    assert "work" in rows["acme/r"]["error"]["hint"]
    assert "gh auth login" in rows["acme/r"]["error"]["hint"]
    assert rows["o/r"]["error"] is None
    assert [pull["number"] for pull in rows["o/r"]["pulls"]] == [1]


def test_mapped_upstream_without_a_token_still_surfaces_on_the_row(tmp_path, monkeypatch):
    sessions = _accounts_sessions(tmp_path, "https://github.com/o/r.git")
    _git(tmp_path / "ws" / "r0", "remote", "add", "upstream", "https://github.com/acme/r.git")
    monkeypatch.setattr(refresh, "_remote_repos", _configured_remotes)
    requests = []
    snap = refresh.build_snapshot(
        sessions,
        env=_AccountsEnv(),
        transport=_identity_transport(requests, empty_owners=("o",)),
        settings=_WORK_ONLY,
    )
    assert [request for request in requests if request.owner == "acme"] == []
    assert {request.bearer for request in requests} == {"default-tok"}
    row = _rows_by_repo(snap)["o/r"]
    assert row["account"] is None
    assert row["pulls"] == []
    assert row["error"]["kind"] == "account_token"
    assert "work" in row["error"]["hint"]


@pytest.mark.parametrize(("has_unmapped_repo", "default_present"), [(True, False), (False, True)])
def test_no_token_note_follows_the_default_identity_only(tmp_path, has_unmapped_repo, default_present):
    remotes = ["https://github.com/acme/r.git"] + (["https://github.com/o/r.git"] if has_unmapped_repo else [])
    sessions = _accounts_sessions(tmp_path, *remotes)
    env = _AccountsEnv(defaults={}, accounts={"work": "work-tok"})
    snap = refresh.build_snapshot(sessions, env=env, transport=_identity_transport([]), settings=_WORK_ONLY)
    assert snap["auth"]["github.com"]["present"] is default_present
    rows = _rows_by_repo(snap)
    assert rows["acme/r"]["account"] == "work"
    assert [pull["number"] for pull in rows["acme/r"]["pulls"]] == [2]
    if has_unmapped_repo:
        assert rows["o/r"]["account"] is None


@pytest.mark.parametrize("limit", ["rest", "graphql", "budget", "stack"])
def test_one_identitys_rate_limit_does_not_stop_another_on_the_same_host(tmp_path, limit):
    sessions = _accounts_sessions(tmp_path, "https://github.com/acme/r.git", "https://github.com/o/r.git")
    env = _AccountsEnv(accounts={"work": "work-tok"})
    requests = []
    transport = _identity_transport(requests, limit=limit)
    refresh.build_snapshot(sessions, env=env, transport=transport, settings=_WORK_ONLY)
    assert _tokens_by_owner(requests)["acme"] == {"work-tok"}
    before = len(requests)
    snap = refresh.build_snapshot(sessions, env=env, transport=transport, settings=_WORK_ONLY, force=True)
    limited_kind = "graphql" if limit == "budget" else limit
    again = [r for r in requests[before:] if r.bearer == "default-tok" and r.kind == limited_kind]
    assert again
    row = _rows_by_repo(snap)["o/r"]
    assert row["error"] is None
    assert [pull["number"] for pull in row["pulls"]] == [1]


@pytest.mark.parametrize("limit", ["rest", "graphql", "budget", "stack"])
def test_equal_default_and_mapped_credentials_share_rate_gate_not_caches(tmp_path, limit):
    sessions = _accounts_sessions(tmp_path, "https://github.com/acme/r.git", "https://github.com/o/r.git")
    env = _AccountsEnv(accounts={"work": "default-tok"})
    requests = []
    transport = _identity_transport(requests, limit=limit, limited=("default-tok",))
    refresh.build_snapshot(sessions, env=env, transport=transport, settings=_WORK_ONLY)
    kind = "graphql" if limit == "budget" else limit
    assert {request.owner for request in requests if request.kind == kind} == {"o"}
    # The next refresh retains both scope gates, rather than retrying under a different label.
    before = len(requests)
    refresh.build_snapshot(sessions, env=env, transport=transport, settings=_WORK_ONLY, force=True)
    assert not [request for request in requests[before:] if request.kind == kind]


def test_newly_equal_credentials_do_not_share_an_old_rate_gate(tmp_path):
    sessions = _accounts_sessions(tmp_path, "https://github.com/acme/r.git", "https://github.com/o/r.git")
    requests = []
    transport = _identity_transport(requests, limit="rest", limited=("default-tok",))
    refresh.build_snapshot(
        sessions, env=_AccountsEnv(accounts={"work": "work-tok"}), transport=transport, settings=_WORK_ONLY
    )
    assert refresh._backoff["github.com"]["rest"]["until"] > time.monotonic()
    assert refresh._backoff["github.com#work"]["rest"]["until"] == 0
    before = len(requests)
    # Default switches to the mapped account's healthy token: its old scope
    # remains backed off, but must not contaminate the now-equal mapped scope.
    snap = refresh.build_snapshot(
        sessions,
        env=_AccountsEnv(defaults={"github.com": "work-tok"}, accounts={"work": "work-tok"}),
        transport=transport,
        settings=_WORK_ONLY,
        force=True,
    )
    assert any(request.owner == "acme" and request.kind == "rest" for request in requests[before:])
    assert _rows_by_repo(snap)["acme/r"]["error"] is None
    assert refresh._backoff["github.com#work"]["rest"]["until"] == 0


def test_stack_handover_keeps_stale_direct_pull_and_session_stamp():
    held = {"pulls": [{"url": "u", "title": "cached"}], "error": None}
    pointer = {"pulls": [{"url": "u", "stack_only": True, "stack": ["s"]}], "error": None}
    # Both checkout origins answered fresh; only the direct upstream record is cached.
    rows = [_row(held, stale_ids={id(held["pulls"][0])}), _row(pointer)]
    fingerprint = (("checkout", ("github.com", "o", "r", "feature")),)
    results = [{"_fresh": True, "_stale": False}]
    assert refresh._session_freshness("s", fingerprint, results, "t1") == {"refreshed_at": "t1", "stale": False}
    refresh._dedupe_session_pulls(rows)
    assert pointer["pulls"] == []
    assert held["pulls"][0]["stack"] == ["s"]
    displayed_stale = any(row.served_stale(pull) for row in rows for pull in row.entry["pulls"])
    assert displayed_stale
    assert refresh._session_freshness("s", fingerprint, results, "t2", displayed_stale=displayed_stale) == {
        "refreshed_at": "t1",
        "stale": True,
    }


def test_mixed_fresh_origin_and_distinct_cached_upstream_does_not_advance_session_stamp(tmp_path, monkeypatch):
    sessions = _accounts_sessions(tmp_path, "https://github.com/o/r.git")
    _git(tmp_path / "ws" / "r0", "remote", "add", "upstream", "https://github.com/acme/r.git")
    monkeypatch.setattr(refresh, "_remote_repos", _configured_remotes)
    stale = False

    def fetch_all(destinations, *_args, **_kwargs):
        key = next(iter(destinations))
        origin, upstream = ("github.com", "o", "r", "o", "feature"), ("github.com", "acme", "r", "o", "feature")
        pulled = {
            origin: {
                "pulls": [{"number": 1, "url": "https://github.com/o/r/pull/1", "state": "open"}],
                "_fresh": True,
                "_stale": False,
            },
            upstream: {
                "pulls": [{"number": 2, "url": "https://github.com/acme/r/pull/2", "state": "open"}],
                "_fresh": not stale,
                "_stale": stale,
            },
        }
        if stale:
            pulled[upstream]["error"] = {"kind": "account_token"}
        return refresh._checkout_results({key: [origin, upstream]}, pulled), {}, {"github.com": True}

    monkeypatch.setattr(refresh, "_fetch_all", fetch_all)
    monkeypatch.setattr(refresh, "_utc_now_iso", lambda: "2026-10-01T10:00:00Z")
    first = refresh.build_snapshot(sessions, env=_AccountsEnv(), settings=_WORK_ONLY)
    assert first["sessions"][0]["freshness"]["stale"] is False
    stale = True
    monkeypatch.setattr(refresh, "_utc_now_iso", lambda: "2026-10-01T11:00:00Z")
    second = refresh.build_snapshot(sessions, env=_AccountsEnv(), settings=_WORK_ONLY, force=True)
    assert {p["number"] for p in second["sessions"][0]["repos"][0]["pulls"]} == {1, 2}
    assert second["sessions"][0]["freshness"] == {"refreshed_at": "2026-10-01T10:00:00Z", "stale": True}


def test_rate_limit_notice_names_the_account_not_the_internal_key(tmp_path):
    sessions = _accounts_sessions(tmp_path, "https://github.com/acme/r.git", "https://github.com/o/r.git")
    snap = refresh.build_snapshot(
        sessions,
        env=_AccountsEnv(accounts={"work": "work-tok"}),
        transport=_identity_transport([], limit="rest"),
        settings=_WORK_ONLY,
        force=True,
    )
    assert snap["rate_limit_notice"]["host"] == "github.com (work)"
    hint = _rows_by_repo(snap)["acme/r"]["error"]["hint"]
    assert "github.com (work)" in hint
    pane = next(p for p in uistate.snapshot_ui_state_params(snap) if p["slot"] == "pane")
    text = json.dumps(pane["payload"]["blocks"])
    assert "github.com (work)" in text
    assert "github.com#" not in text + hint


def test_default_identity_token_is_present_when_a_mapped_account_is_signed_out(tmp_path):
    sessions = _accounts_sessions(tmp_path, "https://github.com/acme/r.git", "https://github.com/o/r.git")
    snap = refresh.build_snapshot(sessions, env=_AccountsEnv(), transport=_identity_transport([]), settings=_WORK_ONLY)
    assert snap["auth"]["github.com"]["present"] is True
    assert _rows_by_repo(snap)["acme/r"]["error"]["kind"] == "account_token"


def test_every_rate_limited_identity_is_named_by_its_account(tmp_path):
    sessions = _accounts_sessions(tmp_path, "https://github.com/acme/r.git", "https://github.com/o/r.git")
    snap = refresh.build_snapshot(
        sessions,
        env=_AccountsEnv(accounts={"work": "work-tok"}),
        transport=_identity_transport([], limit="rest", limited=("default-tok", "work-tok")),
        settings=_WORK_ONLY,
    )
    assert snap["rate_limit"]["hosts"] == ["github.com", "github.com (work)"]


def test_a_rejected_mapped_token_names_the_account_not_the_internal_key(tmp_path):
    sessions = _accounts_sessions(tmp_path, "https://github.com/acme/r.git", "https://github.com/o/r.git")
    snap = refresh.build_snapshot(
        sessions,
        env=_AccountsEnv(accounts={"work": "work-tok"}),
        transport=_identity_transport([], rejected=("work-tok",)),
        settings=_WORK_ONLY,
    )
    rows = _rows_by_repo(snap)
    assert rows["acme/r"]["error"]["kind"] == "unauthorized"
    assert "github.com (work)" in rows["acme/r"]["error"]["hint"]
    assert "github.com#" not in rows["acme/r"]["error"]["hint"]
    assert rows["o/r"]["error"] is None


def test_owners_mapped_to_one_login_build_one_client_for_it(tmp_path, monkeypatch):
    built = []

    class _SpyClient(GitHubClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            built.append(self.host.name)

    monkeypatch.setattr(handlers, "GitHubClient", _SpyClient)
    sessions = _accounts_sessions(
        tmp_path, "https://github.com/acme/r.git", "https://github.com/acme-labs/r.git", "https://github.com/o/r.git"
    )
    refresh.build_snapshot(
        sessions,
        env=_AccountsEnv(accounts={"work": "work-tok"}),
        transport=_identity_transport([]),
        settings=refresh.SnapshotSettings(owner_accounts=(("acme", "work"), ("acme-labs", "work"))),
    )
    assert sorted(built) == ["github.com", "github.com#work"]


def test_remapping_an_owner_discards_results_fetched_under_the_previous_identity(tmp_path):
    sessions = _accounts_sessions(tmp_path, "https://github.com/acme/r.git")
    env = _AccountsEnv(accounts={"work": "work-tok", "home": "home-tok"})
    requests = []
    transport = _identity_transport(requests)
    for owner_accounts, bearer, number in [
        ((("acme", "work"),), "work-tok", 2),
        ((("acme", "home"),), "home-tok", 3),
        ((), "default-tok", 1),
    ]:
        before = len(requests)
        snap = refresh.build_snapshot(
            sessions,
            env=env,
            transport=transport,
            settings=refresh.SnapshotSettings(owner_accounts=owner_accounts),
        )
        assert {request.bearer for request in requests[before:]} == {bearer}
        assert [pull["number"] for pull in _rows_by_repo(snap)["acme/r"]["pulls"]] == [number]


def test_rows_do_not_apply_to_an_enterprise_host(tmp_path):
    sessions = _accounts_sessions(tmp_path, "https://github.com/acme/r.git", "https://a.corp/acme/r.git")
    env = _AccountsEnv(defaults={"github.com": "default-tok", "a.corp": "corp-tok"}, accounts={"work": "work-tok"})
    requests = []
    trusted = {"github.com": GitHubHost.dotcom(), "a.corp": GitHubHost.enterprise("a.corp")}
    snap = refresh.build_snapshot(
        sessions, env=env, transport=_identity_transport(requests), settings=_WORK_ONLY, trusted=trusted
    )
    assert {r.host: r.bearer for r in requests} == {"api.github.com": "work-tok", "a.corp": "corp-tok"}
    assert ("a.corp", "work") not in env.calls
    by_host = {repo["host"]: repo for repo in snap["sessions"][0]["repos"]}
    assert by_host["github.com"]["account"] == "work"
    assert by_host["a.corp"]["account"] is None
    assert [pull["number"] for pull in by_host["a.corp"]["pulls"]] == [4]


def _numbered_accounts_session(tmp_path, via):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_repo(ws / "r", remote="https://github.com/acme/r.git", branch="pr-7" if via == "checkout" else "feature")
    link = {"provider_id": "agent-of-empires.github", "id": "abc", "source_url": "https://github.com/acme/r/pull/7"}
    return [{"id": "s1", "project_path": str(ws), **({"suggestion": link} if via == "link" else {})}]


@pytest.mark.parametrize("via", ["checkout", "link"])
def test_numbered_lookups_of_a_mapped_owner_use_its_token(tmp_path, via):
    requests = []
    snap = refresh.build_snapshot(
        _numbered_accounts_session(tmp_path, via),
        env=_AccountsEnv(accounts={"work": "work-tok"}),
        transport=_identity_transport(requests),
        settings=_WORK_ONLY,
    )
    assert {r.bearer for r in requests} == {"work-tok"}
    assert 7 in [pull["number"] for pull in snap["sessions"][0]["repos"][0]["pulls"]]


@pytest.mark.parametrize(
    ("via", "numbers", "error_kind"), [("checkout", [7], "account_token"), ("link", [2, 7], "account_token")]
)
def test_numbered_lookups_of_a_signed_out_mapped_owner_make_no_request(tmp_path, via, numbers, error_kind):
    sessions = _numbered_accounts_session(tmp_path, via)
    requests = []
    transport = _identity_transport(requests)
    refresh.build_snapshot(
        sessions, env=_AccountsEnv(accounts={"work": "work-tok"}), transport=transport, settings=_WORK_ONLY
    )
    before = len(requests)
    snap = refresh.build_snapshot(sessions, env=_AccountsEnv(), transport=transport, settings=_WORK_ONLY, force=True)
    assert requests[before:] == []
    session = snap["sessions"][0]
    assert session["freshness"]["stale"] is True
    repo = session["repos"][0]
    assert [pull["number"] for pull in repo["pulls"]] == numbers
    assert (repo["error"] or {}).get("kind") == error_kind


def test_a_detached_link_of_a_signed_out_mapped_owner_with_nothing_cached_says_why(tmp_path):
    sessions = _numbered_accounts_session(tmp_path, "link")
    _git(tmp_path / "ws" / "r", "checkout", "-q", "--detach")
    snap = refresh.build_snapshot(sessions, env=_AccountsEnv(), transport=_identity_transport([]), settings=_WORK_ONLY)
    repo = snap["sessions"][0]["repos"][0]
    assert repo["pulls"] == []
    assert (repo["error"] or {}).get("kind") == "account_token"


def test_a_signed_out_mapped_link_leaves_a_row_that_found_its_own_pull_alone(tmp_path, monkeypatch):
    sessions = _accounts_sessions(tmp_path, "https://github.com/o/r.git")
    _git(tmp_path / "ws" / "r0", "remote", "add", "upstream", "https://github.com/acme/r.git")
    monkeypatch.setattr(refresh, "_remote_repos", _configured_remotes)
    link = {"provider_id": "agent-of-empires.github", "id": "abc", "source_url": "https://github.com/acme/r/pull/7"}
    sessions[0]["suggestion"] = link
    snap = refresh.build_snapshot(sessions, env=_AccountsEnv(), transport=_identity_transport([]), settings=_WORK_ONLY)
    row = _rows_by_repo(snap)["o/r"]
    assert row["pulls"]
    assert row["error"] is None


def test_stale_duplicate_never_overwrites_a_fresh_pull():
    origin = ("github.com", "o", "r", "main")
    upstream = ("github.com", "up", "r", "main")
    fresh = {"url": "a", "title": "current"}
    cached = {"url": "a", "title": "cached"}
    for candidates in ([origin, upstream], [upstream, origin]):
        result = refresh._checkout_results(
            {origin: candidates},
            {origin: {"pulls": [fresh], "_stale": False}, upstream: {"pulls": [cached], "_stale": True}},
        )[origin]
        assert result["pulls"] == [fresh]
        assert result["_cached_urls"] == set()


def test_stack_handover_preserves_the_winning_records_staleness():
    held = {"pulls": [{"url": "u", "title": "cached"}], "error": None}
    pointer = {"pulls": [{"url": "u", "stack_only": True, "stack": ["s"]}], "error": None}
    rows = [_row(held, stale=True, stale_ids={id(held["pulls"][0])}), _row(pointer)]
    refresh._dedupe_session_pulls(rows)
    refresh._record_fresh_pull_urls(rows)
    assert pointer["pulls"] == []
    assert held["pulls"][0]["stack"] == ["s"]
    assert rows[0].served_stale(held["pulls"][0])
    assert held["fresh_pull_urls"] == []
