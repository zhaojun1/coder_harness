#!/usr/bin/env bash
set -e
python3 -c "from text import normalize,slug; assert normalize('  AB ')=='ab'; assert slug(' A B ')=='a-b'; assert sum(1 for l in open('text.py') if '.strip().lower()' in l)<=1"
