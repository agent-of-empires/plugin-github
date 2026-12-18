"""PR identity across real Git checkouts, direct handlers, and web snapshots."""

import json
import subprocess
from collections import Counter

import httpx
import pytest

from aoe_github_plugin import errors
from aoe_github_plugin import lookup
from aoe_github_plugin import refresh
from aoe_github_plugin import uistate
from aoe_github_plugin import handlers
from aoe_github_plugin.auth import TokenEnvironment
from aoe_github_plugin.hosts import GitHubHost


class _Env(TokenEnvironment):
    def __init__(self, token=False):
        self.token = token

    def env_var(self, key):
        return "test-token" if self.token and key == "GITHUB_TOKEN" else None

    def gh_available(self):
        return False


def _git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def _checkout(path, origin, upstream=None):
    path.mkdir()
    _git(path, "init", "-q", "-b", "feature")
    _git(
        path,
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "user.name=Test",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "fixture",
    )
    _git(path, "remote", "add", "origin", f"https://github.com/{origin}.git")
    if upstream:
        _git(path, "remote", "add", "upstream", f"git@github.com:{upstream}.git")
    return path


def _node(destination, head_repo, number, branch="feature"):
    owner, name = head_repo.split("/")
    return {
        "id": f"PR_{destination}_{number}",
        "number": number,
        "title": f"Change {number}",
        "url": f"https://github.com/{destination}/pull/{number}",
        "state": "OPEN",
        "isDraft": False,
        "merged": False,
        "headRefName": branch,
        "headRepository": {"name": name, "owner": {"login": owner}},
        # The real documents always select pageInfo, so a fixture with no threads
        # means a final page rather than a missing one.
        "reviewThreads": {"nodes": [], "totalCount": 0, "pageInfo": {"hasNextPage": False, "endCursor": None}},
    }


# Mirrors ``first: 3`` in the aliased full/digest documents: those pages carry
# nested connections, so the query stays one small page per branch.
RICH_PAGE_SIZE = 3


def _rest(node):
    return {
        "number": node["number"],
        "html_url": node["url"],
        "title": node["title"],
        "state": "open",
        "draft": node["isDraft"],
        "head": lookup.graphql_head(node),
    }


class _API:
    def __init__(self, nodes, *, capped=False):
        self.nodes = nodes
        self.requests = []
        self.capped = capped

    def _discover(self, variables):
        """Answer the identity-only discovery query the way GitHub would: real
        pages of ``DISCOVER_PAGE_SIZE`` nodes with a truthful ``hasNextPage``.
        ``capped`` makes the server keep reporting more past the page bound, so
        discovery cannot prove completeness."""
        branch = variables["branch"]
        matching = [
            n for n in self.nodes.get(f"{variables['owner']}/{variables['repo']}", []) if n["headRefName"] == branch
        ]
        identity = [{k: n.get(k) for k in ("number", "state", "headRefName", "headRepository")} for n in matching]
        offset = int(variables.get("cursor") or 0)
        size = lookup.DISCOVER_PAGE_SIZE
        page = identity[offset : offset + size]
        has_next = offset + size < len(identity) or (self.capped and offset + size >= len(identity) > 0)
        return {"nodes": page, "pageInfo": {"hasNextPage": has_next, "endCursor": str(offset + size)}}

    def __call__(self, request):
        self.requests.append(request)
        parts = request.url.path.strip("/").split("/")
        if request.url.path == "/graphql":
            variables = json.loads(request.content)["variables"]
            if "number" in variables:
                destination = f"{variables['owner']}/{variables['repo']}"
                by_number = {
                    n["number"]: _node(
                        destination,
                        f"{n['headRepository']['owner']['login']}/{n['headRepository']['name']}",
                        n["number"],
                        n["headRefName"],
                    )
                    for n in self.nodes.get(destination, [])
                }
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "rateLimit": {"remaining": 5000},
                            "repository": {"pullRequest": by_number.get(variables["number"])},
                        }
                    },
                )
            if "cursor" in variables and "b0" not in variables:
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "rateLimit": {"remaining": 5000},
                            "repository": {"pullRequests": self._discover(variables)},
                        }
                    },
                )
            destination = f"{variables['owner']}/{variables['repo']}"
            aliases = {}
            for alias, branch in variables.items():
                if not alias.startswith("b"):
                    continue
                nodes = [n for n in self.nodes.get(destination, []) if n["headRefName"] == branch]
                # The rich/digest documents request ``first: 3``, so the server
                # really does truncate: a crowded branch reports hasNextPage.
                aliases[alias] = {
                    "nodes": nodes[:RICH_PAGE_SIZE],
                    "pageInfo": {"hasNextPage": len(nodes) > RICH_PAGE_SIZE, "endCursor": str(RICH_PAGE_SIZE)},
                }
            return httpx.Response(200, json={"data": {"rateLimit": {"remaining": 5000}, "repository": aliases}})
        destination = "/".join(parts[1:3])
        assert len(parts) > 3, f"unexpected metadata request: {request.url}"
        if parts[-1] == "stacks":
            return httpx.Response(404)
        assert parts[-1] == "pulls"
        if request.headers.get("If-None-Match") == '"stable"':
            return httpx.Response(304)
        # Deliberately include foreign heads: consumers must verify actual identity,
        # even when the server ignores the head filter or returns ambiguous data.
        pulls = [_rest(n) for n in self.nodes.get(destination, [])]
        # GitHub pages the head-filtered list 100 at a time, so the fixture must
        # too: a probe that pages past a full page needs a real second page.
        page = int(request.url.params.get("page", "1"))
        start = (page - 1) * 100
        return httpx.Response(200, headers={"ETag": '"stable"'}, json=pulls[start : start + 100])


@pytest.fixture(autouse=True)
def _caches():
    def reset():
        refresh._etag_cache.clear()
        refresh._graphql_cache.clear()
        refresh._session_refresh_cache.clear()
        refresh._retry_cooldown.clear()
        refresh._stack_cache.clear()
        refresh._stack_unsupported.clear()
        refresh._stack_backoff.clear()
        refresh._graphql_budget.clear()
        refresh._backoff.clear()
        for kind in ("rest", "graphql"):
            refresh._backoff["github.com"][kind].update({"until": 0.0, "reset_known": False})
        refresh._backoff["github.com"]["notified"] = False

    reset()
    yield
    reset()


def _snapshot(paths, api, token=False):
    sessions = [{"id": str(path), "project_path": str(path)} for path in paths]
    return refresh.build_snapshot(sessions, env=_Env(token), transport=httpx.MockTransport(api))


@pytest.mark.parametrize("token", [False, True])
def test_fork_upstream_status_open_and_web(tmp_path, token):
    path = _checkout(tmp_path / "fork", "alice/r", "upstream/r")
    nodes = [_node("upstream/r", f"stranger{i}/r", i) for i in range(1, 4)]
    nodes += [
        _node("upstream/r", "alice/another-repo", 6),
        _node("upstream/r", "alice/r", 8),
        _node("upstream/r", "upstream/r", 9),
        _node("upstream/r", "alice/r", 10, branch="different"),
    ]
    api = _API({"upstream/r": nodes})
    transport = httpx.MockTransport(api)
    status = handlers.github_status(str(path), env=_Env(token), transport=transport)
    assert status["repo"] == "alice/r"
    assert status["branch"] == "feature"
    assert status["error"] is None
    assert {p["number"] for p in status["pulls"]} == {8}
    assert handlers.github_open(str(path), env=_Env(token), transport=transport) == {
        "url": "https://github.com/upstream/r/pull/8",
        "kind": "pull",
    }
    snapshot = _snapshot([path], api, token)
    repo = snapshot["sessions"][0]["repos"][0]
    assert repo["repo"] == "alice/r"
    assert {p["number"]: p["head"]["repo"]["owner"]["login"] for p in repo["pulls"]} == {8: "alice"}
    # Upstream-owned #9 and any third-party same-name branch are rejected: the
    # permitted head is always the checkout's own origin repository.
    assert 9 not in {p["number"] for p in repo["pulls"]}
    assert all(p["url"].startswith("https://github.com/upstream/r/pull/") for p in repo["pulls"])
    if token:
        assert any(r.url.path == "/graphql" for r in api.requests)
        assert {r.url.path for r in api.requests if r.url.path.endswith("/stacks")} == {"/repos/upstream/r/stacks"}


@pytest.mark.parametrize("token", [False, True])
def test_same_repo_still_matches_exact_head(tmp_path, token):
    path = _checkout(tmp_path / "repo", "team/r")
    api = _API({"team/r": [_node("team/r", "unrelated/r", 1), _node("team/r", "team/r", 2)]})
    repo = _snapshot([path], api, token)["sessions"][0]["repos"][0]
    assert [p["number"] for p in repo["pulls"]] == [2]
    assert repo["error"] is None
    transport = httpx.MockTransport(api)
    assert [p["number"] for p in handlers.github_status(str(path), env=_Env(), transport=transport)["pulls"]] == [2]
    assert handlers.github_open(str(path), env=_Env(), transport=transport)["url"] == "https://github.com/team/r/pull/2"


@pytest.mark.parametrize("token", [False, True])
def test_two_forks_and_multiple_repos_do_not_share_foreign_heads(tmp_path, token):
    alice = _checkout(tmp_path / "alice", "alice/r", "upstream/r")
    bob = _checkout(tmp_path / "bob", "bob/r", "upstream/r")
    other = _checkout(tmp_path / "other", "team/other")
    api = _API(
        {
            "upstream/r": [_node("upstream/r", "alice/r", 41), _node("upstream/r", "bob/r", 42)],
            "alice/r": [_node("alice/r", "alice/r", 43)],
            "team/other": [_node("team/other", "team/other", 41)],
        },
    )
    snapshot = _snapshot([alice, bob, other, alice], api, token)
    pulls = [[p["url"] for p in session["repos"][0]["pulls"]] for session in snapshot["sessions"]]
    assert [set(urls) for urls in pulls] == [
        {"https://github.com/alice/r/pull/43", "https://github.com/upstream/r/pull/41"},
        {"https://github.com/upstream/r/pull/42"},
        {"https://github.com/team/other/pull/41"},
        {"https://github.com/alice/r/pull/43", "https://github.com/upstream/r/pull/41"},
    ]
    polls = Counter((r.url.path, r.url.params.get("head")) for r in api.requests if r.url.path.endswith("/pulls"))
    assert polls[("/repos/upstream/r/pulls", "alice:feature")] == 1
    assert polls[("/repos/upstream/r/pulls", "bob:feature")] == 1
    # A subsequent conditional poll must retain the owner-separated cached results.
    again = _snapshot([alice, bob, other], api, token)
    assert [{p["url"] for p in s["repos"][0]["pulls"]} for s in again["sessions"]] == [set(p) for p in pulls[:3]]


def test_two_worktrees_of_one_origin_keep_their_own_remotes(tmp_path):
    # Same origin, different declared destinations. The snapshot shares one
    # query per origin/branch, so both sessions see the union; the per-checkout
    # answer - the one the handlers use - must not leak upstream into the plain
    # clone.
    plain = _checkout(tmp_path / "plain", "alice/r")
    forked = _checkout(tmp_path / "forked", "alice/r", "upstream/r")

    def api_for(destination):
        return _API(
            {
                "alice/r": [_node("alice/r", "alice/r", 1)],
                destination: [_node(destination, "alice/r", 2)],
            }
        )

    plain_api, fork_api = api_for("upstream/r"), api_for("upstream/r")
    plain_pulls = handlers.github_status(str(plain), env=_Env(), transport=httpx.MockTransport(plain_api))["pulls"]
    fork_pulls = handlers.github_status(str(forked), env=_Env(), transport=httpx.MockTransport(fork_api))["pulls"]
    assert [p["number"] for p in plain_pulls] == [1]
    assert [p["number"] for p in fork_pulls] == [1, 2]
    assert not any("upstream" in r.url.path for r in plain_api.requests)
    shared = _snapshot([plain, forked], api_for("upstream/r"))
    assert [[p["number"] for p in session["repos"][0]["pulls"]] for session in shared["sessions"]] == [[1, 2], [1, 2]]


def test_unconfigured_parent_is_never_searched(tmp_path):
    # A fork of a fork only sees what it declares (#129): the middle remote
    # must be configured, so no lineage probing is attempted.
    path = _checkout(tmp_path / "fork", "alice/r")
    api = _API({"alice/r": [_node("alice/r", "alice/r", 1)], "upstream/r": [_node("upstream/r", "alice/r", 2)]})
    pulls = handlers.github_status(str(path), env=_Env(), transport=httpx.MockTransport(api))["pulls"]
    assert [p["number"] for p in pulls] == [1]
    assert not any("upstream" in r.url.path for r in api.requests)


def test_digest_ignores_foreign_head_changes_but_observes_own(tmp_path):
    path = _checkout(tmp_path / "fork", "alice/r", "upstream/r")
    nodes = [_node("upstream/r", "bob/r", 1), _node("upstream/r", "alice/r", 2)]
    api = _API({"upstream/r": nodes})
    _snapshot([path], api, token=True)
    nodes[0]["updatedAt"] = "2026-10-26T10:00:00Z"
    for entry in refresh._graphql_cache.values():
        entry["validated_at"] -= refresh.GRAPHQL_DIGEST_STALE + 1
    before = len(api.requests)
    second = _snapshot([path], api, token=True)
    assert [p["number"] for p in second["sessions"][0]["repos"][0]["pulls"]] == [2]
    assert all(
        "fragment PRConnection" not in json.loads(r.content)["query"]
        for r in api.requests[before:]
        if r.url.path == "/graphql"
    )
    nodes[1]["isDraft"] = True
    for entry in refresh._graphql_cache.values():
        entry["validated_at"] -= refresh.GRAPHQL_DIGEST_STALE + 1
    third = _snapshot([path], api, token=True)
    assert third["sessions"][0]["repos"][0]["pulls"][0]["draft"] is True


def test_web_selection_preserves_equal_numbers_in_fork_and_upstream(tmp_path):
    path = _checkout(tmp_path / "fork", "alice/r", "upstream/r")
    api = _API(
        {
            "alice/r": [_node("alice/r", "alice/r", 7)],
            "upstream/r": [_node("upstream/r", "alice/r", 7)],
        }
    )
    snapshot = _snapshot([path], api)
    session_id = str(path)
    params = uistate.snapshot_ui_state_params(snapshot, selected={session_id: "github.com/upstream/r#7"})
    pane = next(p for p in params if p["slot"] == "pane")
    rows = [
        row
        for section in pane["payload"]["blocks"]
        for row in section.get("children", [])
        if row.get("method") == "github.select_pr"
    ]
    assert {row["params"]["pr"]: row["selected"] for row in rows} == {
        "github.com/alice/r#7": False,
        "github.com/upstream/r#7": True,
    }
    assert {row["href"] for row in rows} == {
        "https://github.com/alice/r/pull/7",
        "https://github.com/upstream/r/pull/7",
    }


def test_unavailable_upstream_does_not_hide_existing_origin_pull(tmp_path):
    path = _checkout(tmp_path / "fork", "alice/r", "upstream/r")
    api = _API({"alice/r": [_node("alice/r", "alice/r", 1)]})

    def handler(request):
        if request.url.path.startswith("/repos/upstream/"):
            return httpx.Response(503)
        return api(request)

    transport = httpx.MockTransport(handler)
    status = handlers.github_status(str(path), env=_Env(), transport=transport)
    assert [p["number"] for p in status["pulls"]] == [1]
    assert status["error"] is None
    assert handlers.github_open(str(path), env=_Env(), transport=transport) == {
        "url": "https://github.com/alice/r/pull/1",
        "kind": "pull",
    }
    snapshot = refresh.build_snapshot([{"id": "s", "project_path": str(path)}], env=_Env(), transport=transport)
    repo = snapshot["sessions"][0]["repos"][0]
    assert [p["number"] for p in repo["pulls"]] == [1]


def test_busy_branch_owned_pr_off_page_is_fetched_without_discovery(tmp_path):
    # A popular branch (e.g. same-repo main) with more foreign same-name PRs
    # than one page can hold. The owner-scoped REST probe names the owned PR the
    # page omitted, so it is fetched by number: no discovery, no cooldown, and
    # the rich page is cached instead of discarded.
    path = _checkout(tmp_path / "repo", "team/r")
    team_pull = _node("team/r", "team/r", 2)
    foreign = [_node("team/r", f"stranger{i}/r", i + 10) for i in range(105)]
    api = _API({"team/r": [*foreign, team_pull]})
    graphql_queries = []
    served_pages = []
    discovery_queries = []

    def handler(request):
        if request.url.path == "/graphql":
            variables = json.loads(request.content)["variables"]
            if "b0" not in variables:
                discovery_queries.append(variables)
                return api(request)
            graphql_queries.append(variables)
            destination = f"{variables['owner']}/{variables['repo']}"
            matching = [n for n in api.nodes.get(destination, []) if n["headRefName"] == variables["b0"]]
            # Real single-page semantics: cap the page and let the server flag
            # truncation only because the branch has more than first:100 nodes.
            page = matching[:100]
            served_pages.append(page)
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"remaining": 5000, "resetAt": "x"},
                        "repository": {
                            "b0": {
                                "nodes": page,
                                "pageInfo": {"hasNextPage": len(matching) > len(page)},
                            }
                        },
                    }
                },
            )
        return api(request)

    snapshot = refresh.build_snapshot(
        [{"id": "s", "project_path": str(path)}], env=_Env(token=True), transport=httpx.MockTransport(handler)
    )
    repo = snapshot["sessions"][0]["repos"][0]
    # The fixture must genuinely be a full, truncated page, not a small page
    # with a hand-set flag.
    assert len(served_pages) == 1
    assert len(served_pages[0]) == 100
    # The owned PR the page omitted arrives by number, and only one branch-page
    # query is spent.
    assert [p["number"] for p in repo["pulls"]] == [2]
    assert len(graphql_queries) == 1
    assert refresh._graphql_cache != {}  # the rich page is kept, not discarded
    assert refresh._retry_cooldown == {}
    assert refresh._truncated_until == {}
    # Discovery would exhaust its page bound on the foreign same-name PRs,
    # which is exactly what the fresh probe makes unnecessary: the only
    # lookups here are by-number detail fetches.
    assert [q for q in discovery_queries if "number" not in q] == []
    assert len(foreign) > lookup.MAX_PULL_PAGES * lookup.DISCOVER_PAGE_SIZE

    # Second tick: no new GraphQL query, and the same owned PR is still shown.
    second = refresh.build_snapshot(
        [{"id": "s", "project_path": str(path)}], env=_Env(token=True), transport=httpx.MockTransport(handler)
    )
    assert len(graphql_queries) == 1  # unchanged: the full query was skipped
    assert [p["number"] for p in second["sessions"][0]["repos"][0]["pulls"]] == [2]

    # A forced refresh is the user asking for a live attempt, so it spends one.
    refresh.build_snapshot(
        [{"id": "s", "project_path": str(path)}],
        env=_Env(token=True),
        transport=httpx.MockTransport(handler),
        force=True,
    )
    assert len(graphql_queries) == 2


def test_head_filter_pages_past_first_hundred(tmp_path):
    # head=owner:branch is scoped by head OWNER, so one owner with the same
    # branch open against many repositories of a destination can exceed a page.
    # The owned PR only appears on page 2; a single-page read would miss it.
    path = _checkout(tmp_path / "repo", "team/r")
    team_pull = _node("team/r", "team/r", 7)
    page_one = [_rest(_node("team/r", "team/other", n)) for n in range(100, 200)]
    page_two = [_rest(team_pull)]
    pages = []

    def handler(request):
        if request.url.path != "/repos/team/r/pulls":
            return httpx.Response(200, json={})  # repository metadata probe
        assert request.url.params["head"] == "team:feature"
        page = int(request.url.params.get("page", "1"))
        pages.append(page)
        return httpx.Response(200, json=page_one if page == 1 else page_two)

    status = handlers.github_status(str(path), env=_Env(), transport=httpx.MockTransport(handler))
    assert pages == [1, 2]  # a short page ended the loop
    assert [p["number"] for p in status["pulls"]] == [7]


def test_head_filter_pagination_is_bounded(tmp_path):
    # A destination that keeps returning full pages must not spin forever.
    path = _checkout(tmp_path / "repo", "team/r")
    pages = []

    def handler(request):
        if request.url.path != "/repos/team/r/pulls":
            return httpx.Response(200, json={})
        pages.append(int(request.url.params.get("page", "1")))
        return httpx.Response(200, json=[_rest(_node("team/r", "team/other", n)) for n in range(100)])

    handlers.github_status(str(path), env=_Env(), transport=httpx.MockTransport(handler))
    assert len(pages) == lookup.MAX_PULL_PAGES


class _StubClient:
    """Records GraphQL spends; its conditional probe answers 304 from the cache."""

    def __init__(self, key=None, cached_pulls=None, *, changed=False):
        self.key = key
        self.cached_pulls = cached_pulls if cached_pulls is not None else []
        self.changed = changed
        self.asked = []

    def post_graphql(self, query, variables):
        self.asked.append(variables)
        return {"data": {}}

    def get_json_conditional(self, path, params, etag):
        if self.changed:
            # A conditional probe whose etag differed: full list, confirmed current.
            return 200, '"new"', self.cached_pulls
        # 304 with a warm cache: the probe serves the cached list as stale.
        refresh._etag_cache[self.key] = {"etag": '"etag"', "pulls": self.cached_pulls}
        return 304, '"etag"', []


def test_truncated_key_reports_probe_freshness_not_fresh(tmp_path):
    # While a truncation marker is live, the REST probe may itself be serving a
    # cached list because of a REST backoff. That must not be reported fresh.
    path = _checkout(tmp_path / "repo", "team/r")
    team_pull = _node("team/r", "team/r", 2)
    foreign = [_node("team/r", f"stranger{i}/r", i + 10) for i in range(105)]
    api = _API({"team/r": [*foreign, team_pull]})
    queries = []

    def handler(request):
        if request.url.path == "/graphql":
            variables = json.loads(request.content)["variables"]
            if "b0" not in variables:
                return api(request)
            queries.append(variables)
            matching = [n for n in api.nodes.get("team/r", []) if n["headRefName"] == variables["b0"]]
            page = matching[:100]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"remaining": 5000, "resetAt": "x"},
                        "repository": {"b0": {"nodes": page, "pageInfo": {"hasNextPage": len(matching) > len(page)}}},
                    }
                },
            )
        return api(request)

    transport = httpx.MockTransport(handler)
    repo = refresh.build_snapshot([{"id": "s", "project_path": str(path)}], env=_Env(token=True), transport=transport)[
        "sessions"
    ][0]["repos"][0]
    # The covered page is served rich and nothing truncates here; the marker
    # branch below is seeded directly.
    assert [p["number"] for p in repo["pulls"]] == [2]
    assert refresh._truncated_until == {}

    # A probe that fails (error or rate limit) takes the fail-soft branch and
    # never consults the marker, so the marker branch is driven directly: a
    # changed-nowhere probe whose own list came from the backoff-served cache.
    key = ("github.com", *lookup.pull_keys([("team", "r")], "feature")[0])
    refresh._graphql_cache.clear()
    refresh._truncated_until = {refresh._rich_cache_key(key, flags=refresh.DEFAULT_NORMALIZE_FLAGS): float("inf")}
    refresh._etag_cache[key] = {"etag": '"etag"', "pulls": [_rest(team_pull)]}
    refresh._backoff["github.com"]["rest"]["until"] = float("inf")
    stub = _StubClient()
    repo = refresh._fetch_rich(stub, [key], force=False, flags=refresh.DEFAULT_NORMALIZE_FLAGS)[key]
    assert stub.asked == []  # the marker suppressed the full query entirely
    assert [p["number"] for p in repo["pulls"]] == [2]
    assert repo["_fresh"] is False  # a backoff-served probe is not reported fresh
    # `_session_freshness` gates on `_stale`, so a stale probe must not advance
    # the displayed freshness timestamp.
    assert repo["_stale"] is True


def test_truncated_window_serves_rest_when_rich_set_diverged(tmp_path):
    # During a truncation window a 304 reports changed=False. If a PR opened in
    # the meantime the rich entry no longer matches the REST set, and serving it
    # would hide the new PR for the whole window. Only a matching set may serve.
    key = ("github.com", *lookup.pull_keys([("team", "r")], "feature")[0])
    cache_key = refresh._rich_cache_key(key, flags=refresh.DEFAULT_NORMALIZE_FLAGS)
    old = _rest(_node("team/r", "team/r", 2))
    new = _rest(_node("team/r", "team/r", 3, branch="feature"))
    refresh._graphql_cache[cache_key] = {
        "pulls": [old],
        "digest": "d",
        "fetched_at": 0.0,
        "validated_at": 0.0,
    }
    refresh._truncated_until.clear()
    refresh._truncated_until[cache_key] = float("inf")
    refresh._etag_cache[key] = {"etag": '"etag"', "pulls": [old, new]}

    # A changed probe is the divergence signal; the rich list must not win.
    changed_stub = _StubClient(key, [old, new], changed=True)
    repo = refresh._fetch_rich(changed_stub, [key], force=False, flags=refresh.DEFAULT_NORMALIZE_FLAGS)[key]
    assert [p["number"] for p in repo["pulls"]] == [2, 3]
    assert repo["_stale"] is False  # the fresh REST list does not claim stale

    # Even an unchanged probe must not serve a rich set that disagrees with REST.
    stub = _StubClient(key, [old, new])
    diverged = refresh._fetch_rich(stub, [key], force=False, flags=refresh.DEFAULT_NORMALIZE_FLAGS)[key]
    assert [p["number"] for p in diverged["pulls"]] == [2, 3]
    assert diverged["_stale"] is False  # a 304 list is confirmed current

    # With the sets agreeing, the richer cached shape is still served.
    refresh._etag_cache[key] = {"etag": '"etag"', "pulls": [old]}
    same = refresh._fetch_rich(_StubClient(key, [old]), [key], force=False, flags=refresh.DEFAULT_NORMALIZE_FLAGS)[key]
    assert [p["number"] for p in same["pulls"]] == [2]
    assert same["_stale"] is True


def test_truncated_window_with_rest_backoff_keeps_freshness_stamp(tmp_path):
    # The thread's scenario end to end: a truncation is recorded, then a tick is
    # served from the REST backoff cache. No GraphQL query may be spent, and the
    # displayed freshness stamp must not advance.
    refresh._truncated_until.clear()  # isolate markers seeded by earlier tests
    path = _checkout(tmp_path / "repo", "team/r")
    team_pull = _node("team/r", "team/r", 2)
    foreign = [_node("team/r", f"stranger{i}/r", i + 10) for i in range(105)]
    api = _API({"team/r": [*foreign, team_pull]})
    queries = []

    def handler(request):
        if request.url.path == "/graphql":
            variables = json.loads(request.content)["variables"]
            if "b0" not in variables:
                return api(request)
            queries.append(variables)
            matching = [n for n in api.nodes.get("team/r", []) if n["headRefName"] == variables["b0"]]
            page = matching[:100]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "rateLimit": {"remaining": 5000, "resetAt": "x"},
                        "repository": {"b0": {"nodes": page, "pageInfo": {"hasNextPage": len(matching) > len(page)}}},
                    }
                },
            )
        return api(request)

    transport = httpx.MockTransport(handler)
    first = refresh.build_snapshot([{"id": "s", "project_path": str(path)}], env=_Env(token=True), transport=transport)
    stamp = first["sessions"][0]["freshness"]["refreshed_at"]
    assert len(queries) == 1
    assert refresh._truncated_until == {}  # the covered page is accepted as rich

    # A page certain to truncate again (a discovery that hit its page bound)
    # holds the full query for the long window; a tick served from the REST
    # backoff cache must not spend or revalidate anything during it.
    key = ("github.com", *lookup.pull_keys([("team", "r")], "feature")[0])
    refresh._truncated_until[refresh._rich_cache_key(key, flags=refresh.DEFAULT_NORMALIZE_FLAGS)] = float("inf")
    refresh._backoff["github.com"]["rest"]["until"] = float("inf")
    second = refresh.build_snapshot([{"id": "s", "project_path": str(path)}], env=_Env(token=True), transport=transport)
    repo = second["sessions"][0]["repos"][0]
    assert len(queries) == 1  # no GraphQL query spent
    assert [p["number"] for p in repo["pulls"]] == [2]
    freshness = second["sessions"][0]["freshness"]
    assert freshness["stale"] is True
    assert freshness["refreshed_at"] == stamp  # the stamp did not advance


def test_origin_empty_upstream_error_keeps_status_failsoft(tmp_path):
    path = _checkout(tmp_path / "fork", "alice/r", "upstream/r")
    api = _API({})  # no open origin PRs for feature

    def handler(request):
        if request.url.path.startswith("/repos/upstream/"):
            return httpx.Response(403, json={"message": "Forbidden"})
        return api(request)

    transport = httpx.MockTransport(handler)
    status = handlers.github_status(str(path), env=_Env(), transport=transport)
    assert status["pulls"] == []
    assert status["error"] is None  # fail-soft contract preserved
    assert "no open PR" in status["summary"]
    repo = refresh.build_snapshot([{"id": "s", "project_path": str(path)}], env=_Env(), transport=transport)[
        "sessions"
    ][0]["repos"][0]
    assert repo["pulls"] == []
    assert repo["error"] is None
    assert repo.get("freshness") is None or repo["freshness"]["stale"] is False


def test_owned_pr_past_bounded_rich_page_is_fetched_by_number(tmp_path):
    # The rich documents request first: 3, so a branch crowded with foreign
    # same-name PRs can leave an owned PR off the page. Discovery already proved
    # it belongs to this checkout, so it must be fetched by number instead of
    # vanishing into an empty (and cacheable) result.
    path = _checkout(tmp_path / "fork", "alice/r", "upstream/r")
    foreign = [_node("upstream/r", f"stranger{i}/r", i) for i in range(1, 5)]
    api = _API({"upstream/r": [*foreign, _node("upstream/r", "alice/r", 8)]})
    details = []

    def handler(request):
        response = api(request)
        if request.url.path == "/graphql":
            variables = json.loads(request.content)["variables"]
            if "number" in variables:
                details.append(variables)
        return response

    repo = refresh.build_snapshot(
        [{"id": "s", "project_path": str(path)}], env=_Env(token=True), transport=httpx.MockTransport(handler)
    )["sessions"][0]["repos"][0]
    assert [p["number"] for p in repo["pulls"]] == [8]
    assert [p["head"]["repo"]["owner"]["login"] for p in repo["pulls"]] == ["alice"]
    # Exactly the missing PR was fetched: no extra spend for the ones the page
    # already carried, and foreign heads never trigger a fetch.
    assert [(d["owner"], d["repo"], d["number"]) for d in details] == [("upstream", "r", 8)]


# --- per-owner accounts (#91) -------------------------------------------------


class _PullsClient:
    """One identity's client: answers each destination's pulls list from a table."""

    def __init__(self, name, pulls_by_repo=None):
        self.name = name
        self.pulls_by_repo = pulls_by_repo or {}
        self.paths = []

    def get_json(self, path, params=None):
        self.paths.append(path)
        return self.pulls_by_repo.get(path, [])


def _rest_pull(destination, number, branch="feature", head_owner="alice", head_repo="r"):
    return {
        "number": number,
        "html_url": f"https://github.com/{destination}/pull/{number}",
        "title": f"PR {number}",
        "state": "open",
        "draft": False,
        "head": {"ref": branch, "repo": {"name": head_repo, "owner": {"login": head_owner}}},
    }


def _keys():
    return lookup.pull_keys([("alice", "r"), ("upstream", "r")], "feature")


def test_open_pulls_asks_client_for_each_key_and_uses_that_client():
    origin = _PullsClient("origin", {"/repos/alice/r/pulls": [_rest_pull("alice/r", 1)]})
    upstream = _PullsClient("upstream", {"/repos/upstream/r/pulls": [_rest_pull("upstream/r", 2)]})
    asked = []

    def client_for(key):
        asked.append(key)
        return origin if key[0] == "alice" else upstream

    pulls = lookup.open_pulls(client_for, _keys())

    assert asked == _keys()
    assert [p["number"] for p in pulls] == [1, 2]
    assert origin.paths == ["/repos/alice/r/pulls"]
    assert upstream.paths == ["/repos/upstream/r/pulls"]


def test_open_pulls_origin_client_failure_surfaces_when_nothing_else_found():
    upstream = _PullsClient("upstream")

    def client_for(key):
        if key[0] == "alice":
            raise errors.GhNotAuthenticatedError(GitHubHost.dotcom())
        return upstream

    with pytest.raises(errors.GhNotAuthenticatedError):
        lookup.open_pulls(client_for, _keys())
    assert upstream.paths == ["/repos/upstream/r/pulls"]


def test_open_pulls_origin_client_failure_does_not_hide_an_upstream_pull():
    upstream = _PullsClient("upstream", {"/repos/upstream/r/pulls": [_rest_pull("upstream/r", 2)]})

    def client_for(key):
        if key[0] == "alice":
            raise errors.GhNotAuthenticatedError(GitHubHost.dotcom())
        return upstream

    assert [p["number"] for p in lookup.open_pulls(client_for, _keys())] == [2]


def test_open_pulls_upstream_client_failure_is_skipped_like_any_upstream_failure():
    origin = _PullsClient("origin", {"/repos/alice/r/pulls": [_rest_pull("alice/r", 1)]})

    def client_for(key):
        if key[0] == "upstream":
            raise errors.GhNotAuthenticatedError(GitHubHost.dotcom())
        return origin

    assert [p["number"] for p in lookup.open_pulls(client_for, _keys())] == [1]


def test_open_pulls_upstream_client_failure_with_no_pull_is_an_empty_result():
    origin = _PullsClient("origin")

    def client_for(key):
        if key[0] == "upstream":
            raise errors.GhNotAuthenticatedError(GitHubHost.dotcom())
        return origin

    assert lookup.open_pulls(client_for, _keys()) == []
