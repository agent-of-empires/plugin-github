#!/usr/bin/env bash
set -euo pipefail

# GitHub hides bypass actors from callers without ruleset write access.
# The repository variable attests to the settings that cannot be read here.
[[ "${RELEASE_POLICY_READY:-}" == true ]] || {
  echo 'Configure release safeguards and set RELEASE_POLICY_READY=true; see release documentation.' >&2
  exit 1
}
repo="repos/$GITHUB_REPOSITORY"
gh api "$repo/environments/release" | jq -e '
  any(.protection_rules[]; .type == "required_reviewers" and .prevent_self_review == true
      and (.reviewers | length) > 0) and .can_admins_bypass != true
' >/dev/null || {
  echo 'The release environment must require a separate maintainer reviewer with no bypass.' >&2
  exit 1
}

ids=$(gh api --paginate "$repo/rulesets?includes_parents=true&targets=tag&per_page=100" --jq '
  .[] | select(.target == "tag" and .enforcement == "active") | .id')
for id in $ids; do
  ruleset=$(gh api "$repo/rulesets/$id")
  if jq -e '
    .target == "tag" and .enforcement == "active" and
    (.conditions.ref_name.include | index("refs/tags/v*") != null or index("~ALL") != null) and
    (.conditions.ref_name.exclude == []) and
    (.bypass_actors // [] | length == 0) and
    any(.rules[]; .type == "update") and any(.rules[]; .type == "deletion")
  ' <<< "$ruleset" >/dev/null; then
    exit 0
  fi
done
echo 'Expected an active release-tag ruleset restricting updates and deletions; see release documentation.' >&2
exit 1
