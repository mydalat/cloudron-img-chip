#!/bin/bash
# version-tag.sh <base> <head>: should this push publish the version tag?
# Prints "publish <version>" when the manifest version at <head> differs from the one at <base>, otherwise "skip <version>".
# <base> is the commit before the push (github.event.before). When it is missing (all zeros, a new branch, or not in the
# clone), the parent of <head> stands in. Consecutive pushes cover separate ranges, so exactly one run sees each change.
set -euo pipefail
base="${1:-}"
head="${2:-HEAD}"
version_at() { git show "$1:CloudronManifest.json" 2>/dev/null | jq -r .version; }
if [[ -z "${base}" || "${base}" =~ ^0+$ ]] || ! git cat-file -e "${base}^{commit}" 2>/dev/null; then
  base="${head}^"
fi
new="$(version_at "${head}")"
old="$(version_at "${base}" || true)"
if [[ "${new}" != "${old}" ]]; then echo "publish ${new}"; else echo "skip ${new}"; fi
