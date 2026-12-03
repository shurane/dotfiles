#!/bin/bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=backup-sync-lib.sh
source "$script_dir/backup-sync-lib.sh"

tmpdir="$(mktemp -d)"
cleanup() {
  rm -rf "$tmpdir"
}
trap cleanup EXIT

fail() {
  printf 'FAIL: %s\n' "$*" >&2
  exit 1
}

assert_eq() {
  local expected="$1"
  local actual="$2"
  local message="$3"
  if [[ "$actual" != "$expected" ]]; then
    printf 'FAIL: %s\nexpected: %q\nactual:   %q\n' "$message" "$expected" "$actual" >&2
    exit 1
  fi
}

cat >"$tmpdir/excludes" <<'EXCLUDES'
# comments and blank lines are ignored
/home/*/.cache/***
/var/cache/***
*.mp4
*.tar.gz
*.qcow2
relative/path/***
EXCLUDES

regex="$(backup_sync_extension_regex "$tmpdir/excludes")"
assert_eq '.*\.(mp4|tar\.gz|qcow2)' "$regex" 'extension regex is derived from *.ext patterns'

mkdir -p "$tmpdir/regex"
printf video >"$tmpdir/regex/clip.mp4"
printf disk >"$tmpdir/regex/image.qcow2"
printf text >"$tmpdir/regex/note.txt"
regex_matches="$(find "$tmpdir/regex" -regextype posix-extended -type f -iregex "$regex" -printf '%f\n' | sort)"
assert_eq $'clip.mp4\nimage.qcow2' "$regex_matches" 'extension regex works with find posix-extended'

patterns="$(backup_sync_summary_patterns "$tmpdir/excludes")"
assert_eq $'/home/*/.cache\n/var/cache' "$patterns" 'summary patterns are derived from absolute /*** excludes only'

mkdir -p "$tmpdir/home/alice/.cache/pip" "$tmpdir/var/cache/apt" "$tmpdir/My Photos/cache" "$tmpdir/other"
printf x >"$tmpdir/home/alice/.cache/pip/a"
printf y >"$tmpdir/var/cache/apt/b"
printf z >"$tmpdir/My Photos/cache/c"
cat >"$tmpdir/excludes-local" <<EXCLUDES
$tmpdir/home/*/.cache/***
$tmpdir/var/cache/***
$tmpdir/My Photos/cache/***
*.mp4
EXCLUDES

backup_sync_write_static_summary "$tmpdir/excludes-local" "$tmpdir/summary"
grep -F "  $tmpdir/home/alice/.cache" "$tmpdir/summary" >/dev/null || fail 'home cache summary missing'
grep -F "  $tmpdir/var/cache" "$tmpdir/summary" >/dev/null || fail 'var cache summary missing'
grep -F "  $tmpdir/My Photos/cache" "$tmpdir/summary" >/dev/null || fail 'path with spaces summary missing'
grep -F 'files: 1' "$tmpdir/summary" >/dev/null || fail 'file count missing from summary'
grep -F 'top-level entries:' "$tmpdir/summary" >/dev/null || fail 'top-level entries missing from summary'

lock_path="$tmpdir/backup.lock"
holder_ready="$tmpdir/holder-ready"
holder_cleanup="$tmpdir/holder-cleanup"
bash -c 'source "$1"; backup_sync_acquire_lock "$2"; touch "$3"; trap '\''touch "$4"; sleep 0.3'\'' EXIT; sleep 0.1' _ "$script_dir/backup-sync-lib.sh" "$lock_path" "$holder_ready" "$holder_cleanup" &
holder_pid=$!
for _ in {1..50}; do
  [[ -e "$holder_ready" ]] && break
  sleep 0.01
done
[[ -e "$holder_ready" ]] || fail 'lock holder did not start'
for _ in {1..50}; do
  [[ -e "$holder_cleanup" ]] && break
  sleep 0.01
done
[[ -e "$holder_cleanup" ]] || fail 'lock holder did not enter simulated cleanup'
bash -c 'source "$1"; backup_sync_acquire_lock "$2"' _ "$script_dir/backup-sync-lib.sh" "$lock_path" && fail 'lock must remain held during cleanup'
wait "$holder_pid"
[[ -e "$holder_cleanup" ]] || fail 'simulated cleanup did not run while holder owned lock'
bash -c 'source "$1"; backup_sync_acquire_lock "$2"' _ "$script_dir/backup-sync-lib.sh" "$lock_path" || fail 'lock should be available after holder cleanup'

printf 'backup-sync tests passed\n'
