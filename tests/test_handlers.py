"""Structured status + open-in-GitHub handlers. No network (MockTransport)."""

import subprocess

import httpx
import pytest

from aoe_github_plugin import errors
from aoe_github_plugin import handlers
from aoe_github_plugin.auth import TokenEnvironment
from aoe_github_plugin.hosts import GitHubHost


class _NoTokenEnv(TokenEnvironment):
    """No token anywhere: handlers fall back to unauthenticated requests."""

    def env_var(self, key):
        return None

    def gh_available(self):
        return False


def _pr(number=7, branch="feature", draft=False):
    return {
        "number": number,
        "html_url": f"https://github.com/o/r/pull/{number}",
        "title": f"PR for {branch}",
        "state": "open",
        "draft": draft,
        "head": {"ref": branch, "repo": {"name": "r", "owner": {"login": "o"}}},
    }


def _transport(handler):
    return httpx.MockTransport(handler)


def test_status_returns_structured_pull(monkeypatch):
    monkeypatch.setattr(handlers, "remote_owner_repo", lambda _p, _trusted: (GitHubHost.dotcom(), "o", "r"))
    monkeypatch.setattr(handlers, "current_branch", lambda _p: "feature")

    def handler(request):
        # head is passed as a query param now (httpx encodes the colon).
        assert request.url.params["head"] == "o:feature"
        return httpx.Response(200, json=[_pr()])

    result = handlers.github_status(env=_NoTokenEnv(), transport=_transport(handler))
    assert result["repo"] == "o/r"
    assert result["branch"] == "feature"
    assert result["error"] is None
    assert result["pulls"][0]["url"] == "https://github.com/o/r/pull/7"
    assert result["pulls"][0]["draft"] is False
    assert "PR #7" in result["summary"]


def test_status_no_open_pr(monkeypatch):
    monkeypatch.setattr(handlers, "remote_owner_repo", lambda _p, _trusted: (GitHubHost.dotcom(), "o", "r"))
    monkeypatch.setattr(handlers, "current_branch", lambda _p: "feature")
    result = handlers.github_status(
        env=_NoTokenEnv(),
        transport=_transport(lambda _r: httpx.Response(200, json=[])),
    )
    assert result["pulls"] == []
    assert "no open PR" in result["summary"]


def test_status_renders_a_detached_head_as_detached_not_as_a_branch(monkeypatch):
    monkeypatch.setattr(handlers, "remote_owner_repo", lambda _p, _trusted: (GitHubHost.dotcom(), "o", "r"))
    monkeypatch.setattr(handlers, "current_branch", lambda _p: "HEAD")
    result = handlers.github_status(
        env=_NoTokenEnv(),
        transport=_transport(lambda _r: httpx.Response(200, json=[])),
    )
    assert result["branch"] is None
    assert result["summary"] == "o/r: no open PR (detached HEAD)"


def test_status_not_a_github_remote(monkeypatch):
    monkeypatch.setattr(handlers, "remote_owner_repo", lambda _p, _trusted: None)
    result = handlers.github_status(env=_NoTokenEnv())
    assert result["repo"] is None
    assert result["pulls"] == []
    assert "not a GitHub remote" in result["summary"]


def test_status_is_failsoft_on_api_error(monkeypatch):
    monkeypatch.setattr(handlers, "remote_owner_repo", lambda _p, _trusted: (GitHubHost.dotcom(), "o", "r"))
    monkeypatch.setattr(handlers, "current_branch", lambda _p: "feature")
    result = handlers.github_status(
        env=_NoTokenEnv(),
        transport=_transport(lambda _r: httpx.Response(401)),
    )
    assert result["error"]["kind"] == "unauthorized"
    assert "GitHub:" in result["summary"]
    assert result["pulls"] == []


def test_open_returns_existing_pull(monkeypatch):
    monkeypatch.setattr(handlers, "remote_owner_repo", lambda _p, _trusted: (GitHubHost.dotcom(), "o", "r"))
    monkeypatch.setattr(handlers, "current_branch", lambda _p: "feature")
    result = handlers.github_open(
        env=_NoTokenEnv(),
        transport=_transport(lambda _r: httpx.Response(200, json=[_pr(number=12)])),
    )
    assert result == {"url": "https://github.com/o/r/pull/12", "kind": "pull"}


def test_open_falls_back_to_compare_url(monkeypatch):
    monkeypatch.setattr(handlers, "remote_owner_repo", lambda _p, _trusted: (GitHubHost.dotcom(), "o", "r"))
    monkeypatch.setattr(handlers, "current_branch", lambda _p: "feature")
    result = handlers.github_open(
        env=_NoTokenEnv(),
        transport=_transport(lambda _r: httpx.Response(200, json=[])),
    )
    assert result == {"url": "https://github.com/o/r/compare/feature?expand=1", "kind": "compare"}


def test_open_compare_url_when_api_unreachable(monkeypatch):
    monkeypatch.setattr(handlers, "remote_owner_repo", lambda _p, _trusted: (GitHubHost.dotcom(), "o", "r"))
    monkeypatch.setattr(handlers, "current_branch", lambda _p: "feature")

    def handler(_request):
        raise httpx.ConnectError("refused")

    result = handlers.github_open(env=_NoTokenEnv(), transport=_transport(handler))
    assert result["kind"] == "compare"


def test_open_raises_without_github_remote(monkeypatch):
    monkeypatch.setattr(handlers, "remote_owner_repo", lambda _p, _trusted: None)
    with pytest.raises(errors.GitHubError):
        handlers.github_open(env=_NoTokenEnv())


def test_ghes_handlers_share_trust_and_build_compare_link(monkeypatch):

    host = GitHubHost.enterprise("gh.corp")
    trusted = {host.name: host}

    def owner_repo(path, hosts):
        assert hosts is trusted
        return host, "o", "r"

    monkeypatch.setattr(handlers, "remote_owner_repo", owner_repo)
    monkeypatch.setattr(handlers, "current_branch", lambda _path: "feature/fix")

    def transport(request):
        assert request.url.host == "gh.corp"
        assert request.url.path == "/api/v3/repos/o/r/pulls"
        return httpx.Response(200, json=[])

    status = handlers.github_status(env=_NoTokenEnv(), trusted=trusted, transport=_transport(transport))
    assert status["host"] == "gh.corp"
    assert status["repo"] == "o/r"
    assert status["error"] is None
    assert handlers.github_open(env=_NoTokenEnv(), trusted=trusted, transport=_transport(transport)) == {
        "url": "https://gh.corp/o/r/compare/feature%2Ffix?expand=1",
        "kind": "compare",
    }


def test_open_returns_upstream_pull_when_origin_errors(monkeypatch):
    # #130 review: an origin failure must not hide an upstream hit. `open_pulls`
    # keeps the origin error only when nothing found the PR, so `github.open`
    # resolves the upstream PR instead of falling back to the origin compare
    # URL that would claim no PR exists.
    monkeypatch.setattr(handlers, "remote_owner_repo", lambda _p, _trusted: (GitHubHost.dotcom(), "alice", "r"))
    monkeypatch.setattr(
        handlers,
        "remote_owner_repos",
        lambda _p, _trusted: [(GitHubHost.dotcom(), "alice", "r"), (GitHubHost.dotcom(), "upstream", "r")],
    )
    monkeypatch.setattr(handlers, "current_branch", lambda _p: "feature")

    def handler(request):
        if request.url.path == "/repos/alice/r/pulls":
            return httpx.Response(502, json={"message": "server error"})
        if request.url.path == "/repos/upstream/r/pulls":
            assert request.url.params["head"] == "alice:feature"
            return httpx.Response(
                200,
                json=[
                    {
                        **_pr(),
                        "html_url": "https://github.com/upstream/r/pull/9",
                        "head": {"ref": "feature", "repo": {"name": "r", "owner": {"login": "alice"}}},
                    }
                ],
            )
        return httpx.Response(200, json=[])

    result = handlers.github_open(env=_NoTokenEnv(), transport=_transport(handler))
    assert result == {"url": "https://github.com/upstream/r/pull/9", "kind": "pull"}


def test_status_discovers_fork_pull_targeting_configured_upstream(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "feature", str(tmp_path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "core.hooksPath=/dev/null",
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
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "add", "origin", "https://github.com/alice/r.git"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "add", "upstream", "git@github.com:upstream/r.git"],
        check=True,
    )

    def handler(request):
        # No repo-metadata request: the configured upstream is the only extra
        # destination, and origin is probed directly.
        assert request.url.path != "/repos/alice/r"
        if request.url.path == "/repos/upstream/r/pulls" and request.url.params["head"] == "alice:feature":
            return httpx.Response(
                200,
                json=[
                    {
                        **_pr(),
                        "html_url": "https://github.com/upstream/r/pull/7",
                        "head": {"ref": "feature", "repo": {"name": "r", "owner": {"login": "alice"}}},
                    }
                ],
            )
        return httpx.Response(200, json=[])

    result = handlers.github_status(str(tmp_path), env=_NoTokenEnv(), transport=_transport(handler))
    assert result["repo"] == "alice/r"
    assert result["pulls"][0]["url"] == "https://github.com/upstream/r/pull/7"


@pytest.mark.parametrize("method", [handlers.github_status, handlers.github_open])
@pytest.mark.parametrize("other_trusted", [False, True])
@pytest.mark.parametrize("origin_name", ["gh.corp", "github.com"])
def test_fork_lookup_stays_on_origin_host(tmp_path, method, other_trusted, origin_name):
    host = GitHubHost.dotcom() if origin_name == "github.com" else GitHubHost.enterprise(origin_name)
    other = GitHubHost.enterprise("gh.other")
    trusted = {"github.com": GitHubHost.dotcom(), host.name: host}
    if other_trusted:
        trusted[other.name] = other
    subprocess.run(["git", "init", "-q", "-b", "feature", str(tmp_path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "core.hooksPath=/dev/null",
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
    for name, url in {
        "origin": f"https://{host.name}/alice/r.git",
        "upstream": f"git@{host.name}:upstream/r.git",
        "other": "https://gh.other/foreign/secret.git",
        "untrusted": "https://unknown.example/untrusted/secret.git",
    }.items():
        subprocess.run(["git", "-C", str(tmp_path), "remote", "add", name, url], check=True)

    class HostTokenEnv(_NoTokenEnv):
        def __init__(self):
            self.token_hosts = []

        def gh_available(self):
            return True

        def gh_auth_token(self, hostname="github.com"):
            self.token_hosts.append(hostname)
            return True, f"token-{hostname}", ""

    env = HostTokenEnv()
    requests = []
    prefix = "/api/v3" if host.kind == "ghes" else ""

    def handler(request):
        requests.append(request)
        assert request.url.host == ("api.github.com" if host.kind == "dotcom" else host.name)
        assert request.headers["authorization"] == f"Bearer token-{host.name}"
        assert request.url.path in (f"{prefix}/repos/alice/r/pulls", f"{prefix}/repos/upstream/r/pulls")
        assert request.url.params["head"] == "alice:feature"
        if request.url.path == f"{prefix}/repos/upstream/r/pulls":
            return httpx.Response(
                200,
                json=[
                    {
                        **_pr(),
                        "html_url": f"{host.web_base}/upstream/r/pull/7",
                        "head": {"ref": "feature", "repo": {"name": "r", "owner": {"login": "alice"}}},
                    }
                ],
            )
        return httpx.Response(200, json=[])

    result = method(str(tmp_path), env=env, trusted=trusted, transport=_transport(handler))
    if method is handlers.github_status:
        assert result["host"] == host.name
        assert result["repo"] == "alice/r"
        assert result["pulls"][0]["url"] == f"{host.web_base}/upstream/r/pull/7"
        assert result["summary"] == "upstream/r: PR #7 open for feature"
        assert result["error"] is None
    else:
        assert result == {"url": f"{host.web_base}/upstream/r/pull/7", "kind": "pull"}
    assert env.token_hosts == [host.name]
    assert len(requests) == 2


def test_status_summary_falls_back_to_origin_for_missing_pull_url(monkeypatch):
    monkeypatch.setattr(handlers, "remote_owner_repo", lambda _p, _trusted: (GitHubHost.dotcom(), "o", "r"))
    monkeypatch.setattr(handlers, "remote_owner_repos", lambda _p, _trusted: [])
    monkeypatch.setattr(handlers, "current_branch", lambda _p: "feature")
    result = handlers.github_status(
        env=_NoTokenEnv(),
        transport=_transport(lambda _r: httpx.Response(200, json=[{**_pr(), "html_url": None}])),
    )
    assert result["summary"] == "o/r: PR #7 open for feature"
    assert result["error"] is None


def test_gh_destination_supplements_branch_matching(monkeypatch):
    monkeypatch.setattr(handlers, "remote_owner_repo", lambda _path, _trusted: (GitHubHost.dotcom(), "alice", "r"))
    monkeypatch.setattr(handlers, "remote_owner_repos", lambda _path, _trusted: [(GitHubHost.dotcom(), "alice", "r")])
    monkeypatch.setattr(handlers, "current_branch", lambda _path: "feature")
    monkeypatch.setattr(handlers.gh_cache, "gh_pr_repository", lambda _path: ("upstream", "r"))

    def handler(request):
        if request.url.path == "/repos/upstream/r/pulls":
            return httpx.Response(
                200,
                json=[
                    {
                        **_pr(),
                        "html_url": "https://github.com/upstream/r/pull/7",
                        "head": {"ref": "feature", "repo": {"name": "r", "owner": {"login": "alice"}}},
                    }
                ],
            )
        return httpx.Response(200, json=[])

    result = handlers.github_status(env=_NoTokenEnv(), transport=_transport(handler))
    assert result["repo"] == "alice/r"
    assert result["pulls"][0]["url"] == "https://github.com/upstream/r/pull/7"


def test_gh_failure_preserves_configured_remote_discovery(monkeypatch):
    monkeypatch.setattr(handlers, "remote_owner_repo", lambda _path, _trusted: (GitHubHost.dotcom(), "alice", "r"))
    monkeypatch.setattr(handlers, "remote_owner_repos", lambda _path, _trusted: [(GitHubHost.dotcom(), "alice", "r")])
    monkeypatch.setattr(handlers, "current_branch", lambda _path: "feature")

    def failure(_path):
        raise handlers.gh_cache.GhDiscoveryError

    monkeypatch.setattr(handlers.gh_cache, "gh_pr_repository", failure)
    pull = {
        **_pr(),
        "html_url": "https://github.com/alice/r/pull/7",
        "head": {"ref": "feature", "repo": {"name": "r", "owner": {"login": "alice"}}},
    }
    result = handlers.github_status(
        env=_NoTokenEnv(), transport=_transport(lambda _request: httpx.Response(200, json=[pull]))
    )
    assert result["pulls"][0]["url"] == "https://github.com/alice/r/pull/7"


def test_status_and_open_share_gh_discovery(monkeypatch):
    monkeypatch.setattr(handlers, "remote_owner_repo", lambda _path, _trusted: (GitHubHost.dotcom(), "alice", "r"))
    monkeypatch.setattr(handlers, "remote_owner_repos", lambda _path, _trusted: [(GitHubHost.dotcom(), "alice", "r")])
    monkeypatch.setattr(handlers, "current_branch", lambda _path: "feature")
    calls = []
    monkeypatch.setattr(handlers.gh_cache, "gh_pr_repository", lambda path: calls.append(path) or None)
    transport = _transport(lambda _request: httpx.Response(200, json=[]))
    handlers.github_status(env=_NoTokenEnv(), transport=transport)
    handlers.github_open(env=_NoTokenEnv(), transport=transport)
    assert calls == ["."]


# --- per-owner accounts (#91) -------------------------------------------------

ORIGIN_PULLS = "/repos/alice/r/pulls"
UPSTREAM_PULLS = "/repos/upstream/r/pulls"
NOT_SIGNED_IN = (False, "", "no oauth token found for github.com account {user}")


class _AccountsEnv(TokenEnvironment):
    """GH_TOKEN as the default identity; ``gh auth token --user`` per login.

    A login in ``failing`` is not signed in. ``user_calls`` records every
    per-account lookup so a test can tell a default-token path from a mapped one.
    """

    def __init__(self, failing=(), env=None):
        self.failing = set(failing)
        self.env = {"GH_TOKEN": "default-token", **(env or {})}
        self.user_calls = []

    def env_var(self, key):
        return self.env.get(key)

    def gh_available(self):
        return True

    def gh_auth_token(self, hostname="github.com", user=None):
        if user is None:
            return True, "gh-default-token", ""
        self.user_calls.append((hostname, user))
        if user in self.failing:
            ok, out, err = NOT_SIGNED_IN
            return ok, out, err.format(user=user)
        return True, f"token-{user}", ""


def _fork_checkout(path, host="github.com"):
    subprocess.run(["git", "init", "-q", "-b", "feature", str(path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "core.hooksPath=/dev/null",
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
    for name, url in {
        "origin": f"https://{host}/alice/r.git",
        "upstream": f"git@{host}:upstream/r.git",
    }.items():
        subprocess.run(["git", "-C", str(path), "remote", "add", name, url], check=True)
    return str(path)


def _upstream_pull(host="github.com"):
    return {
        **_pr(number=9),
        "html_url": f"https://{host}/upstream/r/pull/9",
        "head": {"ref": "feature", "repo": {"name": "r", "owner": {"login": "alice"}}},
    }


def _origin_pull(host="github.com"):
    return {
        **_pr(number=3),
        "html_url": f"https://{host}/alice/r/pull/3",
        "head": {"ref": "feature", "repo": {"name": "r", "owner": {"login": "alice"}}},
    }


class _Recorder:
    """MockTransport handler that logs (path, Authorization) and serves canned lists."""

    def __init__(self, by_path=None, status_by_path=None):
        self.by_path = by_path or {}
        self.status_by_path = status_by_path or {}
        self.seen = []

    def __call__(self, request):
        self.seen.append((request.url.path, request.headers.get("authorization")))
        if request.url.path in self.status_by_path:
            return httpx.Response(self.status_by_path[request.url.path])
        return httpx.Response(200, json=self.by_path.get(request.url.path, []))

    def auth_for(self, path):
        return [auth for seen_path, auth in self.seen if seen_path == path]

    def paths(self):
        return [seen_path for seen_path, _ in self.seen]


@pytest.fixture
def fork(tmp_path, monkeypatch):
    monkeypatch.setattr(handlers.gh_cache, "gh_pr_repository", lambda _path: None)
    return _fork_checkout(tmp_path)


@pytest.mark.parametrize("method", [handlers.github_status, handlers.github_open])
def test_each_destination_is_queried_with_its_owners_token(fork, method):
    recorder = _Recorder()
    env = _AccountsEnv()
    accounts = (("alice", "alice-login"), ("upstream", "upstream-login"))

    method(fork, env=env, transport=_transport(recorder), accounts=accounts)

    assert recorder.auth_for(ORIGIN_PULLS) == ["Bearer token-alice-login"]
    assert recorder.auth_for(UPSTREAM_PULLS) == ["Bearer token-upstream-login"]


@pytest.mark.parametrize("method", [handlers.github_status, handlers.github_open])
def test_owner_match_is_case_insensitive_and_unmapped_destination_keeps_default_token(fork, method):
    recorder = _Recorder()
    env = _AccountsEnv()

    method(fork, env=env, transport=_transport(recorder), accounts=(("ALICE", "Alice-Login"),))

    assert recorder.auth_for(ORIGIN_PULLS) == ["Bearer token-alice-login"]
    assert recorder.auth_for(UPSTREAM_PULLS) == ["Bearer default-token"]
    assert env.user_calls == [("github.com", "alice-login")]


@pytest.mark.parametrize("method", [handlers.github_status, handlers.github_open])
def test_empty_accounts_use_the_default_token_everywhere(fork, method):
    recorder = _Recorder()
    env = _AccountsEnv()

    method(fork, env=env, transport=_transport(recorder), accounts=())

    assert recorder.auth_for(ORIGIN_PULLS) == ["Bearer default-token"]
    assert recorder.auth_for(UPSTREAM_PULLS) == ["Bearer default-token"]
    assert env.user_calls == []


@pytest.mark.parametrize("method", [handlers.github_status, handlers.github_open])
def test_mapped_owner_on_an_enterprise_host_keeps_the_host_token(tmp_path, method):
    host = GitHubHost.enterprise("gh.corp")
    trusted = {"github.com": GitHubHost.dotcom(), host.name: host}
    path = _fork_checkout(tmp_path, host=host.name)
    recorder = _Recorder()
    env = _AccountsEnv(env={"GH_HOST": "gh.corp", "GH_ENTERPRISE_TOKEN": "ghes-token"})

    method(
        path,
        env=env,
        trusted=trusted,
        transport=_transport(recorder),
        accounts=(("alice", "alice-login"), ("upstream", "upstream-login")),
    )

    assert recorder.auth_for("/api/v3" + ORIGIN_PULLS) == ["Bearer ghes-token"]
    assert recorder.auth_for("/api/v3" + UPSTREAM_PULLS) == ["Bearer ghes-token"]
    assert env.user_calls == []


def test_status_surfaces_a_mapped_origin_account_failure_when_nothing_else_found(fork):
    recorder = _Recorder()
    env = _AccountsEnv(failing={"alice-login"})

    result = handlers.github_status(
        fork,
        env=env,
        transport=_transport(recorder),
        accounts=(("alice", "alice-login"),),
    )

    assert result["error"]["kind"] == "account_token"
    assert "alice-login" in result["error"]["hint"]
    assert result["summary"].startswith("GitHub:")
    assert result["pulls"] == []
    assert ORIGIN_PULLS not in recorder.paths()


def test_status_failed_origin_account_makes_no_origin_request_with_the_default_token(fork):
    recorder = _Recorder()
    env = _AccountsEnv(failing={"alice-login"})

    handlers.github_status(fork, env=env, transport=_transport(recorder), accounts=(("alice", "alice-login"),))

    assert recorder.auth_for(ORIGIN_PULLS) == []
    assert recorder.paths() == [UPSTREAM_PULLS]


def test_status_upstream_pull_hides_a_failed_origin_account(fork):
    recorder = _Recorder({UPSTREAM_PULLS: [_upstream_pull()]})
    env = _AccountsEnv(failing={"alice-login"})

    result = handlers.github_status(
        fork,
        env=env,
        transport=_transport(recorder),
        accounts=(("alice", "alice-login"), ("upstream", "upstream-login")),
    )

    assert result["error"] is None
    assert result["pulls"][0]["url"] == "https://github.com/upstream/r/pull/9"
    assert recorder.auth_for(UPSTREAM_PULLS) == ["Bearer token-upstream-login"]


def test_status_skips_a_failed_upstream_account_like_any_upstream_failure(fork):
    recorder = _Recorder({ORIGIN_PULLS: [_origin_pull()]})
    env = _AccountsEnv(failing={"upstream-login"})

    result = handlers.github_status(
        fork,
        env=env,
        transport=_transport(recorder),
        accounts=(("alice", "alice-login"), ("upstream", "upstream-login")),
    )

    assert result["error"] is None
    assert result["pulls"][0]["url"] == "https://github.com/alice/r/pull/3"
    assert UPSTREAM_PULLS not in recorder.paths()


def test_status_failed_upstream_account_with_no_pull_stays_failsoft(fork):
    recorder = _Recorder()
    env = _AccountsEnv(failing={"upstream-login"})

    result = handlers.github_status(
        fork,
        env=env,
        transport=_transport(recorder),
        accounts=(("upstream", "upstream-login"),),
    )

    assert result["error"] is None
    assert result["pulls"] == []
    assert "no open PR" in result["summary"]
    assert UPSTREAM_PULLS not in recorder.paths()


def test_open_falls_back_to_compare_url_when_the_origin_account_fails(fork):
    recorder = _Recorder()
    env = _AccountsEnv(failing={"alice-login"})

    result = handlers.github_open(fork, env=env, transport=_transport(recorder), accounts=(("alice", "alice-login"),))

    assert result == {"url": "https://github.com/alice/r/compare/feature?expand=1", "kind": "compare"}
    assert ORIGIN_PULLS not in recorder.paths()


def test_open_returns_the_upstream_pull_when_the_origin_account_fails(fork):
    recorder = _Recorder({UPSTREAM_PULLS: [_upstream_pull()]})
    env = _AccountsEnv(failing={"alice-login"})

    result = handlers.github_open(fork, env=env, transport=_transport(recorder), accounts=(("alice", "alice-login"),))

    assert result == {"url": "https://github.com/upstream/r/pull/9", "kind": "pull"}


def test_open_falls_back_to_compare_url_when_a_mapped_token_is_rejected(fork):
    recorder = _Recorder(status_by_path={ORIGIN_PULLS: 401, UPSTREAM_PULLS: 401})
    env = _AccountsEnv()

    result = handlers.github_open(
        fork,
        env=env,
        transport=_transport(recorder),
        accounts=(("alice", "alice-login"), ("upstream", "upstream-login")),
    )

    assert result["kind"] == "compare"
