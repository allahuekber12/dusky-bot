#!/usr/bin/env python3
"""Dusky Bot hizlandirici (runtime optimizer).

duskybot.py dosyasina DOKUNMAZ: onu bir modul olarak yukler ve calisma
zamaninda (runtime) su iyilestirmeleri uygular:

1) Paylasimli kanal bilgisi onbellegi (single-flight + TTL):
   - 500 worker ayni anda /channels/{kanal}/info'ya yuklenmez. TTL boyunca
     tek HTTP istegi tum worker'lara hizmet eder (varsayilan TTL 10 sn).
   - Istek basarisiz olursa yalnizca istegi yapan worker botun kendi hata
     yoneticisine (global 429 molasina) girer; bekleyen worker'lar
     SharedFetchDeferred ile hafifce geri cekilir. Boylece tek 429 tum
     havuzu kilitleyen bir mola firtinasina donusmez.
2) 429 molasini yumusatma:
   - Botun varsayilan 15 -> 30 -> 60 -> 120 sn ustel molasi yerine 2.5 sn'den
     baslayip en fazla TUNE_PAUSE_CAP (20 sn) beklenir. Ayni anda hiz hemen
     dusurulur ve token kovasi bosaltilir; boylece mola bitince toplu istek
     patlamasi (yeni 429 dalgasi) olmaz.
3) WebSocket baglanti yoneticisi (ConnectGovernor):
   - 500 WS el sikismasi ayni anda denenmez; varsayilan 15/s ile kademeli
     baglanilir. 429/403 gelirse hiz duser ve Retry-After'a gore kisa global
     bekleme uygulanir. Basarilarda hiz yavasca tekrar yukselir.
4) Gorunurluk:
   - Baslangicta "[tuner] optimizasyon aktif ..." satiri, ardindan
     TUNE_REPORT_EVERY (20 sn) araliklarla kanal/token/WS sayaclari ve
     anlik WS hizi loglanir.

Ortam degiskenleri (hepsi opsiyonel):
  TUNE_DISABLE=1                optimizasyonu tamamen kapat (bot normal calisir)
  TUNE_CHANNEL_TTL=10           kanal bilgisi onbellek suresi (sn)
  TUNE_CHANNEL_FAIL_TTL=1.5     basarisiz kanal istegi onbellek suresi (sn)
  TUNE_CHANNEL_OFFLINE_TTL=5    "yayinda degil" onbellek suresi (sn)
  TUNE_PAUSE_CAP=20             429 molasi ust siniri (sn)
  TUNE_PAUSE_BASE=2.5           429 molasi baslangic degeri (sn)
  TUNE_PAUSE_GROWTH=1.7         429 molasi carpani
  TUNE_WS_RPS=15                saniyede baslatilacak WS baglantisi
  TUNE_WS_MIN_RPS=1             WS hiz alt siniri
  TUNE_WS_MAX_RPS=40            WS hiz ust siniri
  TUNE_WS_BURST=4               WS anlik baglanti patlamasi
  TUNE_WS_COOLDOWN_MAX=60       WS 429 sonrasi bekleme ust siniri (sn)
  TUNE_WS_COOLDOWN_DEFAULT=2    Retry-After yoksa WS 429 beklemesi (sn)
  TUNE_REPORT_EVERY=20          rapor araligi (sn, 0 = kapali)

Kullanim:
  python tuner.py -c kanal -n 500 [duskybot.py'nin tum argumanlari]
  veya panel / start.py uzerinden (app.py ve start.py tuner.py'yi otomatik secer).
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import logging
import os
import random
import sys
import time
from collections import Counter
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_BOT_FILE = BASE_DIR / "duskybot.py"


def _env_float(name, default, low=None, high=None):
    raw = (os.environ.get(name) or "").strip()
    try:
        value = float(raw) if raw else float(default)
    except ValueError:
        value = float(default)
    if low is not None and value < low:
        value = float(low)
    if high is not None and value > high:
        value = float(high)
    return value


def _short(exc, limit=160):
    return " ".join(str(exc).split())[:limit]


def _safe_log(level, message):
    """Botun setup_logging() cagrisindan once logging'i yapilandirmadan loglar."""
    root = logging.getLogger()
    if root.handlers:
        root.log(level, message)
    elif level >= logging.WARNING:
        print(message, file=sys.stderr, flush=True)


class SharedFetchDeferred(RuntimeError):
    """Paylasimli istek basarisizken bekleyen worker'lara donen hafif hata.

    Bilincli olarak KickAPIError DEGILDIR: botun _prepare() icindeki genel
    hata dali calisir; global 429 molasi tekrar tekrar tetiklenmez.
    """


def ws_error_info(exc):
    """(http_status, retry_after) cikarir; yoksa (None, None)."""
    status = None
    retry_after = None
    resp = getattr(exc, "response", None)
    if resp is not None:
        status = getattr(resp, "status_code", None)
        if status is None:
            status = getattr(resp, "status", None)
        headers = getattr(resp, "headers", None)
        if headers is not None:
            raw = None
            with contextlib.suppress(Exception):
                raw = headers.get("Retry-After")
            if raw:
                with contextlib.suppress(Exception):
                    retry_after = float(str(raw).strip())
    if status is None:
        text = str(exc)
        idx = text.find("HTTP ")
        if idx != -1:
            digits = ""
            for ch in text[idx + 5:]:
                if ch.isdigit():
                    digits += ch
                else:
                    break
            if digits:
                with contextlib.suppress(ValueError):
                    status = int(digits)
    with contextlib.suppress(TypeError, ValueError):
        status = int(status) if status is not None else None
    return status, retry_after


class ConnectGovernor:
    """WebSocket el sikismalarini kademelendiren + 429'da geri cekilen kapi."""

    def __init__(self, rate, min_rate, max_rate, burst, cooldown_max, cooldown_default):
        self.min_rate = max(0.05, float(min_rate))
        self.rate = max(self.min_rate, float(rate))
        self.max_rate = max(self.rate, float(max_rate))
        self.burst = max(1.0, float(burst))
        self.cooldown_max = max(1.0, float(cooldown_max))
        self.cooldown_default = max(0.5, float(cooldown_default))
        self.tokens = self.burst
        self.cooldown_until = 0.0
        self._last = time.monotonic()
        self._ok_at_last_bump = 0
        self.ok = 0
        self.fail = 0
        self.errors = Counter()
        self.last_error = ""

    def _refill(self):
        now = time.monotonic()
        elapsed = max(0.0, now - self._last)
        self._last = now
        self.tokens = min(self.burst, self.tokens + elapsed * self.rate)

    def cooldown_left(self):
        return max(0.0, self.cooldown_until - time.monotonic())

    async def wait_turn(self):
        while True:
            left = self.cooldown_until - time.monotonic()
            if left > 0:
                await asyncio.sleep(min(left, 0.5))
                continue
            self._refill()
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return
            wait = (1.0 - self.tokens) / max(self.rate, 0.05)
            await asyncio.sleep(min(max(wait, 0.02), 0.25))

    def on_success(self):
        self.ok += 1
        if self.ok - self._ok_at_last_bump >= 20:
            self._ok_at_last_bump = self.ok
            self.rate = min(self.max_rate, self.rate * 1.08)

    def on_failure(self, exc):
        self.fail += 1
        status, retry_after = ws_error_info(exc)
        if status:
            sig = f"HTTP {status}"
        else:
            sig = f"{type(exc).__name__}: {_short(exc, 40)}"
        self.errors[sig] += 1
        self.last_error = f"{sig}: {_short(exc, 120)}"
        now = time.monotonic()
        if status in (401, 403, 429, 503):
            self.rate = max(self.min_rate, self.rate * 0.6)
            cd = retry_after if (retry_after and retry_after > 0) else self.cooldown_default
            cd = min(self.cooldown_max, max(0.5, cd))
            self.cooldown_until = max(self.cooldown_until, now + cd)
            self.tokens = min(self.tokens, 1.0)
        elif status and status >= 500:
            self.rate = max(self.min_rate, self.rate * 0.85)
        else:
            self.rate = max(self.min_rate, self.rate * 0.95)


class Optimizer:
    """duskybot modulu uzerine calisma zamaninda yama uygular (dosya degismez)."""

    def __init__(self):
        self.channel_ttl = _env_float("TUNE_CHANNEL_TTL", 10.0, 0.0, 3600.0)
        self.channel_fail_ttl = _env_float("TUNE_CHANNEL_FAIL_TTL", 1.5, 0.0, 120.0)
        self.channel_offline_ttl = _env_float("TUNE_CHANNEL_OFFLINE_TTL", 5.0, 0.0, 600.0)
        self.pause_cap = _env_float("TUNE_PAUSE_CAP", 20.0, 1.0, 600.0)
        self.pause_base = _env_float("TUNE_PAUSE_BASE", 2.5, 0.1, 120.0)
        self.pause_growth = _env_float("TUNE_PAUSE_GROWTH", 1.7, 1.0, 4.0)
        self.report_every = _env_float("TUNE_REPORT_EVERY", 20.0, 0.0, 3600.0)
        rate = _env_float("TUNE_WS_RPS", 15.0, 0.1, 1000.0)
        min_rate = _env_float("TUNE_WS_MIN_RPS", 1.0, 0.05, 1000.0)
        max_rate = _env_float("TUNE_WS_MAX_RPS", 40.0, 0.1, 2000.0)
        burst = _env_float("TUNE_WS_BURST", 4.0, 1.0, 500.0)
        cooldown_max = _env_float("TUNE_WS_COOLDOWN_MAX", 60.0, 1.0, 1800.0)
        cooldown_default = _env_float("TUNE_WS_COOLDOWN_DEFAULT", 2.0, 0.5, 600.0)
        self.governor = ConnectGovernor(rate, min_rate, max_rate, burst, cooldown_max, cooldown_default)

        self.counters = Counter()
        self._cache = {}
        self._inflight = {}
        self._reporter_task = None
        self._report_last = Counter()
        self._idle_reports = 0
        self._installed_on = None

    # ------------------------------------------------------------------ kurulum
    def install(self, mod):
        if self._installed_on is mod:
            return self
        self._installed_on = mod
        steps = (
            ("kanal bilgisi onbellegi", self._patch_channel_info),
            ("token sayaci", self._patch_token),
            ("429 molasi", self._patch_rate_limit),
            ("WS baglanti yoneticisi", self._patch_ws_connect),
            ("baslangic raporu", self._patch_bot_run),
        )
        for name, step in steps:
            try:
                applied = step(mod)
            except Exception as exc:  # duskybot ileride degisirse bot yine de calissin
                _safe_log(logging.WARNING, f"[tuner] UYARI: {name} uygulanamadi: {type(exc).__name__}: {_short(exc, 120)}")
                continue
            if not applied:
                _safe_log(logging.DEBUG, f"[tuner] {name} atlandi (beklenen sinif/alan yok)")
        return self

    def banner(self):
        g = self.governor
        return (
            "[tuner] optimizasyon aktif: kanal bilgisi paylasimli onbellek "
            f"(TTL {self.channel_ttl:g}sn), 429 molasi en fazla {self.pause_cap:g}sn, "
            f"WS baglanti hizi {g.rate:g}/sn (max {g.max_rate:g}/sn), "
            f"rapor {self.report_every:g}sn"
        )

    # ------------------------------------------------- 1) kanal bilgisi onbellek
    def _patch_channel_info(self, mod):
        api_cls = getattr(mod, "KickAPIClient", None)
        original = getattr(api_cls, "fetch_channel_info", None)
        offline_cls = getattr(mod, "ChannelOfflineError", None)
        if api_cls is None or original is None or offline_cls is None:
            return False
        optimizer = self

        async def fetch_channel_info(api_self, channel):
            return await optimizer._shared_channel_info(
                api_self, channel, original, offline_cls
            )

        api_cls.fetch_channel_info = fetch_channel_info
        return True

    def _store_cache(self, key, kind, value, ttl):
        if ttl <= 0:
            self._cache.pop(key, None)
            return
        self._cache[key] = {
            "kind": kind,
            "value": value,
            "expires": time.monotonic() + ttl,
        }

    async def _shared_channel_info(self, api_self, channel, original, offline_cls):
        key = str(channel or "").strip().lower()
        now = time.monotonic()
        entry = self._cache.get(key)
        if entry is not None and entry["expires"] > now:
            kind = entry["kind"]
            self.counters["info_cache"] += 1
            if kind == "ok":
                return entry["value"]
            if kind == "offline":
                self.counters["info_offline"] += 1
                raise offline_cls(entry["value"])
            self.counters["info_soft"] += 1
            raise SharedFetchDeferred(entry["value"])

        inflight = self._inflight.get(key)
        if inflight is not None:
            self.counters["info_joined"] += 1
            try:
                info = await asyncio.shield(inflight)
            except asyncio.CancelledError:
                raise
            except offline_cls:
                self.counters["info_offline"] += 1
                raise
            except Exception as exc:
                self.counters["info_soft"] += 1
                raise SharedFetchDeferred(_short(exc)) from None
            return info

        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._inflight[key] = future
        self.counters["info_http"] += 1
        try:
            info = await original(api_self, channel)
        except asyncio.CancelledError:
            if not future.done():
                future.set_exception(SharedFetchDeferred("paylasimli istek iptal edildi"))
            raise
        except offline_cls as exc:
            message = _short(exc)
            self._store_cache(key, "offline", message, self.channel_offline_ttl)
            self.counters["info_offline"] += 1
            if not future.done():
                future.set_exception(offline_cls(message))
            raise
        except Exception as exc:
            message = _short(exc)
            self._store_cache(key, "soft", message, self.channel_fail_ttl)
            self.counters["info_soft"] += 1
            if not future.done():
                future.set_exception(exc)
            raise
        else:
            self._store_cache(key, "ok", info, self.channel_ttl)
            if not future.done():
                future.set_result(info)
            return info
        finally:
            self._inflight.pop(key, None)
            if future.done() and not future.cancelled():
                # kimse beklemediyse "exception was never retrieved" uyarisini onle
                with contextlib.suppress(BaseException):
                    future.exception()

    # -------------------------------------------------------- 2) token sayaci
    def _patch_token(self, mod):
        api_cls = getattr(mod, "KickAPIClient", None)
        original = getattr(api_cls, "fetch_token", None)
        if api_cls is None or original is None:
            return False
        optimizer = self

        async def fetch_token(api_self, *args, **kwargs):
            try:
                token = await original(api_self, *args, **kwargs)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                optimizer.counters["token_err"] += 1
                if getattr(exc, "status", None) == 429:
                    optimizer.counters["token_429"] += 1
                raise
            optimizer.counters["token_ok"] += 1
            return token

        api_cls.fetch_token = fetch_token
        return True

    # ----------------------------------------------------------- 3) 429 molasi
    def _patch_rate_limit(self, mod):
        limiter_cls = getattr(mod, "AdaptiveRateLimiter", None)
        original = getattr(limiter_cls, "rate_limit_pause", None)
        if limiter_cls is None or original is None:
            return False
        optimizer = self

        def rate_limit_pause(limiter, retry_after=None):
            strikes = min(int(getattr(limiter, "_rl_strikes", 0)) + 1, 8)
            limiter._rl_strikes = strikes
            ra = 0.0
            with contextlib.suppress(TypeError, ValueError):
                ra = float(retry_after or 0.0)
            if ra > 0:
                delay = min(optimizer.pause_cap, ra)
            else:
                delay = min(
                    optimizer.pause_cap,
                    optimizer.pause_base * (optimizer.pause_growth ** (strikes - 1)),
                )
            jitter = random.uniform(0.0, min(1.5, delay * 0.2 + 0.25))
            delay = max(0.1, delay) + jitter

            # Hizi hemen dusur ve kovayi bosalt: mola bitince 30 istek birden
            # firlamasin (yeni 429 dalgasini onler).
            with contextlib.suppress(Exception):
                limiter.current_rate = max(limiter.min_rate, limiter.current_rate * 0.7)
                bucket = limiter._bucket
                bucket.rate = limiter.current_rate
                bucket.capacity = max(1.0, limiter.current_rate)
                bucket.tokens = min(bucket.tokens, 1.0)

            limiter.pause(delay)
            optimizer.counters["api_429_pause"] += 1
            return delay

        limiter_cls.rate_limit_pause = rate_limit_pause
        return True

    # ------------------------------------------------ 4) WS baglanti yoneticisi
    def _patch_ws_connect(self, mod):
        original = getattr(mod, "connect", None)
        if original is None:
            return False
        optimizer = self

        async def governed_connect(url, **kwargs):
            governor = optimizer.governor
            await governor.wait_turn()
            try:
                ws = await original(url, **kwargs)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                governor.on_failure(exc)
                optimizer.counters["ws_fail"] += 1
                raise
            governor.on_success()
            optimizer.counters["ws_ok"] += 1
            return ws

        mod.connect = governed_connect
        return True

    # --------------------------------------------------- 5) baslangic + rapor
    def _patch_bot_run(self, mod):
        bot_cls = getattr(mod, "KickViewerBot", None)
        original = getattr(bot_cls, "run", None)
        if bot_cls is None or original is None:
            return False
        optimizer = self

        async def run(bot_self):
            optimizer.start_reporter()
            logging.info(optimizer.banner())
            return await original(bot_self)

        bot_cls.run = run
        return True

    def start_reporter(self):
        if self.report_every <= 0:
            return
        if self._reporter_task is not None and not self._reporter_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._reporter_task = loop.create_task(self._report_loop(), name="tuner-report")

    async def _report_loop(self):
        while True:
            await asyncio.sleep(self.report_every)
            with contextlib.suppress(Exception):
                self.emit_report()

    def emit_report(self):
        changed = (
            len(self.counters) != len(self._report_last)
            or any(self.counters.get(k, 0) != self._report_last.get(k, 0) for k in self.counters)
        )
        if not changed:
            self._idle_reports += 1
            if self._idle_reports < 5:
                return
        self._idle_reports = 0
        ws_fail_changed = self.counters.get("ws_fail", 0) != self._report_last.get("ws_fail", 0)
        self._report_last = Counter(self.counters)

        c = self.counters
        g = self.governor
        parts = [
            f"kanal bilgisi: {c.get('info_http', 0)} istek, {c.get('info_cache', 0)} onbellek, "
            f"{c.get('info_joined', 0)} bekleme",
            f"token: {c.get('token_ok', 0)} ok, {c.get('token_err', 0)} hata (429: {c.get('token_429', 0)})",
            f"ws: {c.get('ws_ok', 0)} ok, {c.get('ws_fail', 0)} hata",
        ]
        if g.errors:
            err_text = ", ".join(f"{k} x{v}" for k, v in g.errors.most_common(4))
            parts.append(f"ws hatalari [{err_text}]")
        parts.append(f"ws hizi {g.rate:.1f}/sn (mola {g.cooldown_left():.0f}sn)")
        if ws_fail_changed and g.last_error:
            parts.append(f"son hata: {g.last_error}")
        logging.info("[tuner] " + " | ".join(parts))
        return " | ".join(parts)


def load_bot(bot_path=None):
    """duskybot.py'yi __main__ olmadan modul olarak yukler (dosya degismez)."""
    path = Path(bot_path) if bot_path else DEFAULT_BOT_FILE
    path = path.resolve()
    if not path.exists():
        raise SystemExit(f"[tuner] HATA: duskybot.py bulunamadi: {path}")
    spec = importlib.util.spec_from_file_location("duskybot_runtime", str(path))
    if spec is None or spec.loader is None:
        raise SystemExit(f"[tuner] HATA: duskybot.py yuklenemedi: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    parent = str(path.parent)
    if parent not in sys.path:
        sys.path.insert(0, parent)
    spec.loader.exec_module(module)
    return module


def run_bot(bot_path=None, installer=None):
    """duskybot.py'yi (optimize ederek) baslatir. sys.argv oldugu gibi gecilir."""
    module = load_bot(bot_path)
    if (os.environ.get("TUNE_DISABLE") or "").strip() != "1":
        if installer is not None:
            installer(module)
        else:
            Optimizer().install(module)
    return module.main()


if __name__ == "__main__":
    run_bot()
