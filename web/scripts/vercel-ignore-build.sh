#!/bin/sh
# Vercel "Ignored Build Step" (web/vercel.json -> ignoreCommand).
# Exit 0 = skip the build, exit 1 = build. Skips only when it can PROVE that
# nothing under web/ changed; any doubt (shallow clone, first commit, unknown
# previous deployment) builds.
#
# Compared commit: the last successful deployment (VERCEL_GIT_PREVIOUS_SHA) when
# it is in the clone, otherwise the parent commit (HEAD^; for a merge commit
# that is the previous main, so the whole PR is covered).
set -u
cd "$(dirname "$0")/.." || exit 1 # the web/ directory, whatever the cwd

base=""
if [ -n "${VERCEL_GIT_PREVIOUS_SHA:-}" ] &&
  git cat-file -e "${VERCEL_GIT_PREVIOUS_SHA}^{commit}" 2>/dev/null; then
  base="${VERCEL_GIT_PREVIOUS_SHA}"
elif git rev-parse --verify --quiet "HEAD^" >/dev/null 2>&1; then
  base="HEAD^"
fi

if [ -z "${base}" ]; then
  echo "No previous commit to compare with: building."
  exit 1
fi

if git diff --quiet "${base}" HEAD -- .; then
  echo "No changes under web/ since ${base}: skipping the build."
  exit 0
fi
echo "web/ changed since ${base}: building."
exit 1
