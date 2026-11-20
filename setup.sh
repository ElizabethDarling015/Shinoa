#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────
# Первый запуск Шиноа на чистой машине:
#   1. проверка Python (нужен 3.10+) и модуля venv,
#   2. venv + зависимости из requirements.txt,
#   3. мастер настройки (tools/setup_wizard.py): по шагам спрашивает токен,
#      твой Telegram ID, часовой пояс и необязательные модули, пишет .env,
#   4. запуск: systemd-сервис или прямо в терминале.
#
# Запуск:  ./setup.sh
# Повторно — безопасно: venv переиспользуется, текущий .env предлагается
# оставить или пройти настройку заново с его значениями по умолчанию.
# Другой python:  PYTHON=python3.12 ./setup.sh
# ──────────────────────────────────────────────────────────
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"

say()  { printf '\033[1;36m━━ %s ━━\033[0m\n' "$*"; }
ok()   { printf '\033[32m✅ %s\033[0m\n' "$*"; }
fail() { printf '\033[31m❌ %s\033[0m\n' "$*" >&2; exit 1; }

PYTHON="${PYTHON:-python3}"

say "Python"
command -v "$PYTHON" >/dev/null 2>&1 || fail "Не найден $PYTHON. Установи: sudo apt install python3 python3-venv"
if ! "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    fail "Нужен Python 3.10 или новее, а $PYTHON — $("$PYTHON" -V 2>&1). Поставь новее и запусти: PYTHON=python3.12 ./setup.sh"
fi
ok "$("$PYTHON" -V)"

say "Виртуальное окружение (venv)"
if [ -x venv/bin/python ] && venv/bin/python -c 'import sys' 2>/dev/null; then
    ok "venv уже есть — использую его"
else
    rm -rf venv
    if ! "$PYTHON" -m venv venv; then
        rm -rf venv
        PYV="$("$PYTHON" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
        fail "Не удалось создать venv. На Debian/Ubuntu: sudo apt install python${PYV}-venv — и запусти ./setup.sh снова"
    fi
    ok "venv создан"
fi

say "Зависимости"
venv/bin/python -m pip install --quiet --upgrade pip
venv/bin/python -m pip install --quiet -r requirements.txt
ok "Установлены из requirements.txt"

# Мастер сам запускает бота (exec) — дальше этот скрипт не продолжается
exec venv/bin/python tools/setup_wizard.py
