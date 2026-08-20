#!/bin/bash
cd "/Users/dylankiesling/CashCat Strat"
lsof -ti:8787 | xargs kill -9 2>/dev/null
pkill -9 -f "python3 server.py" 2>/dev/null
sleep 1
nohup /usr/bin/python3 server.py > data/ui.log 2>&1 &
sleep 3
n=$(lsof -ti:8787 | wc -l | tr -d ' ')
echo "Vault running on http://localhost:8787  ($n process)"
