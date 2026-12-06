#!/bin/sh
# Checks that .dockerignore (allowlist style) and the Dockerfile's COPY lines agree. Example; run it in your tests.
#   sh test-dockerignore.sh [build context directory (default .)]
# Exit 0 if all of these hold:
# - every COPY source (except COPY --from) matches at least one file, and all of them reach the build context
# - every file that reaches the build context is used by some COPY (send nothing extra)
# - typical secret file names never reach the build context (whether they exist or not)
# - every RUN starts with --network=none
# Limits: approximates docker's matching (last matching rule wins; a rule matches a path or one of its parent
# directories; * and ? do not cross "/"). "**" and JSON-form COPY are refused rather than guessed.
# File names containing newlines are not supported.
set -eu

dir=${1:-.}
cd "$dir"
[ -f Dockerfile ] || {
  echo "NG: no Dockerfile in $dir" >&2
  exit 2
}
[ -f .dockerignore ] || {
  echo "NG: no .dockerignore in $dir" >&2
  exit 2
}

# The file list of the build context (what docker would see before applying .dockerignore)
files=$(mktemp)
trap 'rm -f "$files"' EXIT
find . -path ./.git -prune -o \( -type f -o -type l \) -print | sed 's|^\./||' >"$files"

awk -v FILES="$files" '
function clean(p) {
  sub(/^\/+/, "", p)
  while (substr(p, 1, 2) == "./") p = substr(p, 3)
  sub(/\/+$/, "", p)
  if (p == "") p = "."
  return p
}
# glob -> anchored ERE where * and ? never match "/"
function glob2re(g,   i, c, n, re, inb) {
  re = "^"; n = length(g); inb = 0
  for (i = 1; i <= n; i++) {
    c = substr(g, i, 1)
    if (inb) {
      if (c == "]") { inb = 0; re = re "]" } else if (c == "\\") { re = re "\\\\" } else { re = re c }
      continue
    }
    if (c == "*") re = re "[^/]*"
    else if (c == "?") re = re "[^/]"
    else if (c == "[") {
      inb = 1; re = re "["
      if (substr(g, i + 1, 1) == "!" || substr(g, i + 1, 1) == "^") { re = re "^"; i++ }
    }
    else if (c ~ /[.+(){}|^$\\]/) re = re "\\" c
    else re = re c
  }
  return re "$"
}
function parent(p) {
  if (index(p, "/") == 0) return ""
  sub(/\/[^\/]*$/, "", p)
  return p
}
# Does the file reach the build context? Last matching rule wins
function sent(name,   i, p, s) {
  s = 1
  for (i = 1; i <= nrules; i++) {
    for (p = name; p != ""; p = parent(p)) {
      if (p ~ rre[i]) { s = rinc[i]; break }
    }
  }
  return s
}
function covered(name, src) {
  if (src == ".") return 1
  return (name ~ glob2re(src)) || index(name, src "/") == 1
}
function ng(msg) { print "NG: " msg > "/dev/stderr"; bad = 1 }

FILENAME == ".dockerignore" {
  line = $0
  gsub(/^[ \t]+|[ \t\r]+$/, "", line)
  if (line == "" || substr(line, 1, 1) == "#") next
  inc = 0
  if (substr(line, 1, 1) == "!") { inc = 1; line = substr(line, 2) }
  if (index(line, "**")) { ng(".dockerignore: \"" line "\": ** is not supported by this check"); next }
  nrules++; rinc[nrules] = inc; rre[nrules] = glob2re(clean(line))
  next
}
FILENAME == "Dockerfile" {
  # Join continuation lines
  if (cont != "") { $0 = cont " " $0; cont = "" }
  if ($0 ~ /\\[ \t\r]*$/) { cont = $0; sub(/\\[ \t\r]*$/, "", cont); next }
  if (NF == 0 || substr($1, 1, 1) == "#") next
  ins = toupper($1)
  if (ins == "COPY" || ins == "ADD") {
    if (substr($2, 1, 1) == "[") { ng("JSON-form " ins " is not supported by this check: " $0); next }
    k = 2; from = 0
    while (k <= NF && substr($k, 1, 2) == "--") { if ($k ~ /^--from/) from = 1; k++ }
    if (from) next
    if (NF - k < 1) { ng("cannot read " ins ": " $0); next }
    for (; k < NF; k++) { nsrc++; srcs[nsrc] = clean($k) }
  } else if (ins == "RUN") {
    nruns++; none = 0
    for (k = 2; k <= NF && substr($k, 1, 2) == "--"; k++) if ($k == "--network=none") none = 1
    if (!none) ng("RUN must use --network=none: " $0)
  }
  next
}
END {
  while ((getline f < FILES) > 0) { nfiles++; fl[nfiles] = f }
  if (nsrc == 0) ng("no COPY found in the Dockerfile")
  if (nruns == 0) ng("no RUN found in the Dockerfile")
  for (s = 1; s <= nsrc; s++) {
    n = 0
    for (i = 1; i <= nfiles; i++) {
      if (!covered(fl[i], srcs[s])) continue
      n++
      if (!sent(fl[i])) ng("COPY " srcs[s] " uses " fl[i] ", but .dockerignore excludes it")
    }
    if (n == 0) ng("no file matches COPY " srcs[s])
  }
  for (i = 1; i <= nfiles; i++) {
    if (!sent(fl[i])) continue
    used = 0
    for (s = 1; s <= nsrc; s++) if (covered(fl[i], srcs[s])) used = 1
    if (!used) ng(fl[i] " passes .dockerignore but no COPY uses it (do not send extra files)")
  }
  split(".env .env.local .env.production secrets/token deploy.key id_ed25519 id_rsa dev/x.pem config/credentials.json", secret, " ")
  for (i in secret) if (sent(secret[i])) ng(secret[i] " would pass .dockerignore")
  exit bad
}
' .dockerignore Dockerfile
echo "OK: .dockerignore and the Dockerfile agree"
