# Changelog

All notable changes to the Agent of Empires GitHub plugin will be documented in this file.

The format follows [Conventional Commits](https://www.conventionalcommits.org/).

## [2.8.0](https://github.com/agent-of-empires/plugin-github/compare/v2.7.0...v2.8.0) (2027-01-02)


### Features

* **github:** offer a checkout-bound fix CI action ([#202](https://github.com/agent-of-empires/plugin-github/issues/202)) ([d197b1f](https://github.com/agent-of-empires/plugin-github/commit/d197b1f236c74092a67e1b2c944720aec2ddc3bc))
* **suggestion_limit:** add broader in‑flight categories ([#193](https://github.com/agent-of-empires/plugin-github/issues/193)) ([1be82ed](https://github.com/agent-of-empires/plugin-github/commit/1be82ed63ec955f556b53f23c2e6b9f1a126fd24))


### Bug Fixes

* **auth:** load owner account mapping before private lookups ([#204](https://github.com/agent-of-empires/plugin-github/issues/204)) ([093e551](https://github.com/agent-of-empires/plugin-github/commit/093e55162ed31fdda84c994da90c4228c0f88649))
* **github:** route suggestions and checks by owner account ([#220](https://github.com/agent-of-empires/plugin-github/issues/220)) ([9a31c1f](https://github.com/agent-of-empires/plugin-github/commit/9a31c1f7aecb0365dbf40caaa068cfe3dc397e59))
* **hooks:** allow Git merge and autosquash messages ([#210](https://github.com/agent-of-empires/plugin-github/issues/210)) ([3adca8e](https://github.com/agent-of-empires/plugin-github/commit/3adca8e1a93ce1add371feeabaa1f4cad6de3d23))
* **refresh:** stop re-reading a PR with over 500 review threads every 5 minutes ([#199](https://github.com/agent-of-empires/plugin-github/issues/199)) ([d34a5fe](https://github.com/agent-of-empires/plugin-github/commit/d34a5fe323859f8c9288e5ea7a427622529a746f))
* **suggestions:** keep groups within the size cap and ignore issue numbers in code ([#211](https://github.com/agent-of-empires/plugin-github/issues/211)) ([d72d96d](https://github.com/agent-of-empires/plugin-github/commit/d72d96d3133f23fe15c56299cfcdd93e624c598c))
* **suggestions:** reconcile previous suggestion IDs ([#200](https://github.com/agent-of-empires/plugin-github/issues/200)) ([2bddcec](https://github.com/agent-of-empires/plugin-github/commit/2bddcec7a37a6c326ac151cbca17842602df168a))


### Performance

* **suggestions:** defer timeline pagination until candidate cut ([#203](https://github.com/agent-of-empires/plugin-github/issues/203)) ([7a98008](https://github.com/agent-of-empires/plugin-github/commit/7a98008cdd7df41c024b58ed0700f63a9eab199a))
* **suggestions:** leave drafts out of the PR searches ([#222](https://github.com/agent-of-empires/plugin-github/issues/222)) ([f0ce292](https://github.com/agent-of-empires/plugin-github/commit/f0ce2922a47ba3b529b3476fa80c6b4b313c10da))
* **worker:** reconcile sessions from lifecycle notifications ([#201](https://github.com/agent-of-empires/plugin-github/issues/201)) ([01f3f21](https://github.com/agent-of-empires/plugin-github/commit/01f3f2112126ac9835e9fd188d518fd0f5a4a116))

## [2.7.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v2.7.0) - 2026-12-20



### Bug Fixes

- **suggestions:** Drop merged and closed items before publishing in [#164](https://github.com/agent-of-empires/plugin-github/pull/164) by [@athal7](https://github.com/athal7) ([`6ea9c44`](https://github.com/agent-of-empires/plugin-github/commit/6ea9c44145987ec9b6b938033ad7ff3c5f15a768))
- **refresh:** Keep rich PR chips during GraphQL cooldown when the open-PR set is unchanged in [#167](https://github.com/agent-of-empires/plugin-github/pull/167) by [@Seluj78](https://github.com/Seluj78) ([`ee51e16`](https://github.com/agent-of-empires/plugin-github/commit/ee51e16d7f938eea5c12559654b16f50396e1f76))
- **suggestions:** Suggest re-reviews after a dismissed review in [#168](https://github.com/agent-of-empires/plugin-github/pull/168) by [@athal7](https://github.com/athal7) ([`f5e2f31`](https://github.com/agent-of-empires/plugin-github/commit/f5e2f31a19a3b87de2d2823bf50dc00879982c7c))
- **refresh:** Resolve pr-<n> checkouts to their pull by number in [#169](https://github.com/agent-of-empires/plugin-github/pull/169) by [@athal7](https://github.com/athal7) ([`a337778`](https://github.com/agent-of-empires/plugin-github/commit/a337778e4640311d8d829239fc8785c3074c6eef))
- **suggestions:** Expose actionable GraphQL search errors in [#178](https://github.com/agent-of-empires/plugin-github/pull/178) by [@athal7](https://github.com/athal7) ([`036ac39`](https://github.com/agent-of-empires/plugin-github/commit/036ac3939ecc9c6e7770a47dab1a6d261b23aaeb))
- **suggestions:** Stabilize identity and exclude drafts in [#184](https://github.com/agent-of-empires/plugin-github/pull/184) by [@athal7](https://github.com/athal7) ([`9235603`](https://github.com/agent-of-empires/plugin-github/commit/9235603837df577f6368c27de2b2f8a339066153))


### Features

- **suggestions:** Scope new issues separately from your own items in [#160](https://github.com/agent-of-empires/plugin-github/pull/160) by [@athal7](https://github.com/athal7) ([`e3a7ea2`](https://github.com/agent-of-empires/plugin-github/commit/e3a7ea2913014d55cd6de5c21d4068aadf3a9992))
- **suggestions:** Gate new issues on repository permission in [#159](https://github.com/agent-of-empires/plugin-github/pull/159) by [@athal7](https://github.com/athal7) ([`8fbe14e`](https://github.com/agent-of-empires/plugin-github/commit/8fbe14e4c7fe5274cfdcb4642fc4473ff1c067d5))
- **suggestions:** Name the deliverable and the boundary in draft prompts in [#161](https://github.com/agent-of-empires/plugin-github/pull/161) by [@athal7](https://github.com/athal7) ([`22fed7e`](https://github.com/agent-of-empires/plugin-github/commit/22fed7e0a6eb913403ae207777ddfab1d7ecd379))
- **suggestions:** Publish each item's author login in [#165](https://github.com/agent-of-empires/plugin-github/pull/165) by [@athal7](https://github.com/athal7) ([`0425149`](https://github.com/agent-of-empires/plugin-github/commit/042514952fdc10bb6144db86fa6e586e84762ce3))
- **suggestions:** Rank re-reviews above new review requests in [#171](https://github.com/agent-of-empires/plugin-github/pull/171) by [@athal7](https://github.com/athal7) ([`954dbd4`](https://github.com/agent-of-empires/plugin-github/commit/954dbd4302c61ef40b974acb8138dfac9e28f2b7))
- **suggestions:** Suppress review requests that are already decided in [#170](https://github.com/agent-of-empires/plugin-github/pull/170) by [@athal7](https://github.com/athal7) ([`818b034`](https://github.com/agent-of-empires/plugin-github/commit/818b034f2222283395a857e3904b8ec0bf09fd36))
- **manifest:** Nest commands under a github command group in [#155](https://github.com/agent-of-empires/plugin-github/pull/155) by [@athal7](https://github.com/athal7) ([`a4cb7bf`](https://github.com/agent-of-empires/plugin-github/commit/a4cb7bfc878ceee0d78c29bde17ed19d052d0687))
- **sessions:** Bind a suggestion-started session to its pull request in [#174](https://github.com/agent-of-empires/plugin-github/pull/174) by [@athal7](https://github.com/athal7) ([`79064b3`](https://github.com/agent-of-empires/plugin-github/commit/79064b354d19237468553deecc1c414f28614216))
- **suggestions:** Group stacked PRs into one suggestion card in [#176](https://github.com/agent-of-empires/plugin-github/pull/176) by [@athal7](https://github.com/athal7) ([`41db640`](https://github.com/agent-of-empires/plugin-github/commit/41db6401813b05924f1f9f4f5f0df271689f701f))
- **auth:** Fetch each owner's repos with its own gh account in [#182](https://github.com/agent-of-empires/plugin-github/pull/182) by [@JoaoAnt42](https://github.com/JoaoAnt42) ([`36b101f`](https://github.com/agent-of-empires/plugin-github/commit/36b101f355c528ca415599bebdb2e7efe089a71d))
- **suggestions:** Group linked issues and PRs into one suggestion card in [#181](https://github.com/agent-of-empires/plugin-github/pull/181) by [@athal7](https://github.com/athal7) ([`7946e0c`](https://github.com/agent-of-empires/plugin-github/commit/7946e0c8ddf353f30d735f35c4261326207e74a5))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v2.6.0...v2.7.0
## [2.6.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v2.6.0) - 2026-11-26

### Features

- **github:** Add multi-host GitHub Enterprise Server support in [#90](https://github.com/agent-of-empires/plugin-github/pull/90) by [@edwardofclt](https://github.com/edwardofclt) ([`6de85ab`](https://github.com/agent-of-empires/plugin-github/commit/6de85abf21108fd6ec1cad8dad1339c59573c7a7))
  - Support GitHub Enterprise Server alongside github.com, using hosts registered
    in GitHub CLI's `hosts.yml` and isolated credentials, caches and rate limits.
- **suggestions:** Add the GitHub suggestion provider in [#135](https://github.com/agent-of-empires/plugin-github/pull/135) by [@Seluj78](https://github.com/Seluj78) ([`d7243be`](https://github.com/agent-of-empires/plugin-github/commit/d7243be2191edd59555bcdce490f4e4de2a36ba3))
  - Publish host-managed suggested sessions for nine GitHub criteria (changes
    requested, review requested, re-review, review thread replies, merge
    conflicts, failing checks, mentions, assigned issues, new issues). The worker
    asks the host which criteria are on and makes no GitHub request for a
    disabled one.
  - Add the `suggestion_repositories`, `suggestion_organizations` and
    `suggestion_limit` settings; `new_issues` falls back to the repositories of
    your registered projects from `projects.list`. Items carry a `mapping_key`
    (the lowercased `owner/repo`) and AoE's suggestion mappings
    (agent-of-empires#4912) choose the project, so there is no plugin-side
    project setting.
  - Add the `suggestion_ignore` setting: a comma-separated list of organizations
    (`acme`) and repositories (`acme/widgets`) that never produce suggestions,
    for every criterion. Case-insensitive, wins over both allowlists, and also
    excluded in the GitHub searches with `-org:`/`-repo:` qualifiers where they
    fit.
  - Send a short `source_ref` such as `acme/widgets#123` for AoE to show on
    suggestion rows, with `suggestion_ref_org`, `suggestion_ref_repo` and
    `suggestion_ref_number` to choose its parts.
  - Report setup checks to the host (`gh` installed, signed in, repositories
    readable, notifications scope) at startup, on the host's recheck and on every
    suggestions refresh, with a one-line fix for each failing check.

### Bug Fixes

- **gitctx:** Accept trailing slash in GitHub remote URLs in [#152](https://github.com/agent-of-empires/plugin-github/pull/152) by [@Seluj78](https://github.com/Seluj78) ([`dd8b842`](https://github.com/agent-of-empires/plugin-github/commit/dd8b84254785a266ce9052f6cde0027ae99315cd))
- **suggestions:** Follow `hasNextPage` for review threads and status check
  contexts on authored PRs (up to 10 pages of 100 each) so `review_thread_reply`
  and `ci_failed` no longer miss matches past the first page; a larger PR reports
  `suggestions.error` instead of a partial result.
- **suggestions:** Build each draft prompt from fixed text and lead it with the
  untrusted-content notice; reviewer logins, check names and commit SHAs stay in
  `reason` and `variables`, never in the prompt prose.

### Compatibility

- On github.com, `GH_TOKEN` now takes precedence over `GITHUB_TOKEN`, matching
  GitHub CLI. If both are set, the plugin uses `GH_TOKEN`.
- Enterprise environment tokens require a matching `GH_HOST` and a server
  registered in `hosts.yml`. They never apply to other servers.
- The snapshot cache moves to version 2; the first refresh after upgrading
  rebuilds the old cache.

**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v2.5.0...v2.6.0

## [2.5.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v2.5.0) - 2026-11-14



### Bug Fixes

- **sessions:** Keep snoozed rows' PR state, opt-in in [#143](https://github.com/agent-of-empires/plugin-github/pull/143) by [@athal7](https://github.com/athal7) ([`608435d`](https://github.com/agent-of-empires/plugin-github/commit/608435da12d0dc7c5695605594a5dbad003c9e33))
- **discovery:** Find upstream pull requests from fork checkouts in [#130](https://github.com/agent-of-empires/plugin-github/pull/130) by [@athal7](https://github.com/athal7) ([`d17ea36`](https://github.com/agent-of-empires/plugin-github/commit/d17ea361e60c1044b08e72e0f1eb7ba954d7e470))


### Features

- **github:** Supplement PR discovery with gh in [#147](https://github.com/agent-of-empires/plugin-github/pull/147) by [@athal7](https://github.com/athal7) ([`b020512`](https://github.com/agent-of-empires/plugin-github/commit/b02051236e8674f7b3b3b2711d1b5b759716aae9))
- **uistate:** Show one role-aware state glyph per PR in [#146](https://github.com/agent-of-empires/plugin-github/pull/146) by [@athal7](https://github.com/athal7) ([`9960371`](https://github.com/agent-of-empires/plugin-github/commit/9960371d35f0d2149c03b211a7dac79978c68413))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v2.4.0...v2.5.0
## [2.4.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v2.4.0) - 2026-11-03



### Bug Fixes

- **refresh:** Read live branch from worktree_path for multi-repo sessions in [#128](https://github.com/agent-of-empires/plugin-github/pull/128) by [@Seluj78](https://github.com/Seluj78) ([`1719eaa`](https://github.com/agent-of-empires/plugin-github/commit/1719eaa1c54070a6cc5e89d5c4da08e20e661229))
- **review:** Show approved only when no other approval is outstanding in [#124](https://github.com/agent-of-empires/plugin-github/pull/124) by [@Seluj78](https://github.com/Seluj78) ([`f366781`](https://github.com/agent-of-empires/plugin-github/commit/f366781e4fb9fb9f325471703ac10511169391f1))


### Features

- **stacks:** Show native PR stack status and navigation in [#109](https://github.com/agent-of-empires/plugin-github/pull/109) by [@athal7](https://github.com/athal7) ([`8ea9c85`](https://github.com/agent-of-empires/plugin-github/commit/8ea9c85277fcc8164de4af384404756f8ed6d8e0))
- **graphql:** Opt-in settings to ignore bot approval recommendations in [#131](https://github.com/agent-of-empires/plugin-github/pull/131) by [@athal7](https://github.com/athal7) ([`624512d`](https://github.com/agent-of-empires/plugin-github/commit/624512d5138f4236f2a138a92d72923a2e31a550))
- **uistate:** Add opt-in one-character marks to row-badge chips in [#142](https://github.com/agent-of-empires/plugin-github/pull/142) by [@athal7](https://github.com/athal7) ([`93142f6`](https://github.com/agent-of-empires/plugin-github/commit/93142f697c56979380ed08e2e3bbe689de56e552))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v2.3.0...v2.4.0
## [2.3.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v2.3.0) - 2026-10-21



### Features

- **ui:** Add a github_conflicts filter facet in [#114](https://github.com/agent-of-empires/plugin-github/pull/114) by [@Seluj78](https://github.com/Seluj78) ([`d2c6b99`](https://github.com/agent-of-empires/plugin-github/commit/d2c6b9914fe4f3f9d63660c62192c3e6b2c93853))
- **ui:** Add approved_overrides_stale_block setting in [#118](https://github.com/agent-of-empires/plugin-github/pull/118) by [@Seluj78](https://github.com/Seluj78) ([`1efd21b`](https://github.com/agent-of-empires/plugin-github/commit/1efd21bd8a133e38b96e5318c06db7022a07a7fc))
- **refresh:** Support multi-repository sessions in [#115](https://github.com/agent-of-empires/plugin-github/pull/115) by [@athal7](https://github.com/athal7) ([`0874785`](https://github.com/agent-of-empires/plugin-github/commit/08747853a09e9a381c0b7ffdb398200ba6997f58))
- Add GitHub merge queue support in [#101](https://github.com/agent-of-empires/plugin-github/pull/101) by [@athal7](https://github.com/athal7) ([`75e6a01`](https://github.com/agent-of-empires/plugin-github/commit/75e6a01239e7556bbd4f0bdae7d92dc807339d09))
- Add merge queue filter facet in [#120](https://github.com/agent-of-empires/plugin-github/pull/120) by [@Seluj78](https://github.com/Seluj78) ([`15521a0`](https://github.com/agent-of-empires/plugin-github/commit/15521a072dbe17f2771aac23cfe914b00fbc6a97))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v2.2.1...v2.3.0
## [2.2.1](https://github.com/agent-of-empires/plugin-github/releases/tag/v2.2.1) - 2026-10-16



### Bug Fixes

- **ui:** Do not count the PR author's own comments as commented in [#113](https://github.com/agent-of-empires/plugin-github/pull/113) by [@Seluj78](https://github.com/Seluj78) ([`0fec437`](https://github.com/agent-of-empires/plugin-github/commit/0fec4371fa8bed9a270645f32421df7df70af9f4))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v2.2.0...v2.2.1
## [2.2.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v2.2.0) - 2026-10-16



### Features

- **ui:** Ignore bot commenters when inferring the commented state in [#112](https://github.com/agent-of-empires/plugin-github/pull/112) by [@Seluj78](https://github.com/Seluj78) ([`7e12c65`](https://github.com/agent-of-empires/plugin-github/commit/7e12c6550c847b721305bd3c5a27dae98b6ee4c1))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v2.1.0...v2.2.0
## [2.1.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v2.1.0) - 2026-10-16



### Features

- **ui:** Filter sessions by CI, review, PR and comment facets in [#110](https://github.com/agent-of-empires/plugin-github/pull/110) by [@Seluj78](https://github.com/Seluj78) ([`4dc1830`](https://github.com/agent-of-empires/plugin-github/commit/4dc1830369769d081abfe0ce6f7bb7445b25d582))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v2.0.4...v2.1.0
## [2.0.4](https://github.com/agent-of-empires/plugin-github/releases/tag/v2.0.4) - 2026-10-15



### Bug Fixes

- **graphql:** Read a re-requested reviewer's standing block from decidedReviews in [#107](https://github.com/agent-of-empires/plugin-github/pull/107) by [@Seluj78](https://github.com/Seluj78) ([`3b6d984`](https://github.com/agent-of-empires/plugin-github/commit/3b6d98461c071ff0120a814367ba02f7d690e05a))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v2.0.3...v2.0.4
## [2.0.3](https://github.com/agent-of-empires/plugin-github/releases/tag/v2.0.3) - 2026-10-15



### Bug Fixes

- **ui:** Show pushed since review instead of changes requested after a new push in [#105](https://github.com/agent-of-empires/plugin-github/pull/105) by [@Seluj78](https://github.com/Seluj78) ([`b429e6a`](https://github.com/agent-of-empires/plugin-github/commit/b429e6af9bf14922ca7ebceeefb834904fc908d5))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v2.0.2...v2.0.3
## [2.0.2](https://github.com/agent-of-empires/plugin-github/releases/tag/v2.0.2) - 2026-10-15



### Bug Fixes

- **graphql:** Fetch up to 100 check contexts so the CI fix covers large PRs in [#103](https://github.com/agent-of-empires/plugin-github/pull/103) by [@Seluj78](https://github.com/Seluj78) ([`361ee1a`](https://github.com/agent-of-empires/plugin-github/commit/361ee1ab317073d2ca0639cf66b1337c5bf5e02e))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v2.0.1...v2.0.2
## [2.0.1](https://github.com/agent-of-empires/plugin-github/releases/tag/v2.0.1) - 2026-10-14



### Bug Fixes

- **graphql:** Derive CI headline state from latest runs, not sticky rollup in [#99](https://github.com/agent-of-empires/plugin-github/pull/99) by [@Seluj78](https://github.com/Seluj78) ([`d3ec281`](https://github.com/agent-of-empires/plugin-github/commit/d3ec281fec46b842fdf75a688735df26ab883718))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v2.0.0...v2.0.1
## [2.0.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v2.0.0) - 2026-08-04



### Features

- **pane:** Rebuild the pane around the selected PR in [#86](https://github.com/agent-of-empires/plugin-github/pull/86) by [@Seluj78](https://github.com/Seluj78) ([`3ceb33c`](https://github.com/agent-of-empires/plugin-github/commit/3ceb33c8197742b7479ab8a947c741fb0e2ac046))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v1.8.0...v2.0.0
## [1.8.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v1.8.0) - 2026-07-16



### Features

- **github:** Surface PR merge conflicts in the badge and pane in [#81](https://github.com/agent-of-empires/plugin-github/pull/81) by [@Seluj78](https://github.com/Seluj78) ([`410cc20`](https://github.com/agent-of-empires/plugin-github/commit/410cc20dfe5fc5b2dfff95ec6158d78122fd1e64))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v1.7.2...v1.8.0
## [1.7.2](https://github.com/agent-of-empires/plugin-github/releases/tag/v1.7.2) - 2026-07-06



### Bug Fixes

- **worker:** Exclude trashed sessions from sessions.list in [#75](https://github.com/agent-of-empires/plugin-github/pull/75) by [@Seluj78](https://github.com/Seluj78) ([`10f13b0`](https://github.com/agent-of-empires/plugin-github/commit/10f13b00670600436c5983efc13061c4536d7422))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v1.7.1...v1.7.2
## [1.7.1](https://github.com/agent-of-empires/plugin-github/releases/tag/v1.7.1) - 2026-07-05



### Bug Fixes

- **pane:** Drop the per-pane icon, now redundant with icon_asset in [#64](https://github.com/agent-of-empires/plugin-github/pull/64) by [@Seluj78](https://github.com/Seluj78) ([`fbe1c82`](https://github.com/agent-of-empires/plugin-github/commit/fbe1c82b6e1bc4042fdd7c0021bbddacbc137e56))
- **refresh:** Meter REST and GraphQL rate-limit budgets separately, surface backoff in pane in [#65](https://github.com/agent-of-empires/plugin-github/pull/65) by [@Seluj78](https://github.com/Seluj78) ([`bd48cc1`](https://github.com/agent-of-empires/plugin-github/commit/bd48cc1e815561e3346ebbd18772248411142706))
- **refresh:** Clear empty row-column via remove instead of rejected ui.state.set in [#67](https://github.com/agent-of-empires/plugin-github/pull/67) by [@Seluj78](https://github.com/Seluj78) ([`9be992d`](https://github.com/agent-of-empires/plugin-github/commit/9be992d2707387fef37ee0a9d314a82cd8b839af))
- Repaint last-known GitHub data instantly on aoe serve restart in [#68](https://github.com/agent-of-empires/plugin-github/pull/68) by [@Seluj78](https://github.com/Seluj78) ([`859fed2`](https://github.com/agent-of-empires/plugin-github/commit/859fed254b0b960a74ad96cf9f87a81ebacbe0c6))
- **refresh:** Two-tier digest polling kills the GraphQL budget burn, bounded pools cut big-refresh latency in [#71](https://github.com/agent-of-empires/plugin-github/pull/71) by [@Seluj78](https://github.com/Seluj78) ([`2610965`](https://github.com/agent-of-empires/plugin-github/commit/26109651a679fbf33d407c8ba4039fd3e9adab64))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v1.7.0...v1.7.1
## [1.7.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v1.7.0) - 2026-07-04



### Features

- **manifest:** Identity icon (api_version 7) in [#60](https://github.com/agent-of-empires/plugin-github/pull/60) by [@Seluj78](https://github.com/Seluj78) ([`0e5a974`](https://github.com/agent-of-empires/plugin-github/commit/0e5a9741ee228aa69dd256c1312c1d967caf1592))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v1.6.1...v1.7.0
## [1.6.1](https://github.com/agent-of-empires/plugin-github/releases/tag/v1.6.1) - 2026-06-30



### Bug Fixes

- **github:** Show pane Last refreshed in local time and advance it on background polls in [#58](https://github.com/agent-of-empires/plugin-github/pull/58) by [@Seluj78](https://github.com/Seluj78) ([`447ca8c`](https://github.com/agent-of-empires/plugin-github/commit/447ca8cefb00a5b8d834961117f0427bd687b3a0))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v1.6.0...v1.6.1
## [1.6.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v1.6.0) - 2026-06-29



### Features

- **refresh:** Show GitHub pane refresh freshness in [#53](https://github.com/agent-of-empires/plugin-github/pull/53) by [@Seluj78](https://github.com/Seluj78) ([`8d2170b`](https://github.com/agent-of-empires/plugin-github/commit/8d2170b27954567bd0503bdfe24e47cfaf2f17f4))
- **refresh:** Ignore git submodules by default in [#52](https://github.com/agent-of-empires/plugin-github/pull/52) by [@Seluj78](https://github.com/Seluj78) ([`14eff7c`](https://github.com/agent-of-empires/plugin-github/commit/14eff7c217ab36863f27fd8de0c7edb90936cdbd))
- **uistate:** Sort sessions by github pr attention in [#54](https://github.com/agent-of-empires/plugin-github/pull/54) by [@Seluj78](https://github.com/Seluj78) ([`4a7c290`](https://github.com/agent-of-empires/plugin-github/commit/4a7c290f93338203eefbbb6cf99229b7d75a7af6))
- **github:** Gate ci rollup on required checks in [#55](https://github.com/agent-of-empires/plugin-github/pull/55) by [@Seluj78](https://github.com/Seluj78) ([`ab23b24`](https://github.com/agent-of-empires/plugin-github/commit/ab23b24f3a10a48bba0510e2ace624f99dc42a86))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v1.5.0...v1.6.0
## [1.5.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v1.5.0) - 2026-06-28



### Features

- **refresh:** Scope a manual github.refresh to the clicked session in [#48](https://github.com/agent-of-empires/plugin-github/pull/48) by [@Seluj78](https://github.com/Seluj78) ([`880a46b`](https://github.com/agent-of-empires/plugin-github/commit/880a46be5192b252a10857730b8141304da3ea34))
- **commands:** Open_pr command + keybind to open the active session's PR in [#49](https://github.com/agent-of-empires/plugin-github/pull/49) by [@Seluj78](https://github.com/Seluj78) ([`b6cc62b`](https://github.com/agent-of-empires/plugin-github/commit/b6cc62b88e3ebcccaf5cbb757fd3d3d8170892df))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v1.4.0...v1.5.0
## [1.4.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v1.4.0) - 2026-06-28



### Features

- **manifest:** Marketplace screenshots (api_version 5) in [#44](https://github.com/agent-of-empires/plugin-github/pull/44) by [@Seluj78](https://github.com/Seluj78) ([`2d1ed6f`](https://github.com/agent-of-empires/plugin-github/commit/2d1ed6fdcb36cca124a292d97cd43305cf8fa41d))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v1.3.0...v1.4.0
## [1.3.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v1.3.0) - 2026-06-28



### Bug Fixes

- **graphql:** Collapse same-named check runs to latest per name in [#38](https://github.com/agent-of-empires/plugin-github/pull/38) by [@Seluj78](https://github.com/Seluj78) ([`1176e3a`](https://github.com/agent-of-empires/plugin-github/commit/1176e3a4c78edf9920a95f6b5c92fd159ce66b79))
- **refresh:** Skip archived and snoozed sessions in proactive refresh in [#43](https://github.com/agent-of-empires/plugin-github/pull/43) by [@Seluj78](https://github.com/Seluj78) ([`417cb4b`](https://github.com/agent-of-empires/plugin-github/commit/417cb4b609ef168b80e1020fa37b54e6e99acc0c))


### Features

- **ci:** Open AoE featured-index PR after release in [#40](https://github.com/agent-of-empires/plugin-github/pull/40) by [@Seluj78](https://github.com/Seluj78) ([`cdc3cca`](https://github.com/agent-of-empires/plugin-github/commit/cdc3cca46e7b857163b40173b4eb6c4d344b3f48))
- **uistate:** Surface PR attention state in session rows in [#39](https://github.com/agent-of-empires/plugin-github/pull/39) by [@Seluj78](https://github.com/Seluj78) ([`f951aac`](https://github.com/agent-of-empires/plugin-github/commit/f951aac85f2304f5bef01f27726fc5f80e1de599))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v1.2.0...v1.3.0
## [1.2.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v1.2.0) - 2026-06-27



### Features

- **refresh:** Batch same-repo GraphQL queries, state-aware staleness, surface all comments in [#32](https://github.com/agent-of-empires/plugin-github/pull/32) by [@Seluj78](https://github.com/Seluj78) ([`b7ffd5e`](https://github.com/agent-of-empires/plugin-github/commit/b7ffd5ea9115de37c414205c00b2ca47b3c9fed8))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v1.1.0...v1.2.0
## [1.1.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v1.1.0) - 2026-06-27



### Features

- **refresh:** Notify in-app when a forced refresh is rate-limited in [#24](https://github.com/agent-of-empires/plugin-github/pull/24) by [@Seluj78](https://github.com/Seluj78) ([`265694f`](https://github.com/agent-of-empires/plugin-github/commit/265694f03bbc301fc889cc01a6b5d7f5f20f2285))
- **uistate:** Send full unresolved-comment list under new 64KB pane cap in [#30](https://github.com/agent-of-empires/plugin-github/pull/30) by [@Seluj78](https://github.com/Seluj78) ([`7b530fd`](https://github.com/agent-of-empires/plugin-github/commit/7b530fdb05b3339d2353c4945e337e4f4bb39494))


### Performance

- **refresh:** Conditional REST polling to cut GitHub rate-limit usage in [#27](https://github.com/agent-of-empires/plugin-github/pull/27) by [@Seluj78](https://github.com/Seluj78) ([`fcb2159`](https://github.com/agent-of-empires/plugin-github/commit/fcb21599d5e7da4eebd882112863b60c82280b3e))


**Full Changelog**: https://github.com/agent-of-empires/plugin-github/compare/v1.0.0...v1.1.0
## [1.0.0](https://github.com/agent-of-empires/plugin-github/releases/tag/v1.0.0) - 2026-06-27



### Bug Fixes

- **manifest:** Conform aoe-plugin.toml to the merged #2093 contribution schema in [#4](https://github.com/agent-of-empires/plugin-github/pull/4) by [@Seluj78](https://github.com/Seluj78) ([`dce1226`](https://github.com/agent-of-empires/plugin-github/commit/dce12262c2086b7e9411bf9809406f3b941638ba))
- **plugin:** Change capabilities from 'net-fetch' to 'net' to comply with known capabilities by [@Seluj78](https://github.com/Seluj78) ([`e745413`](https://github.com/agent-of-empires/plugin-github/commit/e74541354ba848ff18201c9e749aa8a36b5f07c1))
- **uistate:** Suppress active review/CI/comments for merged PR in [#15](https://github.com/agent-of-empires/plugin-github/pull/15) by [@Seluj78](https://github.com/Seluj78) ([`bd9d7d6`](https://github.com/agent-of-empires/plugin-github/commit/bd9d7d6656fdfa7b5f62e5ceb72720bba23bb38a))


### Features

- Scaffold the Agent of Empires GitHub plugin by [@Seluj78](https://github.com/Seluj78) ([`96ef093`](https://github.com/agent-of-empires/plugin-github/commit/96ef093a835d63be8059d054d8655f2a5c228082))
- **worker:** GitHub client + auth foundation, packaging, and CI in [#1](https://github.com/agent-of-empires/plugin-github/pull/1) by [@Seluj78](https://github.com/Seluj78) ([`7cce10d`](https://github.com/agent-of-empires/plugin-github/commit/7cce10da9483507f72f12e4ec87d905eac5d7780))
- **worker:** Structured github.status + github.open (P2 read ops) in [#3](https://github.com/agent-of-empires/plugin-github/pull/3) by [@Seluj78](https://github.com/Seluj78) ([`1f9e228`](https://github.com/agent-of-empires/plugin-github/commit/1f9e22835cba4b420c2d29eaed57479cb075da79))
- **worker:** Proactively push PR status to host UI slots in [#5](https://github.com/agent-of-empires/plugin-github/pull/5) by [@Seluj78](https://github.com/Seluj78) ([`6efa8c2`](https://github.com/agent-of-empires/plugin-github/commit/6efa8c2ffeb35f9796d2d5f41422aad33a4548a7))
- Multi-session multi-repo GitHub UI refresh (+ manifest/worker fixes) in [#6](https://github.com/agent-of-empires/plugin-github/pull/6) by [@Seluj78](https://github.com/Seluj78) ([`352a981`](https://github.com/agent-of-empires/plugin-github/commit/352a981eca8473059dbc4f171f2570d70b28b07d))
- Dockable pane slot, fresh-on-session-change, and a Refresh button in [#7](https://github.com/agent-of-empires/plugin-github/pull/7) by [@Seluj78](https://github.com/Seluj78) ([`795c6d3`](https://github.com/agent-of-empires/plugin-github/commit/795c6d367f5e81be0bf32aa3aff63c639cff8e27))
- **pane:** Rich per-PR state (merged/review/CI/comments) via token-gated GraphQL in [#13](https://github.com/agent-of-empires/plugin-github/pull/13) by [@Seluj78](https://github.com/Seluj78) ([`4b66d82`](https://github.com/agent-of-empires/plugin-github/commit/4b66d8212709a4dca18185f35e78db490ea5fc04))
