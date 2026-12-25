"""
Кнопка «✖️ Скасувати» для довгих дій.

Дія виконується окремою asyncio-задачею з прапорцем скасування в contextvar.
asyncio.to_thread копіює contextvars, тому прапорець бачать і потоки: run()
вбиває ffmpeg, check()/sleep() зупиняють довгі цикли (завантаження, очікування
Instagram тощо). Cancelled — BaseException, щоб `except Exception` у пайплайні
не сприйняв скасування за помилку.
"""

import asyncio
import contextvars
import os
import subprocess
import threading
import time
import uuid

_event: contextvars.ContextVar = contextvars.ContextVar("cancel_event", default=None)
_lock = threading.Lock()
_jobs: dict = {}                       # job_id -> {"task", "event", "key"}


class Cancelled(BaseException):
    pass


def check() -> None:
    ev = _event.get()
    if ev is not None and ev.is_set():
        raise Cancelled()


def seal() -> None:
    """Точка неповернення: одразу після цього дія стане публічною. Якщо вже скасовано —
    Cancelled; інакше «Скасувати» більше не діє (див. cancel), доки не буде unseal().
    Без цього публікація йшла в мережу, а бот писав «Скасовано» і не записував її в базу."""
    ev = _event.get()
    if ev is None:
        return
    with _lock:
        if ev.is_set():
            raise Cancelled()
        ev.sealed = True


def unseal() -> None:
    ev = _event.get()
    if ev is not None:
        ev.sealed = False


def is_requested() -> bool:
    """True, якщо зупинити попросив користувач (а не вимкнення бота)."""
    ev = _event.get()
    return ev is not None and ev.is_set()


def sleep(seconds: float) -> None:
    ev = _event.get()
    if ev is None:
        time.sleep(seconds)
    elif ev.wait(seconds):
        raise Cancelled()


def run(cmd, *, capture_output=False, text=False, check_rc=False, **kw):
    """Як subprocess.run (check -> check_rc), але процес вбивається при скасуванні."""
    check_rc = kw.pop("check", check_rc)
    ev = _event.get()
    if ev is None:
        return subprocess.run(cmd, capture_output=capture_output, text=text, check=check_rc, **kw)
    check()
    if capture_output:
        kw["stdout"] = kw["stderr"] = subprocess.PIPE
    with subprocess.Popen(cmd, text=text, **kw) as proc:
        while True:
            try:
                out, err = proc.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                if ev.is_set():
                    proc.kill()
                    proc.communicate()
                    if os.path.basename(str(cmd[0])) == "ffmpeg" and os.path.isfile(str(cmd[-1])):
                        os.remove(cmd[-1])           # недописаний файл
                    raise Cancelled()
    if check_rc and proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, cmd, out, err)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def is_running(key: str) -> bool:
    return any(j["key"] == key for j in _jobs.values())


def cancel(job_id: str) -> str:
    """"stopped" — зупиняємо; "late" — вже публікується; "" — дія завершилась."""
    job = _jobs.get(job_id)
    if not job:
        return ""
    with _lock:
        if getattr(job["event"], "sealed", False):
            return "late"
        job["event"].set()
    job["task"].cancel()
    return "stopped"


def start(factory, key: str = "") -> str:
    """Запускає factory() (корутину) як скасовувану задачу, повертає job_id."""
    event = threading.Event()
    token = _event.set(event)
    try:
        task = asyncio.get_running_loop().create_task(factory())   # копіює contextvars
    finally:
        _event.reset(token)
    job_id = uuid.uuid4().hex[:10]
    _jobs[job_id] = {"task": task, "event": event, "key": key}
    return job_id


async def wait(job_id: str) -> bool:
    """True — дія завершилась сама, False — її скасували."""
    job = _jobs[job_id]
    try:
        await job["task"]
        return not job["event"].is_set()
    except (asyncio.CancelledError, Cancelled):
        if not job["event"].is_set():
            raise
        return False
    finally:
        _jobs.pop(job_id, None)
