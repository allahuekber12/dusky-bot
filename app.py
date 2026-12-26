#!/usr/bin/env python3
"""Dusky Bot web kontrol paneli (Railway / Render / VPS).

Tek servis: aiohttp tabanli panel + duskybot.py alt sureci.
Ortam degiskenleri:
  PORT            panel portu (varsayilan 8080)
  PANEL_PASSWORD  panel girisi (bos birakilirsa panel herkese acik olur)
  KICK_CHANNEL    otomatik baslatma icin kanal (bos ise panelden baslatilir)
  VIEWERS         otomatik baslatma izleyici sayisi (varsayilan 500)
  EXTRA_ARGS      otomatik baslatma ekstra argumanlari
  AUTO_START      "0" yapilirsa KICK_CHANNEL olsa bile otomatik baslamaz
  PROXY_LIST      satir satir proxy listesi; varsa proxy.txt yazilir ve -p ile kullanilir
  TUNE_*          tuner.py optimizasyon ayarlari (TUNE_DISABLE=1 kapatir; ayrintilar tuner.py)
"""

import asyncio
import contextlib
import hmac
import os
import re
import shlex
import sys
import time
from pathlib import Path

from aiohttp import web

BASE_DIR = Path(__file__).resolve().parent
BOT_FILE = BASE_DIR / "duskybot.py"
TUNER_FILE = BASE_DIR / "tuner.py"
PANEL_FILE = BASE_DIR / "panel.html"
PROXY_FILE = BASE_DIR / "proxy.txt"

LOG_KEEP = 600
MAX_EXTRA_LEN = 400
MAX_VIEWERS = 200000
CHANNEL_RE = re.compile(r"^[A-Za-z0-9_.\-/:]+$")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
PANEL_PASSWORD = os.environ.get("PANEL_PASSWORD", "")

manager = None  # type: ignore[assignment]


class BotManager:
    def __init__(self) -> None:
        self.proc = None
        self.logs = []  # list[tuple[int, str]]
        self.log_total = 0
        self.started_at = None
        self.channel = None
        self.viewers = None
        self.extra_args = ""
        self.last_exit = None
        self._lock = asyncio.Lock()
        self._reader_task = None
        self._wait_task = None

    # ---------- log ----------
    def _append(self, line: str) -> None:
        self.log_total += 1
        self.logs.append((self.log_total, line))
        if len(self.logs) > LOG_KEEP:
            del self.logs[: len(self.logs) - LOG_KEEP]

    def status(self, since: int = 0) -> dict:
        running = self.proc is not None and self.proc.returncode is None
        uptime = int(time.time() - self.started_at) if running and self.started_at else 0
        return {
            "running": running,
            "pid": self.proc.pid if running else None,
            "channel": self.channel,
            "viewers": self.viewers,
            "extra_args": self.extra_args,
            "started_at": self.started_at,
            "uptime": uptime,
            "last_exit": self.last_exit,
            "log_last": self.log_total,
            "logs": [[seq, line] for seq, line in self.logs if seq > since],
        }

    # ---------- validation ----------
    @staticmethod
    def validate(channel, viewers, extra_args=""):
        channel = str(channel or "").strip()
        if not channel:
            raise ValueError("Kanal adi bos olamaz")
        if len(channel) > 200 or not CHANNEL_RE.match(channel):
            raise ValueError("Kanal adi gecersiz (harf, rakam, _ - . / : kullan)")
        try:
            viewers = int(viewers)
        except (TypeError, ValueError):
            raise ValueError("Izleyici sayisi rakam olmali")
        if viewers < 1:
            raise ValueError("Izleyici sayisi en az 1 olmali")
        if viewers > MAX_VIEWERS:
            raise ValueError(f"Izleyici sayisi en fazla {MAX_VIEWERS} olabilir")
        extra_args = str(extra_args or "").strip()
        if len(extra_args) > MAX_EXTRA_LEN:
            raise ValueError("Ek argumanlar cok uzun")
        if "\n" in extra_args or "\r" in extra_args:
            raise ValueError("Ek argumanlarda satir sonu olamaz")
        try:
            parsed = shlex.split(extra_args)
        except ValueError as exc:
            raise ValueError(f"Ek argumanlar hatali: {exc}")
        return channel, viewers, extra_args, parsed

    # ---------- process ----------
    async def _read_proc(self, proc) -> None:
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if "\r" in line:
                    parts = [p for p in line.split("\r") if p.strip()]
                    line = parts[-1] if parts else ""
                line = ANSI_RE.sub("", line)
                if line.strip():
                    self._append(line)
        except Exception as exc:  # pragma: no cover
            self._append(f"[panel] Log okuma hatasi: {exc}")

    async def _wait_proc(self, proc, reader_task) -> None:
        rc = await proc.wait()
        with contextlib.suppress(Exception):
            await reader_task
        if self.proc is proc:
            self.proc = None
            self.started_at = None
            self.last_exit = rc
            self._append(f"[panel] Bot durdu (cikis kodu {rc})")

    async def start(self, channel, viewers, extra_args="") -> None:
        async with self._lock:
            if self.proc is not None and self.proc.returncode is None:
                raise RuntimeError("Bot zaten calisiyor")
            if not BOT_FILE.exists():
                raise RuntimeError("duskybot.py bulunamadi")

            channel, viewers, extra_args, parsed = self.validate(channel, viewers, extra_args)

            # tuner.py varsa botu optimize ederek baslatir (duskybot.py dosyasi degismez)
            if TUNER_FILE.exists():
                runner = TUNER_FILE
                label = "duskybot.py (optimize)"
            else:
                runner = BOT_FILE
                label = "duskybot.py"
            args = [sys.executable, "-u", str(runner), "-c", channel, "-n", str(viewers), "--auto-start"]
            if PROXY_FILE.exists():
                args += ["-p", "proxy.txt"]
            args += parsed

            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["PYTHONUNBUFFERED"] = "1"
            env.setdefault("TERM", "xterm-256color")
            env.pop("PANEL_PASSWORD", None)

            self._append("[panel] Baslatiliyor: " + label + " " + " ".join(args[3:]))
            try:
                proc = await asyncio.create_subprocess_exec(
                    *args,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    cwd=str(BASE_DIR),
                    env=env,
                )
            except Exception as exc:
                self._append(f"[panel] Baslatma hatasi: {exc}")
                raise RuntimeError(f"Bot baslatilamadi: {exc}")

            self.proc = proc
            self.started_at = time.time()
            self.channel = channel
            self.viewers = viewers
            self.extra_args = extra_args
            self.last_exit = None

            reader_task = asyncio.create_task(self._read_proc(proc))
            self._reader_task = reader_task
            self._wait_task = asyncio.create_task(self._wait_proc(proc, reader_task))

    async def stop(self) -> bool:
        async with self._lock:
            proc = self.proc
            if proc is None or proc.returncode is not None:
                return False
            self._append("[panel] Durduruluyor...")
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=8)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
            wait_task = self._wait_task
            if wait_task is not None and not wait_task.done():
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(wait_task), timeout=3)
            return True

    async def restart(self, channel, viewers, extra_args="") -> None:
        await self.stop()
        await self.start(channel, viewers, extra_args)


# ---------- HTTP ----------
@web.middleware
async def auth_middleware(request, handler):
    if PANEL_PASSWORD and request.path.startswith("/api/"):
        token = request.headers.get("X-Panel-Token", "")
        if not hmac.compare_digest(token, PANEL_PASSWORD):
            return web.json_response({"error": "Yetkisiz. Panel sifresi gerekli."}, status=401)
    return await handler(request)


async def handle_index(request):
    if not PANEL_FILE.exists():
        return web.Response(text="panel.html bulunamadi", status=500)
    return web.FileResponse(PANEL_FILE, headers={"Cache-Control": "no-store"})


async def handle_health(request):
    return web.Response(text="ok")


async def handle_status(request):
    try:
        since = max(0, int(request.query.get("since", "0")))
    except ValueError:
        since = 0
    return web.json_response(manager.status(since=since))


async def _read_json(request) -> dict:
    try:
        data = await request.json()
    except Exception:
        raise ValueError("Gecersiz JSON govdesi")
    if not isinstance(data, dict):
        raise ValueError("JSON govdesi nesne olmali")
    return data


async def handle_start(request):
    try:
        data = await _read_json(request)
        await manager.start(data.get("channel"), data.get("viewers"), data.get("extra_args", ""))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except RuntimeError as exc:
        return web.json_response({"error": str(exc)}, status=409)
    return web.json_response(manager.status(since=manager.log_total))


async def handle_restart(request):
    try:
        data = await _read_json(request)
        await manager.restart(data.get("channel"), data.get("viewers"), data.get("extra_args", ""))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except RuntimeError as exc:
        return web.json_response({"error": str(exc)}, status=409)
    return web.json_response(manager.status(since=manager.log_total))


async def handle_stop(request):
    try:
        stopped = await manager.stop()
    except Exception as exc:  # pragma: no cover
        return web.json_response({"error": str(exc)}, status=500)
    result = manager.status(since=manager.log_total)
    result["stopped"] = stopped
    return web.json_response(result)


async def on_startup(app):
    proxy_env = (os.environ.get("PROXY_LIST") or "").strip()
    if proxy_env:
        lines = [ln.strip() for ln in proxy_env.splitlines() if ln.strip()]
        if lines:
            PROXY_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
            print(f"[panel] PROXY_LIST -> proxy.txt ({len(lines)} proxy)", flush=True)

    channel = (os.environ.get("KICK_CHANNEL") or "").strip()
    auto = (os.environ.get("AUTO_START") or "1").strip() != "0"
    if channel and auto:
        try:
            viewers = int(os.environ.get("VIEWERS") or 500)
        except ValueError:
            viewers = 500
        try:
            await manager.start(channel, viewers, os.environ.get("EXTRA_ARGS") or "")
            print("[panel] Otomatik baslatma yapildi", flush=True)
        except Exception as exc:
            print(f"[panel] Otomatik baslatma basarisiz: {exc}", flush=True)


async def on_shutdown(app):
    with contextlib.suppress(Exception):
        await manager.stop()


def create_app() -> web.Application:
    app = web.Application(middlewares=[auth_middleware])
    app.router.add_get("/", handle_index)
    app.router.add_get("/healthz", handle_health)
    app.router.add_get("/api/status", handle_status)
    app.router.add_post("/api/start", handle_start)
    app.router.add_post("/api/restart", handle_restart)
    app.router.add_post("/api/stop", handle_stop)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


def main() -> None:
    global manager
    manager = BotManager()
    port = int(os.environ.get("PORT") or 8080)
    print(f"[panel] http://0.0.0.0:{port} uzerinde aciliyor", flush=True)
    if not PANEL_PASSWORD:
        print("[panel] UYARI: PANEL_PASSWORD tanimli degil, panel herkese acik!", flush=True)
    web.run_app(create_app(), host="0.0.0.0", port=port, access_log=None, print=None)


if __name__ == "__main__":
    main()
