#!/usr/bin/env bash
set -e
grep -q "TAX_RATE" price.py
python3 -c "from price import with_tax,with_discount; assert abs(with_tax(100)-110)<1e-9; assert abs(with_discount(100)-100)<1e-9"
