#!/bin/sh
# Pre-publication check: no private value may appear in the working tree or anywhere in the history.
#   scripts/check-private.sh <denylist file> [owner]
#
# - <denylist file>: one value per line (host names, user names, paths, domains, e-mail addresses, ...).
#   Blank lines and lines starting with # are ignored. Keep this file OUTSIDE the repository.
# - [owner]: the GitHub owner name (default: `git config user.name`). It may appear only in
#     LICENSE                           "Copyright (c) <year> <owner>"
#     README.md, README.ja.md, SECURITY.md   "https://github.com/<owner>/<repository directory name>"
#   and is reported anywhere else.
# Matching is case-insensitive and literal (substrings count: a short value like "ab" also hits "tab"; review the hits).
# Scanned: tracked and untracked (not ignored) files in the working tree, file names, every line added in any
# commit reachable from any ref (git log -p --all), commit messages, and author/committer names and e-mails
# (denylist only; check those separately with git log --format='%an <%ae> / %cn <%ce>'). Exit 0 = nothing found.
set -eu

deny=${1:-}
if [ -z "$deny" ] || [ ! -f "$deny" ]; then
  echo "usage: scripts/check-private.sh <denylist file> [owner]" >&2
  exit 2
fi
deny=$(cd "$(dirname "$deny")" && pwd)/$(basename "$deny")
cd "$(git rev-parse --show-toplevel)"
owner=${2:-$(git config user.name || true)}
repo=$(basename "$(pwd)")
case $owner in
  "" | *[!A-Za-z0-9-]*)
    echo "check-private: the owner name is empty or has unexpected characters" >&2
    exit 2
    ;;
esac

stream=$(mktemp)
trap 'rm -f "$stream"' EXIT

# Records: <where> TAB <file> TAB <text>
{
  # Working tree: names and contents
  git ls-files -co --exclude-standard | while IFS= read -r f; do
    [ -f "$f" ] || continue
    printf 'tree\t%s\t%s\n' "$f" "$f"
    awk -v F="$f" '{ print "tree\t" F "\t" $0 }' "$f"
  done
  # History: every added line, with the file it belongs to (removed lines were added by an earlier commit)
  if git rev-parse --verify --quiet HEAD >/dev/null; then
    git log -p --all --format= --text --no-color --no-ext-diff --no-textconv --no-renames | awk '
      /^diff --git / { next }
      /^\+\+\+ / { f = substr($0, 5); sub(/^b\//, "", f); print "history\t" f "\t" f; next }
      /^--- / { next }
      /^\+/ { print "history\t" f "\t" substr($0, 2) }
    '
    git log --all --format=%B | awk '{ print "message\t-\t" $0 }'
    # Author and committer names and e-mails (the owner name is expected here, so only the denylist applies)
    git log --all --format='%an <%ae>%n%cn <%ce>' | sort -u | awk '{ print "author\t-\t" $0 }'
  fi
} >"$stream"

awk -F '\t' -v DENY="$deny" -v OWNER="$owner" -v REPO="$repo" '
function strip(s, tok,   i) { # remove every literal occurrence of tok
  while ((i = index(s, tok)) > 0) s = substr(s, 1, i - 1) substr(s, i + length(tok))
  return s
}
BEGIN {
  while ((getline w < DENY) > 0) {
    sub(/\r$/, "", w)
    if (w == "" || substr(w, 1, 1) == "#") continue
    nw++; words[nw] = tolower(w)
  }
  owner = tolower(OWNER)
  url = "https://github.com/" owner "/" tolower(REPO)
  copyright = "^copyright \\(c\\) [0-9][0-9][0-9][0-9] " owner "$"
}
{
  where = $1; file = $2
  text = $0
  text = substr(text, length(where) + length(file) + 3)
  t = tolower(text)
  # Allowed places for the owner name
  if (file == "LICENSE" && t ~ copyright) t = ""
  if (file == "README.md" || file == "README.ja.md" || file == "SECURITY.md") t = strip(t, url)
  if (where == "author") t = strip(t, owner)
  hit = ""
  for (i = 1; i <= nw; i++) if (index(t, words[i])) hit = hit " [" words[i] "]"
  if (where != "author" && index(t, owner)) hit = hit " [owner name outside the allowed places]"
  if (hit != "") {
    found++
    if (length(text) > 160) text = substr(text, 1, 160) "..."
    print where " " file ":" hit ": " text
  }
}
END {
  if (nw == 0) { print "check-private: the denylist is empty" > "/dev/stderr"; exit 2 }
  print (found + 0) " finding(s); " nw " denylist value(s); owner allowed only in LICENSE and the GitHub URL" > "/dev/stderr"
  exit found > 0
}
' "$stream"
