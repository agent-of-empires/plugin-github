"""Turn a refresh snapshot into host ``ui.state.set`` params (pure, no IO).

The host renders the slots; the worker only pushes typed display state. From one
aggregate snapshot (see ``refresh.build_snapshot``) this produces one global
sort option, six global filter facets, plus three pushes per session:

- a global ``sort-key`` whose payload points at the ``github_pr_status``
  ``row-column`` and sorts by the same PR attention rank the row already uses.
  The host keeps the sorting client-side over the pushed scalar values.
- global ``filter-facet`` entries (CI, review, PR, comments, conflicts, merge queue; see
  ``FILTER_FACETS``) that also point at ``github_pr_status``, so the sidebar and
  other plugins can filter sessions by one PR fact such as "CI failing".

- a ``row-badge`` whose payload is ``{"items": [...]}`` -- a chip sequence per
  open PR (a PR affordance, then review-state, CI-rollup, and unresolved-comment
  chips, each shown only when a token supplies that field), concatenated across a
  workspace's repos, plus an error marker per failed repo. Each chip is colored by
  tone (failing CI / changes requested danger, unresolved comments warn, healthy
  success), so the row distinguishes a broken PR from a healthy one at a glance
  (#36). A draft shows the PR chip alone unless it is queued or conflicted, which
  outrank it (the ladder ranks those above a draft, so chip, words and sort agree);
  merged-only repos are omitted, since the
  badge is an actionable indicator. Every chip's href opens that PR; the pane
  carries the full detail, and the tooltip keeps the full line. By default a chip
  is the GitHub glyph, tone and tooltip the web row already paints, and the
  ``row-column`` carries the words. With ``dense_row_badge_glyphs`` on, every chip
  also gains a one-character mark the terminal row paints where it has no icons
  (``⇄``, ``✓``, ``✘``, ``✉``), colored by tone, and the ``row-column`` drops its
  words, so a row reads as marks rather than titles; the payload is shared, so the
  web chip paints the mark beside its icon (`SlotChrome.chipParts` renders both).
- a ``row-column`` whose payload is ``{"text", "tone", "tooltip",
  "sort_value"?, "filter_values"?}`` (or ``{}`` to clear) -- one deterministic
  words summary of the session's most-urgent PR signal, so the list is scannable
  without hovering the badge or opening the pane. Multi-repo workspaces collapse
  to their single highest-attention candidate; the pane keeps the per-repo
  breakdown. ``filter_values`` is the union of every open PR's facet values
  (``ci:failing``, ``review:approved``, ``pr:draft``, ``comments:unresolved``,
  ...), independent of the chip toggles.
- a ``pane`` (the in-session GitHub tool-window, opened in the right dock by
  default via ``default_location``) whose payload is a
  ``{"title", "blocks": [...], "footer"}`` block list. The pane is one-PR-focused:
  a selector lists every PR in the session (most-actionable first, each row
  carrying its number, branch/author, and a CI/review/conflict glyph strip), and
  clicking a row fires ``github.select_pr`` so the detail below it re-points at
  that PR. The detail is a merge-verdict ``callout``, a Review card (one row per
  reviewer), a Checks card (count pills, the runs needing attention listed
  outright, the passes folded into a collapsible group), an unresolved-comments
  section, a ``columns`` row pairing the diff summary with any linked issues, and
  an Activity timeline. The footer pins the refresh time and the verdict in a word.
  These reuse the host's generic block vocabulary (``heading``/``row``/``section``/
  ``note``/``divider``/``action``/``callout``/``bar``/``columns``) plus one
  read-only ``comment`` block; the host renders the kinds it knows and ignores the
  rest, so the pane can grow without a lockstep host change. The block kinds and
  fields used here need ``api_version >= 12``, which the manifest declares.

The merge verdict is derived here, not fetched: GitHub's ``mergeStateStatus``
collapses conflicts, policy, CI and review into one enum, so it cannot say which
one is blocking (see ``graphql.merge_state``, #80). The ladder in
``_merge_verdict`` orders blockers by who can clear them.

The rich fields (review_state/checks/comments/merged) are present only when the
worker had a GitHub token; without one the snapshot's ``auth[host].present`` is
``False``, the pulls are the basic open-PR shape, and the pane shows a banner
note telling the user a token unlocks the rest.

The PR affordance and review glyphs are viewer-scoped (``viewer_role`` /
``viewer_review`` / ``viewer_review_requested`` from ``graphql``): on a PR the
viewer authored the arrow marks their own branch and an outstanding review reads
as a wait on someone else, while a PR they are reviewing takes the plain PR glyph
and turns a review GitHub is still requesting of them into an eye -- the one glyph
that is theirs to act on, and a rung of the attention ladder
(``awaiting-your-review``): its rank, dense mark and label all name the request
rather than the PR's aggregate review state.

Icons are lucide names (the web frontend already depends on ``lucide-react``);
``tone`` is one of the host's ``Tone`` set and colors the icon, while ``color``
is an optional validated hex the web applies where a tone cannot name the hue.
"""

from __future__ import annotations

import json
from typing import Any
from datetime import datetime
from datetime import timezone

from aoe_github_plugin import fix_ci
from aoe_github_plugin import lookup
from aoe_github_plugin.hosts import GitHubHost
from aoe_github_plugin.graphql import MERGED_COLOR

ROW_BADGE_SLOT = ("row-badge", "github_pr_badge")
# A single per-session text cell summarizing the highest-attention PR state, so
# the session list is scannable without opening the pane. The badge (per repo)
# carries the icon; this carries the words.
ROW_COLUMN_SLOT = ("row-column", "github_pr_status")
SORT_KEY_SLOT = ("sort-key", "github_pr_attention")
SORT_KEY_PAYLOAD = {"label": "GitHub PR attention", "column": ROW_COLUMN_SLOT[1], "direction": "asc"}
PANE_SLOT = ("pane", "github_pane")
# Dock the GitHub pane opens in by default; the user can move it after.
PANE_DEFAULT_LOCATION = "right"

# PR state -> (lucide icon name, host Tone). Hard errors get an alert icon.
_ICON_OPEN = "git-pull-request-arrow"
_ICON_DRAFT = "git-pull-request-draft"
_ICON_MERGED = "git-merge"
_ICON_ERROR = "circle-alert"
# A PR the viewer is *reviewing* takes the plain PR glyph (and an info tone),
# against the arrow that marks their own branch, so the two read apart in a mono
# chip strip. When the outstanding review is the viewer's own next action, an
# eye replaces the "awaiting review" clock: the waiting is on them, not someone
# else, and no clock will move it.
_ICON_REVIEW = "git-pull-request"
_ICON_YOUR_REVIEW = "eye"

# review_state -> (lucide icon, host Tone, human label).
_REVIEW_VISUAL: dict[str, tuple[str, str, str]] = {
    "approved": ("badge-check", "success", "approved"),
    # Approved, but a reviewer or code-owner group is still outstanding.
    "partially-approved": ("circle-dashed", "info", "partially approved"),
    "changes-requested": ("circle-x", "danger", "changes requested"),
    # Blocking review made on an older commit: still merge-blocking on GitHub, but
    # likely addressed, so it reads as info rather than an alarm.
    "changes-pushed": ("refresh-cw", "info", "pushed since review"),
    "commented": ("message-square", "info", "commented"),
    "waiting": ("clock", "neutral", "awaiting review"),
}

# check state -> (lucide icon, host Tone, human label). Shared by the per-run
# rows and the rollup summary in the Checks section title.
_CHECK_VISUAL: dict[str, tuple[str, str, str]] = {
    "succeeded": ("circle-check", "success", "passing"),
    "failing": ("circle-x", "danger", "failing"),
    "running": ("loader", "info", "running"),
    "queued": ("clock", "neutral", "queued"),
    "unknown": ("circle-help", "neutral", "unknown"),
}

# merge-queue entry state -> (lucide icon, host Tone, human label)
_QUEUE_VISUAL: dict[str, tuple[str, str, str]] = {
    "awaiting-checks": ("loader", "info", "awaiting merge queue checks"),
    "locked": ("lock-keyhole", "warn", "merge queue locked"),
    "mergeable": ("git-merge", "success", "ready in merge queue"),
    "queued": ("git-merge", "info", "in merge queue"),
    "unmergeable": ("circle-x", "danger", "unmergeable in queue"),
}

# Global `filter-facet` entries: (facet id, payload). Each facet matches a session
# when the `github_pr_status` row-column's `filter_values` holds any selected
# option value, so the values here and in `_pull_filter_values` share one
# vocabulary. The CI and review options reuse the pane's labels and tones; the CI
# value is the human label ("succeeded" reads as "ci:passing").
FILTER_FACET_SLOT = "filter-facet"
FILTER_FACETS: tuple[tuple[str, dict[str, Any]], ...] = (
    (
        "github_ci",
        {
            "label": "GitHub CI",
            "column": ROW_COLUMN_SLOT[1],
            "options": [
                {"value": f"ci:{label}", "label": label, "tone": tone} for _icon, tone, label in _CHECK_VISUAL.values()
            ],
        },
    ),
    (
        "github_review",
        {
            "label": "GitHub review",
            "column": ROW_COLUMN_SLOT[1],
            "options": [
                {"value": f"review:{state}", "label": label, "tone": tone}
                for state, (_icon, tone, label) in _REVIEW_VISUAL.items()
            ],
        },
    ),
    (
        "github_pr",
        {
            "label": "GitHub PR",
            "column": ROW_COLUMN_SLOT[1],
            "options": [
                {"value": "pr:open", "label": "open", "tone": "success"},
                {"value": "pr:draft", "label": "draft", "tone": "warn"},
            ],
        },
    ),
    (
        "github_comments",
        {
            "label": "GitHub comments",
            "column": ROW_COLUMN_SLOT[1],
            "options": [{"value": "comments:unresolved", "label": "unresolved", "tone": "warn"}],
        },
    ),
    (
        "github_conflicts",
        {
            "label": "GitHub conflicts",
            "column": ROW_COLUMN_SLOT[1],
            "options": [{"value": "conflicts:yes", "label": "conflicts", "tone": "danger"}],
        },
    ),
    (
        "github_queue",
        {
            "label": "GitHub merge queue",
            "column": ROW_COLUMN_SLOT[1],
            "options": [
                {"value": f"queue:{state}", "label": state.replace("-", " "), "tone": tone}
                for state, (_icon, tone, _label) in _QUEUE_VISUAL.items()
            ],
        },
    ),
)

# One-character marks for the session row, used only when
# `dense_row_badge_glyphs` is on. The payload is shared: the web chip paints its
# lucide `icon` and this `text` together (`SlotChrome.chipParts`), while the
# terminal row, which paints no icons, shows the mark alone (colored by tone).
# Every state owns its own mark and no two chips share one: the terminal row paints
# text plus tone only, so a mark reused for two states (``✓`` for an approved review
# and for passing CI, both success) went unreadable the moment a chip toggle hid
# its neighbour. Review keeps the light marks and CI the heavy ones, so a lone chip
# still names its category. Every mark is a single narrow cell (East-Asian Neutral
# or Narrow, never Ambiguous or Wide) so the marks stay one column in a CJK locale;
# `test_glyph_tables_cover_every_visual_state` pins both properties.
_REVIEW_GLYPH: dict[str, str] = {
    "approved": "✓",
    "partially-approved": "◷",
    "changes-requested": "✗",
    "changes-pushed": "↻",
    "commented": "❝",
    "waiting": "⧗",
}
# The viewer's own outstanding request is a kind of its own (the ladder's rung),
# so its mark is too: the review states' marks name a position, this names a task.
# `◉` is the one mark every surface agrees on -- the attention dashboard maps
# "Review requested" to it and expects it to mean the request *on you* -- and it is
# East-Asian Neutral, unlike the Ambiguous `☉` this first used, which takes two
# cells in a CJK locale.
_YOUR_REVIEW_GLYPH = "◉"
# The heavy check/cross pair, so CI never reads as the review chip next to it.
_CHECK_GLYPH: dict[str, str] = {
    "succeeded": "✔",
    "failing": "✘",
    "running": "~",
    "queued": "⇨",
    "unknown": "?",
}
_QUEUE_GLYPH = "⇉"
_PR_GLYPH = "⇄"
_DRAFT_GLYPH = "◌"
_CONFLICT_GLYPH = "⊘"
_COMMENT_GLYPH = "✉"
_ERROR_GLYPH = "!"


# PR attention kind -> (rank, lucide icon, host Tone, compact label). Lower rank
# = more attention, so it wins the badge icon and the row-column summary. The
# order follows issue #36 (#80 adds conflicts): a merge conflict outranks
# everything, a hard blocker regardless of review; then changes-requested,
# failing checks outrank running/queued, unresolved comments surface even
# without a formal review. Glyphs/tones reuse the pane vocabulary above so the
# row and pane agree. "open" is a healthy non-rich PR (no token, or nothing
# notable); "draft" is WIP.
_ATTENTION_VISUAL: dict[str, tuple[int, str, str, str]] = {
    "error": (0, _ICON_ERROR, "danger", "error"),
    "queue": (1, "git-merge", "info", "in merge queue"),
    "conflicts": (2, "triangle-alert", "danger", "conflicts"),
    "changes-requested": (3, *_REVIEW_VISUAL["changes-requested"][:2], "changes requested"),
    # GitHub is asking the *viewer* for a review: the one signal they can clear
    # themselves, so it ranks above the states they can only wait on (CI, comments,
    # someone else's review) and below a blocker another reviewer raised.
    "awaiting-your-review": (4, _ICON_YOUR_REVIEW, "warn", "awaiting your review"),
    "checks-failing": (5, *_CHECK_VISUAL["failing"][:2], "CI failing"),
    "unresolved": (6, "message-square", "warn", "unresolved comments"),
    "checks-running": (7, *_CHECK_VISUAL["running"][:2], "CI running"),
    "checks-queued": (8, *_CHECK_VISUAL["queued"][:2], "CI queued"),
    "changes-pushed": (9, *_REVIEW_VISUAL["changes-pushed"][:2], "pushed since review"),
    "awaiting-review": (10, *_REVIEW_VISUAL["waiting"][:2], "awaiting review"),
    "commented": (11, *_REVIEW_VISUAL["commented"][:2], "commented"),
    "partially-approved": (12, *_REVIEW_VISUAL["partially-approved"][:2], "partially approved"),
    "approved": (13, *_REVIEW_VISUAL["approved"][:2], "approved"),
    "open": (14, _ICON_OPEN, "success", "open PR"),
    "draft": (15, _ICON_DRAFT, "warn", "draft"),
}


# Which toggle category an attention kind belongs to. A kind absent here (PR
# affordance, errors) is always shown -- not user-suppressible. The settings let
# a user hide a whole category from the session row; the pane still shows it.
_KIND_CATEGORY: dict[str, str] = {
    "changes-requested": "review",
    "changes-pushed": "review",
    "awaiting-your-review": "review",
    "awaiting-review": "review",
    "commented": "review",
    "partially-approved": "review",
    "approved": "review",
    "checks-failing": "ci",
    "checks-running": "ci",
    "checks-queued": "ci",
    "unresolved": "comments",
}
# Every chip category enabled: the default, and the behavior when no settings are
# supplied (keeps the function pure and total for callers/tests that pass none).
_ALL_CHIPS = frozenset(_KIND_CATEGORY.values())

# The viewer's own submitted position, said from their side. Only used when that
# position IS the PR's current review state, so another reviewer's request for
# changes is never relabelled as the viewer's.
_VIEWER_REVIEW_LABEL: dict[str, str] = {
    "approved": "approved by you",
    "changes-requested": "changes requested by you",
    "commented": "commented by you",
}


def _viewer_role(pull: dict[str, Any]) -> str | None:
    """``"author"`` / ``"reviewer"`` from ``graphql.viewer_role``, else ``None``.
    A no-token snapshot carries no viewer fields, so the glyphs keep their
    role-neutral look rather than claiming a role they cannot see."""
    role = pull.get("viewer_role")
    return role if role in ("author", "reviewer") else None


def _review_visual(pull: dict[str, Any]) -> tuple[str, str, str] | None:
    """``(icon, tone, label)`` for the review glyph, or ``None`` with no signal.

    The same review state means different things on either side of a PR. On the
    viewer's own PR it describes other people ("awaiting review" = still waiting
    on them). On a PR they are reviewing, an outstanding request is their own next
    action, so it reads as an eye with a warning tone instead of a clock -- it
    outranks a position they already submitted, since a re-request asks for a new
    one -- while a position they submitted with nothing outstanding is credited to
    them. Anything else falls through to the shared ``_REVIEW_VISUAL`` row, so a
    blocker another reviewer raised is never hidden behind the viewer's own
    approval.
    """
    state = pull.get("review_state")
    base = _REVIEW_VISUAL.get(state) if isinstance(state, str) else None
    if _viewer_role(pull) != "reviewer":
        return base
    own = pull.get("viewer_review")
    submitted = own if isinstance(own, str) and own in _VIEWER_REVIEW_LABEL else None
    if pull.get("viewer_review_requested") is True and state != "changes-requested":
        # A request is outstanding and it is on the viewer: this is the glyph they
        # act on, even when they already reviewed (GitHub asking again is new work).
        # Without one (a dismissed review leaves no request), the shared state's
        # glyph stands rather than claiming work that is not theirs.
        return (_ICON_YOUR_REVIEW, "warn", "awaiting your review")
    if base is not None and submitted is not None and submitted == state:
        icon, tone, _label = base
        return icon, tone, _VIEWER_REVIEW_LABEL[submitted]
    return base


def _attention_glyph(pull: dict[str, Any], kind: str) -> tuple[str, str, str]:
    """``(icon, tone, label)`` for one attention kind. A review kind goes through
    ``_review_visual`` so the row's one state glyph follows the viewer's role
    (the eye, the "by you" wording) exactly like the pane's glyph strip does, and
    a queue kind states the queue's real state rather than the ladder's default."""
    if kind == "queue":
        return _queue_label(pull) or ("git-merge", "neutral", "in merge queue")
    if _KIND_CATEGORY.get(kind) == "review":
        review = _review_visual(pull)
        if review is not None:
            return review
    if kind == "unresolved":
        unresolved = _unresolved_count(pull)
        if unresolved:
            # The count says more than the bare state, and the selector row
            # already shows it: keep the two surfaces saying the same thing.
            return "message-square", "warn", f"{unresolved} unresolved"
    _rank, icon, tone, label = _ATTENTION_VISUAL[kind]
    return icon, tone, label


def _attention_mark(pull: dict[str, Any], kind: str) -> str:
    """The one-character dense mark for an attention kind, mirroring
    ``_attention_glyph``: the winning state's own mark, so a lone chip in the
    terminal still names the state it stands for."""
    if kind == "queue":
        return _QUEUE_GLYPH
    if kind == "conflicts":
        return _CONFLICT_GLYPH
    if kind == "unresolved":
        return _COMMENT_GLYPH
    if kind == "awaiting-your-review":
        # Own the mark here rather than reading `review_state`, which names the
        # PR's aggregate review state and not the request on the viewer.
        return _YOUR_REVIEW_GLYPH
    if _KIND_CATEGORY.get(kind) == "review":
        state = pull.get("review_state")
        return _REVIEW_GLYPH.get(state, "?") if isinstance(state, str) else "?"
    checks = pull.get("checks")
    cstate = checks.get("state") if isinstance(checks, dict) else None
    return _CHECK_GLYPH.get(cstate, "?") if isinstance(cstate, str) else "?"


def _queue_label(pull: dict[str, Any]) -> tuple[str, str, str] | None:
    queue = pull.get("merge_queue")
    if not isinstance(queue, dict):
        return None
    state = queue.get("state")
    if not isinstance(state, str):
        return ("git-merge", "neutral", "in merge queue")
    return _QUEUE_VISUAL.get(state, ("git-merge", "neutral", "in merge queue"))


def _pull_attention(pull: dict[str, Any], chips: frozenset[str]) -> str:
    """The attention kind for one non-merged PR, in issue #36 priority order,
    skipping any kind whose category the user disabled (``chips``). The rich
    (review_state/checks/comments) keys are absent in the no-token shape, so a
    token-less PR falls through to ``open``/``draft`` and the row degrades to the
    basic view rather than mislabeling state it cannot see."""
    # Queue membership is not user-suppressible and takes precedence over stale
    # per-commit signals while GitHub processes the queued merge. A queued or
    # conflicted draft outranks "draft" too: the chip, the words and the sort all
    # read this one ladder, so the pane cannot paint a conflict the row sorts last.
    if pull.get("merge_queue") is not None:
        return "queue"
    if pull.get("merge_state") == "conflicts":
        return "conflicts"
    if pull.get("draft"):
        return "draft"
    review = pull.get("review_state")
    checks = pull.get("checks")
    cstate = checks.get("state") if isinstance(checks, dict) else None
    comments = pull.get("comments")
    unresolved = comments.get("unresolved") if isinstance(comments, dict) else 0
    # Priority ladder (issue #36); first enabled match wins. A no-token PR matches
    # none of these (rich keys absent) and falls through to the healthy "open".
    # The viewer's own outstanding request is a rung, not a relabel applied after
    # this returns: rank, dense mark and label all have to name the same state.
    rules: tuple[tuple[bool, str], ...] = (
        (review == "changes-requested", "changes-requested"),
        (
            _viewer_role(pull) == "reviewer" and pull.get("viewer_review_requested") is True,
            "awaiting-your-review",
        ),
        (cstate == "failing", "checks-failing"),
        (bool(unresolved), "unresolved"),
        (cstate == "running", "checks-running"),
        (cstate == "queued", "checks-queued"),
        (review == "changes-pushed", "changes-pushed"),
        (review == "waiting", "awaiting-review"),
        (review == "commented", "commented"),
        (review == "partially-approved", "partially-approved"),
        (review == "approved", "approved"),
    )
    for cond, kind in rules:
        if cond and _KIND_CATEGORY[kind] in chips:
            return kind
    return "open"


def _top_attention_pull(repo: dict[str, Any], chips: frozenset[str]) -> tuple[dict[str, Any], str] | None:
    """The ``(pull, kind)`` of the highest-attention open PR in a repo, or ``None``
    when it has no open (non-merged) PR. Drives the badge icon/tone and href."""
    candidates = [(p, _pull_attention(p, chips)) for p in _open_pulls(repo)]
    if not candidates:
        return None
    return min(candidates, key=lambda c: _ATTENTION_VISUAL[c[1]][0])


# Per-PR caps so one pathological PR cannot blow past the host's 64KB/entry limit.
_MAX_CHECK_ROWS = 20
# Generous cap: send every unresolved comment in practice, but keep a backstop
# against a pathological PR. _fit_to_budget is the real size guard.
_MAX_COMMENTS = 500
# Whole-pane block budget (bytes of JSON), under the host's 64KB/entry cap (with
# headroom). A pane that would exceed it (a many-repo workspace) is trimmed to
# fit rather than rejected wholesale by the host, which would blank the pane.
_PANE_BUDGET = 60000


def _is_merged(pull: dict[str, Any]) -> bool:
    return bool(pull.get("merged")) or str(pull.get("state") or "").upper() == "MERGED"


def _is_closed(pull: dict[str, Any]) -> bool:
    return str(pull.get("state") or "").lower() == "closed" and not _is_merged(pull)


def _open_pulls(repo: dict[str, Any]) -> list[dict[str, Any]]:
    return [p for p in (repo.get("pulls") or []) if not p.get("stack_only") and not _is_merged(p) and not _is_closed(p)]


def _badge_tooltip(repo: dict[str, Any], chips: frozenset[str]) -> str:
    """The row-column tooltip for a repo: its highest-attention open PR with the
    state in parens, the error hint, or a no-PR note."""
    name = repo.get("name") or repo.get("repo") or "repo"
    if repo.get("error"):
        return f"{name}: {str(repo['error'].get('hint', 'error')).splitlines()[0]}"
    top = _top_attention_pull(repo, chips)
    if top is None:
        return f"{name}: no open PR"
    pull, kind = top
    label = _attention_glyph(pull, kind)[2]
    head = f"{name}: PR #{pull.get('number', '?')} {pull.get('title', '')}".rstrip()
    return f"{head} ({label})"


def _chip(icon: str, tone: str, text: str | None, tooltip: str, href: str | None) -> dict[str, Any]:
    """One row-badge chip: the GitHub glyph the web row paints, the tone that colors
    it, the full line as a tooltip for hover, and the PR ``href``. ``text`` is the
    single-character mark and only present when the dense terminal representation
    is on: the payload is shared, so a mark pushed always would land on the web
    chip too. Without it the host's terminal row falls back to the tooltip."""
    chip: dict[str, Any] = {"icon": icon, "tone": tone, "tooltip": tooltip}
    if text is not None:
        chip["text"] = text
    if href:
        chip["href"] = href
    return chip


def _pr_badge_chips(
    repo_name: str, pull: dict[str, Any], chips_on: frozenset[str], *, dense: bool = False
) -> list[dict[str, Any]]:
    """The chip sequence for one non-merged PR (#36): the PR affordance, then at
    most one state chip for the PR's most-urgent signal, so a session row shows the
    minimum it takes to scan (whose PR, and what is wrong) rather than one chip per
    field; the pane keeps the full breakdown. A signal appears only when a token
    supplies that field and its category is enabled (``chips_on``); queue
    membership and conflicts are ungated, and a no-token PR is the affordance
    alone. Every href opens the PR. ``dense`` adds the one-character mark the
    terminal row renders; off, the chip is the icon/tone/tooltip shape the web row
    already had."""
    href = pull.get("url")
    number = pull.get("number", "?")
    head = f"{repo_name}: PR #{number} {pull.get('title', '')}".rstrip()

    def mark(glyph: str) -> str | None:
        return glyph if dense else None

    kind = _pull_attention(pull, chips_on)
    if kind == "draft":
        # A draft is WIP: skip review/CI/comment noise until it opens. A queued or
        # conflicted draft is not this kind (the ladder ranks those above it), so
        # its chip agrees with the row-column and the pane instead of going quiet.
        return [_chip(_ICON_DRAFT, "warn", mark(_DRAFT_GLYPH), f"{head} (draft)", href)]
    reviewing = _viewer_role(pull) == "reviewer"
    icon, tone = (_ICON_REVIEW, "info") if reviewing else (_ICON_OPEN, "success")
    # The words back up the glyph: a reviewer's affordance says so, since the
    # plain-vs-arrow shape is a subtle difference in a chip strip.
    chips = [_chip(icon, tone, mark(_PR_GLYPH), f"{head} (reviewing)" if reviewing else head, href)]

    # One chip for the winning signal, from the same ladder the row-column and the
    # pane use. Queue membership and conflicts sit before the gated ladder, so they
    # survive every chip toggle; the queue's position rides in the tooltip.
    if kind == "open":
        return chips
    icon, tone, label = _attention_glyph(pull, kind)
    queue = pull.get("merge_queue")
    position = queue.get("position") if isinstance(queue, dict) else None
    if kind == "queue" and isinstance(position, int) and not isinstance(position, bool):
        label = f"{label} · position {position}"
    chips.append(_chip(icon, tone, mark(_attention_mark(pull, kind)), f"{head} ({label})", href))
    return chips


def _badge_items(repos: list[dict[str, Any]], chips_on: frozenset[str], *, dense: bool = False) -> list[dict[str, Any]]:
    """Per session: the PR affordance plus the one winning state chip per open PR,
    an error marker per failed repo, concatenated across repos. Merged-only repos
    and non-github checkouts contribute nothing, keeping the badge actionable.
    ``dense`` adds the one-character terminal marks to every chip."""
    items: list[dict[str, Any]] = []
    for repo in repos:
        if repo.get("error"):
            glyph = _ERROR_GLYPH if dense else None
            items.append(_chip(_ICON_ERROR, "danger", glyph, _badge_tooltip(repo, chips_on), None))
            continue
        name = repo.get("name") or repo.get("repo") or "repo"
        for pull in _open_pulls(repo):
            items.extend(_pr_badge_chips(name, pull, chips_on, dense=dense))
    return items


def _status_candidate(
    repos: list[dict[str, Any]], chips_on: frozenset[str]
) -> tuple[int, dict[str, Any], str | None] | None:
    """Highest-attention row-column payload plus the PR href the badge opens."""
    best: tuple[int, dict[str, Any], str | None] | None = None
    for repo in repos:
        tooltip = _badge_tooltip(repo, chips_on)
        href: str | None = None
        if repo.get("error"):
            rank, _icon, tone, label = _ATTENTION_VISUAL["error"]
            cell: dict[str, Any] = {"text": label, "tone": tone, "tooltip": tooltip, "sort_value": rank}
        else:
            top = _top_attention_pull(repo, chips_on)
            if top is None:
                continue
            pull, kind = top
            rank = _ATTENTION_VISUAL[kind][0]
            _icon, tone, label = _attention_glyph(pull, kind)
            cell = {"text": label, "tone": tone, "tooltip": tooltip, "sort_value": rank}
            href = pull.get("url") if isinstance(pull.get("url"), str) else None
        if best is None or rank < best[0]:
            best = (rank, cell, href)
    return best


def _status_column(repos: list[dict[str, Any]], chips_on: frozenset[str], *, show_text: bool = True) -> dict[str, Any]:
    """A single per-session summary cell: the highest-attention PR (or repo error)
    across the workspace, as ``{text, tone, tooltip, sort_value, filter_values?}``
    (``filter_values`` is every open PR's facet values, see ``_filter_values``).
    Returns ``{}``
    when there is nothing worth showing (no open PR, no error), which clears any
    stale row state on the next push. A disabled category (``chips_on``) is skipped
    here too, so a hidden chip never resurfaces as the column text. When
    ``show_text`` is false, keep an empty text field plus the sort scalar and the
    facet values so the host validates the row-column payload and the sidebar sort
    and filters still work without rendering words.

    ponytail: one winning candidate, not per-repo detail. A multi-repo workspace
    collapses to its single most-urgent signal here; the pane keeps the full
    breakdown. Add per-repo cells only if multi-repo rows prove confusing.
    """
    candidate = _status_candidate(repos, chips_on)
    if candidate is None:
        return {}
    cell = dict(candidate[1]) if show_text else {"text": "", "sort_value": candidate[0]}
    filter_values = _filter_values(repos)
    if filter_values:
        cell["filter_values"] = filter_values
    return cell


def _pull_filter_values(pull: dict[str, Any]) -> set[str]:
    """The facet values one non-merged PR contributes (see ``FILTER_FACETS``).
    These are facts about the PR, not display, so they ignore the chip toggles
    and the draft chip-suppression: a draft still reports whatever CI or review
    state its data carries."""
    values = {"pr:draft" if pull.get("draft") else "pr:open"}
    checks = pull.get("checks")
    cstate = checks.get("state") if isinstance(checks, dict) else None
    if isinstance(cstate, str):
        values.add(f"ci:{_CHECK_VISUAL.get(cstate, _CHECK_VISUAL['unknown'])[2]}")
    review = pull.get("review_state")
    if isinstance(review, str) and review in _REVIEW_VISUAL:
        values.add(f"review:{review}")
    if _unresolved_count(pull):
        values.add("comments:unresolved")
    if pull.get("merge_state") == "conflicts":
        values.add("conflicts:yes")
    queue = pull.get("merge_queue")
    if isinstance(queue, dict):
        state = queue.get("state")
        # An unrecognized state is still queued, like `_queue_label`'s fallback.
        values.add(f"queue:{state if state in _QUEUE_VISUAL else 'queued'}")
    return values


def _filter_values(repos: list[dict[str, Any]]) -> list[str]:
    """Sorted union of every open PR's facet values across the workspace, so a
    facet matches a session when any of its PRs has that fact (unlike the column
    text, which collapses to the single most-urgent PR)."""
    values: set[str] = set()
    for repo in repos:
        for pull in _open_pulls(repo):
            values |= _pull_filter_values(pull)
    return sorted(values)


def _status_href(repos: list[dict[str, Any]], chips_on: frozenset[str]) -> str | None:
    candidate = _status_candidate(repos, chips_on)
    return candidate[2] if candidate else None


def _pull_visual(pull: dict[str, Any]) -> tuple[str, str | None, str | None]:
    """``(icon, tone, color)`` for a PR headline. Merged uses a hex ``color``
    (purple) because no semantic tone names it; open/draft use a tone."""
    if _is_merged(pull):
        return _ICON_MERGED, None, MERGED_COLOR
    if _is_closed(pull):
        return "circle-x", "neutral", None
    if pull.get("draft"):
        return _ICON_DRAFT, "warn", None
    if _viewer_role(pull) == "reviewer":
        return _ICON_REVIEW, "info", None
    return _ICON_OPEN, "success", None


# The worker method a PR row fires to change which PR the pane details. The host
# forwards it with the row's ``params``, so one method serves every row.
SELECT_METHOD = "github.select_pr"


def _pull_key(repo: dict[str, Any], pull: dict[str, Any]) -> str:
    """Stable id for one PR within a session. Round-trips through the selector
    row's ``params`` and back as the worker's remembered selection, so it has to
    be derived from the snapshot alone (no index into a list that reorders).
    The URL wins over the snapshot's repo, since an upstream PR carries the
    fork's head but belongs to upstream."""
    name = repo.get("repo") or repo.get("name") or "?"
    fallback = tuple(name.split("/", 1)) if "/" in name else (name, "")
    destination = "/".join(lookup.destination_of(pull.get("url"), fallback))
    return f"{repo.get('host') or 'github.com'}/{destination}#{pull.get('number', '?')}"


def _session_pulls(repos: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Return one entry per PR, most-actionable first.

    Duplicate stack-only copies must not shadow a checked-out PR. Preserve a
    usable stack from another copy when the preferred entry lacks one.
    """
    unique: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for repo in repos:
        for pull in repo.get("pulls") or []:
            key = _pull_key(repo, pull)
            current = unique.get(key)
            if current is None:
                unique[key] = (repo, pull)
                continue

            preferred = current
            other_pull = pull
            if current[1].get("stack_only") and not pull.get("stack_only"):
                preferred = (repo, pull)
                other_pull = current[1]
            preferred_pull = preferred[1]
            preferred_stack = preferred_pull.get("stack")
            other_stack = other_pull.get("stack")
            if (
                (not isinstance(preferred_stack, list) or len(preferred_stack) < 2)
                and isinstance(other_stack, list)
                and len(other_stack) >= 2
            ):
                preferred = (preferred[0], {**preferred_pull, "stack": other_stack})
            unique[key] = preferred

    ranked: list[tuple[int, int, dict[str, Any], dict[str, Any]]] = []
    for order, (repo, pull) in enumerate(unique.values()):
        if _is_merged(pull) or _is_closed(pull):
            rank = len(_ATTENTION_VISUAL)
        else:
            rank = _ATTENTION_VISUAL[_pull_attention(pull, _ALL_CHIPS)][0]
        ranked.append((rank, order, repo, pull))
    ranked.sort(key=lambda item: (item[0], item[1]))
    return [(repo, pull) for _, _, repo, pull in ranked]


def _unresolved_count(pull: dict[str, Any]) -> int:
    comments = pull.get("comments")
    count = comments.get("unresolved") if isinstance(comments, dict) else 0
    return count if isinstance(count, int) and not isinstance(count, bool) else 0


def _pr_signals(pull: dict[str, Any]) -> list[dict[str, Any]]:
    """The glyph strip on a PR selector row: the one most-urgent state signal (or
    the unresolved-comment count, which says more than a bare glyph), tone-colored
    with the words in its tooltip, so a run of rows is scannable without reading
    any of them. The row icon already carries open/draft/merged, so nothing is
    emitted for a PR with no notable state, nor for the no-token shape."""
    kind = _pull_attention(pull, _ALL_CHIPS)
    if kind == "unresolved":
        unresolved = _unresolved_count(pull)
        if unresolved:
            return [
                {
                    "icon": "message-square",
                    "tone": "warn",
                    "text": str(unresolved),
                    "tooltip": f"{unresolved} unresolved",
                }
            ]
    if kind in ("open", "draft"):
        return []
    icon, tone, label = _attention_glyph(pull, kind)
    queue = pull.get("merge_queue")
    position = queue.get("position") if isinstance(queue, dict) else None
    if kind == "queue" and isinstance(position, int) and not isinstance(position, bool):
        label = f"{label} · position {position}"
    return [{"icon": icon, "tone": tone, "tooltip": label}]


def _pr_row(repo: dict[str, Any], pull: dict[str, Any], *, selected: bool, show_repo: bool = False) -> dict[str, Any]:
    """One row of the pane's PR selector: title, branch/author, and signals.

    Repository identity is included when multiple repos contribute PRs. Clicking
    the row selects its detail; the trailing link remains a separate affordance.
    """
    icon, tone, color = _pull_visual(pull)
    row: dict[str, Any] = {
        "kind": "row",
        "prefix": f"#{pull.get('number', '?')}",
        "label": pull.get("title") or "",
        "icon": icon,
        "mono": True,
        "method": SELECT_METHOD,
        "params": {"pr": _pull_key(repo, pull)},
        "selected": selected,
    }
    sublabel = " · ".join(
        str(x)
        for x in (
            _pull_key(repo, pull).rsplit("#", 1)[0] if show_repo else None,
            repo.get("branch"),
            pull.get("author"),
        )
        if x
    )

    if sublabel:
        row["sublabel"] = sublabel
    signals = _pr_signals(pull)
    if signals:
        row["badges"] = signals
    if tone:
        row["tone"] = tone
    if color:
        row["color"] = color
    if pull.get("url"):
        row["href"] = pull["url"]
    return row


def _check_buckets(checks: Any) -> dict[str, list[dict[str, Any]]] | None:
    """Split a check summary's runs into the display buckets the pane shows, or
    ``None`` when there is no check data. ``skipped`` is carved out of the passing
    set (a skipped run counts as passing for the rollup but is not a real pass), and
    ``attention`` is the concatenation the pane leaves expanded."""
    if not isinstance(checks, dict):
        return None
    runs = [r for r in (checks.get("runs") or []) if isinstance(r, dict)]
    failing = [r for r in runs if r.get("state") == "failing"]
    running = [r for r in runs if r.get("state") == "running"]
    queued = [r for r in runs if r.get("state") == "queued"]
    unknown = [r for r in runs if r.get("state") == "unknown"]
    passing = [r for r in runs if r.get("state") == "succeeded" and not r.get("skipped")]
    skipped = [r for r in runs if r.get("state") == "succeeded" and r.get("skipped")]
    return {
        "failing": failing,
        "running": running,
        "queued": queued,
        "unknown": unknown,
        "passing": passing,
        "skipped": skipped,
        "attention": failing + running + queued + unknown,
    }


def _check_row(run: dict[str, Any], *, compact: bool) -> dict[str, Any]:
    """One check row. The expanded (attention) form leads with a state glyph and
    carries ``workflow · duration`` beneath the name; the ``compact`` form, used
    inside the folded passing group, drops the glyph (the group header already says
    they passed) and pins the duration right."""
    icon, tone, _label = _CHECK_VISUAL.get(run.get("state") or "", _CHECK_VISUAL["unknown"])
    name = run.get("name") or "check"
    row: dict[str, Any] = {"kind": "row", "label": name, "mono": True}
    if run.get("url"):
        row["href"] = run["url"]
    if compact:
        if run.get("duration"):
            row["value"] = str(run["duration"])
        return row
    row["icon"] = icon
    row["tone"] = tone
    # Built from parts rather than overwritten: composing the marker onto an
    # already-set sublabel dropped it whenever the detail was empty, which is
    # exactly the StatusContext case (no workflow group, no duration) that carries
    # the external required checks a branch-protection user most wants labelled.
    # It also shipped `sublabel: ""` where the host expects a value or nothing.
    parts = [str(x) for x in (run.get("group"), run.get("duration")) if x]
    if run.get("required") is True:
        parts.append("required")
    if parts:
        row["sublabel"] = " · ".join(parts)
    return row


def _check_count_badges(buckets: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """The count pills in the Checks header, in severity order. Only non-empty
    buckets appear, so a green PR shows one pill rather than a row of zeros."""
    pills: list[dict[str, Any]] = []
    for key, tone, word in (
        ("failing", "danger", "failing"),
        ("running", "warn", "running"),
        ("queued", "neutral", "queued"),
        ("unknown", "neutral", "unknown"),
        ("passing", "success", "passing"),
        ("skipped", "neutral", "skipped"),
    ):
        count = len(buckets[key])
        if count:
            pills.append({"text": f"{count} {word}", "tone": tone})
    return pills


def _checks_section(checks: Any) -> dict[str, Any] | None:
    """The Checks card: count pills in the header, the runs that need attention
    listed outright, and the passing ones folded into a collapsible group so a
    twenty-check repo does not bury everything below it. The body scrolls in place
    rather than pushing the rest of the pane away."""
    buckets = _check_buckets(checks)
    if buckets is None:
        return None
    children: list[dict[str, Any]] = [_check_row(run, compact=False) for run in buckets["attention"][:_MAX_CHECK_ROWS]]
    passing = buckets["passing"]
    if passing:
        children.append(
            {
                "kind": "section",
                "title": f"{len(passing)} checks passing" if len(passing) != 1 else "1 check passing",
                "icon": _CHECK_VISUAL["succeeded"][0],
                "tone": "success",
                "collapsible": True,
                # Folded by default: a pass needs no reading, and the attention
                # rows above it are the point of the card.
                "collapsed": True,
                "children": [_check_row(run, compact=True) for run in passing[:_MAX_CHECK_ROWS]],
            }
        )
    skipped = buckets["skipped"]
    if skipped:
        children.append(
            {
                "kind": "row",
                "icon": "circle-slash",
                "label": f"{len(skipped)} skipped" if len(skipped) != 1 else "1 skipped",
                "tone": "neutral",
            }
        )
    if not children:
        return None
    return {
        "kind": "section",
        "title": "Checks",
        "badges": _check_count_badges(buckets),
        "boxed": True,
        "scroll": True,
        "children": children,
    }


def _comment_block(item: dict[str, Any]) -> dict[str, Any]:
    block: dict[str, Any] = {
        "kind": "comment",
        "author": item.get("author") or "",
        "body": item.get("body") or "",
        "resolved": bool(item.get("resolved")),
    }
    if item.get("path"):
        block["path"] = item["path"]
    if isinstance(item.get("line"), int):
        block["line"] = item["line"]
    if item.get("url"):
        block["href"] = item["url"]
    return block


def _comments_section(comments: Any) -> dict[str, Any] | None:
    if not isinstance(comments, dict) or not (comments.get("unresolved") or comments.get("read")):
        return None
    items = comments.get("items") or []
    children = [_comment_block(item) for item in items[:_MAX_COMMENTS]]
    title = f"Unresolved comments: {comments['unresolved']}"
    if read := comments.get("read"):
        title += f" in the first {read} threads"
    return {
        "kind": "section",
        "title": title,
        "children": children,
        "collapsible": bool(children),
        "boxed": True,
    }


def _review_section(pull: dict[str, Any]) -> dict[str, Any] | None:
    """The Review card: one row per reviewer with their initials and current
    position, under the summary GitHub itself would show. Falls back to the single
    aggregate review-state row when per-reviewer data is absent (the no-token shape,
    or a PR nobody has been asked to review)."""
    people = [p for p in (pull.get("reviewers") or []) if isinstance(p, dict) and p.get("name")]
    if not people:
        state = pull.get("review_state")
        visual = _REVIEW_VISUAL.get(state) if isinstance(state, str) else None
        if visual is None:
            return None
        icon, tone, label = visual
        return {
            "kind": "section",
            "title": "Review",
            "value": label,
            "value_tone": tone,
            "boxed": True,
            "children": [{"kind": "row", "label": label, "icon": icon, "tone": tone}],
        }
    children: list[dict[str, Any]] = []
    for person in people:
        icon, tone, label = _REVIEW_VISUAL.get(person.get("state") or "", _REVIEW_VISUAL["waiting"])
        children.append(
            {
                "kind": "row",
                "avatar": _initials(str(person["name"])),
                "label": str(person["name"]),
                "value": label,
                "tone": tone,
                "icon": icon,
            }
        )
    summary = pull.get("review_summary") or ""
    section: dict[str, Any] = {"kind": "section", "title": "Review", "boxed": True, "children": children}
    if summary:
        section["value"] = summary
        section["value_tone"] = _REVIEW_VISUAL.get(pull.get("review_state") or "", _REVIEW_VISUAL["waiting"])[1]
    return section


def _initials(name: str) -> str:
    """Up to two initials from a display name, for a reviewer row's avatar bubble.
    A single-word handle contributes its first character, so every reviewer gets
    a non-empty bubble."""
    words = [w for w in name.replace("-", " ").replace("_", " ").split() if w]
    if not words:
        return "?"
    if len(words) == 1:
        return words[0][:2].upper()
    return (words[0][0] + words[1][0]).upper()


def _context_columns(pull: dict[str, Any]) -> dict[str, Any] | None:
    """The side-by-side Diff and Linked cards. Either can be absent (no diff stats
    without a token, no linked issues on most PRs); a lone survivor spans the full
    width rather than leaving a gap, and with neither the block is omitted."""
    cards: list[dict[str, Any]] = []
    diff = pull.get("diff")
    if isinstance(diff, dict):
        added = diff.get("added", 0)
        removed = diff.get("removed", 0)
        files = diff.get("files", 0)
        cards.append(
            {
                "kind": "section",
                "title": "Diff",
                "badges": [
                    {"text": f"+{added}", "tone": "success"},
                    {"text": f"-{removed}", "tone": "danger"},
                ],
                "boxed": True,
                "children": [
                    {
                        "kind": "bar",
                        "segments": [
                            {"value": added, "tone": "success"},
                            {"value": removed, "tone": "danger"},
                        ],
                        "caption": f"{files} files" if files != 1 else "1 file",
                    }
                ],
            }
        )
    issues = [i for i in (pull.get("issues") or []) if isinstance(i, dict)]
    if issues:
        rows: list[dict[str, Any]] = []
        for issue in issues:
            closed = issue.get("state") == "closed"
            row: dict[str, Any] = {
                "kind": "row",
                "prefix": f"#{issue.get('number', '?')}",
                "label": issue.get("title") or "",
                "icon": "circle-check" if closed else "circle-dot",
                "tone": "neutral" if closed else "success",
                "mono": True,
            }
            if issue.get("url"):
                row["href"] = issue["url"]
            rows.append(row)
        cards.append({"kind": "section", "title": "Linked", "boxed": True, "children": rows})
    if not cards:
        return None
    return {"kind": "columns", "children": cards}


# Timeline item kind -> (lucide icon, host Tone). An unlisted kind is skipped by
# the normalizer, so this only needs the kinds it emits.
_TIMELINE_VISUAL: dict[str, tuple[str, str]] = {
    "commit": ("arrow-up", "neutral"),
    "comment": ("message-square", "info"),
    "review": ("badge-check", "info"),
    "push": ("triangle-alert", "warn"),
    "merge": (_ICON_MERGED, "info"),
}
# Rows in the Activity card. The query already caps the window; this bounds what
# a drifted response can push into the pane.
_MAX_TIMELINE_ROWS = 10


def _activity_section(pull: dict[str, Any]) -> dict[str, Any] | None:
    """The Activity card: recent events, newest first, each with its local
    wall-clock time. Absent without a token, since the timeline is token-gated."""
    items = [t for t in (pull.get("timeline") or []) if isinstance(t, dict) and t.get("text")]
    if not items:
        return None
    rows: list[dict[str, Any]] = []
    for item in items[:_MAX_TIMELINE_ROWS]:
        icon, tone = _TIMELINE_VISUAL.get(item.get("kind") or "", ("dot", "neutral"))
        row: dict[str, Any] = {"kind": "row", "label": str(item["text"]), "icon": icon, "tone": tone}
        at = _format_refreshed_at(item.get("at"))
        if at:
            row["value"] = at
            # The timestamp is a scalar, not a status: keep it dim rather than
            # inheriting the event's tone.
            row["value_tone"] = "neutral"
        rows.append(row)
    return {"kind": "section", "title": "Activity", "boxed": True, "children": rows}


def _failing_names(runs: list[dict[str, Any]]) -> str:
    """ "X and Y" / "X and 3 others" over check names, for the verdict detail."""
    names = [str(r.get("name") or "check") for r in runs]
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    return f"{names[0]} and {len(names) - 1} others"


def _verdict(title: str, detail: str, visual: tuple[str, str], short: str, *, ready: bool = False) -> dict[str, Any]:
    """One rung of the merge ladder. ``visual`` is the ``(icon, tone)`` pair, which
    the ``_CHECK_VISUAL`` / ``_REVIEW_VISUAL`` tables already hand out."""
    icon, tone = visual
    return {"title": title, "detail": detail, "icon": icon, "tone": tone, "short": short, "ready": ready}


def _queue_verdict_detail(pull: dict[str, Any]) -> str:
    queue = pull.get("merge_queue")
    if not isinstance(queue, dict):
        return "GitHub is processing this pull request in the merge queue."
    position = queue.get("position")
    position_text = (
        f" It is position {position}." if isinstance(position, int) and not isinstance(position, bool) else ""
    )
    details = {
        "awaiting-checks": "The merge queue is waiting for its checks to pass.",
        "locked": "The merge queue is currently locked.",
        "mergeable": "The merge queue reports this pull request as mergeable.",
        "queued": "GitHub will merge this pull request when it reaches the front of the queue.",
        "unmergeable": "The merge queue reports this pull request as unmergeable.",
    }
    state = queue.get("state")
    default = "GitHub is processing this pull request in the merge queue."
    detail = details.get(state, default) if isinstance(state, str) else default
    return detail + position_text


def _merge_verdict(pull: dict[str, Any]) -> dict[str, Any]:
    """Whether the selected PR can merge, and why not when it cannot.

    Derived from what the plugin already fetches (conflicts, the review decision,
    the check rollup, unresolved threads) rather than GitHub's ``mergeStateStatus``,
    which conflates all of those causes into one enum and so cannot say which one
    is blocking (the reason #80 left it unselected). ``short`` is the footer's
    one-word version.

    The rungs are ordered by who can clear the block: draft outranks active
    merge-queue state, which outranks ordinary PR checks and review. First match
    wins, so the pane always names the thing to do next rather than the worst
    thing that is true.
    """
    buckets = _check_buckets(pull.get("checks")) or {k: [] for k in ("failing", "running", "queued", "passing")}
    base = pull.get("base") or "the base branch"
    failing, in_flight = buckets["failing"], buckets["running"] + buckets["queued"]
    passing, unresolved = len(buckets["passing"]), _unresolved_count(pull)
    comments = pull.get("comments")
    read = comments.get("read") if isinstance(comments, dict) else None
    capped = f" Only the first {read} review threads were read." if read else ""

    def plural(count: int) -> str:
        return "check" if count == 1 else "checks"

    queue_visual = _queue_label(pull) or ("git-merge", "neutral", "in merge queue")
    ladder: tuple[tuple[bool, dict[str, Any]], ...] = (
        (
            _is_merged(pull),
            _verdict("Merged", f"This PR is merged into {base}.", (_ICON_MERGED, "neutral"), "merged"),
        ),
        (
            _is_closed(pull),
            _verdict("Closed", "This PR was closed without merging.", ("circle-x", "neutral"), "closed"),
        ),
        (
            bool(pull.get("draft")),
            _verdict("Draft", "Mark the PR ready for review to merge it.", (_ICON_DRAFT, "warn"), "draft"),
        ),
        (
            pull.get("merge_queue") is not None,
            _verdict(
                queue_visual[2].capitalize(),
                _queue_verdict_detail(pull),
                queue_visual[:2],
                "in queue",
            ),
        ),
        (
            pull.get("merge_state") == "conflicts",
            _verdict(
                "Conflicts with base",
                f"This branch conflicts with {base}.",
                ("triangle-alert", "danger"),
                "conflicts",
            ),
        ),
        (
            pull.get("review_state") == "changes-requested",
            _verdict(
                "Changes requested",
                "A reviewer asked for changes before this can merge.",
                _REVIEW_VISUAL["changes-requested"][:2],
                "changes requested",
            ),
        ),
        (
            pull.get("review_state") == "changes-pushed",
            _verdict(
                "Awaiting re-review",
                "Changes were requested; commits were pushed since. A reviewer must re-review or dismiss.",
                _REVIEW_VISUAL["changes-pushed"][:2],
                "pushed since review",
            ),
        ),
        (
            bool(failing),
            _verdict(
                f"{len(failing)} {plural(len(failing))} failing",
                f"Merging is blocked until {_failing_names(failing)} pass.",
                _CHECK_VISUAL["failing"][:2],
                "blocked",
            ),
        ),
        (
            bool(in_flight),
            _verdict(
                f"{len(in_flight)} {plural(len(in_flight))} running",
                f"Waiting on {_failing_names(in_flight)}.",
                _CHECK_VISUAL["running"][:2],
                "in progress",
            ),
        ),
        (
            bool(unresolved),
            _verdict(
                f"{unresolved} unresolved {'comment' if unresolved == 1 else 'comments'}",
                f"Resolve the open review threads before merging.{capped}",
                ("message-square", "warn"),
                "unresolved",
            ),
        ),
        (
            pull.get("review_state") == "partially-approved",
            _verdict(
                "Awaiting more approvals",
                "Approved so far, but another reviewer or code owner group has yet to approve.",
                _REVIEW_VISUAL["partially-approved"][:2],
                "partially approved",
            ),
        ),
        (
            pull.get("review_state") == "approved",
            _verdict(
                "Ready to merge",
                (
                    f"{passing} checks passing, approved, no conflicts with {base}."
                    if passing
                    else f"Approved, no conflicts with {base}."
                )
                + capped,
                _CHECK_VISUAL["succeeded"][:2],
                "ready",
                ready=True,
            ),
        ),
    )
    for matched, verdict in ladder:
        if matched:
            return verdict
    return _verdict(
        "Awaiting review",
        f"No approvals yet. No conflicts with {base}.",
        _REVIEW_VISUAL["waiting"][:2],
        "awaiting review",
    )


def _merge_callout(pull: dict[str, Any]) -> dict[str, Any]:
    """The headline verdict and its outbound action. This plugin is read-only:
    a queued PR links to GitHub's queue, a directly mergeable PR links to GitHub,
    and a blocked one gets an inert button.
    """
    verdict = _merge_verdict(pull)
    queue = pull.get("merge_queue")
    queue_url = queue.get("url") if isinstance(queue, dict) else None
    if isinstance(queue, dict) and isinstance(queue_url, str) and queue_url:
        action: dict[str, Any] = {
            "kind": "action",
            "label": "View queue on GitHub",
            "variant": "primary",
            "icon": "git-merge",
            "href": queue_url,
            "tooltip": "Opens this pull request's merge queue on GitHub.",
        }
    elif verdict["ready"] and pull.get("url"):
        action = {
            "kind": "action",
            "label": "Merge on GitHub",
            "variant": "primary",
            "icon": _ICON_MERGED,
            "href": pull["url"],
            "tooltip": "Opens the PR on GitHub; this plugin never merges for you.",
        }
    else:
        action = {"kind": "action", "label": verdict["title"], "disabled": True}
    return {
        "kind": "callout",
        "title": verdict["title"],
        "detail": verdict["detail"],
        "icon": verdict["icon"],
        "tone": verdict["tone"],
        "actions": [action],
    }


def _stack_member_status(member: dict[str, Any]) -> tuple[str, str]:
    if _is_merged(member):
        return "merged", "success"
    if member.get("state") == "closed":
        return "closed", "danger"
    if member.get("draft") is True:
        return "draft", "danger"
    status = member.get("mergeable_state")
    if status == "clean":
        return "clean", "success"
    if status in ("dirty", "blocked", "behind", "unstable", "has_hooks"):
        tone = "danger" if status in ("dirty", "blocked") else "warn"
        return status, tone
    return status if isinstance(status, str) else "unknown", "warn"


def _stack_rows(repo: dict[str, Any], stack: list[Any], position: int) -> tuple[list[dict[str, Any]], list[str], bool]:
    rows: list[dict[str, Any]] = []
    blockers: list[str] = []
    unknown = False
    for index, member in enumerate(stack):
        if not isinstance(member, dict):
            if index <= position:
                unknown = True
            continue
        member_number = member.get("number")
        status, tone = _stack_member_status(member)
        if index <= position and not _is_merged(member):
            if tone == "danger":
                blockers.append(f"#{member_number}")
            elif tone == "warn":
                unknown = True
        row: dict[str, Any] = {
            "kind": "row",
            "prefix": f"#{member_number}",
            "label": member.get("title") or "",
            "value": status,
            "value_tone": tone,
            "method": SELECT_METHOD,
            "params": {"pr": _pull_key(repo, member)},
            "selected": index == position,
        }
        if member.get("url"):
            row["href"] = member["url"]
        if member.get("head"):
            row["sublabel"] = str(member["head"])
        rows.append(row)
    return rows, blockers, unknown


def _stack_section(repo: dict[str, Any], pull: dict[str, Any]) -> dict[str, Any] | None:
    """Stack map and mergeability through the selected PR, from bottom upward."""
    stack = pull.get("stack")
    if not isinstance(stack, list) or len(stack) < 2:
        return None
    number = pull.get("number")
    position = next(
        (index for index, member in enumerate(stack) if isinstance(member, dict) and member.get("number") == number),
        None,
    )
    if position is None:
        return None

    rows, blockers, unknown = _stack_rows(repo, stack, position)
    prefix = [member for member in stack[: position + 1] if isinstance(member, dict)]
    if prefix and all(_is_merged(member) for member in prefix):
        summary, tone = "Already merged", "neutral"
    elif blockers:
        summary, tone = f"Blocked at {', '.join(blockers)}", "danger"
    elif unknown:
        summary, tone = "Mergeability unknown", "warn"
    else:
        summary, tone = "Mergeable through this PR", "success"
    rows.insert(0, {"kind": "row", "label": "Stack readiness", "value": summary, "value_tone": tone})
    return {
        "kind": "section",
        "title": f"Stack · PR {position + 1} of {len(stack)}",
        "boxed": True,
        "children": rows,
    }


def _pull_detail_blocks(repo: dict[str, Any], pull: dict[str, Any], *, fresh: bool) -> list[dict[str, Any]]:
    """Selected PR details; stack-only entries deliberately omit unqueried review verdicts."""
    if pull.get("stack_only"):
        return [
            {
                "kind": "note",
                "tone": "warn",
                "text": (
                    "Review and CI details are not loaded for this stack member. Open the PR on GitHub for full status."
                ),
            }
        ]
    blocks: list[dict[str, Any]] = [_merge_callout(pull)]
    if fresh and (fix_target := fix_ci.target(repo, pull)) is not None:
        blocks.append(
            {
                "kind": "action",
                "label": "Fix CI in session",
                "icon": "wrench",
                "method": fix_ci.METHOD,
                "params": {"pr": fix_target.url},
                "tooltip": "Recheck this PR and ask the current agent for draft local fixes; never push automatically.",
            }
        )
    if not _is_merged(pull) and not _is_closed(pull):
        candidates = (
            _review_section(pull),
            _checks_section(pull.get("checks")),
            _comments_section(pull.get("comments")),
            _context_columns(pull),
        )
        blocks.extend(b for b in candidates if b is not None)
    activity = _activity_section(pull)
    if activity is not None:
        blocks.append(activity)
    return blocks


def _repo_status_rows(repos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows for the repos that contribute no PR to the selector: a failed lookup, a
    non-GitHub checkout, or a clean branch. Grouped and folded when they are only
    context alongside repos that do have PRs."""
    rows: list[dict[str, Any]] = []
    for repo in repos:
        name = repo.get("name") or repo.get("repo") or "repo"
        if repo.get("error"):
            rows.append(
                {
                    "kind": "row",
                    "label": name,
                    "value": str(repo["error"].get("hint", "error")).splitlines()[0],
                    "icon": _ICON_ERROR,
                    "tone": "danger",
                }
            )
        elif not repo.get("repo"):
            rows.append({"kind": "row", "label": name, "value": "not a GitHub remote"})
        elif not (repo.get("pulls") or []):
            row: dict[str, Any] = {"kind": "row", "label": name, "value": "no open PR"}
            if repo.get("branch"):
                row["sublabel"] = str(repo["branch"])
            rows.append(row)
    return rows


# A button the host renders in the pane; clicking it forwards github.refresh to
# this worker (host POST /api/plugins/{id}/action -> stdin notification), which
# re-fetches and re-pushes. The worker already handles github.refresh.
_REFRESH_ACTION = {
    "kind": "action",
    "label": "Refresh",
    "icon": "refresh-cw",
    "method": "github.refresh",
}

_TOKEN_NOTE = {
    "kind": "note",
    "tone": "warn",
    "text": (
        "No GitHub token: showing open PRs only. Set GITHUB_TOKEN or run `gh auth login` "
        "to see review state, CI checks, unresolved comments, and merged PRs."
    ),
}

# Budget-aware text for the always-on rate-limit note (#62). GitHub meters REST
# and GraphQL separately, so which budget is limited changes what still updates:
# a GraphQL-only limit keeps the REST-driven open-PR list fresh (only the rich
# CI/review fields go stale), while a REST limit freezes the list itself. The
# text is static (no live countdown) so the background pane push stays identical
# every tick until the budget refills.
_RATE_LIMIT_NOTE_TEXT = {
    "graphql": "GitHub GraphQL rate limit hit: CI and review details may be stale. The open-PR list still updates.",
    "rest": "GitHub REST rate limit hit: the pull request list may be stale until the budget resets.",
    "mixed": "GitHub API rate limit hit: showing cached pull request data until the budget resets.",
}


def _rate_limit_note(rate_limit: Any) -> dict[str, Any] | None:
    """A persistent warn note describing an active rate-limit backoff, or ``None``
    when none is active. ``rate_limit`` is the snapshot's ``{"budget", ...}`` from
    ``refresh._rate_limit_status``; an unknown budget degrades to the generic
    (``mixed``) wording rather than dropping the note."""
    if not isinstance(rate_limit, dict):
        return None
    budget = rate_limit.get("budget")
    key = budget if isinstance(budget, str) else "mixed"
    text = _RATE_LIMIT_NOTE_TEXT.get(key, _RATE_LIMIT_NOTE_TEXT["mixed"])
    if rate_limit.get("host"):
        text = f"{rate_limit['host']}: {text}"
    elif isinstance(rate_limit.get("hosts"), list) and rate_limit["hosts"]:
        text = _RATE_LIMIT_NOTE_TEXT["mixed"]
    return {"kind": "note", "tone": "warn", "text": text}


def _format_refreshed_at(value: Any) -> str | None:
    """ISO timestamp to compact pane text in the worker's local time. The worker
    runs on the user's machine, so local time is their computer's clock; rendering
    UTC here would mismatch every other local time the plugin shows (e.g. the
    rate-limit reset in ``main.py``)."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    # A tz-naive stamp is UTC by convention (``_utc_now_iso`` always emits one).
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone().strftime("%H:%M")


def _fit_to_budget(
    head: list[dict[str, Any]], middle: list[dict[str, Any]], tail: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Keep ``head`` + ``tail`` (heading/banner + divider/refresh) always; admit
    ``middle`` (per-repo) blocks until the JSON byte budget is hit, appending a
    truncation note when some are dropped. Fail-soft against the host's per-entry
    size cap: a too-big pane is trimmed, not rejected and blanked."""
    used = len(json.dumps(head)) + len(json.dumps(tail))
    kept: list[dict[str, Any]] = []
    truncated = False
    for block in middle:
        size = len(json.dumps(block))
        if used + size > _PANE_BUDGET:
            truncated = True
            break
        kept.append(block)
        used += size
    if truncated:
        kept.append({"kind": "note", "text": "more not shown (truncated to fit)", "tone": "neutral"})
    return head + kept + tail


def _resolve_selection(
    pulls: list[tuple[dict[str, Any], dict[str, Any]]], selected_key: Any
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The ``(repo, pull)`` the pane details. The user's remembered choice when it
    is still in the snapshot, else the most-actionable PR: a selection must never
    survive the PR it named being merged, closed or renamed out of the list."""
    if not pulls:
        return None
    if isinstance(selected_key, str):
        for repo, pull in pulls:
            if _pull_key(repo, pull) == selected_key:
                return repo, pull
    return pulls[0]


def _auth_notes(repos: list[dict[str, Any]], auth: dict[str, Any]) -> list[dict[str, Any]]:
    """Show each relevant host's authentication hint at most once."""
    notes: list[dict[str, Any]] = []
    noted: set[str] = set()
    for repo in repos:
        name = repo.get("host") or "github.com"
        if repo.get("account") or name in noted or (auth.get(name) or {}).get("present", True):
            continue
        noted.add(name)
        if name == "github.com":
            notes.append(dict(_TOKEN_NOTE))
        else:
            host = GitHubHost.enterprise(name)
            notes.append(
                {
                    "kind": "note",
                    "tone": "warn",
                    "text": (
                        f"No token for {name}: showing open PRs only. Run: {host.login_hint}. Or {host.token_hint}."
                    ),
                }
            )
    return notes


def _pane_blocks(
    repos: list[dict[str, Any]],
    *,
    auth: dict[str, Any],
    rate_limit: Any = None,
    selected_key: Any = None,
    fresh: bool = False,
) -> list[dict[str, Any]]:
    """The pane's block list: a PR selector across the workspace, then the selected
    PR's detail, then whatever repos contribute no PR. No leading heading block: the
    dock tab (and the TUI overlay's own heading) already names the pane, so one here
    only repeated it."""
    head: list[dict[str, Any]] = []
    has_github_repo = any(repo.get("repo") for repo in repos)
    # Surface an active rate-limit at the top, on background refreshes too (#62):
    # the pane, not just a forced-refresh toast, explains why the data is stale.
    # Only when there is a GitHub repo whose data the limit affects.
    if has_github_repo:
        note = _rate_limit_note(rate_limit)
        if note is not None:
            head.append(note)
    pulls = _session_pulls(repos)
    selection = _resolve_selection(pulls, selected_key)
    relevant = [selection[0]] if selection is not None else [r for r in repos if r.get("repo")]
    head.extend(_auth_notes(relevant, auth))
    tail = [{"kind": "divider"}, dict(_REFRESH_ACTION)]

    if not repos:
        return _fit_to_budget(head, [{"kind": "note", "text": "no repos in this workspace", "tone": "neutral"}], tail)

    middle: list[dict[str, Any]] = []
    if selection is not None:
        chosen_key = _pull_key(*selection)
        # The selector renders even for a single PR: it is the pane's title for the
        # detail below it, and it carries the signal strip and the link out.
        middle.append(
            {
                "kind": "section",
                "children": [
                    _pr_row(
                        repo,
                        pull,
                        selected=_pull_key(repo, pull) == chosen_key,
                        show_repo=len({_pull_key(item, pr).rsplit("#", 1)[0] for item, pr in pulls}) > 1,
                    )
                    for repo, pull in pulls
                ],
            }
        )
        stack = _stack_section(*selection)
        if stack is not None:
            middle.append(stack)
        middle.extend(_pull_detail_blocks(*selection, fresh=fresh))

    status_rows = _repo_status_rows(repos)
    if status_rows:
        # Folded away when there is real work above them; shown outright when they
        # are all there is to say about the workspace.
        if selection is not None and len(repos) > 1:
            middle.append(
                {
                    "kind": "section",
                    "title": f"Other repos ({len(status_rows)})",
                    "children": status_rows,
                    "collapsible": True,
                    "collapsed": True,
                    "tone": "neutral",
                }
            )
        else:
            middle.extend(status_rows)
    return _fit_to_budget(head, middle, tail)


def _pane_footer(freshness: Any, selection: tuple[dict[str, Any], dict[str, Any]] | None) -> dict[str, Any] | None:
    """The pane's pinned status line: when the data was last refreshed, and the
    selected PR's verdict in a word. ``None`` when neither half is known, so the
    host renders no empty bar."""
    footer: dict[str, Any] = {}
    if isinstance(freshness, dict):
        at = _format_refreshed_at(freshness.get("refreshed_at"))
        if at is not None:
            stale = freshness.get("stale") is True
            footer["text"] = f"last good refresh {at}" if stale else f"refreshed {at}"
            footer["icon"] = "clock" if stale else "refresh-cw"
    if selection is not None and not selection[1].get("stack_only"):
        verdict = _merge_verdict(selection[1])
        footer["value"] = verdict["short"]
        footer["tone"] = verdict["tone"]
    return footer or None


def snapshot_ui_state_params(
    snapshot: dict[str, Any],
    *,
    chips_on: frozenset[str] = _ALL_CHIPS,
    show_column: bool = True,
    dense_glyphs: bool = False,
    selected: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """``ui.state.set`` params for a refresh snapshot: per session, a ``row-badge``
    (a chip sequence per PR), a ``row-column`` (the status summary), and a ``pane``
    (the GitHub tool-window), plus one global ``sort-key`` and the global
    ``filter-facet`` entries. ``chips_on`` is the set
    of enabled chip categories (``review``/``ci``/``comments``); a disabled one is
    hidden from both the badge and the column. ``show_column`` False hides the
    words while preserving the sort scalar. ``dense_glyphs`` is the dense
    representation (``dense_row_badge_glyphs``): every badge chip carries a
    one-character mark -- the terminal row renders ``text`` alone, since it paints
    no icons, while the web chip renders it beside its ``icon`` -- and the
    row-column drops its words while keeping ``sort_value``/``filter_values``, so
    the row is marks and a sort scalar. Off by default, which is byte-for-byte the
    payload the web row renders. Pure and total: a missing/partial snapshot yields
    no pushes rather than raising.
    """
    raw_sessions = snapshot.get("sessions")
    if not isinstance(raw_sessions, list):
        return []
    sessions = raw_sessions
    auth = snapshot.get("auth") or {}
    rate_limit = snapshot.get("rate_limit")
    params: list[dict[str, Any]] = [
        {"slot": SORT_KEY_SLOT[0], "id": SORT_KEY_SLOT[1], "payload": dict(SORT_KEY_PAYLOAD)},
        *({"slot": FILTER_FACET_SLOT, "id": fid, "payload": dict(payload)} for fid, payload in FILTER_FACETS),
    ]
    for session in sessions:
        sid = session.get("session_id")
        if sid is None:
            continue
        repos = session.get("repos") or []
        # The row-badge also carries a top-level href: the highest-attention PR's
        # url. The host's `open_pr` command (open-ui-link) opens it, so the badge
        # is the always-present anchor (unlike the row-column, which the
        # show_status_text toggle can clear). Reuse the column's winner so the
        # icon, the words, and the opened PR all agree.
        badge_payload: dict[str, Any] = {"items": _badge_items(repos, chips_on, dense=dense_glyphs)}
        status_payload = _status_column(repos, chips_on, show_text=show_column and not dense_glyphs)
        primary_href = _status_href(repos, chips_on)
        if primary_href:
            badge_payload["href"] = primary_href
        params.append(
            {
                "slot": ROW_BADGE_SLOT[0],
                "id": ROW_BADGE_SLOT[1],
                "session_id": sid,
                "payload": badge_payload,
            }
        )
        params.append(
            {
                "slot": ROW_COLUMN_SLOT[0],
                "id": ROW_COLUMN_SLOT[1],
                "session_id": sid,
                "payload": status_payload,
            }
        )
        selected_key = (selected or {}).get(sid)
        freshness = session.get("freshness")
        pane_payload: dict[str, Any] = {
            "title": "GitHub",
            "default_location": PANE_DEFAULT_LOCATION,
            # No per-pane icon: the manifest's icon_asset (the real GitHub logo)
            # wins unconditionally in the activity bar and dock tab, falling back
            # to the manifest icon (git-branch) below that. A per-pane icon here
            # would only ever shadow both.
            "blocks": _pane_blocks(
                repos,
                auth=auth,
                rate_limit=rate_limit,
                selected_key=selected_key,
                fresh=isinstance(freshness, dict) and freshness.get("stale") is False,
            ),
        }
        footer = _pane_footer(session.get("freshness"), _resolve_selection(_session_pulls(repos), selected_key))
        if footer is not None:
            pane_payload["footer"] = footer
        params.append(
            {
                "slot": PANE_SLOT[0],
                "id": PANE_SLOT[1],
                "session_id": sid,
                "payload": pane_payload,
            }
        )
    return params
