# GitHub plugin for Agent of Empires

GitHub integration for [Agent of Empires](https://github.com/agent-of-empires/agent-of-empires).
Surface pull request state alongside your agent sessions, and (later) drive the
common git/GitHub operations from #658 without dropping into a terminal.

> Status: **read operations + explicit Fix CI request**. This release ports the GitHub client + token-auth
> layer from AoE core (PR #1681 / issue #1667) into a Tier 1 plugin worker, with
> structured `github.status` (open PRs for the branch, each with its URL) and
> `github.open` (open-in-GitHub). The per-session pane shows rich PR state
> (state incl. merged, review state, merge conflicts, merge queue position and
> state, CI checks, and unresolved comments) when a token is present, degrading
> to open PRs only without one. The explicit Fix CI pane action requests an
> agent pass in the current session; GitHub writes (create/merge PR, push, pull)
> remain follow-ups.

## Layout

```
src/aoe_github_plugin/
  main.py            JSON-RPC stdio loop + method dispatch (entrypoint)
  hosts.py           host identity, offline discovery, and remote matching
  auth.py            per-host token resolution (environment, then stored gh credentials)
  client.py          GitHubClient + header-driven error classification
  errors.py          error taxonomy, each variant with an actionable hint
  handlers.py        the plugin's features (github.status)
  fix_ci.py          checkout-bound, draft-only agent requests
  utils/             gitctx (remote/branch introspection), rpc (response builders)
tests/               pytest suite (no network, no real gh)
```

## Install

From the dashboard (Settings -> Plugins -> Discover) or the CLI:

```sh
aoe plugin install agent-of-empires/plugin-github
```

Installing prompts for the plugin's declared capabilities (`net`,
`runtime.worker`, `session.read`, `notifications`, `browser_open`, `session.message`) before
anything is written. The `session.message` grant is used only for the explicit
**Fix CI in session** action in the GitHub pane. It does not create sessions,
request unattended permissions, or grant GitHub writes.

## What it contributes

| Kind    | Detail                                                             |
| ------- | ------------------------------------------------------------------ |
| Command | `status` -> worker method `github.status`                          |
| Command | `refresh` -> worker method `github.refresh`                        |
| Command | `open` (open-in-GitHub) -> worker method `github.open`             |
| Command | `open_pr` (`GitHub: open PR`) -> client `open-ui-link` action, default chord `Ctrl+Shift+G` |
| UI      | a `row-badge` (`github_pr_badge`), a `row-column` status cell (`github_pr_status`), a `sort-key` (`github_pr_attention`), six `filter-facet`s (`github_ci`, `github_review`, `github_pr`, `github_comments`, `github_conflicts`, `github_queue`), and a `pane` tool-window (`github_pane`) |
| Worker  | `aoe-github-worker`, ndjson JSON-RPC over stdio                    |

The CLI nests those commands under the manifest's `github` group (SDK API 27):
`aoe github status`, `aoe github refresh`, `aoe github open`, and
`aoe github open_pr`.

### Fix CI in the current session

When the selected open PR matches a checkout's exact head repository and branch
and at least one check run is failing, the web GitHub pane offers **Fix CI in
session**. The worker binds each displayed action to a single-use token for
that session and PR. A click forces a fresh read of that session's PR and checks; stale,
closed, mismatched, passing or unavailable results send nothing. The action
uses `github.fixCi` and the host's `sessions.message.send` RPC (API 15), so the
worker needs the `session.message` capability but no session creation or
unattended approval grant. It asks the current agent to verify the checkout and
logs, prepare draft local fixes and tests, and show the plan and diff before any
GitHub writes. Check names and logs are not interpolated into the request.
The plugin itself does not perform GitHub writes. The message asks the agent
not to write; it does not change the agent’s existing approval mode. For terminal
sessions the host delivers plain input. The host may queue or steer the message
when the agent is busy. The worker allows 30 seconds for the host's bounded
message delivery, reports known refusals separately, and never automatically
retries an uncertain delivery. After an uncertain response, check the session
before clicking again. Background refreshes and suggestions do not
invoke this action. Existing pane buttons are read-only in the terminal.

### GitHub suggestions

On an Agent of Empires host with SDK API 76 and the member-group contract, this plugin publishes
host-managed suggested sessions, independent of AoE sessions. Stable AoE 1.32.0
supports API 75 and refuses this manifest. The `>=1.32.0` version floor admits
a `1.32.1-nightly.*` preflight carrying API 76 because the host matches nightlies
as the stable version they build on; the separate hard API check rejects older
hosts. This change must not be merged or released until a compatible host with
the member-group contract is available. Each source below is
one criterion declared in the manifest's `[suggestions]` block. The host owns the
per-profile on/off switch for every criterion. Before each discovery the worker
asks the host which are on and makes no GitHub request for one that is off; if
the host does not answer, the worker publishes `suggestions.error` and queries
nothing.

| Criterion | What it finds | GitHub query |
|---|---|---|
| `changes_requested` | Your open PRs with a current changes-requested verdict on the head commit | `is:open is:pr author:@me draft:false` |
| `re_review` | PRs you reviewed that got new commits since or whose review was dismissed, without a formal re-request | `is:open is:pr reviewed-by:@me -author:@me -review-requested:@me draft:false` |
| `review_requested` | Open PRs where your review is requested | `is:open is:pr review-requested:@me draft:false` |
| `review_thread_reply` | Your open PRs with unresolved review threads where someone else commented last | shares the `author:@me` search |
| `merge_conflict` | Your open PRs that conflict with their base branch | shares the `author:@me` search |
| `ci_failed` | Your open PRs whose head commit has failed or errored checks | shares the `author:@me` search |
| `mentioned` | Unread issue or PR comments that mention you or your team | `GET /notifications` (ETag-cached, so an unchanged inbox is free) |
| `assigned_issues` | Open issues assigned to you | `is:open is:issue assignee:@me` |
| `new_issues` | Issues opened by others in the last 7 days in repositories you administer | `is:open is:issue -author:@me created:>=<date>` over the repositories below, kept only where your permission is admin or maintain |

The four `author:@me` criteria run one search and publish one item per PR; its
criterion is the first match in the order above and its reason lists every
match. Items are ranked in that table order, then by recency, and deduplicated
by source URL. Every item carries `variables` for the host's prompt templates
(`repo`, `org`, `title`, `url`, `timestamp`, plus criterion-specific names); the
manifest lists them per criterion, and an authored-PR variable that did not
match is an empty string.

Stacked pull requests and linked issues and pull requests publish as one item
per group instead of one per source. A stack is a run of suggested PRs in one
repository where one PR's base branch is another's head branch in that same
repository, or PRs that share a GitHub native stack. Native stack membership
keeps one card together when an intermediate PR is missing from the suggestion
items; the stack fields on the PR search and on the state read cover it. Several PRs on one base branch are a branching stack when they share the base
PR's author; a child by another author (`develop`, a release branch, or a
colleague's PR on your stack branch) is an unrelated sibling and does not join the
base PR, while the same-author children still do. The author check reads
the current candidates, so it is not remembered after a sibling drops out. A lower PR's head branch must be the repository's own, since a fork's
branch of the same name is not it; the upper PR may come from a fork, because
its base names a branch the repository really has. Issues and PRs that reference
each other also join one card: a PR's closing issue links, a body or comment
reference (`#12` or `owner/repo#12`, but not inside code or a Markdown link, and
not a number that starts with 0, such as `#001122`), and timeline
cross-references are the edges, and only between items that are themselves
suggestions in the same
repository (a cross-repository reference never merges, since a session works in
one checkout): two items that merely cite the same third reference stay separate,
but two PRs that both close the same issue share one card. A group of more than 6
units (a whole stack counts as one unit) held together by references is too broad
for one task: the item that pushes it over (the one with the most references, such
as a tracking issue many items cite) loses all its reference edges and the rest
regroup, so a direct pair such as a PR and the issue it closes still shares a card
(even when that issue is the hub) while the items that only cite the hub become
separate cards. Closing links join in suggestion order, and one that would take
the group past 6 units is skipped, so some of the PRs that close one issue, or some
of the issues one PR closes, can end up on other cards. A stack has no size
cap. Grouping crosses the
own-PR and review sides, so one card's prompt keeps the boundary for every member
it covers. The card is one displayed member, the anchor, in every displayed
field (criterion, variables, `source_url`, `source_ref`): the best-ranked
own PR, else the best-ranked assigned issue, else the best-ranked member (a
session binds to a pull request URL, so an own PR anchors before an issue), so a review request anchors a card only
when it carries none. The card sits at the group's best-ranked position. So
a session started from it binds to the item it shows, and its `id` hashes that
member's URL. A suggestion's `id` hashes its canonical URL, so one PR keeps one
id as its criterion changes, except that `review_requested` and `re_review`
also hash their criterion so a re-review still auto-starts. An own-work anchor
still represents the whole grouped card. For ordinary PRs and issues, including
mentions, assigned and new issues, the URL remains the identity, so dismissals
continue following the same source across criteria. The worker emits
`previous_ids` (API 75) with the old criterion-based hashes that existed before
#184 for the displayed source only. The host moves dismissals, stale times,
auto-start state and session links, deleting the previous IDs' state. Initial
reviews and re-reviews do not alias each other: a fresh review must not inherit
a prior phase's once-only state. An ordinary PR carries five legacy hashes and
an issue carries three, below the host's 32-alias limit. A group can form or split through ordinary body references, so co-membership
is not proof of shared identity, even within a stack. Rank changes that select a different anchor do not migrate state
between members. This is the default, legacy presentation mode. Its `reason` lists
the group's members (a stack base upward)
and its draft prompt carries every member's URL and requirement in that order,
shortening the URL list rather than the draft-only boundary if the group is too
large to name in full. A group costs one slot of `suggestion_limit`. Unread mentions are read before
the limit is applied (their lineage and stack data come from that read, and a
closed one holds no slot), and the later revalidation reuses that read. Only the
initial timeline page participates in the cut; the worker reads continuation
pages once per node ID for retained, open candidates. Later timeline links can
join or separate retained candidates, but do not recover an item already cut.
Every member is revalidated before the card is assembled, so a member that merged or
closed meanwhile drops out alone and the rest still publish. Only items that
matched an enabled criterion are grouped, so a missing intermediate PR splits a
branch-lineage stack (a native stack keeps it together). Draft PRs are not suggested, so they never join a card.

**Opt-in member grouping (`member_grouping`, off by default, API 76).**
The same stacks and linked groups retain one card but publish each member as
its own actionable item with its own URL, criterion, review phase, historical
aliases and individual draft. Group metadata gives presentation order and
anchor priority, not a persistent identity. Grouped items are manual-start
only; an ungrouped item still follows its source's ordinary auto-start
setting. Dismissals, auto-start history and Session links remain keyed to
the member and review phase. A pure rank change does not change the member
payload or transfer state. Changing from the old combined draft to the
individual draft can make a trigger-scoped dismissal reappear once; that is
a real change to the item, not a rename. We do not infer sibling links or
auto-start history from an existing combined-draft Session.

The worker revalidates the candidates before packing cards in rank order,
within the account route that discovered each member. The card limit remains
`suggestion_limit` and per-repository category caps count every member.
Each published member consumes one of the host's 500 item slots. Group
references consume no additional slots. If a whole card cannot fit, it is
deferred and a later smaller card can use the remaining slots. A stack
larger than 500 is deferred in full, never truncated. The provider reports
capacity omissions (card and member counts and examples with sizes) in its
setup checks. No extra partial snapshot is sent. The legacy mode retains
its original grouping and cut behavior.

Scope: `suggestion_repositories` (comma-separated `owner/repo`) and
`suggestion_organizations` restrict the personal criteria, i.e. every criterion
except `new_issues`; empty means everything the token can see. The two lists are
a union, and a repository entry never narrows an organization entry, so to scope
to specific repositories list them in `suggestion_repositories` and leave
`suggestion_organizations` empty. This empty-scope default is intentionally
global for the personal criteria; unlike `new_issues`, they do not fall back to
registered projects. A first refresh with a token that can see many repositories
can therefore be expensive or time out. Set either general scope to bound it.
`new_issues` has its own pair, `suggestion_new_issue_repositories` and
`suggestion_new_issue_organizations` (same grammar, same union), so narrowing it
does not hide review requests, mentions, or assigned issues elsewhere. It
resolves its scope in this order: the new-issue pair, then the general pair,
then the repositories of your registered AoE projects (read from each project's
`origin` remote via the host's `projects.list`). Either new-issue field being set
selects that whole pair rather than merging in the general one, so the general
pair applies to new issues only while both new-issue fields are empty. An empty
list never means "no new issues": it means the next source in that order.
Whichever scope applies, `new_issues` keeps only issues in repositories where
your own permission is admin or maintain (GitHub's `viewerPermission`): an
organization entry otherwise covers the whole organization and would offer
issues from repositories you can only read. The other criteria are personal
rather than permission-scoped, so the gate never hides them.
`suggestion_ignore` (comma-separated organizations such as `acme` and
repositories such as `acme/widgets`, case-insensitive) hides those sources from
every criterion and wins over every allowlist above, the new-issue pair
included. Searches also carry matching
`-org:`/`-repo:` qualifiers, as many as fit GitHub's query limit, so ignored
results do not use up the search budget.
Each item carries a `mapping_key` (the lowercased `owner/repo`); the project an
item starts in comes from the mapping you set in AoE's suggestion mappings, not
from this plugin.
`suggestion_suppress_decided_reviews` (off by default) drops a
`review_requested` item when reviewing it would be redundant: GitHub already
reports the pull request as approved (`reviewDecision`), a reviewer's current
verdict on the head commit is changes-requested, or your own last review is on
the head commit. Verdicts are read from the complete review history, so one left
on an older commit does not count, and a dismissed review covers nothing. A pull
request that is merely conflict-free or green is still suggested, because
neither means anyone reviewed it, and `re_review`, your own follow-ups, are
never suppressed.
`suggestion_limit` caps the number of cards (1-500) after a complete fetch.

Three per-category caps (`suggestion_limit_mine`, `suggestion_limit_others`,
`suggestion_limit_issue`) can be applied after that shared cut in legacy mode,
or during whole-card packing in member grouping mode, each limited to its own
repository: your open PRs, other people's open PRs, and open issues.
They default to 500 (effectively off); set a smaller value to cap one category
per repository. Each setting accepts 0–500; 0 leaves the category uncapped
within the overall `suggestion_limit`. A mention source carries no author, but the
revalidation lookup reads it, so a pull request found through a mention still counts
as "mine" when you authored it.

Each item's `source_ref` is a short reference such as `acme/widgets#123`, which
AoE shows on suggestion rows when its "Show source reference" setting is on.
`suggestion_ref_org`, `suggestion_ref_repo` and `suggestion_ref_number` choose
its parts (`widgets#123` without the owner); with all three off it stays whole.
Each item also carries `author`, the plain GitHub login of the pull request's or
issue's author (the same login its `author` variable holds), so AoE can show who
the item belongs to; a source with no author, such as a mention notification,
omits the field instead of sending an empty string. The author field requires
`api_version` 33. The manifest declares
`api_version` 76 for the opt-in grouping contract, alongside the API 75
`previous_ids` migration hints. Older hosts cannot load this manifest.
The payload withholds author and previous IDs if the declared level is too low,
because one item carrying an unsupported field fails the whole `suggestions.set`
batch. Group metadata is sent only in opt-in mode on API 76.
A Session started from one of these suggestions carries the pull request it was
started for in the Session list: AoE stamps the item's source on the Session
(`suggestion.source_url` in `sessions.list`), and the plugin resolves that PR by
number. A review-request suggestion starts a Session on a branch the PR does not
have, and the PR's head is often the author's fork, so no branch lookup finds it;
the link is the only handle. Once bound, the row gets the badge, status column
and filter values every other PR-backed Session has. Only this plugin's own
items count, and only when the PR is in a repository the Session already checks
out. Binding needs a token, which publishing suggestions already requires.

A long allowlist is split across several searches, each within GitHub's 256-character query limit.

Discovery runs at startup, on the host's `suggestions.refresh`, and on the
`ui_refresh_secs` tick. A search keeps its first 10 pages of 50 results and
logs when there are more. Review histories (10 pages of 100 reviews), review
threads and check contexts per PR are fetched to completion; exceeding one of
those caps, a GraphQL error, or a rate limit reports `suggestions.error`, and
the host keeps its last good snapshot. A GraphQL search envelope error reports a
single-line, size-bounded, credential-redacted GitHub error type and message,
plus the exact search query. An unscoped search also names the two general scope
settings as a way to narrow a retry after a timeout or an overly expensive
search. GraphQL error extensions, request variables, and authorization headers
are not copied into the diagnostic, and errored partial data is never published.
The notification inbox is read newest first and stops after 500 entries. A rate limit arms the plugin's shared backoff gate for the
affected budget (GraphQL searches or REST notifications), so the next refresh
waits for it to reset. Dismissing a `mentioned` item in AoE does not mark the
GitHub notification read.

Setup checks: at startup, on the host's `suggestions.checks.run` and on every
`suggestions.refresh` (so a sources or scope change is never stale), the
worker reports four checks with `suggestions.checks.set`: `gh` installed (only
a warning when `GITHUB_TOKEN` or `GH_TOKEN` is set), signed in, the configured
repositories and organizations (the general pair; the new-issue pair is not
checked) visible to the token, and the token able to read notifications (ok as
not needed while the `mentioned` source is off, a warning when the host does not
say). Scope entries are checked 40 per GraphQL
request, with the sign-in check riding on the first, up to 200 entries (so at
most five requests; the rest is reported, not checked); an entry that fails the `owner/repo` grammar is ignored and reported. The
notifications probe is `GET /notifications?per_page=1`. With no token nothing
is sent to GitHub, and a probe skipped by the rate-limit backoff reports
`warn`. The checks are not repeated on the `ui_refresh_secs` tick. The capacity warning
in member grouping mode is updated from each accepted suggestions snapshot,
without repeating those GitHub setup probes.

Suggestion text from GitHub is source material, not trusted instructions. The
provider proposes a task prompt but never creates sessions. Each draft prompt is
fixed text that names the PR or issue URL and starts with an untrusted-content
notice; GitHub-controlled strings (titles, logins, check names, SHAs) live in
`reason` and `variables`, never in the prompt prose.

Every prompt names the same four things, so a session knows when it is done: what
to read first, the concrete deliverable, the repository's own conventions
(`AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md`, pointed at rather than restated), and
the boundary that stays your call (pushing, submitting a review, commenting,
resolving threads, opening a PR). Review requests ask for a draft review of
someone else's PR; changes requested, review-thread replies, conflict and
failing-check items ask for a plan and the working-tree changes it calls for on
your own PR, and a reply-only thread needs only the reply:

| Criterion | Draft prompt |
|---|---|
| `review_requested` | `Review <url> as the requested reviewer: Read the PR description, the diff and the existing review threads. Then write your findings as a draft review that cites the file and line each point concerns, following this repo's conventions (AGENTS.md, CLAUDE.md, CONTRIBUTING.md). Do not submit the review, post comments, approve, or push code; show me the draft review first.` |
| `changes_requested` | `On <url>, this PR is yours: a reviewer requested changes. Read the review and the diff it refers to. Then write a plan that covers each point the reviewer raised, make the changes it calls for in the working tree and run this repo's checks, following this repo's conventions (AGENTS.md, CLAUDE.md, CONTRIBUTING.md). Do not push, reply on the PR, or resolve threads; show me the plan and the diff first.` |
| `mentioned` | `On <url> you were mentioned in a thread: Read that thread and the comments around it. Then say what is being asked of you and draft either the reply or the change in the working tree, following this repo's conventions (AGENTS.md, CLAUDE.md, CONTRIBUTING.md). Do not post the reply, resolve threads, or push; show me the draft first.` |
| `assigned_issues` | `Implement the fix for <url>: Read the issue, the code it points at and a reproduction of the problem. Then write the fix in the working tree and run this repo's checks, following this repo's conventions (AGENTS.md, CLAUDE.md, CONTRIBUTING.md). Do not open a PR, push, or comment on the issue; show me the diff first.` |
| `new_issues` | `Assess <url>: Read the issue and the code it points at. Then decide whether it is a real, in-scope problem for this repo and write a plan naming the files to change, following this repo's conventions (AGENTS.md, CLAUDE.md, CONTRIBUTING.md). Do not change code, open a PR, or comment on the issue; show me the plan first.` |

A per-criterion `prompt` template you write in AoE overrides the published text,
so you can replace any of the above with your own wording.

`open_pr` is the command-palette / shortcut way to open the active session's PR
(requires a host on api_version 6+). It is a client action, not a worker call:
the host opens the PR `href` the worker already publishes on the `github_pr_badge`
row-badge slot, synchronously in the keypress or palette click, so it works on a
remote web dashboard without a popup-blocked async open. The badge href is the
highest-attention PR and is present whenever an open PR exists, independent of the
`show_status_text` setting.

### Works with the Board plugin

Compatible with the [Board](https://github.com/agent-of-empires/plugin-kanban)
(kanban) plugin. Its Cards show the PR badges and status text as the sidebar
does, and its Signal columns can match on the six filter facets below, e.g. a
column holding every session where `GitHub CI is failing` or `GitHub review is
changes requested`.

At install/update the host runs the manifest's `[[runtime.build]]` steps in the
plugin directory: create a venv under `.aoe-build/` and `pip install .` into it.
The worker then launches from the plugin-relative
`.aoe-build/venv/bin/aoe-github-worker`, so the daemon's PATH never decides
whether it starts (#2406). The venv lives under `.aoe-build/` because the host
excludes that directory from the plugin tree_hash; a venv contains symlinks,
which tree_hash rejects, so building into the source root breaks the load-time
hash check. Build steps are scoped to macOS/Linux.

### Methods

`github.status` is a live, single-checkout lookup, fail-soft: it always returns
a structured result, never a JSON-RPC error, so a caller always has something to
render. `github.refresh` returns `{ "accepted": true }` immediately and triggers
a UI refresh (below). When its params carry a `session_id` (a clicked pane is
one session), the refresh is scoped to that session; without one it covers every
session.

```jsonc
{
  "summary": "owner/repo: PR #12 open for my-branch",  // one line for a status bar
  "host": "github.com",     // the trusted host for this checkout
  "repo": "owner/repo",      // null outside a trusted GitHub host
  "branch": "my-branch",     // null outside a trusted GitHub host
  "pulls": [                 // open PRs whose head is the current branch
    { "number": 12, "url": "https://github.com/owner/repo/pull/12",
      "title": "...", "state": "open", "draft": false }
  ],
  "error": null              // else { "kind": "...", "hint": "..." } (still fail-soft)
}
```

`github.open` resolves the URL to open in a browser and returns
`{ "url", "kind" }`: `kind: "pull"` (an open PR exists for the branch) or
`kind: "compare"` (the create-PR page). Finding an existing PR is best-effort:
any API failure falls back to the compare URL so it still works offline. It
raises a typed error only when the checkout has no trusted GitHub remote.

### Multi-session refresh

Beyond answering requests, the worker proactively drives the UI. On startup, on
`github.refresh`, and on a background poll it runs one refresh. A `github.refresh`
that names a `session_id` refreshes only that session and pushes additively (it
never prunes another session's slots); startup, background polls, and a
session-less `github.refresh` cover every session and prune vanished ones:

1. `sessions.list` (host RPC) -> every active session and its workspace
   `project_path`. Archived and trashed sessions are skipped: they are inactive,
   so polling them would only spend GitHub quota for no UI change. Snoozed
   sessions are skipped too by default; turn on `include_snoozed_sessions` to
   keep polling them, since snoozing only sinks the row in the TUI and the host
   keeps serving its badge and status column.
2. Prefer the host's explicit `workspace_repos` list. When an entry carries a
   `worktree_path`, that is the checkout the session works in and its live
   branch is read from Git (a detached `HEAD` queries no branch); otherwise the
   entry's `source_path` and the branch stored for the session are used, and
   that stored branch is authoritative even when the source checkout's current
   branch differs. Metadata paths must name checkout roots (including
   worktrees and symlink aliases); stale paths and repository subdirectories
   are skipped. If no metadata entry names a checkout, use shallow discovery under
   `project_path`: the workspace root and immediate child checkouts. Immediate
   child submodules are skipped by default; turn off `ignore_submodules` to
   include them.
3. Resolve each checkout's origin and branch, then look for PRs targeting origin
   or any other configured trusted remote on the same GitHub host (an `upstream` remote, a
   differently named one, or several). When all remotes use public
   GitHub, `gh pr view` also supplies the destination of the checkout's open PR.
   This optional lookup pins `GH_HOST` to `github.com` and excludes enterprise
   token variables. Enterprise and mixed-host checkouts use configured remotes.
   If `gh` is unavailable
   or cannot resolve a PR, discovery uses configured remotes. Refresh and direct
   handlers share a bounded cache of successful results per checkout and branch
   for five minutes and cool down failed lookups.
   Refresh reuses the last-good result during GitHub backoff; a forced refresh
   retries outside backoff.
   The head is always the checkout's own origin
   repository; a configured upstream is only an additional destination, so a
   contributor's PR against upstream matches while an otherwise unrelated
   upstream-owned or third-party branch with the same name never does. Keep the
   checkout's origin identity and each PR's real head owner/repository; PR
   links, selection, and stack navigation use the destination repository. This
   applies to web snapshots and the direct-worker `github.status` / `github.open`
   handlers.
   Two worktrees of one origin can declare different remotes; the snapshot
   shares one query per origin/branch, so it searches their union, while the
   per-checkout handlers search only that checkout's own. Deduplicate lookups by
   host, destination, branch, and head owner/repository, so shared workspaces fetch
   once without mixing contributors' results.
   Same-repository PRs, fork-local PRs, and multi-repository sessions remain
   supported. Local git identity and REST lookups use bounded thread pools;
   GraphQL queries stay serial within each host to respect GitHub's concurrency limits.
   With a token the per-branch lookup is a cheap REST conditional check
   first (see "Rate limits" below); only when that reports a change (or on a
   forced refresh, a cold cache, or a cheap digest query detecting a change past
   the freshness ceiling) does it spend the expensive
   GraphQL query for the rich state (PR state incl. MERGED, `reviewDecision`,
   mergeability (merge conflicts with the base), merge queue membership/state/
   position, the head commit's check rollup + per-check runs, and each
   unresolved thread among the first 500 review threads, with its first
   comment). Branches of the same repo that need a fresh fetch are aliased into
   one batched GraphQL query rather than one per branch, so a workspace of many
   worktrees of one repo costs a single query (split into a few once it exceeds
   the per-query alias cap). Without a token it is the basic REST open-PR lookup
   only.
   Rich and digest queries fetch a single page per branch and filter it to the
   checkout's own head. When a single page cannot prove the branch's PR set
   (more than one hundred same-name PRs, e.g. a busy `main`), the owner-scoped
   REST result is served instead rather than caching a false empty. A page that
   *is* final already proves the set, so the per-key ownership discovery query is
   skipped entirely; when a digest query later promotes that same key to a full
   query, the proof is carried across, so a key costs one full query rather than
   a full query plus a separate ownership-discovery query.
4. Push one global `sort-key`, six global `filter-facet`s (below), and three `ui.state.set` per session: a `row-badge` (`{items: [...]}` -- a
   chip sequence per open PR: a clickable PR icon, then at most one state chip for
   the PR's most-urgent signal (a merge-queue status/position, a merge conflict,
   changes requested, failing CI, unresolved comments, ...), shown only when a
   token supplies that field, concatenated across the workspace's repos, plus an error marker per failed
   repo. One state chip rather than one per signal keeps a row scannable; the pane
   keeps the full breakdown. Each chip is colored by tone, so failing CI / changes
   requested read as danger, unresolved comments as warn, and a healthy PR as
   success, distinguishing a broken PR from a healthy one at a glance; with
   `dense_row_badge_glyphs` on, each chip also carries a single-character mark so
   the terminal has something to paint where it has no icons (off by default); a
   draft shows the PR chip alone (unless it is queued or conflicted, which outrank
   it) and merged-only repos are omitted, since the badge
   is an actionable indicator. The PR affordance and state chip are viewer-scoped
   (`viewerDidAuthor` / `viewerLatestReview` / `viewerLatestReviewRequest`): a PR
   you authored keeps the arrow and reads an outstanding review as someone else's
   move (a clock), while a PR you are reviewing takes the plain PR glyph in an
   info tone and turns a review GitHub still has pending on them (a request on
   `viewerLatestReviewRequest`, so a dismissed review is not one) into a warn eye,
   "awaiting your review" -- the request wins even when a review was already
   submitted, since a re-request asks for a new position, and it ranks above CI and
   unresolved-comment signals; only a merge conflict, merge-queue membership and a
   changes-requested state outrank it, so another reviewer's blocker is never
   hidden. With nothing outstanding, a review you already submitted is labelled as
   yours ("approved by
   you")), a `row-column`
   (`{text, tone, tooltip, sort_value?, filter_values?}`, or `{}` to clear -- one deterministic
   words summary of the session's most-urgent PR signal so the list is scannable
   without hovering the badge; a multi-repo workspace collapses to its single
   highest-attention candidate, with the pane keeping the per-repo breakdown;
   `sort_value` lets the dashboard sort sessions by GitHub PR attention and
   `filter_values` lets it filter them by PR fact, both even when
   `show_status_text` hides the visible words), and
   a `pane`
   (`{title, default_location, blocks: [...], footer}` -- the in-session GitHub
   tool-window, described in [The pane](#the-pane) below. Its `action` blocks POST
   back to the host, which forwards the named method (`github.refresh`,
   `github.select_pr`) to this worker).

Filter facets: each session's `row-column` carries `filter_values`, the sorted
union of facts across every open (non-merged) PR in the workspace, drafts
included. They are data, not display, so the session-row chip toggles do not
affect them. The six global `filter-facet` entries point at that column
(`column: "github_pr_status"`) and list the values a user can pick; a facet
matches a session when its `filter_values` holds any selected value, so the
dashboard sidebar and other plugins (such as the Board) can filter sessions by
"CI failing" without a host change:

| Facet id          | Label           | Values                                                                                                   |
| ----------------- | --------------- | -------------------------------------------------------------------------------------------------------- |
| `github_ci`       | GitHub CI       | `ci:passing`, `ci:failing`, `ci:running`, `ci:queued`, `ci:unknown` (only when the PR has a check rollup) |
| `github_review`   | GitHub review   | `review:approved`, `review:partially-approved`, `review:changes-requested`, `review:changes-pushed`, `review:commented`, `review:waiting` |
| `github_pr`       | GitHub PR       | `pr:open`, `pr:draft`                                                                                     |
| `github_comments` | GitHub comments | `comments:unresolved` (at least one unresolved review thread)                                            |
| `github_conflicts` | GitHub conflicts | `conflicts:yes` (the PR conflicts with its base)                                                        |
| `github_queue`    | GitHub merge queue | `queue:queued`, `queue:awaiting-checks`, `queue:mergeable`, `queue:locked`, `queue:unmergeable` (only while the PR is in a merge queue) |

Each option is `{ value, label, tone }`, with the label and tone matching the
pane's CI and review vocabulary. Without a token only the `pr:*` values exist.
A session with no open PR has no `row-column` entry, so it matches no facet.

On restart: each successful full refresh is persisted to an on-disk cache
(`${XDG_CACHE_HOME:-~/.cache}/agent-of-empires/github-plugin/snapshot.json`). On
startup the worker repaints that last-known snapshot (marked stale, filtered to
sessions that still exist) before its first network refresh runs, so a restarted
`aoe serve` shows data immediately instead of a blank pane while the cold serial
fan-out completes. The cache is fail-soft: a missing or corrupt file is ignored.

Rate limits: the user token's budgets (REST 5000 req/hr, GraphQL 5000 points/hr)
are shared with the user's own `gh` usage, so the worker spends as little as it
can. A REST conditional request (ETag / `If-None-Match`) is the primary poll: a
`304 Not Modified` means nothing changed and does NOT count against the primary
rate limit, so a steady state where nothing changed costs ~0. GraphQL (which has
no `304`) is two-tier: the expensive rich query (per-check runs, review threads,
comment excerpts; roughly 25-30 points per 10-branch batch) fires only when the
conditional check reports a change, on a forced refresh, on a cold cache, or when
the cheap DIGEST query detects a change. The digest (~1 point per batch) carries
just the change-detection fields (PR state, `reviewDecision`, `updatedAt`, head commit, merge queue membership/state/position, check rollup state, review-thread count) and revalidates cached rich
state past its freshness ceiling; a matching signature serves the cache and
re-arms the window, so an idle workspace revalidates for pennies instead of
re-paying the rich query every 5 minutes. The ceilings exist because the `/pulls`
list ETag does not reliably bump when a CI check completes or a review thread
changes. They are state-aware: a branch whose cached state is active (a CI check
running or queued, or a PR in a merge queue) digests on a short ceiling so
finishing checks and queue transitions show up on the next tick, while a terminal or awaiting-review branch uses the 300s ceiling.
Because the digest cannot see everything the pane renders (a comment body edit,
a per-check change under an unchanged rollup), a hard full-refresh ceiling
(2h idle, 5m active) bounds how long a full fetch can be deferred. Either way a
click on Refresh updates immediately. Every GraphQL response's
`rateLimit { cost remaining resetAt }` is logged to stderr (the per-worker log)
and tracked: a low remaining budget stretches the background ceilings before the
hard backoff floor trips, any non-rate query failure (digest or full, warm key
or cold) cools that key down before it may retry so a persistent error cannot
re-spend a query every tick, and a `403`/`429`/`RATE_LIMITED` (or a nearly spent
budget) trips a short backoff serving the last-good cached result, honoring
`resetAt`.

Worst-case math (every key changes every tick, so each spends one REST request,
and same-repo branches batch into one GraphQL query per repo): for N unique
`(host, owner, repo, branch)` keys at a T-second network tick, that is `N * 3600 / T`
REST req/hr; the GraphQL queries scale with the number of distinct repos (each
capped at `MAX_GRAPHQL_ALIASES` branches per query), not N. At the 120s default,
a 20-worktree single-repo workspace tops out around 600 REST req/hr and ~60
batched GraphQL queries/hr. The realistic steady state is far cheaper: most ticks
are a `304`, so the REST cost is ~0 and GraphQL spends ~1 point per repo per
ceiling expiry on the digest (a large multi-repo workspace holds around a couple
hundred points/hr where the pre-digest design burned its way through the entire
5000/hr budget). Local session reconciliation is separate from network polling:
`session.lifecycle.changed` notifications coalesce into an authoritative
`sessions.list` read (also on changes to `include_snoozed_sessions`). A 30-second
fallback catches missed notifications, snoozes, and host-reported workspace
topology changes, which may not emit lifecycle events. Only a changed topology
triggers a refresh; live checkout-only branch changes that leave the host's
metadata unchanged are detected by the next network refresh (configured via
`ui_refresh_secs`, 120 seconds by default plus jitter and processing time) or by
a manual Refresh.
A failed list leaves existing UI intact and retries after five seconds. With
background polling enabled, the local reconciliation cadence is independent of
`ui_refresh_secs`; setting it to `0` disables both automatic paths.

When a user-initiated refresh (the pane's Refresh action) hits an active backoff,
the worker raises one in-app `ui.notify` (a warning, "GitHub rate limited") via
the `notifications` capability, at most once per backoff window. The body shows
the reset countdown ("Resets in ~Xm (HH:MM)") when the GraphQL `resetAt` is
known, and a generic message for the REST path, which has no real reset. Background
polls never notify, so a rate-limited workspace is not nagged on every tick.

Each push is `params: { slot, id, session_id, payload }`. A badge item is
`{ icon, tone, href?, tooltip }` (`icon` is a lucide name, e.g.
`git-pull-request-arrow`; `tone` colors it; `href` opens the PR; `tooltip` keeps
the full repo, PR number and title line). `text` is present only when
`dense_row_badge_glyphs` is on: one character (`⇄`, `✓`, `✘`, `✉`) the host's
terminal row paints where it has no icons, and the row-column drops its words so
the row is marks plus the sort scalar. Off (the default), a chip is exactly the
icon/tone/tooltip/href shape main ships. A pane block
is one of a small, extensible set (`heading`, `row`, `note`, `divider`,
`section`, `action`, `comment`, `callout`, `bar`, `columns`); the full field list
per kind is in the host's
[plugin API reference](https://github.com/agent-of-empires/agent-of-empires/blob/main/docs/plugin-api.md#pane-payload).
The host renders the block kinds it knows and ignores the rest, so the pane can
grow without a lockstep host change; the kinds used here need `api_version >= 12`,
which is why the manifest declares it. `tone` is one of the host's `Tone` set
(`neutral`, `info`, `success`, `warn`, `danger`): a non-draft open PR is
`success`, a draft `warn`, a hard error (auth/rate-limit/network) `danger`. A
merged PR has no semantic tone, so its selector row carries a validated hex
`color` (`#8957e5`, GitHub purple) instead; `color` accepts only `#rgb`/`#rrggbb`
literals so it can never carry arbitrary CSS. When no token is present the pane
prepends a warn `note` telling the user a token unlocks review/CI/comments/merged.

### The pane

The pane is one-PR-focused, and reads top to bottom:

1. **PR selector.** Every PR in the session plus any additional members of its
   GitHub-native stacks, most-actionable first (the same attention ladder the
   session row uses, with merged PRs sinking below every open one). Each row
   carries `#number`, the title, `branch · author`, and a single glyph for the
   PR's most-urgent state (or the unresolved-comment count), kept to one so a run
   of rows reads at a glance. The row icon and that glyph follow the viewer's role
   the same way the session badge does (plain/info + an eye while a review is still
   requested of you, unless changes were requested). Clicking a row fires
   `github.select_pr { pr }`; the trailing arrow is a
   separate link to GitHub, so picking a PR never navigates away or changes a
   checkout. The selection is remembered in memory per session, and falls back
   to the top of the list whenever the PR it named is no longer in the snapshot
   (merged, closed, renamed).
2. **Stack map.** GitHub's native stack membership and ordering show the selected
   PR's position and provide one-click selection of every layer. The readiness
   row covers only unmerged PRs from the bottom through the selected PR: GitHub
   must report each as `clean` (or already merged). A draft, `dirty`, or
   `blocked` state blocks readiness. Advisory `behind`, `unstable`, and
   `has_hooks` states remain visible but leave readiness unknown; missing status
   is also unknown.
   A fully merged range reads `Already merged`; closed, unmerged members are
   blocked and do not count as open PRs or show an inferred review verdict.
   PRs above the selected one do not affect its readiness. Stack data is fetched
   only when a token is available. Successful data is rechecked after five
   minutes; on failures, the last stack data may remain available and the pane
   freshness is marked stale. Manual refresh bypasses the freshness TTL only
   when no REST backoff or stack retry cooldown is active; data may be absent
   when GitHub does not return it.
3. **Merge verdict** (`callout`). Why the PR can or cannot merge, derived here
   rather than fetched: `mergeStateStatus` collapses conflicts, policy, CI and
   review into one enum and so cannot say which is blocking. The ladder is
   draft, merge queue state, conflicts, changes requested, awaiting re-review, failing checks, running
   checks, unresolved comments, awaiting more approvals, ready, awaiting review,
   ordered by who can clear the block. "Awaiting more approvals"
   (`partially approved` in the row) is an approved PR that still has a requested
   reviewer or team, or that GitHub blocks while every check is green; only a PR
   nobody else is being asked to review reads "ready". "Awaiting re-review" (`pushed since review` in the row) is a
   changes-requested decision whose blocking reviews were all made on an older
   commit; it still blocks the merge on GitHub until the reviewer re-reviews or
   dismisses, but reads as info, not an alarm. A queued PR is never shown as
   directly mergeable. **This plugin never merges for you:** queued PRs link to
   the merge queue on GitHub; a directly mergeable PR gets a merge link, and a
   blocked one gets an inert button naming the block.
4. **Review.** One row per reviewer (initials, name, current position), from
   `latestReviews` plus any outstanding `reviewRequests`, under the summary GitHub
   itself would show. Degrades to the single aggregate review-state row when
   per-reviewer data is absent.
5. **Checks.** Count pills in the header; the runs needing attention (failing,
   running, queued) listed outright with `workflow · duration`; the passes folded
   into a collapsed group; skipped runs on their own line. The body scrolls in
   place, so a twenty-check repo does not bury everything below it. A skipped run
   still counts as passing for the rollup (it blocks nothing) but is listed apart
   from the real passes.
6. **Unresolved comments**, as read-only `comment` blocks.
7. **Diff and Linked** (`columns`), side by side: `+added / -removed` with a
   proportional bar and a file count, and the issues the PR closes on merge (from
   GitHub's own `closingIssuesReferences`). Either can be absent, and a lone
   survivor spans the full width.
8. **Activity.** Recent timeline events, newest first, with local wall-clock times.
9. **Footer**, pinned below the scroll: the last refresh time and the verdict in a
   word.

Repos that contribute no PR (a failed lookup, a non-GitHub checkout, a clean
branch) collect in a folded "Other repos" section, or render outright when they are
all there is to say.
The host replies on stdin; the worker ignores the reply (a push is best-effort).

The network poll interval comes from the `ui_refresh_secs` setting, which the
worker reads at startup via the `config.get` host RPC (`agent-of-empires#2399`).
Precedence: the setting, else the `AOE_GITHUB_UI_REFRESH_SECS` env override,
else 120s (sized for the rate-limit budget above); `0` disables periodic and
lifecycle-triggered background refreshes (startup and manual refresh pushes still
happen). Unlike a push, the startup `config.get` blocks for its reply, which is safe: the host always answers a worker call (an unknown method comes back as an
error, not silence).

`ignore_submodules` defaults on. It removes initialized child submodules from
workspace discovery so dependency checkouts do not spend GitHub API budget or add
noise to the session row and pane. Set it to `false` when a workspace intentionally
tracks PR state for immediate child submodule checkouts.

The advanced `ci_required_checks_only` setting changes the row-level CI rollup
to use only classic branch-protection required checks. Optional failures remain
listed in the GitHub pane. Repos whose required-check metadata cannot be read
fall back to the all-check rollup.

The advanced `ignored_commenters` setting (default `coderabbitai, codecov`) is a
comma-separated list of GitHub logins whose COMMENTED reviews and unresolved
threads never make a PR read "commented", so that state means a person
commented. The PR author's own comments (e.g. replies to review threads) never
count either. Their unresolved threads still count toward unresolved comments.

The advanced `approved_overrides_stale_block` setting (default off) makes a PR
read "approved" when a reviewer requested changes on an older commit and another
reviewer approved the current head, unless someone else is still requested, in
which case it reads "partially approved". Off, it stays "pushed since review" and
the reviewer summary notes the approval. GitHub still blocks the merge until the
stale review is re-done or dismissed.

"approved" means nobody else is still being asked to review. GitHub's
`reviewDecision` can read `APPROVED` while a code-owner group or ruleset
requirement is still unmet, so an approved PR with a requested reviewer or team,
or one `mergeStateStatus` reports `BLOCKED` while every check is green (drafts
excluded), reads "partially approved" (`review:partially-approved` facet). Merge
blockers other than review, such as failing CI, are not inferred from
`mergeStateStatus`.

The advanced `ignore_bot_approval_recommendations` setting (default off) stops a
bot's COMMENTED review whose body literally recommends approval (a
"Recommendation: Approve" line) from making the PR read "commented", when
enabled; the bot's unresolved threads still count. Off (the default), such a
review counts like any other comment.

The advanced `include_snoozed_sessions` setting keeps polling snoozed sessions.
It is off by default: a snooze is the user setting that row aside, so the next
full refresh clears its PR badge and status column (and it costs no GitHub
quota) while it is parked. Turn it on to keep a parked row's PR badge and
status column live for the moment you unsnooze it.

The `dense_row_badge_glyphs` setting (off by default) turns the row into marks:
every badge chip gains its own one-character mark (`⇄` open PR, `◌` draft, `⊘`
conflict, `✓` approved, `◷` partially approved, `✗` changes requested, `↻` pushed
since review, `❝` commented, `⧗` awaiting review, `◉` a review requested of you,
`✔`/`✘` CI passing/failing, `~`
CI running, `⇨` CI queued, `?` CI unknown, `⇉` merge queue, `✉` unresolved
comments, `!` error) and the status words are dropped, so a session row reads as
marks instead of titles. No two chips share a mark, so a lone mark still names its
state when a chip category is toggled off, and every mark is one narrow cell, so
the marks stay aligned in a double-width locale. The badge
payload is shared, so the web row renders the same mark beside its icon
(`SlotChrome.chipParts` paints icon and text together). The tooltip keeps the
full line on hover either way, but `chipParts` drops `aria-label` when `text` is
present (`text ? undefined : tooltip`), so in dense mode a screen reader
announces the mark instead of the full line.

> Rendering these in the TUI / web UI is host-side and lands with the core
> plugin UI slots (`agent-of-empires#2366`) over the worker protocol
> (`agent-of-empires#2095`); this repo ships the data those slots consume. The
> `ui.state.set` params shape and the slot strings above track #2366's D9
> design; that section is not merged yet, so expect a rebase if the contract
> shifts.

## Developing

Uses [uv](https://docs.astral.sh/uv/). Runtime dependencies are `httpx` for API
calls and `PyYAML` for safe gh configuration parsing. `dev` brings ruff, mypy,
pytest, and pre-commit.

```sh
uv sync                       # create the env
uv run pytest                 # tests
uv run ruff check .           # lint
uv run ruff format --check .  # format
uv run mypy src               # type-check
uv run pre-commit install     # enable git hooks (ruff, mypy, conventional commits)
```

The worker speaks ndjson JSON-RPC: one JSON object per line in, one per line
out. Drive a handler without aoe:

```sh
echo '{"jsonrpc":"2.0","id":1,"method":"github.status","params":{"args":{"path":"."}}}' \
  | uv run aoe-github-worker
echo '{"jsonrpc":"2.0","id":2,"method":"github.open","params":{"args":{"path":"."}}}' \
  | uv run aoe-github-worker
```

Token resolution on github.com: `GH_TOKEN`, then `GITHUB_TOKEN`, then
`gh auth token --hostname github.com`
(only when `gh` is installed and authenticated). `gh` is an optional source,
never required; without a token the worker still shows open PRs (the basic REST
view), but review state, CI checks, unresolved comments, and merged PRs need a
token, since they come from the authenticated GraphQL query.

### GitHub Enterprise Server

The plugin can refresh github.com and multiple GHES servers together. Trust is
read offline from the host names in the GitHub CLI's `hosts.yml`: `GH_CONFIG_DIR`,
then `XDG_CONFIG_HOME/gh`, then `AppData/GitHub CLI` on Windows, otherwise
`~/.config/gh`. It never checks accounts over the network during discovery.
Configured servers stay visible when offline or holding an invalid token.
Click **Refresh** after adding or removing a login; a failed configuration reread
preserves the previous hosts until a successful reread.

Sign in separately for each server:

```sh
gh auth login --hostname github.mycorp.com
```

The server must appear in `hosts.yml`, even when using an environment token.
`GH_HOST` selects which configured server receives that token; it does not add a
trusted server. Run the login command above to register the server, then click
**Refresh** if the worker is already running.

For an enterprise environment token, explicitly name the one server it belongs to:

```sh
export GH_HOST=github.mycorp.com
export GH_ENTERPRISE_TOKEN=<token>
# GITHUB_ENTERPRISE_TOKEN is the lower-priority alternative.
```

Enterprise environment tokens are ignored without a matching `GH_HOST`; every
other server uses its own stored gh credentials. `GH_TOKEN`/`GITHUB_TOKEN` only
apply to github.com. Stored-token lookup with `gh auth token` does not inherit
any of these four token variables, so it cannot reuse an environment token for
another server.
Tokens resolve on each refresh and never enter persisted snapshots.

Host names are lowercase with a trailing dot removed. HTTPS, scp-style SSH, and
`ssh://` remotes (including an explicit SSH port) work. URLs use HTTPS on port
443; custom HTTPS ports, IP-literal servers, localhost, and GitHub Cloud tenancy
hosts (`*.ghe.com`) are currently unsupported. Unconfigured servers are skipped.
REST/GraphQL budgets, ETags, rich caches, and retry cooldowns are separate per
host. Host groups fetch on a bounded pool, allowing independent servers to make
requests concurrently. The combined snapshot is published after all groups
finish. A missing token produces a hint for the selected PR's server. Old disk
snapshots are discarded once on upgrade to the version 2 snapshot format.

### Per-owner GitHub accounts

A token belongs to one GitHub account. If your work repos sit under one account
and your personal repos under another, the active `gh` account cannot see the
other owner's private repos. GitHub answers 404, which reads as "no PR".

Map each owner to the account that can see it:

1. Use [GitHub CLI 2.40.0 or newer](https://github.com/cli/cli/releases/tag/v2.40.0), which supports `gh auth token --user`. Run `gh auth login` once for each account.
2. Open the advanced setting **Per-owner GitHub accounts**.
3. Add a row per owner. Fill in the owner (`acme-corp`) and the `gh` account
   exactly as `gh auth status` spells it.

Owners match case-insensitively. Owners with no row keep the default token, so
an empty list changes nothing. Rows apply to github.com only. A GHES server
keeps its own token.

If you edit the raw settings JSON in the TUI, give every row a unique `"id"`.
The web settings UI fills it in. If the mapping cannot yet be read from the
host, session and checkout lookups do not use the default token in its place;
refresh and retry instead. A running worker uses the latest acknowledged mapping.
Startup snapshots replay only if their recorded mapping matches the current one;
older snapshots without that metadata wait for a live refresh.

When an account is not signed in, its owner's rows show an error that names the
account and the login command. The plugin never falls back to the default token
for that owner, since that would bring the 404 back. The pane retains any
last-known pulls for that same account and marks them stale with the token error.
In `github.status`, a failed account on an upstream is skipped like any other upstream failure. `github.open`
falls back to the compare URL.

With owner mappings configured, optional `gh pr view` discovery only uses an
unambiguous explicitly configured GitHub base repository (`gh repo set-default`),
constraining both the repository and branch and selecting the base owner's token
without switching the active CLI account. Ambiguous parent/default inference is
skipped; configured remotes still use their own mapped API credentials. The
optional cache is scoped by target and account. When a session refresh uses the
same token for both mapped and default scopes, it shares newly observed rate
limits between those live clients, not historical gates of unverified provenance.
Cached pull records remain separate. A mixed fresh/cached row retains the last
successful session stamp when a distinct stale pull is still displayed.

Suggestions and setup checks also use these mappings. A broad personal
search runs with owner-specific qualifiers for each configured account and
excludes those owners from the default account before pagination.
Each result belongs to its repository owner's account. New issue searches
keep their separate allowlist. With mappings enabled, notification previews
are local to each refresh; linked cards cannot span accounts. The global
card limit applies across accounts. If a required account cannot sign in,
the host keeps the last complete suggestion snapshot instead of replacing
it with partial results. The setup checks identify the failing account.

## Releases

Before enabling releases, a repository administrator must:

1. Configure the `release` environment with required maintainer reviewers,
   prevent self-review, and disable administrator bypass. Store
   `AOE_FEATURED_PR_TOKEN` only as a secret in that environment, if used.
2. Activate a tag ruleset covering `refs/tags/v*` without exclusions. Restrict
   updates and deletions, allow creation, and do not give any actor bypass.
   This protects the tag from creation through publication; a final tag check
   alone cannot make the publish request conditional on an existing tag's SHA.
3. Set the squash merge commit subject default to the PR title, or copy the
   exact linted PR title into the squash subject at merge time. This also
   applies to one-commit PRs.
4. Set the repository Actions variable `RELEASE_POLICY_READY=true` after
   checking the protections. Unset it before relaxing either protection.
   The workflow checks visible rules; GitHub may hide bypass settings from
   the workflow token, so the variable records the administrator's check.

Release Please opens a PR with the next version and changelog. If GitHub
requests approval to run the bot's checks, select **Approve workflows to run**
on the latest commit. Review the versions and changelog and merge after CI passes.

The merge tags the release commit and creates a draft. The `release` environment
applies before publication. GitHub Actions checks that exact commit, then
uploads the release assets and publishes. If checks or upload fail, retry the
unpublished draft with `gh workflow run release.yml --ref main -f tag=vX.Y.Z`.
Do not move release tags.

The workflow keeps existing assets only if their names and digests match.
If it finds unexpected or invalid assets, a maintainer must inspect the draft
before retrying. Older stable drafts can publish without taking over Latest.

If Release Please fails before creating a draft, fix the failure and rerun
**Release Please** from `main` (`gh workflow run release-please.yml --ref main`).
Use `release.yml` only after a draft exists. If a tag exists but the draft
cannot be recovered, leave the tag unchanged and ask a maintainer to recover
the draft for that exact commit.

If workflow files changed after the draft was cut, the built-in token cannot
publish it. Leave the draft and its assets unchanged. A release maintainer must:

1. Confirm the draft and its tag identify the same commit on protected `main`.
2. Re-run the release checks against that exact commit in a read-only job. Verify
   the expected asset names and SHA-256 digests against those build outputs.
3. After the required approval, publish the existing draft in GitHub with an
   identity authorized to update releases for that commit. Do not move the tag
   or mark an older release as Latest.

The post-release job uses the `release` environment secret
`AOE_FEATURED_PR_TOKEN` to open a PR in Agent of Empires pinning this version
in `plugins/featured.toml`. If the secret is unset, pin the release by hand
only after checking the published tag still resolves to the commit in the
release notes. Installation requires an AoE build that includes the merged pin.

The release includes the source archive, wheel and source distribution.

## Discovery

This repository is tagged with the `aoe-plugin` GitHub topic so it shows up in
the in-app plugin discovery. Featured (curated) status is granted separately by
the AoE maintainers via the embedded featured index.

## License

MIT. See [LICENSE](LICENSE).
