"""Git checkout introspection: resolve the GitHub owner/repo and branch from a
working copy, so a handler can talk about the right repository.
"""

from __future__ import annotations

import os
import re
import json
import subprocess

from aoe_github_plugin.hosts import GitHubHost
from aoe_github_plugin.hosts import remote_parts
from aoe_github_plugin.errors import GitHubError


def checkout_environment() -> dict[str, str]:
    """Keep auth/config while ensuring Git and gh resolve the requested checkout."""
    excluded = {
        "GH_REPO",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_CEILING_DIRECTORIES",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
        "GIT_SHALLOW_FILE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
    }
    return {key: value for key, value in os.environ.items() if key not in excluded}


def _git(path: str, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", path, *args],
        env=checkout_environment(),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise GitHubError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def parse_owner_repo(
    remote_url: str, trusted: dict[str, GitHubHost] | None = None
) -> tuple[GitHubHost, str, str] | None:
    """Extract a trusted GitHub host, owner, and repository from a remote."""
    parts = remote_parts(remote_url)
    if parts is None:
        return None
    name, owner, repo = parts
    hosts = trusted if trusted is not None else {"github.com": GitHubHost.dotcom()}
    host = hosts.get(name)
    return (host, owner, repo) if host is not None else None


def remote_owner_repo(path: str, trusted: dict[str, GitHubHost] | None = None) -> tuple[GitHubHost, str, str] | None:
    return parse_owner_repo(_git(path, "remote", "get-url", "origin"), trusted)


class GhDiscoveryError(Exception):
    """The optional gh lookup could not produce a trustworthy result."""


def _public_gh_environment(path: str) -> dict[str, str]:
    """Only let the optional CLI discovery resolve public GitHub remotes."""
    env = checkout_environment()
    proc = subprocess.run(
        ["git", "-C", str(path), "remote", "-v"],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if proc.returncode:
        raise GhDiscoveryError
    origin = False
    for line in proc.stdout.splitlines():
        fields = line.split()
        if len(fields) != 3 or fields[2] not in {"(fetch)", "(push)"}:
            raise GhDiscoveryError
        parts = remote_parts(fields[1])
        if parts is None or parts[0] != "github.com":
            raise GhDiscoveryError
        origin |= fields[0] == "origin" and fields[2] == "(fetch)"
    if not origin:
        raise GhDiscoveryError
    env["GH_HOST"] = "github.com"
    env.pop("GH_ENTERPRISE_TOKEN", None)
    env.pop("GITHUB_ENTERPRISE_TOKEN", None)
    return env


def gh_configured_base(path: str) -> tuple[str, str] | None:
    """One unambiguous locally configured gh base, without a network lookup.

    gh honors remote.<name>.gh-resolved before its implicit remote/parent
    inference. In account-routing mode we cannot safely let it infer a target
    using an arbitrary credential, so only an explicit public base qualifies.
    """
    try:
        command = subprocess.run(
            ["git", "-C", path, "config", "--get-regexp", r"^remote\..*\.gh-resolved$"],
            env=checkout_environment(),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        rows = command.stdout.splitlines()
        if command.returncode or len(rows) != 1:
            return None
        key, value = rows[0].split(maxsplit=1)
        remote = key.removeprefix("remote.").removesuffix(".gh-resolved")
        command = subprocess.run(
            ["git", "-C", path, "remote", "get-url", remote],
            env=checkout_environment(),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        parts = remote_parts(command.stdout) if not command.returncode else None
        if parts is None or parts[0] != "github.com":
            return None
        if value == "base":
            return parts[1], parts[2]
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", value):
            return None
        owner, repo = value.split("/", 1)
        return (owner, repo) if repo not in {".", ".."} else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def _gh_pr_args(repository: tuple[str, str] | None, head: tuple[str, str] | None, *, mapped: bool) -> list[str]:
    args = ["gh", "pr", "view", "--json", "url,state"]
    if repository is not None:
        repo = "/".join(repository)
        if (
            not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo)
            or repository[1] in {".", ".."}
            or head is None
            or not re.fullmatch(r"[A-Za-z0-9-]+", head[0])
            or not head[1]
            or head[1].startswith("/")
            or any(c in head[1] for c in ":\r\n")
        ):
            raise GhDiscoveryError
        # --repo and an explicit owner:branch selector prevent gh from
        # consulting its implicit parent/default target or branch config.
        args += ["--repo", f"github.com/{repo}", "--", f"{head[0]}:{head[1]}"]
    elif mapped or head is not None:
        raise GhDiscoveryError
    return args


def gh_pr_repository(
    path: str,
    *,
    token: str | None = None,
    repository: tuple[str, str] | None = None,
    head: tuple[str, str] | None = None,
) -> tuple[str, str] | None:
    """Return the open PR destination, or None for a confirmed closed PR."""
    try:
        env = _public_gh_environment(path)
        args = _gh_pr_args(repository, head, mapped=token is not None)
        if token is not None:
            # The mapped credential is scoped to the verified github.com
            # checkout; never switch the user's active gh account or put a
            # token in argv, and don't inherit a competing environment token.
            env.pop("GITHUB_TOKEN", None)
            env["GH_TOKEN"] = token
        proc = subprocess.run(
            args,
            cwd=path,
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode:
            if re.fullmatch(r'no pull requests found for branch "(?:[^"\\\n]|\\.)+"\s*', proc.stderr):
                return None
            raise GhDiscoveryError
        result = json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise GhDiscoveryError from exc
    if not isinstance(result, dict) or result.get("state") not in ("OPEN", "CLOSED", "MERGED"):
        raise GhDiscoveryError
    if result["state"] != "OPEN":
        return None
    url = result.get("url")
    if not isinstance(url, str):
        raise GhDiscoveryError
    match = re.fullmatch(r"https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)/pull/[1-9][0-9]*", url)
    if not match or match[2] in {".", ".."}:
        raise GhDiscoveryError
    result_repo = (match[1], match[2])
    if repository is not None and tuple(part.casefold() for part in result_repo) != tuple(
        part.casefold() for part in repository
    ):
        raise GhDiscoveryError
    return result_repo


def remote_owner_repos(path: str, trusted: dict[str, GitHubHost] | None = None) -> list[tuple[GitHubHost, str, str]]:
    """Every configured trusted GitHub remote's ``(host, owner, repo)``, origin first.

    The checkout's own PR may live against any of them: a fork's PR targets the
    upstream repository, so only searching origin misses it (#129). Non-GitHub
    remotes are skipped rather than failing the lookup.
    """
    try:
        names = _git(path, "remote").split()
    except GitHubError:
        return []
    out: list[tuple[GitHubHost, str, str]] = []
    for name in sorted(names, key=lambda n: (n != "origin", n)):
        try:
            repo = parse_owner_repo(_git(path, "remote", "get-url", name), trusted)
        except GitHubError:
            continue
        if repo is not None and repo not in out:
            out.append(repo)
    return out


def current_branch(path: str) -> str:
    return _git(path, "rev-parse", "--abbrev-ref", "HEAD")
