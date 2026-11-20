"""
Мастер первоначальной настройки Шиноа (запускается из setup.sh).

По шагам спрашивает в терминале всё, что нужно боту, проверяет ответы
(токен — у Telegram, ID — можно определить автоматически), записывает .env
рядом с bot.py и запускает бота: как systemd-сервис или прямо в терминале.

Повторный запуск безопасен: если .env уже есть, текущие значения
подставляются по умолчанию (Enter — оставить как есть), старый файл
сохраняется в .env.bak-<дата>.

Только стандартная библиотека + pytz (ставится из requirements.txt).
"""

import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"
VENV_PYTHON = ROOT / "venv" / "bin" / "python"
SERVICE_NAME = "shinoa"
HTTP_TIMEOUT = 15

# Порядок ключей в .env и подписи к ним
KNOWN_KEYS = [
    ("BOT_TOKEN", "Токен бота от @BotFather"),
    ("ALLOWED_USERS", "Telegram ID тех, кому можно пользоваться ботом (через запятую)"),
    ("TIMEZONE", "Часовой пояс бота: ночной бэкап, расписания"),
    ("DB_PATH", "Путь к базе (относительно папки бота)"),
    ("WEATHER_API_KEY", "Ключ OpenWeatherMap — погода в сводке"),
    ("HOST_IP_URL", "Адрес, отдающий JSON {\"wan\": \"...\"} — кнопка «Мой IP»"),
    ("TELETHON_API_ID", "Наблюдение: api_id с my.telegram.org"),
    ("TELETHON_API_HASH", "Наблюдение: api_hash с my.telegram.org"),
    ("PLAYEROK_PYTHON", "Парсер Playerok: python его venv"),
    ("PLAYEROK_ENTRY", "Парсер Playerok: main.py"),
    ("PLAYEROK_CWD", "Парсер Playerok: папка проекта"),
]

# ──────────────────────────────────────────────────────────
# Вывод и ввод
# ──────────────────────────────────────────────────────────

_COLOR = sys.stdout.isatty()


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def title(text: str) -> None:
    print()
    print(_c("1;36", f"━━ {text} ━━"))


def info(text: str) -> None:
    print(_c("2", text))


def ok(text: str) -> None:
    print(_c("32", f"✅ {text}"))


def warn(text: str) -> None:
    print(_c("33", f"⚠️  {text}"))


def err(text: str) -> None:
    print(_c("31", f"❌ {text}"))


def ask(prompt: str, default: str | None = None, secret: bool = False) -> str:
    """Строка ввода. Enter — значение по умолчанию (если есть)."""
    shown = ""
    if default:
        shown = f" [{_mask(default) if secret else default}]"
    full = f"{prompt}{shown}: "
    while True:
        try:
            value = getpass.getpass(full) if secret else input(full)
        except EOFError:
            print()
            sys.exit("Ввод прерван.")
        value = value.strip()
        if value:
            return value
        if default is not None:
            return default


def ask_yes(prompt: str, default: bool) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        try:
            value = input(f"{prompt} [{hint}]: ").strip().lower()
        except EOFError:
            print()
            sys.exit("Ввод прерван.")
        if not value:
            return default
        if value in ("y", "yes", "д", "да"):
            return True
        if value in ("n", "no", "н", "нет"):
            return False


def ask_choice(prompt: str, options: list[str], default: int = 1) -> int:
    for i, option in enumerate(options, 1):
        print(f"  {i}) {option}")
    while True:
        value = ask(prompt, str(default))
        if value.isdigit() and 1 <= int(value) <= len(options):
            return int(value)


def _mask(value: str) -> str:
    if len(value) <= 8:
        return "•" * len(value)
    return f"{value[:4]}…{value[-4:]}"


# ──────────────────────────────────────────────────────────
# .env
# ──────────────────────────────────────────────────────────

def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def write_env(path: Path, values: dict[str, str]) -> None:
    lines = [
        "# Настройки Шиноа. Создано tools/setup_wizard.py "
        f"{datetime.now():%Y-%m-%d %H:%M}.",
        "# Повторная настройка: ./setup.sh",
        "",
    ]
    known = {k for k, _ in KNOWN_KEYS}
    for key, label in KNOWN_KEYS:
        if values.get(key):
            lines += [f"# {label}", f"{key}={values[key]}", ""]
    extra = {k: v for k, v in values.items() if k not in known and v}
    if extra:
        lines.append("# Прочие настройки (сохранены из прежнего .env)")
        lines += [f"{k}={v}" for k, v in extra.items()]
        lines.append("")

    if path.exists():
        backup = path.with_name(f".env.bak-{datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(path, backup)
        os.chmod(backup, 0o600)
        info(f"Прежний .env сохранён в {backup.name}")
    path.write_text("\n".join(lines), encoding="utf-8")
    os.chmod(path, 0o600)  # там токен — читать только владельцу


# ──────────────────────────────────────────────────────────
# Telegram Bot API
# ──────────────────────────────────────────────────────────

class NetworkError(Exception):
    pass


def tg_call(token: str, method: str, **params) -> dict:
    """Запрос к Bot API. → JSON-ответ (в т.ч. ok=false). NetworkError — нет связи."""
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params).encode() if params else None
    try:
        with urllib.request.urlopen(url, data=data, timeout=HTTP_TIMEOUT + params.get("timeout", 0)) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        try:
            return json.load(e)
        except ValueError:
            return {"ok": False, "error_code": e.code, "description": str(e)}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise NetworkError(str(e)) from e


# ──────────────────────────────────────────────────────────
# Шаги
# ──────────────────────────────────────────────────────────

TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")


def step_token(current: dict) -> tuple[str, str | None]:
    """→ (токен, @username бота или None, если проверить не удалось)."""
    title("Шаг 1. Токен бота")
    info("Создай бота у @BotFather (/newbot) и скопируй токен вида 123456789:AAE...")
    info("Ввод скрыт — вставь токен и нажми Enter.")
    while True:
        token = ask("Токен", current.get("BOT_TOKEN"), secret=True)
        if not TOKEN_RE.match(token):
            err("Не похоже на токен: должно быть «цифры:буквы» (например 123456789:AAE…).")
            continue
        try:
            resp = tg_call(token, "getMe")
        except NetworkError as e:
            warn(f"Не удалось связаться с api.telegram.org: {e}")
            if ask_yes("Сохранить токен без проверки?", True):
                return token, None
            continue
        if resp.get("ok"):
            username = resp["result"].get("username")
            ok(f"Токен рабочий: бот @{username}")
            return token, username
        err(f"Telegram не принял токен: {resp.get('description', resp)}")


def _detect_user_ids(token: str, username: str | None) -> list[tuple[int, str]]:
    """Ждёт сообщения боту и возвращает [(id, имя), ...] написавших."""
    target = f"@{username}" if username else "своему боту"
    print()
    print(f"Открой в Telegram {target} и отправь ему любое сообщение (например /start).")
    info("Жду до 2 минут… (Ctrl+C — ввести ID вручную)")
    found: dict[int, str] = {}
    offset = None
    deadline = time.time() + 120
    try:
        while time.time() < deadline and not found:
            params = {"timeout": 20, "allowed_updates": json.dumps(["message"])}
            if offset is not None:
                params["offset"] = offset
            resp = tg_call(token, "getUpdates", **params)
            if not resp.get("ok"):
                if resp.get("error_code") == 409:
                    err("Этот бот уже запущен где-то ещё (или у него вебхук) — "
                        "определить ID автоматически не получится.")
                else:
                    err(f"Telegram: {resp.get('description', resp)}")
                return []
            for update in resp["result"]:
                offset = update["update_id"] + 1
                user = (update.get("message") or {}).get("from")
                if user and not user.get("is_bot"):
                    name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x)
                    if user.get("username"):
                        name += f" (@{user['username']})"
                    found[user["id"]] = name
    except KeyboardInterrupt:
        print()
        return []
    except NetworkError as e:
        warn(f"Нет связи с Telegram: {e}")
        return []
    if offset is not None:
        # подтверждаем полученные сообщения, чтобы бот после запуска не
        # отвечал на них повторно
        try:
            tg_call(token, "getUpdates", offset=offset, timeout=0)
        except NetworkError:
            pass
    if not found:
        warn("Сообщений не пришло.")
    return list(found.items())


def step_users(current: dict, token: str, username: str | None) -> str:
    title("Шаг 2. Кто может пользоваться ботом")
    info("Бот отвечает только этим Telegram ID. Пустой список = доступ закрыт всем, включая тебя.")
    default = current.get("ALLOWED_USERS")
    if default:
        info(f"Сейчас: {default}")
    while True:
        prompt = "Telegram ID через запятую (Enter — определить автоматически)"
        if default:
            prompt = "Telegram ID через запятую (Enter — оставить, «auto» — определить автоматически)"
        try:
            raw = input(f"{prompt}: ").strip()
        except EOFError:
            sys.exit("Ввод прерван.")
        if not raw and default:
            return default
        if not raw or raw.lower() == "auto":
            users = _detect_user_ids(token, username)
            for uid, name in users:
                if ask_yes(f"Пришло сообщение от {name}, ID {uid}. Это ты?", True):
                    ok(f"ID {uid} добавлен")
                    return str(uid)
            info("Узнать свой ID можно у @userinfobot, затем введи его здесь.")
            continue
        ids = [x.strip() for x in raw.split(",") if x.strip()]
        if ids and all(re.fullmatch(r"\d{4,}", x) for x in ids):
            return ",".join(ids)
        err("Нужны числа через запятую, например 123456789 или 123456789,987654321.")


def step_timezone(current: dict) -> str:
    title("Шаг 3. Часовой пояс")
    info("Нужен в формате базы tz: Asia/Yekaterinburg, Europe/Moscow, Asia/Novosibirsk…")
    info("Личный пояс для заметок и сводки потом можно поменять в «⚙️ Настройках» бота.")
    import pytz
    while True:
        tz = ask("Часовой пояс", current.get("TIMEZONE") or "Asia/Yekaterinburg")
        if tz in pytz.all_timezones_set:
            return tz
        matches = [z for z in pytz.common_timezones if tz.lower() in z.lower()][:8]
        err("Такого пояса нет." + (f" Может, один из: {', '.join(matches)}" if matches else ""))


def step_weather(current: dict) -> str | None:
    title("Шаг 4. Погода (необязательно)")
    info("Ключ OpenWeatherMap: openweathermap.org → API keys. Без него сводка будет без погоды.")
    default = current.get("WEATHER_API_KEY")
    if not ask_yes("Подключить погоду?", bool(default)):
        return None
    while True:
        key = ask("Ключ OpenWeatherMap", default, secret=True)
        url = ("https://api.openweathermap.org/data/2.5/weather?"
               + urllib.parse.urlencode({"q": "Moscow", "appid": key}))
        try:
            with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT):
                ok("Ключ рабочий")
                return key
        except urllib.error.HTTPError as e:
            if e.code == 401:
                err("OpenWeatherMap не принял ключ (новые ключи начинают работать через 10–60 минут).")
                if ask_yes("Всё равно сохранить?", False):
                    return key
                continue
            warn(f"Проверить ключ не удалось: HTTP {e.code}. Сохраняю как есть.")
            return key
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            warn(f"Проверить ключ не удалось (нет связи: {e}). Сохраняю как есть.")
            return key


def step_host_ip(current: dict) -> str | None:
    title("Шаг 5. «Мой IP» (необязательно)")
    info("Адрес в домашней сети, который отдаёт JSON вида {\"wan\": \"1.2.3.4\"} — например, "
         "скрипт на роутере. Без него кнопка покажет только локальные адреса.")
    default = current.get("HOST_IP_URL")
    if not ask_yes("Указать адрес?", bool(default)):
        return None
    while True:
        url = ask("URL (http://…)", default)
        if re.match(r"^https?://", url):
            return url
        err("Адрес должен начинаться с http:// или https://")


def step_telethon(current: dict) -> dict[str, str]:
    title("Шаг 6. «👁 Наблюдение» (необязательно)")
    info("Нужны api_id и api_hash с my.telegram.org → API development tools. "
         "Вход в аккаунт потом делается в самом боте.")
    has = bool(current.get("TELETHON_API_ID"))
    if not ask_yes("Настроить Наблюдение?", has):
        return {}
    while True:
        api_id = ask("api_id", current.get("TELETHON_API_ID"))
        if api_id.isdigit():
            break
        err("api_id — это число.")
    while True:
        api_hash = ask("api_hash", current.get("TELETHON_API_HASH"), secret=True)
        if re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
            break
        err("api_hash — 32 символа 0-9 и a-f.")
    return {"TELETHON_API_ID": api_id, "TELETHON_API_HASH": api_hash}


def step_playerok(current: dict) -> dict[str, str]:
    title("Шаг 7. Парсер Playerok (необязательно)")
    info("Если парсер Playerok установлен на этой машине — укажи, где он лежит.")
    has = bool(current.get("PLAYEROK_CWD"))
    if not ask_yes("Подключить парсер Playerok?", has):
        return {}
    while True:
        cwd = Path(ask("Папка проекта парсера", current.get("PLAYEROK_CWD"))).expanduser()
        if cwd.is_dir():
            break
        err(f"Папки {cwd} нет.")
    guess_python = current.get("PLAYEROK_PYTHON") or str(cwd / "venv" / "bin" / "python")
    while True:
        python = Path(ask("Python его venv", guess_python)).expanduser()
        if python.is_file() and os.access(python, os.X_OK):
            break
        err(f"{python} не найден или не запускается.")
    guess_entry = current.get("PLAYEROK_ENTRY") or str(cwd / "main.py")
    while True:
        entry = Path(ask("Файл запуска (main.py)", guess_entry)).expanduser()
        if entry.is_file():
            break
        err(f"Файла {entry} нет.")
    return {"PLAYEROK_CWD": str(cwd), "PLAYEROK_PYTHON": str(python), "PLAYEROK_ENTRY": str(entry)}


# ──────────────────────────────────────────────────────────
# Запуск
# ──────────────────────────────────────────────────────────

def _has_systemd() -> bool:
    return Path("/run/systemd/system").is_dir() and shutil.which("systemctl") is not None


def _sudo() -> list[str]:
    return [] if os.geteuid() == 0 else ["sudo"]


# Сервисы VPN/прокси, после которых стоит запускать Шиноа (иначе при
# загрузке машины бот может стартовать раньше туннеля и не достучаться
# до api.telegram.org)
VPN_UNIT_RE = re.compile(
    r"^(sing-box|xray|v2ray|v2raya|mihomo|clash|clash-meta|hysteria\d*|tun2socks|"
    r"amneziawg|awg-quick@.*|wg-quick@.*|openvpn.*|outline.*|shadowsocks.*|ss-local.*|"
    r"nekoray|hiddify.*|tor)\.service$"
)


def _unit_text(user: str, after: list[str]) -> str:
    venv_bin = VENV_PYTHON.parent
    return f"""[Unit]
Description=Shinoa - Telegram Reminder Bot
Wants=network-online.target
After={' '.join(['network-online.target', *after])}

[Service]
User={user}
WorkingDirectory={ROOT}
Environment="PATH={venv_bin}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
ExecStart={VENV_PYTHON} {ROOT / 'bot.py'}
Restart=always
RestartSec=10
KillMode=process
TimeoutStopSec=15

[Install]
WantedBy=multi-user.target
"""


def _unit_normalized(text: str) -> list[str]:
    """Для сравнения юнитов: без комментариев, пустых строк и лишних пробелов."""
    return [line.strip() for line in text.splitlines()
            if line.strip() and not line.strip().startswith(("#", ";"))]


def _unit_after(text: str) -> list[str]:
    """Юниты из After= (кроме network-online.target)."""
    units = []
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "After":
            units += [u for u in value.split() if u != "network-online.target"]
    return units


def _active_vpn_units() -> list[str]:
    try:
        out = subprocess.run(
            ["systemctl", "list-units", "--type=service", "--state=active", "--no-legend", "--plain"],
            capture_output=True, text=True, timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    units = []
    for line in out.splitlines():
        name = line.split()[0] if line.split() else ""
        if VPN_UNIT_RE.match(name):
            units.append(name)
    return units


def _choose_after(old_text: str | None) -> list[str]:
    """Спрашивает, после каких VPN/прокси-сервисов запускать Шиноа."""
    previous = _unit_after(old_text) if old_text else []
    after: list[str] = []
    for unit in previous:
        if ask_yes(f"В текущем юните Шиноа запускается после {unit}. Оставить?", True):
            after.append(unit)
    for unit in _active_vpn_units():
        if unit in previous:
            continue
        if ask_yes(f"Найден активный {unit} (VPN/прокси). Запускать Шиноа после него?", True):
            after.append(unit)
    while True:
        try:
            extra = input("Ещё сервис, после которого запускать (например sing-box.service; Enter — нет): ").strip()
        except EOFError:
            sys.exit("Ввод прерван.")
        if not extra:
            return after
        if not extra.endswith((".service", ".target")):
            extra += ".service"
        if extra not in after:
            after.append(extra)


def _systemctl_paths() -> list[str]:
    paths = []
    for p in ("/usr/bin/systemctl", "/bin/systemctl"):
        if Path(p).exists() and p not in paths:
            paths.append(p)
    return paths or [shutil.which("systemctl") or "/usr/bin/systemctl"]


def _restart_allowed(user: str) -> bool:
    """
    Может ли user выполнить `sudo systemctl restart shinoa.service` без пароля.

    Смотрим список прав (sudo -l) и ищем NOPASSWD-разрешение именно на эту
    команду или на ALL. Проверка `sudo -n -l <команда>` не годится: если у
    пользователя есть хоть одно NOPASSWD-правило, она подтверждает любую
    разрешённую команду, даже ту, что на деле потребует пароль.
    """
    wanted = {f"{p} restart {SERVICE_NAME}.service" for p in _systemctl_paths()}
    if os.geteuid() == 0:
        if user == "root":
            return True
        cmd = ["sudo", "-l", "-U", user]
    else:
        # -k: не учитывать уже введённый пароль, -n: не спрашивать его
        cmd = ["sudo", "-n", "-k", "-l"]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        return False
    for line in result.stdout.splitlines():
        if "NOPASSWD:" not in line:
            continue
        allowed = [c.strip() for c in line.split("NOPASSWD:", 1)[1].split(",")]
        if any(c == "ALL" or c in wanted for c in allowed):
            return True
    return False


def setup_restart_sudo(user: str) -> None:
    """
    Кнопка перезапуска в настройках бота вызывает
    `sudo systemctl restart shinoa.service`. Без разрешения на это без пароля
    бот перезапускается в обход systemd (os.execv) — работает, но хуже.
    """
    if _restart_allowed(user):
        ok(f"Пользователю {user} уже можно перезапускать {SERVICE_NAME}.service без пароля.")
        return
    rule_path = Path(f"/etc/sudoers.d/{SERVICE_NAME}")
    commands = ", ".join(f"{p} restart {SERVICE_NAME}.service" for p in _systemctl_paths())
    rule = f"# Кнопка «Перезапуск» в настройках Шиноа\n{user} ALL=(root) NOPASSWD: {commands}\n"
    print()
    info("Кнопка «Перезапуск» в настройках бота выполняет sudo systemctl restart "
         f"{SERVICE_NAME}.service. Чтобы это работало без пароля, нужно правило:")
    print(_c("2", rule.rstrip()))
    info(f"Разрешает только перезапуск Шиноа, ничего больше. Будет записано в {rule_path}.")
    if not ask_yes("Добавить правило?", True):
        info("Без правила бот будет перезапускаться в обход systemd.")
        return
    with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as tmp:
        tmp.write(rule)
    try:
        # проверка синтаксиса до установки — битый sudoers ломает sudo целиком
        visudo = shutil.which("visudo") or "/usr/sbin/visudo"
        check = subprocess.run([*_sudo(), visudo, "-cf", tmp.name], capture_output=True, text=True)
        if check.returncode != 0:
            err(f"visudo отклонил правило, ничего не записано: {check.stdout or check.stderr}")
            return
        subprocess.run([*_sudo(), "install", "-m", "440", "-o", "root", "-g", "root",
                        tmp.name, str(rule_path)], check=True)
        ok(f"Правило добавлено: {rule_path}")
    except subprocess.CalledProcessError as e:
        err(f"Не удалось записать правило: {e}")
    finally:
        os.unlink(tmp.name)


def install_service() -> bool:
    unit_path = Path(f"/etc/systemd/system/{SERVICE_NAME}.service")
    user = os.environ.get("SUDO_USER") or getpass.getuser()
    old = unit_path.read_text(encoding="utf-8", errors="replace") if unit_path.exists() else None

    after = _choose_after(old)
    text = _unit_text(user, after)

    if old is not None:
        if _unit_normalized(old) == _unit_normalized(text):
            info(f"{unit_path} уже такой, как нужно — не трогаю.")
            text = None
        else:
            warn(f"{unit_path} уже есть и отличается от нового.")
            print(_c("2", "── сейчас ──"))
            print(_c("2", old.rstrip()))
            print(_c("2", "── будет ──"))
            print(_c("2", text.rstrip()))
            if not ask_yes("Заменить?", False):
                info("Оставляю прежний юнит.")
                text = None
    if text:
        if old is None:
            print(_c("2", text.rstrip()))
        info(f"Записываю {unit_path} (нужен sudo).")
        with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as tmp:
            tmp.write(text)
        try:
            subprocess.run([*_sudo(), "install", "-m", "644", tmp.name, str(unit_path)], check=True)
        finally:
            os.unlink(tmp.name)

    for cmd in (["systemctl", "daemon-reload"],
                ["systemctl", "enable", SERVICE_NAME],
                ["systemctl", "restart", SERVICE_NAME]):
        subprocess.run([*_sudo(), *cmd], check=True)
    time.sleep(3)
    state = subprocess.run(["systemctl", "is-active", SERVICE_NAME],
                           capture_output=True, text=True).stdout.strip()
    if state == "active":
        ok(f"Шиноа запущена как сервис {SERVICE_NAME} и будет стартовать вместе с системой.")
    else:
        err(f"Сервис не запустился (состояние: {state}). Последние строки лога:")
        subprocess.run([*_sudo(), "journalctl", "-u", SERVICE_NAME, "-n", "30", "--no-pager"])
        return False

    setup_restart_sudo(user)
    print()
    info(f"Лог:        sudo journalctl -u {SERVICE_NAME} -f")
    info(f"Перезапуск: sudo systemctl restart {SERVICE_NAME}")
    info(f"Остановка:  sudo systemctl stop {SERVICE_NAME}")
    return True


def step_launch(username: str | None) -> None:
    title("Запуск")
    options = []
    if _has_systemd():
        options.append("Установить как сервис systemd — автозапуск, работает в фоне (для сервера)")
    options += ["Запустить сейчас в этом терминале (Ctrl+C — остановить)", "Не запускать"]
    choice = options[ask_choice("Как запускаем?", options) - 1]
    where = f"@{username}" if username else "своему боту"

    if choice.startswith("Установить"):
        try:
            if install_service():
                ok(f"Готово! Напиши {where} /start в Telegram.")
        except subprocess.CalledProcessError as e:
            err(f"Не получилось: {e}")
        return
    if choice.startswith("Запустить"):
        ok(f"Запускаю… Когда в логе появится «Планировщик запущен», напиши {where} /start.")
        os.chdir(ROOT)  # bot.db, logs/, backups/ создаются в рабочей папке
        os.execv(str(VENV_PYTHON), [str(VENV_PYTHON), str(ROOT / "bot.py")])
    info(f"Запустить позже: cd {ROOT} && venv/bin/python bot.py")


# ──────────────────────────────────────────────────────────

_saved = False


def main() -> None:
    print(_c("1;35", "\n🌸 Шиноа — первоначальная настройка"))
    current = read_env(ENV_PATH)

    if current.get("BOT_TOKEN"):
        print()
        info(f"Найден {ENV_PATH}:")
        for key, _ in KNOWN_KEYS:
            if current.get(key):
                secret = key in ("BOT_TOKEN", "WEATHER_API_KEY", "TELETHON_API_HASH")
                info(f"  {key} = {_mask(current[key]) if secret else current[key]}")
        choice = ask_choice("Что делаем?", [
            "Оставить настройки и перейти к запуску",
            "Пройти настройку заново (текущие значения — по умолчанию, Enter их оставляет)",
            "Выйти",
        ])
        if choice == 3:
            return
        if choice == 1:
            step_launch(None)
            return

    token, username = step_token(current)
    values = dict(current)
    values["BOT_TOKEN"] = token
    values["ALLOWED_USERS"] = step_users(current, token, username)
    values["TIMEZONE"] = step_timezone(current)
    values.setdefault("DB_PATH", "bot.db")

    optional = {
        "WEATHER_API_KEY": step_weather(current),
        "HOST_IP_URL": step_host_ip(current),
    }
    for key, value in optional.items():
        if value:
            values[key] = value
        else:
            values.pop(key, None)

    for keys, result in (
        (("TELETHON_API_ID", "TELETHON_API_HASH"), step_telethon(current)),
        (("PLAYEROK_PYTHON", "PLAYEROK_ENTRY", "PLAYEROK_CWD"), step_playerok(current)),
    ):
        for key in keys:
            values.pop(key, None)
        values.update(result)

    write_env(ENV_PATH, values)
    global _saved
    _saved = True
    ok(f"Настройки сохранены в {ENV_PATH} (доступ только у владельца)")
    step_launch(username)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
        sys.exit("Прервано." if _saved else "Настройка прервана — ничего не сохранено.")
