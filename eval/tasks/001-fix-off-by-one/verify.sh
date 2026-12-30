#!/usr/bin/env bash
set -e
python3 -c "from calc import sum_from_one; assert sum_from_one([1,2,3]) == 6; assert sum_from_one([]) == 0"
