#!/bin/bash
# verify-mirror.sh -- is everything running on this host actually in the scaffold repo?
#
#   bash tools/verify-mirror.sh            # from any clone; exit 0 = mirrored, 1 = something is not
#
# Names and paths are data: section 3's live-file → source-file pairs come from
# tools/verify-mirror.pairs (one "LIVE SOURCE" per line, # comments), or $PAIRS. A line
# "@render DIR RENDERER" marks DIR as build output: its pairs are compared against a fresh
# render, never against what DIR holds. The deploy checkout is $DEPLOY (default /opt/flock),
# the served tree $SRV (default /srv/portal).
#
# Protocol this tool closes: every deploy block handed to
# the operator ends with this script, the operator pastes its output back, and the sender
# verifies from their own seat before the next block. "RESULT: fully mirrored" is the receipt.
#
# Three questions, in the order they can bite:
#   1. Is my working clone fully pushed?          (work that exists only here)
#   2. Is the deploy checkout a faithful mirror?  (changes made in /opt that never came back)
#   3. Does what is RUNNING match the checkout?   (deployed artifacts drifting from source)
#
# "Behind" is not "diverged": a deploy checkout sitting on an older commit is normal
# between deploys. Local commits or local modifications in a deploy tree are not -- that
# is work living somewhere the forge has never seen.
set -u
repo=$(cd "$(dirname "$0")/.." && pwd)
DEPLOY=${DEPLOY:-/opt/flock}
SRV=${SRV:-/srv/portal}
g() { GIT_TERMINAL_PROMPT=0 git -c safe.directory="$1" -C "$1" "${@:2}" 2>/dev/null; }   # never stop to ask for a login: a remote that wants one reads as "freshness unknown"
bad=0; warn=0

same=no
if [ "$(cd "$repo" && pwd -P)" = "$(cd "$DEPLOY" 2>/dev/null && pwd -P)" ]; then same=yes; fi
if [ "$same" = yes ]; then
  echo "NOTE run from the deploy checkout itself, so sections 1 and 2 are the same tree."
  echo "     That still answers the question -- nothing here diverges from the forge -- but it"
  echo "     cannot see an authoring clone elsewhere. Run it from your authoring clone to check that too."
fi
echo "1. working clone  $repo"
g "$repo" fetch -q origin
un=$(g "$repo" status --porcelain | wc -l)
up=$(g "$repo" log origin/main..HEAD --oneline | wc -l)
[ "$un" = 0 ] && echo "   OK   no uncommitted changes" || { echo "   HOLD $un uncommitted change(s) -- not in the forge"; bad=1; }
[ "$up" = 0 ] && echo "   OK   no unpushed commits"    || { echo "   HOLD $up unpushed commit(s) -- not in the forge"; bad=1; }

echo "2. deploy checkout  $DEPLOY"
if [ -d "$DEPLOY/.git" ]; then
  # The fetch needs write access to $DEPLOY/.git (FETCH_HEAD); an unprivileged run cannot,
  # and g() hides the error. So "behind" is measured against the forge's tip read with
  # ls-remote (read-only, works for anyone with the credential), never against a stale
  # origin/main: before 2026-09-25 a non-root run compared against the LAST ROOT FETCH and
  # printed "OK up to date" for a checkout that was really behind (found in review, 2026-09-25).
  fetched=yes; g "$DEPLOY" fetch -q origin || fetched=no
  dm=$(g "$DEPLOY" status --porcelain | wc -l)
  dc=$(g "$DEPLOY" log origin/main..HEAD --oneline | wc -l)
  tip=$(g "$DEPLOY" ls-remote origin refs/heads/main | cut -f1)
  [ "$dm" = 0 ] && echo "   OK   no local modifications" || { echo "   HOLD $dm local modification(s) -- edited in place, never committed"; bad=1; }
  [ "$dc" = 0 ] && echo "   OK   no local commits"       || { echo "   HOLD $dc local commit(s) -- committed here, never pushed"; bad=1; }
  if [ -z "$tip" ]; then echo "   NOTE could not read the forge's main (no credential or no network) -- freshness unknown, run as root to be sure"; warn=1
  elif ! behind=$(g "$DEPLOY" rev-list --count "HEAD..$tip"); then echo "   NOTE forge tip $tip is not in this checkout's objects (fetched: $fetched) -- behind by an unknown count, pull to catch up"; warn=1
  elif [ "${behind:-0}" = 0 ]; then echo "   OK   up to date with the forge ($tip)"
  else echo "   NOTE $behind commit(s) behind the forge -- normal between deploys, pull to catch up"; warn=1; fi
else
  echo "   SKIP $DEPLOY is not a git checkout"
fi

echo "3. what is running vs the checkout"
src=$DEPLOY; [ -d "$DEPLOY/.git" ] || src=$repo
PAIRS=${PAIRS:-$repo/tools/verify-mirror.pairs}
if [ ! -r "$PAIRS" ]; then echo "   HOLD pairs list $PAIRS is missing or unreadable -- section 3 cannot run"; bad=1; fi
npairs=0
# Two passes. The label printed per pair is the basename, which is ambiguous once two
# installed files share one (two units' drop-ins are both 10-something.conf): a DIFFERS
# against a bare name then names neither file. So every basename that occurs more than once
# in the pairs list is printed as parent/basename, and the column is as wide as the widest label.
lives=(); rels=(); labels=(); width=0; rdirs=(); rcmds=()
while read -r live rel extra _; do
  case "$live" in ''|'#'*) continue;; esac
  if [ "$live" = "@render" ]; then
    # both paths stay inside the scratch copy: DIR is removed there with rm -rf, so an absolute
    # path or a .. segment is refused here rather than trusted
    rel=${rel%/}
    if [ -z "$rel" ] || [ -z "$extra" ]; then echo "   HOLD malformed line in $PAIRS: '@render' wants a build directory and a renderer"; bad=1
    else case "/$rel/ /$extra/" in
      *//*|*/../*|*/./*) echo "   HOLD malformed line in $PAIRS: '@render $rel $extra' -- both paths must be relative, with no . or .. segment"; bad=1;;
      *) rdirs+=("$rel"); rcmds+=("$extra");;
    esac; fi
    continue
  fi
  [ -n "$rel" ] || { echo "   HOLD malformed line in $PAIRS: '$live' has no source path"; bad=1; continue; }
  live=${live//\$SRV/$SRV}   # only $SRV is expanded; nothing else in the line is interpreted
  lives+=("$live"); rels+=("$rel")
done < <(grep -v '^$' "$PAIRS" 2>/dev/null)
# Build output is never committed, so whatever a build directory in the checkout last held says
# nothing about the source: it goes stale the first time someone renders and deploys from another
# tree. A pairs line "@render DIR RENDERER" compares the pairs under DIR against a fresh render
# instead. The checkout (without .git) is copied to a private scratch directory, DIR is emptied
# there, and RENDERER (a path in the checkout) runs on the copy and must write DIR again. The
# checkout itself is never written; the scratch directory goes when the script exits.
rroot=()
if [ ${#rdirs[@]} -gt 0 ]; then
  rtop=$(mktemp -d) || { echo "   HOLD mktemp failed -- cannot render"; bad=1; rtop=""; }
  [ -z "$rtop" ] || trap 'rm -rf "${rtop:?}"' EXIT
  k=0
  while [ $k -lt ${#rdirs[@]} ]; do
    d=${rdirs[$k]}; c=${rcmds[$k]}; rroot+=(""); k=$((k+1))
    [ -n "$rtop" ] || continue
    r=$rtop/$k; mkdir -p "$r"
    if ! ( set -o pipefail; tar -C "$src" --exclude=./.git -cf - . | tar -C "$r" -xf - ) 2>/dev/null; then
      echo "   HOLD could not copy $src to render $d"; bad=1
    # a clean environment: only the checkout and its own config decide the render, never
    # whatever the caller happens to have exported (a stray TTYD= would read as a false DIFFERS)
    elif rm -rf "${r:?}/${d:?}" && [ -f "$r/$c" ] && env -i PATH="$PATH" HOME="$HOME" bash "$r/$c" >"$r.log" 2>&1 && [ -d "$r/$d" ]; then
      rroot[$((k-1))]=$r
    else
      echo "   HOLD could not render $d with $c as $(id -un): $(tail -n 1 "$r.log" 2>/dev/null)"; bad=1
    fi
  done
fi
for live in "${lives[@]}"; do
  b=$(basename "$live"); n=0
  for o in "${lives[@]}"; do [ "$(basename "$o")" = "$b" ] && n=$((n+1)); done
  [ "$n" -gt 1 ] && b="$(basename "$(dirname "$live")")/$b"
  labels+=("$b"); [ ${#b} -le $width ] || width=${#b}
done
i=0
while [ $i -lt ${#lives[@]} ]; do
  live=${lives[$i]}; rel=${rels[$i]}; label=${labels[$i]}; i=$((i+1))
  want=$src/$rel; how="the checkout"; rendered=no; npairs=$((npairs+1))
  k=0
  while [ $k -lt ${#rdirs[@]} ]; do
    case "$rel" in "${rdirs[$k]}"/*) rendered=yes; how="a fresh render of the checkout"; want=${rroot[$k]:+${rroot[$k]}/$rel};; esac
    k=$((k+1))
  done
  printf '   %-*s ' "$width" "$label"
  if [ ! -e "$live" ]; then echo "NOTE not installed -- listed in the pairs file but absent on this host (deleted, or never deployed?)"; warn=1
  elif [ -z "$want" ]; then echo "HOLD not compared -- its render failed (above)"; bad=1
  elif [ ! -e "$want" ] && [ "$rendered" = yes ]; then echo "HOLD the render did not produce $rel -- the pairs line or the renderer is wrong"; bad=1
  elif [ ! -e "$want" ]; then echo "NOTE no counterpart at $rel in the checkout (not rendered yet?)"; warn=1
  elif [ ! -r "$live" ] || [ ! -r "$want" ]; then echo "HOLD cannot read it as $(id -un) -- run as root to compare"; bad=1
  elif cmp -s "$live" "$want"; then echo "matches $how"
  else echo "DIFFERS from $how -- redeploy, or find out who edited it"; bad=1; fi
done
[ "$npairs" != 0 ] || { echo "   HOLD no pairs listed in $PAIRS -- a green section 3 with nothing compared is not a result"; bad=1; }

echo
if [ "$bad" != 0 ]; then echo "RESULT: something is NOT mirrored. Lines marked HOLD or DIFFERS are work the forge cannot see."; exit 1; fi
[ "$warn" != 0 ] && echo "RESULT: mirrored. Notes above are ordinary lag, not drift." || echo "RESULT: fully mirrored -- repo, deploy checkout and running artifacts all agree."
exit 0
