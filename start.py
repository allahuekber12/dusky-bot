#!/usr/bin/env python3
"""Dusky Bot bulut baslatici (Railway / Render / Northflank / Fly.io / VPS).

Ortam degiskenleri:
  KICK_CHANNEL  (zorunlu) hedef Kick kanal adi veya URL
  VIEWERS       (varsayilan 500) izleyici sayisi
  EXTRA_ARGS    ek komut satiri argumanlari (orn: --require-proxy --verbose)
  PROXY_LIST    satir satir proxy listesi; verilirse proxy.txt'e yazilir ve -p ile kullanilir
  PORT          (opsiyonel) verilirse HTTP health-check sunucusu acilir (Render free web service icin)
"""

import os
import shlex
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def build_args():
    channel = (os.environ.get("KICK_CHANNEL") or "").strip()
    if not channel:
        sys.exit("[start] HATA: KICK_CHANNEL ortam degiskeni tanimli degil (orn: KICK_CHANNEL=kanaladi)")

    viewers = (os.environ.get("VIEWERS") or "500").strip() or "500"
    args = ["-c", channel, "-n", viewers, "--auto-start"]

    proxy_list = (os.environ.get("PROXY_LIST") or "").strip()
    if proxy_list:
        lines = [ln.strip() for ln in proxy_list.splitlines() if ln.strip()]
        with open("proxy.txt", "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        args += ["-p", "proxy.txt"]
        print(f"[start] PROXY_LIST'ten {len(lines)} proxy yazildi -> proxy.txt", flush=True)

    extra = (os.environ.get("EXTRA_ARGS") or "").strip()
    if extra:
        args += shlex.split(extra)

    return args


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()

    def log_message(self, fmt, *args):
        pass


def start_health_server(port):
    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    thread = threading.Thread(target=server.serve_forever, name="health-server", daemon=True)
    thread.start()
    print(f"[start] health-check sunucusu 0.0.0.0:{port} uzerinde acildi", flush=True)


def main():
    args = build_args()
    sys.argv = ["duskybot.py"] + args
    os.environ.setdefault("TERM", "xterm-256color")

    port_raw = (os.environ.get("PORT") or "").strip()
    if port_raw and port_raw != "0":
        try:
            start_health_server(int(port_raw))
        except Exception as exc:  # port acilamazsa bot yine de calissin
            print(f"[start] UYARI: health-check portu acilamadi ({port_raw}): {exc}", flush=True)
        time.sleep(1)

    here = os.path.dirname(os.path.abspath(__file__))
    bot_path = os.path.join(here, "duskybot.py")
    tuner_path = os.path.join(here, "tuner.py")
    print("[start] calistiriliyor: duskybot.py " + " ".join(args), flush=True)

    if os.path.exists(tuner_path):
        # duskybot.py dosyasina dokunmadan calisma zamaninda optimize eder
        if here not in sys.path:
            sys.path.insert(0, here)
        from tuner import run_bot
        run_bot(bot_path)
    else:
        import runpy
        runpy.run_path(bot_path, run_name="__main__")


if __name__ == "__main__":
    main()
