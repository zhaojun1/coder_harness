#!/usr/bin/env bash
set -e
test -f answer.txt
grep -qx "bad-host" answer.txt
