#!/usr/bin/env bash
set -e
test -f test_utils.py
grep -q "def test_" test_utils.py
python3 -c "from utils import is_even; assert is_even(2) and not is_even(3)"
