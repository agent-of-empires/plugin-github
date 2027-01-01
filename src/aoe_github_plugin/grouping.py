"""Merge related suggestion items (stacked PRs, linked issues and PRs) into one card per group."""

from __future__ import annotations

import re
from typing import Any
from dataclasses import field as group_field
from dataclasses import dataclass
from urllib.parse import urlparse
from collections.abc import Callable

from aoe_github_plugin.suggestion_common import _PROMPTS
from aoe_github_plugin.suggestion_common import UNTRUSTED
from aoe_github_plugin.suggestion_common import PROMPT_BYTES
from aoe_github_plugin.suggestion_common import STRING_BYTES
from aoe_github_plugin.suggestion_common import _AUTHORED_READ
from aoe_github_plugin.suggestion_common import OWN_PR_BOUNDARY
from aoe_github_plugin.suggestion_common import AUTHORED_CRITERIA
from aoe_github_plugin.suggestion_common import _AUTHORED_DELIVERABLE
from aoe_github_plugin.suggestion_common import clamp
from aoe_github_plugin.suggestion_common import _nodes
from aoe_github_plugin.suggestion_common import _and_join
from aoe_github_plugin.suggestion_common import _draft_prompt
from aoe_github_plugin.suggestion_common import _state_target
from aoe_github_plugin.suggestion_common import _categorize_item
from aoe_github_plugin.suggestion_common import _authored_read_and_deliverable

# A group of more than this many units (a whole stack counts as one) publishes as separate cards.
MAX_GROUP_SIZE = 6


# Per-item grouping data (lineage, prompt kinds, references, stack membership). Private: the
# host rejects a key it does not know, so fetch_suggestions drops it before publishing.
STACK_KEY = "stack"
# Each merged card's represented (repository, category) pairs, so category limits count every
# member, not only the anchor. Private and dropped before publishing, like STACK_KEY.
_MEMBER_CATEGORIES_KEY = "_member_categories"
# The per-PR deliverable a review stack asks for, kept per prompt kind so a member's own
# obligation (a fresh review, a re-review after commits, a re-review after a dismissal) survives.
_STACK_REVIEW_DELIVERABLE: dict[str, str] = {
    "review_requested": (
        "write your findings as one draft review per requested PR, citing the file and line each point concerns"
    ),
    "re_review": (
        "write your findings as one draft review per PR that still needs one, "
        "saying what changed and whether each earlier point is addressed"
    ),
    "re_review_dismissed": (
        "write your findings as one draft review per PR that still needs one, "
        "saying whether each earlier point is still addressed"
    ),
}
_REVIEW_KINDS = frozenset({"review_requested", "re_review", "re_review_dismissed"})
_REF_URL_RE = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/(?:pull|issues)/(\d{1,9})\b")
_REF_TEXT_RE = re.compile(r"(?<![A-Za-z0-9_./-])(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#([1-9]\d{0,8})\b")
_CODE_RE = re.compile(
    r"^[ \t>]*(?:(?:[-*+]|\d{1,9}[.)])[ \t]+)*(`{3,}(?!`)(?![^\n]*`)|~{3,})(?s:.*?)(?:^[ \t>]*\1[`~]*[ \t]*\r?$|\Z)"
    r"|(?<!`)(`+)(?!`)[^\n]+?(?<!`)\2(?!`)",
    re.MULTILINE,
)
_MARKDOWN_LINK_RE = re.compile(r"\[[^\[\]\n]*\]\([^()\s]*(?:[ \t]+[\"'][^()\n]*)?\)")


def _github_identity(url: Any) -> tuple[str, int] | None:
    """``(owner/repo lowercased, number)`` from a github.com pull/issue URL."""
    parsed = urlparse(url) if isinstance(url, str) else None
    if not parsed or parsed.scheme not in {"http", "https"} or parsed.netloc.lower() != "github.com":
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) != 4 or parts[2] not in {"pull", "issues"} or not parts[3].isdigit() or len(parts[3]) > 9:
        return None
    return f"{parts[0]}/{parts[1]}".lower(), int(parts[3])


def _ref_from_node(node: Any, default_repo: str) -> tuple[str, int] | None:
    """``(owner/repo, number)`` for a GraphQL issue/PR node or URL."""
    if not isinstance(node, dict):
        return None
    identity = _github_identity(node.get("url"))
    if identity is not None:
        return identity
    number = node.get("number")
    if not isinstance(number, int) or isinstance(number, bool):
        return None
    repository = node.get("repository")
    repo = repository.get("nameWithOwner") if isinstance(repository, dict) else None
    repo = str(repo or default_repo).lower()
    return (repo, number) if repo else None


def _canonical_identity(value: Any) -> tuple[str, int] | None:
    if isinstance(value, (list, tuple)) and len(value) == 2:
        repo, number = value
        if isinstance(repo, str) and isinstance(number, int) and not isinstance(number, bool):
            return repo.lower(), number
    return None


def _apply_timeline_event(links: set[tuple[str, int]], event: dict[str, Any], repo: str) -> None:
    kind = event.get("__typename")
    if kind in {"ConnectedEvent", "DisconnectedEvent"}:
        identity = _ref_from_node(event.get("subject"), repo)
        if identity is not None:
            if kind == "ConnectedEvent":
                links.add(identity)
            else:
                links.discard(identity)
        return
    for field in ("source", "target", "subject", "closer", "pullRequest", "issue"):
        identity = _ref_from_node(event.get(field), repo)
        if identity is not None:
            links.add(identity)


def _timeline_links(node: dict[str, Any], repo: str) -> set[tuple[str, int]]:
    links: set[tuple[str, int]] = set()
    for key in ("timelineItems", "crossReferences", "linkedPullRequests"):
        container = node.get(key)
        events = container.get("nodes") if isinstance(container, dict) else container
        if not isinstance(events, list):
            continue
        for event in events:
            if isinstance(event, dict):
                _apply_timeline_event(links, event, repo)
    return links


def _body_links(body: Any, repo: str) -> set[tuple[str, int]]:
    if not isinstance(body, str):
        return set()
    prose = _CODE_RE.sub(" ", body)
    links = {(f"{owner}/{name}".lower(), int(number)) for owner, name, number in _REF_URL_RE.findall(prose)}
    text = _MARKDOWN_LINK_RE.sub(" ", prose)
    links.update((str(repo_name or repo).lower(), int(number)) for repo_name, number in _REF_TEXT_RE.findall(text))
    return links


def _node_link_sources(node: dict[str, Any], repo: str) -> dict[str, set[tuple[str, int]]]:
    """Each reference source on a node, keyed so a fresh field can replace an older one."""
    closing = {identity for ref in _nodes(node, "closingIssuesReferences") if (identity := _ref_from_node(ref, repo))}
    return {
        "closing": closing,
        "timeline": _timeline_links(node, repo),
        "body": _body_links(node.get("body"), repo),
    }


def _canonical_sources(raw: Any) -> dict[str, set[tuple[str, int]]]:
    """Link sources from stored metadata, tolerating old entries without source detail."""
    if not isinstance(raw, dict):
        return {}
    sources: dict[str, set[tuple[str, int]]] = {}
    for name, values in raw.items():
        if isinstance(name, str) and isinstance(values, (list, set, tuple)):
            links = {link for link in map(_canonical_identity, values) if link is not None}
            if links:
                sources[name] = links
    return sources


def _links_from_sources(sources: dict[str, set[tuple[str, int]]]) -> list[tuple[str, int]]:
    links: set[tuple[str, int]] = set()
    for source in sources.values():
        links.update(source)
    return sorted(links)


def _sources_from_links(links: Any) -> dict[str, list[tuple[str, int]]]:
    targets = sorted({link for link in map(_canonical_identity, links) if link is not None})
    return {"comment": targets} if targets else {}


def _stack_members(raw: dict[str, Any], repo: str) -> tuple[list[tuple[str, int]], dict[tuple[str, int], int]]:
    members: list[tuple[str, int]] = []
    positions: dict[tuple[str, int], int] = {}
    entries = raw.get("entries")
    nodes = entries.get("nodes") if isinstance(entries, dict) else None
    for index, member in enumerate(nodes if isinstance(nodes, list) else []):
        if not isinstance(member, dict):
            continue
        member_identity = _ref_from_node(member.get("pullRequest"), repo)
        if member_identity is None:
            continue
        members.append(member_identity)
        position = member.get("position")
        positions[member_identity] = (
            position if isinstance(position, int) and not isinstance(position, bool) else index + 1
        )
    return members, positions


def _stack_fields(node: dict[str, Any], repo: str, identity: tuple[str, int] | None) -> dict[str, Any]:
    """Native stack membership and position from a GraphQL PR node."""
    raw = node.get("stack")
    if not isinstance(raw, dict):
        return {}
    members, positions = _stack_members(raw, repo)
    if not members:
        return {}
    unique_members = sorted(set(members))
    stack_id = raw.get("id") if raw.get("id") is not None else raw.get("number")
    stack_key: tuple[Any, ...] = (
        (repo.lower(), "id", str(stack_id))
        if stack_id is not None
        else (repo.lower(), "members", tuple(unique_members))
    )
    own_position = positions.get(identity) if identity else None
    return {"stack_key": stack_key, "stack_members": unique_members, "position": own_position}


def _stack_info(pr: dict[str, Any], repo: str, kinds: list[str]) -> dict[str, Any]:
    """A PR's lineage, references, stack membership and prompt kinds for grouping.

    ``repo`` is the destination repository; ``head_repo`` is where the head branch lives,
    which is a fork for a cross-repository PR. A branch name only identifies a stack member
    when its head branch is in the destination repository: a fork's ``part-1`` is not the
    destination's ``part-1``, so two unrelated forks cannot look stacked.
    """
    head = pr.get("headRepository")
    number = pr.get("number")
    identity = (repo.lower(), number) if isinstance(number, int) and not isinstance(number, bool) else None
    sources = _node_link_sources(pr, repo)
    if identity is not None:
        for links in sources.values():
            links.discard(identity)
    info: dict[str, Any] = {
        "repo": repo,
        "kind": "pr",
        "number": number if isinstance(number, int) else None,
        "head_repo": str((head or {}).get("nameWithOwner") or "") if isinstance(head, dict) else "",
        "branch": str(pr.get("headRefName") or ""),
        "base": str(pr.get("baseRefName") or ""),
        "kinds": list(kinds),
        "links": _links_from_sources(sources),
        "link_sources": {name: sorted(links) for name, links in sources.items() if links},
    }
    info.update(_stack_fields(pr, repo, identity))
    return info


def _issue_group_info(issue: dict[str, Any], repo: str, number: int, kinds: list[str]) -> dict[str, Any]:
    identity = (repo.lower(), number)
    sources = _node_link_sources(issue, repo)
    for links in sources.values():
        links.discard(identity)
    return {
        "repo": repo,
        "kind": "issue",
        "number": number,
        "kinds": list(kinds),
        "links": _links_from_sources(sources),
        "link_sources": {name: sorted(links) for name, links in sources.items() if links},
    }


def _item_group_info(repo: str, number: int, kind: str, kinds: list[str], links: Any = ()) -> dict[str, Any]:
    identity = (repo.lower(), number)
    targets = {link for link in map(_canonical_identity, links) if link is not None}
    targets.discard(identity)
    return {
        "repo": repo,
        "kind": kind,
        "number": number,
        "kinds": list(kinds),
        "links": sorted(targets),
        "link_sources": _sources_from_links(targets),
    }


def _stack_link(item: dict[str, Any]) -> tuple[str, str, str, str] | None:
    """``(repository, head repository, head branch, base branch)`` for a PR item."""
    info = item.get(STACK_KEY)
    if not isinstance(info, dict):
        return None
    repo, head_repo = info.get("repo"), info.get("head_repo")
    branch, base = info.get("branch"), info.get("base")
    if not isinstance(repo, str) or not isinstance(head_repo, str):
        return None
    if not isinstance(branch, str) or not isinstance(base, str):
        return None
    if not repo or not head_repo or not branch or not base:
        return None
    return repo, head_repo, branch, base


def _item_info(item: dict[str, Any]) -> dict[str, Any]:
    info = item.get(STACK_KEY)
    return info if isinstance(info, dict) else {}


def _item_kind(item: dict[str, Any]) -> str:
    kind = _item_info(item).get("kind")
    if isinstance(kind, str) and kind:
        return kind
    if item.get("criterion") in {"assigned_issues", "new_issues"}:
        return "issue"
    variables = item.get("variables")
    if item.get("criterion") == "mentioned" and isinstance(variables, dict):
        return str(variables.get("kind") or "pr")
    return "pr"


def _item_identity(item: dict[str, Any]) -> tuple[str, int] | None:
    info = _item_info(item)
    repo, number = info.get("repo"), info.get("number")
    if isinstance(repo, str) and isinstance(number, int) and not isinstance(number, bool):
        return repo.lower(), number
    target = _state_target(item)
    return (target[0].lower(), target[1]) if target is not None else None


def _union_branch_links(
    links: list[tuple[str, str, str, str] | None],
    union: Callable[[int, int], None],
    shared_base: set[int] | None = None,
) -> None:
    heads: dict[tuple[str, str], list[int]] = {}
    for index, link in enumerate(links):
        # Only a head branch in the destination repository can be another PR's base.
        if link is not None and link[0].lower() == link[1].lower():
            heads.setdefault((link[0].lower(), link[2]), []).append(index)
    for index, link in enumerate(links):
        if link is None or index in (shared_base or ()):
            continue
        for base_index in heads.get((link[0].lower(), link[3]), []):
            if base_index != index:
                union(base_index, index)


def _shared_base_members(items: list[dict[str, Any]]) -> set[int]:
    """PRs based on a branch that is a shared base (``develop``, a release branch), not their parent.

    Several PRs on one base branch are a branching stack when they share the base PR's author;
    a child by someone else is an unrelated sibling and joins nothing, so another author's PR
    on your stack branch leaves your stack whole. A base with one child is always a parent,
    and an unknown author (a mention carries none) is never a different one.
    """
    links = [_stack_link(item) for item in items]
    on_base: dict[tuple[str, str], list[int]] = {}
    heads: dict[tuple[str, str], list[int]] = {}
    for index, link in enumerate(links):
        if link is not None:
            on_base.setdefault((link[0].lower(), link[3]), []).append(index)
            if link[0].lower() == link[1].lower():
                heads.setdefault((link[0].lower(), link[2]), []).append(index)
    shared: set[int] = set()
    for key, children in on_base.items():
        if len(children) < 2:
            continue
        owners = {_item_author(items[index]) for index in heads.get(key, [])} - {""}
        shared.update(index for index in children if owners and _item_author(items[index]) not in (owners | {""}))
    return shared


def _item_author(item: dict[str, Any]) -> str:
    variables = item.get("variables")
    return str(variables.get("author") or "").lower() if isinstance(variables, dict) else ""


def _union_stack_members(
    items: list[dict[str, Any]], identities: dict[tuple[str, int], int], union: Callable[[int, int], None]
) -> None:
    owners: dict[Any, int] = {}
    for index, item in enumerate(items):
        info = _item_info(item)
        stack_key = info.get("stack_key")
        if stack_key is not None:
            if stack_key in owners:
                union(owners[stack_key], index)
            else:
                owners[stack_key] = index
        for raw_member in info.get("stack_members") or []:
            member = _canonical_identity(raw_member)
            if member in identities and identities[member] != index:
                union(index, identities[member])


def _closing_links(item: dict[str, Any]) -> set[tuple[str, int]]:
    """The closing-issue identities an item names, as canonical identities."""
    links: set[tuple[str, int]] = set()
    sources = _item_info(item).get("link_sources")
    if isinstance(sources, dict):
        for raw in sources.get("closing") or []:
            identity = _canonical_identity(raw)
            if identity is not None:
                links.add(identity)
    return links


def _item_repo(item: dict[str, Any]) -> str:
    repo = _item_info(item).get("repo")
    return repo.lower() if isinstance(repo, str) else ""


def _reference_pairs(
    items: list[dict[str, Any]], identities: dict[tuple[str, int], int]
) -> list[tuple[int, int, bool]]:
    """Item pairs joined by a reference that resolves to a known candidate of the same repository.

    Only references whose canonical identity is present in ``identities`` make a pair; two
    items that close the same issue pair with each other when neither can pair with the issue itself.
    References that are not members of the candidate set are ignored, so an external epic or
    tracking issue cannot fuse unrelated items. A reference joins items of one repository only:
    a session works in one checkout. The third field marks a direct pair, a PR and an issue it
    closes, which is not dropped with a hub's edges.
    """
    pairs: list[tuple[int, int, bool]] = []
    closing_owners: dict[tuple[str, tuple[str, int]], list[int]] = {}
    for index, item in enumerate(items):
        closes = _closing_links(item)
        for raw_ref in _item_info(item).get("links") or []:
            ref = _canonical_identity(raw_ref)
            target = identities.get(ref) if ref is not None else None
            if ref is not None and target is not None and target != index and ref[0] == _item_repo(item):
                pairs.append((index, target, ref in closes))
        for closing in closes:
            if closing in identities and closing[0] == _item_repo(item):
                continue
            owners = closing_owners.setdefault((_item_repo(item), closing), [])
            pairs.extend((index, owner, False) for owner in owners)
            owners.append(index)
    return pairs


def _is_capped(items: list[dict[str, Any]], index: int) -> bool:
    return bool(_item_info(items[index]).get("reference_capped"))


def _union_references(
    items: list[dict[str, Any]],
    identities: dict[tuple[str, int], int],
    find: Callable[[int], int],
    union: Callable[[int, int], None],
) -> None:
    """Union the reference pairs: closing pairs first, while their group stays within MAX_GROUP_SIZE units,
    then the others, skipping every edge of a hub item (see ``_stack_groups``)."""
    pairs = _reference_pairs(items, identities)
    units = dict.fromkeys(map(find, range(len(items))), 1)
    for first, second, direct in pairs:
        root, joining = find(first), find(second)
        if direct and root != joining and units[root] + units[joining] <= MAX_GROUP_SIZE:
            union(root, joining)
            units[root] += units[joining]
    for first, second, direct in pairs:
        if not (direct or _is_capped(items, first) or _is_capped(items, second)):
            union(first, second)


def _item_identities(items: list[dict[str, Any]]) -> dict[tuple[str, int], int]:
    identities: dict[tuple[str, int], int] = {}
    for index, item in enumerate(items):
        identity = _item_identity(item)
        if identity is not None:
            identities[identity] = index
    return identities


def _stack_roots(items: list[dict[str, Any]], *, references: bool = True) -> list[int]:
    """Union-find over branch lineage, native stacks and (unless ``references`` is off) issue/PR references."""
    parent = list(range(len(items)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(first: int, second: int) -> None:
        roots = find(first), find(second)
        if roots[0] != roots[1]:
            parent[roots[1]] = roots[0]

    identities = _item_identities(items)
    _union_branch_links([_stack_link(item) for item in items], union, _shared_base_members(items))
    _union_stack_members(items, identities, union)
    if references:
        _union_references(items, identities, find, union)
    return [find(index) for index in range(len(items))]


def _stack_groups(items: list[dict[str, Any]]) -> list[list[int]]:
    """Each group of two or more linked items, by item index, best-ranked first.

    Items join one group when they are stacked PRs (branch lineage or native stack
    membership), or when one references the other (closing links, body references or
    timeline cross-references). Missing intermediate stack members do not split a stack,
    and a mention or an issue joins the PRs it belongs with.
    """
    lanes: dict[str, list[int]] = {}
    for index, item in enumerate(items):
        lanes.setdefault(item.get("_scope", ""), []).append(index)
    if len(lanes) > 1:
        return [
            [indices[i] for i in group]
            for indices in lanes.values()
            for group in _stack_groups([items[i] for i in indices])
        ]
    structural = _stack_roots(items, references=False)
    pairs = _reference_pairs(items, _item_identities(items))
    groups = _group_by_root(_stack_roots(items))
    # A group of more than MAX_GROUP_SIZE units (a whole stack being one) is too broad to be one
    # task: the item whose references push it over (the one with the most) is a hub, and all its
    # edges are dropped for good (the flag keeps a later, partial regrouping from merging the
    # survivors of a cut). Direct pairs such as ``Fixes #N`` still merge, up to the cap.
    for _ in range(len(items)):
        hubs = [
            hub
            for group in groups
            if len({structural[index] for index in group}) > MAX_GROUP_SIZE
            for hub in [_reference_hub(items, group, pairs, structural)]
            if hub is not None
        ]
        if not hubs:
            break
        for hub in hubs:
            _item_info(items[hub])["reference_capped"] = True
        groups = _group_by_root(_stack_roots(items))
    return [group for group in groups if len(group) > 1]


def _reference_hub(
    items: list[dict[str, Any]], group: list[int], pairs: list[tuple[int, int, bool]], structural: list[int]
) -> int | None:
    """The member of ``group`` with the most live reference edges (lowest index on a tie).

    Edges inside one stack, and direct closing pairs, do not count: they never make a hub.
    """
    members = set(group)
    degree: dict[int, int] = {}
    for first, second, direct in pairs:
        if direct or structural[first] == structural[second]:
            continue
        if first in members and second in members and not (_is_capped(items, first) or _is_capped(items, second)):
            degree[first] = degree.get(first, 0) + 1
            degree[second] = degree.get(second, 0) + 1
    return max(degree, key=lambda index: (degree[index], -index)) if degree else None


def _group_by_root(roots: list[int]) -> list[list[int]]:
    grouped: dict[int, list[int]] = {}
    for index, root in enumerate(roots):
        grouped.setdefault(root, []).append(index)
    return list(grouped.values())


def _branch_ancestors(
    positions: dict[int, int],
    links: dict[int, tuple[str, str, str, str] | None],
    by_head: dict[tuple[str, str], int],
) -> set[int]:
    """Unpositioned PRs that sit below a positioned member through the branch chain."""
    below: set[int] = set()
    for index in positions:
        link = links[index]
        parent = by_head.get((link[0].lower(), link[3])) if link is not None else None
        while parent is not None and parent not in below and parent not in positions:
            below.add(parent)
            link = links[parent]
            parent = by_head.get((link[0].lower(), link[3])) if link is not None else None
    return below


def _native_positions(items: list[dict[str, Any]], indices: list[int]) -> dict[int, int]:
    positions: dict[int, int] = {}
    for index in indices:
        position = _item_info(items[index]).get("position")
        if isinstance(position, int):
            positions[index] = position
    return positions


def _stack_order(items: list[dict[str, Any]], indices: list[int]) -> list[int]:
    """``indices`` from the base branch upward, keeping the rank order within a level.

    ``items`` is every candidate, not just the members being ordered: after a side split a
    member's direct parent can be on the other side of the review, so depth is walked over
    the whole set even though only ``indices`` are ordered.
    """
    links = {index: _stack_link(item) for index, item in enumerate(items)}
    by_head: dict[tuple[str, str], int] = {}
    for index, link in links.items():
        if link is not None and link[0].lower() == link[1].lower():
            by_head[(link[0].lower(), link[2])] = index
    depths: dict[int, int] = {}

    def depth(index: int, seen: frozenset[int]) -> int:
        if index in depths:
            return depths[index]
        # A real stack has no cycle; one must never loop the refresh, so stop at a repeat.
        if index in seen:
            return 0
        link = links[index]
        parent = by_head.get((link[0].lower(), link[3])) if link is not None else None
        value = 0 if parent is None else 1 + depth(parent, seen | {index})
        depths[index] = value
        return value

    positions = _native_positions(items, indices)
    # A native position orders the members of a stack even when a middle PR is missing (branch depth
    # breaks there). A PR below a positioned member through its branch comes first, by depth; any
    # other unpositioned member (a linked PR) comes last.
    if positions:
        below = _branch_ancestors(positions, links, by_head)

        def key(index: int) -> tuple[int, int, int]:
            if index in positions:
                return 1, positions[index], index
            return (0 if index in below else 2), depth(index, frozenset()), index

        return sorted(indices, key=key)
    return sorted(indices, key=lambda index: (depth(index, frozenset()), index))


def _group_order(items: list[dict[str, Any]], indices: list[int]) -> list[int]:
    """Group order: PRs from the base upward, then issues in their rank order."""
    prs = [index for index in indices if _item_kind(items[index]) == "pr"]
    others = [index for index in indices if _item_kind(items[index]) != "pr"]
    return _stack_order(items, prs) + sorted(others)


def _is_stack_group(items: list[dict[str, Any]], indices: list[int]) -> bool:
    """Whether stack or branch edges alone connect every member of the group."""
    if not all(_item_kind(items[index]) == "pr" for index in indices) or len(indices) < 2:
        return False
    structural = _stack_roots(items, references=False)
    return len({structural[index] for index in indices}) == 1


def _stack_reason(items: list[dict[str, Any]], order: list[int], anchor: dict[str, Any]) -> str:
    """The anchor's own reason, prefixed by every PR the card covers, base upward."""
    refs = " -> ".join("#" + items[index]["source_ref"].rsplit("#", 1)[1] for index in order)
    return clamp(f"Stack of {len(order)} PRs: {refs}; {anchor['reason']}", STRING_BYTES)


def _linked_reason(items: list[dict[str, Any]], order: list[int], anchor: dict[str, Any]) -> str:
    """The anchor's own reason, prefixed by every linked issue or PR the card covers."""
    anchor_identity = _item_identity(anchor)
    anchor_repo = anchor_identity[0] if anchor_identity is not None else ""
    refs: list[str] = []
    for index in order:
        identity = _item_identity(items[index])
        if identity is None:
            ref = items[index]["source_ref"].rsplit("#", 1)[1]
            refs.append(f"#{ref}")
        elif identity[0] == anchor_repo:
            refs.append(f"#{identity[1]}")
        else:
            refs.append(f"{identity[0]}#{identity[1]}")
    return clamp(f"Linked {len(order)} items: {', '.join(refs)}; {anchor['reason']}", STRING_BYTES)


def _stack_kinds(items: list[dict[str, Any]], order: list[int]) -> list[str]:
    """Every prompt kind the stack's members matched, in stack order and deduplicated."""
    kinds: list[str] = []
    for index in order:
        for kind in _item_kinds(items[index]):
            if kind not in kinds:
                kinds.append(kind)
    return kinds


def _item_kinds(item: dict[str, Any]) -> list[str]:
    """Every prompt kind one member matched, in its own order and deduplicated."""
    info = item.get(STACK_KEY)
    members = info.get("kinds") if isinstance(info, dict) else None
    kinds = [kind for kind in members if isinstance(kind, str)] if isinstance(members, list) else []
    if not kinds and isinstance(item.get("criterion"), str):
        kinds = [str(item["criterion"])]
    return list(dict.fromkeys(kinds))


def _member_requirement(kinds: list[str]) -> tuple[str, str, str]:
    """One member's read, deliverable and boundary over every kind it matched."""
    reads = "; ".join(dict.fromkeys(read for kind in kinds if (read := _prompt_read(kind))))
    deliverables: list[str] = []
    authored_kinds = [kind for kind in kinds if kind in AUTHORED_CRITERIA]
    if authored_kinds:
        _, authored_deliverables = _authored_read_and_deliverable(authored_kinds)
        deliverables.append(
            f"write a plan that covers {authored_deliverables}, "
            "make the changes it calls for in the working tree and run this repo's checks"
        )
    deliverables.extend(
        deliverable for kind in kinds if kind not in AUTHORED_CRITERIA and (deliverable := _prompt_deliverable(kind))
    )
    boundaries = list(dict.fromkeys(_prompt_boundary(kind) for kind in kinds)) or [OWN_PR_BOUNDARY]
    return reads, _and_join(list(dict.fromkeys(deliverables))), " ".join(boundaries)


def _stack_subject_budget(read: str, deliverable: str, boundary: str) -> int:
    """Bytes the subject may use once the read, deliverable and boundary are accounted for."""
    fixed = _draft_prompt("", read, deliverable, boundary)
    return PROMPT_BYTES - len(UNTRUSTED) - 1 - len(fixed.encode())


def _stack_urls(urls: list[str], budget: int) -> str:
    """The stack's URLs, or as many whole ones as fit ``budget`` bytes plus the rest's count.

    A 500-PR stack can name more URLs than a prompt holds. Shortening the list, never the
    deliverable or the boundary, keeps the draft-only restrictions in the prompt.
    """
    named: list[str] = []
    for url in urls:
        rest = len(urls) - len(named) - 1
        candidate = ", ".join([*named, url]) + (f" (and {rest} more)" if rest else "")
        if len(candidate.encode()) > budget and named:
            break
        named.append(url)
    rest = len(urls) - len(named)
    text = ", ".join(named)
    return f"{text} (and {rest} more)" if rest else text


def _fitted(subject: str, read: str, deliverable: str, boundary: str) -> str:
    """The draft prompt, shortening its subject rather than its deliverable or boundary."""
    return _draft_prompt(
        clamp(subject, max(_stack_subject_budget(read, deliverable, boundary), 1)), read, deliverable, boundary
    )


def _prompt_boundary(kind: str) -> str:
    if kind in AUTHORED_CRITERIA:
        return OWN_PR_BOUNDARY
    entry = _PROMPTS.get(kind)
    return entry[3] if entry is not None else OWN_PR_BOUNDARY


def _prompt_read(kind: str) -> str:
    if kind in AUTHORED_CRITERIA:
        return _AUTHORED_READ[kind]
    entry = _PROMPTS.get(kind)
    return entry[1] if entry is not None else ""


def _prompt_deliverable(kind: str) -> str:
    if kind in AUTHORED_CRITERIA:
        return _AUTHORED_DELIVERABLE[kind]
    if kind in _REVIEW_KINDS:
        return _STACK_REVIEW_DELIVERABLE.get(kind, _PROMPTS[kind][2])
    entry = _PROMPTS.get(kind)
    return entry[2] if entry is not None else ""


def _budgeted_url_list(urls: list[str], keep: int) -> str:
    """Whole URLs kept for one requirement group, plus the count of the rest."""
    if keep <= 0:
        return f"all {len(urls)} items"
    text = ", ".join(urls[:keep])
    rest = len(urls) - keep
    return f"{text} (and {rest} more)" if rest else text


def _requirement_fields(entries: list[tuple[list[str], str, str]], keeps: list[int]) -> tuple[str, str]:
    """The deliverable and boundary text, each URL kept associated with its own requirement."""
    deliverable = "; ".join(
        f"For {_budgeted_url_list(member_urls, keep)}: {requirement_deliverable}"
        for (member_urls, requirement_deliverable, _), keep in zip(entries, keeps, strict=True)
    )
    boundary = " ".join(
        f"For {_budgeted_url_list(member_urls, keep)}: {requirement_boundary}"
        for (member_urls, _, requirement_boundary), keep in zip(entries, keeps, strict=True)
    )
    return deliverable, boundary


def _budget_requirement_fields(
    entries: list[tuple[list[str], str, str]], reads: str, head: str, urls: list[str]
) -> tuple[str, str]:
    """Requirement fields whose paired URL lists fit the prompt without clipping instructions."""
    keeps = [0] * len(entries)
    deliverable, boundary = _requirement_fields(entries, keeps)
    limit = PROMPT_BYTES - len(UNTRUSTED) - 1
    # Reserve the subject's first URL summary, then share the rest between both
    # requirement association lists until no further whole URL fits.
    subject_reserve = len(urls[0].encode()) + (len(f" (and {len(urls) - 1} more)".encode()) if len(urls) > 1 else 0)
    used = len(_draft_prompt(head + ".", reads, deliverable, boundary).encode())
    while True:
        progressed = False
        for position, (member_urls, _, _) in enumerate(entries):
            if keeps[position] >= len(member_urls):
                continue
            old = _budgeted_url_list(member_urls, keeps[position])
            new = _budgeted_url_list(member_urls, keeps[position] + 1)
            delta = 2 * (len(new.encode()) - len(old.encode()))
            if used + delta + subject_reserve <= limit:
                keeps[position] += 1
                used += delta
                progressed = True
        if not progressed:
            break
    return _requirement_fields(entries, keeps)


def _stack_head(
    anchor: dict[str, Any], urls: list[str], *, is_stack: bool, authored_only: bool, review_only: bool
) -> str:
    if is_stack and authored_only:
        return (
            f"On {anchor['source_url']}, this PR is yours and is one of {len(urls)} stacked PRs, from the base upward: "
        )
    if is_stack and review_only:
        return f"Review the stack of {len(urls)} PRs, from the base upward: "
    if is_stack:
        return f"Work on the stack of {len(urls)} PRs, from the base upward: "
    return f"Work on these {len(urls)} linked items: "


def _stack_prompt(
    items: list[dict[str, Any]], order: list[int], anchor_index: int, *, is_stack: bool | None = None
) -> str:
    """One draft prompt for the whole group, with every member URL and requirement.

    The read, deliverable and boundary cover every member's own requirement, not just the
    criterion each member was ranked under. The URL lists in the subject and in both
    requirement associations are shortened on a group too large to name in full, while the
    instructions and side-effect boundaries are always kept.
    """
    anchor = items[anchor_index]
    urls = [items[index]["source_url"] for index in order]
    kinds = _stack_kinds(items, order)
    if is_stack is None:
        is_stack = all(_item_kind(items[index]) == "pr" for index in order)
    authored_only = bool(kinds) and all(kind in AUTHORED_CRITERIA for kind in kinds)
    review_only = bool(kinds) and all(kind in _REVIEW_KINDS for kind in kinds)
    reads = "; ".join(dict.fromkeys(read for kind in kinds if (read := _prompt_read(kind))))
    head = _stack_head(anchor, urls, is_stack=is_stack, authored_only=authored_only, review_only=review_only)
    requirements: dict[tuple[str, str], list[str]] = {}
    for index in order:
        _, deliverable, boundary = _member_requirement(_item_kinds(items[index]))
        requirements.setdefault((deliverable, boundary), []).append(items[index]["source_url"])
    if len(requirements) <= 1:
        deliverable, boundary = next(iter(requirements), ("", OWN_PR_BOUNDARY))
    else:
        entries = [
            (member_urls, requirement_deliverable, requirement_boundary)
            for (requirement_deliverable, requirement_boundary), member_urls in requirements.items()
        ]
        deliverable, boundary = _budget_requirement_fields(entries, reads, head, urls)
    budget = _stack_subject_budget(reads, deliverable, boundary) - len((head + ".").encode())
    url_text = _stack_urls(urls, budget) if budget > 0 else ""
    if len(url_text.encode()) > budget:
        url_text = ""
    return _fitted(head + url_text + ".", reads, deliverable, boundary)


MAX_WIRE_MEMBERS = 500


@dataclass
class MemberGrouping:
    """Snapshot-local output; neither the group nor a sibling is an item identity."""

    groups: list[dict[str, list[str]]] = group_field(default_factory=list)
    omitted: list[tuple[str, int]] = group_field(default_factory=list)

    def capacity_detail(self) -> str:
        """Bounded, human-readable overflow information for the provider check."""
        if not self.omitted:
            return ""
        count = len(self.omitted)
        total = sum(size for _, size in self.omitted)
        summary = f"{count} card(s) ({total} members) deferred by the 500-member limit."
        examples = ", ".join(
            f"{ref} ({size})" for ref, size in sorted(self.omitted, key=lambda row: row[1] <= MAX_WIRE_MEMBERS)[:5]
        )
        more = f", and {count - 5} more" if count > 5 else ""
        return f"{summary} {examples}{more}."


def _anchor_order(items: list[dict[str, Any]], indices: list[int]) -> list[int]:
    """The historical anchor tiers, keeping rank within each tier."""

    def tier(index: int) -> int:
        criterion = items[index]["criterion"]
        return 0 if criterion in AUTHORED_CRITERIA else 1 if criterion == "assigned_issues" else 2

    return sorted(indices, key=lambda index: (tier(index), index))


def _pack_member_groups(
    items: list[dict[str, Any]],
    limit: int,
    limits: dict[str, int | None],
    viewer_login: str | None,
    grouping: MemberGrouping,
) -> list[dict[str, Any]]:
    """Admit whole ranked cards; return their real, individually actionable members in rank order."""
    groups = _stack_groups(items)
    covered = {index for group in groups for index in group}
    cards = sorted([*groups, *([i] for i in range(len(items)) if i not in covered)], key=min)
    counts: dict[tuple[str, str], int] = {}
    kept: set[int] = set()
    accepted_cards = 0
    grouping.groups.clear()
    grouping.omitted.clear()
    for indices in cards:
        if accepted_cards >= limit:
            break
        if len(kept) + len(indices) > MAX_WIRE_MEMBERS:
            grouping.omitted.append((items[min(indices)]["source_ref"], len(indices)))
            continue
        needs: dict[tuple[str, str], int] = {}
        if viewer_login is not None:
            for index in indices:
                item = items[index]
                cat = _categorize_item(item, viewer_login)
                if (limits.get(cat) or 0) > 0:
                    key = (item["variables"]["repo"], cat)
                    needs[key] = needs.get(key, 0) + 1
        if any(counts.get(key, 0) + amount > (limits.get(key[1]) or 0) for key, amount in needs.items()):
            continue
        for key, amount in needs.items():
            counts[key] = counts.get(key, 0) + amount
        kept.update(indices)
        accepted_cards += 1
        if len(indices) > 1:
            grouping.groups.append(
                {
                    "member_ids": [items[i]["id"] for i in _group_order(items, indices)],
                    "anchor_order": [items[i]["id"] for i in _anchor_order(items, indices)],
                }
            )
    return [item for index, item in enumerate(items) if index in kept]


def _anchor_index(items: list[dict[str, Any]], indices: list[int]) -> int:
    """The member whose identity the card shows.

    The best-ranked own PR first (a session binds to a pull request URL), then the best-ranked
    assigned issue, else the best-ranked member.
    """
    return _anchor_order(items, indices)[0]


def _merge_stacks(items: list[dict[str, Any]], viewer_login: str | None = None) -> list[dict[str, Any]]:
    """One item per linked group, at the group's best-ranked position; every other item unchanged.

    The item is one member, the anchor, in every displayed field (id, source_url, source_ref,
    criterion and variables; the host checks them against the source's declaration): the best-ranked
    own-work member (an authored PR criterion or an assigned issue), else the best-ranked one, so a
    review-side PR anchors a card only when the group holds no own work. A session
    started from it binds to the member it shows, and its id hashes that member's URL. Its reason
    and draft prompt name every PR or issue in the group. Only the displayed member's own legacy
    IDs are carried forward. Other members' IDs are distinct identities: grouping can change via
    untrusted references, and the host's rename permanently consumes their state. Membership
    (including an apparent rank swap) cannot prove that state belongs to this card.
    """
    groups = _stack_groups(items)
    if not groups:
        return items
    merged_at: dict[int, dict[str, Any]] = {}
    covered: set[int] = set()
    for indices in groups:
        slot = min(indices)
        anchor_index = _anchor_index(items, indices)
        order = _group_order(items, indices)
        anchor = items[anchor_index]
        is_stack = _is_stack_group(items, indices)
        prompt = _stack_prompt(items, order, anchor_index, is_stack=is_stack)
        card = {
            **anchor,
            "reason": _stack_reason(items, order, anchor) if is_stack else _linked_reason(items, order, anchor),
            "draft": {
                **anchor["draft"],
                "prompt": f"{UNTRUSTED} {clamp(prompt, PROMPT_BYTES - len(UNTRUSTED) - 1)}",
            },
        }
        if viewer_login is not None:
            card[_MEMBER_CATEGORIES_KEY] = [
                (str(items[index].get("variables", {}).get("repo", "")), _categorize_item(items[index], viewer_login))
                for index in indices
            ]
        merged_at[slot] = card
        covered.update(index for index in indices if index != slot)
    merged: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if index not in covered:
            merged.append(merged_at.get(index, item))
    return merged
