#!/usr/bin/env bash
set -e
python3 -c "from valid import check_age; assert check_age(0); assert check_age(120); assert not check_age(-1); assert not check_age(121)"
