"""Tier 1 worker entrypoint.

Speaks ndjson JSON-RPC 2.0 over stdio, both directions. The worker *answers*
host requests (``github.status`` / ``github.refresh`` / ``github.open``) and
*initiates* its own: it reads its ``ui_refresh_secs`` setting via ``config.get``,
enumerates sessions via ``sessions.list``, and pushes per-session + global UI
state via ``ui.state.set``.

Concurrency model -- the single-stdin-reader invariant. Only ONE thread may read
stdin. A dedicated reader thread drains stdin, parses each line, and puts the
message on an in-process queue (an ``_EOF`` sentinel at end of stream). The main
loop owns everything else: it consumes that queue, correlates replies to its own
outbound host RPCs (``Runtime.call_host``), dispatches inbound host requests,
and runs the periodic refresh. Because only the reader touches stdin, a slow
refresh never drops host messages -- they buffer in the queue.

The refresh runs synchronously on the main loop (discovery + GitHub fan-out live
in ``refresh``; the UI mapping in ``uistate``). At a multi-minute cadence that is
simpler and safe; the reader thread keeps stdin drained meanwhile. Exits on stdin
EOF, which is how the host shuts the worker down.

Run via the ``aoe-github-worker`` console script or ``python -m
aoe_github_plugin.main``.
"""

from __future__ import annotations

import os
import sys
import copy
import json
import math
import time
import queue
import random
import logging
import secrets
import itertools
import threading
import contextlib
from typing import Any
from datetime import datetime
from datetime import timedelta
from dataclasses import dataclass
from collections.abc import Callable

from aoe_github_plugin import checks
from aoe_github_plugin import fix_ci
from aoe_github_plugin import graphql
from aoe_github_plugin import refresh
from aoe_github_plugin import uistate
from aoe_github_plugin import handlers
from aoe_github_plugin import suggestions
from aoe_github_plugin.auth import OwnerAccounts
from aoe_github_plugin.auth import TokenEnvironment
from aoe_github_plugin.auth import SystemEnvironment
from aoe_github_plugin.hosts import GitHubHost
from aoe_github_plugin.hosts import discover_trusted_hosts
from aoe_github_plugin.errors import OwnerAccountsUnavailableError
from aoe_github_plugin.utils.rpc import error_response
from aoe_github_plugin.utils.rpc import result_response

SUGGESTIONS_SET = "suggestions.set"
SUGGESTIONS_ERROR = "suggestions.error"
SUGGESTIONS_REFRESH = "suggestions.refresh"
SUGGESTIONS_SOURCES = "suggestions.sources"
SUGGESTIONS_CHECKS_SET = "suggestions.checks.set"
SUGGESTIONS_CHECKS_RUN = "suggestions.checks.run"
PROJECTS_LIST = "projects.list"
SUGGESTION_SETTING_KEYS = (
    "suggestion_repositories",
    "suggestion_organizations",
    "suggestion_new_issue_repositories",
    "suggestion_new_issue_organizations",
    "suggestion_ignore",
    "suggestion_suppress_decided_reviews",
    "suggestion_limit",
    "member_grouping",
    "suggestion_limit_mine",
    "suggestion_limit_others",
    "suggestion_limit_issue",
    "suggestion_ref_org",
    "suggestion_ref_repo",
    "suggestion_ref_number",
)

Sink = Callable[[dict[str, Any]], None]

UI_STATE_SET = "ui.state.set"
UI_STATE_REMOVE = "ui.state.remove"
UI_NOTIFY = "ui.notify"
SESSIONS_LIST = "sessions.list"
SESSION_LIFECYCLE_CHANGED = "session.lifecycle.changed"
PLUGIN_SETTINGS_CHANGED = "plugin.settings.changed"
CONFIG_GET = "config.get"
REFRESH_SETTING_KEY = "ui_refresh_secs"
# Boolean plugin setting -> session-row chip category it enables (#36). Each
# defaults on, so the row shows every chip unless the user opts a category out.
CHIP_SETTING_KEYS = {
    "show_review_status": "review",
    "show_ci_status": "ci",
    "show_comment_status": "comments",
}
# Toggle for the row-column status-text cell (the words summary). Off keeps the
# badge icons but clears the text. Defaults on.
STATUS_TEXT_SETTING_KEY = "show_status_text"
# Opt-in: keep polling snoozed sessions so their row badge and status column stay
# live while the row is parked. Off by default, where the next full refresh clears
# those slots: snoozing is the user asking the worker to stop spending GitHub
# quota on that session.
INCLUDE_SNOOZED_SETTING_KEY = "include_snoozed_sessions"
# Dense session-row representation: one-character marks on each badge chip and no
# row-column words -- the shape the Linear plugin's row badge ships. Off by default
# so the payload stays what main shipped; the payload is shared, so with it on the
# web chip shows the mark beside its icon. Resolved in run().
DENSE_GLYPHS_SETTING_KEY = "dense_row_badge_glyphs"
IGNORE_SUBMODULES_SETTING_KEY = "ignore_submodules"
OWNER_ACCOUNTS_SETTING_KEY = "owner_accounts"
OWNER_ACCOUNTS_OWNER_FIELD = "owner"
OWNER_ACCOUNTS_LOGIN_FIELD = "gh_account"
# Toggle for the CI rollup semantics. Defaults off so existing row attention
# keeps treating every failing check as actionable unless the user opts in.
REQUIRED_CHECKS_SETTING_KEY = "ci_required_checks_only"
# Logins whose comments never make a PR read "commented" (bots). Mirrors the
# manifest default, used when the host does not answer config.get.
IGNORED_COMMENTERS_SETTING_KEY = "ignored_commenters"
DEFAULT_IGNORED_COMMENTERS = "coderabbitai, codecov"
# Off by default: a stale CHANGES_REQUESTED still reads "pushed since review"
# (with an approval hint) even when another reviewer approved the current head.
APPROVED_OVERRIDES_STALE_BLOCK_SETTING_KEY = "approved_overrides_stale_block"
# Off by default (opt-in): a bot's COMMENTED review whose body literally
# recommends approval ("Recommendation: Approve") counts like any other comment
# unless the user enables the setting, which stops such a review from making
# the PR read "commented".
IGNORE_BOT_APPROVAL_RECOMMENDATIONS_SETTING_KEY = "ignore_bot_approval_recommendations"
# The pane's PR selector fires this with the clicked row's `params` (`{"pr": key}`);
# `uistate.SELECT_METHOD` is the same name on the block-building side.
SELECT_PR_METHOD = uistate.SELECT_METHOD
# Default NETWORK poll interval. The primary PR-list + rich-query estimate below
# assumes every key changes every tick: at 120s a 20-key workspace makes ~600
# REST requests/hr and ~600 GraphQL queries/hr. It excludes token-gated native
# stack lookups, which add REST calls as their five-minute cache expires and use
# a separate retry cooldown. In unchanged primary state, REST returns 304 and
# rich GraphQL fetches are gated by digest/freshness ceilings. Local session
# reconciliation stays separate from network polling. See refresh.py and README.
DEFAULT_REFRESH_SECS = 120
# A wedged host must never freeze the worker: outbound host RPCs time out and
# the caller falls back (default interval, empty session list).
HOST_RPC_TIMEOUT = 10.0
# The host's sessions.message.send deadline includes a 10s structured worker
# wait and 15s terminal revival/readiness. Allow transport slack above 25s;
# this mutation must not time out at the ordinary read RPC deadline.
MESSAGE_RPC_TIMEOUT = 30.0
# Lifecycle notifications (host API >= 19, already covered by session.read)
# invalidate the topology. Coalesce bursts into one authoritative sessions.list
# rather than trusting a possibly stale event summary. Missed events, snoozes
# and host-reported topology changes still need a reconciliation tick; live
# checkout-only branch changes are detected by the normal network refresh.
# Idle hosts no longer project their full session list every two seconds.
SESSION_EVENT_COALESCE_SECS = 0.25
SESSION_RECONCILE_SECS = 30.0
SESSION_RETRY_SECS = 5.0
# Bound both config.get and sessions.list so a wedged host stalls one tick.
SESSION_LIST_TIMEOUT = 0.5
# Positive, bounded jitter added to each network deadline so independently
# started workers do not align their ticks into synchronized bursts against the
# API. Capped, and never negative: the worker must not poll faster than the
# configured interval.
NETWORK_JITTER_FRAC = 0.1
NETWORK_JITTER_MAX = 30.0

# End-of-stdin sentinel placed on the queue by the reader thread.
_EOF = object()

# Host-bound request ids live in their own high range so they never collide
# with the ids the host assigns to its requests to us.
_outbound_ids = itertools.count(1_000_000)
_stdout_lock = threading.Lock()


def _checkout_path(params: dict[str, Any]) -> str:
    """The checkout a single-path request applies to. The host supplies this;
    until the worker/host contract lands (#2095) it falls back to the worker
    CWD."""
    args = params.get("args") or {}
    return args.get("path") or params.get("cwd") or "."


def _send(message: dict[str, Any]) -> None:
    """Write one JSON-RPC message line to stdout, serialized across threads."""
    with _stdout_lock:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def dispatch(
    method: str,
    params: dict[str, Any],
    *,
    trusted: dict[str, GitHubHost] | None = None,
    env: TokenEnvironment | None = None,
    accounts: OwnerAccounts = (),
) -> Any:
    """Return the result for a single-path host request, or raise.
    ``LookupError`` signals an unknown method; ``errors.GitHubError`` carries an
    actionable hint. ``github.refresh`` only acknowledges here -- the actual
    aggregate refresh is scheduled by the runtime (see ``Runtime.handle_inbound``).
    """
    if method == "github.status":
        return handlers.github_status(_checkout_path(params), trusted=trusted, env=env, accounts=accounts)
    if method == "github.open":
        return handlers.github_open(_checkout_path(params), trusted=trusted, env=env, accounts=accounts)
    if method == "github.refresh":
        return {"accepted": True}
    if method in (SELECT_PR_METHOD, fix_ci.METHOD):
        return {"accepted": True}
    raise LookupError(method)


def _env_interval() -> int:
    """``AOE_GITHUB_UI_REFRESH_SECS`` override, else the default. A dev/test
    escape hatch used only when the plugin setting is unset."""
    raw = os.environ.get("AOE_GITHUB_UI_REFRESH_SECS")
    if raw is None:
        return DEFAULT_REFRESH_SECS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_REFRESH_SECS


def _rate_limit_notify_params(notice: dict[str, Any]) -> dict[str, Any]:
    """``ui.notify`` params for a rate-limit backoff. Global (no ``session``): the
    limit is token/IP-bound, not per-session. A known GraphQL reset gets a
    countdown (``ceil`` minutes, clamped to >=1 so an active backoff never shows
    "~0m", plus the local wall-clock time); the REST fallback has no real reset,
    so it stays generic rather than quoting the fixed 60s throttle as fact."""
    params: dict[str, Any] = {"tone": "warning", "title": "GitHub rate limited"}
    if notice.get("reset_known"):
        seconds = max(0.0, float(notice.get("seconds", 0.0)))
        minutes = max(1, math.ceil(seconds / 60))
        reset_at = datetime.now().astimezone() + timedelta(seconds=seconds)
        params["body"] = f"Resets in ~{minutes}m ({reset_at.strftime('%H:%M')})."
    else:
        params["body"] = "GitHub rate limit hit; showing cached data. Retrying shortly."
    if notice.get("host"):
        params["title"] = f"GitHub rate limited: {notice['host']}"
    return params


def _network_jitter(interval: int) -> float:
    """Positive, bounded jitter for a network deadline. Zero when polling is
    disabled (interval 0); otherwise up to ``NETWORK_JITTER_FRAC`` of the
    interval, capped at ``NETWORK_JITTER_MAX`` seconds."""
    if interval <= 0:
        return 0.0
    return random.uniform(0.0, min(NETWORK_JITTER_MAX, interval * NETWORK_JITTER_FRAC))  # noqa: S311 - not crypto


@dataclass(frozen=True)
class _HostRpcError:
    kind: str | None


@dataclass
class _DisplayedFixCi:
    url: str
    nonce: str | None
    payload: dict[str, Any]


class Runtime:
    """The worker's main-loop runtime. Owns the inbound queue, the outbound host
    RPC correlation, and the periodic refresh. The reader thread is the only
    stdin reader; everything here runs on the main thread."""

    def __init__(self, send: Sink = _send, stdin: Any = None, env: TokenEnvironment | None = None) -> None:
        self.env = env or SystemEnvironment()
        self.trusted_hosts = discover_trusted_hosts(self.env)
        self.send = send
        self.stdin = stdin if stdin is not None else sys.stdin
        self.inbox: queue.Queue[Any] = queue.Queue()
        self.stopped = False
        self.refresh_due = False
        # The session a pending ``github.refresh`` is scoped to, or None for a
        # full (all-session) refresh. Set by handle_inbound, consumed by the loop.
        self._refresh_target: str | None = None
        # Session ids we last pushed UI state for, so a vanished session's
        # row-badge + pane can be removed (ui.state.remove) rather than linger.
        self.pushed_session_ids: set[str] = set()
        # Which PR each session's pane is detailing, keyed by session id. Set by a
        # `github.select_pr` click, and only ever a hint: uistate falls back to the
        # most-actionable PR when the remembered one is no longer in the snapshot,
        # so a merged or closed PR cannot strand the pane on a dead selection.
        # Deliberately in-memory: a stale choice is worth less than the confusion
        # of a restart reopening a PR the user has since moved past.
        self._selected_pr: dict[str, str] = {}
        # The most recent snapshot pushed, so a selection click can repaint without
        # a network round trip. None until the first push (cached replay or refresh).
        self._last_snapshot: dict[str, Any] | None = None
        # Loop state, initialized in run(): the workspace topology seen by the
        # reconciliation, the resolved poll interval, and the next-fire deadlines.
        self._seen_topology: dict[str, tuple[Any, ...]] = {}
        self._interval = 0
        # Enabled session-row chip categories; resolved from settings in run(),
        # all-on until then so the startup push is never accidentally empty.
        self._chip_flags: frozenset[str] = frozenset(CHIP_SETTING_KEYS.values())
        # Whether the row-column status text is shown; resolved in run(), on until.
        self._show_status_text = True
        # Whether snoozed sessions are polled too; re-resolved by every
        # list_sessions() call, off until then so a parked session is not
        # refreshed before the user opted in.
        self._include_snoozed = False
        # Whether the row is the dense form (one-char marks, no words); resolved in
        # run(), off until then so the default payload matches main.
        self._dense_glyphs = False
        self._ignore_submodules = True
        self._required_checks_only = False
        self._approved_overrides_stale_block = False
        self._ignore_bot_approval_recommendations = False
        self._ignored_commenters = graphql.parse_ignored_commenters(DEFAULT_IGNORED_COMMENTERS)
        self._owner_accounts: OwnerAccounts | None = None
        self._suggestion_pair = False
        self._suggestion_mapping_read = False
        self._held_requests: list[dict[str, Any]] | None = None
        self._next_network: float | None = None
        # Own deadline: session refreshes re-arm the network tick and must not postpone discovery.
        self._next_suggestions: float | None = None
        self._next_poll: float | None = None
        self._session_event_due: float | None = None
        self._starting_up = False
        self._suggestions_refresh_due = False
        self._checks_due = False
        self._suggestion_setup_checks: list[dict[str, Any]] = []
        self._suggestion_capacity_detail = ""
        self._suggestion_capacity_pending = False
        # Explicit pane actions are deferred to the main loop, not run while a
        # blocking call_host() is waiting for its own reply. Never retry a send
        # without an explicit new click; an ambiguous timeout may have delivered.
        self._fix_ci_pending: dict[tuple[str, str], None] = {}
        self._fix_ci_tokens: dict[str, _DisplayedFixCi] = {}
        self._active_fix_ci: tuple[str, str] | None = None

    def _read_stdin(self) -> None:
        """Reader thread: drain stdin into the queue, then post ``_EOF``."""
        for raw in self.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            self.inbox.put(msg)
        self.inbox.put(_EOF)

    def call_host(
        self, method: str, params: dict[str, Any], timeout: float = HOST_RPC_TIMEOUT, *, return_error: bool = False
    ) -> Any:
        """Blocking worker->host RPC: send the request, then drain the queue
        until its reply arrives, servicing any inbound host requests meanwhile.
        Returns the result, ``None`` on an error reply (unless the caller opts in
        to a typed error), on EOF (the stream closed -- the runtime is then
        stopping), or on ``timeout`` (a wedged
        host must never freeze the worker; the caller falls back)."""
        req_id = next(_outbound_ids)
        self.send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                item = self.inbox.get(timeout=remaining)
            except queue.Empty:
                return None
            if item is _EOF:
                self.stopped = True
                self.inbox.put(_EOF)  # re-arm so the main loop also sees EOF
                return None
            if item.get("id") == req_id and "method" not in item:
                if return_error and "error" in item:
                    error = item["error"]
                    data = error.get("data") if isinstance(error, dict) else None
                    # Some error replies accompany a kept message. Never claim
                    # refusal when the host reports a queued id or ambiguous data.
                    kind = data.get("kind") if isinstance(data, dict) and "queued_id" not in data else None
                    return _HostRpcError(kind if isinstance(kind, str) and "result" not in item else None)
                return item.get("result")
            self.handle_inbound(item)

    def handle_inbound(self, msg: dict[str, Any]) -> None:
        """Service one host->worker message: answer a request, ignore a stray
        reply. ``github.refresh`` also flags an aggregate refresh for the loop,
        scoped to the firing pane's ``session_id`` when the host forwards one."""
        if "method" not in msg:
            return  # a host reply we are not currently waiting on
        method = msg.get("method", "")
        params = msg.get("params") or {}
        msg_id = msg.get("id")
        if self._handle_notification(method, params):
            return
        if self._held_requests is not None:
            self._held_requests.append(msg)
            return
        # No routing decision is valid until the host actually returned the
        # owner mapping. Fail closed even if the startup read times out, rather
        # than looking up a mapped private repository with the default token.
        if not self._dispatch_inbound(method, params, msg_id):
            return
        if method == "github.refresh":
            # A clicked pane is one session; refresh just that one. A string id
            # scopes it; anything else (absent/null/non-string) falls back to a
            # full refresh, so an older host that forwards no session id behaves
            # as before.
            sid = params.get("session_id")
            self._refresh_target = sid if isinstance(sid, str) else None
            self.refresh_due = True
        elif method == SELECT_PR_METHOD:
            self._select_pr(params)
        elif method == fix_ci.METHOD:
            self._queue_fix_ci(params)

    def _queue_fix_ci(self, params: Any) -> None:
        if not isinstance(params, dict):
            return
        sid, url, nonce = params.get("session_id"), params.get("pr"), params.get("nonce")
        if not isinstance(sid, str) or not sid or not isinstance(url, str) or not url or len(url) > 512:
            return
        request = (sid, url)
        displayed = self._fix_ci_tokens.get(sid)
        if not isinstance(nonce, str) or displayed is None or (displayed.url, displayed.nonce) != (url, nonce):
            return
        # A nonce binds the action to the latest displayed pane and is spent on
        # the first click. It is not proof of human intent, but stops forged
        # cross-session targets and replays of a previously rendered action.
        displayed.nonce = None
        if request == self._active_fix_ci or request in self._fix_ci_pending:
            return
        if len(self._fix_ci_pending) >= 32:
            self._notify_fix_ci(sid, "Fix CI queue is full. Nothing sent; retry after other requests finish.")
            self._rearm_fix_ci(sid, url)
            return
        self._fix_ci_pending[request] = None

    def _notify_fix_ci(self, sid: str, message: str, *, ok: bool = False) -> None:
        self.send(
            {
                "jsonrpc": "2.0",
                "id": next(_outbound_ids),
                "method": UI_NOTIFY,
                "params": {
                    "session_id": sid,
                    "title": "GitHub: Fix CI",
                    "tone": "success" if ok else "warn",
                    "body": message,
                },
            }
        )

    def _run_fix_ci(self) -> None:
        if not self._fix_ci_pending:
            return
        request = next(iter(self._fix_ci_pending))
        del self._fix_ci_pending[request]
        sid, url = request
        self._active_fix_ci = request
        retry = True
        attempted_delivery = False
        try:
            snapshot = self.run_refresh(force=True, only_session=sid)
            target = fix_ci.from_snapshot(snapshot, sid, url, self.trusted_hosts)
            retry = snapshot is None or target is not None
            if target is None:
                self._notify_fix_ci(sid, "No verified failing checks for this checkout PR. Nothing sent.")
                return
            if self.stopped:
                return
            attempted_delivery = True
            result = self.call_host(
                fix_ci.MESSAGE_METHOD,
                {"session_id": sid, "message": target.prompt()},
                timeout=MESSAGE_RPC_TIMEOUT,
                return_error=True,
            )
            if isinstance(result, dict) and result.get("disposition") in ("sent", "steered", "queued"):
                self._notify_fix_ci(sid, f"Draft fix request {result['disposition']} to the session.", ok=True)
            elif isinstance(result, _HostRpcError) and result.kind in fix_ci.DEFINITE_REFUSALS:
                self._notify_fix_ci(sid, f"Host refused delivery ({result.kind}). Nothing sent.")
            else:
                self._notify_fix_ci(sid, "Could not confirm delivery. Check the session before retrying.")
        except Exception:  # noqa: BLE001 - malformed host or snapshot must not stop the worker
            message = (
                "Could not confirm delivery. Check the session before retrying."
                if attempted_delivery
                else "Could not verify the checkout PR. Nothing sent."
            )
            self._notify_fix_ci(sid, message)
        finally:
            self._active_fix_ci = None
            if retry and not self.stopped:
                self._rearm_fix_ci(sid, url)

    def _handle_notification(self, method: str, params: Any) -> bool:
        """Set main-loop flags for host notifications, including during an outbound RPC."""
        if method == SUGGESTIONS_REFRESH:
            self._suggestions_refresh_due = True
            return True
        if method == SUGGESTIONS_CHECKS_RUN:
            self._checks_due = True
            return True
        return self._schedule_session_reconciliation(method, params)

    def _schedule_session_reconciliation(self, method: str, params: Any) -> bool:
        """Consume topology-invalidating notifications without replying or calling the host.

        The event summary may be stale (or absent for deletions); obtain an
        authoritative session list on the main loop, not recursively while
        call_host waits for a reply. Keep the first deadline so sustained
        activity cannot starve reconciliation, and coalesce the rest of the burst.
        """
        invalidates = method == SESSION_LIFECYCLE_CHANGED or (
            method == PLUGIN_SETTINGS_CHANGED
            and isinstance(params, dict)
            and isinstance(params.get("changed_keys"), list)
            and INCLUDE_SNOOZED_SETTING_KEY in params["changed_keys"]
        )
        if invalidates:
            # During startup the interval is not resolved yet: retain events
            # received in host RPCs, then discard them if polling is disabled.
            if self._next_poll is None and not self._starting_up:
                self._session_event_due = None
            elif self._session_event_due is None:
                self._session_event_due = time.monotonic() + SESSION_EVENT_COALESCE_SECS
        return invalidates

    def _dispatch_inbound(self, method: str, params: dict[str, Any], msg_id: Any) -> bool:
        """Answer one request; report whether loop-side actions may proceed."""
        if self._block_unmapped_request(method, msg_id):
            return False
        try:
            result = dispatch(
                method, params, trusted=self.trusted_hosts, env=self.env, accounts=self._owner_accounts or ()
            )
        except Exception as exc:  # noqa: BLE001 - any failure becomes a JSON-RPC error
            if isinstance(msg_id, int):
                self.send(error_response(msg_id, exc))
            return False
        if isinstance(msg_id, int):
            self.send(result_response(msg_id, result))
        return True

    def _block_unmapped_request(self, method: str, msg_id: Any) -> bool:
        """Keep status fail-soft; open must not invent a compare URL on unknown routing."""
        if self._owner_accounts is not None or method not in {"github.status", "github.open"}:
            return False
        if not isinstance(msg_id, int):
            return True
        exc = OwnerAccountsUnavailableError()
        if method == "github.status":
            self.send(
                result_response(
                    msg_id,
                    {
                        "summary": str(exc),
                        "repo": None,
                        "host": None,
                        "branch": None,
                        "pulls": [],
                        "error": {"kind": exc.kind, "hint": str(exc)},
                    },
                )
            )
        else:
            self.send(error_response(msg_id, exc))
        return True

    def _select_pr(self, params: dict[str, Any]) -> None:
        """Point one session's pane at a different PR and repaint from cache.

        No network: the snapshot already holds every PR in the session, so this only
        changes which one the pane details. Repainting from the cached snapshot is
        also what keeps the host's UI revision moving, which is how the clicked row
        stops spinning; a refresh here would make picking a PR cost GitHub quota.
        """
        sid = params.get("session_id")
        key = params.get("pr")
        if not isinstance(sid, str) or not isinstance(key, str) or not key:
            return
        self._selected_pr[sid] = key
        if self._last_snapshot is not None:
            # Fail-soft like the other two push sites. ``handle_inbound`` wraps only
            # its ``dispatch`` call, so this runs unguarded and a raise would reach
            # the equally unguarded ``handle_inbound`` call in ``run``, ending the
            # main loop: one bad click would freeze every session's pane until the
            # daemon restarted the worker. The mapper is total against absent
            # fields, not wrongly typed ones, and ``_last_snapshot`` can hold a
            # drifted shape replayed from the on-disk cache.
            with contextlib.suppress(Exception):
                self._push_snapshot(self._last_snapshot)

    def list_sessions(self, timeout: float = HOST_RPC_TIMEOUT) -> list[dict[str, Any]] | None:
        """Active session list, or ``None`` if the host did not answer with one.
        ``None`` (timeout/error/garbage) is distinct from an empty list: a
        transient failure must never be read as "no sessions", which would prune
        every session's UI.

        Archived and trashed sessions are dropped here, the single chokepoint every
        consumer reads (#41): they are inactive by definition, so polling them only
        burns the user's GitHub quota, and trashed sessions in particular can pile
        up in the hundreds and exhaust the host's per-plugin UI-state quota,
        starving live sessions' panes. Filtering at the source (not just in the
        snapshot) keeps local session reconciliation consistent, it compares these
        ids against the pushed set, so a snapshot-only filter would diff the dropped
        session forever and refresh every tick. A previously-pushed session that
        becomes archived or trashed simply drops out of the list and the refresh
        reconcile removes its UI slots, same path as a vanished session.

        Snoozed sessions are dropped the same way unless ``include_snoozed_sessions``
        opts in. The host keeps storing and serving ``row-badge``/``row-column`` for
        a snoozed session (the row is only sunk, not hidden), so a user who wants a
        parked row to keep tracking PR state can opt in; the default treats a snooze
        as the "stop spending quota on this" signal it usually is.

        The ``exclude`` param filters server-side so the host never even
        enumerates those sessions; a host too old to honor it ignores the param and
        returns everything, so the client-side filter below still drops them (a
        host that ignores ``exclude`` predates the per-entry ``trashed`` field, so
        it cannot drop those client-side, which is exactly the exhaustion the
        host-side ``exclude`` fixes)."""
        # Re-read the opt-in on every call: the host writes settings without
        # restarting the worker, so a value cached at startup would never flip.
        # Its read shares this call's timeout, so the reconciliation's short deadline
        # bounds both RPCs rather than the setting read stalling the tick alone.
        self._include_snoozed = self.resolve_include_snoozed(timeout)
        exclude = ["archived", "trashed"] if self._include_snoozed else ["archived", "snoozed", "trashed"]
        result = self.call_host(SESSIONS_LIST, {"exclude": exclude}, timeout=timeout)
        sessions = result.get("sessions") if isinstance(result, dict) else None
        if not isinstance(sessions, list):
            return None
        # Each entry must carry a string id. A malformed entry (e.g. `{}`) would
        # otherwise drop out of the snapshot and be read as a vanished session,
        # pruning live UI; treat a garbage list as "no answer" instead.
        if not all(isinstance(s, dict) and isinstance(s.get("id"), str) for s in sessions):
            return None
        # Fallback for a host that ignored `exclude`: drop archived, and snoozed
        # too unless the user opted into keeping those parked rows live.
        if self._include_snoozed:
            return [s for s in sessions if not s.get("archived")]
        return [s for s in sessions if not s.get("archived") and not s.get("snoozed")]

    def _bind_fix_ci_action(self, sid: str, payload: dict[str, Any]) -> None:
        self._fix_ci_tokens.pop(sid, None)
        for block in payload.get("blocks") or []:
            if block.get("method") == fix_ci.METHOD:
                nonce = secrets.token_urlsafe(24)
                block["params"]["nonce"] = nonce
                self._fix_ci_tokens[sid] = _DisplayedFixCi(block["params"]["pr"], nonce, payload)
                return

    def _rearm_fix_ci(self, sid: str, url: str) -> None:
        """Replace only the still-displayed spent action; never replay a request."""
        displayed = self._fix_ci_tokens.get(sid)
        if displayed is None or displayed.url != url or displayed.nonce is not None:
            return
        # A failed refresh may not have repainted the pane (including with
        # polling disabled). Give the user a new single-use token to retry.
        with contextlib.suppress(Exception):
            payload = copy.deepcopy(displayed.payload)
            self._bind_fix_ci_action(sid, payload)
            self.send(
                {
                    "jsonrpc": "2.0",
                    "id": next(_outbound_ids),
                    "method": UI_STATE_SET,
                    "params": {
                        "slot": uistate.PANE_SLOT[0],
                        "id": uistate.PANE_SLOT[1],
                        "session_id": sid,
                        "payload": payload,
                    },
                }
            )

    def _push_snapshot(self, snapshot: dict[str, Any]) -> set[str]:
        """Emit ``ui.state.set`` for every session in the snapshot and return the
        set of session ids pushed. Shared by the live refresh and the startup
        replay so both render through the same offline-pure UI mapping."""
        # Kept so a PR selection can repaint from what is already on screen without
        # spending GitHub quota (see _select_pr).
        self._last_snapshot = snapshot
        current_ids: set[str] = set()
        for params in uistate.snapshot_ui_state_params(
            snapshot,
            chips_on=self._chip_flags,
            show_column=self._show_status_text,
            dense_glyphs=self._dense_glyphs,
            selected=self._selected_pr,
        ):
            sid = params.get("session_id")
            if isinstance(sid, str):
                current_ids.add(sid)
                if params.get("slot") == uistate.PANE_SLOT[0]:
                    self._bind_fix_ci_action(sid, params["payload"])
            # An empty payload (only the row-column emits one, when a session
            # has no open PR and no error) means "nothing to show": clear any
            # stale cell via remove rather than a set the host rejects for a
            # missing `text` field.
            method = UI_STATE_REMOVE if not params.get("payload") else UI_STATE_SET
            self.send(
                {
                    "jsonrpc": "2.0",
                    "id": next(_outbound_ids),
                    "method": method,
                    "params": params,
                }
            )
        return current_ids

    def _mapping_provenance(self) -> list[list[str]] | None:
        """Normalized, non-secret routing metadata for persisted snapshot replay."""
        if self._owner_accounts is None:
            return None
        return sorted([[owner.casefold(), login] for owner, login in self._owner_accounts])

    def _replay_cached(self, sessions: list[dict[str, Any]]) -> None:
        """Paint last-known data from the persisted snapshot before the cold
        network refresh runs, so a restart is not blank for the whole fan-out.
        Filtered to sessions that still exist (session ids are stable across a
        restart), so a session removed while the daemon was down leaves no ghost
        row; the subsequent full refresh reconciles the rest. Each replayed row
        is marked stale so it does not claim to be freshly fetched. Fully
        fail-soft: a bad cache never blocks the real refresh."""
        with contextlib.suppress(Exception):
            snapshot = refresh.load_snapshot()
            provenance = self._mapping_provenance()
            if snapshot is None or provenance is None or snapshot.get("owner_accounts") != provenance:
                # Older caches have no routing provenance. A cold refresh is
                # safer than repainting previous-account private data.
                return
            live_ids = {s["id"] for s in sessions if isinstance(s, dict) and isinstance(s.get("id"), str)}
            cached = [s for s in snapshot["sessions"] if isinstance(s, dict) and s.get("session_id") in live_ids]
            for session in cached:
                freshness = session.get("freshness")
                if isinstance(freshness, dict):
                    session["freshness"] = {**freshness, "stale": True}
            if not cached:
                return
            self.pushed_session_ids |= self._push_snapshot({**snapshot, "sessions": cached})

    def _ensure_owner_mapping(
        self, sessions: list[dict[str, Any]], *, only_session: str | None
    ) -> OwnerAccounts | None:
        self._owner_accounts = self.resolve_owner_accounts()
        if self._owner_accounts is not None:
            return self._owner_accounts
        # Observe topology even though routing is unavailable. The regular
        # network/manual refresh retries the mapping, not every reconciliation.
        if only_session is None:
            self._seen_topology = self._session_topology(sessions)
        return None

    def run_refresh(
        self,
        sessions: list[dict[str, Any]] | None = None,
        *,
        force: bool = False,
        only_session: str | None = None,
    ) -> dict[str, Any] | None:
        """Build the aggregate snapshot from the session list and reconcile UI
        state: push each current session's row-badge + pane, then remove the
        slots of any session that has since vanished. Fail-soft: a host error, a
        bad workspace, or a closed pipe never raises. Skips entirely (no prune)
        when the session list is unavailable, so a transient failure cannot wipe
        live UI. ``force`` bypasses the GraphQL TTL so a user-clicked refresh
        fetches live CI/review data instead of a cache hit, and a rate-limited
        forced refresh also emits one ``ui.notify`` with the reset countdown.

        ``only_session`` scopes the refresh to one session (a clicked pane's
        ``Refresh``): the fan-out covers just that session, and the push is
        additive (no prune), so refreshing one pane never removes another
        session's slots. Vanished-session cleanup stays the job of the full
        background refresh. Returns the new snapshot, or None if the refresh
        failed; callers performing an action must not reuse a prior snapshot."""
        if force:
            self.trusted_hosts = discover_trusted_hosts(self.env, self.trusted_hosts)
        if sessions is None:
            sessions = self.list_sessions()
        if sessions is None:
            return None
        if only_session is not None:
            sessions = [s for s in sessions if s.get("id") == only_session]
        with contextlib.suppress(Exception):
            accounts = self._ensure_owner_mapping(sessions, only_session=only_session)
            if accounts is None:
                return None
            self._ignore_submodules = self.resolve_ignore_submodules()
            self._required_checks_only = self.resolve_required_checks_only()
            self._ignored_commenters = self.resolve_ignored_commenters()
            self._approved_overrides_stale_block = self.resolve_approved_overrides_stale_block()
            self._ignore_bot_approval_recommendations = self.resolve_ignore_bot_approval_recommendations()
            snapshot = refresh.build_snapshot(
                sessions,
                env=self.env,
                trusted=self.trusted_hosts,
                force=force,
                settings=refresh.SnapshotSettings(
                    ignore_submodules=self._ignore_submodules,
                    required_checks_only=self._required_checks_only,
                    ignored_commenters=self._ignored_commenters,
                    approved_overrides_stale_block=self._approved_overrides_stale_block,
                    ignore_bot_approval_recommendations=self._ignore_bot_approval_recommendations,
                    owner_accounts=accounts,
                ),
            )
            current_ids = self._push_snapshot(snapshot)
            if only_session is None:
                # Full refresh: the snapshot is the whole truth, so a session
                # that dropped out has vanished and its slots are pruned.
                for sid in self.pushed_session_ids - current_ids:
                    self._fix_ci_tokens.pop(sid, None)
                    for slot, slot_id in (uistate.ROW_BADGE_SLOT, uistate.ROW_COLUMN_SLOT, uistate.PANE_SLOT):
                        self.send(
                            {
                                "jsonrpc": "2.0",
                                "id": next(_outbound_ids),
                                "method": UI_STATE_REMOVE,
                                "params": {"slot": slot, "id": slot_id, "session_id": sid},
                            }
                        )
                self._seen_topology = self._session_topology(sessions)
                self.pushed_session_ids = current_ids
                # Persist the full snapshot so the next worker start can repaint
                # this data instantly instead of blocking on a cold refresh.
                refresh.save_snapshot({**snapshot, "owner_accounts": self._mapping_provenance()})
            else:
                # Scoped refresh: only the target was fetched, so an absence
                # means "not refreshed", not "vanished". Add what was pushed
                # and leave every other session's tracking and slots intact.
                self.pushed_session_ids |= current_ids
            # A forced refresh that hit a rate limit carries a one-shot notice
            # (build_snapshot only adds it on force=True). Tell the user why the
            # refresh showed no change, at most once per backoff window.
            notice = snapshot.get("rate_limit_notice")
            if notice:
                self.send(
                    {
                        "jsonrpc": "2.0",
                        "id": next(_outbound_ids),
                        "method": UI_NOTIFY,
                        "params": _rate_limit_notify_params(notice),
                    }
                )
            return snapshot
        return None

    @staticmethod
    def _session_topology(sessions: list[dict[str, Any]]) -> dict[str, tuple[Any, ...]]:
        """Fingerprint attached repositories so same-ID topology changes refresh."""
        topology = {}
        for session in sessions:
            sid = session.get("id")
            if not isinstance(sid, str):
                continue
            repos = session.get("workspace_repos")
            attached = (
                tuple(
                    (repo.get("source_path"), repo.get("branch"), repo.get("worktree_path"))
                    for repo in repos
                    if isinstance(repo, dict)
                )
                if isinstance(repos, list)
                else ()
            )
            topology[sid] = (session.get("project_path"), attached)
        return topology

    def resolve_interval(self) -> int:
        """Poll period in seconds. Precedence: the host-persisted
        ``ui_refresh_secs`` setting (``config.get``) > the env override >
        ``DEFAULT_REFRESH_SECS``."""
        if self.stopped:
            return _env_interval()
        result = self.call_host(CONFIG_GET, {"key": REFRESH_SETTING_KEY})
        if isinstance(result, dict):
            value = result.get("value")
            # bool is an int subclass; a toggle value is not a valid interval.
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
        return _env_interval()

    def resolve_chip_flags(self) -> frozenset[str]:
        """Enabled session-row chip categories from the boolean plugin settings
        (``config.get``). Each defaults on, so a missing/unanswered setting keeps
        the chip visible rather than silently hiding state the user did not opt
        out of."""
        return frozenset(
            category for key, category in CHIP_SETTING_KEYS.items() if self._setting_bool(key, default=True)
        )

    def resolve_include_snoozed(self, timeout: float = HOST_RPC_TIMEOUT) -> bool:
        """Whether snoozed sessions keep being polled (``include_snoozed_sessions``).
        Off on the first answer: a snoozed row is parked, so polling it spends the
        user's GitHub quota on state they set aside. A failed read keeps the last
        value instead, because dropping the snoozed ids changes the session
        topology: reconciliation then runs a full refresh whose prune removes the
        parked rows' slots. ``timeout`` bounds the read so a caller on a short
        deadline (session reconciliation) is not stalled by the default."""
        return self._setting_bool(INCLUDE_SNOOZED_SETTING_KEY, default=self._include_snoozed, timeout=timeout)

    def resolve_dense_glyphs(self) -> bool:
        """Whether the session row uses the dense form (``dense_row_badge_glyphs``):
        one-character marks on each badge chip and no row-column words. Off by
        default so the shipped payload is unchanged; the payload is shared, so with
        it on the web chip shows the same mark beside its icon."""
        return self._setting_bool(DENSE_GLYPHS_SETTING_KEY, default=False)

    def resolve_ignore_submodules(self) -> bool:
        return self._setting_bool(IGNORE_SUBMODULES_SETTING_KEY, default=self._ignore_submodules)

    def resolve_required_checks_only(self) -> bool:
        return self._setting_bool(REQUIRED_CHECKS_SETTING_KEY, default=self._required_checks_only)

    def resolve_approved_overrides_stale_block(self) -> bool:
        return self._setting_bool(
            APPROVED_OVERRIDES_STALE_BLOCK_SETTING_KEY, default=self._approved_overrides_stale_block
        )

    def resolve_ignore_bot_approval_recommendations(self) -> bool:
        return self._setting_bool(
            IGNORE_BOT_APPROVAL_RECOMMENDATIONS_SETTING_KEY, default=self._ignore_bot_approval_recommendations
        )

    def resolve_ignored_commenters(self) -> frozenset[str]:
        if self.stopped:
            return self._ignored_commenters
        result = self.call_host(CONFIG_GET, {"key": IGNORED_COMMENTERS_SETTING_KEY})
        if isinstance(result, dict) and isinstance(result.get("value"), str):
            return graphql.parse_ignored_commenters(result["value"])
        return self._ignored_commenters

    def load_owner_accounts(self) -> None:
        self._held_requests = []
        try:
            # Config reads can exceed half a second on a busy host. Use the
            # ordinary bounded RPC timeout, holding requests until the mapping
            # actually arrives or the read definitively fails.
            self._owner_accounts = self.resolve_owner_accounts()
        finally:
            held, self._held_requests = self._held_requests, None
        for msg in held:
            self.handle_inbound(msg)

    def resolve_owner_accounts(self, timeout: float = HOST_RPC_TIMEOUT) -> OwnerAccounts | None:
        if self.stopped:
            return self._owner_accounts
        result = self.call_host(CONFIG_GET, {"key": OWNER_ACCOUNTS_SETTING_KEY}, timeout=timeout)
        if not isinstance(result, dict) or "value" not in result:
            return self._owner_accounts
        rows = result["value"]
        if rows is None:
            return ()
        if not isinstance(rows, list):
            return self._owner_accounts
        pairs: list[tuple[str, str]] = []
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            owner = row.get(OWNER_ACCOUNTS_OWNER_FIELD)
            login = row.get(OWNER_ACCOUNTS_LOGIN_FIELD)
            if not isinstance(owner, str) or not isinstance(login, str):
                continue
            owner, login = owner.strip(), login.strip()
            if not owner or not login or owner.lower() in seen:
                continue
            seen.add(owner.lower())
            pairs.append((owner, login))
        return tuple(pairs)

    def _setting_bool(self, key: str, *, default: bool, timeout: float = HOST_RPC_TIMEOUT) -> bool:
        if self.stopped:
            return default
        result = self.call_host(CONFIG_GET, {"key": key}, timeout=timeout)
        if isinstance(result, dict) and isinstance(result.get("value"), bool):
            return bool(result["value"])
        return default

    def _refresh_and_reset(
        self,
        sessions: list[dict[str, Any]] | None = None,
        *,
        force: bool = False,
        only_session: str | None = None,
    ) -> None:
        """Refresh and push the network tick out.
        A scoped refresh leaves other sessions in ``pushed_session_ids``, so
        tracking for other sessions and their UI slots remains intact."""
        self.run_refresh(sessions, force=force, only_session=only_session)
        self._rearm_network()

    def _rearm_network(self) -> None:
        if self._next_network is not None:
            self._next_network = time.monotonic() + self._interval + _network_jitter(self._interval)

    def _run_suggestions(self) -> None:
        self._refresh_suggestions()
        # Re-arm only after discovery: a slow one must not leave the deadline in the past.
        if self._next_suggestions is not None:
            self._next_suggestions = time.monotonic() + self._interval + _network_jitter(self._interval)

    def _enabled_criteria(self) -> set[str] | None:
        """Criteria the host left on, or ``None`` when it did not answer. Silence
        must never read as "all on": a disabled criterion may not cost a request."""
        result = self.call_host(SUGGESTIONS_SOURCES, {})
        sources = result.get("sources") if isinstance(result, dict) else None
        if not isinstance(sources, list):
            return None
        return {
            source["criterion"]
            for source in sources
            if isinstance(source, dict) and source.get("enabled") is True and isinstance(source.get("criterion"), str)
        }

    def _project_repos(self) -> set[str]:
        """``owner/repo`` of each registered project, from the host's project
        list and each checkout's origin. No host answer raises: an unknown project scope
        must not read as an empty one and drop the last good ``new_issues``."""
        result = self.call_host(PROJECTS_LIST, {})
        projects = result.get("projects") if isinstance(result, dict) else None
        if not isinstance(projects, list):
            raise TypeError("The host did not report the registered projects")
        repos: set[str] = set()
        for project in projects:
            path = project.get("path") if isinstance(project, dict) else None
            repo = refresh.checkout_repo(path) if isinstance(path, str) and path else None
            if repo:
                repos.add(repo.lower())
        return repos

    def _new_issue_projects(self, enabled: set[str], settings: dict[str, Any]) -> set[str]:
        if "new_issues" not in enabled or any(
            suggestions.parse_csv(settings.get(key), grammar)
            for key, grammar in (
                ("suggestion_repositories", suggestions.REPO_RE),
                ("suggestion_organizations", suggestions.ORG_RE),
                ("suggestion_new_issue_repositories", suggestions.REPO_RE),
                ("suggestion_new_issue_organizations", suggestions.ORG_RE),
            )
        ):
            return set()
        return self._project_repos()

    def _suggestion_settings(self, keys: tuple[str, ...] = SUGGESTION_SETTING_KEYS) -> dict[str, Any]:
        settings: dict[str, Any] = {}
        for key in keys:
            result = self.call_host(CONFIG_GET, {"key": key})
            if not isinstance(result, dict):
                raise TypeError(f"Failed to read suggestion setting {key!r}")
            settings[key] = result.get("value")
        return settings

    def _send_suggestions(self, method: str, params: dict[str, Any]) -> None:
        self.send({"jsonrpc": "2.0", "id": next(_outbound_ids), "method": method, "params": params})

    def _suggestion_accounts(self) -> OwnerAccounts:
        """Use the last acknowledged mapping; unknown must not mean default."""
        if not (self._suggestion_pair and self._suggestion_mapping_read):
            self._owner_accounts = self.resolve_owner_accounts()
            self._suggestion_mapping_read = self._suggestion_pair
        if self._owner_accounts is None:
            raise OwnerAccountsUnavailableError
        return self._owner_accounts

    def _refresh_suggestions(self) -> None:
        """Publish a complete snapshot of the enabled criteria; on any failure
        report ``suggestions.error`` and let the host keep its last good snapshot."""
        if self.stopped:
            return
        member_grouping: suggestions.MemberGrouping | None = None
        try:
            enabled = self._enabled_criteria()
            if enabled is None:
                raise RuntimeError("The host did not report which suggestion sources are enabled")  # noqa: TRY301
            if not enabled:
                items: list[dict[str, Any]] = []
            else:
                # Before any settings or project reads: a rate-limited budget skips the whole discovery.
                accounts = self._suggestion_accounts()
                if not accounts:
                    suggestions.check_backoff(enabled & set(suggestions.CRITERIA))
                settings = self._suggestion_settings()
                limit_mine = settings.get("suggestion_limit_mine", suggestions.DEFAULT_CATEGORY_LIMIT)
                limit_others = settings.get("suggestion_limit_others", suggestions.DEFAULT_CATEGORY_LIMIT)
                limit_issue = settings.get("suggestion_limit_issue", suggestions.DEFAULT_CATEGORY_LIMIT)
                member_grouping = suggestions.requested_member_grouping(settings.get("member_grouping"))
                items = suggestions.fetch_suggestions(
                    member_grouping=member_grouping,
                    accounts=accounts,
                    enabled=enabled,
                    repos_raw=settings["suggestion_repositories"],
                    orgs_raw=settings["suggestion_organizations"],
                    new_repos_raw=settings["suggestion_new_issue_repositories"],
                    new_orgs_raw=settings["suggestion_new_issue_organizations"],
                    ignore_raw=settings["suggestion_ignore"],
                    suppress_decided_reviews_raw=settings["suggestion_suppress_decided_reviews"],
                    limit_raw=settings["suggestion_limit"],
                    limit_mine=limit_mine,
                    limit_others=limit_others,
                    limit_issue=limit_issue,
                    ref_parts=(
                        settings["suggestion_ref_org"],
                        settings["suggestion_ref_repo"],
                        settings["suggestion_ref_number"],
                    ),
                    project_repos=self._new_issue_projects(enabled, settings),
                    env=self.env,
                )
        except Exception as exc:  # noqa: BLE001 - report failure, keep the host's last good snapshot
            self._send_suggestions(
                SUGGESTIONS_ERROR,
                {"message": suggestions.clamp(str(exc) or type(exc).__name__, suggestions.ERROR_BYTES)},
            )
            return
        params: dict[str, Any] = {"items": items}
        if member_grouping is not None:
            params["groups"] = member_grouping.groups
        result = self.call_host(SUGGESTIONS_SET, params)
        if not isinstance(result, dict) or result.get("ok") is not True:
            # The host validates the whole snapshot and drops it on one bad item; surface that.
            logging.getLogger(__name__).warning("host did not accept the suggestions snapshot: %r", result)
            self._send_suggestions(SUGGESTIONS_ERROR, {"message": "The host rejected the suggestions snapshot"})
            return
        detail = member_grouping.capacity_detail() if member_grouping is not None else ""
        if detail != self._suggestion_capacity_detail:
            self._suggestion_capacity_detail = detail
            self._suggestion_capacity_pending = True
        # Startup computes the other checks just after discovery. Do not replace
        # them with a capacity-only report before that combined publication.
        if self._suggestion_capacity_pending and not self._starting_up:
            self._send_setup_checks()

    def _publish_checks(self) -> None:
        """Evaluate the setup checks and replace the host's list; if the
        evaluation itself breaks, publish one failing check instead of nothing."""
        if self.stopped:
            return
        try:
            enabled = self._enabled_criteria()
            # Only the scope keys: a failed read of an unrelated setting must not hide the checks.
            settings = self._suggestion_settings(("suggestion_repositories", "suggestion_organizations"))
            accounts = self._suggestion_accounts()
            routing: dict[str, Any] = {}
            if accounts:
                routing.update(accounts=accounts, enabled=enabled)
                if enabled:
                    routing["ignore_raw"] = self._suggestion_settings(("suggestion_ignore",))["suggestion_ignore"]
                if enabled and "new_issues" in enabled:
                    extra = self._suggestion_settings(
                        ("suggestion_new_issue_repositories", "suggestion_new_issue_organizations")
                    )
                    routing.update(
                        new_repos_raw=extra["suggestion_new_issue_repositories"],
                        new_orgs_raw=extra["suggestion_new_issue_organizations"],
                        project_repos=self._new_issue_projects(enabled, {**settings, **extra}),
                    )
            report = checks.run_checks(
                **routing,
                mentioned_enabled=None if enabled is None else "mentioned" in enabled,
                repos_raw=settings["suggestion_repositories"],
                orgs_raw=settings["suggestion_organizations"],
                env=self.env,
            )
        except Exception as exc:  # a broken check run must still tell the user
            logging.getLogger(__name__).warning("setup checks failed", exc_info=True)
            detail = str(exc) or type(exc).__name__
            report = [checks.check("checks_error", "Setup checks could not run", "fail", detail, "See the worker log.")]
        self._suggestion_setup_checks = report
        self._send_setup_checks()

    def _send_setup_checks(self) -> None:
        report = list(self._suggestion_setup_checks)
        if self._suggestion_capacity_detail:
            report.append(
                checks.check(
                    "suggestions_capacity",
                    "Grouped suggestion capacity",
                    "warn",
                    self._suggestion_capacity_detail,
                    "Reduce the repository scope or wait for members to leave the stack.",
                )
            )
        result = self.call_host(SUGGESTIONS_CHECKS_SET, {"checks": report})
        if not isinstance(result, dict) or result.get("ok") is not True:
            logging.getLogger(__name__).warning("host did not accept the setup checks: %r", result)
        else:
            self._suggestion_capacity_pending = False

    def _service_ticks(self) -> None:
        """Run a pending explicit pane action and whichever refresh is due: an
        inbound github.refresh, local reconciliation, or the network tick."""
        self._run_fix_ci()
        # Take the flag before the checks run: a notification that arrives while they do stays pending.
        suggestions_due = self._suggestions_refresh_due
        self._suggestions_refresh_due = False
        if suggestions_due:
            # A refresh or a sources change: the checks depend on both the enabled
            # sources and the scope settings, so they must not outlive them.
            self._checks_due = True
        self._suggestion_pair = self._checks_due and suggestions_due
        self._suggestion_mapping_read = False
        try:
            if self._checks_due:
                self._checks_due = False
                self._publish_checks()
            if suggestions_due:
                self._run_suggestions()
        finally:
            self._suggestion_pair = self._suggestion_mapping_read = False
        if self.refresh_due:
            self.refresh_due = False
            target = self._refresh_target
            self._refresh_target = None
            self._refresh_and_reset(force=True, only_session=target)
        now = time.monotonic()
        if self._next_poll is not None and (
            now >= self._next_poll or (self._session_event_due is not None and now >= self._session_event_due)
        ):
            # Take the invalidation before calling the host: a notification
            # handled by call_host during either the list or refresh must remain
            # pending for the next iteration.
            self._session_event_due = None
            sessions = self.list_sessions(SESSION_LIST_TIMEOUT)
            if sessions is not None and self._session_topology(sessions) != self._seen_topology:
                self._refresh_and_reset(sessions)
            # A failed list is not an empty list. Keep the previous UI and retry
            # sooner, but never spin on a wedged host.
            delay = SESSION_RETRY_SECS if sessions is None else SESSION_RECONCILE_SECS
            self._next_poll = time.monotonic() + delay
        if self._next_network is not None and now >= self._next_network:
            self.run_refresh()
            self._rearm_network()
        if self._next_suggestions is not None and now >= self._next_suggestions:
            self._run_suggestions()

    def _wait_timeout(self) -> float | None:
        """How long the loop may block on the inbox. A flag raised while an RPC was waiting
        has no queued message to wake it, so pending work means no wait at all."""
        if self._fix_ci_pending or self.refresh_due or self._suggestions_refresh_due or self._checks_due:
            return 0.0
        event_due = self._session_event_due if self._next_poll is not None else None
        wakes = [t for t in (self._next_network, self._next_suggestions, self._next_poll, event_due) if t is not None]
        return max(0.0, min(wakes) - time.monotonic()) if wakes else None

    def run(self) -> None:
        self._starting_up = True
        threading.Thread(target=self._read_stdin, daemon=True).start()
        self.load_owner_accounts()
        # Resolve chip-visibility settings before the first push so the startup
        # row reflects the user's choices, not the all-on default.
        self._chip_flags = self.resolve_chip_flags()
        self._show_status_text = self._setting_bool(STATUS_TEXT_SETTING_KEY, default=True)
        self._dense_glyphs = self.resolve_dense_glyphs()
        self._ignore_submodules = self.resolve_ignore_submodules()
        self._required_checks_only = self.resolve_required_checks_only()
        # Paint last-known data instantly from the persisted snapshot, then run
        # the (cold, serial) network refresh that replaces it. One session list
        # feeds both so startup makes a single sessions.list call.
        sessions = self.list_sessions()
        if sessions is not None:
            if self._owner_accounts is not None:
                self._replay_cached(sessions)
        else:
            # Preserve the second startup attempt, but retain its outcome to
            # choose the initial reconciliation deadline.
            sessions = self.list_sessions()
        if sessions is not None:
            self.run_refresh(sessions)
        # Suggestions do not depend on AoE sessions, so they run even with none.
        self._suggestion_pair = True
        self._suggestion_mapping_read = False
        try:
            self._refresh_suggestions()
            # Checks run here and on explicit refresh, not on a timer.
            self._publish_checks()
        finally:
            self._suggestion_pair = self._suggestion_mapping_read = False
        self._interval = self.resolve_interval()
        # interval 0 disables all background polling (startup + on github.refresh
        # still push); otherwise lifecycle notifications and periodic local
        # reconciliation notice session changes, and the separate network tick
        # catches external PR/state changes.
        now = time.monotonic()
        self._next_network = now + self._interval + _network_jitter(self._interval) if self._interval > 0 else None
        self._next_suggestions = now + self._interval + _network_jitter(self._interval) if self._interval > 0 else None
        delay = SESSION_RETRY_SECS if sessions is None else SESSION_RECONCILE_SECS
        self._next_poll = now + delay if self._interval > 0 else None
        if self._next_poll is None:
            self._session_event_due = None
        self._starting_up = False
        while not self.stopped:
            try:
                item = self.inbox.get(timeout=self._wait_timeout())
            except queue.Empty:
                item = None
            if item is _EOF:
                break
            if item is not None:
                self.handle_inbound(item)
            self._service_ticks()


def main() -> None:
    # stdout is the JSON-RPC channel; diagnostics (e.g. the per-query GraphQL
    # cost telemetry from refresh, #69) go to stderr, which the host captures in
    # the per-worker log.
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    Runtime().run()


if __name__ == "__main__":
    main()
