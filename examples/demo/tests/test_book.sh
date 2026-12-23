#!/usr/bin/env bash
set -u
fail() { echo "FAIL: $1"; exit 1; }
rc() { bash book.sh "$@" >/dev/null; echo $?; }

[ "$(rc 2 5)" = 0 ] || fail "a booking that fits"
[ "$(rc 5 5)" = 0 ] || fail "a booking of the last seats"
[ "$(rc 6 5)" = 1 ] || fail "too many seats"
[ "$(rc 0 5)" = 2 ] || fail "zero seats"
