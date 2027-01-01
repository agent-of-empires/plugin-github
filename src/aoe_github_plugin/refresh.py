"""Multi-session GitHub refresh: discover the repos in every session's
workspace, look up each repo's open PR, and assemble one aggregate snapshot the
UI mapper turns into ``ui.state.set`` pushes.

This module is the network/filesystem half of the proactive refresh. It does
NOT touch stdin or call host RPCs (those belong to the main loop in ``main``);
it is handed the session list and returns a plain-dict snapshot. Everything is
fail-soft: a bad workspace, a detached HEAD, a non-github checkout, or an API
error degrades that one repo's entry, never the whole refresh.

Efficiency, against the user token's shared budget (REST 5000 req/hr, GraphQL
5000 points/hr):
- lookups are deduplicated by host, destination, branch, and head owner/repository,
  keeping shared workspaces cheap without mixing contributors' same-name branches;
- a cheap REST conditional request (ETag / ``If-None-Match``) is the PRIMARY
  open-PR poll; a ``304`` is free, so that path costs ~0 when unchanged (native
  stack enrichment is separate and can add calls as its cache expires);
- the expensive rich GraphQL query fires only when that conditional check
  reports a change, on an explicit (forced) refresh, on a cold cache, or when
  the cheap DIGEST query (#69) detects a change past the digest ceiling; the
  ceilings exist so CI/review state cannot lie indefinitely between PR-list
  changes, and the digest tier keeps revalidating them near-free (a hard
  ``GRAPHQL_FULL_MAX_STALE`` bounds what the digest cannot see);
- local git identity and the REST probes fan out on small bounded pools (#70);
  GraphQL queries stay serial to stay clear of the secondary/concurrency
  limits;
- a ``403``/``429``/``RATE_LIMITED`` on primary queries trips per-host backoff;
  cached values are served instead of hammering the API;
- native stack enrichment requires a token and uses its own cache and cooldown;
  stack failures do not extend primary REST backoff.
"""

from __future__ import annotations

import os
import re
import json
import time
import logging
import tempfile
import threading
import contextlib
import subprocess
import contextvars
from typing import Any
from typing import TypeVar
from pathlib import Path
from datetime import datetime
from datetime import timezone
from collections import defaultdict
from dataclasses import field
from dataclasses import dataclass
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import httpx

from aoe_github_plugin import lookup
from aoe_github_plugin import graphql
from aoe_github_plugin.auth import OwnerAccounts
from aoe_github_plugin.auth import TokenEnvironment
from aoe_github_plugin.auth import RefreshTokenEnvironment
from aoe_github_plugin.auth import account_for
from aoe_github_plugin.hosts import GitHubHost
from aoe_github_plugin.hosts import scope_host
from aoe_github_plugin.hosts import scope_label
from aoe_github_plugin.hosts import discover_trusted_hosts
from aoe_github_plugin.utils import gh_cache
from aoe_github_plugin.client import GitHubClient
from aoe_github_plugin.errors import GitHubError
from aoe_github_plugin.errors import NotFoundError
from aoe_github_plugin.errors import RateLimitedError
from aoe_github_plugin.errors import AccountTokenError
from aoe_github_plugin.handlers import identity_client
from aoe_github_plugin.utils.gitctx import parse_owner_repo
from aoe_github_plugin.utils.gitctx import checkout_environment

_LOG = logging.getLogger(__name__)

GIT_TIMEOUT = 2.0
# Bounded fan-out pools (#70). Local git identity is subprocess-bound with no
# rate-limit interaction, so it parallelizes freely; the REST conditional
# probes are independent per key and 304s are free, but the pool stays small to
# keep well under GitHub's ~100-concurrent secondary-limit guidance. GraphQL
# chunks stay serial within each host: post-#69 they are few and cheap, and
# they are the piece the secondary limits actually watch (#22).
GIT_WORKERS = 16
REST_PROBE_WORKERS = 6
# Keep independent hosts moving without creating one thread per configured server.
HOST_FETCH_WORKERS = 4
# Back off proactively once the GraphQL point budget (5000/hr) is nearly spent,
# so a busy workspace degrades to stale data rather than hard rate-limit errors.
RATELIMIT_FLOOR = 50
# Freshness ceilings for the rich (GraphQL) cache, two-tier since #69. The REST
# conditional check gates GraphQL on a detected change, but the ``/pulls`` ETag
# does not reliably bump on a CI check completing or a review thread changing,
# so cached rich state is still revalidated on a ``304``, just via the cheap
# DIGEST query (~1 point per batched chunk) instead of the full rich query
# (~25-30 points per chunk, the #69 budget burn). Only a digest mismatch, a
# REST-detected change, a forced refresh, a cold cache, or the FULL ceiling
# spends the rich query.
GRAPHQL_DIGEST_STALE = 300.0
# Shorter digest ceiling for a branch whose cached rich state is ACTIVE: a CI
# check is running or queued (#26). Such state transitions in seconds and the
# ``/pulls`` ETag does not bump for it. A small floor (vs 0) still revalidates
# on every background tick while deduping sub-tick bursts. Scoped to CI on
# purpose: a PR merely awaiting review can sit idle for days, so polling it
# every tick would burn budget for no signal; it keeps the 300s gate.
GRAPHQL_ACTIVE_DIGEST_STALE = 30.0
# Hard ceilings on how long a FULL rich fetch can be deferred by matching
# digests. The digest is a heuristic, not a hash of everything the pane renders
# (a comment body edit or a per-check change under an unchanged rollup can slip
# past it), so a periodic full refresh bounds any false-negative staleness. An
# active branch gets a much shorter bound so its per-check rows stay honest
# while CI churns.
GRAPHQL_FULL_MAX_STALE = 7200.0
GRAPHQL_ACTIVE_FULL_MAX_STALE = 300.0
# Cooldown before retrying a key whose previous GraphQL attempt failed with a
# non-rate-limit error (digest or full). Without it, a persistently failing
# query (schema drift, scope error, malformed alias, a repo-level GraphQL error)
# becomes a new steady-state burn loop: stale, re-query, fail, repeat every tick.
# Fixed rather than exponential: worst case is one attempt per key per cooldown,
# already bounded.
GRAPHQL_RETRY_COOLDOWN = 300.0
# Budget pressure: once the last-seen GraphQL ``remaining`` drops below this,
# stretch the background ceilings by the multiplier so a shared token under
# load degrades to slower background freshness instead of racing to the
# RATELIMIT_FLOOR cliff. Never applies to forced, REST-changed, or cold keys.
BUDGET_PRESSURE_REMAINING = 1000
BUDGET_PRESSURE_MULTIPLIER = 4.0
# Max branches aliased into one batched GraphQL query (#25). Caps the per-query
# point cost (cost scales with aliases x their nested connections) so a repo with
# many worktrees splits across a few serial queries rather than one giant one.
MAX_GRAPHQL_ALIASES = 10
# Review threads read per PR (#28), matching uistate's render cap. Stopping here
# is not a failed read.
MAX_REVIEW_THREADS = 500
# Fixed fallback backoff when no precise reset is known (REST 403/429, which
# classify_status discards the reset for). The GraphQL path prefers the
# response's rateLimit.resetAt; see _set_backoff.
BACKOFF_SECS = 60.0
# Cap a reset-derived backoff so a far-future or skewed resetAt cannot wedge the
# worker for an unreasonable stretch.
MAX_BACKOFF_SECS = 3600.0
# A worktree checked out onto a pull request *by number* (`pr-5058`) names that PR
# but not its head branch, so every branch-keyed lookup finds nothing and the
# session shows "no open PR". Such a checkout resolves its number directly
# instead, cached for this long so a tick costs at most one detail query per
# checkout per window rather than one per refresh.
NUMBERED_BRANCH_RE = re.compile(r"^pr-(\d+)$")
NUMBERED_PULL_TTL = 300.0
# A Session started from one of this plugin's suggestions names the item it was
# started for on ``sessions.list``. Its checkout sits on whatever branch AoE gave
# it, which the pull request does not have, so no branch-keyed lookup finds it:
# the link is resolved by number, the same path a ``pr-<n>`` checkout takes. Only
# this plugin's own items are read, and only github.com URLs it publishes.
SUGGESTION_PROVIDER_ID = "agent-of-empires.github"
PULL_URL_RE = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/pull/(\d+)$")

# (host, destination owner/repo, branch, head owner/repo)
RepoKey = tuple[str, str, str, str, str, str]
CheckoutKey = tuple[str, str, str, str]  # host, origin owner/repo, branch
RichCacheKey = tuple[str, str, str, str, str, str, bool, bool]
StackCacheKey = tuple[str, str, str, int]
StackRepoKey = tuple[str, str, str]
# (host, owner/repo, number, normalize flags) -> the entry that key last
# resolved, for `pr-<n>` checkouts. Both normalize-time booleans are part of the
# key, like the rich-cache key, so toggling either setting does not keep serving
# a verdict computed under the old one.
_NumberedCacheKey = tuple[str, str, int, bool, bool, bool]
_numbered_pull_cache: dict[_NumberedCacheKey, dict[str, Any]] = {}


class _UnsupportedStackEndpointError(Exception):
    """The repository does not expose GitHub's native stack endpoint."""


@dataclass(frozen=True)
class _NormalizeFlags:
    """The two normalize-time booleans that affect a pull's review/CI state and
    therefore the rich-cache key: passing them as one object keeps the fetch
    pipeline signatures under Ruff's PLR0913 arg cap and forces every cache-key
    site to consider both (so toggling either invalidates a cached pull)."""

    required_checks_only: bool = False
    ignore_bot_approval_recommendations: bool = False


DEFAULT_NORMALIZE_FLAGS = _NormalizeFlags()


@dataclass(frozen=True)
class SnapshotSettings:
    ignore_submodules: bool = True
    required_checks_only: bool = False
    ignored_commenters: frozenset[str] = frozenset()
    approved_overrides_stale_block: bool = False
    ignore_bot_approval_recommendations: bool = False
    owner_accounts: OwnerAccounts = ()


DEFAULT_SNAPSHOT_SETTINGS = SnapshotSettings()

# Cross-refresh ETag cache and per-host rate-limit backoff gates. The HTTP
# fan-out threads read/write both, so guard with a lock.
_cache_lock = threading.Lock()
_etag_cache: dict[RepoKey, dict[str, Any]] = {}  # key -> {"etag", "pulls"}
# Last-good rich (GraphQL) result per key: {"pulls", "fetched_at"}. Serves the
# TTL window and is the stale fallback while rate-limited.
_graphql_cache: dict[RichCacheKey, dict[str, Any]] = {}
# Last successful stack response per PR. The REST stack endpoint is separate
# from the conditional open-PR poll, so bound its refresh cadence independently.
_stack_cache: dict[StackCacheKey, dict[str, Any]] = {}
STACK_CACHE_TTL = 300.0
# Isolate the optional stack endpoint from primary open-PR polling.
STACK_RETRY_COOLDOWN = 300.0
_stack_backoff: dict[str, float] = defaultdict(float)
# Some repositories do not support the native stack endpoint.
STACK_UNSUPPORTED_TTL = 3600.0
_stack_unsupported: dict[StackRepoKey, float] = {}
STACK_API_VERSION = "2026-03-10"
# Last successful full refresh per session id, scoped to the repo-key set so a
# changed workspace never inherits a timestamp from unrelated data.
_session_refresh_cache: dict[str, dict[str, Any]] = {}
# Rate-limit backoff, keyed by GitHub's two SEPARATE budgets (REST core, 5000
# req/hr; GraphQL, 5000 points/hr). Exhausting one must not gate the other, so a
# GraphQL backoff never blocks the cheap REST poll that discovers a new PR (#62).
# Each per-budget gate is a mutable holder (no `global` needed to update it):
#   until        - time.monotonic() seconds; that budget's HTTP is skipped until then.
#   reset_known  - True iff `until` came from a parsed GraphQL `resetAt` (so the
#                  countdown is real); False for the fixed REST fallback.
# ``notified`` belongs to each host: one notice per continuous backoff window
# spanning that host's REST and GraphQL gates.
_BACKOFF_KINDS = ("rest", "graphql")
_backoff: dict[str, Any] = defaultdict(
    lambda: {**{api: {"until": 0.0, "reset_known": False} for api in _BACKOFF_KINDS}, "notified": False}
)
# Observations and deadlines are isolated by canonical API host.
_graphql_budget: dict[str, Any] = defaultdict(lambda: {"remaining": None, "valid_until": None})
# Per-key cooldown deadline (monotonic) after a NON-rate GraphQL failure, keyed
# by ``RichCacheKey`` so it is independent of whether a rich cache entry exists
# (#71). A rate-limit trip already arms the shared backoff gate; this covers the
# other failure classes (schema drift, a repo-level GraphQL error, a malformed
# alias, an unexpected raise mid-parse) that would otherwise re-spend a query
# every background tick, at the DIGEST tier and for COLD keys too, both of which
# the old per-entry ``full_retry_at`` could not reach.
_retry_cooldown: dict[RichCacheKey, float] = {}
# Per-key deadline (monotonic) before the FULL query may retry a page that came
# back truncated. Distinct from ``_retry_cooldown``: truncation is not a failure,
# so it must not feed the error path, but re-asking immediately is guaranteed to
# truncate again and burns shared GraphQL budget for a result that is discarded.
GRAPHQL_TRUNCATED_RETRY = 1800.0
_truncated_until: dict[RichCacheKey, float] = {}
# Rich entries whose last full fetch failed to read the review-thread tail. The
# entry is still the last GOOD answer and keeps being served, but only another
# complete fetch may revalidate it, not a REST 304 (#174).
_needs_full: dict[RichCacheKey, float] = {}
# Why an owned set stayed unproven. ``TRUNCATION_BOUNDED`` is a page certain to
# truncate the same way (discovery exhausted its page bound against this tick's
# fresh REST probe), so the full query cools for ``GRAPHQL_TRUNCATED_RETRY``.
# ``TRUNCATION_TRANSIENT`` is a one-off request failure (a rate limit, a 5xx on a
# by-number fetch), or a page bound reached without a live probe to measure it,
# that a short retry covers, without withholding the rich shape for half an hour
# after one blip.
TRUNCATION_BOUNDED = "bounded"
TRUNCATION_TRANSIENT = "transient"


def _snapshot_cache_path() -> Path:
    """Where the last full snapshot is persisted for instant repaint on restart.
    A cache (not config/state), so it follows the XDG cache convention and stays
    decoupled from the host's own directories."""
    base = os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")
    return Path(base) / "agent-of-empires" / "github-plugin" / "snapshot.json"


def save_snapshot(snapshot: dict[str, Any]) -> None:
    """Persist a full snapshot so the next worker start can paint last-known data
    before its cold network refresh finishes. Fully fail-soft: a disk problem
    never affects a refresh. An empty snapshot is skipped so a transient
    "no sessions" blip cannot erase a useful cache. Written atomically (temp file
    in the same dir + ``os.replace``) so a crash mid-write cannot corrupt it."""
    sessions = snapshot.get("sessions")
    if not isinstance(sessions, list) or not sessions:
        return
    with contextlib.suppress(Exception):
        path = _snapshot_cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".snapshot.", suffix=".tmp", dir=path.parent)
        tmp_path = Path(tmp)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(snapshot, fh)
            tmp_path.replace(path)
        finally:
            tmp_path.unlink(missing_ok=True)


def load_snapshot() -> dict[str, Any] | None:
    """The persisted snapshot, or ``None`` if it is missing, corrupt, or the
    wrong shape. Never raises: a bad cache is simply ignored, and the normal
    refresh repopulates. Structural validation (plus the caller filtering by the
    live session list) includes version 2, since older auth and repo shapes
    cannot safely be replayed."""
    with contextlib.suppress(Exception):
        with _snapshot_cache_path().open(encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and data.get("version") == 2 and isinstance(data.get("sessions"), list):
            return data
    return None


def _utc_now_iso() -> str:
    """Current UTC wall-clock time for user-facing freshness metadata."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _pulls_result(pulls: list[dict[str, Any]], *, fresh: bool, stale: bool = False) -> dict[str, Any]:
    """Per-key result fragment with internal freshness flags for aggregation."""
    return {"pulls": pulls, "_fresh": fresh, "_stale": stale}


def _git(path: str, *args: str) -> str | None:
    """Run ``git -C path <args>`` with a hard timeout. Returns stripped stdout,
    or ``None`` on any failure (non-zero exit, timeout, git missing). Fail-soft:
    discovery and identity must never raise per repo."""
    try:
        proc = subprocess.run(
            ["git", "-C", path, *args],
            env=checkout_environment(),
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _is_submodule_checkout(path: str) -> bool:
    return bool(_git(path, "rev-parse", "--show-superproject-working-tree"))


def discover_checkouts(workspace: str, *, ignore_submodules: bool = True) -> list[str]:
    """Git checkouts in a session workspace: the workspace root and each
    immediate child directory that is its own checkout. Worktree-safe (a
    worktree's ``.git`` is a file, so we ask git, not the filesystem) and
    shallow (no deep scan into ``node_modules`` etc).

    A candidate counts only if ``git rev-parse --show-toplevel`` equals the
    candidate itself; that rejects subdirectories of a repo rooted higher up
    (so a workspace that is itself one repo does not report every child).

    This remains the compatibility path when the host does not supply usable
    ``workspace_repos`` metadata.
    """
    candidates = [workspace]
    try:
        with os.scandir(workspace) as it:
            candidates += [e.path for e in it if e.is_dir()]
    except OSError:
        pass
    out: list[str] = []
    seen: set[str] = set()
    workspace_real = os.path.realpath(workspace)
    for cand in candidates:
        top = _git(cand, "rev-parse", "--show-toplevel")
        if not top:
            continue
        real = os.path.realpath(top)
        if real != os.path.realpath(cand):
            continue
        if ignore_submodules and real != workspace_real and _is_submodule_checkout(cand):
            continue
        if real in seen:
            continue
        seen.add(real)
        out.append(cand)
    return out


def _identify(
    path: str, trusted: dict[str, GitHubHost], branch_override: str | None = None
) -> tuple[str | None, str | None, CheckoutKey | None]:
    """Resolve the trusted host, repo and key, preferring the session branch.

    A non-GitHub origin is a benign skip; a known repo on detached HEAD has no
    branch key to query. Discovery-only checkouts read their branch from Git.
    """
    remote = _git(path, "remote", "get-url", "origin")
    owner_repo = parse_owner_repo(remote, trusted) if remote else None
    if owner_repo is None:
        return None, None, None
    host, owner, repo = owner_repo
    branch = branch_override or _git(path, "rev-parse", "--abbrev-ref", "HEAD")
    if not branch or branch == "HEAD":
        return host.name, f"{owner}/{repo}", None
    return host.name, f"{owner}/{repo}", (host.name, owner, repo, branch)


def _remote_repos(path: str, trusted: dict[str, GitHubHost], host: str | None) -> list[tuple[str, str]]:
    """Destinations this checkout may target: its configured GitHub remotes.

    Read per checkout, not per session or origin: two worktrees of the same
    origin can declare different remotes. ``_resolve_checkouts`` unions the
    reads only across checkouts that share a query key (same origin and
    branch), which are one query identity anyway; a list shared beyond that
    key would search destinations another checkout never configured.

    Uses this module's timed ``_git`` rather than ``gitctx``'s: a checkout on a
    stalled network mount or holding a git lock would otherwise block a
    ``GIT_WORKERS`` thread with no bound and stall the whole refresh tick, which
    is exactly what the fail-soft identity helpers exist to prevent. A failure
    degrades to ``[]``, and ``lookup.repositories`` then falls back to origin.
    """
    names = _git(path, "remote")
    out: list[tuple[str, str]] = []
    for name in sorted((names or "").split(), key=lambda n: (n != "origin", n)):
        url = _git(path, "remote", "get-url", name)
        repo = parse_owner_repo(url, trusted) if url else None
        if repo is not None and repo[0].name == host and repo[1:] not in out:
            out.append(repo[1:])
    return out


def _suggested_pull(session: dict[str, Any]) -> CheckoutKey | None:
    """The pull request a Session was started for, as a number-only checkout key.

    `sessions.list` carries the suggestion a Session came from, with the source
    the host stamped when it claimed the link. Only this plugin's own items are
    read: another provider's URL, or one that is not a github.com pull request,
    says nothing about a PR here. The key's branch is the ``pr-<n>`` spelling the
    numbered lookup already understands, so the resolution below is the same one
    a checkout named after its PR gets.
    """
    suggestion = session.get("suggestion")
    if not isinstance(suggestion, dict) or suggestion.get("provider_id") != SUGGESTION_PROVIDER_ID:
        return None
    url = suggestion.get("source_url")
    match = PULL_URL_RE.match(url) if isinstance(url, str) else None
    if match is None:
        return None
    owner, repo, number = match.groups()
    return ("github.com", owner, repo, f"pr-{number}")


def _session_checkouts(session: dict[str, Any], *, ignore_submodules: bool) -> list[tuple[str, str | None]]:
    """Return checkout/branch pairs, preferring usable host metadata. A ``None`` branch means "read live HEAD"."""
    workspace_repos = session.get("workspace_repos")
    if isinstance(workspace_repos, list) and workspace_repos:
        checkouts: list[tuple[str, str | None]] = []
        seen: set[tuple[str, str | None]] = set()
        for repo in workspace_repos:
            if not isinstance(repo, dict) or not isinstance(repo.get("source_path"), str) or not repo["source_path"]:
                continue
            # A host that sends ``worktree_path`` names the checkout the session works in: read its live
            # branch (the stored one is the branch at workspace creation). Older hosts keep the stored branch.
            worktree = repo.get("worktree_path")
            if isinstance(worktree, str) and worktree:
                checkout, branch = worktree, None
            else:
                checkout, branch = repo["source_path"], repo.get("branch")
                if not isinstance(branch, str) or not branch:
                    continue
            top = _git(checkout, "rev-parse", "--show-toplevel")
            if not top or os.path.realpath(top) != os.path.realpath(checkout):
                continue
            key = (os.path.realpath(checkout), branch)
            if key not in seen:
                seen.add(key)
                checkouts.append((checkout, branch))
        if checkouts:
            return checkouts
    path = session.get("project_path")
    if not (isinstance(path, str) and path):
        return []
    return [(checkout, None) for checkout in discover_checkouts(path, ignore_submodules=ignore_submodules)]


def _trim(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Basic REST pulls, retaining their actual head identity."""
    return [lookup.trim_pull(pr) for pr in raw if isinstance(pr, dict)]


def _stack_pull(raw: dict[str, Any], owner: str, repo: str, *, web_base: str) -> dict[str, Any] | None:
    """Trim one full REST PR response for stack navigation and readiness."""
    number = raw.get("number")
    head = raw.get("head")
    base = raw.get("base")
    mergeable_state = raw.get("mergeable_state")
    if not isinstance(number, int) or isinstance(number, bool):
        return None
    return {
        "number": number,
        "url": raw.get("html_url") or f"{web_base}/{owner}/{repo}/pull/{number}",
        "title": raw.get("title") or "",
        "state": raw.get("state"),
        "draft": bool(raw.get("draft")),
        "merged": raw.get("merged_at") is not None,
        "mergeable_state": mergeable_state if isinstance(mergeable_state, str) else None,
        "head": (head.get("ref") if isinstance(head, dict) else None),
        "base": (base.get("ref") if isinstance(base, dict) else None),
    }


def _stack_for_number(response: list[Any], number: int) -> dict[str, Any] | None:
    return next(
        (
            item
            for item in response
            if isinstance(item, dict)
            and isinstance(item.get("pull_requests"), list)
            and any(isinstance(member, dict) and member.get("number") == number for member in item["pull_requests"])
        ),
        None,
    )


def _fetch_stack_members(client: GitHubClient, key: RepoKey, members: Any) -> list[dict[str, Any]] | None:
    if not isinstance(members, list) or not members:
        return None
    pulls: list[dict[str, Any]] = []
    for member in members:
        if not isinstance(member, dict):
            return None
        number = member.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            return None
        raw = client.get_json(
            f"/repos/{key[1]}/{key[2]}/pulls/{number}",
            api_version=STACK_API_VERSION,
        )
        if not isinstance(raw, dict):
            return None
        trimmed = _stack_pull(raw, key[1], key[2], web_base=client.host.web_base)
        if trimmed is None:
            return None
        pulls.append(trimmed)
    return pulls


def _cache_stack(key: StackCacheKey, pulls: list[dict[str, Any]], fetched_at: float) -> None:
    member_numbers = {pull["number"] for pull in pulls}
    with _cache_lock:
        previous = _stack_cache.get(key)
        previous_pulls = previous.get("pulls") if previous is not None else None
        if isinstance(previous_pulls, list):
            for member in previous_pulls:
                old_key = (*key[:3], member["number"])
                entry = _stack_cache.get(old_key)
                if (
                    member["number"] not in member_numbers
                    and entry is not None
                    and entry.get("pulls") is previous_pulls
                ):
                    del _stack_cache[old_key]

        entry = {
            "pulls": pulls,
            "fetched_at": fetched_at,
            "retry_at": 0.0,
            "ttl": STACK_CACHE_TTL,
            "stale": False,
        }
        if pulls:
            for pull in pulls:
                pull_key = (*key[:3], pull["number"])
                _stack_cache[pull_key] = entry
        else:
            _stack_cache[key] = entry


def _stale_stack(
    cache_key: StackCacheKey,
    cached: dict[str, Any] | None,
    now: float,
) -> list[dict[str, Any]] | None:
    if cached is None:
        with _cache_lock:
            cached = _stack_cache.setdefault(
                cache_key,
                {
                    "pulls": None,
                    "fetched_at": 0.0,
                    "retry_at": now + STACK_CACHE_TTL,
                    "ttl": STACK_CACHE_TTL,
                    "stale": False,
                },
            )
    pulls = cached["pulls"]
    with _cache_lock:
        cached["retry_at"] = now + STACK_CACHE_TTL
        if pulls is not None:
            cached["stale"] = True
            for member in pulls:
                member_key = (*cache_key[:3], member["number"])
                entry = _stack_cache.get(member_key)
                if entry is not None and entry.get("pulls") is pulls:
                    entry["retry_at"] = now + STACK_CACHE_TTL
                    entry["stale"] = True
    return pulls


def _fetch_stack_with_state(
    client: GitHubClient,
    key: RepoKey,
    number: int,
    *,
    force: bool = False,
) -> tuple[list[dict[str, Any]] | None, bool]:
    """Return stack data and whether it is stale fallback data."""
    cache_key: StackCacheKey = (*key[:3], number)
    now = time.monotonic()
    with _cache_lock:
        cached = _stack_cache.get(cache_key)
    shortcut = _stack_cache_shortcut(cache_key, cached, now)
    if shortcut is not None:
        return shortcut
    if cached is not None and not force and now - cached["fetched_at"] < cached.get("ttl", STACK_CACHE_TTL):
        return cached["pulls"], False

    try:
        pulls = _fetch_stack_response(client, key, number)
    except RateLimitedError:
        _set_stack_backoff(now, host=key[0])
        pulls = None
    except _UnsupportedStackEndpointError:
        with _cache_lock:
            _stack_unsupported[key[:3]] = now + STACK_UNSUPPORTED_TTL
        pulls = None
    except GitHubError:
        pulls = None
    if pulls is None:
        stale_pulls = _stale_stack(cache_key, cached, now)
        return stale_pulls, stale_pulls is not None
    _cache_stack(cache_key, pulls, now)
    return pulls, False


def _stack_cache_is_stale(cached: dict[str, Any], now: float) -> bool:
    return cached.get("stale", False) or now - cached["fetched_at"] >= cached.get("ttl", STACK_CACHE_TTL)


def _stack_cache_result(cached: dict[str, Any] | None, now: float) -> tuple[list[dict[str, Any]] | None, bool]:
    if cached is None:
        return None, False
    pulls = cached["pulls"]
    return pulls, pulls is not None and _stack_cache_is_stale(cached, now)


def _stack_cache_shortcut(
    cache_key: StackCacheKey,
    cached: dict[str, Any] | None,
    now: float,
) -> tuple[list[dict[str, Any]] | None, bool] | None:
    repo_key = cache_key[:3]
    with _cache_lock:
        blocked = now < _backoff[cache_key[0]]["rest"]["until"] or now < _stack_backoff[cache_key[0]]
        unsupported_until = _stack_unsupported.get(repo_key)
        if unsupported_until is not None and unsupported_until <= now:
            del _stack_unsupported[repo_key]
            unsupported_until = None
    if blocked:
        return _stack_cache_result(cached, now)
    if unsupported_until is not None:
        if cached is not None and not _stack_cache_is_stale(cached, now):
            return cached["pulls"], False
        stale_pulls = _stale_stack(cache_key, cached, now)
        return stale_pulls, stale_pulls is not None
    if cached is not None and now < cached.get("retry_at", 0.0):
        return _stack_cache_result(cached, now)
    return None


def _set_stack_backoff(now: float, *, host: str) -> None:
    with _cache_lock:
        _stack_backoff[host] = max(_stack_backoff[host], now + STACK_RETRY_COOLDOWN)


def _fetch_stack_response(client: GitHubClient, key: RepoKey, number: int) -> list[dict[str, Any]] | None:
    try:
        response = client.get_json(
            f"/repos/{key[1]}/{key[2]}/stacks",
            {"pull_request": str(number)},
            api_version=STACK_API_VERSION,
        )
    except NotFoundError as exc:
        raise _UnsupportedStackEndpointError from exc
    if not isinstance(response, list):
        return None
    stack = _stack_for_number(response, number)
    if stack is None:
        return []
    return _fetch_stack_members(client, key, stack.get("pull_requests"))


def _fetch_stack(
    client: GitHubClient,
    key: RepoKey,
    number: int,
    *,
    force: bool = False,
) -> list[dict[str, Any]] | None:
    pulls, _stale = _fetch_stack_with_state(client, key, number, force=force)
    return pulls


def _attach_stack_members(
    stack: list[dict[str, Any]],
    pulls: list[dict[str, Any]],
    pulls_by_number: dict[int, dict[str, Any]],
) -> None:
    for member in stack:
        existing = pulls_by_number.get(member["number"])
        if existing is None:
            existing = dict(member, stack=stack, stack_only=True)
            pulls.append(existing)
            pulls_by_number[member["number"]] = existing
        else:
            existing["stack"] = stack
            existing["mergeable_state"] = member["mergeable_state"]


def _fetch_stack_for_pull(
    client: GitHubClient,
    key: RepoKey,
    pull: dict[str, Any],
    refreshed: set[StackCacheKey],
    *,
    force: bool,
) -> tuple[list[dict[str, Any]] | None, bool]:
    number = pull.get("number")
    if not isinstance(number, int) or isinstance(number, bool):
        return None, False
    cache_key = (*key[:3], number)
    stack, stale = _fetch_stack_with_state(
        client,
        key,
        number,
        force=force and cache_key not in refreshed,
    )
    if stack:
        refreshed.update((*key[:3], member["number"]) for member in stack)
    return stack, stale


def _attach_stack_for_pull(
    pull: dict[str, Any],
    stack: list[dict[str, Any]] | None,
    pulls: list[dict[str, Any]],
    pulls_by_number: dict[int, dict[str, Any]],
) -> None:
    if stack is None:
        return
    if not stack:
        pull["stack"] = []
        return
    _attach_stack_members(stack, pulls, pulls_by_number)


def _attach_stacks(
    client: GitHubClient,
    keys: list[RepoKey],
    results: dict[RepoKey, dict[str, Any]],
    *,
    force: bool,
) -> None:
    refreshed: set[StackCacheKey] = set()
    for key in keys:
        result = results.get(key)
        if not isinstance(result, dict):
            continue
        raw_pulls = result.get("pulls")
        if not isinstance(raw_pulls, list):
            continue
        pulls = [dict(pull) for pull in raw_pulls if isinstance(pull, dict)]
        result["pulls"] = pulls
        pulls_by_number = {
            pull["number"]: pull
            for pull in pulls
            if isinstance(pull, dict)
            and isinstance(pull.get("number"), int)
            and not isinstance(pull.get("number"), bool)
        }
        for pull in list(pulls):
            stack, stale = _fetch_stack_for_pull(client, key, pull, refreshed, force=force)
            if stale:
                result["_stale"] = True
            _attach_stack_for_pull(pull, stack, pulls, pulls_by_number)


def _reset_to_monotonic(reset_at: Any) -> float | None:
    """An ISO-8601 ``rateLimit.resetAt`` -> a ``time.monotonic`` deadline, or
    ``None`` when it is absent/unparseable/in the past. Capped so a skewed or
    far-future reset cannot wedge the worker."""
    if not isinstance(reset_at, str):
        return None
    try:
        ts = datetime.fromisoformat(reset_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    delta = (ts - datetime.now(timezone.utc)).total_seconds()
    if delta <= 0:
        return None
    return time.monotonic() + min(delta, MAX_BACKOFF_SECS)


def _set_backoff(api: str, reset_at: Any = None, *, host: str) -> None:
    """Arm one budget's backoff gate (``api`` is ``"rest"`` or ``"graphql"``).
    Prefers the GraphQL response's ``resetAt`` (so we wait exactly until the
    budget refills); falls back to a fixed window for the REST path, which has no
    usable reset.

    A fresh host window (both of its gates already expired) clears its ``notified``
    flag so the next user-initiated refresh announces it once; an overlapping trip
    of the same host's other budget never re-opens the notice. Re-arming an already-active
    gate only extends the deadline and upgrades ``reset_known``; it never shortens
    the wait or downgrades a real reset to the fallback (the fan-out calls this
    repeatedly per window)."""
    until = _reset_to_monotonic(reset_at)
    now = time.monotonic()
    new_until = until if until is not None else now + BACKOFF_SECS
    new_known = until is not None
    with _cache_lock:
        # Only this host's gates determine whether its notification window is new.
        if _active_backoff_locked(now, host=host) is None:
            _backoff[host]["notified"] = False
        gate = _backoff[host][api]
        if new_until > gate["until"]:  # arm or extend; never shorten
            gate["until"] = new_until
            gate["reset_known"] = new_known
        elif new_until == gate["until"]:
            gate["reset_known"] = gate["reset_known"] or new_known


_suggestion_scope = contextvars.ContextVar("suggestion_scope", default="github.com")


@contextlib.contextmanager
def suggestion_budget(login: str | None, peers: list[str]) -> Iterator[None]:
    """Route nested checks and discovery through this account's live gates."""
    scope = GitHubHost.dotcom().for_login(login).name
    before = _budget_observation(scope)
    handle = _suggestion_scope.set(scope)
    try:
        yield
    finally:
        _suggestion_scope.reset(handle)
        if peers:
            _sync_new_budget_observations([peers], scope, before)


def backoff_until(api: str) -> float:
    """Monotonic deadline of one budget's backoff gate on github.com (0 when idle). Shared
    with the suggestions provider so one rate-limit hit pauses every GitHub caller."""
    with _cache_lock:
        return float(_backoff[_suggestion_scope.get()][api]["until"])


def arm_backoff(api: str, reset_at: Any = None) -> None:
    """Public face of ``_set_backoff`` for callers outside this module (github.com only)."""
    _set_backoff(api, reset_at, host=_suggestion_scope.get())


def note_graphql_rate_limit(rate_info: dict[str, Any]) -> None:
    """Record a ``rateLimit`` payload from a query that is not per-repo (the
    suggestions searches), so budget-pressure pacing sees that spend too."""
    _observe_rate_limit(rate_info, host=_suggestion_scope.get(), kind="suggestions", repo="-", aliases=1)


def arm_if_graphql_rate_limited(envelope: dict[str, Any]) -> bool:
    """Arm the GraphQL gate from a 200 envelope carrying a ``RATE_LIMITED`` error,
    using its ``resetAt``; ``True`` when it was rate limited."""
    if not _graphql_rate_limited(envelope):
        return False
    _set_backoff(
        "graphql", ((envelope.get("data") or {}).get("rateLimit") or {}).get("resetAt"), host=_suggestion_scope.get()
    )
    return True


def checkout_repo(path: str) -> str | None:
    """``owner/name`` of a checkout's github.com origin, or ``None``."""
    remote = _git(path, "remote", "get-url", "origin")
    owner_repo = parse_owner_repo(remote, {"github.com": GitHubHost.dotcom()}) if remote else None
    return f"{owner_repo[1]}/{owner_repo[2]}" if owner_repo else None


def _active_backoff_locked(now: float, *, host: str) -> dict[str, Any] | None:
    """The active gate that stays limited LONGEST (the point the whole plugin is
    clear again), as ``{"seconds", "reset_known", "budget"}``, or ``None`` when
    neither budget is backed off. ``budget`` is ``"mixed"`` when both are active.
    Caller must hold ``_cache_lock``. ``reset_known`` is that one gate's flag, not
    an OR: a known 20s GraphQL reset behind an unknown 60s REST fallback is still
    an unknown overall clear time."""
    active = [(k, _backoff[host][k]) for k in _BACKOFF_KINDS if now < _backoff[host][k]["until"]]
    if not active:
        return None
    _kind, gate = max(active, key=lambda item: item[1]["until"])
    budget = active[0][0] if len(active) == 1 else "mixed"
    return {"seconds": gate["until"] - now, "reset_known": bool(gate["reset_known"]), "budget": budget}


def _all_backoff_locked(now: float) -> dict[str, Any] | None:
    active = [(host, status) for host in _backoff if (status := _active_backoff_locked(now, host=host)) is not None]
    if not active:
        return None
    host, status = max(active, key=lambda item: item[1]["seconds"])
    return {
        **status,
        **({"host": scope_label(host)} if len(active) == 1 else {"hosts": sorted(scope_label(h) for h, _ in active)}),
    }


def _rate_limit_status() -> dict[str, Any] | None:
    """Non-consuming snapshot of the current backoff, for the always-on pane note
    (#62). Unlike ``_consume_rate_limit_notice`` this never touches ``notified``,
    so the background pane can reflect the degraded state without spending the
    forced-refresh toast's one-shot."""
    with _cache_lock:
        return _all_backoff_locked(time.monotonic())


def _consume_rate_limit_notice() -> dict[str, Any] | None:
    """Claim one unannounced host window, preferring the longest remaining wait.

    Only the announced host is marked notified. Other hosts remain eligible on
    a later forced refresh; background refreshes never consume these notices.
    """
    now = time.monotonic()
    with _cache_lock:
        active = [
            (host, status)
            for host in sorted(_backoff)
            if not _backoff[host]["notified"] and (status := _active_backoff_locked(now, host=host)) is not None
        ]
        if not active:
            return None
        host, status = max(active, key=lambda item: item[1]["seconds"])
        _backoff[host]["notified"] = True
        return {**status, "host": scope_label(host)}


def _forced_rate_limit_notice(*, force: bool) -> dict[str, Any]:
    """The ``rate_limit_notice`` snapshot fragment for a forced refresh: a single
    ``{"rate_limit_notice": {...}}`` when a backoff is active and unannounced,
    else ``{}``. Background refreshes (``force=False``) never announce."""
    if not force:
        return {}
    notice = _consume_rate_limit_notice()
    return {"rate_limit_notice": notice} if notice is not None else {}


def _probe_extra_pages(
    client: GitHubClient, path: str, params: dict[str, str], items: list[dict[str, Any]], page_size: int
) -> tuple[bool, bool]:
    """Follow the pages a full first page implies, extending ``items`` in place.

    Returns ``(single_page, fresh)``. ``single_page`` is True only when the FIRST
    page came back short, which is GitHub saying there is no second one, so that
    page's ETag validates the whole result. Any extra page read, however short it
    turns out, means one ETag cannot cover the result: a later page can change
    without page one's ETag moving. ``fresh`` is False when a later page failed
    (a rate limit also arms the REST gate) or the page bound ran out with more
    still pending: a partial list is not this tick's census.
    """
    if len(items) < page_size:
        return True, True
    for page in range(2, lookup.MAX_PULL_PAGES + 1):
        try:
            batch = client.get_json(path, {**params, "page": str(page)})
        except RateLimitedError:
            _set_backoff("rest", host=client.host.name)
            return False, False
        except GitHubError:
            return False, False
        if not isinstance(batch, list):
            return False, False
        items.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < page_size:
            return False, True
    return False, False


def _rest_probe(client: GitHubClient, key: RepoKey) -> tuple[bool, list[dict[str, Any]], bool]:
    """Cheap REST conditional check for one ``(host, owner, repo, branch)``: returns
    ``(changed, pulls, fresh)`` where ``changed`` is ``False`` on a ``304`` (the
    open-PR list is unchanged, the request was free against the primary limit).
    A ``304`` is still fresh for the basic REST representation, and a paginated
    result (which no single ETag can validate) reports the same answer by
    comparing its open-PR set with the cached one. Uses the ETag cache and honors
    the backoff gate; a blocked or rate-limited probe with a cached value reports
    ``fresh=False`` because it serves stale fallback, and only raises
    ``GitHubError`` when there is nothing to fall back on."""
    host, owner, repo, branch, head_owner, _ = key
    with _cache_lock:
        cached = _etag_cache.get(key)
        blocked = time.monotonic() < _backoff[host]["rest"]["until"]
    if blocked:
        if cached is not None:
            return False, cached["pulls"], False
        raise RateLimitedError(client.host)
    etag = cached["etag"] if cached else None
    page_size = 100
    params = {"state": "open", "head": f"{head_owner}:{branch}", "per_page": str(page_size)}
    try:
        status, new_etag, raw = client.get_json_conditional(f"/repos/{owner}/{repo}/pulls", params, etag)
    except RateLimitedError:
        _set_backoff("rest", host=host)
        if cached is not None:
            return False, cached["pulls"], False
        raise
    if status == 304 and cached is not None:
        return False, cached["pulls"], True
    items = [pr for pr in raw or [] if isinstance(pr, dict)]
    # ``head=owner:branch`` matches that branch in EVERY repository the owner
    # has, so another checkout's PRs can fill the first page and hide this one
    # (#130 review). A full page means later pages may exist, and those can
    # change without page one's ETag moving, so they are read unconditionally
    # and the result then stores no ETag.
    single_page, fresh = _probe_extra_pages(client, f"/repos/{owner}/{repo}/pulls", params, items, page_size)
    pulls = _trim([pr for pr in items if lookup.matches_head(pr.get("head"), key[1:])])
    if not fresh:
        # A partial census must not become the cached list: an owned PR past the
        # failed page would vanish from every later fallback. Serve the last
        # complete list, or this tick's partial one flagged stale, and leave the
        # cache alone.
        return (False, cached["pulls"], False) if cached is not None else (True, pulls, False)
    with _cache_lock:
        _etag_cache[key] = {"etag": new_etag if single_page else None, "pulls": pulls}
    if single_page:
        return True, pulls, True
    # A multi-page result stores no ETag, so derive the answer a 304 would have
    # given: unchanged exactly when this tick's open-PR set matches the cached
    # one. Without it every paginated key would look changed on every tick and
    # re-spend the full query.
    before = {p.get("url") for p in cached["pulls"]} if cached is not None else None
    return before != {p.get("url") for p in pulls}, pulls, True


def _fetch_key(client: GitHubClient, key: RepoKey) -> tuple[list[dict[str, Any]], bool]:
    """Open PRs for one ``(host, owner, repo, branch)`` via the basic REST path (no
    token). The conditional probe is the whole job here; the change flag only
    matters on the token path, which gates GraphQL on it."""
    _, pulls, fresh = _rest_probe(client, key)
    return pulls, fresh


def _probe_all(
    client: GitHubClient, keys: list[RepoKey]
) -> dict[RepoKey, tuple[bool, list[dict[str, Any]], bool] | GitHubError]:
    """Run the REST conditional probe for every key on a small bounded pool
    (#70). The probes are independent per key; the ETag cache and the backoff
    gates are lock-guarded, and a rate-limit trip mid-pool arms the shared gate
    so the remaining probes fall back to cache without further requests. A
    per-key ``GitHubError`` is returned as a value so the caller keeps its
    fail-soft per-key handling."""

    def probe(key: RepoKey) -> tuple[bool, list[dict[str, Any]], bool] | GitHubError:
        try:
            return _rest_probe(client, key)
        except GitHubError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=REST_PROBE_WORKERS) as pool:
        return dict(zip(keys, pool.map(probe, keys), strict=True))


def _fetch_one_basic(client: GitHubClient, key: RepoKey) -> dict[str, Any]:
    """Fail-soft no-token result for one key: a typed error or any surprise
    becomes an error entry for that key, never aborting the whole refresh."""
    try:
        pulls, fresh = _fetch_key(client, key)
        return _pulls_result(pulls, fresh=fresh, stale=not fresh)
    except GitHubError as exc:
        return _error_entry(exc)
    except Exception as exc:  # noqa: BLE001 - fail-soft per repo, never abort the refresh
        return {"error": {"kind": "internal", "hint": f"refresh failed: {exc}"}, "_fresh": False, "_stale": True}


def _graphql_rate_limited(data: dict[str, Any]) -> bool:
    """GitHub signals a GraphQL secondary rate limit as a 200 carrying an error
    of type ``RATE_LIMITED`` (not an HTTP 4xx), so detect it in the envelope."""
    errors = data.get("errors")
    return isinstance(errors, list) and any(isinstance(e, dict) and e.get("type") == "RATE_LIMITED" for e in errors)


def _error_entry(exc: GitHubError) -> dict[str, Any]:
    """A typed error rendered as the per-key result fragment the UI mapper reads."""
    return {"error": {"kind": exc.kind, "hint": str(exc)}, "_fresh": False, "_stale": True}


def _rich_cache_key(key: RepoKey, *, flags: _NormalizeFlags) -> RichCacheKey:
    return (*key, flags.required_checks_only, flags.ignore_bot_approval_recommendations)


def _is_active(pulls: list[dict[str, Any]]) -> bool:
    """A branch is ACTIVE when a non-merged PR has running CI or is in a merge
    queue. Those transitions can happen without the REST pull-list ETag changing,
    so they earn the shorter staleness ceiling."""
    for pull in pulls:
        if pull.get("merged"):
            continue
        if pull.get("merge_queue") is not None:
            return True
        checks = pull.get("checks")
        if not isinstance(checks, dict):
            continue
        if checks.get("state") in ("running", "queued"):
            return True
        if any(isinstance(run, dict) and run.get("state") in ("running", "queued") for run in checks.get("runs") or []):
            return True
    return False


def _observe_rate_limit(rate_info: dict[str, Any], *, host: str, kind: str, repo: str, aliases: int) -> None:
    """Record a query's ``rateLimit`` payload: log the spend (the #69 telemetry
    gap; ``cost`` used to be selected and thrown away) and remember ``remaining``
    for budget-pressure pacing, valid until the window resets."""
    cost = rate_info.get("cost")
    remaining = rate_info.get("remaining")
    _LOG.info(
        "graphql host=%s kind=%s repo=%s aliases=%d cost=%s remaining=%s", host, kind, repo, aliases, cost, remaining
    )
    if not isinstance(remaining, int):
        return
    with _cache_lock:
        _graphql_budget[host]["remaining"] = remaining
        _graphql_budget[host]["valid_until"] = _reset_to_monotonic(rate_info.get("resetAt"))


def _budget_multiplier(now: float, *, host: str) -> float:
    """Ceiling stretch under budget pressure: ``BUDGET_PRESSURE_MULTIPLIER`` when
    the last-seen GraphQL ``remaining`` (still within its window) is low, else 1.
    An observation whose window has reset is discarded; the budget refilled."""
    with _cache_lock:
        remaining = _graphql_budget[host]["remaining"]
        valid_until = _graphql_budget[host]["valid_until"]
        if remaining is None:
            return 1.0
        if valid_until is not None and now >= valid_until:
            _graphql_budget[host]["remaining"] = None
            _graphql_budget[host]["valid_until"] = None
            return 1.0
    return BUDGET_PRESSURE_MULTIPLIER if remaining < BUDGET_PRESSURE_REMAINING else 1.0


def _digest_stale(rich: dict[str, Any], now: float, *, host: str) -> bool:
    """Whether the cached rich result wants digest revalidation: aged past the
    short active ceiling (#26) or the 300s one since it was last fetched OR
    digest-validated, stretched under budget pressure."""
    ceiling = GRAPHQL_ACTIVE_DIGEST_STALE if _is_active(rich["pulls"]) else GRAPHQL_DIGEST_STALE
    validated = rich.get("validated_at", rich["fetched_at"])
    return (now - validated) >= ceiling * _budget_multiplier(now, host=host)


def _full_stale(rich: dict[str, Any], now: float, *, host: str) -> bool:
    """Whether the cached rich result is past the HARD full-fetch ceiling: only a
    real full query resets this clock, so digest false negatives (fields the
    signature cannot see) are bounded rather than permanent."""
    ceiling = GRAPHQL_ACTIVE_FULL_MAX_STALE if _is_active(rich["pulls"]) else GRAPHQL_FULL_MAX_STALE
    return (now - rich["fetched_at"]) >= ceiling * _budget_multiplier(now, host=host)


def _error_aliases(data: dict[str, Any]) -> set[str]:
    """Aliases (``b0``/``b1``/...) named in a GraphQL ``errors[].path`` so a
    field-level failure is attributed to its own branch, not the whole group.
    Errors with no usable path (e.g. a global RATE_LIMITED) name nothing here and
    are handled by the budget/backoff check instead."""
    out: set[str] = set()
    for err in data.get("errors") or []:
        if not isinstance(err, dict):
            continue
        path = err.get("path")
        if isinstance(path, list) and len(path) >= 2 and path[0] == "repository" and isinstance(path[1], str):
            out.add(path[1])
    return out


def _head_names_a_repository(head: Any) -> bool:
    """Whether a head carries a readable repository identity to judge ownership by."""
    repo = head.get("repo") if isinstance(head, dict) else None
    if not isinstance(repo, dict):
        return False
    owner = repo.get("owner")
    return bool(repo.get("name")) and isinstance(owner, dict) and bool(owner.get("login"))


def _paginate_threads(client: GitHubClient, pull_node: dict[str, Any]) -> bool:
    """When a PR's first reviewThreads page did not cover them all (#28), fetch
    the rest by the node id and append the raw thread nodes onto ``pull_node`` IN
    PLACE, so the normalizer counts every unresolved comment. Bounded by
    ``MAX_REVIEW_THREADS`` and fail-soft: any error keeps the first page rather
    than blanking comments (the next refresh retries the tail).

    Returns False for a failed, errored, or unreadable tail, which the caller
    publishes as stale."""
    host = client.host.name
    threads = pull_node.get("reviewThreads")
    node_id = pull_node.get("id")
    if not isinstance(threads, dict) or not isinstance(node_id, str) or not isinstance(threads.get("nodes"), list):
        return True
    nodes = threads["nodes"]
    page = threads.get("pageInfo") or {}
    cursor = page.get("endCursor")
    whole_pages = True
    try:
        while page.get("hasNextPage") and isinstance(cursor, str) and len(nodes) < MAX_REVIEW_THREADS:
            with _cache_lock:
                if time.monotonic() < _backoff[host]["graphql"]["until"]:
                    return False  # the GraphQL gate tripped (e.g. the batched query armed it); stop here
            data = client.post_graphql(graphql.THREADS_PAGE_QUERY, {"id": node_id, "cursor": cursor})
            _observe_rate_limit(
                ((data.get("data") or {}).get("rateLimit") or {}), host=host, kind="threads", repo="-", aliases=1
            )
            if _graphql_rate_limited(data):
                _set_backoff("graphql", ((data.get("data") or {}).get("rateLimit") or {}).get("resetAt"), host=host)
                return False
            conn = ((data.get("data") or {}).get("node") or {}).get("reviewThreads") or {}
            more = [n for n in (conn.get("nodes") or []) if isinstance(n, dict)]
            if not more:
                return False
            nodes.extend(more[: MAX_REVIEW_THREADS - len(nodes)])  # never overshoot the cap on a full last page
            if data.get("errors"):
                # The usable nodes stay on the pull and later pages are still
                # worth reading, but a field error here makes the whole answer
                # partial even when the remaining pages arrive.
                whole_pages = False
            page = conn.get("pageInfo") or {}
            cursor = page.get("endCursor")
    except (RateLimitedError, GitHubError) as exc:
        if isinstance(exc, RateLimitedError):
            _set_backoff("graphql", host=host)
        return False
    # Below the cap, only ``hasNextPage: false`` ends the connection: a field
    # error can null ``pageInfo``, and a pending page can lack a usable cursor.
    return whole_pages and (len(nodes) >= MAX_REVIEW_THREADS or page.get("hasNextPage") is False)


def _paginate_all_threads(client: GitHubClient, conn: dict[str, Any]) -> bool:
    """Read the review-thread pages for each PR on a page.

    ``False`` means at least one PR's thread read failed, so the unresolved
    counts on this page cannot be published as current.
    """
    complete = True
    for node in conn.get("nodes") or []:
        if isinstance(node, dict) and not _paginate_threads(client, node):
            complete = False
    return complete


def _same_pull_set(basic: list[dict[str, Any]], rich: dict[str, Any] | None) -> bool:
    """Whether the REST probe's current open-PR set equals the set of OPEN
    pulls the cached rich entry was built from. The rich entry is only safe to
    serve while they agree: a differing set means a PR opened or closed since,
    and the rich list would hide the new one or resurrect the closed one.

    The rich query also returns MERGED pulls (the pane renders them), so they
    are excluded here: they are absent from the basic list by construction and
    would otherwise never match, withholding a rich result that is still
    correct for every open PR."""
    if rich is None:
        return False
    open_rich = [pr for pr in rich.get("pulls") or [] if not pr.get("merged")]
    return {pr.get("url") for pr in basic} == {pr.get("url") for pr in open_rich}


def _fallback_pulls(pending: dict[str, Any]) -> dict[str, Any]:
    """Per-key result when GraphQL could not produce fresh data: the last-good
    rich cache if present, else the basic REST open-PR pulls. Never an error and
    never accidentally empty, preserving the fail-soft per-key contract.

    When the probe's open-PR set disagrees with the set the rich entry was built
    from (#33: a PR closed, #62: a PR opened), the cached rich result is
    structurally stale, so serve the fresh basic REST pulls instead. Those lack
    the rich CI/review fields but reflect the current PR set; the next
    successful GraphQL tick restores the rich shape. Without this, a GraphQL
    rate limit can hide a PR that REST already discovered.

    ``changed`` alone does not withhold the rich data: it is True on nearly
    every single-page REST 200 (the ETag flips), and dropping rich CI/review
    fields during a cooldown when the open-PR URL set is unchanged only degrades
    the UI. The rich entry itself is kept either way, so a later probe error
    still falls back to it rather than a typed error."""
    rich = pending["rich"]
    basic = pending["basic"]
    if rich is not None and _same_pull_set(basic, rich):
        return _pulls_result(rich["pulls"], fresh=False, stale=True)
    return _pulls_result(basic, fresh=False, stale=True)


def _chunk_fallback(
    chunk: list[RepoKey],
    pending: dict[RepoKey, dict[str, Any]],
    out: dict[RepoKey, dict[str, Any]],
) -> None:
    """Fall back every key in a chunk (blocked gate or a whole-query failure)."""
    for key in chunk:
        out[key] = _fallback_pulls(pending[key])


def _error_summary(data: dict[str, Any]) -> str:
    """Truncated join of a GraphQL ``errors`` list's messages for diagnostics.
    Messages only: never variables, headers, or tokens."""
    messages = [str(err.get("message")) for err in data.get("errors") or [] if isinstance(err, dict)]
    return "; ".join(messages)[:300]


def _arm_retry_cooldown(
    keys: list[RepoKey], pending: dict[RepoKey, dict[str, Any]], now: float, *, reason: str
) -> None:
    """Cooldown the failed keys' next attempt after a NON-rate failure (#69/#71),
    keyed by ``cache_key`` so it holds whether or not a rich cache exists (a cold
    key that keeps failing its full query, a digest that keeps failing) and
    covers both tiers. A rate-limit trip is handled by the shared backoff gate
    instead and never lands here. ``reason`` is logged so a cooldown is diagnosable."""
    cache_keys = [pending[key]["cache_key"] for key in keys]
    _LOG.warning(
        "graphql retry cooldown armed reason=%s seconds=%.0f keys=%s", reason, GRAPHQL_RETRY_COOLDOWN, cache_keys
    )
    with _cache_lock:
        for cache_key in cache_keys:
            _retry_cooldown[cache_key] = now + GRAPHQL_RETRY_COOLDOWN


def _resolve_null_repository(
    chunk: list[RepoKey],
    pending: dict[RepoKey, dict[str, Any]],
    data: dict[str, Any],
    out: dict[RepoKey, dict[str, Any]],
) -> None:
    """Per-key result when the batched response carried no ``repository``: prefer
    the last-good rich cache (unless REST saw the list change, #33, in which case
    serve the fresh basic pulls); a GraphQL error with no cache degrades to the
    basic REST pulls (never blanks a PR over a transient failure); a genuinely
    null repo (no errors) is an empty result, matching the prior single-key
    behavior."""
    errored = bool(data.get("errors"))
    if errored:
        # A repo-level error (renamed/deleted repo, transient server error) would
        # otherwise re-fire the full query every tick; cool the chunk down (#71).
        _arm_retry_cooldown(
            chunk, pending, time.monotonic(), reason=f"full query null repository errors={_error_summary(data)}"
        )
    for key in chunk:
        rich = pending[key]["rich"]
        if rich is not None:
            out[key] = _fallback_pulls(pending[key])
        elif errored:
            out[key] = _pulls_result(pending[key]["basic"], fresh=False, stale=True)
        else:
            out[key] = _pulls_result([], fresh=True)


def _fetch_details(
    client: GitHubClient, owner: str, repo: str, numbers: set[Any], key: RepoKey
) -> tuple[list[dict[str, Any]], set[Any]]:
    """Fetch the rich node for each owned PR the bounded branch page omitted.

    Bounded by what discovery or the REST probe already proved belongs to this
    checkout, so this is normally empty or a single PR. Returns
    ``(found, unresolved)``: the rich nodes fetched, plus every number the fetch
    could not resolve (a failed request, a rate-limit stop, or a response
    missing the node). A failed fetch must not silently drop an owned OPEN PR
    from this tick's result: the caller reports truncation on ``unresolved`` so
    the owner-scoped REST list (which still lists it) is served and no cache
    records the absence, while the chunk itself stays fail-soft.
    """
    found: list[dict[str, Any]] = []
    unresolved: set[Any] = set()
    ordered = sorted(n for n in numbers if isinstance(n, int))
    for index, number in enumerate(ordered):
        try:
            data = client.post_graphql(graphql.DETAIL_QUERY, {"owner": owner, "repo": repo, "number": number})
        except RateLimitedError:
            _set_backoff("graphql", host=client.host.name)
            unresolved.update(ordered[index:])
            break
        except GitHubError:
            unresolved.add(number)
            continue
        rate_info = (data.get("data") or {}).get("rateLimit") or {}
        _observe_rate_limit(rate_info, host=client.host.name, kind="detail", repo=f"{owner}/{repo}", aliases=1)
        if _graphql_rate_limited(data):
            _set_backoff("graphql", rate_info.get("resetAt"), host=client.host.name)
            unresolved.update(ordered[index:])
            break
        node = ((data.get("data") or {}).get("repository") or {}).get("pullRequest")
        if isinstance(node, dict) and lookup.matches_head(lookup.graphql_head(node), key[1:]):
            found.append(node)
        elif not isinstance(node, dict):
            # The PR the caller proved ours did not come back: an absence this
            # code cannot confirm, so report it rather than cache it.
            unresolved.add(number)
    return found, unresolved


def _pr_number(branch: str) -> int | None:
    """The pull request a checkout names when its branch is ``pr-<n>``."""
    match = NUMBERED_BRANCH_RE.match(branch)
    return int(match.group(1)) if match else None


@dataclass(frozen=True)
class _NumberedPull:
    """A pull resolved by number, plus the identity its stack enrichment needs."""

    result: dict[str, Any]
    stack_key: RepoKey | None  # None when the lookup failed and there is nothing to enrich


def _numbered_pulls(
    client: GitHubClient,
    key: CheckoutKey,
    *,
    flags: _NormalizeFlags,
    force: bool,
    require_own_head: bool = True,
) -> _NumberedPull | None:
    """Pulls for a ``pr-<n>`` checkout, resolved by number instead of branch name.

    A session started from a pull request suggestion, or checked out as
    ``pr-5058``, sits on a branch the PR does not have: the branch-keyed lookups
    (REST ``head=owner:branch``, GraphQL ``pullRequests(headRefName:)``) all come
    back empty, so the session reports "no open PR" while the PR is open and
    being worked on. The number in the name is authoritative, so it is fetched
    directly and normalised through the same path as any other pull.

    Returns ``None`` when there is nothing to add: a branch that is not
    ``pr-<n>``, or a number that is not a pull request of this checkout's own
    repository (the head is another repository, such as a fork). Everything the
    lookup could not confirm -- a gated budget, a failed request, a rate-limit
    stop -- is returned marked stale instead of being dropped, so displayed CI
    and review data keeps its provenance.

    ``require_own_head`` is what a branch name cannot prove and a suggestion link
    does not need: a session started to review someone else's pull request names a
    PR whose head is their fork, which is not this checkout's own repository.
    """
    number = _pr_number(key[3])
    if number is None:
        return None
    host, owner, repo = key[:3]
    cache_key = (
        host,
        f"{owner}/{repo}",
        number,
        flags.required_checks_only,
        flags.ignore_bot_approval_recommendations,
        require_own_head,
    )
    now = time.monotonic()
    with _cache_lock:
        cached = _numbered_pull_cache.get(cache_key)
        blocked = now < _backoff[host]["graphql"]["until"]
    if cached is not None and not force and now - cached["fetched_at"] < NUMBERED_PULL_TTL:
        return _numbered_result(cached)
    # A blocked gate, a failed request and a rate-limit stop all leave nothing new
    # to show: keep the last answer, marked stale so it cannot advance the
    # session's stamp, and hold the next attempt off for a full window. A miss (no
    # such pull, or a head in another repository) is an answer and is cached as
    # one, so an unresolved name is not re-queried on every tick either.
    entry = None if blocked else _numbered_entry(client, key, number, flags=flags, require_own_head=require_own_head)
    if entry is None:
        entry = {
            "pulls": cached["pulls"] if cached is not None else [],
            "stack_key": cached["stack_key"] if cached is not None else None,
            "stale": True,
        }
    entry["fetched_at"] = now
    with _cache_lock:
        _numbered_pull_cache[cache_key] = entry
    return _numbered_result(entry)


def _numbered_entry(
    client: GitHubClient,
    key: CheckoutKey,
    number: int,
    *,
    flags: _NormalizeFlags,
    require_own_head: bool = True,
) -> dict[str, Any] | None:
    """One by-number detail query, as the cache entry it proves.

    ``None`` means the host did not answer -- a transport failure, a gate, an
    execution error -- so the caller keeps whatever it last knew. An absent or
    fork-headed pull is a confirmed answer, not a failed one, so it is not stale.
    A usable pull that arrived with execution errors is: it is shown, but the
    fields an error may have nulled are not confirmed.
    """
    host, owner, repo = key[:3]
    try:
        data = client.post_graphql(graphql.DETAIL_QUERY, {"owner": owner, "repo": repo, "number": number})
    except GitHubError as exc:
        if isinstance(exc, RateLimitedError):
            _set_backoff("graphql", host=host)
        return None
    rate_info = (data.get("data") or {}).get("rateLimit") or {}
    _observe_rate_limit(rate_info, host=host, kind="detail", repo=f"{owner}/{repo}", aliases=1)
    if _graphql_rate_limited(data):
        # The envelope itself is the limit, so there is no answer to keep.
        _set_backoff("graphql", rate_info.get("resetAt"), host=host)
        return None
    remaining = rate_info.get("remaining")
    if isinstance(remaining, int) and remaining < RATELIMIT_FLOOR:
        # Budget pressure paces the *next* attempt; the answer this one already
        # paid for is still good. Returning here would throw away a real pull and
        # cache an empty entry for a cold key, which is the opposite of what the
        # full and digest tiers do with the same signal.
        _set_backoff("graphql", rate_info.get("resetAt"), host=host)
    repository = (data.get("data") or {}).get("repository")
    node = repository.get("pullRequest") if isinstance(repository, dict) else None
    if not isinstance(node, dict) and data.get("errors"):
        # A 200 carrying an execution error leaves a null where the pull should be.
        # That null is GitHub failing to answer, not GitHub stating the pull does
        # not exist, so it must not overwrite the last known pull. A response that
        # carries a usable pull alongside an error is accepted as partial data.
        _LOG.warning(
            "numbered pull query errored number=%s repo=%s errors=%s", number, f"{owner}/{repo}", _error_summary(data)
        )
        return None
    head = lookup.graphql_head(node) if isinstance(node, dict) else None
    # The number must name a PR whose head is this checkout's own repository: a
    # prefix of a fork's PR is not this checkout's PR, and the local branch name
    # says nothing about the head branch, so the ref half of the match is the
    # node's own. An absent PR and a foreign head are both confirmed misses. A link
    # owns nothing here -- it names its pull -- so none of this tests its answer.
    head_key = (owner, repo, str(head.get("ref") or ""), owner, repo) if head is not None else None
    if not isinstance(node, dict) or (
        require_own_head and (head_key is None or not lookup.matches_head(head, head_key))
    ):
        if require_own_head and isinstance(node, dict) and data.get("errors") and not _head_names_a_repository(head):
            # A field error can null ``headRepository`` on a node that did come
            # back. Without it ownership is unprovable, and recording that as a
            # confirmed miss would erase a pull we already know about and cache the
            # erasure for a full window. A null head repository with no error is a
            # real answer (the head fork is gone), and a head that survived an
            # unrelated field error still disproves ownership, so only the
            # unreadable shape is unresolved.
            return None
        return {"pulls": [], "stack_key": None, "stale": False}
    # Same thread tail the branch-keyed path loads before normalising, or a pull
    # with more than one page of review threads would silently drop the rest of
    # its unresolved comments simply because it was found by number.
    threads_complete = _paginate_threads(client, node)
    pulls = graphql.normalize_connection(
        {"nodes": [node], "pageInfo": {"hasNextPage": False, "endCursor": None}},
        required_checks_only=flags.required_checks_only,
        ignore_bot_approval_recommendations=flags.ignore_bot_approval_recommendations,
    )
    # An error can null a field normalisation turns into a verdict: a failed
    # ``reviewDecision`` is read as ``commented``/``waiting``, which is an absence
    # of data presented as an answer. The usable pull is still worth showing, so
    # keep it but publish it stale -- displayed, never claimed current.
    # A link-named pull may sit on a fork's branch, so its stack key would name the
    # wrong head: stacks are skipped rather than enriched from a guessed identity.
    return {
        "pulls": pulls,
        "stack_key": (host, *head_key) if require_own_head and head_key is not None else None,
        "stale": bool(data.get("errors")) or not threads_complete,
    }


def _last_numbered_pulls(
    key: CheckoutKey, *, flags: _NormalizeFlags, require_own_head: bool = False
) -> list[dict[str, Any]]:
    """The last pulls a by-number lookup cached for ``key``, without asking again.

    For the case where the lookup cannot run at all (no token): the record is real
    data the user was already shown, it just cannot be revalidated, so it is served
    marked stale rather than dropped from the row.
    """
    number = _pr_number(key[3])
    if number is None:
        return []
    cache_key = (
        key[0],
        f"{key[1]}/{key[2]}",
        number,
        flags.required_checks_only,
        flags.ignore_bot_approval_recommendations,
        require_own_head,
    )
    with _cache_lock:
        cached = _numbered_pull_cache.get(cache_key)
    return list(cached.get("pulls") or []) if cached is not None else []


def _numbered_result(entry: dict[str, Any]) -> _NumberedPull | None:
    """The entry as a per-checkout result, keeping its provenance.

    A confirmed miss adds nothing, so the branch lookups' answer stands. A failed
    lookup does add something even with no pulls to show: it publishes stale and
    empty, so an existing numbered pull cannot read as definitively absent while
    its own lookup never succeeded.
    """
    pulls = entry.get("pulls") or []
    stale = bool(entry.get("stale"))
    if not pulls and not stale:
        return None
    result = _pulls_result(pulls, fresh=not stale, stale=stale)
    if stale:
        # Named the same way an aggregated checkout names its cached pulls, so a
        # failed revalidation never passes for an answered lookup downstream.
        result["_cached_urls"] = {pull["url"] for pull in pulls if pull.get("url")}
    return _NumberedPull(result=result, stack_key=entry.get("stack_key"))


def _add_numbered_pulls(  # noqa: PLR0913 - one seam per caller: checkouts, their results and the identity rule
    client: GitHubClient,
    checkouts: list[CheckoutKey],
    out: dict[CheckoutKey, dict[str, Any]],
    *,
    flags: _NormalizeFlags,
    force: bool,
    require_own_head: bool = True,
) -> None:
    """Fill in the ``pr-<n>`` checkouts the branch-keyed lookups found nothing for.

    Only an empty result is filled: a checkout whose own branch already resolved
    a PR keeps it, so the number in a coincidental branch name can never replace
    a real branch match.
    """
    for key in checkouts:
        if out.get(key, {}).get("pulls"):
            continue
        found = _numbered_pulls(client, key, flags=flags, force=force, require_own_head=require_own_head)
        if found is None:
            continue
        # The branch keys were enriched by ``_attach_stacks`` before this ran, so
        # the pull discovered here gets the same treatment, or the pane would
        # silently omit a numbered checkout's stack map and readiness.
        if found.stack_key is not None:
            _attach_stacks(client, [found.stack_key], {found.stack_key: found.result}, force=force)
        # The branch-keyed lookup for this checkout may have failed, leaving an
        # error as its whole answer. Publishing the numbered result must not
        # silently clear that signal when the numbered lookup has nothing to show
        # either; with a pull in hand there is real data, so the old error goes.
        origin_error = out.get(key, {}).get("error")
        out[key] = found.result
        if origin_error is not None and not found.result.get("pulls"):
            out[key] = {**found.result, "error": origin_error}


def _needs_discovery(conn: dict[str, Any]) -> bool:
    """Whether a page could still hide this checkout's own PR past its bounds.

    ``hasNextPage: false`` is the server stating the page is final, so head
    filtering is the whole answer. Anything else (more pages pending, or no
    usable ``pageInfo``) needs identity discovery to decide ownership.
    """
    page_info = conn.get("pageInfo")
    return not (isinstance(page_info, dict) and page_info.get("hasNextPage") is False)


def _fresh_probe_connection(
    client: GitHubClient,
    key: RepoKey,
    conn: dict[str, Any],
    filtered: dict[str, Any],
    basic: list[dict[str, Any]],
) -> tuple[str | None, dict[str, Any]] | None:
    """Owned PRs for a crowded page, resolved from this tick's REST probe.

    Returns the resolved ``(reason, conn)`` pair, or ``None`` when the probe is
    not a usable census: the page shows an owned OPEN PR the probe does not
    list, so the two sources disagree and identity discovery has to arbitrate.
    A page whose owned OPEN PRs are all on the probe's list needs no lookup, and
    the PRs the probe lists but the page omitted are fetched by number.
    """
    page_nodes = [node for node in filtered.get("nodes") or [] if isinstance(node, dict)]
    page_numbers = {node.get("number") for node in page_nodes}
    rest_numbers = {pr.get("number") for pr in basic if isinstance(pr, dict)}
    page_open = {node.get("number") for node in page_nodes if node.get("state") == "OPEN"}
    if page_open - rest_numbers:
        return None
    missing = rest_numbers - page_numbers
    if not missing:
        return None, filtered
    details, unresolved = _fetch_details(client, key[1], key[2], missing, key)
    if unresolved:
        return TRUNCATION_TRANSIENT, filtered
    page_nodes.extend(details)
    return None, {
        **conn,
        "pageInfo": {"hasNextPage": False},
        "nodes": page_nodes,
        "detail_numbers": {node.get("number") for node in details},
    }


def _owned_connection(
    client: GitHubClient,
    key: RepoKey,
    conn: dict[str, Any],
    basic: list[dict[str, Any]],
    *,
    rest_fresh: bool,
) -> tuple[str | None, dict[str, Any]]:
    """Resolve one chunk's page down to the checkout's own PRs.

    Returns ``(reason, owned_conn)``, where ``reason`` is ``None`` when the owned
    set is proven, ``TRUNCATION_BOUNDED`` when the page cannot be proven and
    will truncate the same way again, and ``TRUNCATION_TRANSIENT`` when a
    request failed without proving either answer.

    A final page (``hasNextPage: false``) holds every OPEN/MERGED PR with the
    branch name, so head filtering IS the answer and no lookup runs. A crowded
    page is resolved from whichever census actually proves the open set:

    - A FRESH REST probe (``rest_fresh``) was answered by GitHub this tick and
      is owner-scoped (``head=owner:branch`` plus ``matches_head``), so it is
      the exact owned OPEN set. Anything it names that the page omitted is
      fetched by number. That keeps the rich data on a branch name with more
      same-name PRs than identity discovery's page bound can census, where
      discovery would otherwise fail forever instead.
    - A probe served from cache during REST backoff is NOT a census: a PR
      opened since is absent from it, so an incomplete page can pass its set
      check trivially. That case falls back to identity discovery
      (``lookup.discover_pages``) for membership.

    The caller serves the owner-scoped REST list instead of trusting (or
    caching) the rich page whenever ``reason`` is set, and cools the key by
    reason: a bounded page measured against this tick's fresh probe deserves the
    long window; a transient failure, or a bound reached while the probe was a
    cache entry, only a short retry. A REST-only collision never arms a cooldown,
    because a collision is not a failure to retry.
    """
    filtered = lookup.filter_connection(conn, key[1:])
    # A final page is self-evident: ``hasNextPage: false`` says it holds every
    # OPEN/MERGED PR with the branch name, so any lookup would cost a serial
    # round trip per key per tick for nothing.
    if not _needs_discovery(conn):
        return None, filtered
    if rest_fresh:
        # GitHub answered the probe this tick, so its open set is the census
        # this page is resolved against.
        from_probe = _fresh_probe_connection(client, key, conn, filtered, basic)
        if from_probe is not None:
            return from_probe
    # A backed-off probe is the last good list, not this tick's: a PR opened
    # since is absent from it, so it cannot stand in for a census. Fall through
    # to discovery, which proves ownership rather than trusting stale coverage.
    reason, resolved = _discovered_connection(client, key, conn, filtered)
    if reason == TRUNCATION_BOUNDED and not rest_fresh:
        # The crammed destination is real, but without a live probe this tick
        # cannot know it will still be crammed on the next one. Cooling for the
        # long window would withhold the rich shape on top of an already stale
        # REST list, so this cools for the short retry instead.
        return TRUNCATION_TRANSIENT, resolved
    return reason, resolved


def _discovered_connection(
    client: GitHubClient, key: RepoKey, conn: dict[str, Any], filtered: dict[str, Any]
) -> tuple[str | None, dict[str, Any]]:
    """Ownership for a crowded page, resolved by identity discovery.

    Discovery supplies membership only: the rich page's own nodes are the ones
    normalised, and an owned OPEN PR the page omitted is fetched by number.
    ``TRUNCATION_BOUNDED`` means discovery exhausted its page bound with more
    PRs still pending; ``TRUNCATION_TRANSIENT`` means the lookups themselves
    failed without proving either answer.
    """
    owner, repo, branch = key[1:4]

    def observe(rate_info: dict[str, Any]) -> None:
        """Record discovery's spend and arm the gate on budget pressure.

        A ``RATE_LIMITED`` envelope is handled by the caller: ``discover_pages``
        reports it as incomplete and flags it, so the REST fallback serves this
        tick and the backoff gate stops the next one from retrying into it.
        """
        _observe_rate_limit(rate_info, host=client.host.name, kind="discover", repo=f"{owner}/{repo}", aliases=1)
        remaining = rate_info.get("remaining")
        if isinstance(remaining, int) and remaining < RATELIMIT_FLOOR:
            _set_backoff("graphql", rate_info.get("resetAt"), host=client.host.name)

    try:
        nodes, complete, rate_limited = lookup.discover_pages(client, owner, repo, branch, observe=observe)
    except (GitHubError, RateLimitedError) as exc:
        if isinstance(exc, RateLimitedError):
            # Discovery runs after the chunk's main request has returned, so an
            # HTTP-level rate limit here would otherwise escape the chunk
            # handlers, degrade every remaining key to an "internal" error, and
            # never arm the gate. Arm it and let this key serve REST/stale.
            _set_backoff("graphql", host=client.host.name)
        return TRUNCATION_TRANSIENT, filtered
    if rate_limited:
        # The envelope itself was an error, so the run proved nothing; the gate
        # keeps the next tick from retrying into the limit.
        _set_backoff("graphql", host=client.host.name)
    if rate_limited or not complete:
        # Unproven either way. A rate limit is a one-off retry; a page bound
        # reached with the server still reporting more PRs is a page certain to
        # truncate the same way, so it cools the full query for the long window.
        # Either way the owner-scoped REST list is served instead.
        return (TRUNCATION_TRANSIENT if rate_limited else TRUNCATION_BOUNDED), filtered
    # Discovery supplies membership only: the rich page's own nodes are the ones
    # normalised, so CI/review/comment fields are never replaced by the identity
    # records. A PR discovery proved ours but this bounded page did not carry
    # (foreign same-name PRs filled ``first: 3``) is fetched by number rather
    # than reported absent, which would hide a real PR behind an empty result.
    owned = [node for node in nodes if lookup.matches_head(lookup.graphql_head(node), key[1:])]
    owned_numbers = {node.get("number") for node in owned}
    kept = [
        node
        for node in conn.get("nodes") or []
        if isinstance(node, dict)
        and node.get("number") in owned_numbers
        and lookup.matches_head(lookup.graphql_head(node), key[1:])
    ]
    # Recover only OPEN PRs the page omitted. The rich page legitimately carries
    # merged PRs as historical selector entries, so recovering every omitted
    # merged PR would issue one serial detail query each, every tick. A hidden
    # OPEN PR is still recovered on both tiers: skipping it in the digest tier
    # would omit it from the signature and promote the key on every digest.
    missing = {node.get("number") for node in owned if node.get("state") == "OPEN"} - {
        node.get("number") for node in kept
    }
    details, unresolved = _fetch_details(client, owner, repo, missing, key)
    kept.extend(details)
    if unresolved:
        # An owned OPEN PR could not be fetched: caching this page would record
        # its absence as authoritative. Report a transient failure so the caller
        # serves the owner-scoped REST list, which still lists it.
        return TRUNCATION_TRANSIENT, filtered
    # A complete discovery is authoritative whatever the rich page truncated at,
    # so nothing is withheld; pagination is off for the promoted thread fetch.
    # ``detail_numbers`` marks the nodes ``_fetch_details`` supplied, so a
    # promotion reusing this proof later in the same tick can keep those rich
    # nodes instead of fetching the same PR by number a second time.
    return None, {
        **conn,
        "pageInfo": {"hasNextPage": False},
        "nodes": kept,
        "detail_numbers": {node.get("number") for node in details},
    }


def _apply_aliases(
    client: GitHubClient,
    chunk: list[RepoKey],
    pending: dict[RepoKey, dict[str, Any]],
    data: dict[str, Any],
    *,
    flags: _NormalizeFlags,
) -> dict[RepoKey, dict[str, Any]]:
    """Normalize each alias connection back into its key's cache + result. A failed
    (named in ``errors[].path``) or malformed alias falls back per key (and arms
    that key's retry cooldown, #69/#71), never poisoning its siblings. A good
    alias clears any prior cooldown. ``data`` is the full envelope (its
    ``repository`` is a dict here, validated by the caller)."""
    repository = (data.get("data") or {}).get("repository") or {}
    failed = _error_aliases(data)
    now = time.monotonic()
    out: dict[RepoKey, dict[str, Any]] = {}
    for i, key in enumerate(chunk):
        cache_key = _rich_cache_key(key, flags=flags)
        conn = repository.get(f"b{i}")
        if f"b{i}" in failed or not isinstance(conn, dict):
            _arm_retry_cooldown(
                [key], pending, now, reason=f"full query alias b{i} failed errors={_error_summary(data)}"
            )
            # Serve this key's last-good answer. The digest tier may already have
            # published an owned PR for this key this tick; a failed alias must
            # not blank what was already resolved.
            out.setdefault(key, _fallback_pulls(pending[key]))
            continue
        # The digest tier resolves ownership for the SAME destination and branch
        # moments earlier in this tick, and discovery's answer depends only on
        # those, not on which document carried the nodes. A completed run is
        # therefore already authoritative here, so a promotion reuses it instead
        # of paying a second serial lookup (#129). A truncated run proved
        # nothing and is never handed over. Per-tick scratch, never persisted.
        proved = pending[key].pop("digest_owned", None)
        if proved is not None:
            owned_numbers = {node.get("number") for node in proved.get("nodes") or [] if isinstance(node, dict)}
            kept = [
                node
                for node in conn.get("nodes") or []
                if isinstance(node, dict) and node.get("number") in owned_numbers
            ]
            # A crowded page can leave an owned PR off the node list entirely
            # (foreign same-name PRs fill ``first: 3``). The proof already
            # established those exist, so recover them instead of reporting
            # them absent, matching what ``_owned_connection`` does for its own
            # page. Only OPEN ones: merged PRs are historical entries the page
            # carries on its own, and recovering every omitted one costs a
            # serial query.
            missing = {
                node.get("number")
                for node in proved.get("nodes") or []
                if isinstance(node, dict) and node.get("state") == "OPEN"
            } - {node.get("number") for node in kept}
            unresolved: set[Any] = set()
            if missing:
                # The digest pass may already have fetched some of these by
                # number in this very tick (they are in ``detail_numbers``):
                # reuse those rich nodes rather than paying the same
                # DETAIL_QUERY twice for one refresh.
                proved_details = proved.get("detail_numbers") or set()
                reuse = [
                    node
                    for node in proved.get("nodes") or []
                    if isinstance(node, dict) and node.get("number") in missing and node.get("number") in proved_details
                ]
                kept.extend(reuse)
                missing -= {node.get("number") for node in reuse}
            if missing:
                details, unresolved = _fetch_details(client, key[1], key[2], missing, key)
                kept.extend(details)
            conn = {**conn, "nodes": kept, "pageInfo": {"hasNextPage": False, "endCursor": None}}
            # An owned OPEN PR stayed unfetchable: never cache a fresh result
            # that omits it. Report truncation so the REST list (which has it)
            # is served instead.
            truncated = TRUNCATION_TRANSIENT if unresolved else None
        else:
            truncated, conn = _owned_connection(
                client,
                key,
                conn,
                pending[key]["basic"],
                rest_fresh=pending[key]["rest_fresh"],
            )
        if truncated is not None:
            # The page could not prove the checkout's own PR set (foreign
            # same-name PRs exhausted it, discovery failed, or an owned PR's
            # detail fetch did not resolve), so it cannot prove absence either.
            # The owner-scoped REST probe already lists the open set; serve
            # that, reporting the probe's own freshness rather than asserting
            # fresh for a backoff-served cache. Remember why so the next tick
            # neither re-spends a full query that is certain to truncate the
            # same way nor withholds the rich shape for half an hour over one
            # transient failure.
            if truncated == TRUNCATION_BOUNDED:
                with _cache_lock:
                    _truncated_until[cache_key] = now + GRAPHQL_TRUNCATED_RETRY
            else:
                _arm_retry_cooldown([key], pending, now, reason=f"full query truncated ({truncated})")
            out[key] = _pulls_result(
                pending[key]["basic"], fresh=pending[key]["rest_fresh"], stale=not pending[key]["rest_fresh"]
            )
            continue
        # Compute the ownership-filtered signature before thread pagination.
        digest = graphql.digest_signature(conn)
        threads_complete = _paginate_all_threads(client, conn)
        pulls = graphql.normalize_connection(
            conn,
            required_checks_only=flags.required_checks_only,
            ignore_bot_approval_recommendations=flags.ignore_bot_approval_recommendations,
        )
        _record_full_answer(
            key,
            pending,
            cache_key,
            pulls=pulls,
            digest=digest,
            complete=threads_complete,
            now=now,
        )
        out[key] = _pulls_result(pulls, fresh=threads_complete, stale=not threads_complete)
    return out


def _record_full_answer(  # noqa: PLR0913 - the answer plus the two caches it settles
    key: RepoKey,
    pending: dict[RepoKey, dict[str, Any]],
    cache_key: RichCacheKey,
    *,
    pulls: list[dict[str, Any]],
    digest: str | None,
    complete: bool,
    now: float,
) -> None:
    """Book-keep one alias's full answer.

    A complete read becomes the new last-good cache and clears every retry
    marker. A failed review-thread read undercounts unresolved comments, so it is
    shown but neither cached nor published as current (#174): the older entry
    stays as the last GOOD answer, but ``_needs_full`` records that only a
    complete fetch may revalidate it. Otherwise a later REST 304 -- which proves
    the open-PR set, not the thread counts -- would serve that older entry as
    current and advance the session's stamp. The cooldown bounds the retries to
    one per window instead of one per tick.
    """
    with _cache_lock:
        if complete:
            _graphql_cache[cache_key] = {
                "pulls": pulls,
                "digest": digest,
                "fetched_at": now,
                "validated_at": now,
            }
            _needs_full.pop(cache_key, None)
            _retry_cooldown.pop(cache_key, None)
            _truncated_until.pop(cache_key, None)
        else:
            _needs_full[cache_key] = now
    if not complete:
        _arm_retry_cooldown([key], pending, now, reason="thread pages did not complete")


def _fetch_chunk(
    client: GitHubClient,
    chunk: list[RepoKey],
    pending: dict[RepoKey, dict[str, Any]],
    out: dict[RepoKey, dict[str, Any]],
    *,
    flags: _NormalizeFlags,
) -> None:
    """One batched GraphQL query for up to ``MAX_GRAPHQL_ALIASES`` branches of one
    repo (#25), aliased ``b0:``/``b1:``/... ``chunk`` is non-empty and all keys
    share one ``(owner, repo)``. Writes a per-key result into ``out`` for every
    key in ``chunk``, isolating failures: a blocked/rate-limited query or a single
    failed alias falls back per key (rich cache, then basic REST), never
    group-wide."""
    host, owner, repo = chunk[0][:3]
    with _cache_lock:
        blocked = time.monotonic() < _backoff[host]["graphql"]["until"]
    if blocked:
        _chunk_fallback(chunk, pending, out)
        return

    variables: dict[str, Any] = {"owner": owner, "repo": repo}
    for i, key in enumerate(chunk):
        variables[f"b{i}"] = key[3]
    try:
        data = client.post_graphql(graphql.build_query(len(chunk)), variables)
    except RateLimitedError:
        _set_backoff("graphql", host=host)
        _chunk_fallback(chunk, pending, out)
        return
    except GitHubError as exc:
        # A non-rate failure arms the per-key cooldown, not the global gate: the
        # budget is fine, this query is not, so retrying it every tick would be
        # the #69 burn loop in a new shape.
        _arm_retry_cooldown(chunk, pending, time.monotonic(), reason=f"full query GitHubError: {str(exc)[:300]}")
        _chunk_fallback(chunk, pending, out)
        return

    payload = data.get("data") or {}
    rate_info = payload.get("rateLimit") or {}
    repository = payload.get("repository")
    _observe_rate_limit(rate_info, host=host, kind="full", repo=f"{owner}/{repo}", aliases=len(chunk))
    # Arm backoff for the next refresh on a riding rate-limit error or a low
    # remaining budget, after caching whatever good data this response carries.
    remaining = rate_info.get("remaining")
    if _graphql_rate_limited(data) or (isinstance(remaining, int) and remaining < RATELIMIT_FLOOR):
        _set_backoff("graphql", rate_info.get("resetAt"), host=host)

    if not isinstance(repository, dict):
        _resolve_null_repository(chunk, pending, data, out)
        return
    out.update(_apply_aliases(client, chunk, pending, data, flags=flags))


def _apply_digest_aliases(
    client: GitHubClient,
    chunk: list[RepoKey],
    pending: dict[RepoKey, dict[str, Any]],
    data: dict[str, Any],
    out: dict[RepoKey, dict[str, Any]],
) -> list[RepoKey]:
    """Compare each alias's digest signature against its cached one. A match
    revalidates the rich cache (bumps ``validated_at``, serves it fresh, like a
    304); a failed, malformed, or unproven alias serves the stale cache and arms
    the retry cooldown, so a crowded name cannot re-spend its discovery pages on
    every tick. Returns the mismatched keys, which the caller promotes to the
    full query."""
    repository = (data.get("data") or {}).get("repository") or {}
    failed = _error_aliases(data)
    now = time.monotonic()
    promoted: list[RepoKey] = []
    for i, key in enumerate(chunk):
        conn = repository.get(f"b{i}")
        signature = None
        if f"b{i}" not in failed and isinstance(conn, dict):
            reason, owned = _owned_connection(
                client,
                key,
                conn,
                pending[key]["basic"],
                rest_fresh=pending[key]["rest_fresh"],
            )
            if reason is not None:
                # Ownership stayed unproven, so this page proves nothing. Serve
                # the stale cache, like the other digest-tier failures:
                # promoting here would spend a full-query point after every
                # failed discovery, which is the burn this tier prevents. Cool
                # the key too: nothing bumps ``validated_at`` on this path, so
                # without a cooldown an incomplete discovery re-runs its serial
                # pages on every network tick.
                _arm_retry_cooldown([key], pending, now, reason=f"digest ownership unproven ({reason})")
                out[key] = _fallback_pulls(pending[key])
                continue
            signature = graphql.digest_signature(owned)
        rich = pending[key]["rich"]  # never None on the digest path (classification requires a cache)
        if signature is None:
            # A failed or malformed digest alias arms the cooldown so it does not
            # re-query every tick (#71); the rich cache still serves meanwhile.
            _arm_retry_cooldown(
                [key], pending, now, reason=f"digest alias b{i} failed or malformed errors={_error_summary(data)}"
            )
            out[key] = _fallback_pulls(pending[key])
        elif signature == rich.get("digest"):
            with _cache_lock:
                rich["validated_at"] = now
            out[key] = _pulls_result(rich["pulls"], fresh=True)
        else:
            # A mismatch promotes to the full query. Its ownership answer depends
            # only on destination and branch, which this tick just resolved the
            # same way, so hand over the completed set and let the promotion skip
            # a duplicate lookup. An unproven run never reaches here: it served
            # the stale cache above.
            pending[key]["digest_owned"] = owned
            promoted.append(key)
    return promoted


def _fetch_digest_chunk(
    client: GitHubClient,
    chunk: list[RepoKey],
    pending: dict[RepoKey, dict[str, Any]],
    out: dict[RepoKey, dict[str, Any]],
    full_pending: dict[RepoKey, dict[str, Any]],
) -> None:
    """One batched DIGEST query (#69) for up to ``MAX_GRAPHQL_ALIASES`` branches
    of one repo. A matching signature revalidates that key's rich cache; a
    mismatch promotes the key into ``full_pending`` for the rich query. Failures
    (blocked gate, rate limit, malformed alias) serve the stale cache; they
    never promote to full, so a flaky digest cannot burn full-query points."""
    host, owner, repo = chunk[0][:3]
    with _cache_lock:
        blocked = time.monotonic() < _backoff[host]["graphql"]["until"]
    if blocked:
        _chunk_fallback(chunk, pending, out)
        return

    variables: dict[str, Any] = {"owner": owner, "repo": repo}
    for i, key in enumerate(chunk):
        variables[f"b{i}"] = key[3]
    try:
        data = client.post_graphql(graphql.build_digest_query(len(chunk)), variables)
    except RateLimitedError:
        _set_backoff("graphql", host=host)
        _chunk_fallback(chunk, pending, out)
        return
    except GitHubError as exc:
        # Non-rate failure: cool the chunk down so it does not re-digest every
        # tick (#71). The rich cache still serves meanwhile.
        _arm_retry_cooldown(chunk, pending, time.monotonic(), reason=f"digest query GitHubError: {str(exc)[:300]}")
        _chunk_fallback(chunk, pending, out)
        return

    payload = data.get("data") or {}
    rate_info = payload.get("rateLimit") or {}
    _observe_rate_limit(rate_info, host=host, kind="digest", repo=f"{owner}/{repo}", aliases=len(chunk))
    remaining = rate_info.get("remaining")
    if _graphql_rate_limited(data) or (isinstance(remaining, int) and remaining < RATELIMIT_FLOOR):
        _set_backoff("graphql", rate_info.get("resetAt"), host=host)
    if _graphql_rate_limited(data):
        _chunk_fallback(chunk, pending, out)  # backoff gate handles the retry cadence
        return
    if not isinstance(payload.get("repository"), dict):
        _arm_retry_cooldown(
            chunk, pending, time.monotonic(), reason=f"digest null repository errors={_error_summary(data)}"
        )
        _chunk_fallback(chunk, pending, out)
        return

    for key in _apply_digest_aliases(client, chunk, pending, data, out):
        full_pending[key] = pending[key]


def _run_chunked(
    pending: dict[RepoKey, dict[str, Any]],
    run: Callable[[list[RepoKey]], None],
    out: dict[RepoKey, dict[str, Any]],
) -> None:
    """Group ``pending`` by ``(owner, repo)``, chunk to ``MAX_GRAPHQL_ALIASES``
    (#25), and run each chunk fail-soft: an unexpected error degrades its own
    chunk's keys, never the whole refresh."""
    groups: dict[tuple[str, str, str], list[RepoKey]] = defaultdict(list)
    for key in pending:
        groups[(key[0], key[1], key[2])].append(key)
    for gkeys in groups.values():
        gkeys.sort()
        for start in range(0, len(gkeys), MAX_GRAPHQL_ALIASES):
            chunk = gkeys[start : start + MAX_GRAPHQL_ALIASES]
            try:
                run(chunk)
            except Exception as exc:  # noqa: BLE001 - fail-soft per repo, never abort the refresh
                # An unexpected raise mid-parse would otherwise re-run and re-crash
                # every tick; cool the chunk down so a deterministic bug degrades
                # to periodic retries, not a per-tick burn (#71).
                _LOG.exception("graphql chunk failed unexpectedly")
                _arm_retry_cooldown(chunk, pending, time.monotonic(), reason=f"unexpected {type(exc).__name__}")
                for key in chunk:
                    out.setdefault(
                        key,
                        {
                            "error": {"kind": "internal", "hint": f"refresh failed: {exc}"},
                            "_fresh": False,
                            "_stale": True,
                        },
                    )


def _fetch_rich(
    client: GitHubClient, keys: list[RepoKey], *, force: bool, flags: _NormalizeFlags
) -> dict[RepoKey, dict[str, Any]]:
    """Token path: a cheap REST conditional probe gates each key (#21), then a
    two-tier GraphQL pass (#69). Keys that are cold, forced, or REST-changed go
    straight to the full rich query; a key whose cache merely aged past its
    digest ceiling is revalidated by the cheap digest query first and only a
    signature mismatch (or the hard full ceiling) spends the rich query. Both
    tiers batch same-repo branches into aliased queries chunked to
    ``MAX_GRAPHQL_ALIASES`` (#25). Gating is PER KEY before grouping, so one
    active branch never drags its quiescent siblings into a fetch. Fail-soft per
    key: a probe error or GraphQL failure serves the rich cache, then basic REST
    pulls, then a typed error."""
    now = time.monotonic()
    out: dict[RepoKey, dict[str, Any]] = {}
    full_pending: dict[RepoKey, dict[str, Any]] = {}
    digest_pending: dict[RepoKey, dict[str, Any]] = {}
    probes = _probe_all(client, keys)
    for key in keys:
        cache_key = _rich_cache_key(key, flags=flags)
        with _cache_lock:
            rich = _graphql_cache.get(cache_key)
        probe = probes[key]
        if isinstance(probe, GitHubError):
            stale = _pulls_result(rich["pulls"], fresh=False, stale=True) if rich is not None else None
            out[key] = stale if stale is not None else _error_entry(probe)
            continue
        changed, basic, _fresh = probe
        entry = {"basic": basic, "rich": rich, "changed": changed, "cache_key": cache_key, "rest_fresh": _fresh}
        with _cache_lock:
            cooling = now < _retry_cooldown.get(cache_key, 0.0)
            truncated = now < _truncated_until.get(cache_key, 0.0)
            needs_full = cache_key in _needs_full
        if not force and cooling:
            # A recent non-rate failure for this key: serve what we have and
            # spend nothing until the cooldown lapses (#71). A forced refresh
            # bypasses it, since the user asked for a live attempt.
            out[key] = _fallback_pulls(entry)
        elif needs_full and (force or not truncated):
            full_pending[key] = entry
        elif needs_full:
            # A full query is known to truncate here, so it would be spent and
            # discarded. Serve the last-good pulls, still marked stale.
            out[key] = _fallback_pulls(entry)
        elif not force and truncated and rich is not None and _same_pull_set(basic, rich):
            # The REST probe's current open-PR set equals the set the rich entry
            # was built from, so that entry is still accurate even though no
            # query ran; hiding it would drop every rich field for the whole
            # window. A differing set means a PR opened or closed since, and the
            # rich list would hide the new one or resurrect the closed one, so
            # the current basic pulls are served instead.
            out[key] = _pulls_result(rich["pulls"], fresh=False, stale=True)
        elif not force and truncated:
            # This page truncated recently: another full query would spend
            # budget to be discarded again. A changed REST probe still reflects
            # the current PR set, so prefer it; otherwise serve the basic pulls,
            # reporting the probe's own freshness rather than asserting fresh.
            out[key] = _pulls_result(basic, fresh=_fresh, stale=not _fresh)
        elif rich is None or force or changed or rich.get("digest") is None or _full_stale(rich, now, host=key[0]):
            full_pending[key] = entry
        elif _digest_stale(rich, now, host=key[0]):
            digest_pending[key] = entry
        else:
            # ``_fresh`` distinguishes a real 304 (GitHub confirmed the data is
            # current) from a backoff-served cache (GitHub was never contacted).
            # Mark the latter stale so it does not advance the freshness stamp.
            out[key] = _pulls_result(rich["pulls"], fresh=False, stale=not _fresh)

    # Digest tier first: mismatches promote into full_pending, so the full tier
    # below covers them in the same refresh.
    _run_chunked(
        digest_pending,
        lambda chunk: _fetch_digest_chunk(client, chunk, digest_pending, out, full_pending),
        out,
    )
    _run_chunked(
        full_pending,
        lambda chunk: _fetch_chunk(client, chunk, full_pending, out, flags=flags),
        out,
    )
    return out


def _session_fingerprint(keys: list[tuple[str, CheckoutKey]]) -> tuple[tuple[str, CheckoutKey], ...]:
    """Stable identity for the GitHub data a session pane displays.

    Each key carries its role (``checkout`` or ``link``). A link can name the same
    PR a checkout does, and the two are separate dependencies: a stamp earned with
    only one of them must not be reused for a set that never succeeded, and each
    result is counted against the dependency it belongs to.
    """
    return tuple(sorted(set(keys)))


def _session_freshness(
    session_id: Any,
    fingerprint: tuple[Any, ...],
    results: list[dict[str, Any]],
    refreshed_at: str,
    *,
    displayed_stale: bool = False,
) -> dict[str, Any] | None:
    """Freshness metadata for one session, conservative on partial failure.

    The stamp advances on any refresh that confirmed the displayed data is
    current, not only a fresh fetch. A successful conditional probe (304)
    validates the cache, so it counts: otherwise the stamp would look frozen
    during normal background polling and only move on a manual refresh. A
    stale fallback (backoff, error) keeps the last successful stamp. Each per-key
    result already carries its own ``_stale``/``error`` verdict. Mixed-origin
    results can also contain individual stale pulls; use the surviving displayed
    records after deduplication rather than mislabeling a fresh replacement.
    A confirmed-current repo with zero open PRs is not stale."""
    if not isinstance(session_id, str) or not fingerprint:
        return None
    stale = displayed_stale or any(
        result.get("_stale") is True or result.get("error") is not None for result in results
    )
    with _cache_lock:
        cached = _session_refresh_cache.get(session_id)
        if not stale:
            _session_refresh_cache[session_id] = {"fingerprint": fingerprint, "refreshed_at": refreshed_at}
            return {"refreshed_at": refreshed_at, "stale": False}
        if cached and cached.get("fingerprint") == fingerprint:
            return {"refreshed_at": cached["refreshed_at"], "stale": True}
    return None


_K = TypeVar("_K", bound=tuple[str, ...])


@dataclass
class _Group:
    login: str | None
    host: GitHubHost
    keys: list[RepoKey]
    checkouts: list[CheckoutKey]
    links: list[CheckoutKey]

    @property
    def scope(self) -> str:
        return self.host.for_login(self.login).name


@dataclass
class _Identity:
    group: _Group
    opened: GitHubClient | AccountTokenError

    @property
    def authed_client(self) -> GitHubClient | None:
        opened = self.opened
        return opened if isinstance(opened, GitHubClient) and opened.authenticated else None


def _group_by_login(keys: list[_K], host_name: str, accounts: OwnerAccounts) -> dict[str | None, list[_K]]:
    groups: dict[str | None, list[_K]] = defaultdict(list)
    for key in keys:
        groups[account_for(host_name, key[1], accounts)].append(key)
    return groups


def _split_groups(
    host: GitHubHost,
    accounts: OwnerAccounts,
    keys: list[RepoKey],
    checkouts: list[CheckoutKey],
    links: list[CheckoutKey],
) -> list[_Group]:
    keys_by = _group_by_login(keys, host.name, accounts)
    checkouts_by = _group_by_login(checkouts, host.name, accounts)
    links_by = _group_by_login(links, host.name, accounts)
    logins = sorted({*keys_by, *checkouts_by, *links_by}, key=lambda login: login or "")
    return [
        _Group(
            login,
            host,
            keys_by.get(login, []),
            checkouts_by.get(login, []),
            links_by.get(login, []),
        )
        for login in logins
    ]


def _open_identities(
    stack: contextlib.ExitStack,
    groups: list[_Group],
    env: TokenEnvironment | None,
    transport: httpx.BaseTransport | None,
) -> list[_Identity]:
    identities: list[_Identity] = []
    for group in groups:
        try:
            opened: GitHubClient | AccountTokenError = stack.enter_context(
                identity_client(group.host, group.login, env, transport)
            )
        except AccountTokenError as exc:
            opened = exc
        identities.append(_Identity(group, opened))
    return identities


def _shared_budget_scopes(identities: list[_Identity]) -> list[list[str]]:
    """Group authenticated scopes with identical credentials in this refresh."""
    groups: list[tuple[GitHubClient, list[str]]] = []
    for identity in identities:
        client = identity.authed_client
        if client is None:
            continue
        for representative, scopes in groups:
            if client.shares_credentials_with(representative):
                scopes.append(identity.group.scope)
                break
        else:
            groups.append((client, [identity.group.scope]))
    return [scopes for _, scopes in groups if len(scopes) > 1]


def _budget_observation(scope: str) -> tuple[dict[str, Any], dict[str, Any], float]:
    """Snapshot observations around one authenticated serial fetch."""
    with _cache_lock:
        gates = {kind: dict(_backoff[scope][kind]) for kind in _BACKOFF_KINDS}
        return gates, dict(_graphql_budget[scope]), _stack_backoff[scope]


def _sync_new_budget_observations(
    groups: list[list[str]], scope: str, before: tuple[dict[str, Any], dict[str, Any], float]
) -> None:
    """Share only new observations from a currently authenticated client.

    Historical scope observations are not credential-proven: the default token
    or a mapped login's stored credential may have changed since that gate was
    set. A prior gate still applies to its own scope, but merely discovering
    that two current tokens match must not transfer that old gate to the other
    scope. The caches themselves remain identity-scoped.
    """
    peers = next((group for group in groups if scope in group), [])
    if not peers:
        return
    before_gates, before_budget, before_stack = before
    with _cache_lock:
        for peer in peers:
            if peer == scope:
                continue
            for kind in _BACKOFF_KINDS:
                gate = _backoff[scope][kind]
                if gate != before_gates[kind] and gate["until"] > _backoff[peer][kind]["until"]:
                    if _active_backoff_locked(time.monotonic(), host=peer) is None:
                        _backoff[peer]["notified"] = False
                    _backoff[peer][kind] = dict(gate)
            observation = _graphql_budget[scope]
            if observation != before_budget and observation["remaining"] is not None:
                _graphql_budget[peer] = dict(observation)
            if _stack_backoff[scope] != before_stack:
                _stack_backoff[peer] = max(_stack_backoff[peer], _stack_backoff[scope])


def _fetch_identity(identity: _Identity, *, force: bool, flags: _NormalizeFlags) -> dict[RepoKey, dict[str, Any]]:
    """Its caches and gates are keyed by the identity's scoped host name, so the keys
    go in under that scope and come back under the real host."""
    keys, client = identity.group.keys, identity.opened
    if isinstance(client, AccountTokenError):
        # Never route a failed account through the default client. Preserve its
        # own last-good result, explicitly stale with the auth error, even if an
        # unrelated identity on the same host still refreshes successfully.
        result = {}
        for key in keys:
            scoped_key = (identity.group.scope, *key[1:])
            with _cache_lock:
                rich = _graphql_cache.get(_rich_cache_key(scoped_key, flags=flags))
                basic = _etag_cache.get(scoped_key)
                # As in the ordinary GraphQL fallback, prefer the last REST
                # open set when a subsequent probe disagreed with the rich one.
                cached = rich if basic is None or _same_pull_set(basic["pulls"], rich) else basic
                pulls = list(cached.get("pulls") or []) if cached is not None else []
            result[key] = {**_pulls_result(pulls, fresh=False, stale=True), **_error_entry(client)}
        return result
    scope = identity.group.scope
    scoped = [(scope, *key[1:]) for key in keys]
    if client.authenticated:
        fetched = _fetch_rich(client, scoped, force=force, flags=flags)
        _attach_stacks(client, scoped, fetched, force=force)
    else:
        with ThreadPoolExecutor(max_workers=REST_PROBE_WORKERS) as pool:
            fetched = dict(zip(scoped, pool.map(lambda key: _fetch_one_basic(client, key), scoped), strict=True))
    return {(scope_host(scope), *key[1:]): fetched[key] for key in scoped}


def _add_numbered_scoped(  # noqa: PLR0913 - the seams of _add_numbered_pulls
    client: GitHubClient,
    keys: list[CheckoutKey],
    out: dict[CheckoutKey, dict[str, Any]],
    *,
    flags: _NormalizeFlags,
    force: bool,
    require_own_head: bool = True,
) -> None:
    scope, host_name = client.host.name, scope_host(client.host.name)
    scoped_out = {(scope, *key[1:]): out[key] for key in keys if key in out}
    _add_numbered_pulls(
        client,
        [(scope, *key[1:]) for key in keys],
        scoped_out,
        flags=flags,
        force=force,
        require_own_head=require_own_head,
    )
    out.update({(host_name, *key[1:]): result for key, result in scoped_out.items()})


def _resolve_numbered(
    identity: _Identity,
    results: dict[CheckoutKey, dict[str, Any]],
    linked: dict[CheckoutKey, dict[str, Any]],
    *,
    flags: _NormalizeFlags,
    force: bool,
) -> None:
    client, group = identity.authed_client, identity.group
    if client is None:
        # Without a token a link cannot be looked up at all. That is an
        # unanswered dependency, not a confirmed miss: recording it keeps
        # the Session from reading as current on a PR nobody resolved, and
        # the last answer the by-number cache holds stays on the row so a
        # temporary auth failure does not blank it.
        for key in group.links:
            last = _last_numbered_pulls((group.scope, *key[1:]), flags=flags)
            linked[key] = _pulls_result(last, fresh=False, stale=True)
            if isinstance(identity.opened, AccountTokenError):
                linked[key] |= _error_entry(identity.opened)
        if isinstance(identity.opened, AccountTokenError):
            for key in group.checkouts:
                if results.get(key, {}).get("pulls"):
                    continue
                last = _last_numbered_pulls((group.scope, *key[1:]), flags=flags, require_own_head=True)
                if last:
                    results[key] = {**_pulls_result(last, fresh=False, stale=True), **_error_entry(identity.opened)}
        return
    # A checkout named after its PR (``pr-<n>``) has no branch the branch-keyed
    # lookups can match; resolve its number here, while this identity's client is
    # still open.
    _add_numbered_scoped(client, group.checkouts, results, flags=flags, force=force)
    # Suggestions are published with a token, so a Session linked to one is
    # resolved here too, by the number its link names -- into its own map, so a
    # checkout on a branch of that same spelling cannot answer for it (and a
    # fork-headed link answer cannot answer for one).
    _add_numbered_scoped(client, group.links, linked, flags=flags, force=force, require_own_head=False)


def _fetch_all(  # noqa: PLR0913 - explicit environment, host, transport and normalization seams
    destinations: dict[CheckoutKey, list[tuple[str, str]]],
    env: TokenEnvironment | None,
    transport: httpx.BaseTransport | None,
    *,
    force: bool = False,
    flags: _NormalizeFlags = DEFAULT_NORMALIZE_FLAGS,
    trusted: dict[str, GitHubHost],
    suggested: tuple[CheckoutKey, ...] = (),
    accounts: OwnerAccounts = (),
) -> tuple[dict[CheckoutKey, dict[str, Any]], dict[CheckoutKey, dict[str, Any]], dict[str, bool]]:
    """Fetch origin and upstream candidates, preserving per-host authentication.
    is ``key -> {"pulls": [...]}`` or ``key -> {"error": {...}}``. With a token,
    keys go through the REST-conditional-gated rich path and same-repo branches
    that need GraphQL share one batched query (``_fetch_rich``); without one we
    keep the basic REST open-PR path and report ``token_present_by_host[host]=False`` so the UI
    can show the "token needed" banner. Results of the ``suggested`` link lookups
    come back in their own map, never mixed into ``results``: a link key is
    spelled like a ``pr-<n>`` checkout key, but it is a different identity with a
    different ownership rule, and sharing one entry would let either answer stand
    in for the other. ``force`` (a manual refresh) bypasses the
    staleness gate on the token path. REST probes fan out on a small bounded
    pool (#70); a separate bounded pool fetches independent host groups
    concurrently. GraphQL stays serialized within each host to respect its
    secondary limits. Results are collected in sorted host order;
    none of this touches stdin or host RPCs."""
    results: dict[CheckoutKey, dict[str, Any]] = {}
    linked: dict[CheckoutKey, dict[str, Any]] = {}
    present: dict[str, bool] = {}
    by_host: dict[str, list[CheckoutKey]] = defaultdict(list)
    for key in sorted(destinations):
        by_host[key[0]].append(key)
    # A link names its PR by number, so its host needs a group even when this tick
    # has no branch-keyed destination there: a Session whose only checkout is
    # detached (or otherwise branchless) still has a repository to enrich.
    for key in suggested:
        if key[0] in trusted:
            by_host.setdefault(key[0], [])
    if not by_host:
        return results, linked, present

    def fetch_host(
        item: tuple[str, list[CheckoutKey]],
    ) -> tuple[str, bool, dict[CheckoutKey, dict[str, Any]], dict[CheckoutKey, dict[str, Any]]]:
        host_name, checkouts = item
        host = trusted[host_name]
        by_checkout: dict[CheckoutKey, list[RepoKey]] = {}
        for key in checkouts:
            candidates = lookup.pull_keys(lookup.repositories(key[1:3], destinations[key]), key[3])
            by_checkout[key] = [(host_name, *candidate) for candidate in candidates]
        ordered = sorted({candidate for candidates in by_checkout.values() for candidate in candidates})
        # One lookup per distinct link, not per Session: several Sessions may
        # name the same PR, and a forced refresh would otherwise repeat the
        # same (possibly failing) request for each of them.
        link_keys = sorted({key for key in suggested if key[0] == host_name})
        groups = _split_groups(host, accounts, ordered, checkouts, link_keys)
        fetched: dict[RepoKey, dict[str, Any]] = {}
        linked_results: dict[CheckoutKey, dict[str, Any]] = {}
        with contextlib.ExitStack() as stack:
            identities = _open_identities(stack, groups, env, transport)
            shared = _shared_budget_scopes(identities)
            for identity in identities:
                scope = identity.group.scope
                before = _budget_observation(scope)
                fetched.update(_fetch_identity(identity, force=force, flags=flags))
                _sync_new_budget_observations(shared, scope, before)
            results_by_checkout = _checkout_results(by_checkout, fetched)
            for identity in identities:
                scope = identity.group.scope
                before = _budget_observation(scope)
                _resolve_numbered(identity, results_by_checkout, linked_results, flags=flags, force=force)
                _sync_new_budget_observations(shared, scope, before)
        has_token = all(identity.authed_client is not None for identity in identities if identity.group.login is None)
        return host_name, has_token, results_by_checkout, linked_results

    with ThreadPoolExecutor(max_workers=min(HOST_FETCH_WORKERS, len(by_host))) as pool:
        for host_name, has_token, out, links in pool.map(fetch_host, sorted(by_host.items())):
            present[host_name] = has_token
            results.update(out)
            linked.update(links)
    return results, linked, present


def _repository_identity(key: CheckoutKey) -> tuple[str, str]:
    """A link key as the ``(host, owner/repo)`` identity a repository entry carries."""
    return key[0], f"{key[1]}/{key[2]}".lower()


def _session_repositories(
    ident: dict[tuple[str, str | None], tuple[str | None, str | None, CheckoutKey | None]],
    remotes: dict[tuple[str, str | None], list[tuple[str, str]]],
    checkouts: list[tuple[str, str | None]],
) -> list[set[tuple[str, str]]]:
    """The repositories each of a Session's checkouts covers, origin plus remotes.

    One set per checkout, in order: an ordinary upstream lookup already searches a
    checkout's own configured remotes, so a pull request in the upstream is that
    row's pull request even when the origin is a fork of it. Remotes are read per
    checkout, not per query key (which unions the worktrees that share it) and not
    through the branch key (a detached checkout has none), so one worktree never
    lends its destinations to another and no checkout loses them. Identities are
    ``(host, owner/repo)``, so a link can only join its own host's entry.
    """
    covered: list[set[tuple[str, str]]] = []
    for checkout, branch in checkouts:
        path_key = (os.path.realpath(checkout), branch)
        host_name, repo_str, _key = ident[path_key]
        identities = {(host_name or "", str(repo_str).lower())} if repo_str else set()
        identities |= {(host_name or "", f"{owner}/{repo}".lower()) for owner, repo in remotes.get(path_key, [])}
        covered.append(identities)
    return covered


def _display_pulls(pulls: list[dict[str, Any]], settings: SnapshotSettings) -> list[dict[str, Any]]:
    """Pulls shaped the way the pane reads them, not the way they were cached.

    ``drop_ignored_commenters`` and ``approve_over_stale_block`` are display
    verdicts computed from the raw record, so every path that puts a pull in
    front of the user has to apply them: otherwise the same PR reads as
    "commented" or "changes-pushed" only because of how it was discovered.
    """
    shown = [graphql.drop_ignored_commenters(pull, settings.ignored_commenters) for pull in pulls]
    if settings.approved_overrides_stale_block:
        shown = [graphql.approve_over_stale_block(pull) for pull in shown]
    return shown


def _place_linked_pull(row: _RepoRow, linked_by_url: dict[Any, dict[str, Any]], *, linked_stale: bool) -> bool:
    """Put a row's copies of the linked pulls where it can show them.

    A stack member's pointer gives way to the real record, and so does a cached
    copy when the link answered fresh; a fresh copy of its own is kept. Returns
    whether the row now shows one of them.
    """
    shown = False
    merged: list[dict[str, Any]] = []
    for pull in row.entry["pulls"]:
        direct = linked_by_url.get(pull.get("url"))
        if direct is None:
            merged.append(pull)
            continue
        shown = True
        if pull.get("stack_only") or (row.served_stale(pull) and not linked_stale):
            stack = pull.get("stack")
            placed = {**direct, "stack": stack} if stack else direct
            merged.append(placed)
            row.stale_ids.discard(id(pull))
            if linked_stale:
                row.stale_ids.add(id(placed))
        else:
            merged.append(pull)
    row.entry["pulls"] = merged
    return shown


def _show_link_account_error(covering: list[_RepoRow], result: dict[str, Any]) -> None:
    error = result.get("error") or {}
    if error.get("kind") != AccountTokenError.kind:
        return
    for row in covering:
        if not row.entry.get("error") and all(row.served_stale(pull) for pull in row.entry["pulls"]):
            row.entry["error"] = dict(error)


def _merge_suggested_pull(
    rows: list[_RepoRow],
    key: CheckoutKey,
    fetched: dict[CheckoutKey, dict[str, Any]],
    settings: SnapshotSettings,
) -> bool:
    """Add the pull a suggestion-linked Session was started for to its repo entry.

    ``rows`` pairs each repo entry with the identities it covers (origin and
    configured remotes, see ``_session_repositories``) and whether its checkout
    lookup served a cached answer. Only a repository the Session already covers is
    enriched: the plugin does not invent a checkout, and a pull request in some
    other repository has nothing to say about this row. The host is part of that
    identity, so a public link never lands on an enterprise entry that happens to
    name the same ``owner/repo``.

    Returns whether the link applies to this Session, which is not the same as
    whether it had a pull to show: a failed lookup is an applicable answer with
    nothing in it, and the caller has to keep counting it, or the Session would
    read as freshly refreshed while the pull it was started for never resolved.
    """
    wanted = _repository_identity(key)
    covering = [row for row in rows if wanted in row.identities]
    if not covering:
        return False
    result = fetched.get(key) or {}
    pulls = _display_pulls(result.get("pulls") or [], settings)
    _show_link_account_error(covering, result)
    if not pulls:
        return True
    linked_by_url = {pull.get("url"): pull for pull in pulls if pull.get("url")}
    linked_stale = bool(result.get("_stale"))
    # One record per pull per Session is what the pane keeps, so a pull some row
    # already shows is never copied to another row: the copy could only shadow it.
    # Where it is already shown, the fresher copy wins -- the link has its own
    # cache, so either side can be the older one -- and a stack member is promoted
    # from a pointer to the direct record the link names.
    shown = False
    for row in covering:
        shown = _place_linked_pull(row, linked_by_url, linked_stale=linked_stale) or shown
    if not shown:
        # No row shows it yet: it belongs to the first row covering the link.
        first = covering[0]
        first.entry["pulls"] = list(first.entry["pulls"]) + list(linked_by_url.values())
        if linked_stale:
            first.stale_ids |= {id(pull) for pull in linked_by_url.values()}
    # With a pull in hand there is real data, so a failed checkout lookup no longer
    # stands in front of it -- the rule the numbered path applies too. Its failure
    # still counts in the Session's freshness, which is tracked separately.
    for row in covering:
        if linked_stale and (row.entry.get("error") or {}).get("kind") == AccountTokenError.kind:
            continue
        if any(pull.get("url") in linked_by_url for pull in row.entry["pulls"]):
            row.entry["error"] = None
    return True


@dataclass
class _RepoRow:
    """One repo entry of a Session, with how its pulls were obtained.

    ``stale`` is the row's checkout lookup verdict, and ``fresh_urls`` names the
    pulls in it that a fresh answer replaced: one row can hold both a cached answer
    and a pull another lookup just returned, so freshness is per record.
    """

    entry: dict[str, Any]
    identities: set[tuple[str, str]]
    stale: bool
    stale_ids: set[int] = field(default_factory=set)

    def served_stale(self, pull: dict[str, Any]) -> bool:
        """Whether this row's copy of ``pull`` is a cached answer.

        Recorded per record, not read off the row: a fresh checkout can return a
        stack pointer that a stale link answer then promotes, leaving one row
        holding both a current and a cached pull.
        """
        return id(pull) in self.stale_ids


def _hand_over_stack(home: _RepoRow, url: Any, stack: Any) -> None:
    """Give ``url``'s stack map in ``home`` to a copy of that record.

    A stack the record already has wins unless the incoming one is longer: a
    singleton map says nothing the record does not already know.
    """
    for position, record in enumerate(home.entry["pulls"]):
        if record.get("url") != url:
            continue
        if stack and len(stack) > len(record.get("stack") or []):
            replacement = {**record, "stack": stack}
            home.entry["pulls"][position] = replacement
            if home.served_stale(record):
                home.stale_ids.discard(id(record))
                home.stale_ids.add(id(replacement))
        return


def _dedupe_session_pulls(rows: list[_RepoRow]) -> None:
    """One record per pull per Session, the best-placed copy winning.

    The pane shows a pull once, so two rows carrying the same PR can only fight
    over which verdict is displayed, and the row order would decide it. A direct
    record outranks a stack member's pointer (a pointer is not a row pull at all),
    and a row that just asked outranks one that served a cached answer; among
    equals the first stays, so ordinary ordering is unchanged. A dropped record's
    stack map moves to the one that stays, as a copy: pull objects are shared with
    the caches, and a Session's assembly may not rewrite another's view.
    """
    rank: dict[Any, tuple[bool, bool, bool]] = {}
    winner: dict[Any, int] = {}
    for index, row in enumerate(rows):
        for pull in row.entry["pulls"]:
            url = pull.get("url")
            if url is None:
                continue
            # A row carrying an error is skipped by the badge and status, so an
            # equal copy on a clean row is the one worth keeping.
            place = (bool(pull.get("stack_only")), row.served_stale(pull), bool(row.entry.get("error")))
            if url not in winner or place < rank[url]:
                winner[url] = index
                rank[url] = place
    for index, row in enumerate(rows):
        kept: list[dict[str, Any]] = []
        for pull in row.entry["pulls"]:
            url = pull.get("url")
            if url is None or winner.get(url) == index:
                kept.append(pull)
                continue
            _hand_over_stack(rows[winner[url]], url, pull.get("stack"))
        row.entry["pulls"] = kept


def _record_fresh_pull_urls(rows: list[_RepoRow]) -> None:
    """Expose the provenance of the final displayed records to guarded actions."""
    for row in rows:
        row.entry["fresh_pull_urls"] = [
            pull["url"]
            for pull in row.entry["pulls"]
            if isinstance(pull.get("url"), str) and not row.served_stale(pull)
        ]


def _stale_record_ids(entry: dict[str, Any], *, stale: bool, cached_urls: Any) -> set[int]:
    """Which of a row's records are cached answers.

    A result names the pulls no source answered fresh, so a checkout whose origin
    was cached still keeps the records its upstream just returned. A result that
    names none falls back to the row's own verdict.
    """
    if cached_urls is None:
        return {id(pull) for pull in entry["pulls"]} if stale else set()
    return {id(pull) for pull in entry["pulls"] if pull.get("url") in cached_urls}


def _account_token_error(sources: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    return next(
        (source["error"] for source in sources if (source.get("error") or {}).get("kind") == AccountTokenError.kind),
        None,
    )


def _checkout_results(
    by_checkout: dict[CheckoutKey, list[RepoKey]], fetched: dict[RepoKey, dict[str, Any]]
) -> dict[CheckoutKey, dict[str, Any]]:
    """Union discovered PRs without letting optional remotes degrade origin state."""
    results: dict[CheckoutKey, dict[str, Any]] = {}
    for key, candidates in by_checkout.items():
        origin = fetched[candidates[0]]
        pulls = {}
        cached: set[str] = set()
        answered: set[str] = set()
        for candidate in candidates:
            source = fetched[candidate]
            for pull in source.get("pulls", []):
                url = pull["url"]
                if source.get("_stale"):
                    cached.add(url)
                    if url in answered:
                        continue
                else:
                    answered.add(url)
                pulls[url] = pull
        result = _pulls_result(list(pulls.values()), fresh=not origin.get("_stale"), stale=bool(origin.get("_stale")))
        if origin.get("error"):
            result["error"] = origin["error"]
        elif not answered and (account_error := _account_token_error(fetched[c] for c in candidates)) is not None:
            result["error"] = account_error
        # A pull only an upstream fallback returned is stale whatever the origin
        # said, so aggregation keeps that per record rather than per checkout.
        # Always present, even empty: a result that names no cached pull must not
        # fall back to the row's verdict, which speaks for the origin alone.
        result["_cached_urls"] = cached - answered
        results[key] = result
    return results


@dataclass(frozen=True)
class _Resolved:
    """One checkout's query identity plus the destinations it may target."""

    path_key: tuple[str, str | None]
    host: str | None
    repo: str | None
    key: CheckoutKey | None
    remotes: list[tuple[str, str]]


def _gh_destination(  # noqa: PLR0913 - explicit checkout and identity policy
    path: str,
    branch: str,
    *,
    host: str,
    force: bool,
    accounts: OwnerAccounts = (),
    origin: tuple[str, str] | None = None,
    env: TokenEnvironment | None = None,
) -> tuple[str, str] | None:
    """Share public destination discovery while respecting per-host backoff."""
    if host != "github.com":
        return None

    def blocked(login: str | None) -> bool:
        now = time.monotonic()
        scope = GitHubHost.dotcom().for_login(login).name
        with _cache_lock:
            return any(now < _backoff[scope][kind]["until"] for kind in _BACKOFF_KINDS)

    return gh_cache.destination(path, branch, force=force, blocked=blocked, accounts=accounts, origin=origin, env=env)


def _resolve_checkouts(
    sessions: list[dict[str, Any]],
    settings: SnapshotSettings,
    trusted: dict[str, GitHubHost],
    *,
    force: bool = False,
    env: TokenEnvironment | None = None,
) -> tuple[
    list[tuple[dict[str, Any], list[tuple[str, str | None]]]],
    dict[tuple[str, str | None], tuple[str | None, str | None, CheckoutKey | None]],
    dict[CheckoutKey, list[tuple[str, str]]],
    dict[tuple[str, str | None], list[tuple[str, str]]],
]:
    """Discover each session's checkouts, then each checkout's identity and remotes.

    Returns the per-session checkout pairs, the identity map keyed by
    ``(realpath, branch)``, the destinations keyed by query key, and the remotes
    keyed by the same ``(realpath, branch)``. Remotes are read per checkout: two
    worktrees of one origin can declare different ones, so a shared list would
    search destinations another checkout never configured, and the per-checkout
    copy is what the link matching uses (a detached checkout has a key of
    ``None`` and so appears in no destinations entry).
    """

    def _discover(session: dict[str, Any]) -> list[tuple[str, str | None]]:
        return _session_checkouts(session, ignore_submodules=settings.ignore_submodules)

    def _checkout(item: tuple[tuple[str, str | None], str]) -> _Resolved:
        """Identity and remotes for one checkout, read once in the shared pool."""
        (path, branch), checkout = item
        host, repo, key = _identify(checkout, trusted, branch)
        remotes = _remote_repos(checkout, trusted, host)
        if branch is None and key is not None:
            destination = _gh_destination(
                checkout,
                key[3],
                host=key[0],
                force=force,
                accounts=settings.owner_accounts,
                origin=(key[1], key[2]),
                env=env,
            )
            if destination is not None and destination not in remotes:
                remotes.append(destination)
        return _Resolved((path, branch), host, repo, key, remotes)

    with ThreadPoolExecutor(max_workers=GIT_WORKERS) as pool:
        per_session = list(zip(sessions, pool.map(_discover, sessions), strict=True))
        reps: dict[tuple[str, str | None], str] = {}
        for _, checkouts in per_session:
            for checkout, branch in checkouts:
                reps.setdefault((os.path.realpath(checkout), branch), checkout)
        resolved: list[_Resolved] = list(pool.map(_checkout, reps.items()))
    ident = {found.path_key: (found.host, found.repo, found.key) for found in resolved}
    remotes = {found.path_key: found.remotes for found in resolved}
    # Union, not overwrite: two worktrees of one origin share a query key but
    # can declare different remotes. Both are real destinations for that key.
    destinations: dict[CheckoutKey, list[tuple[str, str]]] = {}
    for found in resolved:
        if found.key is not None:
            merged = destinations.setdefault(found.key, [])
            merged.extend(repo for repo in found.remotes if repo not in merged)
    return per_session, ident, destinations, remotes


def _suggested_pulls(
    per_session: list[tuple[dict[str, Any], list[tuple[str, str | None]]]],
    ident: dict[tuple[str, str | None], tuple[str | None, str | None, CheckoutKey | None]],
    remotes: dict[tuple[str, str | None], list[tuple[str, str]]],
) -> dict[Any, CheckoutKey]:
    """The pull each suggestion-linked Session was started for, keyed by Session id.

    A link is only worth a lookup when the Session covers that repository (its
    origin or a configured remote): another repository's PR cannot be shown on
    that row, so fetching it would spend a request for nothing.
    """
    suggested: dict[Any, CheckoutKey] = {}
    for session, checkouts in per_session:
        key = _suggested_pull(session)
        if key is None:
            continue
        named = _repository_identity(key)
        if any(named in covered for covered in _session_repositories(ident, remotes, checkouts)):
            suggested[session.get("id")] = key
    return suggested


def build_snapshot(  # noqa: PLR0913 - explicit environment, host, transport and settings seams
    sessions: list[dict[str, Any]],
    env: TokenEnvironment | None = None,
    transport: httpx.BaseTransport | None = None,
    *,
    force: bool = False,
    settings: SnapshotSettings = DEFAULT_SNAPSHOT_SETTINGS,
    trusted: dict[str, GitHubHost] | None = None,
) -> dict[str, Any]:
    """Assemble the host-session snapshot consumed by the UI mapper.

    Returns ``{"sessions": [{session_id, title, project_path, repos: [...]}],
    "auth": {host: {"present": bool}}, "version": 2}``; each repo is
    ``{path, name, host, repo, branch, pulls, error}``. Token-backed pulls include
    rich review/CI/comment state; without a token they use the basic REST shape
    and ``auth[host].present`` is false. An optional ``freshness`` record summarizes
    cached data, and ``rate_limit`` reports current backoff state.

    Host ``workspace_repos`` paths and branches are authoritative when usable;
    otherwise shallow checkout discovery under ``project_path`` supplies the
    compatibility path. Discovery and Git identity use bounded local pools
    (#70), while GraphQL remains serialized within each GitHub host to avoid
    secondary limits. ``force`` bypasses the GraphQL TTL; a forced rate-limited
    refresh adds a one-shot ``rate_limit_notice`` (``{"seconds", "reset_known"}``)
    for the main loop to surface (issue #20). The always-on rate-limit state
    (#62) does not consume that notice. This function performs no host-channel
    I/O; ``env`` and ``transport`` are test seams.
    """

    env = RefreshTokenEnvironment(env)
    trusted = trusted if trusted is not None else discover_trusted_hosts(env)
    per_session, ident, destinations, remotes = _resolve_checkouts(sessions, settings, trusted, force=force, env=env)
    # The pull request each suggestion-linked Session was started for, keyed by
    # Session id so it can be merged into that Session's own repo entries.
    suggested = _suggested_pulls(per_session, ident, remotes)
    fetched, linked_fetched, auth_present = _fetch_all(
        destinations,
        env,
        transport,
        suggested=tuple(suggested.values()),
        force=force,
        flags=_NormalizeFlags(
            required_checks_only=settings.required_checks_only,
            ignore_bot_approval_recommendations=settings.ignore_bot_approval_recommendations,
        ),
        trusted=trusted,
        accounts=settings.owner_accounts,
    )
    refreshed_at = _utc_now_iso()
    out_sessions: list[dict[str, Any]] = []
    for session, checkouts in per_session:
        repos: list[dict[str, Any]] = []
        rows: list[_RepoRow] = []
        covered = _session_repositories(ident, remotes, checkouts)
        session_keys: list[tuple[str, CheckoutKey]] = []
        for position, (checkout, branch) in enumerate(checkouts):
            host_name, repo_str, key = ident[(os.path.realpath(checkout), branch)]
            entry: dict[str, Any] = {
                "path": checkout,
                "name": Path(checkout).name or checkout,
                "repo": repo_str,
                "host": host_name,
                "account": account_for(host_name or "", repo_str.split("/")[0], settings.owner_accounts)
                if repo_str
                else None,
                "branch": key[3] if key else branch,
                "pulls": [],
                "error": None,
            }
            stale = False
            cached_urls: Any = None
            if key is not None:
                session_keys.append(("checkout", key))
                result = fetched.get(key, {})
                entry["pulls"] = _display_pulls(result.get("pulls", []), settings)
                entry["error"] = result.get("error")
                stale = bool(result.get("_stale"))
                cached_urls = result.get("_cached_urls")
            repos.append(entry)
            rows.append(
                _RepoRow(
                    entry,
                    covered[position],
                    stale,
                    _stale_record_ids(entry, stale=stale, cached_urls=cached_urls),
                )
            )
        linked = suggested.get(session.get("id"))
        if linked is not None and _merge_suggested_pull(rows, linked, linked_fetched, settings):
            # Displayed data, so the link belongs in the freshness fingerprint --
            # including when its lookup failed and displayed nothing.
            session_keys.append(("link", linked))
        # Two worktrees of one repository are one pane: a pull shown by both is
        # kept once, by the row that answered most recently, whichever path put
        # the copies there.
        _dedupe_session_pulls(rows)
        _record_fresh_pull_urls(rows)
        fingerprint = _session_fingerprint(session_keys)
        # Each role reads its own result map: a checkout's verdict under a key is
        # this Session's only when it checks that key out, and a link's only when
        # it links it, so one Session never inherits another's failure.
        freshness_inputs = [(linked_fetched if role == "link" else fetched).get(key, {}) for role, key in fingerprint]
        displayed_stale = any(row.served_stale(pull) for row in rows for pull in row.entry["pulls"])
        freshness = _session_freshness(
            session.get("id"), fingerprint, freshness_inputs, refreshed_at, displayed_stale=displayed_stale
        )
        out_session = {
            "session_id": session.get("id"),
            "title": session.get("title") or "",
            "project_path": session.get("project_path"),
            "repos": repos,
        }
        if freshness is not None:
            out_session["freshness"] = freshness
        out_sessions.append(out_session)
    # A forced refresh that is rate-limited carries a one-shot notice so the main
    # loop can tell the user why nothing changed (issue #20); background ticks
    # stay silent. See _forced_rate_limit_notice.
    # ``rate_limit`` is the always-on counterpart (#62): the current backoff state
    # regardless of force, so the pane can surface a persistent note on background
    # refreshes too, not only when the user clicks Refresh. It does not consume the
    # one-shot notice.
    rate_limit = _rate_limit_status()
    return {
        "version": 2,
        "sessions": out_sessions,
        "auth": {host: {"present": present} for host, present in auth_present.items()},
        **({"rate_limit": rate_limit} if rate_limit is not None else {}),
        **_forced_rate_limit_notice(force=force),
    }
