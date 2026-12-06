"""Headroom: interface and log texts in several languages.

Each language = one file lang/<code>.json: {"_name": "English", "key": "text", ...}.
Adding a language = copy lang/en.json to lang/xx.json and translate the texts (no code to touch).
Texts may contain variables between braces: "Project '{name}' saved".

- t(key, **variables)  : text for the screen, in the page's language (cookie headroom_lang, else HEADROOM_LANG from .env)
- tl(key, **variables) : text for the log, always in the server's language (HEADROOM_LANG)
Key missing from a language: English text, else French, else the key itself (never an error).
"""
import json
import logging
import os
import threading

LANG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lang")
COOKIE = "headroom_lang"
_FALLBACKS = ("en", "fr")
_lock = threading.Lock()
_cache: dict[str, tuple[tuple, dict]] = {}
# Extra text folders (an extension can add its own: <folder>/<code>.json)
_extra_dirs: list[str] = []


def add_texts_dir(path: str):
    with _lock:
        if path and path not in _extra_dirs:
            _extra_dirs.append(path)
            _cache.clear()


def _read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as e:
        logging.warning(f"{path} illisible : {e}")
        return {}


def _load(code: str) -> dict:
    paths = [os.path.join(LANG_DIR, f"{code}.json")] + [os.path.join(d, f"{code}.json") for d in list(_extra_dirs)]
    stamps = []
    for p in paths:
        try:
            stamps.append(os.path.getmtime(p))
        except OSError:
            stamps.append(None)
    if stamps[0] is None:
        return {}
    key = tuple(stamps)
    with _lock:
        hit = _cache.get(code)
        if hit and hit[0] == key:
            return hit[1]
    data: dict = {}
    for p, st in zip(paths, stamps):
        if st is not None:
            data.update(_read_json(p))
    with _lock:
        _cache[code] = (key, data)
    return data


def available() -> list[dict]:
    """Languages available in lang/: [{"code": "en", "name": "English"}, ...]."""
    out = []
    try:
        for fn in sorted(os.listdir(LANG_DIR)):
            if fn.endswith(".json") and not fn.startswith("."):
                code = fn[:-5]
                out.append({"code": code, "name": str(_load(code).get("_name") or code)})
    except OSError:
        pass
    return out


def _valid(code: str) -> str:
    code = str(code or "").strip().lower()[:12]
    codes = [x["code"] for x in available()]
    if code in codes:
        return code
    for fb in _FALLBACKS:
        if fb in codes:
            return fb
    return codes[0] if codes else "en"


def server_lang() -> str:
    """Server language (log, messages outside a page): HEADROOM_LANG from .env."""
    return _valid(os.getenv("HEADROOM_LANG", "en"))


def current_lang() -> str:
    """Language of the page making the request (cookie), else the server's."""
    try:
        from flask import has_request_context, request
        if has_request_context():
            asked = request.args.get("lang") or request.cookies.get(COOKIE)
            if asked:
                return _valid(asked)
    except Exception:
        pass
    return server_lang()


def table(code: str) -> dict:
    """All texts of a language, completed with English then French for missing keys."""
    merged: dict = {}
    for c in reversed((code,) + _FALLBACKS):
        merged.update({k: v for k, v in _load(c).items() if not k.startswith("_")})
    return merged


def _text(code: str, key: str, variables: dict) -> str:
    raw = None
    for c in (code,) + _FALLBACKS:
        val = _load(c).get(key)
        if isinstance(val, str):
            raw = val
            break
    if raw is None:
        return key
    if not variables:
        return raw
    try:
        return raw.format(**variables)
    except (KeyError, IndexError, ValueError):
        return raw


def t(key: str, **variables) -> str:
    return _text(current_lang(), key, variables)


def tl(key: str, **variables) -> str:
    return _text(server_lang(), key, variables)
