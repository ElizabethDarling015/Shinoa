"""
Обновление кода сервиса из его git-репозитория (кнопка «🔄 Обновить» в
настройках сервиса). Не знает специфики ни одного сервиса: работает с
папкой cwd из service_registry (.env) и python из venv сервиса.

Откуда тянуть — решает сама рабочая копия сервиса: её ветка и upstream
(`git -C <cwd> rev-parse @{u}`), а не Shinoa. Поменять источник (GitHub /
Forgejo) = `git remote set-url origin …` в папке сервиса, код здесь тот же.

Порядок:
  check()  — git fetch; сколько коммитов впереди на сервере, их заголовки;
             локальные правки, расхождение веток (не fast-forward).
  apply()  — git merge --ff-only на upstream; если изменился requirements.txt —
             pip install -r в venv сервиса; если в репозитории есть tests/ —
             прогон тестов. Тесты упали или pip не встал → автоматический откат
             на прежний коммит (git reset --hard), чтобы следующий поток не
             запустился на сломанной версии.

Уже запущенные потоки продолжают работать на загруженном в память коде;
новая версия действует для потоков, запущенных после обновления.
"""

import asyncio
import os
import re
from dataclasses import dataclass, field

GIT_TIMEOUT = 120
PIP_TIMEOUT = 600
TESTS_TIMEOUT = 300


@dataclass
class UpdateCheck:
    ok: bool
    error: str | None = None
    branch: str | None = None
    upstream: str | None = None
    head: str | None = None          # короткий хеш текущей версии
    head_subject: str | None = None
    behind: int = 0                  # коммитов на сервере, которых нет локально
    ahead: int = 0                   # локальных коммитов, которых нет на сервере
    dirty: list[str] = field(default_factory=list)  # изменённые отслеживаемые файлы
    incoming: list[str] = field(default_factory=list)  # «хеш заголовок» входящих коммитов


@dataclass
class UpdateResult:
    ok: bool
    old_head: str | None = None
    new_head: str | None = None
    commits: list[str] = field(default_factory=list)
    pip_ran: bool = False
    tests: str | None = None         # «60 OK» / «FAILED (…)» / None — тестов нет
    rolled_back: bool = False
    error: str | None = None


async def _run(args: list[str], cwd: str, timeout: int) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},  # без интерактивного запроса пароля
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, f"таймаут {timeout} сек: {' '.join(args[:3])}"
    return proc.returncode, out.decode("utf-8", "replace").strip()


async def _git(cwd: str, *args: str, timeout: int = GIT_TIMEOUT) -> tuple[int, str]:
    return await _run(["git", *args], cwd, timeout)


async def check(cwd: str) -> UpdateCheck:
    if not cwd or not os.path.isdir(cwd):
        return UpdateCheck(ok=False, error=f"папка сервиса не найдена: {cwd}")
    code, top = await _git(cwd, "rev-parse", "--show-toplevel")
    if code != 0:
        return UpdateCheck(ok=False, error="папка сервиса — не git-репозиторий (нужен git clone, см. README)")
    _, branch = await _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    code, upstream = await _git(cwd, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if code != 0:
        return UpdateCheck(ok=False, branch=branch,
                           error=f"у ветки {branch} не настроен upstream "
                                 f"(git branch --set-upstream-to=origin/{branch})")
    code, out = await _git(cwd, "fetch", "--quiet")
    if code != 0:
        return UpdateCheck(ok=False, branch=branch, upstream=upstream,
                           error=f"git fetch не прошёл: {out[-400:]}")
    _, head = await _git(cwd, "rev-parse", "--short", "HEAD")
    _, subject = await _git(cwd, "log", "-1", "--format=%s")
    _, counts = await _git(cwd, "rev-list", "--left-right", "--count", "HEAD...@{u}")
    ahead, behind = (int(x) for x in (counts.split() + ["0", "0"])[:2])
    _, incoming = await _git(cwd, "log", "--format=%h %s", "HEAD..@{u}")
    _, dirty = await _git(cwd, "status", "--porcelain", "--untracked-files=no")
    return UpdateCheck(
        ok=True, branch=branch, upstream=upstream, head=head, head_subject=subject,
        behind=behind, ahead=ahead,
        # вывод уже без ведущих пробелов (strip в _run) — имя файла берём вторым полем
        dirty=[line.split(None, 1)[-1] for line in dirty.splitlines() if line.strip()],
        incoming=[line for line in incoming.splitlines() if line.strip()],
    )


async def apply(cwd: str, python: str | None) -> UpdateResult:
    pre = await check(cwd)
    if not pre.ok:
        return UpdateResult(ok=False, error=pre.error)
    if pre.dirty:
        return UpdateResult(ok=False, old_head=pre.head,
                            error="в папке сервиса есть несохранённые правки: " + ", ".join(pre.dirty[:10]))
    if pre.ahead:
        return UpdateResult(ok=False, old_head=pre.head,
                            error=f"локально {pre.ahead} коммит(ов), которых нет на сервере — "
                                  f"сначала запушь их, автоматически не сливаю")
    if not pre.behind:
        return UpdateResult(ok=True, old_head=pre.head, new_head=pre.head)

    _, old_full = await _git(cwd, "rev-parse", "HEAD")
    code, out = await _git(cwd, "merge", "--ff-only", "@{u}")
    if code != 0:
        return UpdateResult(ok=False, old_head=pre.head, error=f"git merge --ff-only: {out[-400:]}")
    _, new_head = await _git(cwd, "rev-parse", "--short", "HEAD")
    res = UpdateResult(ok=True, old_head=pre.head, new_head=new_head, commits=pre.incoming)

    async def rollback(reason: str):
        await _git(cwd, "reset", "--hard", old_full)
        res.ok, res.rolled_back, res.error = False, True, reason
        res.new_head = pre.head

    _, changed = await _git(cwd, "diff", "--name-only", f"{old_full}..HEAD")
    if "requirements.txt" in changed.split() and python:
        res.pip_ran = True
        code, out = await _run([python, "-m", "pip", "install", "-q", "-r", "requirements.txt"], cwd, PIP_TIMEOUT)
        if code != 0:
            await rollback(f"pip install не прошёл, откатил на {pre.head}: {out[-400:]}")
            return res

    if python and os.path.isdir(os.path.join(cwd, "tests")):
        code, out = await _run([python, "-m", "unittest", "discover", "-s", "tests"], cwd, TESTS_TIMEOUT)
        ran = re.search(r"Ran (\d+) tests?", out)
        verdict = next((line for line in reversed(out.splitlines()) if line.startswith(("OK", "FAILED"))), None)
        res.tests = f"{verdict or 'нет итога'}, тестов {ran.group(1) if ran else '?'}" if (ran or verdict) else out[-200:]
        if code != 0:
            await rollback(f"тесты не прошли на новой версии, откатил на {pre.head}: {res.tests}")
            return res
    return res
