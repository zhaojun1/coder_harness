#!/usr/bin/env bash
set -e
python3 -c "from greet import greet; assert greet('bob')=='Hi bob'; assert greet('bob', upper=True)=='HI BOB'"
