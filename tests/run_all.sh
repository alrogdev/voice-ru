#!/usr/bin/env bash
# Быстрые проверки перед деплоем админки. Падает на первой красной.
#
#   bash tests/run_all.sh
#
# 1. tests/check_prompt_sync.py   — /prompt совпадает с docs/AGENT-BRIEF.md
# 2. tests/check_public_safety.py — в публичном репозитории нет адресов и секретов
set -euo pipefail
cd "$(dirname "$0")/.."

python3 tests/check_prompt_sync.py
python3 tests/check_public_safety.py

echo "ok: все проверки прошли"
