import os
import re
import copy
import json
import time
import queue
import shutil
import signal
import logging
import secrets
import threading
import subprocess
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime
from logging.handlers import RotatingFileHandler
from urllib.parse import urlparse

import psutil
import pynvml
import requests
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, render_template_string, request, send_from_directory
from flask_httpauth import HTTPBasicAuth
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

try:
    from waitress import serve as waitress_serve
except ImportError:
    waitress_serve = None

from collections import defaultdict

from pipeline_engine import LmStudioRouter, PipelineEngine, log_throttled, loop_error
from resolve_monitor import ResolveMonitor
from i18n import available as i18n_available, current_lang, t as _t, table as i18n_table, tl as _tl
import importlib.util


def _optional_module(name: str, env_flag: str):
    """Optional module: missing from the folder or disabled in .env (FLAG=0) → None. Present: imported normally
    (a real error inside the module is NOT hidden)."""
    if os.getenv(env_flag, "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    if importlib.util.find_spec(name) is None:
        return None
    return importlib.import_module(name)


# --- SETTINGS FROM .ENV ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

# Optional extension: a headroom_ext.py file next to monitor.py can add pages, header buttons
# and its own settings; it is loaded by setup(ctx) further down. HEADROOM_EXT=0 in .env ignores it.
_ext = _optional_module("headroom_ext", "HEADROOM_EXT")

CONFIG_FILE = os.path.join(BASE_DIR, "monitor_config.json")
# Status file written by the Blender add-on (headroom_blender.py). A BLENDER_STATUS_FILE from .env (older add-on)
# is read IN ADDITION to the default file: the most recent of the two wins (smooth move to the new add-on).
# Default in the home folder (a sandboxed Blender has its own private /tmp, invisible from here);
# the old /tmp/headroom_blender.json is still read (add-on 1.1).
DEFAULT_BLENDER_STATUS_FILE = os.path.join(os.path.expanduser("~"), ".cache", "headroom", "blender.json")
BLENDER_STATUS_FILE = os.path.expanduser(os.getenv("BLENDER_STATUS_FILE", "").strip()) or DEFAULT_BLENDER_STATUS_FILE
BLENDER_STATUS_FILES = list(dict.fromkeys([BLENDER_STATUS_FILE, DEFAULT_BLENDER_STATUS_FILE, "/tmp/headroom_blender.json"]))
WAKE_LOCK_VIDEO_PATH = os.getenv("WAKE_LOCK_VIDEO", os.path.join(BASE_DIR, "wake_lock.mp4"))

FLASK_HOST = os.getenv("FLASK_HOST", "127.0.0.1").strip()
FLASK_PORT = int(os.getenv("FLASK_PORT", 5000))
# 8 threads were not enough ("Task queue depth" in the log: the page waited during a long request).
# Each thread mostly waits for the network: 16 cost almost nothing.
try:
    WAITRESS_THREADS = max(4, int(os.getenv("WAITRESS_THREADS", "16") or 16))
except ValueError:
    WAITRESS_THREADS = 16
# Local relay ("tailscale serve" to 127.0.0.1): its address is replaced by the visitor's address it
# forwards (X-Forwarded-For), for the log and the password brake. Empty = no trusted relay.
TRUSTED_PROXY = os.getenv("TRUSTED_PROXY", "127.0.0.1").strip()

DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")
WATCH_DIRECTORY = os.getenv("WATCH_DIRECTORY", "").strip()  # empty = no SFTP monitoring
DISK_PATH = os.getenv("DISK_PATH", "").strip()

THRESHOLD_CPU = float(os.getenv("THRESHOLD_CPU", 15.0))
THRESHOLD_GPU = float(os.getenv("THRESHOLD_GPU", 20.0))
DISK_ALERT_PERCENT = float(os.getenv("DISK_ALERT_PERCENT", 90.0))
CHECK_INTERVAL = float(os.getenv("CHECK_INTERVAL", 0.5))
BACKBURNER_POLL_INTERVAL = float(os.getenv("BACKBURNER_POLL_INTERVAL", 10.0))

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS")
LOG_FILE = os.getenv("LOG_FILE", "").strip() or os.path.join(BASE_DIR, "headroom.log")

# Local AI endpoints (or on another machine of the LAN)
COMFYUI_URL = os.getenv("COMFYUI_URL", "http://127.0.0.1:8188").rstrip("/")
LMSTUDIO_URL = os.getenv("LMSTUDIO_URL", "http://127.0.0.1:1234").rstrip("/")
LMSTUDIO_TOKEN = os.getenv("LMSTUDIO_TOKEN", "")

# Backburner / Wiretap (Autodesk Flame)
BACKBURNER_HOST = os.getenv("BACKBURNER_HOST", "localhost:Backburner")
WIRETAP_BIN_DIR = os.getenv("WIRETAP_BIN_DIR", "/opt/Autodesk/wiretap/tools/current")
WIRETAP_GET_META = os.path.join(WIRETAP_BIN_DIR, "wiretap_get_metadata")
WIRETAP_PRINT_TREE = os.path.join(WIRETAP_BIN_DIR, "wiretap_print_tree")

FFPROBE_BIN = shutil.which("ffprobe")


def get_monitored_disk_path() -> str:
    """Chooses the partition to monitor, whatever the state of the SFTP toggle."""
    if DISK_PATH and os.path.exists(DISK_PATH):
        return DISK_PATH
    if WATCH_DIRECTORY and os.path.exists(WATCH_DIRECTORY):
        return WATCH_DIRECTORY
    if os.path.exists(BASE_DIR):
        return BASE_DIR
    return "/"


# --- ENABLED MODULES (JSON CONFIG + .ENV) ---
def _env_bool(key: str, default: bool) -> bool:
    val = os.getenv(key)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


has_watch_dir = os.path.exists(WATCH_DIRECTORY)
has_wiretap = os.path.exists(WIRETAP_GET_META)

DEFAULT_MODULES = {
    "comfyui": _env_bool("ENABLE_COMFYUI", True),
    "lmstudio": _env_bool("ENABLE_LMSTUDIO", True),
    "backburner": _env_bool("ENABLE_BACKBURNER", has_wiretap),
    "blender": _env_bool("ENABLE_BLENDER", True),
    "sftp": _env_bool("ENABLE_SFTP", has_watch_dir),
    "resolve": _env_bool("ENABLE_RESOLVE", True),
    "fail2ban": _env_bool("ENABLE_FAIL2BAN", has_watch_dir and os.path.exists("/usr/bin/fail2ban-client")),
}

modules_lock = threading.Lock()


def load_modules_config() -> dict:
    cfg = dict(DEFAULT_MODULES)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            for k in DEFAULT_MODULES:
                if k in saved and isinstance(saved[k], bool):
                    cfg[k] = saved[k]
        except Exception as e:
            logging.warning(_tl("log.mon.lecture_config_file_impossible_e", CONFIG_FILE=CONFIG_FILE, e=e))
    return cfg


def save_modules_config(cfg: dict):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception as e:
        logging.warning(_tl("log.mon.sauvegarde_config_file_impossible_e", CONFIG_FILE=CONFIG_FILE, e=e))


enabled_modules = load_modules_config()


def get_modules_snapshot() -> dict:
    with modules_lock:
        return dict(enabled_modules)


# --- LOGGING (local fallback if /var/log is not writable) ---
# Log split into parts (LOG_MAX_MB each, LOG_KEEP old ones kept: headroom.log.1, .2...) instead of growing forever.
# Rotation renames the file: the user needs write access to its FOLDER (not the case of /var/log for a normal user).
try:
    LOG_MAX_MB = max(1.0, float(os.getenv("LOG_MAX_MB", "10") or 10))
except ValueError:
    LOG_MAX_MB = 10.0
try:
    LOG_KEEP = max(1, int(os.getenv("LOG_KEEP", "5") or 5))
except ValueError:
    LOG_KEEP = 5
_log_not_rotated = ""


def _make_log_handler(path: str) -> logging.Handler:
    global _log_not_rotated
    if os.access(os.path.dirname(os.path.abspath(path)) or ".", os.W_OK):
        return RotatingFileHandler(path, maxBytes=int(LOG_MAX_MB * 1024 * 1024), backupCount=LOG_KEEP, encoding="utf-8")
    _log_not_rotated = path
    return logging.FileHandler(path, encoding="utf-8")


log_handlers = [logging.StreamHandler()]
try:
    log_handlers.append(_make_log_handler(LOG_FILE))
except PermissionError:
    fallback_log = os.path.join(BASE_DIR, "headroom.log")
    log_handlers.append(_make_log_handler(fallback_log))
    print(_tl("log.mon.pas_de_permission_pour_log_file", LOG_FILE=LOG_FILE, fallback_log=fallback_log))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s: %(message)s",
    handlers=log_handlers,
)

if _log_not_rotated:
    logging.warning(_tl("log.mon.log_non_decoupe", path=_log_not_rotated))
if not ADMIN_PASS:
    logging.warning(_tl("log.mon.admin_pass_non_defini_dans_le"))
if not DISCORD_WEBHOOK_URL:
    logging.warning(_tl("log.mon.discord_webhook_url_non_defini_les"))
if not FFPROBE_BIN:
    logging.info(_tl("log.mon.i_ffprobe_non_detecte_l_inspection"))
if not has_wiretap:
    logging.info(_tl("log.mon.i_wiretap_cli_introuvable_wiretap_get", WIRETAP_GET_META=WIRETAP_GET_META))

# --- NVML INIT ---
GPU_HANDLES = []
try:
    pynvml.nvmlInit()
    device_count = pynvml.nvmlDeviceGetCount()
    for i in range(device_count):
        handle = pynvml.nvmlDeviceGetHandleByIndex(i)
        name = pynvml.nvmlDeviceGetName(handle)
        if isinstance(name, bytes):
            name = name.decode("utf-8", errors="ignore")
        short_name = name.replace("NVIDIA ", "").replace("GeForce ", "")
        GPU_HANDLES.append((i, handle, short_name))
except Exception as e:
    logging.error(_tl("log.mon.nvml_init_error_e", e=e))

APP_NAME = "Headroom"  # Public name ("Flame" is an Autodesk trademark)
# "♥ Support Headroom" link in the ⚙️ panel (GitHub Sponsors). SUPPORT_URL in .env replaces it;
# empty = no link. Only https:// addresses are accepted.
DEFAULT_SUPPORT_URL = ""
_support_raw = os.getenv("SUPPORT_URL")
SUPPORT_URL = (DEFAULT_SUPPORT_URL if _support_raw is None else _support_raw).strip()
if not SUPPORT_URL.lower().startswith("https://"):
    SUPPORT_URL = ""


def _parse_clocks(raw: str) -> list[dict]:
    """HEADROOM_CLOCKS="PAR=Europe/Paris,NY=America/New_York" → header clocks. Empty: one clock at local time."""
    out = []
    for part in str(raw or "").split(","):
        if "=" in part:
            label, tz = part.split("=", 1)
            if tz.strip():
                out.append({"label": label.strip()[:8], "tz": tz.strip()})
    return out or [{"label": "", "tz": ""}]


HEADER_CLOCKS = _parse_clocks(os.getenv("HEADROOM_CLOCKS", ""))
app = Flask(__name__)
app.jinja_env.globals["t"] = _t  # {{ t("key") }} in templates/monitor.html
auth = HTTPBasicAuth()


@app.before_request
def protect_post_csrf():
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").lower()
        if sec_fetch_site == "cross-site":
            return jsonify({"ok": False, "message": _t("mon.requete_cross_site_refusee")}), 403
        origin = request.headers.get("Origin")
        if origin:
            parsed = urlparse(origin)
            if parsed.netloc and parsed.netloc != request.host:
                return jsonify({"ok": False, "message": _t("mon.origine_non_autorisee")}), 403


# Password brake: AUTH_MAX_FAILS errors in 10 min from the same address
# → that address waits 10 min (HTTP 429). A correct password resets the counter.
try:
    AUTH_MAX_FAILS = max(3, int(os.getenv("AUTH_MAX_FAILS", "10") or 10))
except ValueError:
    AUTH_MAX_FAILS = 10
AUTH_WINDOW_SEC = 600.0
_auth_fail_lock = threading.Lock()
_auth_fails: dict[str, deque] = defaultdict(deque)


def _client_ip() -> str:
    # The real address of the connection (X-Forwarded-For can be forged from outside).
    # Behind a local relay ("tailscale serve"), waitress already replaces this address with the
    # real visitor's (TRUSTED_PROXY, see the startup code at the end of the file).
    return request.remote_addr or "?"


def _recent_fails(ip: str, now: float) -> deque:
    q = _auth_fails[ip]
    while q and now - q[0] > AUTH_WINDOW_SEC:
        q.popleft()
    return q


@app.before_request
def auth_brake():
    if not request.authorization:
        return None
    now = time.time()
    with _auth_fail_lock:
        q = _recent_fails(_client_ip(), now)
        if len(q) < AUTH_MAX_FAILS:
            return None
        wait = int(AUTH_WINDOW_SEC - (now - q[0])) + 1
    resp = Response(_t("mon.trop_d_essais", n=max(1, wait // 60)), status=429, mimetype="text/plain")
    resp.headers["Retry-After"] = str(wait)
    return resp


@app.after_request
def log_auth_failures(response):
    # Only a WRONG password is recorded (a browser's first request always arrives without a
    # password: that is not an attack, and it filled the log)
    if response.status_code == 401 and request.authorization:
        ip = _client_ip()
        now = time.time()
        with _auth_fail_lock:
            q = _recent_fails(ip, now)
            q.append(now)
            n = len(q)
            if len(_auth_fails) > 1000:
                for k in [k for k, v in _auth_fails.items() if not v or now - v[-1] > AUTH_WINDOW_SEC]:
                    _auth_fails.pop(k, None)
        logging.warning(_tl("log.mon.auth_failure_from_ip_ip", ip=ip))
        if n == AUTH_MAX_FAILS:
            logging.warning(_tl("log.mon.ip_bloquee", ip=ip, n=n))
    # The page cannot be shown inside another site's frame (clickjacking on ⏹ Stop, Interrupt…)
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


@auth.verify_password
def verify_password(username, password):
    if not ADMIN_PASS or not username or not password:
        return False
    good = secrets.compare_digest(
        username.encode("utf-8"), ADMIN_USER.encode("utf-8")
    ) & secrets.compare_digest(
        password.encode("utf-8"), ADMIN_PASS.encode("utf-8")
    )
    if good:
        with _auth_fail_lock:
            _auth_fails.pop(_client_ip(), None)
    return good


# --- GLOBAL STATE ---
def _default_blender_state() -> dict:
    return {
        "online": False,
        "rendering": False,
        "paused": False,
        "cli_render": False,
        "procs": 0,
        "blend": "",
        "frame": None,
        "frame_start": None,
        "frame_end": None,
        "percent": 0,
        "eta_str": "",
        "addon_active": False,
    }


def _default_backburner_state() -> dict:
    return {
        "online": False,
        "active": 0,
        "waiting": 0,
        "error": 0,
        "suspended": 0,
        "servers": [],
        "server_details": [],
        "active_job": "",
        "jobs": [],
        "recent_done": [],
    }


discord_queue = queue.Queue()
stats_lock = threading.Lock()
comfy_vram_lock = threading.Lock()
comfy_vram_state = {"loaded": None, "last_free_ts": 0.0}
interrupted_comfy_lock = threading.Lock()
interrupted_comfy_ids: deque[str] = deque(maxlen=200)

system_stats = {
    "cpu_usage": 0.0,
    "ram_percent": 0.0,
    "ram_used_gb": 0.0,
    "ram_total_gb": 0,
    "gpus": [],
    "status": "IDLE",
    "last_update": "--:--:--",
    "recent_transfers": [],
    "disk_percent": 0.0,
    "disk_free": "-- GB",
    "net_up": 0.0,
    "net_down": 0.0,
    "ban_count": 0,
    "sftp_status": False,
    "comfyui": {"online": False, "running": 0, "pending": 0, "vram_loaded": False},
    "lmstudio": {"online": False, "loaded_models": []},
    "blender": _default_blender_state(),
    "backburner": _default_backburner_state(),
    "resolve": ResolveMonitor.default_state(),
}

resolve_mon = getattr(_ext, "RESOLVE_CLASS", ResolveMonitor)()


def _lmstudio_headers() -> dict:
    return {"Authorization": f"Bearer {LMSTUDIO_TOKEN}"} if LMSTUDIO_TOKEN else {}


# Backup LM Studio: if LMSTUDIO_URL (e.g. another machine on the network) stops answering, switch to
# LMSTUDIO_FALLBACK_URL (e.g. http://127.0.0.1:1234), then go back to the main one as soon as it answers.
LMSTUDIO_FALLBACK_URL = os.getenv("LMSTUDIO_FALLBACK_URL", "").strip().rstrip("/")
LMSTUDIO_FALLBACK_TOKEN = os.getenv("LMSTUDIO_FALLBACK_TOKEN", "")


def _lmstudio_fallback_headers() -> dict:
    return {"Authorization": f"Bearer {LMSTUDIO_FALLBACK_TOKEN}"} if LMSTUDIO_FALLBACK_TOKEN else {}


def _on_lmstudio_switch(old_url: str, new_url: str):
    if not DISCORD_WEBHOOK_URL:
        return
    if new_url == LMSTUDIO_FALLBACK_URL:
        msg = _t("mon.lm_studio_principal_injoignable_bascule_sur", new_url=new_url)
    else:
        msg = _t("mon.lm_studio_principal_de_retour_new", new_url=new_url)
    discord_queue.put({"content": msg})


LMSTUDIO_ROUTER = LmStudioRouter(
    LMSTUDIO_URL, _lmstudio_headers,
    LMSTUDIO_FALLBACK_URL, _lmstudio_fallback_headers,
    check_interval=float(os.getenv("LMSTUDIO_CHECK_INTERVAL", "10") or 10),
    on_switch=_on_lmstudio_switch,
)


def _on_comfy_vram_freed():
    with comfy_vram_lock:
        comfy_vram_state["loaded"] = False
        comfy_vram_state["last_free_ts"] = time.time()
    with stats_lock:
        if isinstance(system_stats.get("comfyui"), dict):
            system_stats["comfyui"]["vram_loaded"] = False


def _on_comfy_interrupted(prompt_ids: list[str]):
    if not prompt_ids:
        return
    with interrupted_comfy_lock:
        for pid in prompt_ids:
            if pid and str(pid) not in interrupted_comfy_ids:
                interrupted_comfy_ids.append(str(pid))


pipeline = getattr(_ext, "ENGINE_CLASS", PipelineEngine)(
    base_dir=BASE_DIR,
    stats_lock=stats_lock,
    system_stats=system_stats,
    discord_queue=discord_queue,
    comfyui_url=COMFYUI_URL,
    lmstudio_url=LMSTUDIO_URL,
    lmstudio_headers_fn=_lmstudio_headers,
    lmstudio_router=LMSTUDIO_ROUTER,
)

def _ensure_wake_lock_video() -> str:
    if os.path.isfile(WAKE_LOCK_VIDEO_PATH) and os.path.getsize(WAKE_LOCK_VIDEO_PATH) > 0:
        return WAKE_LOCK_VIDEO_PATH
    ffmpeg_bin = getattr(pipeline, "ffmpeg_bin", None) or shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return ""
    tmp_mp4 = f"{WAKE_LOCK_VIDEO_PATH}.tmp.mp4"
    try:
        subprocess.run(
            [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=16x16:r=1:d=1",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
                "-t", "1",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-tune", "stillimage",
                "-c:a", "aac", "-b:a", "16k",
                "-movflags", "+faststart",
                tmp_mp4,
            ],
            timeout=10,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.replace(tmp_mp4, WAKE_LOCK_VIDEO_PATH)
        logging.info(_tl("log.mon.wake_lock_mp4_genere_automatiquement_wake", WAKE_LOCK_VIDEO_PATH=WAKE_LOCK_VIDEO_PATH))
        return WAKE_LOCK_VIDEO_PATH
    except Exception as e:
        logging.warning(_tl("log.mon.generation_wake_lock_mp4_impossible_e", e=e))
        if os.path.exists(tmp_mp4):
            try:
                os.remove(tmp_mp4)
            except OSError:
                pass
    return ""


_ensure_wake_lock_video()

# The optional extension adds its pages (blueprints), header buttons and windows
EXT: dict = {}
if _ext is not None:
    EXT = _ext.setup({
        "app": app, "auth": auth, "base_dir": BASE_DIR, "pipeline": pipeline, "resolve_mon": resolve_mon,
        "discord_queue": discord_queue, "comfyui_url": COMFYUI_URL, "lmstudio_url": LMSTUDIO_URL,
        "lmstudio_headers_fn": _lmstudio_headers, "on_comfy_free": _on_comfy_vram_freed,
        "on_comfy_interrupt": _on_comfy_interrupted,
    }) or {}
SFTP_IGNORE_DIRS = set(EXT.get("sftp_ignore_dirs") or ())


def _get_pipeline_state_snapshot() -> dict:
    lock = getattr(pipeline, "state_lock", None) or getattr(pipeline, "lock", None)
    if lock is not None:
        with lock:
            return copy.deepcopy(pipeline.pipeline_state)
    for _ in range(3):
        try:
            return copy.deepcopy(pipeline.pipeline_state)
        except RuntimeError:
            time.sleep(0.005)
    return dict(pipeline.pipeline_state)


# --- ASYNC DISCORD WORKER (text + optional image + 429 handling) ---
# A file name sent by a client ("@everyone.mov") must never ping the whole Discord channel
_NO_MENTIONS = {"parse": []}


def _send_discord_once(item):
    if isinstance(item, dict):
        content = item.get("content", "")
        file_tuple = item.get("file")
        if file_tuple:
            return requests.post(
                DISCORD_WEBHOOK_URL,
                data={"payload_json": json.dumps({"content": content, "allowed_mentions": _NO_MENTIONS})},
                files={"file": file_tuple},
                timeout=10,
            )
        return requests.post(DISCORD_WEBHOOK_URL, json={"content": content, "allowed_mentions": _NO_MENTIONS}, timeout=5)
    return requests.post(DISCORD_WEBHOOK_URL, json={"content": str(item), "allowed_mentions": _NO_MENTIONS}, timeout=5)


def discord_worker():
    while True:
        item = discord_queue.get()
        try:
            if DISCORD_WEBHOOK_URL:
                resp = _send_discord_once(item)
                if resp.status_code == 429:
                    try:
                        retry_after = float(resp.json().get("retry_after", 2.0))
                    except Exception:
                        retry_after = 2.0
                    logging.warning(_tl("log.mon.discord_rate_limit_429_pause_retry", retry_after=retry_after))
                    time.sleep(min(max(retry_after, 0.5), 10.0))
                    resp = _send_discord_once(item)
                if resp.status_code >= 400:
                    logging.warning(_tl("log.mon.discord_webhook_http_status_code_v", status_code=resp.status_code, v=resp.text[:200]))
        except Exception as e:
            logging.error(_tl("log.mon.discord_worker_error_e", e=e))
        finally:
            discord_queue.task_done()


threading.Thread(target=discord_worker, daemon=True).start()


# --- FAIL2BAN & WATCHDOG ---
def get_fail2ban_count() -> int:
    try:
        output = subprocess.check_output(
            ["sudo", "-n", "/usr/bin/fail2ban-client", "status", "sshd"],
            stderr=subprocess.STDOUT,
            timeout=2,
        ).decode("utf-8", errors="ignore")
        match = re.search(r"currently banned:\s*(\d+)", output, re.IGNORECASE)
        return int(match.group(1)) if match else 0
    except subprocess.CalledProcessError:
        return 0
    except Exception as e:
        logging.debug(_tl("log.mon.fail2ban_check_skipped_e", e=e))
        return 0


class UploaderHandler(FileSystemEventHandler):
    def __init__(self):
        super().__init__()
        self._pending_lock = threading.Lock()
        self._pending_paths: set[str] = set()

    def _is_ignored(self, path: str) -> bool:
        try:
            rel = os.path.relpath(path, WATCH_DIRECTORY)
        except ValueError:
            return True
        if rel == ".":
            return True
        parts = rel.split(os.sep)
        for p in parts:
            if not p or p.startswith(".") or p in SFTP_IGNORE_DIRS:
                return True
        return path.endswith((".part", ".filepart", ".tmp"))

    def _process_file_async(self, filepath: str):
        try:
            pipeline.handle_incoming_file(filepath)
        except Exception as e:
            logging.error(_tl("log.mon.pipeline_handler_error_e", e=e))
        finally:
            with self._pending_lock:
                self._pending_paths.discard(filepath)

    def _handle_file(self, filepath: str):
        if not get_modules_snapshot().get("sftp", False) or self._is_ignored(filepath):
            return
        with self._pending_lock:
            if filepath in self._pending_paths:
                return
            self._pending_paths.add(filepath)
        threading.Thread(target=self._process_file_async, args=(filepath,), daemon=True).start()

    def _handle_dir_created(self, dirpath: str):
        if not get_modules_snapshot().get("sftp", False) or self._is_ignored(dirpath):
            return
        try:
            rel = os.path.relpath(dirpath, WATCH_DIRECTORY)
        except ValueError:
            rel = os.path.basename(dirpath)
        logging.info(_tl("log.mon.nouveau_dossier_sftp_cree_rel", rel=rel))
        pipeline.handle_incoming_dir(rel)

    def on_created(self, event):
        if event.is_directory:
            self._handle_dir_created(event.src_path)

    def on_closed(self, event):
        if not event.is_directory:
            self._handle_file(event.src_path)

    def on_moved(self, event):
        if event.is_directory:
            self._handle_dir_created(event.dest_path)
        else:
            self._handle_file(event.dest_path)


observer_lock = threading.Lock()
watchdog_observer = None


def ensure_watchdog_started():
    global watchdog_observer
    with observer_lock:
        if watchdog_observer is not None:
            return
        if WATCH_DIRECTORY and os.path.exists(WATCH_DIRECTORY):
            obs = Observer()
            obs.schedule(UploaderHandler(), WATCH_DIRECTORY, recursive=True)
            obs.start()
            watchdog_observer = obs
            logging.info(_tl("log.mon.watchdog_demarre_recursif_sur_watch_directory", WATCH_DIRECTORY=WATCH_DIRECTORY))


def stop_watchdog():
    global watchdog_observer
    with observer_lock:
        if watchdog_observer is not None:
            try:
                watchdog_observer.stop()
                watchdog_observer.join(timeout=2)
                print(_tl("log.mon.watchdog_shutdown_ok"))
            except Exception as e:
                logging.debug(_tl("log.mon.watchdog_stop_error_e", e=e))
            finally:
                watchdog_observer = None


# --- COMFYUI, LM STUDIO & BLENDER POLLING (dedicated non-blocking thread) ---
def _extract_prompt_ids(queue_items) -> list:
    ids = []
    for item in queue_items or []:
        if isinstance(item, (list, tuple)) and len(item) > 1:
            ids.append(str(item[1]))
        elif isinstance(item, dict) and item.get("prompt_id"):
            ids.append(str(item["prompt_id"]))
    return ids


def _is_comfy_process_using_vram(min_mb: int = 800) -> bool:
    """Detects whether a ComfyUI process already holds a model in VRAM (useful at startup)."""
    for _, handle, _ in GPU_HANDLES:
        getter = getattr(pynvml, "nvmlDeviceGetComputeRunningProcesses", None)
        if getter is None:
            continue
        try:
            procs = getter(handle) or []
        except Exception:
            continue
        for p in procs:
            pid = getattr(p, "pid", None)
            mem_bytes = getattr(p, "usedGpuMemory", None)
            if not pid or not isinstance(mem_bytes, int):
                continue
            mem_mb = mem_bytes / (1024**2)
            if mem_mb < min_mb:
                continue
            try:
                cmd = " ".join(psutil.Process(pid).cmdline() or []).lower()
                if "comfy" in cmd or "main.py" in cmd:
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    return False


def _is_history_interrupted(hist: dict) -> bool:
    status_info = hist.get("status") or {}
    for msg in status_info.get("messages") or []:
        if isinstance(msg, (list, tuple)) and msg and str(msg[0]) == "execution_interrupted":
            return True
    return False


def _notify_comfy_completion(prompt_id: str, silent_if_missing: bool = False):
    try:
        with interrupted_comfy_lock:
            if str(prompt_id) in interrupted_comfy_ids:
                return
        # HotFolder jobs: already notified and filed by PipelineEngine, do not notify them twice
        if pipeline.is_own_prompt(prompt_id):
            return

        time.sleep(0.5)
        hist = {}
        # ComfyUI answers slowly while it loads the next job's model (e.g. ~20 GB): give it
        # up to ~1 min (it used to be 2 tries of 2 s, and the failure stayed invisible)
        last_err = None
        for attempt, (wait_s, tmo) in enumerate(((0, 3), (1, 6), (2, 10), (4, 15), (6, 20))):
            if wait_s:
                time.sleep(wait_s)
            try:
                r = requests.get(f"{COMFYUI_URL}/history/{prompt_id}", timeout=tmo)
                if r.status_code == 200:
                    hist = r.json().get(prompt_id, {})
                    if hist:
                        break
            except Exception as e:
                last_err = e
        if not hist and last_err is not None:
            logging.warning(_tl("log.mon.comfy_resultat_illisible", v=prompt_id[:8], e=last_err))

        if not hist:
            if silent_if_missing:
                return
            with interrupted_comfy_lock:
                if str(prompt_id) in interrupted_comfy_ids:
                    return
            if DISCORD_WEBHOOK_URL:
                discord_queue.put(_t("mon.job_comfyui_termine_v", v=prompt_id[:8]))
            return

        if _is_history_interrupted(hist):
            logging.info(_tl("log.mon.job_comfyui_interrompu_volontairement_v", v=prompt_id[:8]))
            return

        status_info = hist.get("status", {})
        if status_info.get("status_str") == "error":
            if DISCORD_WEBHOOK_URL:
                discord_queue.put(_t("mon.erreur_comfyui_sur_le_job_v", v=prompt_id[:8]))
            return

        outputs = hist.get("outputs", {})
        first_media = None
        first_media_kind = None
        for kind in ("videos", "gifs", "images"):
            for node_out in outputs.values():
                for item in (node_out.get(kind) or []):
                    if item.get("type", "output") == "output" and item.get("filename"):
                        first_media = item
                        first_media_kind = kind
                        break
                if first_media:
                    break
            if first_media:
                break

        media_bytes = None
        max_discord_bytes = 8 * 1024 * 1024
        # Without Discord, only an image can be useful (to the extension): do not download a video for nothing
        if first_media and first_media.get("filename") and (DISCORD_WEBHOOK_URL or first_media_kind == "images"):
            params = {
                "filename": first_media["filename"],
                "subfolder": first_media.get("subfolder", ""),
                "type": first_media.get("type", "output"),
            }
            try:
                with requests.get(f"{COMFYUI_URL}/view", params=params, timeout=8, stream=True) as img_res:
                    if img_res.status_code == 200:
                        cl = img_res.headers.get("Content-Length")
                        if not (cl and cl.isdigit() and int(cl) >= max_discord_bytes):
                            buf = bytearray()
                            too_big = False
                            for chunk in img_res.iter_content(chunk_size=131072):
                                if not chunk:
                                    continue
                                buf.extend(chunk)
                                if len(buf) >= max_discord_bytes:
                                    too_big = True
                                    break
                            if not too_big and buf:
                                media_bytes = bytes(buf)
            except Exception as e:
                logging.debug(_tl("log.mon.comfyui_view_stream_skipped_e", e=e))

        # The extension, if any, receives each finished render (it may return {"thumb": …} for Discord)
        rec = None
        if EXT.get("on_comfy_finished"):
            rec = EXT["on_comfy_finished"](prompt_id, hist, media_bytes if first_media_kind == "images" else None)

        if not DISCORD_WEBHOOK_URL:
            return

        if first_media and media_bytes and len(media_bytes) < max_discord_bytes:
            discord_queue.put(
                {
                    "content": _t("mon.rendu_comfyui_termine_v_heure_v2", v=first_media['filename'], v2=datetime.now().strftime('%H:%M:%S')),
                    "file": (first_media["filename"], media_bytes),
                }
            )
            return

        if isinstance(rec, dict) and rec.get("thumb"):
            thumb_name = os.path.basename(rec["thumb"])
            thumb_path = os.path.join(pipeline.thumb_dir, thumb_name)
            if os.path.isfile(thumb_path):
                try:
                    with open(thumb_path, "rb") as tf:
                        label = f"`{first_media['filename']}`" if first_media else f"(`{prompt_id[:8]}`)"
                        discord_queue.put(
                            {
                                "content": _t("mon.rendu_comfyui_termine_label_heure_v", label=label, v=datetime.now().strftime('%H:%M:%S')),
                                "file": (thumb_name, tf.read()),
                            }
                        )
                        return
                except Exception:
                    pass

        label = f"`{first_media['filename']}`" if first_media else f"(`{prompt_id[:8]}`)"
        discord_queue.put(_t("mon.rendu_comfyui_termine_label_heure_v", label=label, v=datetime.now().strftime('%H:%M:%S')))
    except Exception as e:
        logging.warning(_tl("log.mon.comfyui_history_check_error_e", e=e))  # visible in the log


def poll_comfyui(prev_running_ids: set, prev_pending_ids: set | None = None) -> tuple[dict, set, set]:
    try:
        res = requests.get(f"{COMFYUI_URL}/queue", timeout=0.8)
        if res.status_code != 200:
            with comfy_vram_lock:
                comfy_vram_state["loaded"] = False
            return {"online": False, "running": 0, "pending": 0, "vram_loaded": False}, set(), set()

        data = res.json()
        q_run = data.get("queue_running", [])
        q_pend = data.get("queue_pending", [])

        run_ids = set(_extract_prompt_ids(q_run))
        pend_ids = set(_extract_prompt_ids(q_pend))

        finished_running = prev_running_ids - run_ids - pend_ids
        finished_from_pending = (prev_pending_ids or set()) - run_ids - pend_ids - finished_running
        finished_ids = finished_running | finished_from_pending
        for pid in finished_running:
            threading.Thread(target=_notify_comfy_completion, args=(pid, False), daemon=True).start()
        for pid in finished_from_pending:
            threading.Thread(target=_notify_comfy_completion, args=(pid, True), daemon=True).start()

        with comfy_vram_lock:
            just_freed = (time.time() - comfy_vram_state.get("last_free_ts", 0.0)) < 2.0
            if len(q_run) > 0 or len(q_pend) > 0 or (len(finished_ids) > 0 and not just_freed):
                comfy_vram_state["loaded"] = True
            elif comfy_vram_state["loaded"] is None:
                comfy_vram_state["loaded"] = _is_comfy_process_using_vram()
            vram_loaded = bool(comfy_vram_state["loaded"])

        return {
            "online": True,
            "running": len(q_run),
            "pending": len(q_pend),
            "vram_loaded": vram_loaded,
        }, run_ids, pend_ids
    except Exception:
        with comfy_vram_lock:
            comfy_vram_state["loaded"] = False
        return {"online": False, "running": 0, "pending": 0, "vram_loaded": False}, set(), set()


def poll_lmstudio() -> dict:
    res_d = _poll_lmstudio_raw()
    st = LMSTUDIO_ROUTER.status()
    res_d["via"] = "secours" if st["using_fallback"] else ("distant" if st["remote"] else "local")
    res_d["url"] = st["active"]
    return res_d


def _poll_lmstudio_raw() -> dict:
    LMSTUDIO_URL = LMSTUDIO_ROUTER.url
    headers = LMSTUDIO_ROUTER.headers()
    try:
        res = requests.get(f"{LMSTUDIO_URL}/api/v1/models", headers=headers, timeout=0.8 if not LMSTUDIO_ROUTER.is_remote() else 2.5)
        if res.status_code == 200:
            models = res.json().get("models", [])
            loaded = []
            for m in models:
                instances = m.get("loaded_instances") or []
                for inst in instances:
                    cfg = inst.get("config") or {}
                    ctx = cfg.get("context_length") or m.get("max_context_length")
                    quant = (m.get("quantization") or {}).get("name") or ""
                    loaded.append(
                        {
                            "instance_id": inst.get("id") or m.get("key"),
                            "name": m.get("display_name") or m.get("key"),
                            "params": m.get("params_string") or "",
                            "quant": quant,
                            "ctx": ctx,
                            "can_unload": True,
                        }
                    )
            return {"online": True, "loaded_models": loaded}

        if res.status_code == 404:
            res_v0 = requests.get(f"{LMSTUDIO_URL}/api/v0/models", headers=headers, timeout=0.8)
            if res_v0.status_code == 200:
                models = res_v0.json().get("data", [])
                loaded = []
                for m in models:
                    if m.get("state") == "loaded":
                        loaded.append(
                            {
                                "instance_id": m.get("id"),
                                "name": m.get("id"),
                                "params": "",
                                "quant": m.get("quantization") or "",
                                "ctx": m.get("max_context_length"),
                                "can_unload": False,
                            }
                        )
                return {"online": True, "loaded_models": loaded}
    except Exception:
        pass
    return {"online": False, "loaded_models": []}


def _find_blender_processes() -> list[dict]:
    """Returns the running Blender processes owned by the current user."""
    my_uid = os.getuid()
    procs = []
    for proc in psutil.process_iter(["pid", "name", "status", "uids", "create_time"]):
        try:
            uids = proc.info.get("uids")
            if uids and uids.real != my_uid:
                continue
            name = (proc.info.get("name") or "").lower()
            if not name.startswith("blender") or name.endswith(".py"):
                continue
            cmdline = proc.cmdline() or []
            is_cli = ("-b" in cmdline) or ("--background" in cmdline)
            blend_arg = ""
            for arg in cmdline[1:]:
                if arg.lower().endswith(".blend"):
                    blend_arg = os.path.basename(arg)
                    break
            procs.append(
                {
                    "pid": proc.info["pid"],
                    "is_cli": is_cli,
                    "paused": proc.info.get("status") == psutil.STATUS_STOPPED,
                    "blend": blend_arg,
                    "started": float(proc.info.get("create_time") or 0.0),
                }
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return procs


def _format_eta(seconds) -> str:
    if seconds is None or seconds < 0:
        return ""
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    m, sec = divmod(s, 60)
    if m < 60:
        return f"{m}m{sec:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def _notify_blender_completion(data: dict):
    if not DISCORD_WEBHOOK_URL:
        return
    try:
        blend = data.get("blend") or _t("mon.scene_blender")
        done = data.get("frames_done") or 1
        duration_s = data.get("elapsed_sec")
        dur_txt = f" en **{_format_eta(duration_s)}**" if duration_s else ""
        msg = (
            _t("mon.rendu_blender_termine_blend_frames_rendues", blend=blend, done=done, dur_txt=dur_txt, v=datetime.now().strftime('%H:%M:%S'))
        )
        out_path = data.get("last_output") or ""
        ext = os.path.splitext(out_path)[1].lower()
        if out_path and ext in (".png", ".jpg", ".jpeg", ".webp") and os.path.exists(out_path):
            if os.path.getsize(out_path) < 8 * 1024 * 1024:
                with open(out_path, "rb") as f:
                    discord_queue.put({"content": msg, "file": (os.path.basename(out_path), f.read())})
                return
        discord_queue.put(msg)
    except Exception as e:
        logging.debug(_tl("log.mon.blender_discord_notify_error_e", e=e))


def poll_blender(prev_state: dict) -> tuple[dict, dict]:
    procs = _find_blender_processes()
    active_pids = {p["pid"] for p in procs}
    cli_procs = [p for p in procs if p["is_cli"]]
    paused = bool(procs) and all(p["paused"] for p in procs)
    if cli_procs:
        paused = all(p["paused"] for p in cli_procs)

    state = _default_blender_state()
    state.update(
        {
            "online": bool(procs),
            "paused": paused,
            "cli_render": bool(cli_procs),
            "procs": len(procs),
            "blend": next((p["blend"] for p in procs if p["blend"]), ""),
        }
    )

    addon_data = None
    for status_path in BLENDER_STATUS_FILES:
        if not os.path.exists(status_path):
            continue
        try:
            with open(status_path, "r", encoding="utf-8") as f:
                cand = json.load(f)
        except Exception:
            continue
        if isinstance(cand, dict) and (not isinstance(addon_data, dict)
                                       or float(cand.get("updated_at") or 0) > float(addon_data.get("updated_at") or 0)):
            addon_data = cand

    new_prev = dict(prev_state)
    if isinstance(addon_data, dict):
        addon_pid = addon_data.get("pid")
        addon_st = addon_data.get("state", "idle")
        completed_at = addon_data.get("completed_at")

        if (
            DISCORD_WEBHOOK_URL
            and addon_st == "complete"
            and completed_at
            and completed_at != prev_state.get("last_completed_at")
            and prev_state.get("was_rendering")
        ):
            new_prev["last_completed_at"] = completed_at
            threading.Thread(target=_notify_blender_completion, args=(addon_data,), daemon=True).start()

        # A sandboxed Blender reports its own process number (e.g. 2): also accept a status written
        # AFTER an open Blender was started (never one from a closed session)
        first_start = min((p["started"] for p in procs if p.get("started")), default=0.0)
        fresh = bool(procs) and first_start > 0 and float(addon_data.get("updated_at") or 0) >= first_start - 2
        if addon_pid in active_pids or fresh:
            state["addon_active"] = True
            if addon_data.get("blend"):
                state["blend"] = addon_data["blend"]
            if addon_st == "rendering":
                state["rendering"] = True
                f_cur = addon_data.get("frame_current")
                f_start = addon_data.get("frame_start")
                f_end = addon_data.get("frame_end")
                done = addon_data.get("frames_done") or 0
                total = addon_data.get("total_frames") or 1
                state["frame"] = f_cur
                state["frame_start"] = f_start
                state["frame_end"] = f_end
                state["percent"] = int(min(100, max(0, round((done / max(1, total)) * 100))))
                state["eta_str"] = _format_eta(addon_data.get("eta_seconds"))

    if not state["addon_active"] and cli_procs:
        state["rendering"] = True

    new_prev["was_rendering"] = state["rendering"]
    return state, new_prev


def ai_services_loop():
    prev_comfy_running = set()
    prev_comfy_pending = set()
    prev_blender_state = {"was_rendering": False, "last_completed_at": None}
    while True:
        try:
            prev_comfy_running, prev_comfy_pending, prev_blender_state = _ai_services_tick(
                prev_comfy_running, prev_comfy_pending, prev_blender_state)
        except Exception as e:
            loop_error("ComfyUI / LM Studio / Blender", e)
        time.sleep(1.5)


def _ai_services_tick(prev_comfy_running: set, prev_comfy_pending: set, prev_blender_state: dict):
    """One turn of the loop (an unexpected error, e.g. a damaged Blender status file, used to stop
    the ComfyUI, LM Studio and Blender monitoring for good, silently)."""
    mods = get_modules_snapshot()
    if mods.get("comfyui"):
        comfy_state, prev_comfy_running, prev_comfy_pending = poll_comfyui(prev_comfy_running, prev_comfy_pending)
    else:
        comfy_state, prev_comfy_running, prev_comfy_pending = {
            "online": False,
            "running": 0,
            "pending": 0,
            "vram_loaded": False,
        }, set(), set()

    lms_state = poll_lmstudio() if mods.get("lmstudio") else {"online": False, "loaded_models": []}

    if mods.get("blender"):
        bl_state, prev_blender_state = poll_blender(prev_blender_state)
    else:
        bl_state = _default_blender_state()
        prev_blender_state["was_rendering"] = False

    with stats_lock:
        system_stats["comfyui"] = comfy_state
        system_stats["lmstudio"] = lms_state
        system_stats["blender"] = bl_state
    return prev_comfy_running, prev_comfy_pending, prev_blender_state


# --- BACKBURNER POLLING VIA WIRETAP CLI (dedicated thread, avoids flooding the logs) ---
def _read_xml_field(elem: ET.Element, *names: str) -> str:
    lowered = {n.lower(): n for n in names}
    for k, v in elem.attrib.items():
        if k.lower() in lowered and v is not None:
            txt = str(v).strip()
            if txt:
                return txt
    for child in elem:
        tag = child.tag.split("}")[-1].lower()
        if tag in lowered and child.text:
            txt = child.text.strip()
            if txt:
                return txt
    return ""


def _parse_int(val: str) -> int | None:
    if not val:
        return None
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


def _compute_bb_elapsed(started_at: str, submitted_at: str = "") -> str:
    ref = started_at or submitted_at
    if not ref or ref.startswith("0000-00-00"):
        return ""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            dt = datetime.strptime(ref[:19], fmt)
            sec = max(0, (datetime.now() - dt).total_seconds())
            return _format_eta(sec)
        except ValueError:
            continue
    return ""


def _run_wiretap_meta(args: list[str], timeout: float = 2.5) -> ET.Element | None:
    if not os.path.exists(WIRETAP_GET_META):
        return None
    out = subprocess.check_output(
        [WIRETAP_GET_META, "-h", BACKBURNER_HOST, *args],
        stderr=subprocess.DEVNULL,
        timeout=timeout,
    ).decode("utf-8", errors="ignore")
    xml_start = out.find("<info")
    if xml_start == -1:
        return None
    return ET.fromstring(out[xml_start:])


def _classify_bb_state(state: str) -> str:
    s = (state or "").strip().lower()
    if s in ("active", "busy", "running", "processing"):
        return "active"
    if s in ("waiting", "pending", "queued", "ready"):
        return "waiting"
    if s in ("error", "failed", "aborted"):
        return "error"
    if s in ("suspended", "paused"):
        return "suspended"
    if s in ("complete", "completed", "done"):
        return "complete"
    return "other"


def _extract_job_record(elem: ET.Element) -> dict | None:
    jid = _read_xml_field(elem, "id", "jobId")
    name = _read_xml_field(elem, "name", "jobName") or jid or "Job"
    state = _read_xml_field(elem, "state", "status").lower()
    if not (jid or name or state):
        return None

    user = _read_xml_field(elem, "user", "userId")
    description = _read_xml_field(elem, "description", "desc")
    plugin = _read_xml_field(elem, "pluginName", "plugin", "renderer")
    priority = _parse_int(_read_xml_field(elem, "priority"))
    submitted_at = _read_xml_field(elem, "submittedTime", "submitTime")
    started_at = _read_xml_field(elem, "startTime", "startedTime")
    ended_at = _read_xml_field(elem, "endTime", "completedTime")
    if submitted_at.startswith("0000-00-00"):
        submitted_at = ""
    if started_at.startswith("0000-00-00"):
        started_at = ""
    if ended_at.startswith("0000-00-00"):
        ended_at = ""

    tasks_total = _parse_int(_read_xml_field(elem, "numTasks", "totalTasks", "tasksTotal"))
    # Backburner 2026 writes "numTasksCompleted" (the card showed "None / 6")
    tasks_done = _parse_int(_read_xml_field(elem, "numTasksCompleted", "tasksCompleted", "completedTasks", "tasksDone"))
    tasks_active = _parse_int(_read_xml_field(elem, "tasksActive", "activeTasks"))
    pct = _parse_int(_read_xml_field(elem, "progress", "percent", "completion"))
    if pct is None and tasks_total and tasks_total > 0 and tasks_done is not None:
        pct = int(min(100, max(0, round((tasks_done / tasks_total) * 100))))
    # Number of servers on which the job failed (Backburner retries it forever: worth showing)
    failed_servers = _parse_int(_read_xml_field(elem, "nbFailedServers", "failedServers"))

    server = _read_xml_field(elem, "server", "serverName", "servers", "node")
    error_msg = _read_xml_field(elem, "error", "errorMessage", "lastError")
    bucket = _classify_bb_state(state)

    return {
        "id": jid or name,
        "name": name,
        "state": state,
        "bucket": bucket,
        "user": user,
        "description": description,
        "plugin": plugin,
        "priority": priority,
        "submitted_at": submitted_at,
        "started_at": started_at,
        "ended_at": ended_at,
        "elapsed": _compute_bb_elapsed(started_at, submitted_at) if bucket in ("active", "waiting", "suspended") else "",
        "tasks_total": tasks_total,
        "tasks_done": tasks_done,
        "tasks_active": tasks_active,
        "progress": pct,
        "server": server,
        "error_msg": error_msg,
        "failed_servers": failed_servers or 0,
    }


def _query_wiretap_jobs(node: str) -> tuple[bool, list[dict]]:
    if not os.path.exists(WIRETAP_GET_META):
        return False, []
    root = None
    try:
        root = _run_wiretap_meta(["-n", node, "-s", "info"], timeout=2.5)
    except Exception:
        root = None

    if root is None:
        try:
            root = _run_wiretap_meta(
                ["-n", node, "-f", "<root><Fields id='1' name='1' state='1'/></root>"],
                timeout=2.5,
            )
        except Exception:
            return False, []

    if root is None:
        return False, []

    jobs = []
    for elem in root:
        rec = _extract_job_record(elem)
        if rec:
            jobs.append(rec)
    return True, jobs


def _enrich_job_detail(job: dict) -> dict:
    jid = job.get("id")
    if not jid:
        return job
    if job.get("progress") is not None and job.get("server") and (job["bucket"] != "error" or job.get("error_msg")):
        return job
    try:
        root = _run_wiretap_meta(["-n", f"/jobs/{jid}", "-s", "info"], timeout=1.5)
        if root is None:
            return job
        detail = _extract_job_record(root)
        if not detail:
            return job
        merged = dict(job)
        for k in (
            "user",
            "description",
            "plugin",
            "priority",
            "submitted_at",
            "started_at",
            "ended_at",
            "tasks_total",
            "tasks_done",
            "tasks_active",
            "progress",
            "server",
            "error_msg",
            "failed_servers",
        ):
            if merged.get(k) in (None, "", 0) and detail.get(k) not in (None, "", 0):
                merged[k] = detail[k]
        if merged["bucket"] in ("active", "waiting", "suspended") and not merged.get("elapsed"):
            merged["elapsed"] = _compute_bb_elapsed(merged.get("started_at", ""), merged.get("submitted_at", ""))
        return merged
    except Exception:
        return job


def _query_wiretap_servers() -> tuple[bool, list[str]]:
    if not os.path.exists(WIRETAP_PRINT_TREE):
        return False, []
    try:
        out = subprocess.check_output(
            [WIRETAP_PRINT_TREE, "-h", BACKBURNER_HOST],
            stderr=subprocess.DEVNULL,
            timeout=2.5,
        ).decode("utf-8", errors="ignore")
        servers = []
        for line in out.splitlines():
            m = re.search(r"\(SERVER\)\s+Node ID:\s*(\S+)", line)
            if m and m.group(1) not in servers:
                servers.append(m.group(1))
        return ("Manager <node>" in out or len(servers) > 0), servers
    except Exception:
        return False, []


_server_node_path_cache: dict[str, str] = {}


def _query_server_details(server_ids: list[str]) -> list[dict]:
    details = []
    for srv in server_ids[:16]:
        info = {"id": srv, "name": srv, "state": "online", "job": ""}
        cached_path = _server_node_path_cache.get(srv)
        candidates = [cached_path] if cached_path else [f"/servers/{srv}", srv]
        for node_path in candidates:
            try:
                root = _run_wiretap_meta(["-n", node_path, "-s", "info"], timeout=1.2)
                if root is not None:
                    _server_node_path_cache[srv] = node_path
                    name = _read_xml_field(root, "name") or srv
                    state = (_read_xml_field(root, "state", "status") or "online").lower()
                    cur_job = _read_xml_field(root, "currentJob", "jobName", "job")
                    info = {"id": srv, "name": name, "state": state, "job": cur_job}
                    break
            except Exception:
                if cached_path:
                    _server_node_path_cache.pop(srv, None)
                continue
        details.append(info)
    return details


def backburner_loop():
    while True:
        try:
            _backburner_loop_run()
        except Exception as e:
            # The loop starts again (with fresh counters) instead of stopping for good
            loop_error("Backburner", e)
            time.sleep(BACKBURNER_POLL_INTERVAL)


def _backburner_loop_run():
    prev_jobs: dict[str, tuple[str, str]] = {}
    notified_errors: set[str] = set()
    notified_done: set[str] = set()
    cached_servers: list[str] = []
    cached_server_details: list[dict] = []
    cached_recent_done: list[dict] = []
    online_tree_cached = False
    tick = 0

    while True:
        mods = get_modules_snapshot()
        if not mods.get("backburner"):
            prev_jobs.clear()
            notified_errors.clear()
            notified_done.clear()
            cached_servers = []
            cached_server_details = []
            cached_recent_done = []
            online_tree_cached = False
            _server_node_path_cache.clear()
            with stats_lock:
                system_stats["backburner"] = _default_backburner_state()
            time.sleep(2.0)
            continue

        online_jobs, jobs = _query_wiretap_jobs("/jobs")

        # Space out wiretap_print_tree calls to limit the load and the Backburner log
        should_refresh_tree = (
            (tick == 0)
            or (not cached_servers and tick % 6 == 0)
            or (tick % 12 == 0)
        )
        if should_refresh_tree:
            online_tree, srv_list = _query_wiretap_servers()
            online_tree_cached = online_tree
            if online_tree:
                cached_servers = srv_list
                cached_server_details = _query_server_details(cached_servers)
        elif cached_servers and any(j["bucket"] == "active" for j in jobs) and tick % 2 == 0:
            cached_server_details = _query_server_details(cached_servers)

        online = online_jobs or online_tree_cached
        counts = {"active": 0, "waiting": 0, "error": 0, "suspended": 0}
        active_job = ""
        curr_jobs: dict[str, tuple[str, str]] = {}

        enriched_jobs: list[dict] = []
        detail_budget = 5
        for j in jobs:
            if detail_budget > 0 and j["bucket"] in ("active", "error"):
                j = _enrich_job_detail(j)
                detail_budget -= 1
            enriched_jobs.append(j)

        for j in enriched_jobs:
            jid = j["id"] or j["name"]
            jname = j["name"]
            bucket = j["bucket"]
            if bucket in counts:
                counts[bucket] += 1
            if bucket == "active" and not active_job:
                active_job = jname

            curr_jobs[jid] = (jname, bucket)
            prev_bucket = prev_jobs.get(jid, (None, None))[1]

            if DISCORD_WEBHOOK_URL:
                if bucket == "error" and jid not in notified_errors:
                    notified_errors.add(jid)
                    discord_queue.put(
                        _t("mon.erreur_backburner_sur_jname_heure_v", jname=jname, v=datetime.now().strftime('%H:%M:%S'))
                    )
                elif bucket == "complete" and prev_bucket in ("active", "waiting") and jid not in notified_done:
                    notified_done.add(jid)
                    discord_queue.put(
                        _t("mon.job_backburner_termine_jname_heure_v", jname=jname, v=datetime.now().strftime('%H:%M:%S'))
                    )

        disappeared = []
        if online_jobs:
            disappeared = [
                (jid, name)
                for jid, (name, st) in prev_jobs.items()
                if jid not in curr_jobs and st in ("active", "waiting") and jid not in notified_done
            ]

        if online_jobs and (disappeared or tick % 12 == 0):
            arch_ok, arch_jobs = _query_wiretap_jobs("/archive")
            if arch_ok:
                cached_recent_done = arch_jobs[-5:][::-1]
                if disappeared and DISCORD_WEBHOOK_URL:
                    arch_map = {(a["id"] or a["name"]): a["bucket"] for a in arch_jobs}
                    for jid, jname in disappeared:
                        arch_state = arch_map.get(jid)
                        if arch_state == "complete":
                            notified_done.add(jid)
                            discord_queue.put(
                                _t("mon.job_backburner_termine_jname_heure_v", jname=jname, v=datetime.now().strftime('%H:%M:%S'))
                            )
                        elif arch_state == "error" and jid not in notified_errors:
                            notified_errors.add(jid)
                            discord_queue.put(
                                _t("mon.erreur_backburner_sur_jname_heure_v", jname=jname, v=datetime.now().strftime('%H:%M:%S'))
                            )

        if online_jobs:
            prev_jobs = curr_jobs
            notified_errors &= set(curr_jobs.keys())
            notified_done &= set(curr_jobs.keys())

        order = {"active": 0, "error": 1, "waiting": 2, "suspended": 3, "complete": 4, "other": 5}
        sorted_jobs = sorted(enriched_jobs, key=lambda x: order.get(x["bucket"], 9))[:30]

        with stats_lock:
            system_stats["backburner"] = {
                "online": online,
                "active": counts["active"],
                "waiting": counts["waiting"],
                "error": counts["error"],
                "suspended": counts["suspended"],
                "servers": list(cached_servers) if online else [],
                "server_details": list(cached_server_details) if online else [],
                "active_job": active_job,
                "jobs": sorted_jobs if online else [],
                "recent_done": list(cached_recent_done) if online else [],
            }

        tick += 1
        time.sleep(BACKBURNER_POLL_INTERVAL)


# --- WEB ROUTES & API ---
@app.route("/thumbnails/<path:filename>")
@auth.login_required
def serve_thumbnail(filename):
    return send_from_directory(pipeline.thumb_dir, os.path.basename(filename))


@app.route("/manifest.json")
def serve_manifest():
    manifest = {
        "name": APP_NAME,
        "short_name": APP_NAME,
        "start_url": "/",
        "display": "standalone",
        "orientation": "any",
        "background_color": "#07090d",
        "theme_color": "#07090d",
    }
    return Response(json.dumps(manifest), mimetype="application/manifest+json")


@app.route("/wake_lock.mp4")
def serve_wake_lock_video():
    vpath = _ensure_wake_lock_video()
    if not vpath or not os.path.isfile(vpath):
        return ("", 404)
    return send_from_directory(os.path.dirname(vpath), os.path.basename(vpath), mimetype="video/mp4")


@app.route("/api/pipeline/status")
@auth.login_required
def api_pipeline_status():
    return jsonify({"ok": True, **_get_pipeline_state_snapshot()})


@app.route("/api/pipeline/run_idle_now", methods=["POST"])
@auth.login_required
def api_pipeline_run_idle_now():
    n = pipeline.trigger_idle_queue_now()
    return jsonify({"ok": True, "message": _t("mon.n_job_s_de_nuit_declenche", n=n) if n else _t("mon.file_de_nuit_vide")})


@app.route("/api/config", methods=["GET", "POST"])
@auth.login_required
def api_config():
    if request.method == "GET":
        return jsonify({"ok": True, "modules": get_modules_snapshot()})

    payload = request.get_json(silent=True) or {}
    with modules_lock:
        for k in DEFAULT_MODULES:
            if k in payload:
                enabled_modules[k] = bool(payload[k])
        snapshot = dict(enabled_modules)
    save_modules_config(snapshot)
    return jsonify({"ok": True, "modules": snapshot, "message": _t("mon.preferences_enregistrees")})


@app.route("/api/comfy/interrupt", methods=["POST"])
@auth.login_required
def comfy_interrupt():
    try:
        # A job stopped by hand must not be announced as "render finished" on Discord
        try:
            q = requests.get(f"{COMFYUI_URL}/queue", timeout=2).json() or {}
            _on_comfy_interrupted(_extract_prompt_ids(q.get("queue_running")))
        except Exception:
            pass
        r = requests.post(f"{COMFYUI_URL}/interrupt", json={}, timeout=3)
        if r.status_code == 200:
            return jsonify({"ok": True, "message": _t("mon.generation_comfyui_interrompue")})
        return jsonify({"ok": False, "message": _t("mon.erreur_comfyui_status_code", status_code=r.status_code)}), 502
    except Exception as e:
        return jsonify({"ok": False, "message": _t("mon.comfyui_injoignable", e=e)}), 502


@app.route("/api/comfy/free", methods=["POST"])
@auth.login_required
def comfy_free():
    try:
        r = requests.post(
            f"{COMFYUI_URL}/free",
            json={"unload_models": True, "free_memory": True},
            timeout=3,
        )
        if r.status_code == 200:
            _on_comfy_vram_freed()
            return jsonify({"ok": True, "vram_loaded": False, "message": _t("mon.signal_de_liberation_vram_envoye_a")})
        return jsonify({"ok": False, "message": _t("mon.erreur_comfyui_status_code", status_code=r.status_code)}), 502
    except Exception as e:
        return jsonify({"ok": False, "message": _t("mon.comfyui_injoignable", e=e)}), 502


@app.route("/api/lmstudio/unload", methods=["POST"])
@auth.login_required
def lmstudio_unload():
    payload = request.get_json(silent=True) or {}
    instance_id = payload.get("instance_id")
    if not instance_id:
        return jsonify({"ok": False, "message": _t("mon.instance_id_manquant")}), 400
    try:
        r = requests.post(
            f"{LMSTUDIO_ROUTER.url}/api/v1/models/unload",
            headers=LMSTUDIO_ROUTER.headers(),
            json={"instance_id": instance_id},
            timeout=5,
        )
        if r.status_code == 200:
            return jsonify({"ok": True, "message": _t("mon.modele_instance_id_ejecte_de_la", instance_id=instance_id)})
        return jsonify({"ok": False, "message": _t("mon.erreur_lm_studio_status_code", status_code=r.status_code)}), 502
    except Exception as e:
        return jsonify({"ok": False, "message": _t("mon.lm_studio_injoignable", e=e)}), 502


@app.route("/api/blender/toggle_pause", methods=["POST"])
@auth.login_required
def blender_toggle_pause():
    procs = _find_blender_processes()
    if not procs:
        return jsonify({"ok": False, "message": _t("mon.aucun_processus_blender_actif")}), 404
    cli_procs = [p for p in procs if p["is_cli"]]
    targets = cli_procs if cli_procs else procs
    is_paused = all(p["paused"] for p in targets)
    sig = signal.SIGCONT if is_paused else signal.SIGSTOP
    count = 0
    for p in targets:
        try:
            os.kill(p["pid"], sig)
            count += 1
        except Exception as e:
            logging.warning(_tl("log.mon.blender_signal_error_on_v_e", v=p['pid'], e=e))
    if count == 0:
        return jsonify({"ok": False, "message": _t("mon.impossible_d_envoyer_le_signal_a")}), 500
    return jsonify({"ok": True, "message": _t("mon.blender_repris" if is_paused else "mon.blender_en_pause")})


def resolve_loop():
    while True:
        mods = get_modules_snapshot()
        if not mods.get("resolve"):
            with stats_lock:
                system_stats["resolve"] = ResolveMonitor.default_state()
            time.sleep(2.5)
            continue

        with stats_lock:
            gpus_snap = copy.deepcopy(system_stats.get("gpus") or [])

        try:
            r_state, completed_proj = resolve_mon.poll(gpus_snap)
        except Exception as e:
            loop_error("Resolve", e)  # the loop goes on
            time.sleep(2.5)
            continue
        if completed_proj and DISCORD_WEBHOOK_URL:
            discord_queue.put(
                _t("mon.export_davinci_resolve_termine_completed_proj", completed_proj=completed_proj, v=datetime.now().strftime('%H:%M:%S'))
            )

        with stats_lock:
            system_stats["resolve"] = r_state
        time.sleep(2.5)


@app.route("/api/resolve/save_quit", methods=["POST"])
@auth.login_required
def resolve_save_quit():
    ok, msg = resolve_mon.save_and_quit()
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)


@app.route("/api/blender/stop", methods=["POST"])
@auth.login_required
def blender_stop():
    procs = _find_blender_processes()
    cli_procs = [p for p in procs if p["is_cli"]]
    if not cli_procs:
        return jsonify(
            {
                "ok": False,
                "message": _t("mon.stop_securise_reserve_aux_rendus_cli"),
            }
        ), 400
    stopped = 0
    for p in cli_procs:
        try:
            if p["paused"]:
                os.kill(p["pid"], signal.SIGCONT)
            os.kill(p["pid"], signal.SIGTERM)
            stopped += 1
        except Exception as e:
            logging.warning(_tl("log.mon.blender_stop_error_on_v_e", v=p['pid'], e=e))
    return jsonify({"ok": True, "message": _t("mon.signal_d_arret_envoye_stopped_rendu", stopped=stopped)})


# The page lives in templates/monitor.html, its texts in lang/<code>.json (see i18n.py)



@app.route("/")
@auth.login_required
def index():
    lang = current_lang()
    ext_html = render_template_string(EXT["page_html"]) if EXT.get("page_html") else ""
    return render_template("monitor.html", initial_modules=get_modules_snapshot(), ext_nav=EXT.get("nav") or [], ext_html=ext_html,
                           lang=lang, langs=i18n_available(), i18n_js=i18n_table(lang), app_name=APP_NAME,
                           clocks=HEADER_CLOCKS, support_url=SUPPORT_URL)


@app.route("/api/stats")
@auth.login_required
def get_stats():
    with stats_lock:
        payload = copy.deepcopy(system_stats)
    payload["modules"] = get_modules_snapshot()
    payload["pipeline"] = _get_pipeline_state_snapshot()
    payload["server_now"] = time.time()
    return jsonify(payload)


def _describe_pid(pid: int) -> str:
    try:
        proc = psutil.Process(pid)
        name = proc.name()
        if name.startswith("python"):
            cmd = proc.cmdline()
            for arg in cmd[1:]:
                if not arg.startswith("-") and arg.endswith(".py"):
                    return f"{name} ({os.path.basename(arg)})"
        return name
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return f"pid:{pid}"


def _get_gpu_processes(handle) -> list[dict]:
    merged: dict[int, dict] = {}
    for getter, ptype in (
        (getattr(pynvml, "nvmlDeviceGetComputeRunningProcesses", None), "Compute"),
        (getattr(pynvml, "nvmlDeviceGetGraphicsRunningProcesses", None), "Gfx"),
    ):
        if getter is None:
            continue
        try:
            procs = getter(handle) or []
        except Exception:
            continue
        for p in procs:
            pid = getattr(p, "pid", None)
            if pid is None:
                continue
            mem_bytes = getattr(p, "usedGpuMemory", None)
            mem_mb = int(round(mem_bytes / (1024**2))) if isinstance(mem_bytes, int) and mem_bytes > 0 else None
            if pid in merged:
                if ptype not in merged[pid]["types"]:
                    merged[pid]["types"].append(ptype)
                if mem_mb is not None:
                    merged[pid]["vram_mb"] = max(merged[pid]["vram_mb"] or 0, mem_mb)
            else:
                merged[pid] = {
                    "pid": pid,
                    "name": _describe_pid(pid),
                    "types": [ptype],
                    "vram_mb": mem_mb,
                }

    out = [
        {
            "pid": item["pid"],
            "name": item["name"],
            "type": "+".join(item["types"]),
            "vram_mb": item["vram_mb"],
        }
        for item in merged.values()
    ]
    out.sort(key=lambda x: x["vram_mb"] or 0, reverse=True)
    return out[:8]


def _get_throttle_flags(handle) -> list[str]:
    flags = []
    try:
        reasons = pynvml.nvmlDeviceGetCurrentClocksThrottleReasons(handle)
        thermal_mask = (
            getattr(pynvml, "nvmlClocksThrottleReasonHwThermalSlowdown", 0)
            | getattr(pynvml, "nvmlClocksThrottleReasonSwThermalSlowdown", 0)
        )
        power_mask = getattr(pynvml, "nvmlClocksThrottleReasonHwPowerBrakeSlowdown", 0)
        if reasons & thermal_mask:
            flags.append("Thermal")
        if reasons & power_mask:
            flags.append("PowerBrake")
    except Exception:
        pass
    return flags


def get_gpu_data():
    res = []
    try:
        for i, handle, short_name in GPU_HANDLES:
            util = pynvml.nvmlDeviceGetUtilizationRates(handle)
            mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
            temp = pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)

            try:
                power_w = int(round(pynvml.nvmlDeviceGetPowerUsage(handle) / 1000.0))
            except Exception:
                power_w = None

            try:
                power_limit_w = int(round(pynvml.nvmlDeviceGetPowerManagementLimit(handle) / 1000.0))
            except Exception:
                power_limit_w = None

            try:
                pstate = f"P{pynvml.nvmlDeviceGetPerformanceState(handle)}"
            except Exception:
                pstate = None

            try:
                fan = int(pynvml.nvmlDeviceGetFanSpeed(handle))
            except Exception:
                fan = None

            try:
                clock_gr = int(pynvml.nvmlDeviceGetClockInfo(handle, pynvml.NVML_CLOCK_GRAPHICS))
                clock_mem = int(pynvml.nvmlDeviceGetClockInfo(handle, pynvml.NVML_CLOCK_MEM))
            except Exception:
                clock_gr = clock_mem = None

            try:
                nvenc = int(pynvml.nvmlDeviceGetEncoderUtilization(handle)[0])
            except Exception:
                nvenc = None

            try:
                nvdec = int(pynvml.nvmlDeviceGetDecoderUtilization(handle)[0])
            except Exception:
                nvdec = None

            try:
                pcie_tx_mb = round(
                    pynvml.nvmlDeviceGetPcieThroughput(handle, pynvml.NVML_PCIE_UTIL_TX_BYTES) / 1024.0, 1
                )
                pcie_rx_mb = round(
                    pynvml.nvmlDeviceGetPcieThroughput(handle, pynvml.NVML_PCIE_UTIL_RX_BYTES) / 1024.0, 1
                )
            except Exception:
                pcie_tx_mb = pcie_rx_mb = None

            res.append(
                {
                    "id": i,
                    "name": short_name,
                    "usage": float(util.gpu),
                    "mem_util": int(util.memory),
                    "temp": float(temp),
                    "power_w": power_w,
                    "power_limit_w": power_limit_w,
                    "pstate": pstate,
                    "fan": fan,
                    "clock_gr": clock_gr,
                    "clock_mem": clock_mem,
                    "nvenc": nvenc,
                    "nvdec": nvdec,
                    "pcie_tx_mb": pcie_tx_mb,
                    "pcie_rx_mb": pcie_rx_mb,
                    "throttle": _get_throttle_flags(handle),
                    "processes": _get_gpu_processes(handle),
                    "vram": mem.used // (1024**2),
                    "vram_total": mem.total // (1024**2),
                }
            )
    except Exception as e:
        log_throttled(logging.ERROR, _tl("log.mon.gpu_read_error_e", e=e))  # once a minute
    return res


def is_sftp_active() -> bool:
    sftp_tokens = ("internal-sftp", "sftp-server", "sshd:sftp")
    for proc in psutil.process_iter(["name"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if any(tok in name for tok in sftp_tokens):
                return True
            if name.startswith("sshd") or "sftp" in name:
                cmdline = " ".join(proc.cmdline() or []).lower()
                if any(tok in cmdline for tok in sftp_tokens):
                    return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


def monitor_loop():
    ensure_watchdog_started()

    last_net = psutil.net_io_counters()
    last_time = time.time()
    loop_counter = 0
    cached_sftp = False
    cached_bans = 0
    disk_alert_sent = False

    while True:
        try:
            mods = get_modules_snapshot()
            if mods.get("sftp") and watchdog_observer is None and loop_counter % 10 == 0:
                ensure_watchdog_started()

            cpu = psutil.cpu_percent()
            ram = psutil.virtual_memory()
            gpus = get_gpu_data()
            monitored_path = get_monitored_disk_path()
            disk = psutil.disk_usage(monitored_path)
            disk_free_str = f"{disk.free // (1024**3)} GB"

            if DISCORD_WEBHOOK_URL:
                if disk.percent >= DISK_ALERT_PERCENT and not disk_alert_sent:
                    disk_alert_sent = True
                    discord_queue.put(
                        _t("mon.alerte_stockage_partition_monitored_path_a", monitored_path=monitored_path, percent=disk.percent, disk_free_str=disk_free_str)
                    )
                elif disk.percent < (DISK_ALERT_PERCENT - 5.0):
                    disk_alert_sent = False

            now = time.time()
            curr_net = psutil.net_io_counters()
            dt = now - last_time
            if dt > 0:
                down_speed = max(0.0, ((curr_net.bytes_recv - last_net.bytes_recv) * 8 / 1024 / 1024) / dt)
                up_speed = max(0.0, ((curr_net.bytes_sent - last_net.bytes_sent) * 8 / 1024 / 1024) / dt)
            else:
                down_speed = up_speed = 0.0
            last_net, last_time = curr_net, now

            if mods.get("sftp"):
                if loop_counter % 4 == 0:
                    cached_sftp = is_sftp_active()
            else:
                cached_sftp = False

            if mods.get("sftp") and mods.get("fail2ban"):
                if loop_counter % 10 == 0:
                    cached_bans = get_fail2ban_count()
            else:
                cached_bans = 0

            with stats_lock:
                is_idle = all(g["usage"] < THRESHOLD_GPU for g in gpus) if gpus else True
                bb_active = mods.get("backburner") and system_stats["backburner"].get("active", 0) > 0
                bl_active = (
                    mods.get("blender")
                    and system_stats["blender"].get("rendering", False)
                    and not system_stats["blender"].get("paused", False)
                )
                res_active = mods.get("resolve") and system_stats.get("resolve", {}).get("rendering", False)
                curr_is_idle = is_idle and cpu < THRESHOLD_CPU
                system_stats.update(
                    {
                        "cpu_usage": cpu,
                        "ram_percent": ram.percent,
                        "ram_used_gb": round(ram.used / (1024**3), 1),
                        "ram_total_gb": int(round(ram.total / (1024**3))),
                        "gpus": gpus,
                        "disk_percent": disk.percent,
                        "disk_free": disk_free_str,
                        "net_up": up_speed,
                        "net_down": down_speed,
                        "ban_count": cached_bans,
                        "sftp_status": cached_sftp,
                        "last_update": time.strftime("%H:%M:%S"),
                        "status": "IDLE" if (curr_is_idle and not bb_active and not bl_active and not res_active) else "WORK",
                    }
                )

            pipeline.update_idle_state(
                is_idle=curr_is_idle,
                backburner_active=bool(bb_active),
                blender_active=bool(bl_active),
                resolve_active=bool(res_active),
            )
            loop_counter += 1
        except Exception as e:
            log_throttled(logging.ERROR, _tl("log.mon.loop_error_e", e=e))  # once a minute

        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    try:
        os.nice(15)
    except OSError:
        pass

    pipeline.start()
    threading.Thread(target=monitor_loop, daemon=True).start()
    threading.Thread(target=ai_services_loop, daemon=True).start()
    threading.Thread(target=backburner_loop, daemon=True).start()
    threading.Thread(target=resolve_loop, daemon=True).start()

    try:
        if waitress_serve is not None:
            print(_tl("log.mon.dashboard_waitress_lance_sur_http_flask", FLASK_HOST=FLASK_HOST, FLASK_PORT=FLASK_PORT))
            print(_tl("log.mon.appuyez_sur_ctrl_c_pour_arreter"))
            proxy_kw = ({"trusted_proxy": TRUSTED_PROXY, "trusted_proxy_headers": "x-forwarded-for",
                         "trusted_proxy_count": 1} if TRUSTED_PROXY else {})
            waitress_serve(app, host=FLASK_HOST, port=FLASK_PORT, threads=WAITRESS_THREADS, **proxy_kw)
        else:
            logging.warning(_tl("log.mon.waitress_non_installe_fallback_sur_le"))
            print(_tl("log.mon.dashboard_flask_dev_lance_sur_http", FLASK_HOST=FLASK_HOST, FLASK_PORT=FLASK_PORT))
            print(_tl("log.mon.appuyez_sur_ctrl_c_pour_arreter"))
            app.run(host=FLASK_HOST, port=FLASK_PORT, debug=False, threaded=True, use_reloader=False)
    except KeyboardInterrupt:
        print(_tl("log.mon.arret_demande_par_l_utilisateur"))
    finally:
        stop_watchdog()
        try:
            pynvml.nvmlShutdown()
            print(_tl("log.mon.nvml_shutdown_ok"))
        except Exception:
            pass
        print(_tl("log.mon.fermeture_du_script"))
