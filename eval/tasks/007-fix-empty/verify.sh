#!/usr/bin/env bash
set -e
python3 -c "from stats import average; assert average([])==0; assert average([2,4])==3"
