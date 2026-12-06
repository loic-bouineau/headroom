import copy
import hashlib
import json
import logging
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from datetime import datetime

import requests

from i18n import t as _t, tl as _tl  # Texts in the chosen language (lang/<code>.json)


IMAGE_EXTS = {".exr", ".dpx", ".tif", ".tiff", ".png", ".jpg", ".jpeg", ".webp"}
MEDIA_EXTS = {".mov", ".mp4", ".mxf", ".avi", ".mkv", ".webm", ".gif", ".wav", ".aif", ".aiff"}
VIDEO_CONTAINER_EXTS = {".mov", ".mp4", ".mxf", ".avi", ".mkv", ".webm"}
# The same error repeating (monitoring loop) is written to the log only once a minute,
# with the number of repeats left out: the log stays readable and does not grow for nothing.
_log_repeat_lock = threading.Lock()
_log_repeat: dict[str, list] = {}


def log_throttled(level: int, msg: str, every: float = 60.0):
    now = time.time()
    with _log_repeat_lock:
        last = _log_repeat.get(msg)
        if last is not None and now - last[0] < every:
            last[1] += 1
            return
        hidden = last[1] if last is not None else 0
        _log_repeat[msg] = [now, 0]
        if len(_log_repeat) > 500:
            for k in [k for k, v in _log_repeat.items() if now - v[0] > every][:250]:
                _log_repeat.pop(k, None)
    logging.log(level, msg + (_tl("log.pe.repete_n_fois", n=hidden) if hidden else ""))


def loop_error(name: str, e: Exception):
    """Unexpected error in a background loop: logged (once a minute), the loop goes on."""
    log_throttled(logging.ERROR, _tl("log.pe.erreur_boucle", name=name, e=f"{type(e).__name__}: {e}"))


SEQ_REGEX = re.compile(
    r"^(?P<prefix>.*?)(?P<sep>[._-])(?P<frame>\d{3,8})\.(?P<ext>exr|dpx|tif|tiff|png|jpe?g)$",
    re.IGNORECASE,
)

NON_MEDIA_LABELS = {
    ".zip": _t("pe.archive_zip"),
    ".rar": _t("pe.archive_rar"),
    ".7z": _t("pe.archive_7_zip"),
    ".tar": _t("pe.archive_tar"),
    ".gz": _t("pe.archive_gz"),
    ".tgz": _t("pe.archive_tgz"),
    ".dmg": _t("pe.image_disque_dmg"),
    ".pkg": _t("pe.paquet_pkg"),
    ".iso": _t("pe.image_iso"),
    ".pdf": _t("pe.document_pdf"),
    ".blend": _t("pe.projet_blender"),
    ".nk": _t("pe.script_nuke"),
    ".aep": _t("pe.projet_after_effects"),
    ".prproj": _t("pe.projet_premiere"),
    ".drp": _t("pe.projet_davinci_resolve"),
    ".json": _t("pe.fichier_json"),
    ".cube": _t("pe.lut_3d_cube"),
}


def is_file_stable(
    filepath: str,
    timeout: float = 600.0,
    interval: float = 1.0,
    min_stable_checks: int = 2,
    ffprobe_bin: str | None = None,
) -> bool:
    """
    Waits until the file stops growing (suited to large SFTP transfers and to the Linux RAM cache).
    As long as the size changes, keeps waiting up to `timeout`.
    If `ffprobe_bin` is given for a video container, also checks that the file is readable (moov atom present).
    """
    if not os.path.exists(filepath):
        return False

    last_size = -1
    stable_hits = 0
    start_time = time.time()
    ext = os.path.splitext(filepath)[1].lower()
    needs_probe = bool(ffprobe_bin and ext in VIDEO_CONTAINER_EXTS)

    while (time.time() - start_time) < timeout:
        try:
            if not os.path.exists(filepath):
                return False
            current_size = os.path.getsize(filepath)
            if current_size == last_size and last_size != -1:
                stable_hits += 1
                if stable_hits >= min_stable_checks:
                    if needs_probe and current_size > 0:
                        try:
                            subprocess.run(
                                [ffprobe_bin, "-v", "error", "-show_format", filepath],
                                timeout=5,
                                check=True,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                            )
                            return True
                        except Exception:
                            stable_hits = max(0, min_stable_checks - 1)
                    else:
                        return True
            else:
                stable_hits = 0
            last_size = current_size
        except OSError:
            stable_hits = 0
        time.sleep(interval)
    return False


def _format_size(size_bytes: int) -> str:
    val = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.1f} {unit}" if unit in ("GB", "TB") else f"{int(val)} {unit}"
        val /= 1024
    return f"{val:.1f} TB"


def lmstudio_is_remote(url: str) -> bool:
    """LM Studio on another machine? LMSTUDIO_REMOTE=1/0 forces the answer; otherwise guessed from the address."""
    import socket
    import urllib.parse
    forced = os.getenv("LMSTUDIO_REMOTE", "auto").strip().lower()
    if forced in ("1", "true", "yes", "oui"):
        return True
    if forced in ("0", "false", "no", "non"):
        return False
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    local = {"", "localhost", "127.0.0.1", "::1", "0.0.0.0", socket.gethostname().lower()}
    try:
        local.add(socket.gethostbyname(socket.gethostname()))
    except Exception:
        pass
    return host not in local and not host.startswith("127.")


class LmStudioRouter:
    """Chooses which LM Studio to use: the main one (e.g. a remote Mac) if it answers, else the local backup.
    Checks in the background every `check_interval` seconds; goes back to the main one as soon as it answers.
    With no backup configured, it is simply the main address."""

    def __init__(self, primary_url: str, primary_headers_fn=None, fallback_url: str = "", fallback_headers_fn=None,
                 check_interval: float = 10.0, on_switch=None):
        self.primary_url = (primary_url or "").rstrip("/")
        self.fallback_url = (fallback_url or "").rstrip("/")
        if self.fallback_url == self.primary_url:
            self.fallback_url = ""
        self._primary_headers_fn = primary_headers_fn or (lambda: {})
        self._fallback_headers_fn = fallback_headers_fn or (lambda: {})
        self._active = self.primary_url
        self._lock = threading.Lock()
        self._remote_cache: dict[str, bool] = {}
        self.on_switch = on_switch
        self.check_interval = max(3.0, float(check_interval))
        if self.fallback_url:
            self._refresh()
            threading.Thread(target=self._loop, daemon=True, name="lmstudio-router").start()

    # --- state ---
    @property
    def url(self) -> str:
        with self._lock:
            return self._active

    def headers(self) -> dict:
        return (self._fallback_headers_fn if self.using_fallback() else self._primary_headers_fn)() or {}

    def using_fallback(self) -> bool:
        with self._lock:
            return bool(self.fallback_url) and self._active == self.fallback_url

    def is_remote(self, url: str = "") -> bool:
        u = url or self.url
        if u not in self._remote_cache:
            self._remote_cache[u] = lmstudio_is_remote(u)
        return self._remote_cache[u]

    def status(self) -> dict:
        return {"active": self.url, "primary": self.primary_url, "fallback": self.fallback_url,
                "using_fallback": self.using_fallback(), "remote": self.is_remote()}

    # --- monitoring ---
    @staticmethod
    def _alive(url: str, headers: dict) -> bool:
        try:
            r = requests.get(f"{url}/api/v1/models", headers=headers, timeout=3)
            if r.status_code == 404:
                r = requests.get(f"{url}/api/v0/models", headers=headers, timeout=3)
            return r.status_code == 200
        except Exception:
            return False

    def _refresh(self):
        primary_ok = self._alive(self.primary_url, self._primary_headers_fn() or {})
        if primary_ok:
            new = self.primary_url
        elif self._alive(self.fallback_url, self._fallback_headers_fn() or {}):
            new = self.fallback_url
        else:
            new = self.url  # nobody answers: stay where we are
        with self._lock:
            old, self._active = self._active, new
        if new != old:
            if new == self.fallback_url:
                logging.warning(_tl("log.pe.lm_studio_principal_injoignable_primary_url", primary_url=self.primary_url, fallback_url=self.fallback_url))
            else:
                logging.info(_tl("log.pe.lm_studio_principal_de_retour_primary", primary_url=self.primary_url))
                self._unload_fallback()
            if self.on_switch:
                try:
                    self.on_switch(old, new)
                except Exception as e:
                    logging.debug(_tl("log.pe.lm_studio_switch_callback_error_e", e=e))

    def _unload_fallback(self):
        """Back to the main one: unload the model from the local backup to give its VRAM back to ComfyUI/Resolve."""
        if not self.fallback_url or self.is_remote(self.fallback_url):
            return
        headers = self._fallback_headers_fn() or {}
        try:
            r = requests.get(f"{self.fallback_url}/api/v1/models", headers=headers, timeout=3)
            if r.status_code != 200:
                return
            for m in r.json().get("models", []):
                for inst in m.get("loaded_instances") or []:
                    iid = inst.get("id") or m.get("key")
                    if iid:
                        requests.post(f"{self.fallback_url}/api/v1/models/unload", headers=headers, json={"instance_id": iid}, timeout=6)
                        logging.info(_tl("log.pe.secours_iid_decharge_le_principal_a", iid=iid))
        except Exception as e:
            logging.debug(_tl("log.pe.unload_fallback_skipped_e", e=e))

    def _loop(self):
        while True:
            time.sleep(self.check_interval)
            try:
                self._refresh()
            except Exception as e:
                logging.debug(_tl("log.pe.lm_studio_router_check_error_e", e=e))


class PipelineEngine:
    def __init__(
        self,
        base_dir: str,
        stats_lock: threading.Lock,
        system_stats: dict,
        discord_queue,
        comfyui_url: str,
        lmstudio_url: str,
        lmstudio_headers_fn,
        lmstudio_router=None,
    ):
        self.base_dir = base_dir
        self.config_path = os.path.join(base_dir, "pipeline_config.json")
        self.stats_lock = stats_lock
        self.system_stats = system_stats
        self.discord_queue = discord_queue
        self.comfyui_url = comfyui_url.rstrip("/")
        self.lms = lmstudio_router or LmStudioRouter(lmstudio_url, lmstudio_headers_fn)

        self.ffmpeg_bin = shutil.which("ffmpeg")
        self.ffprobe_bin = shutil.which("ffprobe")
        self.oiiotool_bin = shutil.which("oiiotool")
        self._drawtext_supported: bool | None = None

        self.config = self._load_config()
        env_thumbs = os.getenv("THUMBNAILS_DIR", "").strip()
        self.thumb_dir = self._resolve_path(env_thumbs or self.config.get("thumbnails_dir", "thumbnails"))
        os.makedirs(self.thumb_dir, exist_ok=True)
        self._ensure_pipeline_dirs()

        # Buffers & locks
        self._seq_lock = threading.Lock()
        self._seq_buffer: dict[tuple, dict] = {}
        # SFTP files analysed (ffprobe, thumbnail, dailies) at most N at a time: 150 files dropped
        # at once used to start 150 ffmpeg processes together
        try:
            n_par = max(1, int(os.getenv("SFTP_MAX_PARALLEL", "2") or 2))
        except ValueError:
            n_par = 2
        self._media_slots = threading.BoundedSemaphore(n_par)

        # Discord grouping (anti-spam) for SFTP drops arriving in bursts
        self.sftp_batch_sec = float(os.getenv("SFTP_DISCORD_BATCH_SEC", 8.0))
        self.sftp_batch_max_sec = float(os.getenv("SFTP_DISCORD_MAX_WAIT_SEC", 45.0))
        self._sftp_discord_lock = threading.Lock()
        self._sftp_discord_items: list[dict] = []
        self._sftp_discord_first_ts: float = 0.0
        self._sftp_discord_last_ts: float = 0.0

        self._hf_lock = threading.Lock()
        self._hf_seen_sizes: dict[str, tuple[int, float]] = {}
        self._hf_in_progress: set[str] = set()
        self._idle_queue: list[tuple[dict, str]] = []
        # prompt_id of jobs started by HotFolders (ignored by the generic ComfyUI tracking in monitor.py)
        self._own_prompt_ids: deque[str] = deque(maxlen=500)

        self._idle_since: float | None = None
        self._was_backburner_active = False
        self._was_blender_active = False
        self._force_idle_run = False

        # State exposed to the API
        self.state_lock = threading.Lock()
        self.pipeline_state = {
            "hotfolders": [],
            "idle_queue_count": 0,
            "last_qc": None,
        }

    def _resolve_path(self, p: str) -> str:
        if not p:
            return ""
        return p if os.path.isabs(p) else os.path.join(self.base_dir, p)

    def _has_drawtext(self) -> bool:
        if self._drawtext_supported is not None:
            return self._drawtext_supported
        if not self.ffmpeg_bin:
            self._drawtext_supported = False
            return False
        try:
            out = subprocess.check_output(
                [self.ffmpeg_bin, "-hide_banner", "-filters"],
                stderr=subprocess.STDOUT,
                timeout=4,
            ).decode("utf-8", errors="ignore")
            self._drawtext_supported = " drawtext " in out
        except Exception:
            self._drawtext_supported = False
        return self._drawtext_supported

    def _load_config(self) -> dict:
        default_cfg = {
            "thumbnails_dir": "thumbnails",
            "seq_settle_sec": 3.0,
            "lut_path": "",
            "qc_rules": {
                "enabled": True,
                "allowed_codecs": [],
                "expected_width": 0,
                "expected_height": 0,
                "expected_fps": 0.0,
                "min_bytes": 1024,
            },
            "idle_queue": {"idle_delay_sec": 20, "interrupt_comfy_on_backburner": True, "interrupt_comfy_on_blender": True},
            "auto_dailies": {
                "enabled": False,
                "output_dir": "dailies_out",
                "watermark": "WIP",
                "max_width": 1280,
            },
            "hotfolders": [],
        }
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                default_cfg.update(loaded)
            except Exception as e:
                logging.warning(_tl("log.pe.pipeline_config_load_error_e", e=e))
        return default_cfg

    def _ensure_pipeline_dirs(self):
        dailies_cfg = self.config.get("auto_dailies", {})
        if dailies_cfg.get("enabled") and dailies_cfg.get("output_dir"):
            os.makedirs(self._resolve_path(dailies_cfg["output_dir"]), exist_ok=True)
        for hf in self.config.get("hotfolders", []):
            if hf.get("enabled"):
                for key in ("in_dir", "out_dir"):
                    if hf.get(key):
                        os.makedirs(self._resolve_path(hf[key]), exist_ok=True)
                in_dir = self._resolve_path(hf.get("in_dir", ""))
                if in_dir:
                    os.makedirs(os.path.join(in_dir, "_done"), exist_ok=True)
                    os.makedirs(os.path.join(in_dir, "_error"), exist_ok=True)

    # ------------------------------------------------------------------
    # 1. TECHNICAL INSPECTION + AUTO-QC + THUMBNAILS
    # ------------------------------------------------------------------
    def inspect_media_full(self, filepath: str) -> dict:
        info = {
            "summary": "",
            "codec": "",
            "width": 0,
            "height": 0,
            "fps": 0.0,
            "duration": "",
            "duration_sec": 0.0,
            "pix_fmt": "",
            "color_space": "",
            "timecode": "",
        }
        if not self.ffprobe_bin or not os.path.isfile(filepath):
            return info

        try:
            out = subprocess.check_output(
                [
                    self.ffprobe_bin,
                    "-v", "quiet",
                    "-print_format", "json",
                    "-show_format",
                    "-show_streams",
                    filepath,
                ],
                stderr=subprocess.DEVNULL,
                timeout=6,
            ).decode("utf-8", errors="ignore")
            data = json.loads(out)
            streams = data.get("streams", [])
            fmt = data.get("format", {})

            dur_raw = fmt.get("duration")
            if dur_raw:
                try:
                    dur_f = float(dur_raw)
                    info["duration_sec"] = max(0.0, dur_f)
                    secs = int(dur_f)
                    mins, s = divmod(secs, 60)
                    hrs, mins = divmod(mins, 60)
                    info["duration"] = f"{hrs:02d}:{mins:02d}:{s:02d}" if hrs else f"{mins:02d}:{s:02d}"
                except (ValueError, TypeError):
                    pass

            fmt_tags = fmt.get("tags") or {}
            info["timecode"] = fmt_tags.get("timecode", "")

            v = next((s for s in streams if s.get("codec_type") == "video"), None)
            if v:
                info["codec"] = (v.get("codec_name") or "").upper()
                info["width"] = int(v.get("width") or 0)
                info["height"] = int(v.get("height") or 0)
                info["pix_fmt"] = v.get("pix_fmt") or ""
                info["color_space"] = v.get("color_space") or v.get("color_primaries") or ""
                if not info["timecode"]:
                    info["timecode"] = (v.get("tags") or {}).get("timecode", "")

                if info["duration_sec"] <= 0 and v.get("duration"):
                    try:
                        info["duration_sec"] = max(0.0, float(v["duration"]))
                    except (ValueError, TypeError):
                        pass

                rate = v.get("avg_frame_rate") or v.get("r_frame_rate") or ""
                if "/" in rate:
                    try:
                        num, den = map(float, rate.split("/", 1))
                        if den > 0 and num > 0:
                            info["fps"] = round(num / den, 3)
                    except ValueError:
                        pass

                fps_str = ""
                if info["fps"] > 0:
                    fps_str = (
                        f"{int(round(info['fps']))}fps"
                        if abs(info["fps"] - round(info["fps"])) < 0.05
                        else f"{info['fps']:.2f}fps"
                    )
                res_str = f"{info['width']}x{info['height']}" if info["width"] and info["height"] else ""
                parts = [p for p in (info["codec"], res_str, fps_str, info["pix_fmt"], info["duration"]) if p]
                info["summary"] = " · ".join(parts)
                return info

            a = next((s for s in streams if s.get("codec_type") == "audio"), None)
            if a:
                info["codec"] = (a.get("codec_name") or "").upper()
                sr = a.get("sample_rate")
                sr_str = f"{int(sr)//1000}kHz" if sr and str(sr).isdigit() else ""
                parts = [p for p in (info["codec"], sr_str, info["duration"]) if p]
                info["summary"] = " · ".join(parts)
        except Exception as e:
            logging.debug(_tl("log.pe.ffprobe_error_on_filepath_e", filepath=filepath, e=e))
        return info

    def evaluate_qc(self, size_bytes: int, tech: dict, missing_frames: list[int] | None = None, zero_files: int = 0) -> tuple[str, list[str]]:
        rules = self.config.get("qc_rules", {})
        if not rules.get("enabled", False):
            return "NONE", []

        issues = []
        min_bytes = int(rules.get("min_bytes", 0))
        if size_bytes < min_bytes:
            issues.append(_t("pe.qc_taille_trop_faible", size=size_bytes))
        if zero_files > 0:
            issues.append(_t("pe.zero_files_fichier_s_vide_s", zero_files=zero_files))
        if missing_frames:
            sample = ", ".join(str(x) for x in missing_frames[:5])
            suffix = "..." if len(missing_frames) > 5 else ""
            issues.append(_t("pe.qc_frames_manquantes", n=len(missing_frames), sample=sample + suffix))

        allowed = [c.strip().lower() for c in rules.get("allowed_codecs", []) if c.strip()]
        if allowed and tech.get("codec") and tech["codec"].lower() not in allowed:
            issues.append(_t("pe.qc_codec_non_conforme", codec=tech['codec']))

        exp_w = int(rules.get("expected_width") or 0)
        exp_h = int(rules.get("expected_height") or 0)
        if exp_w and tech.get("width") and tech["width"] != exp_w:
            issues.append(_t("pe.qc_largeur", got=tech['width'], expected=exp_w))
        if exp_h and tech.get("height") and tech["height"] != exp_h:
            issues.append(_t("pe.qc_hauteur", got=tech['height'], expected=exp_h))

        exp_fps = float(rules.get("expected_fps") or 0.0)
        if exp_fps > 0 and tech.get("fps") and abs(tech["fps"] - exp_fps) > 0.1:
            issues.append(f"FPS {tech['fps']} != {exp_fps}")

        return ("FAIL" if issues else "PASS"), issues

    def generate_thumbnail(self, filepath: str, prefix: str = "thumb", duration_sec: float = 0.0) -> str:
        """Makes a 480px JPG thumbnail (short videos < 1 s included) and returns the file name."""
        if not os.path.isfile(filepath):
            return ""
        ext = os.path.splitext(filepath)[1].lower()
        if ext not in IMAGE_EXTS and ext not in MEDIA_EXTS:
            return ""
        if ext in (".wav", ".aif", ".aiff"):
            return ""

        out_name = f"{prefix}_{int(time.time() * 1000)}_{random.randint(100, 999)}.jpg"
        out_path = os.path.join(self.thumb_dir, out_name)
        lut_path = self._resolve_path(self.config.get("lut_path", ""))

        try:
            thumbs = sorted(
                (
                    os.path.join(self.thumb_dir, f)
                    for f in os.listdir(self.thumb_dir)
                    if f.endswith(".jpg") and not f.startswith("rcp_")
                ),
                key=os.path.getmtime,
            )
            for old in thumbs[:-60]:
                os.remove(old)
            rcp_thumbs = sorted(
                (
                    os.path.join(self.thumb_dir, f)
                    for f in os.listdir(self.thumb_dir)
                    if f.endswith(".jpg") and f.startswith("rcp_")
                ),
                key=os.path.getmtime,
            )
            for old in rcp_thumbs[:-400]:
                os.remove(old)
        except Exception:
            pass

        if self.ffmpeg_bin:
            seek_opts: list[str] = []
            if ext in MEDIA_EXTS:
                if duration_sec >= 1.5:
                    seek_opts = ["-ss", "00:00:01"]
                elif duration_sec > 0.2:
                    seek_opts = ["-ss", f"{duration_sec * 0.25:.2f}"]

            vf = ["scale=480:-2"]
            if lut_path and os.path.isfile(lut_path):
                safe_lut = lut_path.replace("\\", "/").replace(":", "\\:")
                vf.append(f"lut3d='{safe_lut}'")

            for attempt_seek in (seek_opts, []) if seek_opts else ([],):
                cmd = [self.ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
                if ext == ".exr":
                    cmd += ["-apply_trc", "iec61966_2_1"]
                cmd += attempt_seek
                cmd += ["-i", filepath, "-vf", ",".join(vf), "-frames:v", "1", "-q:v", "4", out_path]

                try:
                    res = subprocess.run(cmd, timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                    if res.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
                        return out_name
                    if attempt_seek == [] and res.returncode != 0:
                        err_txt = (res.stderr or b"").decode("utf-8", errors="ignore").strip()
                        logging.warning(_tl("log.pe.ffmpeg_thumb_failed_v_v2", v=os.path.basename(filepath), v2=err_txt[:250]))
                except Exception as e:
                    logging.warning(_tl("log.pe.ffmpeg_thumb_exception_v_e", v=os.path.basename(filepath), e=e))

        if ext in (".exr", ".dpx") and self.oiiotool_bin:
            try:
                subprocess.run(
                    [self.oiiotool_bin, filepath, "--ch", "R,G,B", "--powc", "0.4545", "--resize", "480x0", "-o", out_path],
                    timeout=10,
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
                    return out_name
            except Exception as e:
                logging.debug(_tl("log.pe.oiiotool_thumb_failed_filepath_e", filepath=filepath, e=e))

        return ""

    # ------------------------------------------------------------------
    # 2. SFTP INPUTS + DISCORD ANTI-SPAM
    # ------------------------------------------------------------------
    def handle_incoming_dir(self, rel_path: str):
        clean_rel = rel_path.strip("/\\") or os.path.basename(rel_path)
        with self.stats_lock:
            transfers = self.system_stats.setdefault("recent_transfers", [])
            transfers.insert(
                0,
                {
                    "name": f"📁 {clean_rel}/",
                    "size": _t("pe.dossier"),
                    "time": time.strftime("%H:%M:%S"),
                    "ts": time.time(),
                    "is_render": False,
                    "media": _t("pe.nouveau_dossier_cree"),
                },
            )
            self.system_stats["recent_transfers"] = transfers[:12]

        self._enqueue_sftp_discord(
            {
                "kind": "dir",
                "name": f"{clean_rel}/",
                "size_bytes": 0,
                "size_str": _t("pe.dossier"),
                "qc_status": "NONE",
                "qc_issues": [],
                "thumb_name": "",
                "single_caption": _t("pe.nouveau_dossier_sftp_cree_dans_upload", clean_rel=clean_rel, v=datetime.now().strftime('%H:%M:%S')),
            }
        )

    def handle_incoming_file(self, filepath: str):
        filename = os.path.basename(filepath)
        m = SEQ_REGEX.match(filename)
        if m:
            key = (
                os.path.dirname(filepath),
                m.group("prefix"),
                m.group("sep"),
                len(m.group("frame")),
                m.group("ext").lower(),
            )
            frame_num = int(m.group("frame"))
            with self._seq_lock:
                bucket = self._seq_buffer.setdefault(
                    key, {"frames": {}, "last_seen": time.time()}
                )
                bucket["frames"][frame_num] = filepath
                bucket["last_seen"] = time.time()
            return

        threading.Thread(target=self._process_single_media, args=(filepath, False), daemon=True).start()

    def _record_transfer(self, entry: dict):
        with self.stats_lock:
            self.system_stats["recent_transfers"].insert(0, entry)
            self.system_stats["recent_transfers"] = self.system_stats["recent_transfers"][:12]
        with self.state_lock:
            self.pipeline_state["last_qc"] = {
                "name": entry["name"],
                "qc_status": entry.get("qc_status", "NONE"),
                "qc_issues": entry.get("qc_issues", []),
                "time": entry["time"],
            }

    def _send_discord_media(self, caption: str, thumb_name: str = ""):
        thumb_path = os.path.join(self.thumb_dir, thumb_name) if thumb_name else ""
        if thumb_path and os.path.isfile(thumb_path):
            try:
                with open(thumb_path, "rb") as f:
                    self.discord_queue.put({"content": caption, "file": (thumb_name, f.read())})
                return
            except Exception:
                pass
        self.discord_queue.put(caption)

    def _enqueue_sftp_discord(self, item: dict):
        now = time.time()
        with self._sftp_discord_lock:
            if not self._sftp_discord_items:
                self._sftp_discord_first_ts = now
            self._sftp_discord_items.append(item)
            self._sftp_discord_last_ts = now

    def _flush_sftp_discord_items(self, items: list[dict]):
        if not items:
            return
        if len(items) == 1:
            it = items[0]
            self._send_discord_media(it["single_caption"], it.get("thumb_name", ""))
            return

        dirs = [i for i in items if i["kind"] == "dir"]
        files = [i for i in items if i["kind"] != "dir"]
        total_bytes = sum(i.get("size_bytes", 0) for i in files)
        total_size_str = _format_size(total_bytes)

        qc_pass = sum(1 for i in files if i.get("qc_status") == "PASS")
        qc_fails = [i for i in files if i.get("qc_status") == "FAIL"]

        lines = [_t("pe.lot_sftp_recu_v_fichier_s", v=len(files), v2=len(dirs), total_size_str=total_size_str)]

        if dirs:
            dir_sample = ", ".join(f"`{d['name']}`" for d in dirs[:3])
            extra_dirs = f" *(+{len(dirs) - 3} autres)*" if len(dirs) > 3 else ""
            lines.append(_t("pe.dossier_s_dir_sample_extra_dirs", dir_sample=dir_sample, extra_dirs=extra_dirs))

        if qc_pass or qc_fails:
            qc_parts = []
            if qc_pass:
                qc_parts.append(f"✅ {qc_pass} PASS")
            if qc_fails:
                qc_parts.append(f"🚨 **{len(qc_fails)} FAIL**")
            lines.append("🔍 Auto-QC : " + " | ".join(qc_parts))

        if qc_fails:
            for f in qc_fails[:3]:
                issues_txt = ", ".join(f.get("qc_issues") or [])
                lines.append(f"• ⚠️ `{f['name']}` → {issues_txt}")

        normal_files = [f for f in files if f.get("qc_status") != "FAIL"]
        if normal_files:
            lines.append("📄 **Contenu :**")
            for f in normal_files[:6]:
                lines.append(f"• `{f['name']}` ({f['size_str']})")
            if len(normal_files) > 6:
                lines.append(_t("pe.et_v_autre_s_fichier_s", v=len(normal_files) - 6))

        lines.append(f"⏰ {datetime.now().strftime('%H:%M:%S')}")
        msg = "\n".join(lines)
        if len(msg) > 1950:
            msg = msg[:1940] + "\n..."

        first_thumb = next((i.get("thumb_name", "") for i in files if i.get("thumb_name")), "")
        self._send_discord_media(msg, first_thumb)

    def _sftp_discord_flusher_loop(self):
        while True:
            to_flush: list[dict] = []
            now = time.time()
            with self._sftp_discord_lock:
                if self._sftp_discord_items:
                    quiet_elapsed = now - self._sftp_discord_last_ts
                    total_elapsed = now - self._sftp_discord_first_ts
                    if (
                        quiet_elapsed >= self.sftp_batch_sec
                        or total_elapsed >= self.sftp_batch_max_sec
                        or len(self._sftp_discord_items) >= 150
                    ):
                        to_flush = self._sftp_discord_items
                        self._sftp_discord_items = []
                        self._sftp_discord_first_ts = 0.0
                        self._sftp_discord_last_ts = 0.0
            if to_flush:
                try:
                    self._flush_sftp_discord_items(to_flush)
                except Exception as e:
                    logging.error(_tl("log.pe.sftp_discord_batch_flush_error_e", e=e))
            time.sleep(1.0)

    def _describe_non_media_file(self, filepath: str) -> str:
        ext = os.path.splitext(filepath)[1].lower()
        if ext in NON_MEDIA_LABELS:
            return NON_MEDIA_LABELS[ext]
        if ext:
            return _t("pe.fichier_v", v=ext.lstrip('.').upper())
        return _t("pe.fichier")

    def _process_single_media(self, filepath: str, from_backburner_hook: bool = False):
        with self._media_slots:
            try:
                self._process_single_media_now(filepath, from_backburner_hook)
            except Exception as e:
                logging.error(_tl("log.pe.analyse_fichier_impossible", name=os.path.basename(filepath), e=e))

    def _process_single_media_now(self, filepath: str, from_backburner_hook: bool = False):
        if not is_file_stable(filepath, timeout=600.0, interval=1.0, ffprobe_bin=self.ffprobe_bin):
            logging.warning(_tl("log.pe.fichier_instable_ou_disparu_abandonne_filepath", filepath=filepath))
            return
        if not os.path.isfile(filepath):
            return

        filename = os.path.basename(filepath)
        ext = os.path.splitext(filename)[1].lower()
        size_bytes = os.path.getsize(filepath)
        size_str = _format_size(size_bytes)
        is_render = "_LB" in filename or from_backburner_hook
        is_media = ext in IMAGE_EXTS or ext in MEDIA_EXTS

        if is_media:
            tech = self.inspect_media_full(filepath)
            qc_status, qc_issues = self.evaluate_qc(size_bytes, tech)
            thumb_name = self.generate_thumbnail(
                filepath, prefix="ingest", duration_sec=float(tech.get("duration_sec") or 0.0)
            )
            media_summary = tech["summary"]
        else:
            tech = {
                "summary": self._describe_non_media_file(filepath),
                "codec": "",
                "width": 0,
                "height": 0,
                "fps": 0.0,
                "duration": "",
                "duration_sec": 0.0,
                "pix_fmt": "",
                "color_space": "",
                "timecode": "",
            }
            qc_status, qc_issues = "NONE", []
            thumb_name = ""
            media_summary = tech["summary"]

        entry = {
            "name": filename,
            "size": size_str,
            "media": media_summary,
            "tech": tech,
            "qc_status": qc_status,
            "qc_issues": qc_issues,
            "thumb": f"/thumbnails/{thumb_name}" if thumb_name else "",
            "time": time.strftime("%H:%M:%S"),
            "ts": time.time(),
            "is_render": is_render,
            "is_sequence": False,
        }
        self._record_transfer(entry)

        qc_line = ""
        if qc_status == "PASS":
            qc_line = "\n✅ **Auto-QC : PASS**"
        elif qc_status == "FAIL":
            qc_line = "\n🚨 **Auto-QC : FAIL** → " + " | ".join(qc_issues)

        media_line = f"\n🎞️ `{media_summary}`" if media_summary else ""
        tc_line = f" · TC `{tech['timecode']}`" if tech.get("timecode") else ""
        header = _t("pe.rendu_backburner_termine") if is_render else (_t("pe.nouveau_fichier_recu") if not is_media else _t("pe.nouveau_media_recu"))
        caption = f"{header} `{filename}`\n📦 {size_str}{media_line}{tc_line}{qc_line}\n⏰ {datetime.now().strftime('%H:%M:%S')}"

        if is_render:
            self._send_discord_media(caption, thumb_name)
        else:
            self._enqueue_sftp_discord(
                {
                    "kind": "file",
                    "name": filename,
                    "size_bytes": size_bytes,
                    "size_str": size_str,
                    "qc_status": qc_status,
                    "qc_issues": qc_issues,
                    "thumb_name": thumb_name,
                    "single_caption": caption,
                }
            )

        if is_render and is_media and self.config.get("auto_dailies", {}).get("enabled"):
            self.create_dailies_mp4(filepath)

    def _process_sequence(self, key: tuple, frames_map: dict[int, str]):
        with self._media_slots:
            try:
                self._process_sequence_now(key, frames_map)
            except Exception as e:
                logging.error(_tl("log.pe.analyse_fichier_impossible", name=str(key[1]), e=e))

    def _process_sequence_now(self, key: tuple, frames_map: dict[int, str]):
        _, prefix, sep, pad_len, ext = key
        sorted_nums = sorted(frames_map.keys())
        start_f, end_f = sorted_nums[0], sorted_nums[-1]
        expected_count = (end_f - start_f) + 1
        missing = sorted(set(range(start_f, end_f + 1)) - set(sorted_nums))

        total_bytes = 0
        zero_files = 0
        first_valid = ""
        for num in sorted_nums:
            fp = frames_map[num]
            if os.path.isfile(fp):
                sz = os.path.getsize(fp)
                total_bytes += sz
                if sz == 0:
                    zero_files += 1
                elif not first_valid:
                    first_valid = fp

        seq_label = f"{prefix}{sep}[{start_f:0{pad_len}d}-{end_f:0{pad_len}d}].{ext} ({len(sorted_nums)}/{expected_count}f)"
        size_str = _format_size(total_bytes)
        tech = self.inspect_media_full(first_valid) if first_valid else {"summary": ""}
        qc_status, qc_issues = self.evaluate_qc(total_bytes, tech, missing_frames=missing, zero_files=zero_files)
        thumb_name = self.generate_thumbnail(first_valid, prefix="seq") if first_valid else ""
        is_render = "_LB" in prefix

        entry = {
            "name": seq_label,
            "size": size_str,
            "media": tech.get("summary", ""),
            "tech": tech,
            "qc_status": qc_status,
            "qc_issues": qc_issues,
            "thumb": f"/thumbnails/{thumb_name}" if thumb_name else "",
            "time": time.strftime("%H:%M:%S"),
            "ts": time.time(),
            "is_render": is_render,
            "is_sequence": True,
        }
        self._record_transfer(entry)

        qc_line = "\n✅ **Auto-QC : PASS**" if qc_status == "PASS" else ("\n🚨 **Auto-QC : FAIL** → " + " | ".join(qc_issues) if qc_status == "FAIL" else "")
        media_line = f"\n🎞️ `{tech.get('summary')}`" if tech.get("summary") else ""
        caption = _t("pe.sequence_recue_seq_label_size_str", seq_label=seq_label, size_str=size_str, media_line=media_line, qc_line=qc_line, v=datetime.now().strftime('%H:%M:%S'))

        if is_render:
            self._send_discord_media(caption, thumb_name)
        else:
            self._enqueue_sftp_discord(
                {
                    "kind": "sequence",
                    "name": seq_label,
                    "size_bytes": total_bytes,
                    "size_str": size_str,
                    "qc_status": qc_status,
                    "qc_issues": qc_issues,
                    "thumb_name": thumb_name,
                    "single_caption": caption,
                }
            )

    def _sequence_flusher_loop(self):
        while True:
            try:
                self._sequence_flush_once()
            except Exception as e:
                loop_error("sequences", e)
            time.sleep(0.5)

    def _sequence_flush_once(self):
        settle = float(self.config.get("seq_settle_sec", 3.0))
        ready: list[tuple[tuple, dict[int, str]]] = []
        now = time.time()
        with self._seq_lock:
            for key in list(self._seq_buffer.keys()):
                if now - self._seq_buffer[key]["last_seen"] >= settle:
                    bucket = self._seq_buffer.pop(key)
                    ready.append((key, bucket["frames"]))

        for key, frames in ready:
            if len(frames) == 1:
                only_path = next(iter(frames.values()))
                threading.Thread(target=self._process_single_media, args=(only_path, False), daemon=True).start()
            else:
                threading.Thread(target=self._process_sequence, args=(key, frames), daemon=True).start()

    # ------------------------------------------------------------------
    # 3. AUTO-DAILIES MP4 BURN-IN
    # ------------------------------------------------------------------
    def create_dailies_mp4(self, source_path: str) -> str:
        cfg = self.config.get("auto_dailies", {})
        if not cfg.get("enabled") or not self.ffmpeg_bin or not os.path.isfile(source_path):
            return ""
        ext = os.path.splitext(source_path)[1].lower()
        if ext in (".wav", ".aif", ".aiff"):
            return ""

        out_dir = self._resolve_path(cfg.get("output_dir", "dailies_out"))
        os.makedirs(out_dir, exist_ok=True)
        stem = os.path.splitext(os.path.basename(source_path))[0]
        out_mp4 = os.path.join(out_dir, f"{stem}_dailies.mp4")
        # Unique temporary name: two encodes running at once can no longer write to the same file
        tmp_mp4 = f"{out_mp4}.{os.getpid()}_{threading.get_ident()}_{int(time.time() * 1000)}.tmp.mp4"
        max_w = int(cfg.get("max_width", 1280))
        watermark = cfg.get("watermark", "").strip()
        burn_str = f"{os.path.basename(source_path)}  |  {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        if watermark:
            burn_str += f"  |  {watermark}"

        txt_file = None
        try:
            vf_parts = [f"scale='min({max_w},iw)':-2"]
            if self._has_drawtext():
                with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
                    tf.write(burn_str)
                    txt_file = tf.name
                safe_txt = txt_file.replace("\\", "/").replace(":", "\\:")
                vf_parts.append(
                    f"drawtext=textfile='{safe_txt}':fontcolor=white@0.85:fontsize=18:"
                    f"box=1:boxcolor=black@0.45:boxborderw=6:x=18:y=h-th-18"
                )

            cmd = [
                self.ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-i", source_path,
                "-vf", ",".join(vf_parts),
                "-c:v", "libx264", "-preset", "fast", "-crf", "22", "-bf", "0", "-pix_fmt", "yuv420p",  # plays everywhere (no B-frames)
                "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart",
                tmp_mp4,
            ]
            res = subprocess.run(cmd, timeout=180, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            if res.returncode != 0 or not os.path.isfile(tmp_mp4):
                err_txt = (res.stderr or b"").decode("utf-8", errors="ignore").strip()
                raise RuntimeError(err_txt or f"ffmpeg exit {res.returncode}")

            os.replace(tmp_mp4, out_mp4)
            self.discord_queue.put(_t("pe.dailies_mp4_genere_v", v=os.path.basename(out_mp4)))
            return out_mp4
        except Exception as e:
            logging.error(_tl("log.pe.auto_dailies_error_on_source_path", source_path=source_path, e=e))
            return ""
        finally:
            if txt_file and os.path.exists(txt_file):
                os.remove(txt_file)
            if os.path.exists(tmp_mp4):
                try:
                    os.remove(tmp_mp4)
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # 4. COMFYUI HOT FOLDERS + LM STUDIO EJECT + IDLE NIGHT QUEUE
    # ------------------------------------------------------------------
    @property
    def lmstudio_url(self) -> str:
        return self.lms.url

    def lmstudio_headers_fn(self) -> dict:
        return self.lms.headers()

    def _eject_lmstudio_vram(self):
        if self.lms.is_remote():
            return  # LM Studio on another machine: it uses no VRAM here
        try:
            headers = self.lmstudio_headers_fn()
            r = requests.get(f"{self.lmstudio_url}/api/v1/models", headers=headers, timeout=1.5)
            if r.status_code != 200:
                return
            for m in r.json().get("models", []):
                for inst in m.get("loaded_instances") or []:
                    iid = inst.get("id") or m.get("key")
                    if iid:
                        requests.post(
                            f"{self.lmstudio_url}/api/v1/models/unload",
                            headers=headers,
                            json={"instance_id": iid},
                            timeout=5,
                        )
                        logging.info(_tl("log.pe.hotfolder_lm_studio_iid_ejecte_pour", iid=iid))
        except Exception as e:
            logging.debug(_tl("log.pe.lm_studio_auto_eject_skipped_e", e=e))

    def _next_versioned_path(self, out_dir: str, stem: str, tag: str, ext: str) -> str:
        v = 1
        while True:
            cand = os.path.join(out_dir, f"{stem}_{tag}_v{v:03d}{ext}")
            if not os.path.exists(cand):
                return cand
            v += 1

    def _inject_workflow(self, workflow: dict, comfy_image_ref: str, out_prefix: str, target_node_id: str = "") -> dict:
        wf = copy.deepcopy(workflow)
        injected_image = False

        if target_node_id and target_node_id in wf:
            wf[target_node_id].setdefault("inputs", {})["image"] = comfy_image_ref
            injected_image = True

        for nid, node in wf.items():
            ctype = node.get("class_type", "")
            inputs = node.setdefault("inputs", {})
            if not injected_image and ctype in ("LoadImage", "LoadImageMask"):
                inputs["image"] = comfy_image_ref
                injected_image = True
            if "Sampler" in ctype and "seed" in inputs:
                inputs["seed"] = random.randint(1, 2**31 - 1)
            if ctype == "SaveImage" and "filename_prefix" in inputs:
                inputs["filename_prefix"] = out_prefix
        return wf

    def _dispatch_hotfolder_job(self, rule: dict, filepath: str):
        name = rule.get("name", "hotfolder")
        in_dir = self._resolve_path(rule["in_dir"])
        out_dir = self._resolve_path(rule["out_dir"])
        wf_path = self._resolve_path(rule["workflow_json"])
        stem = os.path.splitext(os.path.basename(filepath))[0]

        try:
            if not os.path.isfile(wf_path):
                raise FileNotFoundError(_t("pe.workflow_introuvable_wf_path", wf_path=wf_path))

            if rule.get("auto_eject_lmstudio", True):
                self._eject_lmstudio_vram()

            with open(wf_path, "r", encoding="utf-8") as f:
                base_wf = json.load(f)

            with open(filepath, "rb") as imgf:
                raw_img = imgf.read()
            # Unique name based on content, so the input of a ComfyUI job still queued is never overwritten
            up_stem, up_ext = os.path.splitext(os.path.basename(filepath))
            up_name = f"{up_stem}_{hashlib.sha1(raw_img).hexdigest()[:10]}{up_ext}"
            up_res = requests.post(
                f"{self.comfyui_url}/upload/image",
                files={"image": (up_name, raw_img)},
                data={"overwrite": "true"},
                timeout=20,
            )
            if up_res.status_code != 200:
                raise RuntimeError(f"Upload ComfyUI HTTP {up_res.status_code}")

            up_data = up_res.json()
            comfy_ref = f"{up_data['subfolder']}/{up_data['name']}" if up_data.get("subfolder") else up_data["name"]

            wf_payload = self._inject_workflow(base_wf, comfy_ref, f"{stem}_{name}", rule.get("image_node_id", ""))
            p_res = requests.post(f"{self.comfyui_url}/prompt", json={"prompt": wf_payload}, timeout=10)
            if p_res.status_code != 200:
                raise RuntimeError(f"Queue ComfyUI HTTP {p_res.status_code}: {p_res.text}")

            prompt_id = p_res.json().get("prompt_id")
            if prompt_id:
                with self._hf_lock:
                    self._own_prompt_ids.append(str(prompt_id))
            deadline = time.time() + float(rule.get("timeout_sec", 600))
            saved_outputs = []

            while time.time() < deadline:
                time.sleep(1.5)
                h_res = requests.get(f"{self.comfyui_url}/history/{prompt_id}", timeout=4)
                if h_res.status_code != 200:
                    continue
                hist = h_res.json().get(prompt_id)
                if not hist:
                    continue

                if hist.get("status", {}).get("status_str") == "error":
                    raise RuntimeError(_t("pe.erreur_execution_workflow_comfyui"))

                outputs = hist.get("outputs", {})
                for node_out in outputs.values():
                    for img in node_out.get("images") or []:
                        if img.get("type", "output") != "output":
                            continue
                        v_res = requests.get(
                            f"{self.comfyui_url}/view",
                            params={
                                "filename": img["filename"],
                                "subfolder": img.get("subfolder", ""),
                                "type": "output",
                            },
                            timeout=15,
                        )
                        if v_res.status_code == 200:
                            ext = os.path.splitext(img["filename"])[1] or ".png"
                            dest = self._next_versioned_path(out_dir, stem, name, ext)
                            with open(dest, "wb") as outf:
                                outf.write(v_res.content)
                            saved_outputs.append(dest)
                break

            if not saved_outputs:
                raise TimeoutError(_t("pe.timeout_ou_aucune_image_generee_par"))

            shutil.move(filepath, os.path.join(in_dir, "_done", os.path.basename(filepath)))

            first_out = saved_outputs[0]
            thumb_name = self.generate_thumbnail(first_out, prefix=f"hf_{name}")
            self._record_transfer(
                {
                    "name": f"[{name}] {os.path.basename(first_out)}",
                    "size": _format_size(os.path.getsize(first_out)),
                    "media": _t("pe.comfyui_hotfolder_v_fichier_s", v=len(saved_outputs)),
                    "qc_status": "PASS",
                    "qc_issues": [],
                    "thumb": f"/thumbnails/{thumb_name}" if thumb_name else "",
                    "time": time.strftime("%H:%M:%S"),
                    "ts": time.time(),
                    "is_render": True,
                    "is_sequence": False,
                }
            )
            self._send_discord_media(
                _t("pe.hotfolder_name_termine_v_v2", name=name, v=os.path.basename(first_out), v2=datetime.now().strftime('%H:%M:%S')),
                thumb_name,
            )

        except Exception as e:
            logging.error(_tl("log.pe.hotfolder_name_failed_for_filepath_e", name=name, filepath=filepath, e=e))
            try:
                if os.path.exists(filepath):
                    shutil.move(filepath, os.path.join(in_dir, "_error", os.path.basename(filepath)))
            except Exception:
                pass
            self.discord_queue.put(_t("pe.hotfolder_name_echoue_sur_v_e", name=name, v=os.path.basename(filepath), e=e))
        finally:
            with self._hf_lock:
                self._hf_in_progress.discard(filepath)

    def _hotfolder_loop(self):
        while True:
            try:
                self._hotfolder_scan_once()
            except Exception as e:
                loop_error("hotfolders", e)
            time.sleep(1.5)

    def _hotfolder_scan_once(self):
        statuses = []
        for rule in self.config.get("hotfolders", []):
            if not rule.get("enabled"):
                continue
            in_dir = self._resolve_path(rule.get("in_dir", ""))
            if not in_dir or not os.path.isdir(in_dir):
                continue

            pending_count = 0
            for fname in sorted(os.listdir(in_dir)):
                fpath = os.path.join(in_dir, fname)
                if not os.path.isfile(fpath) or fname.startswith("."):
                    continue
                ext = os.path.splitext(fname)[1].lower()
                if ext not in IMAGE_EXTS:
                    continue

                pending_count += 1
                with self._hf_lock:
                    if fpath in self._hf_in_progress or any(q[1] == fpath for q in self._idle_queue):
                        continue

                try:
                    sz = os.path.getsize(fpath)
                except OSError:
                    continue  # file removed in the meantime
                prev = self._hf_seen_sizes.get(fpath)
                now = time.time()
                if prev is None or prev[0] != sz:
                    self._hf_seen_sizes[fpath] = (sz, now)
                    continue
                if now - prev[1] < 1.5 or sz == 0:
                    continue

                self._hf_seen_sizes.pop(fpath, None)
                with self._hf_lock:
                    self._hf_in_progress.add(fpath)
                    if rule.get("wait_for_idle"):
                        self._idle_queue.append((rule, fpath))
                        continue

                threading.Thread(target=self._dispatch_hotfolder_job, args=(rule, fpath), daemon=True).start()

            statuses.append(
                {
                    "name": rule.get("name"),
                    "pending": pending_count,
                    "wait_for_idle": bool(rule.get("wait_for_idle")),
                }
            )

        with self._hf_lock:
            idle_len = len(self._idle_queue)
        with self.state_lock:
            self.pipeline_state["hotfolders"] = statuses
            self.pipeline_state["idle_queue_count"] = idle_len

    def update_idle_state(self, is_idle: bool, backburner_active: bool, blender_active: bool = False,
                          resolve_active: bool = False):
        """backburner_active / blender_active: may interrupt ComfyUI (idle_queue settings).
        resolve_active: only holds the night queue; Resolve usually runs on another GPU and does not disturb ComfyUI."""
        now = time.time()
        iq_cfg = self.config.get("idle_queue", {})

        if backburner_active and not self._was_backburner_active:
            if iq_cfg.get("interrupt_comfy_on_backburner", True):
                try:
                    requests.post(f"{self.comfyui_url}/interrupt", json={}, timeout=2)
                    self.discord_queue.put(_t("pe.backburner_actif_interruption_comfyui_pour_liberer"))
                except Exception:
                    pass
        self._was_backburner_active = backburner_active

        if blender_active and not self._was_blender_active:
            if iq_cfg.get("interrupt_comfy_on_blender", True):
                try:
                    requests.post(f"{self.comfyui_url}/interrupt", json={}, timeout=2)
                    self.discord_queue.put(_t("pe.rendu_blender_actif_interruption_comfyui_pour"))
                except Exception:
                    pass
        self._was_blender_active = blender_active

        if is_idle and not (backburner_active or blender_active or resolve_active):
            if self._idle_since is None:
                self._idle_since = now
            idle_elapsed = now - self._idle_since
            delay = float(iq_cfg.get("idle_delay_sec", 20))

            if self._force_idle_run or idle_elapsed >= delay:
                job = None
                with self._hf_lock:
                    if self._idle_queue:
                        job = self._idle_queue.pop(0)
                    self._force_idle_run = False
                if job:
                    rule, fpath = job
                    threading.Thread(target=self._dispatch_hotfolder_job, args=(rule, fpath), daemon=True).start()
        else:
            self._idle_since = None

    def is_own_prompt(self, prompt_id: str) -> bool:
        """True if this ComfyUI job was started by a HotFolder (filing + Discord already handled here)."""
        with self._hf_lock:
            return str(prompt_id) in self._own_prompt_ids

    def trigger_idle_queue_now(self) -> int:
        with self._hf_lock:
            count = len(self._idle_queue)
            if count > 0:
                self._force_idle_run = True
        return count

    def start(self):
        threading.Thread(target=self._sequence_flusher_loop, daemon=True).start()
        threading.Thread(target=self._sftp_discord_flusher_loop, daemon=True).start()
        threading.Thread(target=self._hotfolder_loop, daemon=True).start()
        logging.info(_tl("log.pe.pipelineengine_demarre_sequences_batch_discord_auto"))
