"""The plugin's actual GitHub features, one function per JSON-RPC method.

``github.status`` is fail-soft: it always returns a structured result (never
raises), so a status poll always has something to show (issue #1667).
``github.open`` is an explicit user action: it resolves the URL to open and may
raise a typed ``GitHubError`` carrying an actionable hint when the checkout has
no trusted GitHub remote.
"""

from __future__ import annotations

import contextlib
from typing import Any
from urllib.parse import quote
from collections.abc import Callable

import httpx

from aoe_github_plugin import lookup
from aoe_github_plugin.auth import OwnerAccounts
from aoe_github_plugin.auth import TokenEnvironment
from aoe_github_plugin.auth import SystemEnvironment
from aoe_github_plugin.auth import RefreshTokenEnvironment
from aoe_github_plugin.auth import account_for
from aoe_github_plugin.auth import resolve_token
from aoe_github_plugin.auth import resolve_account_token
from aoe_github_plugin.hosts import GitHubHost
from aoe_github_plugin.hosts import discover_trusted_hosts
from aoe_github_plugin.utils import gh_cache
from aoe_github_plugin.client import GitHubClient
from aoe_github_plugin.errors import GitHubError
from aoe_github_plugin.errors import GitHubAuthError
from aoe_github_plugin.errors import AccountTokenError
from aoe_github_plugin.utils.gitctx import current_branch
from aoe_github_plugin.utils.gitctx import remote_owner_repo
from aoe_github_plugin.utils.gitctx import remote_owner_repos


def _resolve_optional_token(env: TokenEnvironment | None, host: GitHubHost | None = None) -> str | None:
    """A token if one is configured, else ``None`` (unauthenticated requests).

    Auth is optional for read-only status: a missing token is not an error, so
    ``GitHubAuthError`` is swallowed and we fall through to public requests.
    """
    with contextlib.suppress(GitHubAuthError):
        token, _ = resolve_token(env or SystemEnvironment(), host)
        return token
    return None


def identity_client(
    host: GitHubHost, login: str | None, env: TokenEnvironment | None, transport: httpx.BaseTransport | None
) -> GitHubClient:
    token = _resolve_optional_token(env, host) if login is None else resolve_account_token(env, host, login)
    return GitHubClient(host=host.for_login(login), token=token, transport=transport)


def _client_factory(
    stack: contextlib.ExitStack,
    host: GitHubHost,
    env: TokenEnvironment | None,
    transport: httpx.BaseTransport | None,
    accounts: OwnerAccounts,
) -> Callable[[lookup.PullKey], GitHubClient]:
    opened: dict[str | None, GitHubClient | AccountTokenError] = {}

    def client_for(key: lookup.PullKey) -> GitHubClient:
        login = account_for(host.name, key[0], accounts)
        if login not in opened:
            try:
                opened[login] = stack.enter_context(identity_client(host, login, env, transport))
            except AccountTokenError as exc:
                opened[login] = exc
        found = opened[login]
        if isinstance(found, AccountTokenError):
            raise found
        return found

    return client_for


def github_status(
    path: str = ".",
    env: TokenEnvironment | None = None,
    transport: httpx.BaseTransport | None = None,
    trusted: dict[str, GitHubHost] | None = None,
    accounts: OwnerAccounts = (),
) -> dict[str, Any]:
    """Structured GitHub summary for the checkout at ``path``.

    Fail-soft: never raises. Returns ``repo``/``branch``, the open PRs for the
    current branch (each with its ``url`` so a UI can link it), a one-line
    ``summary`` for a status bar, and ``error`` (``None`` on success, else a
    ``{kind, hint}`` so the UI can still show why). ``transport`` is an
    injection seam for tests.
    """
    result: dict[str, Any] = {
        "summary": "",
        "repo": None,
        "host": None,
        "branch": None,
        "pulls": [],
        "error": None,
    }
    try:
        env = RefreshTokenEnvironment(env)
        hosts = trusted if trusted is not None else discover_trusted_hosts(env)
        owner_repo = remote_owner_repo(path, hosts)
        if owner_repo is None:
            result["summary"] = "GitHub: not a GitHub remote"
            return result
        host, owner, repo = owner_repo
        branch = current_branch(path)
        result["host"] = host.name
        result["repo"] = f"{owner}/{repo}"
        result["branch"] = None if not branch or branch == "HEAD" else branch
        # ``HEAD`` is a detached checkout, not a branch: there is no branch to match a PR
        # against, and the status line says so instead of claiming a PR is "open for HEAD".
        if not branch or branch == "HEAD":
            result["summary"] = f"{owner}/{repo}: no open PR (detached HEAD)"
            return result
        with contextlib.ExitStack() as stack:
            client_for = _client_factory(stack, host, env, transport, accounts)
            # lookup keys omit host identity, so scope them before using this
            # host's client and credentials, even for other trusted hosts.
            remotes = [
                (owner, repo) for remote_host, owner, repo in remote_owner_repos(path, hosts) if remote_host == host
            ]
            destination = (
                gh_cache.destination(path, branch, login=account_for(host.name, owner, accounts), env=env)
                if host.kind == "dotcom"
                else None
            )
            if destination is not None:
                remotes.append(destination)
            repos = lookup.repositories((owner, repo), remotes)
            pulls = lookup.open_pulls(client_for, lookup.pull_keys(repos, branch))
        result["pulls"] = pulls
        if pulls:
            where = "/".join(lookup.destination_of(pulls[0].get("url"), (owner, repo)))
            result["summary"] = f"{where}: PR #{pulls[0]['number']} open for {branch}"
        else:
            result["summary"] = f"{owner}/{repo}: no open PR for {branch}"
    except GitHubError as exc:
        result["summary"] = f"GitHub: {str(exc).splitlines()[0]}"
        result["error"] = {"kind": exc.kind, "hint": str(exc)}
    return result


def github_open(
    path: str = ".",
    env: TokenEnvironment | None = None,
    transport: httpx.BaseTransport | None = None,
    trusted: dict[str, GitHubHost] | None = None,
    accounts: OwnerAccounts = (),
) -> dict[str, Any]:
    """Resolve the GitHub URL to open for the checkout at ``path``.

    Returns ``{"url", "kind"}`` where ``kind`` is ``"pull"`` (an open PR exists
    for the branch) or ``"compare"`` (the create-PR page for the branch).
    Raises ``GitHubError`` only when there is no trusted GitHub remote. Looking up
    an existing PR is best-effort: any API failure falls back to the compare
    URL so opening still works offline / unauthenticated.
    """
    env = RefreshTokenEnvironment(env)
    hosts = trusted if trusted is not None else discover_trusted_hosts(env)
    owner_repo = remote_owner_repo(path, hosts)
    if owner_repo is None:
        raise GitHubError("not a GitHub remote; cannot open in GitHub")
    host, owner, repo = owner_repo
    branch = current_branch(path)
    with contextlib.suppress(GitHubError):
        with contextlib.ExitStack() as stack:
            client_for = _client_factory(stack, host, env, transport, accounts)
            # lookup keys omit host identity, so scope them before using this
            # host's client and credentials, even for other trusted hosts.
            remotes = [
                (owner, repo) for remote_host, owner, repo in remote_owner_repos(path, hosts) if remote_host == host
            ]
            destination = (
                gh_cache.destination(path, branch, login=account_for(host.name, owner, accounts), env=env)
                if host.kind == "dotcom"
                else None
            )
            if destination is not None:
                remotes.append(destination)
            repos = lookup.repositories((owner, repo), remotes)
            pulls = lookup.open_pulls(client_for, lookup.pull_keys(repos, branch))
        if pulls:
            return {"url": pulls[0]["url"], "kind": "pull"}
    quoted = quote(branch, safe="")
    return {"url": f"{host.web_base}/{owner}/{repo}/compare/{quoted}?expand=1", "kind": "compare"}
