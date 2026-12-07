#!/usr/bin/env bash
# Opt-in write test. Run from a disposable GitHub repository in a normal shell.
set -Eeuo pipefail

repo="${1:?Usage: bash utils/agent-identity-poc.sh OWNER/REPO}"
[[ "$repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || exit 2
if [[ "${DEVBOX_AGENT:-0}" == 1 || -n "${DEVBOX_IDENTITY_REPO:-}" ]]; then
    echo "Run from a normal human shell." >&2
    exit 2
fi
root="$(git rev-parse --show-toplevel)"
base="$(gh api "repos/$repo" --jq .default_branch)"
branch="test/devbox-identity-$(date +%Y%m%d-%H%M%S)-$$"
temp="$(mktemp -d)"
work="$temp/worktree"
issue=""
pr=""
pushed=0
active=0
cleanup() {
    code=$?
    trap - EXIT
    set +e
    if [[ "$active" == 1 ]]; then
        cd "$work" || return
        if [[ -n "$pr" ]]; then
            DEVBOX_AGENT=1 gh api --method PATCH "repos/$repo/pulls/$pr" -f state=closed >/dev/null || echo "Cleanup required: PR #$pr" >&2
        fi
        if [[ -n "$issue" ]]; then
            DEVBOX_AGENT=1 gh api --method PATCH "repos/$repo/issues/$issue" -f state=closed >/dev/null || echo "Cleanup required: Issue #$issue" >&2
        fi
        if [[ "$pushed" == 1 ]]; then
            DEVBOX_AGENT=1 git push origin --delete "$branch" || echo "Cleanup required: branch $branch" >&2
        fi
    fi
    cd "$root" || exit "$code"
    DEVBOX_AGENT=0 git worktree remove --force "$work" 2>/dev/null || true
    rmdir "$temp" 2>/dev/null || true
    exit "$code"
}
trap cleanup EXIT

devbox agent identity test "$repo"
git worktree add --detach "$work" HEAD
cd "$work"
# Confirm exact target using the effective agent remote, never mutate original remotes.
actual="$(DEVBOX_AGENT=1 git remote get-url origin)"
case "$actual" in
    "https://github.com/$repo"|"https://github.com/$repo.git") ;;
    *) echo "Expected $repo; refusing write test." >&2; exit 1 ;;
esac
active=1
DEVBOX_AGENT=1 git fetch origin "refs/heads/$base"
DEVBOX_AGENT=1 git switch --detach FETCH_HEAD
bot="$(DEVBOX_AGENT=1 git var GIT_AUTHOR_IDENT | sed 's/ <.*//')"
[[ "$bot" == *'[bot]' ]] || { echo "Expected bot author" >&2; exit 1; }
export DEVBOX_AGENT=1
file="devbox-identity-poc-$$.txt"
printf 'Devbox identity integration test\n' > "$file"
git add "$file"
git -c commit.gpgsign=false commit -m "test: Devbox Agent Identity PoC"
sha="$(git rev-parse HEAD)"
git push origin "HEAD:refs/heads/$branch"
pushed=1
assert_bot() {
    [[ "$1" == "$bot" ]] || { echo "Expected $bot; got $1" >&2; exit 1; }
}
assert_bot "$(gh api "repos/$repo/commits/$sha" --jq '.author.login // "unmapped"')"
issue="$(gh api --method POST "repos/$repo/issues" -f title="test: Devbox identity PoC" -f body="Temporary identity verification." --jq .number)"
assert_bot "$(gh api "repos/$repo/issues/$issue" --jq .user.login)"
pr="$(gh api --method POST "repos/$repo/pulls" -f title="test: Devbox identity PoC" -f body="Temporary verification; do not merge." -f head="$branch" -f base="$base" --jq .number)"
assert_bot "$(gh api "repos/$repo/pulls/$pr" --jq .user.login)"
assert_bot "$(gh api --method POST "repos/$repo/issues/$issue/comments" -f body="Identity test." --jq .user.login)"
assert_bot "$(gh api --method POST "repos/$repo/issues/$pr/comments" -f body="Identity test." --jq .user.login)"
if review="$(gh api --method POST "repos/$repo/pulls/$pr/reviews" -f event=COMMENT -f body="Identity test." --jq .user.login)"; then
    assert_bot "$review"
else
    echo "WARN: Review rejected; check App permissions and self-review constraints." >&2
fi
echo "PASS: Git commit/push, Issue, PR and comments via $bot; closing test resources on exit."
