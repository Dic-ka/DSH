#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
[ -f config.json ] || cp config.example.json config.json
echo "Companion starting: http://127.0.0.1:7861/"
exec python3 app.py
