import argparse
import asyncio
import contextlib
import json
import logging
import os
import random
import re
import signal
import sys
import time
import uuid
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from queue import Queue, Empty
from typing import Any, Dict, List, Optional, Set, Tuple, Union, Callable
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote
import platform


if platform.system() == 'Windows':
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
        sys.stderr.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
        
       
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)
    except Exception:
        pass

try:
    import tls_client
except ImportError as exc:
    raise SystemExit(
        "❌ tls_client modülü gerekli: pip install tls-client"
    ) from exc

try:
    import aiohttp
except ImportError as exc:
    raise SystemExit(
        "❌ aiohttp modülü gerekli: pip install aiohttp"
    ) from exc

try:
    from websockets.asyncio.client import connect
    from websockets.exceptions import (
        ConnectionClosed,
        WebSocketException,
    )
except ImportError as exc:
    raise SystemExit(
        "❌ websockets >= 15 gerekli: pip install \"websockets>=15\""
    ) from exc


DEFAULT_CLIENT_TOKEN = "e1393935a959b4020a4491574f6490129f678acdaa92760471263db43487f823"
MAX_VIEWERS_LIMIT = 50000
VERSION = "3.1.0"

# Kick uç noktaları (kick-level-farm api.rs / watcher.rs gözlemleriyle aynı)
KICK_ORIGIN = "https://kick.com"
# Kanal ucu: /info, canlı yayında vod_id de döndürür (web oynatıcısı ve kick-level-farm
# referansıyla aynı). Çevrimdışıyken "livestream": null gelir.
KICK_CHANNEL_API = "https://kick.com/api/v2/channels/{channel}/info"
KICK_GLOBAL_SETTINGS_URL = "https://kick.com/api/internal/settings/global"
VIEWER_TOKEN_URL = "https://websockets.kick.com/viewer/v1/token"
VIEWER_WS_URL = "wss://websockets.kick.com/viewer/v1/connect"

# tls-client 2.0.0'da geçerli sabit bir profil (chrome_120 her iki ana sürümde de var)
TLS_CLIENT_IDENTIFIER = "chrome_120"
# HTTP API isteklerinde TLS parmak iziyle uyumlu sabit masaüstü Chrome UA'sı
KICK_API_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
# Bağlantı en az bu kadar ayakta kaldıysa "başarılı" sayılır; hemen düşen
# bağlantılar reconnect fırtınasını tetiklemesin diye backoff uygulanır.
MIN_STABLE_CONNECTION_SECONDS = 5.0


def clean_channel_name(name: str) -> str:
    """Kanal adını veya tam URL'yi (https://kick.com/kanal) slug'a çevirir."""
    value = (name or "").strip()
    if "kick.com/" in value:
        value = value.split("kick.com/", 1)[1]
    value = value.split("?", 1)[0].split("#", 1)[0].split("/", 1)[0]
    return value.strip().lstrip("@").lower()


def _parse_iso_datetime(value: Optional[str]) -> datetime:
    """Kick'in ISO zaman damgasını Python 3.10+ uyumlu ayrıştırır; hata olursa şimdi."""
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            pass
    return datetime.now()


class Colors:
    HEADER = '\033[95m'
    BLUE = '\033[94m'
    CYAN = '\033[96m'
    GREEN = '\033[92m'
    YELLOW = '\033[93m'
    RED = '\033[91m'
    MAGENTA = '\033[35m'
    WHITE = '\033[37m'
    BLACK = '\033[30m'
    BOLD = '\033[1m'
    UNDERLINE = '\033[4m'
    END = '\033[0m'
    
  
    BG_BLACK = '\033[40m'
    BG_RED = '\033[41m'
    BG_GREEN = '\033[42m'
    BG_YELLOW = '\033[43m'
    BG_BLUE = '\033[44m'
    BG_MAGENTA = '\033[45m'
    BG_CYAN = '\033[46m'
    BG_WHITE = '\033[47m'
    
    @staticmethod
    def rgb(r: int, g: int, b: int) -> str:
        return f'\033[38;2;{r};{g};{b}m'
    
    @staticmethod
    def rainbow_text(text: str, offset: int = 0) -> str:
        result = []
        for i, char in enumerate(text):
            if char.isspace():
                result.append(char)
                continue
            hue = ((i + offset) * 15) % 360
            r, g, b = Colors._hsl_to_rgb(hue / 360.0, 1.0, 0.6)
            result.append(f'{Colors.rgb(r, g, b)}{char}')
        return ''.join(result) + Colors.END
    
    @staticmethod
    def _hsl_to_rgb(h: float, s: float, l: float) -> tuple:
        def hue_to_rgb(p, q, t):
            if t < 0: t += 1
            if t > 1: t -= 1
            if t < 1/6: return p + (q - p) * 6 * t
            if t < 1/2: return q
            if t < 2/3: return p + (q - p) * (2/3 - t) * 6
            return p
        
        if s == 0:
            r = g = b = l
        else:
            q = l * (1 + s) if l < 0.5 else l + s - l * s
            p = 2 * l - q
            r = hue_to_rgb(p, q, h + 1/3)
            g = hue_to_rgb(p, q, h)
            b = hue_to_rgb(p, q, h - 1/3)
        
        return int(r * 255), int(g * 255), int(b * 255)
    
    @staticmethod
    def hyperlink(url: str, text: str) -> str:
        return f'\033]8;;{url}\033\\{text}\033]8;;\033\\'


ASCII_LOGO = (
    f"{Colors.MAGENTA}\n"
    "    ██╗  ██╗██╗ ██████╗██╗  ██╗    ██╗   ██╗██╗███████╗██╗    ██╗\n"
    "    ██║ ██╔╝██║██╔════╝██║ ██╔╝    ██║   ██║██║██╔════╝██║    ██║\n"
    "    █████╔╝ ██║██║     █████╔╝     ██║   ██║██║█████╗  ██║ █╗ ██║\n"
    "    ██╔═██╗ ██║██║     ██╔═██╗     ╚██╗ ██╔╝██║██╔══╝  ██║███╗██║\n"
    "    ██║  ██╗██║╚██████╗██║  ██╗     ╚████╔╝ ██║███████╗╚███╔███╔╝\n"
    f"    ╚═╝  ╚═╝╚═╝ ╚═════╝╚═╝  ╚═╝      ╚═══╝  ╚═╝╚══════╝ ╚══╝╚══╝\n{Colors.END}\n"
    f"{Colors.RED}\n"
    "        ██████╗ ██╗   ██╗███████╗██╗  ██╗██╗   ██╗    ██████╗  ██████╗ ████████╗\n"
    "        ██╔══██╗██║   ██║██╔════╝██║ ██╔╝╚██╗ ██╔╝    ██╔══██╗██╔═══██╗╚══██╔══╝\n"
    "        ██║  ██║██║   ██║███████╗█████╔╝  ╚████╔╝     ██████╔╝██║   ██║   ██║   \n"
    "        ██║  ██║██║   ██║╚════██║██╔═██╗   ╚██╔╝      ██╔══██╗██║   ██║   ██║   \n"
    "        ██████╔╝╚██████╔╝███████║██║  ██╗   ██║       ██████╔╝╚██████╔╝   ██║   \n"
    f"        ╚═════╝  ╚═════╝ ╚══════╝╚═╝  ╚═╝   ╚═╝       ╚═════╝  ╚═════╝    ╚═╝   \n{Colors.END}\n"
)


def clear_screen():
    os.system('cls' if os.name == 'nt' else 'clear')


def print_banner():
    clear_screen()
    try:
        print(ASCII_LOGO)
        print(f"{Colors.CYAN}{'~'*70}{Colors.END}")
    except UnicodeEncodeError:
        
        print("\n" + "~"*60)
        print("  KICK BOT v" + VERSION + " - OZGURLUK MODU")
        print("  BY WITCH - Dusky Bot")
        print("~"*60 + "\n")
    
    try:
        print(f"\n{Colors.CYAN}>> Sistem: {platform.system()} {platform.release()}{Colors.END}")
        print(f"{Colors.CYAN}>> Python: {platform.python_version()} ({sys.executable}){Colors.END}")
        print(f"{Colors.CYAN}>> Zaman: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}{Colors.END}\n")
    except UnicodeEncodeError:
        
        print(f"\n{Colors.CYAN}Sistem: {platform.system()} {platform.release()}{Colors.END}")
        print(f"{Colors.CYAN}Python: {platform.python_version()}{Colors.END}")
        print(f"{Colors.CYAN}Zaman: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}{Colors.END}\n")


class ConnectionState(Enum):
    
    INITIALIZING = "initializing"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    FAILED = "failed"
    STOPPED = "stopped"
    
    def color(self) -> str:
        
        colors = {
            ConnectionState.INITIALIZING: Colors.BLUE,
            ConnectionState.CONNECTING: Colors.YELLOW,
            ConnectionState.CONNECTED: Colors.GREEN,
            ConnectionState.RECONNECTING: Colors.MAGENTA,
            ConnectionState.FAILED: Colors.RED,
            ConnectionState.STOPPED: Colors.WHITE,
        }
        return colors.get(self, Colors.END)


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _header_lookup(headers: Any, name: str) -> Optional[str]:
    """tls-client yanıt başlıklarını büyük/küçük harf bağımsız arar."""
    if not headers:
        return None
    try:
        if hasattr(headers, "items"):
            for key, value in headers.items():
                if str(key).lower() == name.lower():
                    return str(value)
        value = headers.get(name)
        if value is not None:
            return str(value)
    except Exception:
        pass
    return None


class KickAPIError(RuntimeError):
    """Kick API'sinden gelen HTTP hataları (proxy çalışıyor demektir)."""

    def __init__(self, message: str, status: Optional[int] = None,
                 retry_after: Optional[float] = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.body = body

    @property
    def is_rate_limit(self) -> bool:
        return self.status == 429

    @property
    def is_blocked(self) -> bool:
        return self.status in (401, 403)

    @property
    def is_not_found(self) -> bool:
        return self.status == 404


class ChannelOfflineError(RuntimeError):
    """Kanal şu an yayında değil (API çalışıyor, proxy sağlam)."""


class ProxyType(Enum):
    
    HTTP = "http"
    SOCKS4 = "socks4"
    SOCKS5 = "socks5"
    
    def icon(self) -> str:
        
        icons = {
            ProxyType.HTTP: "🌐",
            ProxyType.SOCKS4: "🧦",
            ProxyType.SOCKS5: "🧦",
        }
        return icons.get(self, "🔌")


@dataclass
class ProxyMetrics:
    
    total_requests: int = 0
    successful_requests: int = 0
    failed_requests: int = 0
    total_bytes_sent: int = 0
    total_bytes_received: int = 0
    avg_response_time: float = 0.0
    last_used: Optional[datetime] = None
    last_error: Optional[str] = None
    consecutive_failures: int = 0


@dataclass
class ProxyEntry:
    
    raw: str
    ip: str
    port: int
    username: Optional[str] = None
    password: Optional[str] = None
    proxy_type: ProxyType = ProxyType.HTTP
    country: Optional[str] = None
    city: Optional[str] = None
    is_anonymous: bool = True
    metrics: ProxyMetrics = field(default_factory=ProxyMetrics)
    is_active: bool = True
    cooldown_until: Optional[datetime] = None
    
    @property
    def _host(self) -> str:
        return f"[{self.ip}]" if ":" in self.ip and not self.ip.startswith("[") else self.ip

    @property
    def _auth(self) -> str:
        if self.username is None:
            return ""
        # websockets>=15, kullanıcı adı varken şifresiz "user@" biçimini reddeder;
        # şifre yoksa boş şifreli "user:@" biçimini kullan.
        password = "" if self.password is None else self.password
        return f"{quote(str(self.username), safe='')}:{quote(str(password), safe='')}@"

    @property
    def url(self) -> str:
        """Proxy'nin şemalı tam URL'si (HTTP API + WS bağlantısı için)."""
        scheme = {
            ProxyType.HTTP: "http",
            ProxyType.SOCKS4: "socks4",
            ProxyType.SOCKS5: "socks5",
        }.get(self.proxy_type, "http")
        return f"{scheme}://{self._auth}{self._host}:{self.port}"

    @property
    def http_url(self) -> str:
        # Eski isim; geriye dönük uyumluluk için korunuyor.
        return self.url

    @property
    def ws_proxy(self) -> Optional[str]:
        """websockets>=15'e doğrudan verilebilecek proxy URL'si (yoksa None)."""
        return self.url or None
    
    @property
    def label(self) -> str:
        
        base = f"{self.ip}:{self.port}"
        if self.country:
            base = f"{base} [{self.country}]"
        return base
    
    @property
    def display(self) -> str:
        
        status = "🟢" if self.is_active and not self.is_on_cooldown() else "🔴"
        success_rate = f"{self.success_rate:.1f}%"
        return f"{status} {self.proxy_type.icon()} {self.ip}:{self.port} [{success_rate}]"
    
    @property
    def success_rate(self) -> float:
        
        if self.metrics.total_requests == 0:
            return 100.0
        return (self.metrics.successful_requests / self.metrics.total_requests) * 100
    
    def is_on_cooldown(self) -> bool:
        
        if self.cooldown_until and datetime.now() < self.cooldown_until:
            return True
        return False


@dataclass
class ConnectionMetrics:
    
    connection_id: int
    start_time: datetime
    end_time: Optional[datetime] = None
    bytes_sent: int = 0
    bytes_received: int = 0
    messages_sent: int = 0
    messages_received: int = 0
    reconnects: int = 0
    errors: List[Tuple[datetime, str]] = field(default_factory=list)
    state: ConnectionState = ConnectionState.INITIALIZING
    
    @property
    def duration(self) -> Optional[timedelta]:
        
        if self.end_time:
            return self.end_time - self.start_time
        return None
    
    @property
    def display_state(self) -> str:
        
        return f"{self.state.color()}{self.state.value}{Colors.END}"


@dataclass
class StreamInfo:
    
    channel_id: int
    channel_name: str
    stream_title: str
    streamer_name: str
    category: str
    tags: List[str]
    viewer_count: int
    started_at: datetime
    quality_options: List[str]
    playback_url: str
    livestream_id: int = 0
    vod_id: str = ""
    is_live: bool = True


@dataclass
class BotStats:
    
    start_time: datetime = field(default_factory=datetime.now)
    total_connections: int = 0
    active_connections: int = 0
    successful_connections: int = 0
    failed_connections: int = 0
    total_retries: int = 0
    total_bytes_sent: int = 0
    total_bytes_received: int = 0
    total_messages_sent: int = 0
    total_messages_received: int = 0
    errors_by_type: Dict[str, int] = field(default_factory=lambda: defaultdict(int))
    connection_history: List[ConnectionMetrics] = field(default_factory=list)
    
    @property
    def uptime(self) -> timedelta:
        
        return datetime.now() - self.start_time
    
    @property
    def uptime_str(self) -> str:
        seconds = int(self.uptime.total_seconds())
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        secs = seconds % 60
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    
    @property
    def success_rate(self) -> float:
        
        if self.total_connections == 0:
            return 0.0
        return (self.successful_connections / self.total_connections) * 100
    
    def to_dict(self) -> Dict[str, Any]:
        
        return {
            "uptime_seconds": self.uptime.total_seconds(),
            "total_connections": self.total_connections,
            "active_connections": self.active_connections,
            "successful_connections": self.successful_connections,
            "failed_connections": self.failed_connections,
            "success_rate": self.success_rate,
            "total_retries": self.total_retries,
            "total_bytes_sent": self.total_bytes_sent,
            "total_bytes_received": self.total_bytes_received,
            "total_messages_sent": self.total_messages_sent,
            "total_messages_received": self.total_messages_received,
            "errors_by_type": dict(self.errors_by_type)
        }


class ColoredFormatter(logging.Formatter):
    
    
    COLORS = {
        'DEBUG': Colors.CYAN,
        'INFO': Colors.GREEN,
        'WARNING': Colors.YELLOW,
        'ERROR': Colors.RED,
        'CRITICAL': Colors.MAGENTA + Colors.BOLD,
    }
    
    ICONS = {
        'DEBUG': '🔍',
        'INFO': 'ℹ️',
        'WARNING': '⚠️',
        'ERROR': '❌',
        'CRITICAL': '🔥',
    }
    
    def format(self, record):
        log_message = super().format(record)
        color = self.COLORS.get(record.levelname, '')
        icon = self.ICONS.get(record.levelname, '')
        return f"{color}{icon} {log_message}{Colors.END}"


class Spinner:
    
    
    def __init__(self, message: str = "İşlem devam ediyor"):
        self.message = message
        self.spinner_chars = ['⠋', '⠙', '⠹', '⠸', '⠼', '⠴', '⠦', '⠧', '⠇', '⠏']
        self.running = False
        self.task = None
    
    async def start(self):
        
        self.running = True
        self.task = asyncio.create_task(self._spin())
    
    async def _spin(self):
        
        i = 0
        while self.running:
            print(f'\r{Colors.CYAN}{self.spinner_chars[i % len(self.spinner_chars)]}{Colors.END} {self.message}', end='', flush=True)
            i += 1
            await asyncio.sleep(0.1)
        print('\r' + ' ' * (len(self.message) + 10), end='\r', flush=True)
    
    async def stop(self):
        
        self.running = False
        if self.task:
            await self.task


class ProgressBar:
    
    
    def __init__(self, total: int, width: int = 40, prefix: str = ''):
        self.total = total
        self.width = width
        self.prefix = prefix
        self.current = 0
    
    def update(self, n: int = 1):
        
        self.current = min(self.current + n, self.total)
        self._draw()
    
    def _draw(self):
        
        percent = self.current / self.total
        filled = int(self.width * percent)
        bar = '█' * filled + '░' * (self.width - filled)
        
        color = Colors.GREEN
        if percent < 0.3:
            color = Colors.RED
        elif percent < 0.6:
            color = Colors.YELLOW
        
        print(f'\r{self.prefix} [{color}{bar}{Colors.END}] {self.current}/{self.total} (%{percent*100:.1f})', end='', flush=True)
        
        if self.current >= self.total:
            print()


def setup_logging(
    verbose: bool = False,
    log_file: Optional[str] = None,
    json_log: Optional[str] = None,
    queue: Optional[Queue] = None
) -> None:
    
    
    logger = logging.getLogger()
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    
    
    logger.handlers.clear()
    
    
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    console_formatter = ColoredFormatter(
        '%(asctime)s | %(message)s',
        datefmt='%H:%M:%S'
    )
    console_handler.setFormatter(console_formatter)
    logger.addHandler(console_handler)
    
    
    if log_file:
        file_handler = logging.FileHandler(log_file, encoding='utf-8')
        file_handler.setLevel(logging.DEBUG)
        file_formatter = logging.Formatter(
            '%(asctime)s | %(levelname)-8s | %(name)s | %(message)s'
        )
        file_handler.setFormatter(file_formatter)
        logger.addHandler(file_handler)
    
    
    if json_log:
        json_handler = JSONFileHandler(json_log)
        json_handler.setLevel(logging.INFO)
        logger.addHandler(json_handler)
    
    
    if queue:
        queue_handler = QueueHandler(queue)
        queue_handler.setLevel(logging.INFO)
        queue_formatter = logging.Formatter('%(asctime)s | %(message)s')
        queue_handler.setFormatter(queue_formatter)
        logger.addHandler(queue_handler)


class JSONFileHandler(logging.Handler):
   
    
    def __init__(self, filename: str):
        super().__init__()
        self.filename = filename
        self._ensure_file_exists()
        
    def _ensure_file_exists(self):
        
        if not os.path.exists(self.filename):
            with open(self.filename, 'w', encoding='utf-8') as f:
                json.dump([], f, ensure_ascii=False, indent=2)
    
    def emit(self, record):
        try:
            log_entry = {
                "timestamp": datetime.now().isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
                "module": record.module,
                "line": record.lineno
            }
            
           
            with open(self.filename, 'r', encoding='utf-8') as f:
                logs = json.load(f)
            
            
            logs.append(log_entry)
            
           
            if len(logs) > 1000:
                logs = logs[-1000:]
            
            
            with open(self.filename, 'w', encoding='utf-8') as f:
                json.dump(logs, f, ensure_ascii=False, indent=2)
                
        except Exception:
            pass


class QueueHandler(logging.Handler):
    
    
    def __init__(self, queue: Queue):
        super().__init__()
        self.queue = queue
        
    def emit(self, record):
        try:
            msg = self.format(record)
            self.queue.put_nowait(msg)
        except Exception:
            pass


class UserAgentManager:
    
    BROWSERS = {
        'chrome': {
            'templates': [
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{version} Safari/537.36",
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{version} Safari/537.36",
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{version} Safari/537.36",
            ],
            'icon': '🌐'
        },
        'firefox': {
            'templates': [
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:{version}) Gecko/20100101 Firefox/{version}",
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:{version}) Gecko/20100101 Firefox/{version}",
                "Mozilla/5.0 (X11; Linux i686; rv:{version}) Gecko/20100101 Firefox/{version}",
            ],
            'icon': '🦊'
        },
        'safari': {
            'templates': [
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/{version} Safari/605.1.15",
            ],
            'icon': '🧭'
        },
        'edge': {
            'templates': [
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chrome_version} Safari/537.36 Edg/{edge_version}",
            ],
            'icon': '🌍'
        }
    }
    
    def __init__(self, custom_file: Optional[str] = None):
        self.agents: List[str] = []
        self.custom_agents: List[str] = []
        self.load_agents(custom_file)
        self._lock = asyncio.Lock()
        
    def load_agents(self, custom_file: Optional[str] = None):
        if custom_file and Path(custom_file).exists():
            with open(custom_file, 'r', encoding='utf-8') as f:
                self.custom_agents = [line.strip() for line in f if line.strip()]
            logging.info(f"{Colors.GREEN}✅ {len(self.custom_agents)} custom User-Agent yüklendi{Colors.END}")
        
        self._generate_modern_agents()
        
    def _generate_modern_agents(self, count: int = 100):
        agents = []
        
        for _ in range(count):
            browser = random.choice(list(self.BROWSERS.keys()))
            data = self.BROWSERS[browser]
            template = random.choice(data['templates'])
            
            if browser == 'chrome':
                version = f"{random.randint(120, 130)}.0.{random.randint(6000, 6500)}.{random.randint(100, 200)}"
                agents.append(template.format(version=version))
            elif browser == 'firefox':
                version = f"{random.randint(110, 125)}.0"
                agents.append(template.format(version=version))
            elif browser == 'safari':
                version = f"{random.randint(15, 17)}.{random.randint(0, 5)}"
                agents.append(template.format(version=version))
            elif browser == 'edge':
                chrome_version = f"{random.randint(120, 130)}.0.{random.randint(6000, 6500)}.{random.randint(100, 200)}"
                edge_version = f"{random.randint(115, 125)}.0.{random.randint(1800, 1900)}.{random.randint(50, 100)}"
                agents.append(template.format(chrome_version=chrome_version, edge_version=edge_version))
        
        self.agents = agents + self.custom_agents
        logging.info(f"{Colors.GREEN}✅ Toplam {len(self.agents)} User-Agent hazır{Colors.END}")
    
    async def get_random(self) -> str:
        async with self._lock:
            return random.choice(self.agents) if self.agents else generate_user_agent()
    
    async def get_rotated(self, count: int) -> List[str]:
        async with self._lock:
            if len(self.agents) < count:
                return random.choices(self.agents, k=count)
            return random.sample(self.agents, count)


def generate_user_agent() -> str:
    chrome_version = f"{random.randint(120, 130)}.0.{random.randint(6000, 6500)}.{random.randint(100, 200)}"
    platforms = [
        f"Windows NT {random.choice(['10.0', '11.0'])}; Win64; x64",
        "Macintosh; Intel Mac OS X 10_15_7",
        "X11; Linux x86_64",
        "iPhone; CPU iPhone OS 17_{} like Mac OS X".format(random.randint(0, 5)),
    ]
    platform = random.choice(platforms)
    return f"Mozilla/5.0 ({platform}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{chrome_version} Safari/537.36"


class ProxyPool:
    """Proxy havuzu. Boş havuz = proxysiz (doğrudan) mod; bu mod tam desteklidir."""

    def __init__(
        self,
        proxy_file: Optional[str] = None,
        cooldown: float = 45.0,
        max_failures: int = 3,
        test_timeout: float = 5.0
    ):
        self.cooldown = max(0.0, cooldown)
        self.max_failures = max(1, int(max_failures or 3))
        self.test_timeout = max(1.0, float(test_timeout or 5.0))
        self.proxies: List[ProxyEntry] = []
        self.proxy_file_path: Optional[str] = None
        self._lock = asyncio.Lock()
        self._healthy_proxies: Set[str] = set()
        self._dead_proxies: Set[str] = set()
        self._rr_index = 0
        self._direct_warning_shown = False

        if proxy_file:
            self.load_from_file(proxy_file)
        else:
            default_files = ["proxy.txt", "proxies.txt", "proxy_list.txt"]
            found = False
            for default_file in default_files:
                if os.path.exists(default_file):
                    logging.info(f"{Colors.GREEN}✅ Proxy dosyası otomatik bulundu: {default_file}{Colors.END}")
                    self.load_from_file(default_file)
                    found = True
                    break

            if not found:
                logging.info(f"{Colors.YELLOW}ℹ️ Proxy dosyası yok, proxysiz (doğrudan) mod aktif{Colors.END}")

    @property
    def has_proxies(self) -> bool:
        return bool(self.proxies)

    def load_from_file(self, path: str) -> None:
        if not os.path.exists(path):
            logging.warning(f"{Colors.YELLOW}⚠️ Proxy dosyası bulunamadı: {path}, proxysiz (doğrudan) mod aktif{Colors.END}")
            return

        try:
            # utf-8-sig: Windows'ta BOM'lu kaydedilen listelerde ilk satır bozulmasın.
            with open(path, 'r', encoding='utf-8-sig', errors='replace') as f:
                lines = []
                for raw in f:
                    line = raw.strip()
                    if not line or line.startswith('#'):
                        continue
                    lines.append(line)
        except OSError as e:
            logging.warning(
                f"{Colors.YELLOW}⚠️ Proxy dosyası okunamadı ({path}): {e}; "
                f"proxysiz (doğrudan) mod çalışacak{Colors.END}"
            )
            return

        self.proxy_file_path = path

        valid_count = 0
        invalid_count = 0
        seen: Set[str] = set()
        for line in lines:
            entry = self._parse_proxy_line(line)
            if entry is None:
                invalid_count += 1
            elif entry.url not in seen:
                seen.add(entry.url)
                self.proxies.append(entry)
                valid_count += 1

        if valid_count > 0:
            logging.info(f"{Colors.GREEN}✅ {valid_count} geçerli proxy yüklendi{Colors.END}")
        if invalid_count > 0:
            logging.warning(f"{Colors.YELLOW}⚠️ {invalid_count} geçersiz proxy satırı atlandı{Colors.END}")
        if valid_count == 0:
            logging.warning(f"{Colors.YELLOW}⚠️ Hiç geçerli proxy bulunamadı, proxysiz (doğrudan) mod çalışacak{Colors.END}")

    def _parse_proxy_line(self, line: str) -> Optional[ProxyEntry]:
        try:
            raw = line.strip()
            if not raw or raw.startswith('#'):
                return None

            proxy_type = ProxyType.HTTP
            rest = raw
            lower = rest.lower()
            if lower.startswith('socks4://'):
                proxy_type = ProxyType.SOCKS4
                rest = rest[9:]
            elif lower.startswith('socks5://'):
                proxy_type = ProxyType.SOCKS5
                rest = rest[9:]
            elif lower.startswith('socks5h://'):
                proxy_type = ProxyType.SOCKS5
                rest = rest[10:]
            elif lower.startswith('http://'):
                rest = rest[7:]
            elif lower.startswith('https://'):
                rest = rest[8:]
            rest = rest.strip()
            if not rest:
                return None

            username: Optional[str] = None
            password: Optional[str] = None
            if '@' in rest:
                auth, address = rest.rsplit('@', 1)
                if ':' in auth:
                    username, password = auth.split(':', 1)
                else:
                    username, password = auth, ''
            else:
                address = rest

            address = address.split('/', 1)[0]
            if address.startswith('['):
                end = address.find(']')
                if end == -1:
                    return None
                ip = address[1:end]
                remainder = address[end + 1:]
                if not remainder.startswith(':'):
                    return None
                port = int(remainder[1:])
            else:
                if ':' not in address:
                    return None
                ip, port_str = address.rsplit(':', 1)
                port = int(port_str)

            ip = ip.strip()
            if not ip or not (1 <= port <= 65535):
                return None

            return ProxyEntry(
                raw=raw,
                ip=ip,
                port=port,
                username=username,
                password=password,
                proxy_type=proxy_type,
            )
        except Exception as e:
            logging.debug(f"Proxy parse hatası: {line} -> {e}")
            return None

    def _recover_expired(self, now: datetime) -> None:
        for p in self.proxies:
            if p.cooldown_until is not None and now >= p.cooldown_until:
                p.cooldown_until = None
                if p.metrics.consecutive_failures >= self.max_failures:
                    # Yarı-açık mod: cooldown bitince tekrar bir şans
                    p.metrics.consecutive_failures = self.max_failures - 1
                self._dead_proxies.discard(p.raw)

    def _available(self, now: datetime) -> List[ProxyEntry]:
        return [p for p in self.proxies if p.is_active and not p.is_on_cooldown()]

    async def get_proxy(self, strategy: str = 'smart') -> Optional[ProxyEntry]:
        async with self._lock:
            if not self.proxies:
                # Proxysiz mod: doğrudan bağlantı için None döner.
                return None

            now = datetime.now()
            self._recover_expired(now)
            available = self._available(now)

            if not available:
                if not self._direct_warning_shown:
                    self._direct_warning_shown = True
                    logging.warning(
                        f"{Colors.YELLOW}⚠️ Tüm proxy'ler geçici olarak kullanılamaz; "
                        f"bağlantılar proxysiz (doğrudan) yapılacak{Colors.END}"
                    )
                return None

            self._direct_warning_shown = False

            if strategy == 'round_robin':
                proxy = available[self._rr_index % len(available)]
                self._rr_index = (self._rr_index + 1) % len(available)
            elif strategy == 'smart':
                def score(p: ProxyEntry) -> float:
                    success_score = p.success_rate / 100
                    usage_score = 1.0 / (p.metrics.total_requests + 1)
                    return success_score * 0.7 + usage_score * 0.3

                proxy = max(available, key=score)
            else:
                proxy = random.choice(available)

            proxy.metrics.total_requests += 1
            proxy.metrics.last_used = now
            return proxy

    async def mark_success(self, proxy: Optional[ProxyEntry]):
        if not proxy:
            return
        async with self._lock:
            proxy.metrics.successful_requests += 1
            proxy.metrics.consecutive_failures = 0
            proxy.cooldown_until = None
            self._healthy_proxies.add(proxy.raw)
            self._dead_proxies.discard(proxy.raw)

    async def mark_failure(self, proxy: Optional[ProxyEntry], error: Optional[str] = None):
        if not proxy:
            return
        async with self._lock:
            proxy.metrics.failed_requests += 1
            proxy.metrics.consecutive_failures += 1
            proxy.metrics.last_error = error
            now = datetime.now()
            failures = proxy.metrics.consecutive_failures
            if failures >= self.max_failures:
                extra = min(failures - self.max_failures, 4)
                cooldown_time = max(1.0, self.cooldown) * (2 ** extra)
                proxy.cooldown_until = now + timedelta(seconds=cooldown_time)
                self._dead_proxies.add(proxy.raw)
                self._healthy_proxies.discard(proxy.raw)
            else:
                proxy.cooldown_until = now + timedelta(seconds=min(5.0, max(1.0, self.cooldown / 5)))

    def display_proxy_list(self):
        if not self.proxies:
            print(f"{Colors.YELLOW}>> Proxy listesi boş, proxysiz (doğrudan) bağlantı kullanılacak{Colors.END}")
            return

        now = datetime.now()
        self._recover_expired(now)
        working = len(self._available(now))
        on_cooldown = len([p for p in self.proxies if p.is_on_cooldown()])
        dead = len([p for p in self.proxies if p.metrics.consecutive_failures >= self.max_failures])

        print(f"\n{Colors.CYAN}>> PROXY DURUMU ({len(self.proxies)} toplam){Colors.END}")
        print(f"{Colors.WHITE}{'~'*60}{Colors.END}")
        print(f"{Colors.GREEN}✅ Çalışan: {working}{Colors.END} | {Colors.YELLOW}⏳ Cooldown: {on_cooldown}{Colors.END} | {Colors.RED}❌ Ölü: {dead}{Colors.END}")
        print(f"{Colors.WHITE}{'~'*60}{Colors.END}")

        if working == 0:
            print(f"{Colors.YELLOW}⚠️  Şu an çalışan proxy yok; proxysiz (doğrudan) mod kullanılacak.{Colors.END}")

        print(f"\n{Colors.CYAN}>> İLK 10 PROXY{Colors.END}")
        for i, proxy in enumerate(self.proxies[:10], 1):
            if proxy.is_on_cooldown():
                status = f"{Colors.YELLOW}[COOLDOWN]{Colors.END}"
            elif proxy.metrics.consecutive_failures >= self.max_failures:
                status = f"{Colors.RED}[ÖLÜ]{Colors.END}"
            else:
                status = f"{Colors.GREEN}[OK]{Colors.END}"

            print(f"{status} {i:2d}. {proxy.proxy_type.value}://{proxy.ip}:{proxy.port} | Başarı: %{proxy.success_rate:.1f} | İstek: {proxy.metrics.total_requests}")

        if len(self.proxies) > 10:
            print(f"{Colors.WHITE}... ve {len(self.proxies) - 10} proxy daha var{Colors.END}")
        print()

    @property
    def stats(self) -> Dict[str, Any]:
        now = datetime.now()
        self._recover_expired(now)
        available = self._available(now)
        on_cooldown = len([p for p in self.proxies if p.is_on_cooldown()])
        dead = len([
            p for p in self.proxies
            if p.metrics.consecutive_failures >= self.max_failures and p.is_on_cooldown()
        ])
        return {
            "total": len(self.proxies),
            "healthy": len(available),
            "dead": dead,
            "cooldown": on_cooldown,
            "avg_success_rate": sum(p.success_rate for p in self.proxies) / len(self.proxies) if self.proxies else 0
        }

    async def validate_proxies(self, max_concurrent: int = 50, verbose: bool = False,
                               save_path: Optional[str] = None) -> None:
        """Proxy'leri test eder; kaynak dosyaya ASLA dokunmaz. İstenirse ayrı dosyaya yazar."""
        if not self.proxies:
            return

        total = len(self.proxies)
        print(f"\n{Colors.CYAN}{'='*70}{Colors.END}")
        print(f"{Colors.BOLD}{Colors.YELLOW}🔍 PROXY DOĞRULAMA ({total} proxy){Colors.END}")
        print(f"{Colors.CYAN}{'='*70}{Colors.END}\n")

        semaphore = asyncio.Semaphore(max(1, max_concurrent))

        async def test_proxy(proxy: ProxyEntry) -> bool:
            async with semaphore:
                if proxy.proxy_type == ProxyType.HTTP:
                    try:
                        timeout = aiohttp.ClientTimeout(total=self.test_timeout + 3.0)
                        async with aiohttp.ClientSession(timeout=timeout) as session:
                            async with session.get(
                                KICK_ORIGIN + "/",
                                proxy=proxy.url,
                                allow_redirects=False,
                                headers={"User-Agent": "Mozilla/5.0"},
                            ) as response:
                                # 407 = proxy kimlik doğrulaması başarısız; proxy çalışmıyor say.
                                return response.status < 500 and response.status != 407
                    except Exception:
                        return False

                # SOCKS: aiohttp ek paket olmadan SOCKS konuşamaz; en azından TCP erişimi kontrol edilir.
                try:
                    reader, writer = await asyncio.wait_for(
                        asyncio.open_connection(proxy.ip, proxy.port),
                        timeout=min(self.test_timeout, 5.0),
                    )
                    writer.close()
                    with contextlib.suppress(Exception):
                        await writer.wait_closed()
                    return True
                except Exception:
                    return False

        results = await asyncio.gather(*(test_proxy(p) for p in self.proxies), return_exceptions=True)
        working = [p for p, ok in zip(self.proxies, results) if ok is True]
        failed = total - len(working)

        print(f"\n{Colors.GREEN}✅ Çalışan: {len(working)}{Colors.END} | {Colors.RED}❌ Erişilemeyen: {failed}{Colors.END}")
        if total:
            print(f"{Colors.YELLOW}📈 Başarı: %{(len(working) / total * 100):.1f}{Colors.END}")

        self.proxies = working
        self._healthy_proxies = set()
        self._dead_proxies = set()

        if save_path and working:
            try:
                with open(save_path, 'w', encoding='utf-8') as f:
                    f.write(f"# Doğrulanmış proxy'ler - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                    for p in working:
                        f.write(f"{p.raw}\n")
                print(f"{Colors.GREEN}✅ Çalışan proxy'ler kaydedildi: {save_path}{Colors.END}")
            except Exception as e:
                print(f"{Colors.RED}❌ Doğrulama dosyası yazılamadı: {e}{Colors.END}")

        if not working:
            print(f"{Colors.YELLOW}⚠️ Çalışan proxy yok; proxysiz (doğrudan) mod kullanılacak.{Colors.END}")
        print()


class TokenBucket:
    """Basit token bucket; rate/capacity kilitlenmeden güncellenebilir."""

    def __init__(self, rate: float, capacity: Optional[float] = None):
        self.rate = max(0.01, float(rate))
        self.capacity = max(self.rate, float(capacity) if capacity else self.rate)
        self.tokens = self.capacity
        self.last_update = time.monotonic()

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self.last_update
        if elapsed > 0:
            self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
            self.last_update = now

    async def acquire(self, tokens: float = 1.0) -> None:
        tokens = min(max(tokens, 0.0), self.capacity)
        while True:
            self._refill()
            if self.tokens >= tokens:
                self.tokens -= tokens
                return
            wait = (tokens - self.tokens) / self.rate
            await asyncio.sleep(min(max(wait, 0.01), 1.0))


class AdaptiveRateLimiter:
    """Kayan pencereli uyarlanabilir hız sınırlayıcı + global 429 molası."""

    def __init__(self, initial_rate: float, min_rate: float = 1.0, max_rate: float = 1000.0,
                 window: float = 60.0):
        initial_rate = max(0.1, float(initial_rate))
        self.min_rate = max(0.1, min(float(min_rate), initial_rate))
        self.max_rate = max(initial_rate, float(max_rate))
        self.current_rate = initial_rate
        self.window = max(5.0, float(window))
        self._events: deque = deque()
        self._bucket = TokenBucket(initial_rate)
        self._pause_until = 0.0
        self._last_adjustment = time.monotonic()
        self._rl_strikes = 0

    @property
    def error_rate(self) -> float:
        now = time.monotonic()
        self._prune(now)
        total = len(self._events)
        if total == 0:
            return 0.0
        return sum(1 for _, is_err in self._events if is_err) / total

    def _prune(self, now: float) -> None:
        cutoff = now - self.window
        while self._events and self._events[0][0] < cutoff:
            self._events.popleft()

    async def acquire(self) -> None:
        while True:
            now = time.monotonic()
            remaining = self._pause_until - now
            if remaining <= 0:
                break
            await asyncio.sleep(min(remaining, 1.0))
        await self._bucket.acquire()
        self._maybe_adjust()

    async def record_success(self) -> None:
        now = time.monotonic()
        self._events.append((now, False))
        self._prune(now)

    async def record_error(self) -> None:
        now = time.monotonic()
        self._events.append((now, True))
        self._prune(now)

    def pause(self, seconds: float) -> None:
        seconds = max(0.0, float(seconds))
        self._pause_until = max(self._pause_until, time.monotonic() + seconds)

    def rate_limit_pause(self, retry_after: Optional[float] = None) -> float:
        """429 sonrası tüm worker'lar için üstel global mola; uygulanan süreyi döndürür."""
        self._rl_strikes = min(self._rl_strikes + 1, 6)
        delay = float(retry_after) if retry_after else min(120.0, 15.0 * (2 ** (self._rl_strikes - 1)))
        delay += random.uniform(0.0, 3.0)
        self.pause(delay)
        return delay

    def reset_rate_limit(self) -> None:
        self._rl_strikes = 0

    def _maybe_adjust(self) -> None:
        now = time.monotonic()
        if now - self._last_adjustment < 5.0:
            return
        self._last_adjustment = now
        self._prune(now)
        total = len(self._events)
        if total < 5:
            return
        rate = sum(1 for _, is_err in self._events if is_err) / total
        new_rate = self.current_rate
        if rate > 0.2:
            new_rate = max(self.min_rate, self.current_rate * 0.75)
        elif rate < 0.05:
            new_rate = min(self.max_rate, self.current_rate * 1.1)
        if abs(new_rate - self.current_rate) > 1e-6:
            self.current_rate = new_rate
            self._bucket.rate = new_rate
            self._bucket.capacity = new_rate
            self._bucket.tokens = min(self._bucket.tokens, new_rate)
            logging.debug(f"🚦 HTTP hızı güncellendi: {new_rate:.2f}/sn (pencere hata: %{rate * 100:.1f})")


class PrioritySemaphore:
    """İptal güvenli semafor (FIFO; priority parametresi geriye dönük uyumluluk için)."""

    def __init__(self, value: int = 1):
        self.value = max(0, int(value))
        self.initial_value = max(0, int(value))
        self._permits = self.value
        self._high_waiters: deque = deque()
        self._low_waiters: deque = deque()

    async def acquire(self, priority: bool = False) -> None:
        if self._permits > 0:
            self._permits -= 1
            self.value = self._permits
            return
        fut = asyncio.get_running_loop().create_future()
        (self._high_waiters if priority else self._low_waiters).append(fut)
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                # İzin bize verilmişti ama görev iptal edildi: izni geri bırak.
                self.release()
            raise

    def release(self) -> None:
        while True:
            queue = self._high_waiters if self._high_waiters else self._low_waiters
            if not queue:
                self._permits += 1
                self.value = self._permits
                return
            fut = queue.popleft()
            if fut.done():
                continue
            fut.set_result(True)
            return

    @contextlib.asynccontextmanager
    async def guard(self, priority: bool = False):
        await self.acquire(priority)
        try:
            yield
        finally:
            self.release()


class StatsCollector:
    
    
    def __init__(self):
        self._stats = BotStats()
        self._lock = asyncio.Lock()
        self._listeners: List[Callable] = []
        self._snapshots: List[Dict] = []
        self._max_snapshots = 100
    
    async def record_connection_start(self) -> int:
        
        async with self._lock:
            self._stats.total_connections += 1
            self._stats.active_connections += 1
            return self._stats.total_connections
    
    async def record_connection_success(self, metrics: ConnectionMetrics):
        
        async with self._lock:
            self._stats.successful_connections += 1
            metrics.state = ConnectionState.STOPPED
            self._stats.connection_history.append(metrics)
            if len(self._stats.connection_history) > 1000:
                self._stats.connection_history = self._stats.connection_history[-1000:]
    
    async def record_connection_failure(self, metrics: Optional[ConnectionMetrics] = None):
        
        async with self._lock:
            self._stats.failed_connections += 1
            if metrics is not None:
                metrics.state = ConnectionState.FAILED
                self._stats.connection_history.append(metrics)
                if len(self._stats.connection_history) > 1000:
                    self._stats.connection_history = self._stats.connection_history[-1000:]
    
    async def record_connection_close(self):
        
        async with self._lock:
            self._stats.active_connections = max(0, self._stats.active_connections - 1)
    
    async def record_error(self, error_type: str):
        
        async with self._lock:
            self._stats.errors_by_type[error_type] += 1
    
    async def record_retry(self):
        
        async with self._lock:
            self._stats.total_retries += 1
    
    async def record_bytes(self, sent: int = 0, received: int = 0):
        
        async with self._lock:
            self._stats.total_bytes_sent += sent
            self._stats.total_bytes_received += received
    
    async def record_messages(self, sent: int = 0, received: int = 0):
        
        async with self._lock:
            self._stats.total_messages_sent += sent
            self._stats.total_messages_received += received
    
    async def take_snapshot(self) -> Dict:
        
        async with self._lock:
            snapshot = self._stats.to_dict()
            snapshot['timestamp'] = datetime.now().isoformat()
            
            self._snapshots.append(snapshot)
            if len(self._snapshots) > self._max_snapshots:
                self._snapshots = self._snapshots[-self._max_snapshots:]
            
            return snapshot
    
    async def get_stats(self) -> BotStats:
        
        async with self._lock:
            return self._stats
    
    def add_listener(self, callback: Callable):
        
        self._listeners.append(callback)
    
    async def notify_listeners(self):
        
        stats = await self.get_stats()
        for listener in self._listeners:
            try:
                if asyncio.iscoroutinefunction(listener):
                    await listener(stats)
                else:
                    listener(stats)
            except Exception as e:
                logging.error(f"Listener hatası: {e}")


class KickAPIClient:
    """Kick HTTP uçları için tls-client sarmalayıcısı (proxy'li veya proxysiz)."""

    def __init__(
        self,
        client_token: str,
        proxy: Optional[ProxyEntry] = None,
        timeout: int = 25
    ):
        self.client_token = client_token
        self.proxy = proxy
        self.timeout = max(5, int(timeout or 25))
        self.session: Optional[Any] = None
        self._create_session()

    def _create_session(self):
        try:
            self.session = tls_client.Session(
                client_identifier=TLS_CLIENT_IDENTIFIER,
                random_tls_extension_order=True
            )
        except ValueError:
            # Kurulu tls-client sürümü bu profili tanımıyorsa kütüphanenin varsayılanına düş.
            self.session = tls_client.Session(random_tls_extension_order=True)

        with contextlib.suppress(Exception):
            self.session.timeout_seconds = self.timeout

        self.session.headers.update({
            "User-Agent": KICK_API_USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
            "Origin": "https://kick.com",
            "Referer": "https://kick.com/",
            "Sec-Ch-Ua": '"Not_A Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"',
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"Windows"',
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-site",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        })

        if self.proxy is not None:
            # tls-client, proxy URL'sini http/https/socks5 şemalarıyla kabul eder.
            self.session.proxies = {
                "http": self.proxy.url,
                "https": self.proxy.url,
            }

    @staticmethod
    def _response_text(response: Any) -> str:
        try:
            text = response.text
            return text if isinstance(text, str) else str(text or "")
        except Exception:
            return ""

    @classmethod
    def _raise_for_status(cls, response: Any, what: str) -> int:
        status = getattr(response, "status_code", None)
        if status is None:
            status = getattr(response, "status", 0) or 0
        if status is None or int(status) < 400:
            return int(status or 0)

        body = cls._response_text(response)
        retry_after: Optional[float] = None
        raw_retry = _header_lookup(getattr(response, "headers", None), "Retry-After")
        if raw_retry:
            with contextlib.suppress(ValueError):
                retry_after = float(raw_retry)
        snippet = " ".join(body.split())[:160]
        message = f"{what} başarısız: HTTP {status}"
        if retry_after is not None:
            message += f" (Retry-After: {retry_after:g} sn)"
        if snippet:
            message += f" | {snippet}"
        raise KickAPIError(message, status=int(status), retry_after=retry_after, body=body)

    async def fetch_token(self) -> str:
        def _fetch():
            self.session.headers.update({"X-CLIENT-TOKEN": self.client_token})
            response = self.session.get(VIEWER_TOKEN_URL, timeout_seconds=self.timeout)
            self._raise_for_status(response, "Token isteği")

            try:
                data = response.json()
            except Exception as e:
                raise KickAPIError(f"Token yanıtı JSON değil: {e}") from e

            node = data.get("data") if isinstance(data, dict) else None
            token = node.get("token") if isinstance(node, dict) else None
            if not isinstance(token, str) or not token.strip():
                raise KickAPIError("Token yanıtında 'data.token' bulunamadı")
            return token.strip()

        return await asyncio.to_thread(_fetch)

    async def fetch_channel_info(self, channel: str) -> StreamInfo:
        def _fetch():
            url = KICK_CHANNEL_API.format(channel=quote(channel, safe=""))
            response = self.session.get(url, timeout_seconds=self.timeout)
            self._raise_for_status(response, f"Kanal isteği ({channel})")

            try:
                data = response.json()
            except Exception as e:
                raise KickAPIError(f"Kanal yanıtı JSON değil: {e}") from e

            if not isinstance(data, dict):
                raise KickAPIError("Kanal yanıtı beklenmedik biçimde")

            root: Dict[str, Any] = data
            inner = data.get("data")
            if not data.get("id") and isinstance(inner, dict):
                root = inner

            channel_id = root.get("id") or data.get("id")
            if not channel_id:
                raise KickAPIError(f"Kanal ID'si bulunamadı: {channel}")

            live = data.get("livestream")
            if live is None:
                live = root.get("livestream")
            if not isinstance(live, dict):
                raise ChannelOfflineError(f"{channel} şu an yayında değil")
            if live.get("is_live") is False:
                raise ChannelOfflineError(f"{channel} şu an yayında değil")

            try:
                livestream_id = int(live.get("id") or root.get("livestream_id") or data.get("livestream_id") or 0)
            except (TypeError, ValueError):
                livestream_id = 0
            if livestream_id <= 0:
                raise KickAPIError("Kanal yanıtında 'livestream.id' bulunamadı")

            vod_id = live.get("vod_id")
            if not isinstance(vod_id, str):
                vod_id = "" if vod_id is None else str(vod_id)

            category = ""
            categories = live.get("categories")
            if isinstance(categories, list) and categories:
                first = categories[0]
                if isinstance(first, dict):
                    category = str(first.get("name") or "")
            if not category:
                cat = live.get("category") or root.get("category")
                if isinstance(cat, dict):
                    category = str(cat.get("name") or "")

            user = root.get("user") if isinstance(root.get("user"), dict) else {}
            streamer_name = str(user.get("username") or root.get("slug") or channel)
            started_raw = live.get("started_at") or live.get("start_time") or root.get("started_at")
            tags = live.get("tags") if isinstance(live.get("tags"), list) else root.get("tags")
            if not isinstance(tags, list):
                tags = []

            try:
                viewer_count = int(live.get("viewer_count") or 0)
            except (TypeError, ValueError):
                viewer_count = 0

            try:
                channel_id_int = int(channel_id)
            except (TypeError, ValueError) as e:
                raise KickAPIError(f"Kanal ID'si sayı değil: {channel_id!r}") from e

            return StreamInfo(
                channel_id=channel_id_int,
                channel_name=channel,
                stream_title=str(live.get("session_title") or root.get("session_title") or ""),
                streamer_name=streamer_name,
                category=category or "Unknown",
                tags=tags,
                viewer_count=viewer_count,
                started_at=_parse_iso_datetime(started_raw if isinstance(started_raw, str) else None),
                quality_options=[],
                playback_url=str(root.get("playback_url") or ""),
                livestream_id=livestream_id,
                vod_id=vod_id,
                is_live=True,
            )

        return await asyncio.to_thread(_fetch)

    def close(self):
        session = self.session
        self.session = None
        if session is not None:
            with contextlib.suppress(Exception):
                session.close()


class WebSocketConnection:
    """Kick viewer WebSocket oturumu (web istemcisinin izleme protokolü).

    Protokol:
      - bağlanınca hemen  user_event / tracking.user.watch.livestream  +  channel_handshake
      - periyodik: watch event (varsayılan 120 sn), handshake (15 sn), ping (30 sn)
      - sunucu sadece ping'e {"type":"pong"} ile cevap verir; 75 sn sessizlik = ölü bağlantı
      - ayrılırken: channel_disconnect
    """

    def __init__(
        self,
        connection_id: int,
        token: str,
        channel_id: int,
        livestream_id: int,
        vod_id: str,
        proxy: Optional[ProxyEntry],
        user_agent: str,
        stats: StatsCollector,
        settings: 'BotSettings'
    ):
        self.id = connection_id
        self.token = token
        self.channel_id = int(channel_id)
        self.livestream_id = int(livestream_id or 0)
        self.vod_id = str(vod_id or "")
        self.proxy = proxy
        self.user_agent = user_agent
        self.stats = stats
        self.settings = settings

        self.ws: Optional[Any] = None
        self.metrics = ConnectionMetrics(
            connection_id=connection_id,
            start_time=datetime.now()
        )
        self.state = ConnectionState.INITIALIZING
        self.metrics.state = self.state
        self._stop_event = asyncio.Event()
        self._closed_event = asyncio.Event()
        # stop() veya sunucu kapanışından hangisi önce olursa maintain() uyansın.
        self._wake_event = asyncio.Event()
        self._reader_task: Optional[asyncio.Task] = None
        self._last_rx = time.monotonic()
        self._heard_from_server = False
        self._close_reason: Optional[str] = None
        self._last_error: Optional[str] = None
        self._ws_closed = False
        self._close_recorded = False
        self._proxy_connect_failed = False
        self._connected_at: Optional[float] = None
        self._ended_mono: Optional[float] = None
        self._next_watch = 0.0
        self._next_handshake = 0.0
        self._next_ping = 0.0

    @property
    def label(self) -> str:
        proxy_label = self.proxy.label if self.proxy else "proxysiz"
        label_text = f"[{self.id:04d} | {proxy_label[:20]}]"
        return Colors.rainbow_text(label_text, offset=self.id * 10)

    # ---------- zamanlama ----------
    def _ping_every(self) -> float:
        return max(5.0, float(getattr(self.settings, "ping_every", 30.0) or 30.0))

    def _handshake_every(self) -> float:
        return max(3.0, float(getattr(self.settings, "handshake_every", 15.0) or 15.0))

    def _watch_interval(self) -> float:
        return max(10.0, float(getattr(self.settings, "watch_event_interval", 120.0) or 120.0))

    def _silence_limit(self) -> float:
        fallback = float(getattr(self.settings, "silence_timeout", 75.0) or 75.0)
        return max(self._ping_every() * 2.0, fallback)

    # ---------- mesajlar ----------
    def _watch_event_payload(self, with_type: bool = True) -> str:
        body: Dict[str, Any] = {
            "name": "tracking.user.watch.livestream",
            "channel_id": self.channel_id,
            "livestream_id": self.livestream_id,
            "vod_id": self.vod_id,
        }
        if with_type:
            return json.dumps({"type": "user_event", "data": {"message": body}}, separators=(",", ":"))
        return json.dumps(body, separators=(",", ":"))

    def _handshake_payload(self) -> str:
        return json.dumps({
            "type": "channel_handshake",
            "data": {"message": {"channelId": str(self.channel_id)}},
        }, separators=(",", ":"))

    def _disconnect_payload(self) -> str:
        return json.dumps({
            "type": "channel_disconnect",
            "data": {"message": {"channelId": str(self.channel_id)}},
        }, separators=(",", ":"))

    async def _send(self, payload: str) -> None:
        ws = self.ws
        if ws is None:
            raise RuntimeError("WebSocket kapalı")
        await ws.send(payload)
        size = len(payload.encode("utf-8"))
        self.metrics.messages_sent += 1
        self.metrics.bytes_sent += size
        await self.stats.record_messages(sent=1)
        await self.stats.record_bytes(sent=size)

    # ---------- yaşam döngüsü ----------
    async def connect(self) -> bool:
        headers = {
            "User-Agent": self.user_agent,
            "Origin": KICK_ORIGIN,
            "Accept-Language": "en-US,en;q=0.9",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        }
        url = f"{VIEWER_WS_URL}?token={quote(self.token, safe='')}"

        connect_kwargs: Dict[str, Any] = {
            "additional_headers": headers,
            # Uygulama seviyesinde JSON ping gönderiyoruz; websockets'in kendi ping'i kapalı.
            "ping_interval": None,
            "open_timeout": self.settings.ws_timeout,
            "close_timeout": 5,
            "max_size": 2 ** 20,
            # Proxysiz modda proxy=None: ortam/sistem proxy'si araya girmesin, doğrudan çıksın.
            "proxy": self.proxy.ws_proxy if self.proxy else None,
        }

        try:
            self.state = ConnectionState.CONNECTING
            self.metrics.state = self.state
            self.ws = await connect(url, **connect_kwargs)

            now = time.monotonic()
            self._connected_at = now
            self._last_rx = now
            self.state = ConnectionState.CONNECTED
            self.metrics.state = self.state

            # Web istemcisi gibi: hemen watch event + handshake
            await self._send(self._watch_event_payload())
            await self._send(self._handshake_payload())

            self._next_watch = now + self._watch_interval() + random.uniform(0.0, 1.5)
            self._next_handshake = now + self._handshake_every()
            self._next_ping = now + self._ping_every()

            logging.debug(f"{self.label} {Colors.GREEN}✅ WebSocket bağlandı "
                          f"(ch={self.channel_id}, live={self.livestream_id}){Colors.END}")
            return True

        except Exception as e:
            self.state = ConnectionState.FAILED
            self.metrics.state = self.state
            self._last_error = f"{type(e).__name__}: {e}"
            # Yalnızca taşıma/proxy kaynaklı hataları proxy'ye yaz. Hedef sunucunun
            # HTTP el sıkışma reddi (InvalidStatus vb.) proxy'nin suçu değildir.
            exc_name = type(e).__name__
            self._proxy_connect_failed = bool(self.proxy) and (
                isinstance(e, (OSError, asyncio.TimeoutError, TimeoutError))
                or exc_name in ("ProxyError", "InvalidProxyStatus", "InvalidProxyMessage", "InvalidProxy")
            )
            self.metrics.errors.append((datetime.now(), self._last_error))
            logging.debug(f"{self.label} {Colors.RED}❌ Bağlantı hatası: {self._last_error}{Colors.END}")
            return False

    async def _reader_loop(self) -> None:
        try:
            while True:
                ws = self.ws
                if ws is None:
                    break
                message = await ws.recv()
                self._last_rx = time.monotonic()
                self._heard_from_server = True

                if isinstance(message, (bytes, bytearray)):
                    size = len(message)
                    text = message.decode("utf-8", "ignore")
                else:
                    text = str(message)
                    size = len(text.encode("utf-8"))

                self.metrics.messages_received += 1
                self.metrics.bytes_received += size
                await self.stats.record_messages(received=1)
                await self.stats.record_bytes(received=size)

                low = text.lower()
                if '"pong"' in low or low.strip() == "pong":
                    logging.debug(f"{self.label} 🏓 pong")
                else:
                    logging.debug(f"{self.label} ⬅️ {text[:200]}")
        except asyncio.CancelledError:
            raise
        except ConnectionClosed as e:
            code = getattr(e, "code", None)
            self._close_reason = f"sunucu bağlantıyı kapattı (kod={code})"
            self._closed_event.set()
            self._wake_event.set()
        except Exception as e:
            self._close_reason = f"okuma hatası: {type(e).__name__}: {e}"
            self._closed_event.set()
            self._wake_event.set()

    async def maintain(self) -> None:
        if self.ws is None:
            return

        self._reader_task = asyncio.create_task(self._reader_loop(), name=f"ws-reader-{self.id}")
        ping_every = self._ping_every()
        handshake_every = self._handshake_every()
        silence_limit = self._silence_limit()

        try:
            while not self._stop_event.is_set() and not self._closed_event.is_set():
                now = time.monotonic()

                # Sunucu hiç yanıt vermese bile (yarı-açık soket) sessizlik süresi dolar.
                if (now - self._last_rx) > silence_limit:
                    self._close_reason = f"sunucudan {silence_limit:.0f} sn yanıt yok (ölü bağlantı)"
                    break

                if now >= self._next_watch:
                    await self._send(self._watch_event_payload())
                    self._next_watch = now + self._watch_interval() + random.uniform(0.0, 1.5)

                if now >= self._next_handshake:
                    await self._send(self._handshake_payload())
                    self._next_handshake = now + handshake_every

                if now >= self._next_ping:
                    await self._send(json.dumps({"type": "ping"}, separators=(",", ":")))
                    self._next_ping = now + ping_every

                next_deadline = min(self._next_watch, self._next_handshake, self._next_ping,
                                    self._last_rx + silence_limit)
                timeout = max(0.05, min(2.0, next_deadline - time.monotonic()))

                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=timeout)
                    break
                except asyncio.TimeoutError:
                    continue

        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._close_reason = f"gönderim hatası: {type(e).__name__}: {e}"
            self.metrics.errors.append((datetime.now(), self._close_reason))
            logging.debug(f"{self.label} {Colors.RED}❌ Mesaj hatası: {self._close_reason}{Colors.END}")
        finally:
            await self._close_ws()

    async def _close_ws(self) -> None:
        if self._ws_closed:
            return
        ws = self.ws
        if ws is None:
            # Henüz bağlantı yok (ör. stop/connect yarışı). _ws_closed'i işaretleme;
            # connect tamamlanırsa maintain() çıkışta bu fonksiyonu tekrar çağırır.
            return
        self._ws_closed = True

        if not self._closed_event.is_set():
            # Kanaldan ayrılma sinyali gönder (sunucu zaten kapatmadıysa)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.send(self._disconnect_payload()), timeout=1.0)

        reader = self._reader_task
        if reader is not None and not reader.done():
            reader.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(reader, timeout=1.0)

        if ws is not None:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(ws.close(), timeout=2.0)

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        await self._close_ws()

    async def run(self) -> Tuple[bool, float, Optional[str]]:
        """(bağlandı_mı, bağlı_kalma_süresi, hata/sebep) döndürür."""
        await self.stats.record_connection_start()
        connected = False
        try:
            connected = await self.connect()
            if not connected:
                return False, 0.0, self._last_error

            await self.maintain()
            elapsed = time.monotonic() - (self._connected_at or time.monotonic())
            return True, elapsed, self._close_reason

        except asyncio.CancelledError:
            self._close_reason = self._close_reason or "görev iptal edildi"
            raise
        except Exception as e:
            self._close_reason = f"{type(e).__name__}: {e}"
            self.metrics.errors.append((datetime.now(), self._close_reason))
            await self.stats.record_error(type(e).__name__)
            elapsed = time.monotonic() - (self._connected_at or time.monotonic())
            return connected, elapsed, self._close_reason
        finally:
            await self._finalize(connected)

    async def _finalize(self, connected: bool) -> None:
        with contextlib.suppress(BaseException):
            await self._close_ws()

        if self._close_recorded:
            return
        self._close_recorded = True

        self._ended_mono = time.monotonic()
        self.metrics.end_time = datetime.now()
        if connected and self._connected_at is not None:
            active_seconds = max(0.0, self._ended_mono - self._connected_at)
        else:
            active_seconds = 0.0
        stable = connected and active_seconds >= self.settings.min_stable_seconds
        if self.state != ConnectionState.FAILED:
            self.state = ConnectionState.STOPPED
            self.metrics.state = self.state

        try:
            if stable:
                await self.stats.record_connection_success(self.metrics)
            else:
                await self.stats.record_connection_failure(self.metrics)
            await self.stats.record_connection_close()
        except Exception:
            pass


class ViewerWorker:
    """Tek bir izleyici oturumunu yöneten worker (kopunca yeniden bağlanır)."""

    def __init__(
        self,
        worker_id: int,
        channel: str,
        settings: 'BotSettings',
        proxy_pool: ProxyPool,
        http_gate: PrioritySemaphore,
        http_limiter: AdaptiveRateLimiter,
        stats: StatsCollector,
        ua_manager: UserAgentManager
    ):
        self.id = worker_id
        self.channel = channel
        self.settings = settings
        self.proxy_pool = proxy_pool
        self.http_gate = http_gate
        self.http_limiter = http_limiter
        self.stats = stats
        self.ua_manager = ua_manager

        self._stop_event = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self._connection: Optional[WebSocketConnection] = None
        self._retry_count = 0
        self._last_error: Optional[str] = None
        self._channel_info: Optional[StreamInfo] = None
        self._channel_info_at = 0.0
        self._offline_logged_at = 0.0
        self._last_failure_kind = "error"

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _api_call(self, factory: Callable[[], Any]):
        await self.http_limiter.acquire()
        async with self.http_gate.guard():
            return await factory()

    async def _handle_api_error(self, e: KickAPIError) -> None:
        self._last_error = str(e)
        await self.stats.record_error(f"HTTP_{e.status}" if e.status else type(e).__name__)

        if e.is_rate_limit:
            delay = self.http_limiter.rate_limit_pause(e.retry_after)
            logging.warning(
                f"{Colors.YELLOW}⏳ Kick hız sınırı (HTTP 429)! {delay:.0f} sn bekleniyor... "
                f"({str(e)[:140]}){Colors.END}"
            )
        elif e.is_blocked:
            delay = self.http_limiter.rate_limit_pause(e.retry_after or 30.0)
            logging.warning(
                f"{Colors.YELLOW}⛔ Kick erişimi engelledi (HTTP {e.status}); {delay:.0f} sn mola...{Colors.END}"
            )
        elif e.is_not_found:
            self.http_limiter.pause(30.0)
            logging.warning(f"{Colors.RED}❌ Kanal bulunamadı: {self.channel} (kanal adını kontrol et){Colors.END}")
        else:
            self.http_limiter.pause(5.0)
            logging.warning(f"{Colors.YELLOW}⚠️ API hatası: {str(e)[:180]}{Colors.END}")

    async def _prepare(self) -> Optional[Tuple[str, StreamInfo, Optional[ProxyEntry]]]:
        """Kanal bilgisi (önbellekli) + tek kullanımlık token hazırlar."""
        self._last_failure_kind = "error"
        proxy = await self.proxy_pool.get_proxy()

        if proxy is None and self.proxy_pool.has_proxies and self.settings.require_proxy:
            # Proxy zorunlu kılınmış: cooldown bitene kadar doğrudan bağlanma.
            self._last_failure_kind = "proxy_wait"
            await self.stats.record_retry()
            return None

        client: Optional[KickAPIClient] = None
        try:
            client = KickAPIClient(self.settings.client_token, proxy, self.settings.http_timeout)

            # 1) Kanal bilgisi (çevrimdışıysa token harcamadan bekle)
            now = time.monotonic()
            info = self._channel_info
            if info is None or (now - self._channel_info_at) >= self.settings.channel_info_ttl:
                try:
                    info = await self._api_call(lambda: client.fetch_channel_info(self.channel))
                    self._channel_info = info
                    self._channel_info_at = time.monotonic()
                    await self.proxy_pool.mark_success(proxy)
                    await self.http_limiter.record_success()
                except ChannelOfflineError as e:
                    self._channel_info = None
                    if proxy:
                        await self.proxy_pool.mark_success(proxy)
                    await self.http_limiter.record_success()
                    self._last_error = str(e)
                    self._last_failure_kind = "offline"
                    await self.stats.record_retry()
                    now_m = time.monotonic()
                    if now_m - self._offline_logged_at > 60.0:
                        self._offline_logged_at = now_m
                        logging.warning(f"{Colors.YELLOW}⏸️ {e} — yayının açılması bekleniyor...{Colors.END}")
                    return None
                except KickAPIError as e:
                    if proxy:
                        await self.proxy_pool.mark_success(proxy)
                    await self.http_limiter.record_error()
                    await self.stats.record_retry()
                    await self._handle_api_error(e)
                    return None

            if info is None or info.livestream_id <= 0:
                self._last_failure_kind = "offline"
                await self.stats.record_retry()
                return None

            # 2) Tek kullanımlık viewer token
            token = await self._api_call(lambda: client.fetch_token())
            await self.proxy_pool.mark_success(proxy)
            await self.http_limiter.record_success()
            self.http_limiter.reset_rate_limit()
            return token, info, proxy

        except KickAPIError as e:
            if proxy:
                await self.proxy_pool.mark_success(proxy)
            await self.http_limiter.record_error()
            await self.stats.record_retry()
            await self._handle_api_error(e)
            return None

        except Exception as e:
            # Ağ / proxy / TLS hatası
            await self.proxy_pool.mark_failure(proxy, f"{type(e).__name__}: {e}")
            await self.http_limiter.record_error()
            await self.stats.record_error(type(e).__name__)
            self._last_error = f"{type(e).__name__}: {e}"
            logging.debug(f"Worker {self.id} API/proxy hatası: {self._last_error}")
            await self.stats.record_retry()
            return None

        finally:
            if client is not None:
                client.close()

    def _get_retry_delay(self) -> float:
        base = random.uniform(*self.settings.retry_delay_range)
        exponent = min(max(self._retry_count - 1, 0), 5)
        return min(300.0, base * (2 ** exponent))

    async def run(self):
        first_attempt = True
        while not self._stop_event.is_set():
            try:
                if first_attempt:
                    first_attempt = False
                    await asyncio.sleep(random.uniform(*self.settings.ramp_delay_range))
                    if self._stop_event.is_set():
                        break

                prepared = await self._prepare()
                if self._stop_event.is_set():
                    break

                if prepared is None:
                    if self._last_failure_kind == "offline":
                        await asyncio.sleep(self.settings.offline_retry_delay)
                    elif self._last_failure_kind == "proxy_wait":
                        await asyncio.sleep(2.0)
                    else:
                        self._retry_count += 1
                        await asyncio.sleep(self._get_retry_delay())
                    continue

                token, info, proxy = prepared
                user_agent = await self.ua_manager.get_random()

                connection = WebSocketConnection(
                    connection_id=self.id,
                    token=token,
                    channel_id=info.channel_id,
                    livestream_id=info.livestream_id,
                    vod_id=info.vod_id,
                    proxy=proxy,
                    user_agent=user_agent,
                    stats=self.stats,
                    settings=self.settings,
                )
                self._connection = connection
                try:
                    connected, duration, error = await connection.run()
                finally:
                    self._connection = None

                if connected:
                    # Bağlanan oturum bitti; yeni yayın kimliği gerekebilir diye kanal
                    # bilgisini bir sonraki turda tazele.
                    self._channel_info_at = 0.0

                if self._stop_event.is_set():
                    break

                if connected and duration >= self.settings.min_stable_seconds:
                    if proxy:
                        await self.proxy_pool.mark_success(proxy)
                    self._retry_count = 0
                    self._last_error = None
                    await asyncio.sleep(random.uniform(*self.settings.ramp_delay_range))
                else:
                    if proxy and not connected and connection._proxy_connect_failed:
                        await self.proxy_pool.mark_failure(proxy, error or "ws_connect_failed")
                    if error:
                        self._last_error = error
                        logging.debug(f"Worker {self.id} oturum kısa/başarısız: {error}")
                    self._retry_count += 1
                    await self.stats.record_error("ws_connect_failed" if not connected else "ws_short_session")
                    await self.stats.record_retry()
                    await asyncio.sleep(self._get_retry_delay())

            except asyncio.CancelledError:
                break
            except Exception as e:
                logging.error(f"Worker {self.id} beklenmeyen hata: {type(e).__name__}: {e}")
                self._retry_count += 1
                await self.stats.record_error(type(e).__name__)
                await asyncio.sleep(self._get_retry_delay())

    async def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name=f"worker-{self.id}")

    async def stop(self):
        self._stop_event.set()

        connection = self._connection
        if connection is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(connection.stop(), timeout=2.0)

        task = self._task
        if task is not None and not task.done():
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(task), timeout=3.0)
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(task, timeout=1.0)


@dataclass
class BotSettings:
    channel: str
    viewer_goal: int
    max_concurrent: Optional[int] = None
    proxy_file: Optional[str] = None
    client_token: str = DEFAULT_CLIENT_TOKEN
    proxy_permits: int = 0
    # Eski ayarlar (geriye dönük uyumluluk için duruyor; protokol artık aşağıdaki
    # ping_every / handshake_every / watch_event_interval / silence_timeout'u kullanır)
    keepalive_range: Tuple[float, float] = (13.0, 21.0)
    ping_period: int = 6
    retry_delay_range: Tuple[float, float] = (2.0, 6.0)
    ramp_delay_range: Tuple[float, float] = (0.15, 0.75)
    status_interval: float = 30.0
    proxy_cooldown: float = 45.0
    http_timeout: int = 25
    ws_timeout: int = 30
    read_timeout: float = 10.0
    http_gate: Optional[int] = None
    http_rps: Optional[float] = None
    log_file: Optional[str] = None
    json_log: Optional[str] = None
    verbose: bool = False
    auto_start: bool = False
    user_agent_file: Optional[str] = None
    max_retries: int = 10
    # Kick viewer protokolü zamanlamaları
    ping_every: float = 30.0
    handshake_every: float = 15.0
    watch_event_interval: float = 120.0
    silence_timeout: float = 75.0
    # Davranış
    channel_info_ttl: float = 60.0
    offline_retry_delay: float = 15.0
    min_stable_seconds: float = MIN_STABLE_CONNECTION_SECONDS
    validate_proxies: bool = False
    require_proxy: bool = False

    def effective_concurrency(self, proxy_count: int) -> int:
        requested = self.max_concurrent or self.viewer_goal
        requested = max(1, min(requested, MAX_VIEWERS_LIMIT))
        if proxy_count > 0 and self.proxy_permits and self.proxy_permits > 0:
            requested = min(requested, max(1, proxy_count * self.proxy_permits))
        return requested

    def display(self):
        print(f"\n{Colors.CYAN}⚙️  BOT YAPILANDIRMASI{Colors.END}")
        print(f"{Colors.WHITE}{'='*60}{Colors.END}")
        print(f"{Colors.GREEN}📺 Kanal:{Colors.END} {self.channel}")
        print(f"{Colors.GREEN}🎯 Hedef:{Colors.END} {self.viewer_goal:,} izleyici")
        print(f"{Colors.GREEN}🌐 Proxy:{Colors.END} {self.proxy_file or 'Belirtilmedi (proxysiz mod)'}")
        print(f"{Colors.GREEN}📡 Watch event:{Colors.END} {self.watch_event_interval:.0f} sn | "
              f"handshake {self.handshake_every:.0f} sn | ping {self.ping_every:.0f} sn")
        print(f"{Colors.GREEN}🚦 HTTP Gate:{Colors.END} {self.http_gate or 'Otomatik'}")
        print(f"{Colors.GREEN}📊 HTTP RPS:{Colors.END} {self.http_rps or 'Otomatik'}")
        print(f"{Colors.WHITE}{'='*60}{Colors.END}\n")


class KickViewerBot:
    """Worker'ları, proxy havuzunu, istatistikleri ve izleme döngüsünü yönetir."""

    def __init__(self, settings: BotSettings):
        self.settings = settings
        self.proxy_pool = ProxyPool(settings.proxy_file, settings.proxy_cooldown)
        self.stats = StatsCollector()
        self.ua_manager = UserAgentManager(settings.user_agent_file)

        has_proxies = self.proxy_pool.has_proxies
        http_gate_size = self._calculate_http_gate_size()
        self.http_gate = PrioritySemaphore(http_gate_size)
        if settings.http_rps is not None:
            initial_rate = max(0.5, float(settings.http_rps))
        else:
            initial_rate = 120.0 if has_proxies else 30.0
        self.http_limiter = AdaptiveRateLimiter(
            initial_rate=initial_rate,
            min_rate=1.0,
            max_rate=max(initial_rate * 2.0, 200.0),
        )

        self.workers: List[ViewerWorker] = []
        self._stop_event = asyncio.Event()
        self._monitor_task: Optional[asyncio.Task] = None
        self._shutdown_lock = threading.Lock()
        self._shutdown_initiated = False
        self._cleaned = False

    def _calculate_http_gate_size(self) -> int:
        if self.settings.http_gate is not None:
            return max(1, int(self.settings.http_gate))
        goal = max(1, int(self.settings.viewer_goal))
        if self.proxy_pool.has_proxies:
            return min(goal, max(50, goal // 75))
        # Proxysiz mod: aynı IP'den aşırı eşzamanlı istek atmamak için daha küçük kapı
        return min(goal, max(8, min(32, goal // 100 or 1)))

    async def initialize(self):
        print_banner()

        # tls-client oturumu kurulabiliyor mu? (yanlış sürüm/profil varsa burada net hata ver)
        try:
            KickAPIClient(self.settings.client_token).close()
        except Exception as e:
            raise SystemExit(
                f"{Colors.RED}❌ tls-client oturumu kurulamadı: {e}{Colors.END}\n"
                f"{Colors.YELLOW}   Çözüm: pip install \"tls-client==2.0.0\" \"websockets>=15\" aiohttp{Colors.END}"
            )

        proxy_count = self.proxy_pool.stats['total']

        if proxy_count > 0 and self.settings.validate_proxies:
            save_path = None
            if self.proxy_pool.proxy_file_path:
                save_path = self.proxy_pool.proxy_file_path + ".validated.txt"
            await self.proxy_pool.validate_proxies(max_concurrent=50, verbose=self.settings.verbose, save_path=save_path)
            proxy_count = self.proxy_pool.stats['total']

            # Doğrulama sonrası nihai duruma göre HTTP kapısı/hızı yeniden ayarla.
            # (Örn. tüm proxy'ler elendiyse doğrudan modun düşük hızına dönmeliyiz.)
            self.http_gate = PrioritySemaphore(self._calculate_http_gate_size())
            if proxy_count == 0 and self.settings.http_rps is None:
                direct_rate = 30.0
                self.http_limiter.current_rate = direct_rate
                self.http_limiter.min_rate = min(self.http_limiter.min_rate, direct_rate)
                self.http_limiter.max_rate = max(60.0, direct_rate * 2.0)
                self.http_limiter._bucket.rate = direct_rate
                self.http_limiter._bucket.capacity = direct_rate
                self.http_limiter._bucket.tokens = min(self.http_limiter._bucket.tokens, direct_rate)

        if self.settings.require_proxy and proxy_count == 0:
            raise SystemExit(
                f"{Colors.RED}❌ --require-proxy verildi ama kullanılabilir proxy yok. "
                f"Proxy dosyasını kontrol et veya bu bayrağı kaldır.{Colors.END}"
            )

        worker_count = self.settings.effective_concurrency(proxy_count)
        print(f"{Colors.CYAN}🔄 {worker_count:,} worker oluşturuluyor...{Colors.END}")

        for i in range(worker_count):
            worker = ViewerWorker(
                worker_id=i + 1,
                channel=self.settings.channel,
                settings=self.settings,
                proxy_pool=self.proxy_pool,
                http_gate=self.http_gate,
                http_limiter=self.http_limiter,
                stats=self.stats,
                ua_manager=self.ua_manager,
            )
            self.workers.append(worker)

        print(f"{Colors.GREEN}✅ {worker_count:,} worker oluşturuldu{Colors.END}")

        if proxy_count > 0:
            proxy_text = f"{proxy_count} proxy ({self.proxy_pool.stats['healthy']} hazır)"
        else:
            proxy_text = "Proxysiz mod (doğrudan bağlantı)"

        wait_msg = "Hazır"
        print(f"\n{Colors.CYAN}⚙️  YAPILANDIRMA{Colors.END}")
        print(f"{Colors.WHITE}{'='*62}{Colors.END}")
        print(f"{Colors.GREEN}📺 Kanal:{Colors.END} {self.settings.channel}")
        print(f"{Colors.GREEN}🎯 Hedef:{Colors.END} {worker_count:,} worker / {self.settings.viewer_goal:,} izleyici")
        print(f"{Colors.GREEN}🌐 Proxy:{Colors.END} {proxy_text}")
        print(f"{Colors.GREEN}📡 Protokol:{Colors.END} watch={self.settings.watch_event_interval:.0f}sn | "
              f"handshake={self.settings.handshake_every:.0f}sn | ping={self.settings.ping_every:.0f}sn | "
              f"sessizlik={self.settings.silence_timeout:.0f}sn")
        print(f"{Colors.GREEN}🚦 HTTP:{Colors.END} eşzamanlı kapı={self.http_gate.initial_value} | "
              f"hız≈{self.http_limiter.current_rate:.0f}/sn | {wait_msg}")
        print(f"{Colors.WHITE}{'='*62}{Colors.END}\n")

        if proxy_count > 0:
            self.proxy_pool.display_proxy_list()

        print(f"{Colors.GREEN}✅ {worker_count:,} worker hazır{Colors.END}")
        if proxy_count > 0:
            print(f"{Colors.CYAN}ℹ️  {proxy_count} proxy ile başlanacak; her worker sırayla proxy kullanır "
                  f"(WebSocket dahil).{Colors.END}")
        else:
            print(f"{Colors.YELLOW}ℹ️  Proxysiz mod: API ve WebSocket bağlantıları doğrudan "
                  f"(kendi IP'nizden) yapılacak.{Colors.END}")
        print()

    async def _get_ip_info(self) -> dict:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get('https://ipapi.co/json/', timeout=aiohttp.ClientTimeout(total=3)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        ip = data.get('ip', 'Bilinmiyor')
                        city = data.get('city', '')
                        country = data.get('country_name', '')
                        location = f"{city}, {country}" if city and country else country or 'Bilinmiyor'
                        return {'ip': ip, 'location': location}
        except Exception:
            pass

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get('https://api.ipify.org?format=json', timeout=aiohttp.ClientTimeout(total=2)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return {'ip': data.get('ip', 'Bilinmiyor'), 'location': 'Bilinmiyor'}
        except Exception:
            pass

        return {'ip': 'Bilinmiyor', 'location': 'Bilinmiyor'}

    async def monitor_stats(self):
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.settings.status_interval)
                break
            except asyncio.TimeoutError:
                pass

            stats = await self.stats.get_stats()
            proxy_stats = self.proxy_pool.stats

            print(f"\n{Colors.CYAN}{'='*70}{Colors.END}")
            print(f"{Colors.BOLD}{Colors.WHITE}📊 CANLI İSTATİSTİKLER{Colors.END}")
            print(f"{Colors.CYAN}{'='*70}{Colors.END}")

            print(f"{Colors.YELLOW}⏱️  Çalışma:{Colors.END} {stats.uptime_str}")

            active_color = Colors.GREEN if stats.active_connections > 0 else Colors.RED
            print(f"{active_color}🔗 Aktif:{Colors.END} {stats.active_connections}/{len(self.workers)}")
            print(f"{Colors.GREEN}✅ Başarılı:{Colors.END} {stats.successful_connections}")
            print(f"{Colors.RED}❌ Başarısız:{Colors.END} {stats.failed_connections}")
            print(f"{Colors.MAGENTA}🔄 Retry:{Colors.END} {stats.total_retries}")

            rate_color = Colors.GREEN if stats.success_rate > 80 else Colors.YELLOW if stats.success_rate > 50 else Colors.RED
            print(f"{rate_color}📈 Başarı Oranı:{Colors.END} %{stats.success_rate:.1f}")

            print(f"{Colors.BLUE}📥 Transfer:{Colors.END} ↓{stats.total_bytes_received/1024:.1f}KB ↑{stats.total_bytes_sent/1024:.1f}KB")

            if proxy_stats['total'] > 0:
                healthy_color = Colors.GREEN if proxy_stats['healthy'] > 0 else Colors.RED
                dead_color = Colors.RED if proxy_stats['dead'] > 0 else Colors.GREEN
                print(f"{healthy_color}🌐 Sağlıklı Proxy:{Colors.END} {proxy_stats['healthy']} "
                      f"{dead_color}Ölü:{Colors.END} {proxy_stats['dead']} "
                      f"{Colors.YELLOW}Cooldown:{Colors.END} {proxy_stats['cooldown']}")
            else:
                print(f"{Colors.YELLOW}🌐 Proxy:{Colors.END} Proxysiz mod (doğrudan bağlantı)")

            if stats.errors_by_type:
                print(f"\n{Colors.RED}⚠️  SON HATALAR:{Colors.END}")
                top_errors = sorted(stats.errors_by_type.items(), key=lambda x: x[1], reverse=True)[:5]
                for error, count in top_errors:
                    print(f"  {Colors.RED}•{Colors.END} {error}: {count}")

            print(f"{Colors.CYAN}{'='*70}{Colors.END}\n")

            await self.stats.notify_listeners()

    async def run(self):
        await self.initialize()

        if not self.settings.auto_start:
            print(f"\n{Colors.YELLOW}🚀 Başlatmak için ENTER'a basın (iptal için CTRL+C)...{Colors.END}")
            await asyncio.to_thread(input)
            print()

        loop = asyncio.get_running_loop()

        def signal_handler():
            with self._shutdown_lock:
                if not self._shutdown_initiated:
                    self._shutdown_initiated = True
                    loop.call_soon_threadsafe(self._stop_event.set)

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, signal_handler)
            except NotImplementedError:
                signal.signal(sig, lambda s, f: signal_handler())

        self._monitor_task = asyncio.create_task(self.monitor_stats())

        logging.info(f"{Colors.GREEN}🚀 {len(self.workers):,} worker başlatılıyor...{Colors.END}")
        for worker in self.workers:
            await worker.start()

        logging.info(f"{Colors.GREEN}✅ Tüm worker'lar aktif. Çıkmak için CTRL+C{Colors.END}\n")

        try:
            await self._stop_event.wait()
        except asyncio.CancelledError:
            pass
        finally:
            await self.cleanup()

    async def cleanup(self):
        if self._cleaned:
            return
        self._cleaned = True

        if self._shutdown_initiated:
            logging.info(f"{Colors.YELLOW}>> Kapatılıyor, lütfen bekleyin...{Colors.END}")

        if self._monitor_task and not self._monitor_task.done():
            self._monitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
                await asyncio.wait_for(self._monitor_task, timeout=2.0)

        logging.info(f"{Colors.YELLOW}>> {len(self.workers):,} işçi durduruluyor...{Colors.END}")

        stop_tasks = [worker.stop() for worker in self.workers]
        try:
            await asyncio.wait_for(
                asyncio.gather(*stop_tasks, return_exceptions=True),
                timeout=10.0
            )
        except asyncio.TimeoutError:
            logging.warning(f"{Colors.RED}>> Bazı işçiler zaman aşımına uğradı, zorla kapatılıyor...{Colors.END}")
            for worker in self.workers:
                if worker._task and not worker._task.done():
                    worker._task.cancel()

        stats = await self.stats.get_stats()

        print(f"\n{Colors.CYAN}{'='*70}{Colors.END}")
        print(f"{Colors.BOLD}{Colors.WHITE}📊 FİNAL İSTATİSTİKLERİ{Colors.END}")
        print(f"{Colors.CYAN}{'='*70}{Colors.END}")
        print(f"{Colors.YELLOW}⏱️  Çalışma:{Colors.END} {stats.uptime_str}")
        print(f"{Colors.GREEN}✅ Başarılı Bağlantı:{Colors.END} {stats.successful_connections}")
        print(f"{Colors.RED}❌ Başarısız Bağlantı:{Colors.END} {stats.failed_connections}")
        print(f"{Colors.MAGENTA}🔄 Toplam Retry:{Colors.END} {stats.total_retries}")
        print(f"{Colors.GREEN}📈 Başarı Oranı:{Colors.END} %{stats.success_rate:.1f}")
        print(f"{Colors.BLUE}📥 Toplam Transfer:{Colors.END} ↓{stats.total_bytes_received/1024:.1f}KB ↑{stats.total_bytes_sent/1024:.1f}KB")
        print(f"{Colors.CYAN}{'='*70}{Colors.END}\n")

        logging.info(f"{Colors.GREEN}✅ Bot durduruldu.{Colors.END}")

    async def stop(self):
        with self._shutdown_lock:
            if not self._shutdown_initiated:
                self._shutdown_initiated = True
                self._stop_event.set()
        await self.cleanup()


def load_config_file(path: str) -> Dict[str, Any]:
    
    config_path = Path(path)
    if not config_path.exists():
        raise SystemExit(f"❌ Konfigürasyon dosyası bulunamadı: {path}")
    
    with config_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    
    if not isinstance(data, dict):
        raise SystemExit("❌ Konfigürasyon dosyası JSON nesnesi olmalı")
    
    return data


def parse_args() -> BotSettings:

    parser = argparse.ArgumentParser(
        description="Kick.com Gelismis Asenkron Izleyici Botu",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Ornek:\n"
            "  python duskybot.py -c example -n 500\n"
            "  python duskybot.py -c example -n 1000 -p proxies.txt\n"
            "  python duskybot.py -c https://kick.com/example -n 1000          (proxysiz / dogrudan)\n"
            "  python duskybot.py -c example -n 1000 -p proxies.txt --validate-proxies\n"
        )
    )

    parser.add_argument("-c", "--channel",    type=str,   default=None,  help="Hedef Kick kanal adi veya URL")
    parser.add_argument("-n", "--viewers",    type=int,   default=None,  help="Gonderilecek izleyici sayisi")
    parser.add_argument("-p", "--proxy-file", dest="proxy_file", type=str, default=None, help="Proxy dosyasi (verilmezse proxysiz mod)")
    parser.add_argument("--config",           type=str,   default=None,  help="JSON config dosyasi")
    parser.add_argument("--client-token",     dest="client_token", type=str, default=None)
    parser.add_argument("--max-concurrent",   dest="max_concurrent", type=int, default=None)
    parser.add_argument("--proxy-permits",    dest="proxy_permits", type=int, default=None, help="Proxy basina izin verilen worker sayisi (0 = sinirsiz)")
    parser.add_argument("--keepalive",        nargs=2,    type=float,    default=None, help="(eski) kullanilmiyor; uyumluluk icin")
    parser.add_argument("--ping-period",      dest="ping_period", type=int, default=None, help="(eski) kullanilmiyor; --ping-every kullanin")
    parser.add_argument("--retry-delay",      dest="retry_delay", nargs=2, type=float, default=None)
    parser.add_argument("--ramp-delay",       dest="ramp_delay",  nargs=2, type=float, default=None)
    parser.add_argument("--status-interval",  dest="status_interval", type=float, default=None)
    parser.add_argument("--proxy-cooldown",   dest="proxy_cooldown", type=float, default=None)
    parser.add_argument("--http-timeout",     dest="http_timeout", type=int, default=None)
    parser.add_argument("--ws-timeout",       dest="ws_timeout",   type=int, default=None)
    parser.add_argument("--read-timeout",     dest="read_timeout", type=float, default=None, help="(eski) kullanilmiyor")
    parser.add_argument("--http-gate",        dest="http_gate",    type=int, default=None)
    parser.add_argument("--http-rps",         dest="http_rps",     type=float, default=None)
    parser.add_argument("--log-file",         dest="log_file",     type=str, default=None)
    parser.add_argument("--json-log",         dest="json_log",     type=str, default=None)
    parser.add_argument("--user-agent-file",  dest="user_agent_file", type=str, default=None)
    parser.add_argument("--max-retries",      dest="max_retries",  type=int, default=None)
    parser.add_argument("--auto-start",       dest="auto_start",   action="store_true", default=None)
    parser.add_argument("--verbose", "-v",    action="store_true", default=None)
    parser.add_argument("--quiet",  "-q",     action="store_true", default=None)
    parser.add_argument("--validate-proxies", dest="validate_proxies", action="store_true", default=None,
                        help="Proxy'leri baslamadan once test et (proxy.txt'yi degistirmez)")
    parser.add_argument("--require-proxy",    dest="require_proxy", action="store_true", default=None,
                        help="Proxy varsa proxysiz (dogrudan) baglantiya izin verme")
    # Viewer WebSocket protokolu zamanlamalari (varsayilanlar Kick web istemcisiyle ayni)
    parser.add_argument("--ping-every",       dest="ping_every", type=float, default=None, help="Kac sn'de bir ping (varsayilan 30)")
    parser.add_argument("--handshake-every",  dest="handshake_every", type=float, default=None, help="Kac sn'de bir handshake (varsayilan 15)")
    parser.add_argument("--watch-interval",   dest="watch_event_interval", type=float, default=None,
                        help="Kac sn'de bir watch event (varsayilan 120)")
    parser.add_argument("--silence-timeout",  dest="silence_timeout", type=float, default=None,
                        help="Sunucudan kac sn yanit gelmezse baglanti olü sayilsin (varsayilan 75)")
    parser.add_argument("--channel-info-ttl", dest="channel_info_ttl", type=float, default=None,
                        help="Kanal bilgisi onbellek suresi sn (varsayilan 60)")
    parser.add_argument("--offline-retry-delay", dest="offline_retry_delay", type=float, default=None,
                        help="Kanal yayinda degilken kac sn'de bir kontrol edilsin (varsayilan 15)")
    parser.add_argument("--min-stable",       dest="min_stable_seconds", type=float, default=None,
                        help="Baglanti en az kac sn ayakta kalirsa basarili sayilsin (varsayilan 5)")

    args = parser.parse_args()

    config: Dict[str, Any] = {}
    if args.config:
        config = load_config_file(args.config)

    channel = args.channel or config.get("channel")
    if not channel:
        print(f"\n{Colors.RED}")
        print(f"        ██████╗ ██╗   ██╗███████╗██╗  ██╗██╗   ██╗    ██████╗  ██████╗ ████████╗")
        print(f"        ██╔══██╗██║   ██║██╔════╝██║ ██╔╝╚██╗ ██╔╝    ██╔══██╗██╔═══██╗╚══██╔══╝")
        print(f"        ██║  ██║██║   ██║███████╗█████╔╝  ╚████╔╝     ██████╔╝██║   ██║   ██║   ")
        print(f"        ██║  ██║██║   ██║╚════██║██╔═██╗   ╚██╔╝      ██╔══██╗██║   ██║   ██║   ")
        print(f"        ██████╔╝╚██████╔╝███████║██║  ██╗   ██║       ██████╔╝╚██████╔╝   ██║   ")
        print(f"        ╚═════╝  ╚═════╝ ╚══════╝╚═╝  ╚═╝   ╚═╝       ╚═════╝  ╚═════╝    ╚═╝   ")
        print(f"{Colors.END}")

        print(f"{Colors.CYAN}{'~'*70}{Colors.END}")
        print(f"{Colors.BOLD}{Colors.MAGENTA}   📺 KANAL SEÇİMİ - HANGİ KANALA BASKIN YAPALIM?{Colors.END}")
        print(f"{Colors.CYAN}{'~'*70}{Colors.END}\n")

        print(f"   {Colors.WHITE}Kick kanalı adını yazın:{Colors.END} {Colors.YELLOW}(örnek: {Colors.GREEN}argoazap{Colors.YELLOW}){Colors.END}")

        print(f"\n{Colors.RED}      ██████╗ ██╗   ██╗███████╗██╗  ██╗██╗   ██╗    ██████╗  ██████╗ ████████╗{Colors.END}")
        print(f"{Colors.RED}      ██╔══██╗██║   ██║██╔════╝██║ ██╔╝╚██╗ ██╔╝    ██╔══██╗██╔═══██╗╚══██╔══╝{Colors.END}")
        print(f"{Colors.RED}      ██║  ██║██║   ██║███████╗█████╔╝  ╚████╔╝     ██████╔╝██║   ██║   ██║   {Colors.END}")
        print(f"{Colors.RED}      ██║  ██║██║   ██║╚════██║██╔═██╗   ╚██╔╝      ██╔══██╗██║   ██║   ██║   {Colors.END}")
        print(f"{Colors.RED}      ██████╔╝╚██████╔╝███████║██║  ██╗   ██║       ██████╔╝╚██████╔╝   ██║   {Colors.END}")
        print(f"{Colors.RED}      ╚═════╝  ╚═════╝ ╚══════╝╚═╝  ╚═╝   ╚═╝       ╚═════╝  ╚═════╝    ╚═╝   {Colors.END}\n")

        while True:
            channel_input = input(f"\n   {Colors.CYAN}➤ {Colors.END}").strip().lower()
            if clean_channel_name(channel_input):
                channel = channel_input
                break
            else:
                print(f"{Colors.RED}   ❌ Kanal adı lazım kanka{Colors.END}")

        print(f"\n   {Colors.GREEN}✓ Hedef kilitlendi → {Colors.BOLD}{Colors.CYAN}{clean_channel_name(str(channel))}{Colors.END}")
        print(f"{Colors.CYAN}{'~'*70}{Colors.END}\n")

    channel = clean_channel_name(str(channel))
    if not channel:
        raise SystemExit(f"{Colors.RED}   ❌ Kanal adı boş olamaz{Colors.END}")

    if args.viewers is not None:
        viewers = args.viewers
    elif "viewers" in config:
        viewers = config["viewers"]
    else:
        print(f"{Colors.CYAN}{'~'*70}{Colors.END}")
        print(f"{Colors.BOLD}{Colors.MAGENTA}   🎯 İZLENME HEDEFİ - KAÇ KİŞİYLE BASALIM?{Colors.END}")
        print(f"{Colors.CYAN}{'~'*70}{Colors.END}\n")

        print(f"   {Colors.WHITE}Kaç izlenme patlatacağız?{Colors.END}")
        print(f"   {Colors.YELLOW}💪 Cesur ol:{Colors.END} {Colors.GREEN}1000+{Colors.END} {Colors.YELLOW}|{Colors.END} {Colors.CYAN}🚀 Daha çok cesur ol:{Colors.END} {Colors.GREEN}10,000+{Colors.END} {Colors.YELLOW}|{Colors.END} {Colors.RED}🔥 Daha daha fazla:{Colors.END} {Colors.GREEN}50,000{Colors.END}")

        try:
            viewers = int(input(f"\n   {Colors.CYAN}➤ {Colors.END}").strip())
        except ValueError:
            raise SystemExit(f"\n{Colors.RED}   ❌ Rakam lazım kanka{Colors.END}\n")

        if viewers < 1:
            print(f"\n   {Colors.RED}❌ En az 1 olmalı, ciddiye al!{Colors.END}")
            viewers = 1
        elif viewers > MAX_VIEWERS_LIMIT:
            print(f"\n   {Colors.YELLOW}⚠ Çok yüksek! Maksimum {MAX_VIEWERS_LIMIT:,} olarak ayarlandı{Colors.END}")
            viewers = MAX_VIEWERS_LIMIT
        elif viewers < 100:
            print(f"\n   {Colors.YELLOW}💡 Sadece {viewers}? Daha fazla dene, {Colors.GREEN}1000+{Colors.YELLOW} öneriyoruz!{Colors.END}")

        print(f"\n   {Colors.GREEN}✓ Hedef kilitlendi → {Colors.BOLD}{Colors.CYAN}{viewers:,} izlenme{Colors.END} {Colors.RED}🔥{Colors.END}")
        print(f"{Colors.CYAN}{'~'*70}{Colors.END}\n")

    viewers = max(1, min(MAX_VIEWERS_LIMIT, int(viewers)))

    def pick(key: str, default: Any = None) -> Any:
        arg_value = getattr(args, key, None)
        if arg_value is not None:
            return arg_value
        return config.get(key, default)

    def pick_range(key: str, default: Tuple[float, float]) -> Tuple[float, float]:
        arg_value = getattr(args, key, None)
        if arg_value and len(arg_value) == 2:
            low, high = float(arg_value[0]), float(arg_value[1])
            return (low, high) if low <= high else (high, low)

        config_value = config.get(key)
        if config_value and len(config_value) == 2:
            low, high = float(config_value[0]), float(config_value[1])
            return (low, high) if low <= high else (high, low)

        return default

    return BotSettings(
        channel=channel,
        viewer_goal=viewers,
        max_concurrent=pick("max_concurrent"),
        proxy_file=pick("proxy_file"),
        client_token=pick("client_token", DEFAULT_CLIENT_TOKEN),
        proxy_permits=pick("proxy_permits", 0),
        keepalive_range=pick_range("keepalive", (13.0, 21.0)),
        ping_period=pick("ping_period", 6),
        retry_delay_range=pick_range("retry_delay", (2.0, 6.0)),
        ramp_delay_range=pick_range("ramp_delay", (0.15, 0.75)),
        status_interval=pick("status_interval", 30.0),
        proxy_cooldown=pick("proxy_cooldown", 45.0),
        http_timeout=pick("http_timeout", 25),
        ws_timeout=pick("ws_timeout", 30),
        read_timeout=pick("read_timeout", 10.0),
        http_gate=pick("http_gate"),
        http_rps=pick("http_rps"),
        log_file=pick("log_file"),
        json_log=pick("json_log"),
        verbose=bool(pick("verbose", False)) and not bool(args.quiet),
        auto_start=bool(pick("auto_start", False)),
        user_agent_file=pick("user_agent_file"),
        max_retries=pick("max_retries", 10),
        ping_every=pick("ping_every", 30.0),
        handshake_every=pick("handshake_every", 15.0),
        watch_event_interval=pick("watch_event_interval", 120.0),
        silence_timeout=pick("silence_timeout", 75.0),
        channel_info_ttl=pick("channel_info_ttl", 60.0),
        offline_retry_delay=pick("offline_retry_delay", 15.0),
        min_stable_seconds=pick("min_stable_seconds", MIN_STABLE_CONNECTION_SECONDS),
        validate_proxies=bool(pick("validate_proxies", False)),
        require_proxy=bool(pick("require_proxy", False)),
    )


async def async_main():
    bot: Optional[KickViewerBot] = None
    try:
        settings = parse_args()

        setup_logging(
            verbose=settings.verbose,
            log_file=settings.log_file,
            json_log=settings.json_log
        )

        bot = KickViewerBot(settings)
        await bot.run()

    except KeyboardInterrupt:
        logging.info(f"{Colors.YELLOW}⚠️ CTRL+C ile durduruldu{Colors.END}")
        if bot is not None:
            with contextlib.suppress(Exception):
                await bot.stop()

    except Exception as e:
        print(f"\n{Colors.RED}{'='*70}{Colors.END}")
        print(f"{Colors.RED}❌ KRITIK HATA{Colors.END}")
        print(f"{Colors.RED}{'='*70}{Colors.END}")
        print(f"{Colors.YELLOW}Hata: {e}{Colors.END}")
        print(f"{Colors.YELLOW}Tip: {type(e).__name__}{Colors.END}")

        import traceback
        print(f"\n{Colors.CYAN}Stack Trace:{Colors.END}")
        traceback.print_exc()

        print(f"\n{Colors.RED}{'='*70}{Colors.END}")
        print(f"{Colors.RED}{'='*70}{Colors.END}\n")

        if bot is not None:
            with contextlib.suppress(Exception):
                await bot.stop()

        with contextlib.suppress(Exception):
            input(f"\n{Colors.CYAN}Kapatmak için ENTER'a basın...{Colors.END}")
        sys.exit(1)


def main():
    if platform.system() == 'Windows':
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            
            def console_ctrl_handler(ctrl_type):
                if ctrl_type == 2:  # CTRL_CLOSE_EVENT
                    print(f"\n{Colors.YELLOW}⚠️ Kapatılıyor...{Colors.END}")
                    return True
                return False  # CTRL_C_EVENT: Python'un kendi handler'i calissin
            
            HANDLER_ROUTINE = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)
            handler = HANDLER_ROUTINE(console_ctrl_handler)
            kernel32.SetConsoleCtrlHandler(handler, 1)
        except Exception as e:
            print(f"{Colors.YELLOW}[UYARI] CTRL+C handler kurulamadı: {e}{Colors.END}")
    
    try:
        asyncio.run(async_main())
    except KeyboardInterrupt:
        print(f"\n{Colors.YELLOW}⚠️ Program sonlandırıldı.{Colors.END}")
    except SystemExit as e:
        if e.code and e.code != 0:
            sys.exit(e.code)
    except Exception as e:
        print(f"\n{Colors.RED}{'='*70}{Colors.END}")
        print(f"{Colors.RED}❌ MAIN FONKSIYON HATASI{Colors.END}")
        print(f"{Colors.RED}{'='*70}{Colors.END}")
        print(f"{Colors.YELLOW}Hata: {e}{Colors.END}")
        
        import traceback
        traceback.print_exc()
        
        print(f"\n{Colors.RED}{'='*70}{Colors.END}\n")
        input(f"{Colors.CYAN}Kapatmak için ENTER'a basın...{Colors.END}")
        sys.exit(1)


if __name__ == "__main__":
    main()
