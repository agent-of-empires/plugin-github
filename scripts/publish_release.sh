#!/usr/bin/env bash
set -euo pipefail

# The publisher takes file paths only from the trusted workflow, never the draft.
repo="repos/$GITHUB_REPOSITORY"
endpoint="$repo/releases/$RELEASE_ID"
metadata=$1
shift

verify_release() {
  local draft=$1 release remote_commit
  release=$(gh api "$endpoint") || return
  remote_commit=$(gh api -H 'Accept: application/vnd.github.sha' \
    "$repo/commits/refs/tags/$RELEASE_TAG") || return
  if [[ "$remote_commit" != "$RELEASE_SHA" ]] || ! jq -e --argjson id "$RELEASE_ID" \
    --argjson draft "$draft" --arg tag "$RELEASE_TAG" --arg sha "$RELEASE_SHA" '
      .id == $id and .draft == $draft and .prerelease == false and
      .tag_name == $tag and .target_commitish == $sha
    ' <<< "$release" >/dev/null; then
    echo "Release $RELEASE_ID and tag $RELEASE_TAG must still point to $RELEASE_SHA." >&2
    return 1
  fi
  printf '%s\n' "$release"
}

list_assets() {
  gh api --paginate --slurp "$endpoint/assets?per_page=100" | jq -c 'add'
}

verify_assets() {
  local expected=$1 actual
  actual=$(list_assets) || return
  jq -e --argjson expected "$expected" '
    map({id, name, state, digest}) | sort_by(.name) == ($expected | sort_by(.name))
  ' <<< "$actual" >/dev/null
}

verify_release true >/dev/null
existing=$(list_assets)
expected='[]'
for asset; do
  name=${asset##*/}
  [[ -f "$asset" && ! -L "$asset" ]]
  digest=$(sha256sum "$asset")
  expected=$(jq -c --arg name "$name" --arg digest "sha256:${digest%% *}" \
    '. + [{name: $name, digest: $digest, state: "uploaded"}]' <<< "$expected")
done

# Fail before uploading anything if assets are unexpected, duplicated, or corrupt.
if ! jq -e --argjson expected "$expected" '
  (map(.name) | length == (unique | length)) and
  all(.[]; . as $asset | (.id | type == "number" and . > 0) and
      any($expected[]; . == ($asset | {name, digest, state})))
' <<< "$existing" >/dev/null; then
  echo 'Unexpected or invalid draft assets. A maintainer must review them before retrying.' >&2
  exit 1
fi

# The publish job is serialized across tags. Compare numeric stable versions,
# not creation dates, and explicitly keep superseded retries out of Latest.
releases=$(gh api --paginate --slurp "$repo/releases?per_page=100")
make_latest=$(python3 -c '
import json, re, sys

def version(tag):
    if re.fullmatch(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", tag):
        return tuple(map(int, tag[1:].split(".")))

current = version(sys.argv[1])
for page in json.load(sys.stdin):
    for release in page:
        if not (release["draft"] or release["prerelease"]):
            previous = version(release["tag_name"])
            if previous is not None and previous > current:
                print("false")
                sys.exit(0)
print("true")
' "$RELEASE_TAG" <<< "$releases")

inventory='[]'
for asset; do
  name=${asset##*/}
  id=$(jq -r --arg name "$name" '.[] | select(.name == $name) | .id' <<< "$existing")
  item=$(jq -c --arg name "$name" '.[] | select(.name == $name)' <<< "$expected")
  if [[ -z "$id" ]]; then
    encoded=$(jq -nr --arg name "$name" '$name | @uri')
    id=$(curl --fail-with-body --silent --show-error --request POST \
      --header "Authorization: Bearer $GH_TOKEN" --header 'Content-Type: application/octet-stream' \
      --data-binary "@$asset" "https://uploads.github.com/$endpoint/assets?name=$encoded" \
      | jq -er --argjson item "$item" '
        select({name, digest, state} == $item) | .id | select(type == "number" and . > 0)')
  fi
  inventory=$(jq -c --argjson id "$id" --argjson item "$item" '. + [$item + {id: $id}]' <<< "$inventory")
done

notes=$(mktemp)
trap 'rm -f -- "$notes"' EXIT
verify_draft=$(verify_release true)
jq -r '.body // ""' <<< "$verify_draft" > "$notes"
cat "$metadata" >> "$notes"
verify_assets "$inventory"
verify_release true >/dev/null
gh api -X PATCH "$endpoint" -f tag_name="$RELEASE_TAG" -F draft=false -f make_latest="$make_latest" -F "body=@$notes" >/dev/null
published=$(verify_release false)
verify_assets "$inventory"
jq -er '.html_url' <<< "$published"
