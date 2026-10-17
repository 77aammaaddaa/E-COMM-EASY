#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=====================================================================
TVS v10.1.1 — Multi-Country Catalog Platform (PATCHED)
=====================================================================
PATCHES vs v10.1:
  [FIX-A] StateDB auto-migration: adds missing columns before indexes
  [FIX-B] TVSApp init order: build UI first, then activate country
  [FIX-C] Defensive hasattr in _refresh_key_status
BUGS FIXED in v10.1:
  [FIX-1] state table restored → real original_qty (not fake 50)
  [FIX-2] fast stock endpoint /products/sku/{sku}/quantity
  [FIX-3] lock-free sleep in Rate Limiter
  [FIX-4] restore safety: skip merchant-manually-zeroed products
  [FIX-5] country_slot in history + sku_aliases table
  [FIX-6] penalize takes max() — never shortens existing penalty
  [FIX-7] page completeness check for Taager pull
  [FIX-8] EO_FIELDS adds cost_price
  [FIX-9] deferred/batch commit every 25 items
  [FIX-10] per-country Session isolation
  [FIX-11] CACHE_DIR used for last pull snapshot
  [FIX-12] silent SQLite errors now logged
  [FIX-13] PRAGMA inside lock
  [FIX-14] restore flags from state (track/disable/hidden)
  [FIX-15] payload audit trail in history table
  [FIX-16] page-cap raised to 500 + graceful stop
=====================================================================
"""

# ═══════════════════════════════════════════════════════════════════
# [01] BOOTSTRAP
# ═══════════════════════════════════════════════════════════════════
import os, sys, io, re, json, time, shutil, threading, subprocess, importlib, csv
import math, random, hashlib, zipfile, unicodedata, sqlite3, logging, queue
from logging.handlers import RotatingFileHandler, QueueHandler, QueueListener
from pathlib import Path
from datetime import datetime, timezone
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote
from enum import Enum
from functools import lru_cache
from dataclasses import dataclass, field


def ensure_packages(packages):
    missing = []
    for imp_name, pip_name in packages:
        try: importlib.import_module(imp_name)
        except ImportError: missing.append(pip_name)
    if not missing: return
    print(f"\n⚠️ Missing packages: {', '.join(missing)}\n📦 Installing...")
    for pkg in missing:
        ok = False
        for cmd in ([sys.executable, "-m", "pip", "install", pkg, "--quiet"],
                    [sys.executable, "-m", "pip", "install", "--user", pkg, "--quiet"]):
            try: subprocess.check_call(cmd); ok = True; break
            except Exception: pass
        if not ok:
            print(f"❌ Failed: {pkg}"); sys.exit(1)


ensure_packages([
    ("requests", "requests"), ("urllib3", "urllib3"),
    ("customtkinter", "customtkinter"), ("rapidfuzz", "rapidfuzz"),
])

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from rapidfuzz import fuzz, process

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try: sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    except Exception: pass


# ═══════════════════════════════════════════════════════════════════
# [02] PATHS & LOGGING
# ═══════════════════════════════════════════════════════════════════
BASE_DIR    = Path(__file__).parent.resolve()
DATA_DIR    = BASE_DIR / "data"
CACHE_DIR   = DATA_DIR / "cache"
REPORTS_DIR = BASE_DIR / "reports"
BACKUPS_DIR = BASE_DIR / "backups"
LOGS_DIR    = BASE_DIR / "logs"
CONFIG_FILE = BASE_DIR / "tvs_config.json"
ENV_FILE    = BASE_DIR / ".env"
DB_PATH     = DATA_DIR / "state.db"

for d in (DATA_DIR, CACHE_DIR, REPORTS_DIR, BACKUPS_DIR, LOGS_DIR):
    d.mkdir(parents=True, exist_ok=True)

_log_file = LOGS_DIR / f"tvs_{datetime.now(timezone.utc).strftime('%Y%m%d')}.log"
_log_handler = RotatingFileHandler(_log_file, maxBytes=10 * 1024 * 1024, backupCount=10, encoding="utf-8")
_log_handler.setFormatter(logging.Formatter(
    "[%(asctime)s] [%(levelname)-7s] [%(threadName)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
log_queue = queue.Queue(-1)
queue_handler = QueueHandler(log_queue)
logger = logging.getLogger("TVS")
logger.setLevel(logging.INFO)
logger.addHandler(queue_handler)
listener = QueueListener(log_queue, _log_handler, respect_handler_level=True)
listener.start()


def write_to_log_file(level, msg):
    try: logger.log(getattr(logging, level.upper(), logging.INFO), msg)
    except Exception: pass


def shutdown_logging():
    try: listener.stop()
    except Exception: pass


# ═══════════════════════════════════════════════════════════════════
# [03] COUNTRY REGISTRY
# ═══════════════════════════════════════════════════════════════════
ISO_NAMES = {
    "EGY": "مصر", "KSA": "السعودية", "SAU": "السعودية", "UAE": "الإمارات",
    "ARE": "الإمارات", "KWT": "الكويت", "IRQ": "العراق", "QAT": "قطر",
    "OMN": "عمان", "BHR": "البحرين", "JOR": "الأردن", "MAR": "المغرب",
}


class CountryRegistry:
    def __init__(self):
        self.countries = {}
        self.available = []
        self.active = None
        self._raw_env = {}

    def load(self, env_file: Path):
        env = {}
        if env_file.exists():
            try:
                text = env_file.read_text(encoding="utf-8-sig")
                for line in text.splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line: continue
                    if "#" in line:
                        parts = line.split("#", 1)
                        if "=" in parts[0]: line = parts[0].strip()
                    k, v = line.split("=", 1)
                    k = k.strip().upper()
                    v = v.strip().strip('"').strip("'").strip()
                    if k: env[k] = v
            except Exception as e:
                write_to_log_file("WARNING", f".env parse error: {e}")

        for k, v in env.items():
            if v: os.environ[k] = v
        self._raw_env = env

        slots = set()
        for k in env:
            m = re.match(r"^([A-Z]{2,4})_ACTIVE$", k)
            if m: slots.add(m.group(1))
        for k in env:
            m = re.match(r"^([A-Z]{2,4})_(TAAGER|EASYORDERS)_", k)
            if m: slots.add(m.group(1))

        for slot in sorted(slots):
            eo = env.get(f"{slot}_EASYORDERS_API_KEY", "").strip()
            tg = env.get(f"{slot}_TAAGER_API_KEY", "").strip()
            iso = env.get(f"{slot}_COUNTRY_CODE", slot).strip().upper()
            active_raw = env.get(f"{slot}_ACTIVE", "").lower()
            if f"{slot}_ACTIVE" not in env:
                active = bool(eo and tg)
            else:
                active = active_raw in ("1", "true", "yes", "on")
            self.countries[slot] = {
                "slot": slot, "iso": iso,
                "label": f"{ISO_NAMES.get(slot, slot)} ({slot})",
                "eo_key": eo, "tg_key": tg,
                "active": active and bool(eo) and bool(tg),
                "has_keys": bool(eo and tg),
            }

        self.available = [s for s, c in self.countries.items() if c["active"]]
        if not self.available:
            has_keys_slots = [s for s, c in self.countries.items() if c["has_keys"]]
            if has_keys_slots:
                for s in has_keys_slots: self.countries[s]["active"] = True
                self.available = has_keys_slots

        if not self.available:
            leg_tg = env.get("TAAGER_API_KEY", "")
            leg_eo = env.get("EASYORDERS_API_KEY", "")
            if leg_tg and leg_eo:
                self.countries["LEGACY"] = {
                    "slot": "LEGACY", "iso": "EGY", "label": "مصر (Legacy)",
                    "eo_key": leg_eo, "tg_key": leg_tg,
                    "active": True, "has_keys": True,
                }
                self.available = ["LEGACY"]

        default = env.get("DEFAULT_COUNTRY", "").upper()
        if default in self.available:
            self.active = default
        elif self.available:
            self.active = self.available[0]
        return self

    def set_active(self, slot):
        if slot not in self.countries:
            raise ValueError(f"Unknown country slot: {slot}")
        self.active = slot
        return self.countries[slot]

    def get_active(self):
        return self.countries.get(self.active) if self.active else None

    def globals(self) -> dict:
        g = lambda k, d: os.getenv(k, d)
        def _int(k, d):
            try: return int(g(k, str(d)) or d)
            except Exception: return d
        def _float(k, d):
            try: return float(g(k, str(d)) or d)
            except Exception: return d
        return {
            "rate_limit_per_minute": _int("RATE_LIMIT_PER_MINUTE", 30),
            "min_confidence": _float("MIN_CONFIDENCE", 0.85),
            "archive_age_days": _int("ARCHIVE_AGE_DAYS", 365),
            "log_level": g("LOG_LEVEL", "INFO"),
            "default_country": g("DEFAULT_COUNTRY", ""),
            "max_workers": _int("MAX_WORKERS", 6),
        }


# ═══════════════════════════════════════════════════════════════════
# [04] CONFIG
# ═══════════════════════════════════════════════════════════════════
DEFAULT_CONFIG = {
    "use_sku_exact": True, "use_sku_signature": True,
    "use_name_exact": True, "use_name_fuzzy": True,
    "name_fuzzy_min": 0.85, "min_confidence": 0.82,
    "archive_age_days": 365, "default_restore_qty": 50,
    "learned_fields": [], "max_rpm": 40, "circuit_breaker_threshold": 5,
    "active_country": "", "comparison_mode": "combined",
    "action_field": "stock",
    "restore_policy": {
        "only_if_tvs_zeroed": True,
        "fallback_qty": 25,
    },
    "pricing": {
        "margin_type": "fixed", "margin_value": 80,
        "round_to_9": True, "round_step": 10,
        "min_margin_pct": 15, "min_margin_abs": 20, "currency": "EGP",
    },
    "field_mapping": {},
    "import": {"auto_slug": True, "default_track_stock": True, "default_disable_orders": False},
    "ui": {"theme": "dark", "language": "ar"},
}


def _deep_merge(base, override):
    if not isinstance(override, dict): return base
    for k, v in override.items():
        if k in base and isinstance(base[k], dict) and isinstance(v, dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_FILE.exists():
        try:
            user = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            _deep_merge(cfg, user)
        except Exception as e:
            write_to_log_file("WARNING", f"Config load failed: {e}")
    cfg["name_fuzzy_min"] = max(0.5, min(1.0, float(cfg.get("name_fuzzy_min", 0.85))))
    cfg["min_confidence"] = max(0.5, min(1.0, float(cfg.get("min_confidence", 0.85))))
    cfg["max_rpm"] = max(5, min(120, int(cfg.get("max_rpm", 40))))
    return cfg


_config_lock = threading.Lock()


def save_config(cfg: dict):
    with _config_lock:
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(CONFIG_FILE)


# ═══════════════════════════════════════════════════════════════════
# [05] TEXT UTILS
# ═══════════════════════════════════════════════════════════════════
STOPWORDS = {
    "عرض", "قطعتين", "ثلاث", "قطع", "طقم", "مجموعة", "باكيدج", "باقة", "الأصلي",
    "أصلي", "تريند", "شحن", "مجاني", "كواليتي", "عالي", "خصم", "جديد", "حصري",
    "مجانا", "احترافي", "متطور", "حديث", "من", "في", "على", "مع", "ال", "و", "أو",
    "the", "and", "of", "for", "with", "a", "an",
}
SYNONYMS = {
    "كوتشي": "حذاء", "شوز": "حذاء", "جزمة": "حذاء", "سنيكرز": "حذاء",
    "شنطة": "حقيبة", "حقيبه": "حقيبة", "موبايل": "هاتف", "جوال": "هاتف",
    "محمول": "هاتف", "سويتشرت": "سويتشيرت", "بنطلون": "بنطال",
}
_TASHKEEL = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED]")
_NON_WORD = re.compile(r"[^\w\s\u0600-\u06FF]+")
_MULTI_SPACE = re.compile(r"\s+")
_TG_SKU_RE = re.compile(r"^EG\d{4,}[A-Z0-9]*$", re.IGNORECASE)


def safe(v): return "" if v is None else str(v).strip()
def norm_sku(s): return safe(s).lower().replace(" ", "").replace("-", "")


@lru_cache(maxsize=8192)
def normalize_ar(text: str) -> str:
    if not text: return ""
    text = unicodedata.normalize("NFKC", str(text))
    text = _TASHKEEL.sub("", text)
    text = re.sub(r"[أإآٱ]", "ا", text)
    text = text.replace("ة", "ه").replace("ى", "ي").replace("ـ", "")
    text = _NON_WORD.sub(" ", text)
    return _MULTI_SPACE.sub(" ", text).strip().lower()


@lru_cache(maxsize=8192)
def clean_name(name: str) -> str:
    if not name: return ""
    words = normalize_ar(name).split()
    out = []
    for w in words:
        if len(w) <= 1: continue
        if w.startswith("ال") and len(w) >= 4: w = w[2:]
        w = SYNONYMS.get(w, w)
        if w in STOPWORDS: continue
        out.append(w)
    return " ".join(out)


@lru_cache(maxsize=4096)
def _is_taager_cached(taager_code, thumb, sku):
    if taager_code: return True
    if thumb and "taager.com" in thumb.lower(): return True
    if sku and _TG_SKU_RE.match(sku.upper()): return True
    return False


def is_taager_product(prod: dict) -> bool:
    tc = safe(prod.get("taager_code"))
    thumb = safe(prod.get("thumb")).lower()
    sku = safe(prod.get("sku"))
    if _is_taager_cached(tc, thumb, sku): return True
    imgs = prod.get("images") or []
    if isinstance(imgs, list):
        for img in imgs[:3]:
            s = safe(img).lower() if isinstance(img, str) else \
                safe(img.get("url", "") if isinstance(img, dict) else "").lower()
            if "taager.com" in s: return True
    return False


def parse_date(s):
    if not s: return None
    try:
        s = s.strip().replace("Z", "+00:00")
        s = re.sub(r"(\.\d{6})\d+", r"\1", s)
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def days_since(dt):
    return None if dt is None else (datetime.now(timezone.utc) - dt).days


# ═══════════════════════════════════════════════════════════════════
# [06] SLUG GENERATOR
# ═══════════════════════════════════════════════════════════════════
_AR2LAT = {
    'ا': 'a', 'أ': 'a', 'إ': 'i', 'آ': 'aa', 'ٱ': 'a', 'ب': 'b', 'ت': 't', 'ث': 'th',
    'ج': 'g', 'ح': 'h', 'خ': 'kh', 'د': 'd', 'ذ': 'z', 'ر': 'r', 'ز': 'z', 'س': 's',
    'ش': 'sh', 'ص': 's', 'ض': 'd', 'ط': 't', 'ظ': 'z', 'ع': 'a', 'غ': 'gh', 'ف': 'f',
    'ق': 'q', 'ك': 'k', 'ل': 'l', 'م': 'm', 'ن': 'n', 'ه': 'h', 'و': 'w', 'ي': 'y',
    'ى': 'a', 'ة': 'a', 'ء': '', 'ئ': 'y', 'ؤ': 'w', 'ﻻ': 'la',
}


@lru_cache(maxsize=4096)
def _transliterate(text: str) -> str:
    if not text: return ""
    text = unicodedata.normalize("NFKC", str(text))
    text = _TASHKEEL.sub("", text)
    out = []
    for ch in text:
        if ch in _AR2LAT: out.append(_AR2LAT[ch])
        elif ch.isascii() and (ch.isalnum() or ch in " -_"): out.append(ch.lower())
        elif ch.isspace(): out.append(" ")
        else: out.append(" ")
    return "".join(out)


def generate_slug(name: str) -> str:
    latin = _transliterate(name or "").lower()
    latin = re.sub(r"[^a-z0-9\s-]", "", latin)
    latin = re.sub(r"\s+", "-", latin.strip())
    latin = re.sub(r"-+", "-", latin).strip("-")[:75]
    if not latin:
        h = hashlib.md5(safe(name).encode()).hexdigest()[:6]
        return f"product-{int(time.time())}-{h}"
    return latin


def ensure_unique_slug(slug: str, existing: set) -> str:
    if slug not in existing: return slug
    base = slug
    for i in range(2, 1000):
        cand = f"{base}-{i}"
        if cand not in existing: return cand
    h = hashlib.md5(f"{slug}{time.time()}".encode()).hexdigest()[:4]
    return f"{base}-{h}"


# ═══════════════════════════════════════════════════════════════════
# [07] PRICING ENGINE
# ═══════════════════════════════════════════════════════════════════
def compute_selling_price(cost, margin_type="fixed", margin_value=80, round_to_9=True, round_step=10):
    cost = max(0.0, float(cost or 0))
    if cost <= 0: return 0
    if margin_type == "percent":
        price = cost * (1 + float(margin_value) / 100.0)
    else:
        price = cost + float(margin_value)
    if round_to_9 and round_step > 1:
        price = math.ceil(price / round_step) * round_step - 1
        if price < cost:
            price = math.ceil((cost + 1) / round_step) * round_step - 1
    return max(0, int(round(price)))


def margin_safety_check(cost, current_price, min_margin_pct=15, min_margin_abs=20):
    cost = float(cost or 0); current_price = float(current_price or 0)
    if cost <= 0:
        return {"is_safe": False, "reason": "no_cost", "margin_abs": 0, "margin_pct": 0}
    if current_price <= 0:
        return {"is_safe": False, "reason": "no_price", "margin_abs": 0, "margin_pct": 0}
    abs_m = current_price - cost
    pct_m = (abs_m / current_price * 100) if current_price > 0 else 0
    if abs_m < min_margin_abs:
        return {"is_safe": False, "reason": "below_abs",
                "margin_abs": round(abs_m, 2), "margin_pct": round(pct_m, 2)}
    if pct_m < min_margin_pct:
        return {"is_safe": False, "reason": "below_pct",
                "margin_abs": round(abs_m, 2), "margin_pct": round(pct_m, 2)}
    return {"is_safe": True, "reason": "ok",
            "margin_abs": round(abs_m, 2), "margin_pct": round(pct_m, 2)}


# ═══════════════════════════════════════════════════════════════════
# [08] FIELD MAPPING
# ═══════════════════════════════════════════════════════════════════
DEFAULT_FIELD_MAP = {
    "identifier": {"label": "الكود التعريفي", "taager_source": "variants[].sku",
                   "easyorders_targets": ["sku", "taager_code"],
                   "primary_target": "sku", "editable": True},
    "name": {"label": "اسم المنتج", "taager_source": "name.ar",
             "easyorders_targets": ["name"], "primary_target": "name", "editable": True},
    "primary_image": {"label": "الصورة الرئيسية", "taager_source": "media.primary",
                      "easyorders_targets": ["thumb"], "primary_target": "thumb", "editable": True},
    "all_images": {"label": "كل الصور", "taager_source": "media.all",
                   "easyorders_targets": ["images"], "primary_target": "images", "editable": True},
    "availability": {"label": "التوفر", "taager_source": "variants[].availability",
                     "easyorders_targets": ["quantity", "track_stock", "disable_orders_for_no_stock"],
                     "primary_target": "quantity", "editable": False},
    "cost": {"label": "سعر التكلفة", "taager_source": "variants[].price",
             "easyorders_targets": ["cost_price"], "primary_target": "cost_price", "editable": True},
    "selling_price": {"label": "سعر البيع", "taager_source": "__computed__",
                      "easyorders_targets": ["price", "sale_price"],
                      "primary_target": "price", "editable": True},
    "variants": {"label": "المتغيرات", "taager_source": "variants[].attributeValues",
                 "easyorders_targets": ["variants"], "primary_target": "variants", "editable": True},
}


class FieldMapper:
    def __init__(self, user_map=None):
        self.map = json.loads(json.dumps(DEFAULT_FIELD_MAP))
        if user_map:
            for k, override in user_map.items():
                if k in self.map and isinstance(override, dict):
                    self.map[k].update(override)

    def get(self, key): return self.map.get(key)
    def all(self): return self.map
    def target_of(self, key):
        e = self.map.get(key); return e["primary_target"] if e else None

    def set_primary_target(self, key, new_target):
        e = self.map.get(key)
        if not e or not e.get("editable"): return False
        if new_target not in e["easyorders_targets"]: return False
        e["primary_target"] = new_target; return True

    def diff_from_default(self):
        out = {}
        for k, v in self.map.items():
            d = DEFAULT_FIELD_MAP.get(k)
            if d and v.get("primary_target") != d.get("primary_target"):
                out[k] = {"primary_target": v["primary_target"]}
        return out

    @staticmethod
    def extract(tg_product: dict, source_path: str):
        if not tg_product or not source_path: return None
        if source_path.startswith("variants[]."):
            field = source_path.split(".", 1)[1]
            variants = tg_product.get("variants") or []
            return [v.get(field) for v in variants if isinstance(v, dict)]
        cur = tg_product
        for part in source_path.split("."):
            if isinstance(cur, dict): cur = cur.get(part)
            else: return None
        return cur


# ═══════════════════════════════════════════════════════════════════
# [09] RATE LIMITER
# ═══════════════════════════════════════════════════════════════════
class ServerProtectionLimiter:
    def __init__(self, max_per_minute=30, jitter_ms=(40, 200)):
        self.interval = 60.0 / float(max(1, max_per_minute))
        self.jitter = jitter_ms
        self.lock = threading.Lock()
        self.next_allowed = 0.0

    def acquire(self):
        wait = 0.0
        with self.lock:
            now = time.monotonic()
            if now < self.next_allowed:
                wait = self.next_allowed - now
                self.next_allowed = now + wait + self.interval
            else:
                self.next_allowed = now + self.interval
        if wait > 0:
            j = random.uniform(self.jitter[0] / 1000.0, self.jitter[1] / 1000.0)
            time.sleep(wait + j)

    def penalize(self, wait_seconds):
        with self.lock:
            candidate = time.monotonic() + max(0.0, float(wait_seconds)) + self.interval
            if candidate > self.next_allowed:
                self.next_allowed = candidate


# ═══════════════════════════════════════════════════════════════════
# [10] HTTP HELPERS
# ═══════════════════════════════════════════════════════════════════
EO_BASE = "https://api.easy-orders.net/api/v1/external-apps"
TG_BASE = "https://public.api.taager.com/v0"

EO_FIELDS = ",".join([
    "id", "name", "sku", "taager_code", "quantity", "track_stock",
    "disable_orders_for_no_stock", "hidden", "price", "sale_price",
    "cost_price", "slug", "description", "thumb", "images", "created_at",
])

TG_AVAILABLE = {"available", "available_with_low_qty", "in_stock", "true", "1", "yes"}


def make_session():
    s = requests.Session()
    s.mount("https://", HTTPAdapter(
        pool_connections=30, pool_maxsize=30,
        max_retries=Retry(total=2, backoff_factor=1.2,
                          status_forcelist=[500, 502, 503, 504],
                          allowed_methods=["GET", "POST", "PATCH"],
                          respect_retry_after_header=True)))
    return s


@dataclass
class APIContext:
    eo_key: str
    tg_key: str
    country_iso: str
    rpm: int = 30
    eo_headers: dict = field(default_factory=dict)
    tg_headers: dict = field(default_factory=dict)
    eo_limiter: ServerProtectionLimiter = None
    tg_limiter: ServerProtectionLimiter = None
    session: requests.Session = None

    def __post_init__(self):
        self.eo_headers = {
            "Api-Key": self.eo_key, "Accept": "application/json",
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip, deflate", "User-Agent": "TVS/10.1.1",
        }
        self.tg_headers = {
            "x-api-key": self.tg_key, "accept": "application/json",
            "Accept-Encoding": "gzip, deflate", "User-Agent": "TVS/10.1.1",
        }
        self.eo_limiter = ServerProtectionLimiter(self.rpm)
        self.tg_limiter = ServerProtectionLimiter(self.rpm)
        self.session = make_session()


def _safe_body(r, max_len=400):
    try: return (r.text or "")[:max_len]
    except Exception: return ""


def _retry_after(r, default=10):
    try:
        v = r.headers.get("Retry-After")
        return max(1, int(float(v))) if v is not None else default
    except Exception:
        return default


# ═══════════════════════════════════════════════════════════════════
# [11] ERROR PARSER
# ═══════════════════════════════════════════════════════════════════
class APIErrorParser:
    VALIDATION_RE = re.compile(
        r"Key:\s*'[\w]+\.(\w+)'\s*Error:Field validation for\s*'(\w+)'", re.IGNORECASE)
    ARABIC_PATTERNS = {
        "يجب وضع صورة": ["thumb", "images"], "الصورة مطلوبة": ["thumb"],
        "يجب وضع اسم": ["name"], "الاسم مطلوب": ["name"],
        "يجب وضع سعر": ["price"], "السعر مطلوب": ["price"],
        "الرابط الدائم": ["slug"], "slug مطلوب": ["slug"],
        "الكمية": ["quantity"], "الوصف": ["description"],
    }

    @classmethod
    def parse_missing(cls, body):
        if not body: return []
        go = list(set(m[0] for m in cls.VALIDATION_RE.findall(body)))
        ar = []
        for msg, fields in cls.ARABIC_PATTERNS.items():
            if msg in body: ar.extend(fields)
        return list(set(go + ar))

    @classmethod
    def classify(cls, status, body):
        if status == 200: return "OK"
        if status == 401: return "AUTH_INVALID_KEY"
        if status == 403: return "AUTH_NO_PERMISSION"
        if status == 404: return "NOT_FOUND"
        if status == 429: return "RATE_LIMIT"
        if status == -1: return "NETWORK_ERROR"
        if status == 400:
            miss = cls.parse_missing(body or "")
            return f"VALIDATION_MISSING:{','.join(sorted(miss))}" if miss else "VALIDATION_UNKNOWN"
        if 500 <= status < 600: return "SERVER_ERROR"
        return f"HTTP_{status}"

    @classmethod
    def humanize(cls, category):
        M = {
            "OK": "✅ نجح", "AUTH_INVALID_KEY": "🔑 مفتاح خاطئ",
            "AUTH_NO_PERMISSION": "🚫 صلاحيات ناقصة", "NOT_FOUND": "❓ غير موجود",
            "RATE_LIMIT": "⏱️ تجاوز الحد", "NETWORK_ERROR": "🌐 خطأ شبكة",
            "SERVER_ERROR": "💥 خطأ سيرفر", "VALIDATION_UNKNOWN": "⚠️ Validation",
            "MISSING_THUMB": "🖼️ لا توجد صورة", "SKIPPED_PREFLIGHT": "⏭️ تخطي",
            "CIRCUIT_BREAK": "🛑 قاطع الدائرة", "NOT_TVS_ZEROED": "🛡️ لم يُصفَّر بواسطتنا",
        }
        if category.startswith("VALIDATION_MISSING:"):
            return f"📋 حقول مفقودة: {category.split(':', 1)[1]}"
        return M.get(category, category)


# ═══════════════════════════════════════════════════════════════════
# [12] STATE DB — v10.1.1 with AUTO-MIGRATION (FIX-A)
# ═══════════════════════════════════════════════════════════════════
class StateDB:
    # Canonical schema for each table — used for migration
    SCHEMA = {
        "history": {
            "hid": "INTEGER PRIMARY KEY AUTOINCREMENT",
            "product_id": "TEXT",
            "action": "TEXT",
            "old_qty": "INTEGER",
            "new_qty": "INTEGER",
            "result": "TEXT",
            "ts": "TEXT",
            "country": "TEXT",
            "payload": "TEXT",
        },
        "state": {
            "product_id": "TEXT NOT NULL",
            "country": "TEXT NOT NULL",
            "sku": "TEXT",
            "action": "TEXT",
            "original_qty": "INTEGER",
            "original_track": "INTEGER",
            "original_disable": "INTEGER",
            "original_hidden": "INTEGER",
            "current_qty": "INTEGER",
            "updated_at": "TEXT",
        },
        "sku_aliases": {
            "eo_sku": "TEXT NOT NULL",
            "tg_sku": "TEXT NOT NULL",
            "country": "TEXT NOT NULL",
            "created_at": "TEXT",
        },
    }

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False,
                                    timeout=30.0, isolation_level=None)
        with self.lock:
            # PRAGMAs inside lock
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=30000")
            self.conn.execute("PRAGMA synchronous=NORMAL")

            # ── Step 1: Create tables if not exist (won't touch existing)
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS history (
                    hid INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_id TEXT, action TEXT,
                    old_qty INTEGER, new_qty INTEGER,
                    result TEXT, ts TEXT,
                    country TEXT, payload TEXT
                );
                CREATE TABLE IF NOT EXISTS state (
                    product_id TEXT NOT NULL,
                    country TEXT NOT NULL,
                    sku TEXT,
                    action TEXT,
                    original_qty INTEGER,
                    original_track INTEGER,
                    original_disable INTEGER,
                    original_hidden INTEGER,
                    current_qty INTEGER,
                    updated_at TEXT,
                    PRIMARY KEY (product_id, country)
                );
                CREATE TABLE IF NOT EXISTS sku_aliases (
                    eo_sku TEXT NOT NULL,
                    tg_sku TEXT NOT NULL,
                    country TEXT NOT NULL,
                    created_at TEXT,
                    PRIMARY KEY (eo_sku, country)
                );
            """)

            # ── Step 2: FIX-A — Migrate missing columns on existing tables
            self._migrate_schema()

            # ── Step 3: Now safe to create indexes (columns are guaranteed)
            self.conn.executescript("""
                CREATE INDEX IF NOT EXISTS idx_hist_pid ON history(product_id);
                CREATE INDEX IF NOT EXISTS idx_hist_ts ON history(ts);
                CREATE INDEX IF NOT EXISTS idx_hist_country ON history(country);
                CREATE INDEX IF NOT EXISTS idx_hist_pid_action ON history(product_id, action);
                CREATE INDEX IF NOT EXISTS idx_state_sku ON state(sku);
                CREATE INDEX IF NOT EXISTS idx_state_country ON state(country);
                CREATE INDEX IF NOT EXISTS idx_alias_tg ON sku_aliases(tg_sku);
            """)

    # ─────────── FIX-A: migration helpers ───────────
    def _table_columns(self, table):
        try:
            cur = self.conn.execute(f"PRAGMA table_info({table})")
            return {row[1] for row in cur.fetchall()}
        except Exception as e:
            write_to_log_file("WARNING", f"table_info({table}) failed: {e}")
            return set()

    def _migrate_schema(self):
        """Add missing columns to existing tables. Safe for any old schema."""
        for table, spec in self.SCHEMA.items():
            existing = self._table_columns(table)
            if not existing:
                # Table doesn't exist — will be handled by CREATE TABLE. Skip.
                continue
            added = []
            for col_name, col_type in spec.items():
                if col_name in existing:
                    continue
                # Skip PK columns — can't ALTER a PK into existing table.
                if "PRIMARY KEY" in col_type.upper():
                    continue
                try:
                    # Strip "NOT NULL" from migration (can't add NOT NULL without default to non-empty table)
                    safe_type = col_type.replace("NOT NULL", "").strip()
                    self.conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {col_name} {safe_type}"
                    )
                    added.append(col_name)
                except Exception as e:
                    write_to_log_file("WARNING",
                                       f"Migration failed {table}.{col_name}: {e}")
            if added:
                write_to_log_file("INFO",
                                   f"DB migration: added columns to {table}: {added}")
                try: self.conn.commit()
                except Exception: pass

    # ─────────── history ───────────
    def log_history(self, pid, action, old_qty, new_qty, result,
                    country="", payload=None):
        with self.lock:
            try:
                p_str = ""
                if payload:
                    try: p_str = json.dumps(payload, ensure_ascii=False)[:800]
                    except Exception: p_str = str(payload)[:800]
                self.conn.execute(
                    """INSERT INTO history(product_id, action, old_qty, new_qty,
                        result, ts, country, payload)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (pid, action, old_qty, new_qty, result,
                     datetime.now(timezone.utc).isoformat(), country, p_str))
                self.conn.commit()
            except Exception as e:
                write_to_log_file("WARNING", f"DB log failed: {e}")

    # ─────────── state ───────────
    def save_state_before_change(self, product_id, country, sku, action,
                                  original_qty, original_track, original_disable,
                                  original_hidden, new_qty):
        with self.lock:
            try:
                cur = self.conn.execute(
                    "SELECT original_qty FROM state WHERE product_id=? AND country=?",
                    (product_id, country))
                row = cur.fetchone()
                now = datetime.now(timezone.utc).isoformat()
                if row is None:
                    self.conn.execute(
                        """INSERT INTO state(product_id, country, sku, action,
                            original_qty, original_track, original_disable,
                            original_hidden, current_qty, updated_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (product_id, country, sku, action,
                         int(original_qty or 0),
                         int(bool(original_track)), int(bool(original_disable)),
                         int(bool(original_hidden)), int(new_qty or 0), now))
                else:
                    self.conn.execute(
                        """UPDATE state SET action=?, current_qty=?, updated_at=?
                           WHERE product_id=? AND country=?""",
                        (action, int(new_qty or 0), now, product_id, country))
                self.conn.commit()
            except Exception as e:
                write_to_log_file("WARNING", f"state save failed: {e}")

    def get_state(self, product_id, country):
        with self.lock:
            try:
                cur = self.conn.execute(
                    """SELECT original_qty, original_track, original_disable,
                              original_hidden, action, current_qty, updated_at, sku
                       FROM state WHERE product_id=? AND country=?""",
                    (product_id, country))
                row = cur.fetchone()
                if row:
                    return {
                        "original_qty": row[0] or 0,
                        "original_track": bool(row[1]) if row[1] is not None else True,
                        "original_disable": bool(row[2]) if row[2] is not None else False,
                        "original_hidden": bool(row[3]) if row[3] is not None else False,
                        "last_action": row[4],
                        "current_qty": row[5] or 0,
                        "updated_at": row[6],
                        "sku": row[7],
                    }
                return None
            except Exception as e:
                write_to_log_file("WARNING", f"state read failed: {e}")
                return None

    def was_zeroed_by_us(self, product_id, country) -> bool:
        st = self.get_state(product_id, country)
        if st and st.get("last_action") in ("zero", "archive"):
            return True
        return False

    def clear_state(self, product_id, country):
        with self.lock:
            try:
                self.conn.execute(
                    "DELETE FROM state WHERE product_id=? AND country=?",
                    (product_id, country))
                self.conn.commit()
            except Exception:
                pass

    # ─────────── aliases ───────────
    def add_alias(self, eo_sku, tg_sku, country):
        with self.lock:
            try:
                self.conn.execute(
                    """INSERT OR REPLACE INTO sku_aliases(eo_sku, tg_sku, country, created_at)
                       VALUES(?,?,?,?)""",
                    (eo_sku, tg_sku, country, datetime.now(timezone.utc).isoformat()))
                self.conn.commit()
            except Exception as e:
                write_to_log_file("WARNING", f"alias save failed: {e}")

    def get_aliases(self, country) -> dict:
        with self.lock:
            try:
                cur = self.conn.execute(
                    "SELECT eo_sku, tg_sku FROM sku_aliases WHERE country=?",
                    (country,))
                return {row[0]: row[1] for row in cur.fetchall()}
            except Exception:
                return {}

    # ─────────── maintenance ───────────
    def commit(self):
        with self.lock:
            try: self.conn.commit()
            except Exception: pass

    def checkpoint(self):
        with self.lock:
            try: self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception: pass

    def close(self):
        with self.lock:
            try: self.conn.commit(); self.conn.close()
            except Exception: pass


DB = StateDB(DB_PATH)


# ═══════════════════════════════════════════════════════════════════
# [13] BACKUP
# ═══════════════════════════════════════════════════════════════════
def create_backup(label="manual"):
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    bdir = BACKUPS_DIR / f"{label}_{ts}"
    bdir.mkdir(parents=True, exist_ok=True)
    src = Path(__file__)
    try: shutil.copy2(src, bdir / src.name)
    except Exception: pass
    if CONFIG_FILE.exists():
        try: shutil.copy2(CONFIG_FILE, bdir / CONFIG_FILE.name)
        except Exception: pass
    if ENV_FILE.exists():
        try: shutil.copy2(ENV_FILE, bdir / ENV_FILE.name)
        except Exception: pass
    if DB_PATH.exists():
        try:
            DB.checkpoint()
            shutil.copy2(DB_PATH, bdir / DB_PATH.name)
            for sfx in (".db-wal", ".db-shm"):
                p = Path(str(DB_PATH) + sfx.replace(".db", ""))
                if p.exists(): shutil.copy2(p, bdir / p.name)
        except Exception: pass
    try:
        zip_path = BACKUPS_DIR / f"{label}_{ts}.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for f in bdir.rglob("*"):
                if f.is_file(): z.write(f, f.relative_to(bdir))
    except Exception: pass
    write_to_log_file("INFO", f"Backup: {bdir.name}")
    return bdir


def list_backups():
    if not BACKUPS_DIR.exists(): return []
    return [d for d in sorted(BACKUPS_DIR.iterdir(), reverse=True) if d.is_dir()]


# ═══════════════════════════════════════════════════════════════════
# [14] PULLERS
# ═══════════════════════════════════════════════════════════════════
def fetch_page(ctx: APIContext, url, headers, params, limiter=None, retries=3):
    for attempt in range(retries + 1):
        if limiter: limiter.acquire()
        try:
            r = ctx.session.get(url, headers=headers, params=params,
                                timeout=(5.0, 20.0))
            if r.status_code == 200:
                if not r.content or not r.content.strip(): return None
                try: return r.json()
                except Exception: return None
            if r.status_code == 429:
                wait = _retry_after(r, default=5 * (attempt + 1))
                if limiter: limiter.penalize(wait)
                if attempt < retries:
                    time.sleep(wait + random.uniform(0.2, 0.8))
                    continue
                return None
            if 500 <= r.status_code < 600 and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            return None
        except requests.RequestException:
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1) + random.uniform(0, 0.5))
                continue
            return None
    return None


def pull_easyorders(ctx: APIContext, progress=None, max_pages=500):
    all_p = []; seen = set()
    page = 1
    consecutive_empty = 0
    while page <= max_pages:
        data = fetch_page(ctx, f"{EO_BASE}/products", ctx.eo_headers,
                          {"limit": 100, "page": page, "fields": EO_FIELDS},
                          limiter=ctx.eo_limiter, retries=2)
        if not data:
            consecutive_empty += 1
            if consecutive_empty >= 3: break
            page += 1
            continue
        consecutive_empty = 0
        items = data if isinstance(data, list) else data.get("data", [])
        if not items: break
        added = 0
        for p in items:
            pid = p.get("id")
            if pid and pid not in seen:
                seen.add(pid); all_p.append(p); added += 1
        if progress: progress(f"EO page {page} — total {len(all_p)} (+{added})")
        if len(items) < 100: break
        page += 1

    try:
        cache_file = CACHE_DIR / f"eo_{ctx.country_iso}_latest.json"
        cache_file.write_text(json.dumps({
            "ts": datetime.now(timezone.utc).isoformat(),
            "count": len(all_p),
            "products": all_p,
        }, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return all_p


def pull_taager(ctx: APIContext, progress=None, max_pages=200):
    country = ctx.country_iso
    first = fetch_page(ctx, f"{TG_BASE}/products", ctx.tg_headers,
                       {"country": country, "pageSize": 50, "page": 1},
                       limiter=ctx.tg_limiter, retries=3)
    if not first:
        return None, None, 0
    try: total = int(first.get("count", 0) or 0)
    except Exception: total = 0
    all_p = list(first.get("products", []) or [])
    pages = min(max_pages, (total + 49) // 50 if total > 0 else 1)

    failed_pages = set()
    if pages > 1:
        def _fetch(p):
            res = fetch_page(ctx, f"{TG_BASE}/products", ctx.tg_headers,
                             {"country": country, "pageSize": 50, "page": p},
                             limiter=ctx.tg_limiter, retries=2)
            return p, res
        max_workers = 6
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="tg-pull") as ex:
            futures = {ex.submit(_fetch, p): p for p in range(2, pages + 1)}
            for fut in as_completed(futures):
                pg = futures[fut]
                try:
                    _, res = fut.result()
                    if res and isinstance(res.get("products"), list):
                        all_p.extend(res["products"])
                    else:
                        failed_pages.add(pg)
                    if progress: progress(f"Taager page {pg}/{pages} — total {len(all_p)}")
                except Exception as e:
                    failed_pages.add(pg)
                    if progress: progress(f"Taager page {pg} error: {e}")

    if failed_pages and progress:
        progress(f"⚠️ {len(failed_pages)} Taager pages failed: {sorted(failed_pages)[:8]}")

    by_sku, by_name = {}, {}
    for prod in all_p:
        if not isinstance(prod, dict): continue
        name_obj = prod.get("name")
        pname = name_obj.get("ar") if isinstance(name_obj, dict) else name_obj
        if not pname and isinstance(name_obj, dict):
            pname = name_obj.get("en")

        tg_img = ""
        for f in ("image", "thumb", "thumbnail", "main_image", "img"):
            v = safe(prod.get(f))
            if v: tg_img = v; break
        if not tg_img:
            for f in ("images", "product_images"):
                arr = prod.get(f) or []
                if isinstance(arr, list) and arr:
                    first_img = arr[0]
                    if isinstance(first_img, str): tg_img = first_img
                    elif isinstance(first_img, dict): tg_img = safe(first_img.get("url"))
                    break

        any_avail = False
        for v in prod.get("variants", []):
            sku = v.get("sku")
            if not sku: continue
            av = v.get("availability")
            if isinstance(av, bool): is_av = av
            else: is_av = str(av or "").lower() in TG_AVAILABLE
            if is_av: any_avail = True
            key = norm_sku(sku)
            if key not in by_sku or (is_av and not by_sku[key]["available"]):
                try: cost_val = float(v.get("price") or 0)
                except Exception: cost_val = 0.0
                by_sku[key] = {
                    "raw_sku": sku, "available": is_av, "name_ar": pname,
                    "image": tg_img, "cost": cost_val, "raw": prod,
                }
        if pname:
            nk = clean_name(pname)
            if nk and (nk not in by_name or (any_avail and not by_name[nk]["available"])):
                by_name[nk] = {"available": any_avail, "name_ar": pname,
                               "image": tg_img, "cost": 0, "raw": prod}

    try:
        cache_file = CACHE_DIR / f"tg_{country}_latest.json"
        cache_file.write_text(json.dumps({
            "ts": datetime.now(timezone.utc).isoformat(),
            "count": len(by_sku),
            "total": total,
        }, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass

    return by_sku, by_name, total


# ═══════════════════════════════════════════════════════════════════
# [15] MATCHING
# ═══════════════════════════════════════════════════════════════════
def build_sku_signature_index(tg_by_sku: dict):
    prefix_map = defaultdict(list)
    suffix_map = defaultdict(list)
    for k in tg_by_sku.keys():
        if len(k) >= 14:
            prefix_map[k[:8]].append(k)
            suffix_map[k[-6:]].append(k)
    return prefix_map, suffix_map


def match_product(product, tg_by_sku, tg_by_name, inverted_index,
                  sku_prefix_map, sku_suffix_map, cfg, is_tg, aliases=None):
    sku = norm_sku(product.get("sku"))
    tg_code = norm_sku(product.get("taager_code"))
    name = safe(product.get("name"))

    if aliases:
        for c in (sku, tg_code):
            if c and c in aliases:
                tg_key = norm_sku(aliases[c])
                if tg_key in tg_by_sku:
                    return {"found": True, "confidence": 1.0, "match_type": "sku_alias",
                            "entry": tg_by_sku[tg_key], "details": f"alias {c}→{tg_key}"}

    if cfg.get("use_sku_exact", True):
        for c in (sku, tg_code):
            if c and c in tg_by_sku:
                return {"found": True, "confidence": 1.0, "match_type": "sku_exact",
                        "entry": tg_by_sku[c], "details": f"SKU={c}"}

    if cfg.get("use_sku_signature", True) and is_tg:
        for c in (sku, tg_code):
            if c and len(c) >= 14:
                pre, suf = c[:8], c[-6:]
                cand_keys = set(sku_prefix_map.get(pre, [])) & set(sku_suffix_map.get(suf, []))
                if not cand_keys:
                    cand_keys = set(sku_prefix_map.get(pre, [])[:5])
                for rk in cand_keys:
                    rv = tg_by_sku[rk]
                    if rk.startswith(pre) and rk.endswith(suf):
                        return {"found": True, "confidence": 0.98,
                                "match_type": "sku_signature", "entry": rv,
                                "details": f"{c} ≡ {rv['raw_sku']}"}

    clean_n = clean_name(name)
    if cfg.get("use_name_exact", True) and clean_n and clean_n in tg_by_name:
        return {"found": True, "confidence": 1.0, "match_type": "name_exact",
                "entry": tg_by_name[clean_n], "details": f"Name={name[:35]}"}

    if cfg.get("use_name_fuzzy", True) and is_tg and clean_n:
        min_j = float(cfg.get("name_fuzzy_min", 0.85)) * 100
        tokens = set(clean_n.split())
        cands = None
        for t in tokens:
            s = inverted_index.get(t, set())
            if cands is None: cands = set(s)
            else:
                inter = cands & s
                if len(inter) >= 3: cands = inter
                else: cands = cands | s
            if cands and len(cands) > 500: break
        if not cands:
            for t in tokens:
                cands = (cands or set()) | inverted_index.get(t, set())
                if len(cands) > 500: break
        if cands:
            cand_list = list(cands)[:800]
            best = process.extract(clean_n, cand_list,
                                    scorer=fuzz.token_sort_ratio, limit=5)
            for cand, score, _ in best:
                if score >= min_j:
                    conf = min(0.99, (score / 100.0) * 0.98)
                    if conf >= float(cfg.get("min_confidence", 0.85)):
                        return {"found": True, "confidence": conf,
                                "match_type": f"name_fuzzy_{int(score)}%",
                                "entry": tg_by_name[cand],
                                "details": f"'{name[:30]}' ≈ '{cand[:30]}'"}
    return {"found": False, "confidence": 0.0, "match_type": "no_match",
            "entry": None, "details": ""}


# ═══════════════════════════════════════════════════════════════════
# [16] COMPARISON ENGINE
# ═══════════════════════════════════════════════════════════════════
COMPARISON_MODES = {
    "sku_only": "🔑 مقارنة الأكواد فقط",
    "stock":    "📦 مقارنة المخزون والتوفر",
    "price":    "💰 مقارنة الأسعار والهوامش",
    "variants": "🎨 مقارنة الأسماء والمتغيرات",
    "combined": "🎯 مقارنة شاملة متعددة",
}


def resolve_thumb(product, tg_by_sku=None):
    thumb = safe(product.get("thumb"))
    if thumb: return thumb
    imgs = product.get("images") or []
    if isinstance(imgs, list):
        for img in imgs:
            if isinstance(img, str) and safe(img): return safe(img)
            if isinstance(img, dict):
                u = safe(img.get("url") or img.get("src"))
                if u: return u
    if tg_by_sku:
        key = norm_sku(product.get("sku") or product.get("taager_code"))
        entry = tg_by_sku.get(key)
        if entry:
            for f in ("image", "thumb", "thumbnail", "img"):
                v = safe(entry.get(f))
                if v: return v
    return ""


class ComparisonResult:
    __slots__ = ("product", "match", "is_taager", "bucket", "reason",
                 "stock_issue", "price_issue", "variant_issue",
                 "issues", "resolved_thumb", "cost", "suggested_price", "margin")

    def __init__(self):
        self.product = None; self.match = None; self.is_taager = False
        self.bucket = "review"; self.reason = ""
        self.stock_issue = None; self.price_issue = None; self.variant_issue = None
        self.issues = []; self.resolved_thumb = ""
        self.cost = 0; self.suggested_price = 0; self.margin = None

    def to_record(self):
        p = self.product
        return {
            "id": p.get("id"), "name": safe(p.get("name")),
            "sku": safe(p.get("sku") or p.get("taager_code")),
            "quantity": int(p.get("quantity") or 0),
            "track_stock": bool(p.get("track_stock")),
            "disable_orders": bool(p.get("disable_orders_for_no_stock")),
            "hidden": bool(p.get("hidden")),
            "price": p.get("price"), "created_at": safe(p.get("created_at")),
            "match_type": self.match["match_type"] if self.match else "no_match",
            "confidence": round(self.match["confidence"], 3) if self.match else 0,
            "match_details": self.match["details"] if self.match else "",
            "reason": self.reason, "bucket": self.bucket,
            "issues": list(self.issues),
            "stock_issue": self.stock_issue,
            "price_issue": self.price_issue,
            "variant_issue": self.variant_issue,
            "resolved_thumb": self.resolved_thumb,
            "taager_available": self.match["entry"]["available"]
                if self.match and self.match.get("entry") else None,
            "cost": self.cost, "suggested_price": self.suggested_price,
            "margin": self.margin, "_raw": p,
        }


def run_comparison(eo_products, tg_by_sku, tg_by_name, cfg,
                   mode="combined", country="", stop_check=None, progress=None):
    buckets = {"skip": [], "zero": [], "restore": [], "archive": [], "review": []}
    match_stats = Counter()
    archive_days = int(cfg.get("archive_age_days", 365))
    pricing_cfg = cfg.get("pricing", {})
    restore_policy = cfg.get("restore_policy", {})
    only_tvs = bool(restore_policy.get("only_if_tvs_zeroed", True))

    inverted = defaultdict(set)
    for nk in tg_by_name:
        for tok in nk.split(): inverted[tok].add(nk)

    sku_prefix_map, sku_suffix_map = build_sku_signature_index(tg_by_sku)
    aliases = DB.get_aliases(country) if country else {}

    def eval_one(p):
        r = ComparisonResult()
        r.product = p
        r.is_taager = is_taager_product(p)
        r.match = match_product(p, tg_by_sku, tg_by_name, inverted,
                                 sku_prefix_map, sku_suffix_map, cfg, r.is_taager, aliases)
        r.resolved_thumb = resolve_thumb(p, tg_by_sku)
        entry = r.match.get("entry") if r.match else None
        if entry and isinstance(entry, dict):
            r.cost = float(entry.get("cost") or 0)

        eo_qty = int(p.get("quantity") or 0)
        eo_track = bool(p.get("track_stock", False))
        eo_disable = bool(p.get("disable_orders_for_no_stock", False))

        if r.match["found"] and entry:
            is_av = entry.get("available", False)
            if is_av:
                if eo_qty == 0 or eo_disable or not eo_track:
                    if only_tvs and country:
                        pid = p.get("id")
                        if not DB.was_zeroed_by_us(pid, country):
                            r.stock_issue = None
                            r.issues.append("merchant_zeroed_skip")
                        else:
                            r.stock_issue = "needs_restore"
                            r.issues.append("tvs_zeroed_restore")
                    else:
                        r.stock_issue = "needs_restore"
                        r.issues.append("stock_inactive")
            else:
                if not (eo_qty == 0 and eo_track and eo_disable):
                    r.stock_issue = "needs_zero"
                    r.issues.append("stock_not_zeroed")

        if r.match["found"] and r.cost > 0:
            cur_price = float(p.get("price") or p.get("sale_price") or 0)
            safety = margin_safety_check(
                r.cost, cur_price,
                min_margin_pct=float(pricing_cfg.get("min_margin_pct", 15)),
                min_margin_abs=float(pricing_cfg.get("min_margin_abs", 20)))
            r.margin = safety
            r.suggested_price = compute_selling_price(
                r.cost,
                margin_type=pricing_cfg.get("margin_type", "fixed"),
                margin_value=float(pricing_cfg.get("margin_value", 80)),
                round_to_9=bool(pricing_cfg.get("round_to_9", True)),
                round_step=int(pricing_cfg.get("round_step", 10)))
            if not safety["is_safe"]:
                r.price_issue = {"current": cur_price, "cost": r.cost,
                                 "suggested": r.suggested_price,
                                 "reason": safety["reason"],
                                 "margin_abs": safety["margin_abs"],
                                 "margin_pct": safety["margin_pct"]}
                r.issues.append(f"price_{safety['reason']}")

        r.bucket, r.reason = _assign_bucket(r, mode, archive_days)
        return r

    max_workers = cfg.get("max_workers") if isinstance(cfg.get("max_workers"), int) else 6
    max_workers = max(2, min(12, max_workers))
    total = len(eo_products)
    chunk_size = 500
    processed = 0
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="cmp") as ex:
        for start in range(0, total, chunk_size):
            if stop_check and stop_check(): break
            chunk = eo_products[start:start + chunk_size]
            futures = [ex.submit(eval_one, p) for p in chunk]
            for fut in as_completed(futures):
                if stop_check and stop_check(): break
                r = fut.result()
                match_stats[r.match["match_type"]] += 1
                buckets[r.bucket].append(r.to_record())
                processed += 1
                if progress and processed % 100 == 0:
                    progress(f"Compared {processed}/{total}...")
    return buckets, match_stats


def _assign_bucket(r: ComparisonResult, mode: str, archive_days: int):
    if not r.match["found"]:
        if not r.is_taager: return "review", "local_protected"
        dt = parse_date(safe(r.product.get("created_at")))
        age = days_since(dt)
        if age and age >= archive_days: return "archive", f"orphan_{age}d"
        return "review", "not_in_current_feed"
    if mode == "sku_only": return "skip", "matched_sku"
    if mode == "stock":
        if r.stock_issue == "needs_restore": return "restore", "available_reactivation"
        if r.stock_issue == "needs_zero": return "zero", "out_of_stock"
        return "skip", "already_ok"
    if mode == "price":
        if r.price_issue: return "review", f"price_{r.price_issue['reason']}"
        return "skip", "price_ok"
    if mode == "variants":
        if r.variant_issue: return "review", "variant_mismatch"
        return "skip", "variants_ok"
    if r.stock_issue == "needs_restore": return "restore", "available_reactivation"
    if r.stock_issue == "needs_zero": return "zero", "out_of_stock"
    if r.price_issue: return "review", f"price_{r.price_issue['reason']}"
    return "skip", "all_healthy"


# ═══════════════════════════════════════════════════════════════════
# [17] PAYLOAD BUILDER
# ═══════════════════════════════════════════════════════════════════
class PayloadBuilder:
    def __init__(self, learned_fields=None):
        self.required = set(learned_fields or [])
        self.lock = threading.Lock()

    def learn(self, fields):
        with self.lock:
            new = set(fields) - self.required
            self.required.update(fields)
            return sorted(new)

    def get_learned(self):
        with self.lock: return sorted(self.required)

    def reset(self):
        with self.lock: self.required = set()

    def build_full(self, product, action_key, target_qty, tg_by_sku=None, override=None):
        thumb = resolve_thumb(product, tg_by_sku)
        images = product.get("images") or []
        norm_images = []
        if isinstance(images, list):
            for im in images:
                if isinstance(im, str) and safe(im): norm_images.append(safe(im))
                elif isinstance(im, dict):
                    u = safe(im.get("url") or im.get("src"))
                    if u: norm_images.append(u)
        if not norm_images and thumb: norm_images = [thumb]

        payload = {
            "name": safe(product.get("name")),
            "thumb": thumb,
            "images": norm_images[:10],
        }
        for f in ("price", "sale_price", "slug", "description", "sku", "taager_code"):
            v = product.get(f)
            if v not in (None, ""): payload[f] = v

        for f in self.required:
            fl = f.lower()
            if fl in payload and payload[fl]: continue
            if fl == "price": payload["price"] = product.get("price", 0) or 0
            elif fl == "slug":
                payload["slug"] = safe(product.get("slug")) or generate_slug(payload.get("name", ""))
            elif fl == "thumb": payload["thumb"] = thumb
            elif fl == "images": payload["images"] = norm_images[:10]
            elif fl == "name": payload["name"] = safe(product.get("name")) or "Unnamed"

        if target_qty is not None:
            payload["quantity"] = int(target_qty)

        payload.update(self._flags_for(action_key))
        if override: payload.update(override)

        if not safe(payload.get("name")):
            payload["name"] = safe(product.get("name")) or "Unnamed Product"
        return payload

    @staticmethod
    def _flags_for(action_key):
        if action_key in ("zero", "enable_track"):
            return {"track_stock": True, "disable_orders_for_no_stock": True}
        if action_key == "restore":
            return {"track_stock": True, "disable_orders_for_no_stock": False}
        if action_key == "disable_track":
            return {"track_stock": False, "disable_orders_for_no_stock": False}
        if action_key == "archive":
            return {"disable_orders_for_no_stock": True}
        return {}


# ═══════════════════════════════════════════════════════════════════
# [18] ACTION ENGINE
# ═══════════════════════════════════════════════════════════════════
class ActionField(str, Enum):
    STOCK = "stock"; PRICE = "price"; VISIBILITY = "visibility"; IMPORT = "import"


STOCK_ACTIONS = {
    "zero": {"label": "🔴 تصفير المخزون"},
    "restore": {"label": "🟢 استعادة المخزون"},
    "set_custom_qty": {"label": "✏️ كمية مخصصة"},
    "disable_track": {"label": "♾️ مخزون مفتوح"},
    "enable_track": {"label": "⚙️ تفعيل التتبع"},
}
PRICE_ACTIONS = {
    "apply_formula": {"label": "🧮 معادلة الربح"},
    "set_custom_price": {"label": "💵 سعر مخصص"},
    "set_sale_price": {"label": "🏷️ سعر تخفيض"},
}
VISIBILITY_ACTIONS = {
    "archive": {"label": "📦 أرشفة"}, "unarchive": {"label": "👁️ إظهار"},
}
IMPORT_ACTIONS = {
    "import_new": {"label": "⬆️ استيراد جديد"},
    "import_update": {"label": "🔄 تحديث الكل"},
}
ACTION_GROUPS = {
    ActionField.STOCK: STOCK_ACTIONS, ActionField.PRICE: PRICE_ACTIONS,
    ActionField.VISIBILITY: VISIBILITY_ACTIONS, ActionField.IMPORT: IMPORT_ACTIONS,
}

STOCK_FAST_ACTIONS = {"zero", "restore", "set_custom_qty"}


def build_action_payload(field, action_key, product, context):
    if field == ActionField.STOCK:
        if action_key == "zero":
            return {"quantity": 0, "track_stock": True, "disable_orders_for_no_stock": True}
        if action_key == "restore":
            qty = context.get("target_qty") or 50
            return {"quantity": int(qty), "track_stock": True,
                    "disable_orders_for_no_stock": False}
        if action_key == "set_custom_qty":
            return {"quantity": int(context.get("custom_qty", 0)),
                    "track_stock": True, "disable_orders_for_no_stock": False}
        if action_key == "disable_track":
            return {"track_stock": False, "disable_orders_for_no_stock": False}
        if action_key == "enable_track":
            return {"track_stock": True, "disable_orders_for_no_stock": True}
        return {}
    if field == ActionField.PRICE:
        new_price = context.get("new_price")
        if new_price is None and action_key == "apply_formula":
            pcfg = context.get("pricing_cfg", {})
            new_price = compute_selling_price(
                context.get("cost", 0),
                margin_type=pcfg.get("margin_type", "fixed"),
                margin_value=float(pcfg.get("margin_value", 80)),
                round_to_9=bool(pcfg.get("round_to_9", True)),
                round_step=int(pcfg.get("round_step", 10)))
        payload = {"price": int(new_price or 0)}
        if action_key == "set_sale_price":
            payload["sale_price"] = int(context.get("sale_price") or new_price or 0)
        return payload
    if field == ActionField.VISIBILITY:
        if action_key == "archive": return {"hidden": True}
        if action_key == "unarchive": return {"hidden": False}
        return {}
    return {}


# ═══════════════════════════════════════════════════════════════════
# [19] SMART PATCHER
# ═══════════════════════════════════════════════════════════════════
class SmartPatcher:
    def __init__(self, builder: PayloadBuilder, ctx: APIContext, cb_threshold=5):
        self.builder = builder
        self.ctx = ctx
        self.fail_streak = 0
        self.cb_threshold = cb_threshold
        self.cb_open_until = 0.0
        self.lock = threading.Lock()

    def _is_circuit_open(self):
        with self.lock:
            return time.monotonic() < self.cb_open_until

    def _record_success(self):
        with self.lock: self.fail_streak = 0

    def _record_failure(self):
        with self.lock:
            self.fail_streak += 1
            if self.fail_streak >= self.cb_threshold:
                self.cb_open_until = time.monotonic() + 60.0
                return True
            return False

    def _do_patch(self, url, payload, retries=2):
        if self._is_circuit_open():
            return {"ok": False, "status": 0, "body": "Circuit breaker open",
                    "category": "CIRCUIT_BREAK"}
        for attempt in range(retries + 1):
            self.ctx.eo_limiter.acquire()
            try:
                r = self.ctx.session.patch(url, headers=self.ctx.eo_headers,
                                            json=payload, timeout=25)
                body = _safe_body(r, 500)
                if r.status_code == 429:
                    wait = _retry_after(r, default=5)
                    self.ctx.eo_limiter.penalize(wait)
                    if attempt < retries:
                        time.sleep(wait + random.uniform(0.2, 0.6))
                        continue
                    return {"ok": False, "status": 429,
                            "body": f"Rate-limited wait {wait}s", "category": "RATE_LIMIT"}
                if 500 <= r.status_code < 600 and attempt < retries:
                    time.sleep(1.2 * (attempt + 1)); continue
                ok = 200 <= r.status_code < 300
                if ok: self._record_success()
                else:
                    if self._record_failure():
                        return {"ok": False, "status": r.status_code,
                                "body": body, "category": "CIRCUIT_BREAK"}
                return {"ok": ok, "status": r.status_code, "body": body,
                        "category": APIErrorParser.classify(r.status_code, body)}
            except requests.RequestException as e:
                if attempt < retries:
                    time.sleep(1.0 * (attempt + 1)); continue
                if self._record_failure():
                    return {"ok": False, "status": -1, "body": str(e)[:400],
                            "category": "CIRCUIT_BREAK"}
                return {"ok": False, "status": -1, "body": str(e)[:400],
                        "category": "NETWORK_ERROR"}
        return {"ok": False, "status": -1, "body": "retries exhausted",
                "category": "NETWORK_ERROR"}

    def _patch_stock_endpoint(self, sku, quantity):
        url = f"{EO_BASE}/products/sku/{quote(str(sku), safe='')}/quantity"
        return self._do_patch(url, {"quantity": int(quantity)})

    def patch_v9(self, product, action_field, action_key, context):
        pid = product.get("id")
        sku = safe(product.get("sku") or product.get("taager_code"))

        target_qty = None
        if action_field == ActionField.STOCK:
            if action_key == "zero": target_qty = 0
            elif action_key == "restore": target_qty = context.get("target_qty")
            elif action_key == "set_custom_qty": target_qty = context.get("custom_qty")

        if action_field in (ActionField.PRICE, ActionField.VISIBILITY):
            thumb = resolve_thumb(product, context.get("tg_by_sku"))
            if not thumb:
                return {"ok": False, "status": 0,
                        "body": "لا توجد صورة", "category": "MISSING_THUMB"}

        override = build_action_payload(action_field, action_key, product, context)

        if (action_field == ActionField.STOCK and action_key == "set_custom_qty"
                and sku and target_qty is not None):
            fast = self._patch_stock_endpoint(sku, target_qty)
            if fast["ok"]:
                fast["body"] = (fast["body"] or "") + " [fast-stock]"
                return fast

        payload = self.builder.build_full(
            product,
            action_key=("zero" if action_field == ActionField.STOCK and action_key == "zero"
                        else action_key),
            target_qty=target_qty,
            tg_by_sku=context.get("tg_by_sku"), override=override)

        if not safe(payload.get("name")):
            return {"ok": False, "status": 0, "body": "المنتج بلا اسم",
                    "category": "SKIPPED_PREFLIGHT"}

        if (action_field == ActionField.STOCK and action_key in STOCK_FAST_ACTIONS
                and sku and target_qty is not None
                and not safe(product.get("thumb"))
                and not resolve_thumb(product, context.get("tg_by_sku"))):
            fast = self._patch_stock_endpoint(sku, target_qty)
            if fast["ok"]:
                fast["body"] = (fast["body"] or "") + " [fast-stock-no-thumb]"
                return fast

        url = f"{EO_BASE}/products/{pid}"
        result = self._do_patch(url, payload)
        if result["ok"]:
            return result

        if result["status"] == 400:
            missing = APIErrorParser.parse_missing(result["body"])
            if missing:
                newly = self.builder.learn(missing)
                if newly: write_to_log_file("INFO", f"Learned: {newly}")
                payload2 = self.builder.build_full(
                    product, action_key=action_key, target_qty=target_qty,
                    tg_by_sku=context.get("tg_by_sku"), override=override)
                result2 = self._do_patch(url, payload2)
                result2["learned"] = newly
                if result2["ok"]: return result2
                result = result2

        if (not result["ok"] and action_field == ActionField.STOCK
                and action_key in STOCK_FAST_ACTIONS
                and sku and target_qty is not None):
            fast = self._patch_stock_endpoint(sku, target_qty)
            if fast["ok"]:
                fast["body"] = (fast["body"] or "") + " [stock-fallback]"
                return fast

        return result


# ═══════════════════════════════════════════════════════════════════
# [20] IMPORTER
# ═══════════════════════════════════════════════════════════════════
class ProductImporter:
    def __init__(self, ctx: APIContext, pricing_cfg, import_cfg):
        self.ctx = ctx
        self.pricing_cfg = pricing_cfg
        self.import_cfg = import_cfg
        self._existing_slugs = set()
        self.lock = threading.Lock()

    def set_existing_slugs(self, slugs):
        with self.lock:
            self._existing_slugs = set(s for s in (slugs or []) if s)

    def build_payload(self, tg_product):
        name = self._extract_name(tg_product)
        if not name: return None
        thumb = self._extract_image(tg_product)
        cost = self._extract_cost(tg_product)
        price = compute_selling_price(
            cost,
            margin_type=self.pricing_cfg.get("margin_type", "fixed"),
            margin_value=float(self.pricing_cfg.get("margin_value", 80)),
            round_to_9=bool(self.pricing_cfg.get("round_to_9", True)),
            round_step=int(self.pricing_cfg.get("round_step", 10)))
        with self.lock:
            slug = ""
            if self.import_cfg.get("auto_slug", True):
                base = generate_slug(name)
                slug = ensure_unique_slug(base, self._existing_slugs)
                self._existing_slugs.add(slug)
        sku = self._extract_sku(tg_product)
        payload = {
            "name": name, "price": price, "quantity": 0,
            "track_stock": bool(self.import_cfg.get("default_track_stock", True)),
            "disable_orders_for_no_stock": bool(self.import_cfg.get("default_disable_orders", False)),
            "thumb": thumb, "images": [thumb] if thumb else [],
            "sku": sku, "taager_code": sku,
        }
        if slug: payload["slug"] = slug
        return payload

    def create(self, payload, retries=2):
        for attempt in range(retries + 1):
            self.ctx.eo_limiter.acquire()
            try:
                r = self.ctx.session.post(f"{EO_BASE}/products",
                                           headers=self.ctx.eo_headers,
                                           json=payload, timeout=25)
                body = _safe_body(r, 500)
                if r.status_code == 429 and attempt < retries:
                    wait = _retry_after(r)
                    self.ctx.eo_limiter.penalize(wait)
                    time.sleep(wait); continue
                return {"ok": 200 <= r.status_code < 300, "status": r.status_code,
                        "body": body,
                        "category": APIErrorParser.classify(r.status_code, body)}
            except requests.RequestException as e:
                if attempt < retries:
                    time.sleep(1.0 * (attempt + 1)); continue
                return {"ok": False, "status": -1, "body": str(e)[:400],
                        "category": "NETWORK_ERROR"}
        return {"ok": False, "status": -1, "body": "retries", "category": "NETWORK_ERROR"}

    @staticmethod
    def _extract_name(tg):
        n = tg.get("name")
        if isinstance(n, dict): return safe(n.get("ar") or n.get("en"))
        return safe(n)

    @staticmethod
    def _extract_image(tg):
        for f in ("image", "thumb", "thumbnail", "main_image", "img"):
            v = safe(tg.get(f))
            if v: return v
        for f in ("images", "media", "product_images"):
            arr = tg.get(f) or []
            if isinstance(arr, list) and arr:
                first = arr[0]
                if isinstance(first, str): return first
                if isinstance(first, dict): return safe(first.get("url"))
        return ""

    @staticmethod
    def _extract_cost(tg):
        for v in (tg.get("variants") or []):
            if isinstance(v, dict):
                p = v.get("price")
                if p:
                    try: return float(p)
                    except Exception: pass
        try: return float(tg.get("price") or 0)
        except Exception: return 0.0

    @staticmethod
    def _extract_sku(tg):
        for v in (tg.get("variants") or []):
            if isinstance(v, dict) and v.get("sku"):
                return safe(v["sku"])
        return ""


# ═══════════════════════════════════════════════════════════════════
# [21] DIAGNOSTICS
# ═══════════════════════════════════════════════════════════════════
class DiagnosticCollector:
    def __init__(self):
        self.lock = threading.Lock()
        self.total = 0; self.success = 0; self.failed = 0; self.skipped = 0
        self.errors = Counter(); self.error_samples = {}
        self.learned_fields = []; self.action_key = ""
        self.duration = 0.0; self.circuit_broken = False
        self.timestamp = datetime.now(timezone.utc).isoformat()
        self.start_t = time.monotonic()

    def add(self, status, category, name="", body=""):
        with self.lock:
            self.total += 1
            if status == "ok": self.success += 1
            elif status == "skip": self.skipped += 1
            else:
                self.failed += 1
                self.errors[category] += 1
                s = self.error_samples.setdefault(category, [])
                if len(s) < 5:
                    s.append((name[:60], body[:250] if body else ""))

    def add_learned(self, fields):
        with self.lock:
            for f in fields:
                if f not in self.learned_fields: self.learned_fields.append(f)

    def set_circuit(self):
        with self.lock: self.circuit_broken = True

    def get_summary(self):
        with self.lock:
            dur = time.monotonic() - self.start_t if self.duration == 0 else self.duration
            return {
                "timestamp": self.timestamp, "action_key": self.action_key,
                "duration": round(dur, 2), "total": self.total,
                "success": self.success, "failed": self.failed, "skipped": self.skipped,
                "errors": dict(self.errors),
                "error_samples": {k: list(v) for k, v in self.error_samples.items()},
                "learned_fields": list(self.learned_fields),
                "circuit_broken": self.circuit_broken,
            }


# ═══════════════════════════════════════════════════════════════════
# [22] GUI
# ═══════════════════════════════════════════════════════════════════
import customtkinter as ctk
from tkinter import ttk, messagebox

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

COLORS = {
    "bg": "#0f0f13", "card": "#1a1a23", "card_hover": "#22222f",
    "primary": "#6c5ce7", "primary_hover": "#5f4bd1",
    "success": "#00b894", "warning": "#fdcb6e", "danger": "#d63031",
    "info": "#0984e3", "text": "#dfe6e9", "text_muted": "#636e72",
    "border": "#2d3436", "accent": "#a29bfe",
}


class DiagnosticWindow(ctk.CTkToplevel):
    def __init__(self, parent, summary):
        super().__init__(parent)
        self.title("🔬 تقرير التشخيص — v10.1.1")
        self.geometry("950x720")
        self.configure(fg_color=COLORS["bg"])
        self.summary = summary

        head = ctk.CTkFrame(self, fg_color=COLORS["card"], height=70, corner_radius=12)
        head.pack(fill="x", padx=12, pady=(12, 6)); head.pack_propagate(False)
        ctk.CTkLabel(head, text="🔬 تقرير التشخيص",
                     font=ctk.CTkFont(size=22, weight="bold"),
                     text_color=COLORS["text"]).pack(side="left", padx=24, pady=18)
        ctk.CTkLabel(head,
                     text=f"{summary.get('action_key','?')} | {summary.get('duration',0)}s",
                     font=ctk.CTkFont(size=13),
                     text_color=COLORS["text_muted"]).pack(side="right", padx=24)

        kpi = ctk.CTkFrame(self, fg_color="transparent")
        kpi.pack(fill="x", padx=12, pady=6)
        for lbl, val, col in [("الإجمالي", summary.get("total", 0), COLORS["text"]),
                              ("نجح", summary.get("success", 0), COLORS["success"]),
                              ("فشل", summary.get("failed", 0), COLORS["danger"]),
                              ("تخطي", summary.get("skipped", 0), COLORS["warning"])]:
            c = ctk.CTkFrame(kpi, fg_color=COLORS["card"], corner_radius=12)
            c.pack(side="left", padx=6, expand=True, fill="x")
            ctk.CTkLabel(c, text=str(val),
                         font=ctk.CTkFont(size=28, weight="bold"),
                         text_color=col).pack(pady=(14, 2))
            ctk.CTkLabel(c, text=lbl, font=ctk.CTkFont(size=12),
                         text_color=COLORS["text_muted"]).pack(pady=(0, 14))

        if summary.get("circuit_broken"):
            cb = ctk.CTkFrame(self, fg_color="#3d1a1a", corner_radius=10)
            cb.pack(fill="x", padx=12, pady=6)
            ctk.CTkLabel(cb, text="🛑 قاطع الدائرة مفعل — توقف 60 ثانية",
                         font=ctk.CTkFont(size=13, weight="bold"),
                         text_color=COLORS["danger"]).pack(padx=16, pady=12)

        learned = summary.get("learned_fields", [])
        lf = ctk.CTkFrame(self, fg_color="#0d2818" if learned else COLORS["card"], corner_radius=10)
        lf.pack(fill="x", padx=12, pady=6)
        ctk.CTkLabel(lf, text="🧠 الحقول المتعلمة:",
                     font=ctk.CTkFont(size=13, weight="bold"),
                     text_color=COLORS["success"]).pack(anchor="w", padx=16, pady=(10, 2))
        ctk.CTkLabel(lf, text=", ".join(learned) if learned else "لا يوجد",
                     font=ctk.CTkFont(size=12),
                     text_color=COLORS["text"]).pack(anchor="w", padx=16, pady=(0, 10))

        scroll = ctk.CTkScrollableFrame(self, fg_color=COLORS["card"], corner_radius=12)
        scroll.pack(fill="both", expand=True, padx=12, pady=6)
        ctk.CTkLabel(scroll, text="📊 تفاصيل الأخطاء",
                     font=ctk.CTkFont(size=14, weight="bold"),
                     text_color=COLORS["text"]).pack(anchor="w", padx=12, pady=(8, 6))
        errors = summary.get("errors", {})
        samples = summary.get("error_samples", {})
        if not errors:
            ctk.CTkLabel(scroll, text="✅ لا توجد أخطاء",
                         font=ctk.CTkFont(size=14),
                         text_color=COLORS["success"]).pack(pady=30)
        else:
            for cat, cnt in sorted(errors.items(), key=lambda x: -x[1]):
                row = ctk.CTkFrame(scroll, fg_color="#2b1a1a", corner_radius=8)
                row.pack(fill="x", padx=8, pady=4)
                ctk.CTkLabel(row, text=f"× {cnt} — {APIErrorParser.humanize(cat)}",
                             font=ctk.CTkFont(size=12, weight="bold"),
                             text_color=COLORS["danger"]).pack(anchor="w", padx=12, pady=(8, 2))
                for nm, body in samples.get(cat, [])[:3]:
                    sr = ctk.CTkFrame(row, fg_color="#1f1212", corner_radius=6)
                    sr.pack(fill="x", padx=20, pady=2)
                    ctk.CTkLabel(sr, text=f"• {nm}",
                                 font=ctk.CTkFont(size=10),
                                 text_color=COLORS["text_muted"]).pack(anchor="w", padx=8, pady=2)
                    if body:
                        ctk.CTkLabel(sr, text=f"   {body[:140]}",
                                     font=ctk.CTkFont(size=9),
                                     text_color="#666").pack(anchor="w", padx=8, pady=(0, 4))

        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.pack(fill="x", padx=12, pady=(6, 12))
        ctk.CTkButton(btns, text="💾 حفظ JSON", width=140, fg_color=COLORS["primary"],
                      hover_color=COLORS["primary_hover"],
                      command=self._save).pack(side="right", padx=6)
        ctk.CTkButton(btns, text="إغلاق", width=100, fg_color=COLORS["border"],
                      hover_color="#444", command=self.destroy).pack(side="right", padx=6)

    def _save(self):
        try:
            ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            p = REPORTS_DIR / f"diagnostic_{ts}.json"
            p.write_text(json.dumps(self.summary, ensure_ascii=False, indent=2),
                         encoding="utf-8")
            messagebox.showinfo("تم الحفظ", f"تم الحفظ:\n{p}", parent=self)
        except Exception as e:
            messagebox.showerror("خطأ", str(e), parent=self)


class TVSApp(ctk.CTk):
    def __init__(self, registry: CountryRegistry):
        super().__init__()
        self.title("TVS v10.1.1 — منصة الكتالوج متعدد الدول")
        self.geometry("1600x1000")
        self.minsize(1300, 850)
        self.configure(fg_color=COLORS["bg"])

        # ─── Data init ───
        self.registry = registry
        self.cfg = load_config()
        self.ctx: APIContext | None = None
        self.builder = PayloadBuilder(learned_fields=self.cfg.get("learned_fields", []))
        self.mapper = FieldMapper(self.cfg.get("field_mapping", {}))

        self.eo_products = []; self.tg_by_sku = {}; self.tg_by_name = {}
        self.results = None; self.match_stats = Counter(); self.all_items = []
        self.action_running = False; self.stop_requested = False
        self.last_summary = None; self.failed_items = []

        # ─── FIX-B: BUILD UI FIRST ───
        self._build_ui()

        # ─── THEN activate country (safe: all widgets exist) ───
        if registry.active:
            self._activate_country(registry.active, initial=True)

        # ─── Finally log startup ───
        self.log(f"TVS v10.1.1 بدأ — UI + DB migration مصححة | "
                 f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} UTC")
        self.log(self.registry_summary())

    def registry_summary(self):
        if not self.registry.available:
            return "⚠️ لا توجد دول نشطة في .env"
        lines = ["🌍 الدول المتاحة:"]
        for s in self.registry.available:
            c = self.registry.countries[s]
            mark = "●" if s == self.registry.active else "○"
            lines.append(f"  {mark} {c['label']}  (iso={c['iso']}) "
                         f"RPM={self.registry.globals()['rate_limit_per_minute']}")
        return "\n".join(lines)

    def log(self, msg, kind="info"):
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
        tag = {"info": "INFO", "success": "OK  ", "warning": "WARN", "error": "ERR "}.get(kind, "INFO")
        line = f"[{ts}] [{tag}] {msg}"
        write_to_log_file(tag.strip(), msg)
        try: self.after(0, self._append_log_line, line, kind)
        except Exception: pass

    def _append_log_line(self, line, kind):
        if not hasattr(self, "log_box"): return
        colors = {"info": COLORS["text_muted"], "success": COLORS["success"],
                  "warning": COLORS["warning"], "error": COLORS["danger"]}
        try:
            self.log_box.configure(state="normal")
            self.log_box.insert("end", line + "\n", kind)
            for k, c in colors.items(): self.log_box.tag_config(k, foreground=c)
            self.log_box.see("end"); self.log_box.configure(state="disabled")
            if hasattr(self, "status_lbl"):
                self.status_lbl.configure(text=line[:120])
        except Exception:
            pass

    def _copy_log(self):
        try:
            self.clipboard_clear(); self.clipboard_append(self.log_box.get("1.0", "end"))
            messagebox.showinfo("تم النسخ", "تم نسخ السجل")
        except Exception: pass

    def _clear_log(self):
        try:
            self.log_box.configure(state="normal")
            self.log_box.delete("1.0", "end"); self.log_box.configure(state="disabled")
        except Exception: pass

    def _build_ui(self):
        header = ctk.CTkFrame(self, height=80, fg_color=COLORS["card"], corner_radius=0)
        header.pack(fill="x", padx=0, pady=0); header.pack_propagate(False)
        ctk.CTkLabel(header, text="🚀 TVS v10.1.1",
                     font=ctk.CTkFont(size=24, weight="bold"),
                     text_color=COLORS["primary"]).pack(side="left", padx=24, pady=18)
        ctk.CTkLabel(header, text="state table + fast endpoint + auto-migration",
                     font=ctk.CTkFont(size=12),
                     text_color=COLORS["text_muted"]).pack(side="left", padx=8, pady=22)

        cf = ctk.CTkFrame(header, fg_color="transparent")
        cf.pack(side="left", padx=30, pady=15)
        ctk.CTkLabel(cf, text="🌍 الدولة:",
                     font=ctk.CTkFont(size=12, weight="bold"),
                     text_color=COLORS["text"]).pack(side="left", padx=6)
        self.country_labels = {self.registry.countries[s]["label"]: s
                               for s in self.registry.available}
        current = self.registry.active
        cur_label = next((l for l, s in self.country_labels.items() if s == current), "")
        self.country_var = ctk.StringVar(value=cur_label)
        self.country_menu = ctk.CTkOptionMenu(
            cf, variable=self.country_var,
            values=list(self.country_labels.keys()) or ["(none)"],
            command=self._on_country_change, width=220,
            fg_color=COLORS["primary"], button_color=COLORS["primary_hover"])
        self.country_menu.pack(side="left", padx=6)

        self.key_status = ctk.CTkLabel(header, text="", font=ctk.CTkFont(size=12))
        self.key_status.pack(side="right", padx=24, pady=18)
        self._refresh_key_status()

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=12, pady=8)
        body.grid_columnconfigure(0, weight=4); body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        self.main = ctk.CTkScrollableFrame(body, fg_color="transparent")
        self.main.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        self._build_log_console(body)
        self._build_data_section()
        self._build_comparison_section()
        self._build_results_section()
        self._build_action_fields_section()
        self._build_backup_section()
        self._build_status_bar()

    def _refresh_key_status(self):
        # FIX-C: defensive hasattr
        if not hasattr(self, "key_status"):
            return
        c = self.registry.get_active()
        if not c:
            try:
                self.key_status.configure(text="✗ لا توجد دولة نشطة",
                                           text_color=COLORS["danger"])
            except Exception: pass
            return
        ok_eo = bool(c["eo_key"]); ok_tg = bool(c["tg_key"])
        txt = f"EO: {'✓' if ok_eo else '✗'}  TG: {'✓' if ok_tg else '✗'}  ISO={c['iso']}"
        col = COLORS["success"] if (ok_eo and ok_tg) else COLORS["danger"]
        try:
            self.key_status.configure(text=txt, text_color=col)
        except Exception: pass

    def _build_log_console(self, parent):
        frame = ctk.CTkFrame(parent, fg_color=COLORS["card"], corner_radius=12)
        frame.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        frame.grid_rowconfigure(1, weight=1); frame.grid_columnconfigure(0, weight=1)
        tr = ctk.CTkFrame(frame, fg_color="transparent")
        tr.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
        ctk.CTkLabel(tr, text="📟 السجل المباشر",
                     font=ctk.CTkFont(size=14, weight="bold"),
                     text_color=COLORS["text"]).pack(side="left")
        ctk.CTkButton(tr, text="📋", width=32, height=26, fg_color=COLORS["border"],
                      command=self._copy_log).pack(side="right", padx=3)
        ctk.CTkButton(tr, text="🗑", width=32, height=26, fg_color=COLORS["danger"],
                      command=self._clear_log).pack(side="right", padx=3)

        import tkinter as tk
        c = ctk.CTkFrame(frame, fg_color="#0a0a0f", corner_radius=8)
        c.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 12))
        c.grid_rowconfigure(0, weight=1); c.grid_columnconfigure(0, weight=1)
        self.log_box = tk.Text(c, wrap="word", bg="#0a0a0f", fg=COLORS["text_muted"],
                                font=("Consolas", 9), state="disabled", relief="flat", bd=0)
        self.log_box.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        vsb = ttk.Scrollbar(c, orient="vertical", command=self.log_box.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        self.log_box.configure(yscrollcommand=vsb.set)

    def _card(self, parent, title):
        f = ctk.CTkFrame(parent, fg_color=COLORS["card"], corner_radius=14,
                          border_width=1, border_color=COLORS["border"])
        f.pack(fill="x", pady=8, padx=2)
        head = ctk.CTkFrame(f, fg_color="transparent")
        head.pack(fill="x", padx=18, pady=(14, 6))
        ctk.CTkLabel(head, text=title, font=ctk.CTkFont(size=16, weight="bold"),
                     text_color=COLORS["text"]).pack(anchor="w")
        return f

    def _build_data_section(self):
        f = self._card(self.main, "📥 الخطوة 1 — سحب البيانات")
        r = ctk.CTkFrame(f, fg_color="transparent"); r.pack(fill="x", padx=18, pady=12)
        self.pull_easy_btn = ctk.CTkButton(r, text="📦 سحب EasyOrders", width=200, height=44,
                                           fg_color=COLORS["success"], hover_color="#009e7f",
                                           font=ctk.CTkFont(size=13, weight="bold"),
                                           command=self._do_pull_easy)
        self.pull_easy_btn.pack(side="left", padx=6)
        self.easy_count_lbl = ctk.CTkLabel(r, text="0 منتج",
                                            font=ctk.CTkFont(size=12, weight="bold"),
                                            text_color=COLORS["text"])
        self.easy_count_lbl.pack(side="left", padx=8)

        self.pull_tg_btn = ctk.CTkButton(r, text="🛒 سحب Taager", width=200, height=44,
                                         fg_color=COLORS["info"], hover_color="#0766b5",
                                         font=ctk.CTkFont(size=13, weight="bold"),
                                         command=self._do_pull_taager)
        self.pull_tg_btn.pack(side="left", padx=18)
        self.tg_count_lbl = ctk.CTkLabel(r, text="0 SKU",
                                          font=ctk.CTkFont(size=12, weight="bold"),
                                          text_color=COLORS["text"])
        self.tg_count_lbl.pack(side="left", padx=8)

        self.progress_bar = ctk.CTkProgressBar(f, height=8, progress_color=COLORS["primary"])
        self.progress_bar.pack(fill="x", padx=18, pady=(4, 14))
        self.progress_bar.set(0)

    def _build_comparison_section(self):
        f = self._card(self.main, "⚙️ الخطوة 2 — إعدادات المقارنة")
        mr = ctk.CTkFrame(f, fg_color="transparent"); mr.pack(fill="x", padx=18, pady=8)
        ctk.CTkLabel(mr, text="🎯 النمط:", font=ctk.CTkFont(size=12, weight="bold"),
                     text_color=COLORS["text"]).pack(side="left")
        self.mode_var = ctk.StringVar(value=COMPARISON_MODES.get(
            self.cfg.get("comparison_mode", "combined")))
        ctk.CTkOptionMenu(mr, variable=self.mode_var,
                          values=list(COMPARISON_MODES.values()), width=260,
                          fg_color=COLORS["card"], button_color=COLORS["primary"]
                          ).pack(side="left", padx=12)

        togg = ctk.CTkFrame(f, fg_color="transparent"); togg.pack(fill="x", padx=18, pady=6)
        self.use_sku_exact_var = ctk.BooleanVar(value=self.cfg.get("use_sku_exact", True))
        self.use_sku_sig_var = ctk.BooleanVar(value=self.cfg.get("use_sku_signature", True))
        self.use_name_exact_var = ctk.BooleanVar(value=self.cfg.get("use_name_exact", True))
        self.use_name_fuzzy_var = ctk.BooleanVar(value=self.cfg.get("use_name_fuzzy", True))
        for txt, var in [("SKU تام", self.use_sku_exact_var),
                          ("SKU توقيع", self.use_sku_sig_var),
                          ("الاسم", self.use_name_exact_var),
                          ("الاسم تقريبي", self.use_name_fuzzy_var)]:
            ctk.CTkCheckBox(togg, text=txt, variable=var,
                            font=ctk.CTkFont(size=11)).pack(side="left", padx=10)

        pol = ctk.CTkFrame(f, fg_color="transparent"); pol.pack(fill="x", padx=18, pady=4)
        self.only_tvs_var = ctk.BooleanVar(
            value=self.cfg.get("restore_policy", {}).get("only_if_tvs_zeroed", True))
        ctk.CTkCheckBox(pol, text="🛡️ استعادة فقط للمنتجات التي صفّرناها نحن",
                        variable=self.only_tvs_var, font=ctk.CTkFont(size=11),
                        fg_color=COLORS["warning"]).pack(side="left", padx=5)

        thr = ctk.CTkFrame(f, fg_color="transparent"); thr.pack(fill="x", padx=18, pady=6)
        ctk.CTkLabel(thr, text="تقارب:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.fuzzy_entry = ctk.CTkEntry(thr, width=60)
        self.fuzzy_entry.insert(0, str(self.cfg.get("name_fuzzy_min", 0.85)))
        self.fuzzy_entry.pack(side="left", padx=6)
        ctk.CTkLabel(thr, text="ثقة:", font=ctk.CTkFont(size=11)).pack(side="left", padx=8)
        self.conf_entry = ctk.CTkEntry(thr, width=60)
        self.conf_entry.insert(0, str(self.cfg.get("min_confidence", 0.82)))
        self.conf_entry.pack(side="left", padx=6)
        ctk.CTkLabel(thr, text="أرشفة (يوم):", font=ctk.CTkFont(size=11)).pack(side="left", padx=8)
        self.archive_entry = ctk.CTkEntry(thr, width=70)
        self.archive_entry.insert(0, str(self.cfg.get("archive_age_days", 365)))
        self.archive_entry.pack(side="left", padx=6)

        pr = ctk.CTkFrame(f, fg_color="transparent"); pr.pack(fill="x", padx=18, pady=8)
        ctk.CTkLabel(pr, text="💰 التسعير:", font=ctk.CTkFont(size=12, weight="bold")).pack(side="left")
        self.margin_type_var = ctk.StringVar(value=self.cfg["pricing"]["margin_type"])
        ctk.CTkOptionMenu(pr, variable=self.margin_type_var,
                          values=["fixed", "percent"], width=90).pack(side="left", padx=8)
        self.margin_value_entry = ctk.CTkEntry(pr, width=70)
        self.margin_value_entry.insert(0, str(self.cfg["pricing"]["margin_value"]))
        self.margin_value_entry.pack(side="left", padx=4)
        self.round_var = ctk.BooleanVar(value=self.cfg["pricing"]["round_to_9"])
        ctk.CTkCheckBox(pr, text="تقريب →9", variable=self.round_var).pack(side="left", padx=10)

        btn_row = ctk.CTkFrame(f, fg_color="transparent"); btn_row.pack(fill="x", padx=18, pady=(6, 14))
        self.compare_btn = ctk.CTkButton(btn_row, text="🔍 تشغيل المقارنة", width=220, height=42,
                                         fg_color=COLORS["primary"], hover_color=COLORS["primary_hover"],
                                         font=ctk.CTkFont(size=14, weight="bold"),
                                         command=self._do_compare)
        self.compare_btn.pack(side="left", padx=6)
        ctk.CTkButton(btn_row, text="💾 حفظ الإعدادات", width=140, height=36,
                      fg_color=COLORS["border"], command=self._save_config).pack(side="left", padx=8)

    def _build_results_section(self):
        f = self._card(self.main, "📊 الخطوة 3 — النتائج")
        stats = ctk.CTkFrame(f, fg_color="transparent"); stats.pack(fill="x", padx=18, pady=8)
        self.stat_lbls = {}
        for key, label, col in [("zero", "🔴 تصفير", COLORS["danger"]),
                                 ("restore", "🟢 استعادة", COLORS["success"]),
                                 ("archive", "📦 أرشفة", COLORS["text_muted"]),
                                 ("review", "👁️ مراجعة", COLORS["warning"]),
                                 ("skip", "⏭️ تخطي", COLORS["info"])]:
            cf = ctk.CTkFrame(stats, fg_color=COLORS["bg"], corner_radius=10,
                              border_width=1, border_color=COLORS["border"])
            cf.pack(side="left", padx=4, expand=True, fill="x")
            lbl = ctk.CTkLabel(cf, text="0",
                                font=ctk.CTkFont(size=20, weight="bold"), text_color=col)
            lbl.pack(pady=(8, 2))
            ctk.CTkLabel(cf, text=label, font=ctk.CTkFont(size=10),
                         text_color=COLORS["text_muted"]).pack(pady=(0, 8))
            self.stat_lbls[key] = lbl

        fr = ctk.CTkFrame(f, fg_color="transparent"); fr.pack(fill="x", padx=18, pady=6)
        ctk.CTkLabel(fr, text="فلترة:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.filter_var = ctk.StringVar(value="all")
        ctk.CTkOptionMenu(fr, variable=self.filter_var,
                          values=["all", "zero", "restore", "archive", "review", "skip"],
                          width=130, command=lambda _: self._refresh_table()).pack(side="left", padx=8)
        ctk.CTkLabel(fr, text="بحث:", font=ctk.CTkFont(size=11)).pack(side="left", padx=8)
        self.search_var = ctk.StringVar()
        search_entry = ctk.CTkEntry(fr, textvariable=self.search_var, width=240,
                                     placeholder_text="اسم أو SKU...")
        search_entry.pack(side="left", padx=6)
        search_entry.bind("<KeyRelease>", lambda e: self._refresh_table())

        table_frame = ctk.CTkFrame(f, fg_color=COLORS["bg"], corner_radius=10)
        table_frame.pack(fill="both", expand=True, padx=18, pady=(4, 14))
        table_frame.grid_rowconfigure(0, weight=1); table_frame.grid_columnconfigure(0, weight=1)

        style = ttk.Style(); style.theme_use("clam")
        style.configure("Treeview", background="#1a1a23", foreground=COLORS["text"],
                        fieldbackground="#1a1a23", borderwidth=0, rowheight=28)
        style.configure("Treeview.Heading", background=COLORS["card"],
                        foreground=COLORS["text"], font=("Segoe UI", 10, "bold"))
        style.map("Treeview", background=[("selected", COLORS["primary"])])

        self.tree = ttk.Treeview(table_frame,
                                  columns=("name", "sku", "qty", "bucket", "confidence", "reason"),
                                  show="headings", height=12)
        for col, txt, w in [("name", "الاسم", 300), ("sku", "SKU", 140),
                             ("qty", "الكمية", 70), ("bucket", "الحالة", 90),
                             ("confidence", "الثقة", 70), ("reason", "السبب", 180)]:
            self.tree.heading(col, text=txt)
            self.tree.column(col, width=w, minwidth=50)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=2, pady=2)
        vsb = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=vsb.set)
        hsb = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        hsb.grid(row=1, column=0, sticky="ew")
        self.tree.configure(xscrollcommand=hsb.set)

    def _build_action_fields_section(self):
        f = self._card(self.main, "🚀 الخطوة 4 — تنفيذ الإجراءات")
        self.action_tabs = ctk.CTkTabview(f, fg_color=COLORS["bg"],
                                           segmented_button_fg_color=COLORS["card"],
                                           segmented_button_selected_color=COLORS["primary"])
        self.action_tabs.pack(fill="x", padx=18, pady=8)

        stock_tab = self.action_tabs.add("📦 المخزون")
        for key, act in STOCK_ACTIONS.items():
            ctk.CTkButton(stock_tab, text=act["label"], width=160, height=34,
                          fg_color=COLORS["primary"],
                          command=lambda k=key: self._do_action(ActionField.STOCK, k)
                          ).pack(side="left", padx=4, pady=6)
        cq = ctk.CTkFrame(stock_tab, fg_color="transparent"); cq.pack(side="left", padx=12)
        ctk.CTkLabel(cq, text="كمية:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.custom_qty_entry = ctk.CTkEntry(cq, width=70)
        self.custom_qty_entry.insert(0, "50")
        self.custom_qty_entry.pack(side="left", padx=4)

        price_tab = self.action_tabs.add("💰 السعر")
        pr = ctk.CTkFrame(price_tab, fg_color="transparent"); pr.pack(side="left")
        ctk.CTkLabel(pr, text="سعر:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.custom_price_entry = ctk.CTkEntry(pr, width=80)
        self.custom_price_entry.pack(side="left", padx=4)
        for key, act in PRICE_ACTIONS.items():
            ctk.CTkButton(price_tab, text=act["label"], width=160, height=34,
                          fg_color=COLORS["success"],
                          command=lambda k=key: self._do_action(ActionField.PRICE, k)
                          ).pack(side="left", padx=4, pady=6)

        vis_tab = self.action_tabs.add("👁️ الظهور")
        for key, act in VISIBILITY_ACTIONS.items():
            ctk.CTkButton(vis_tab, text=act["label"], width=160, height=34,
                          fg_color=COLORS["border"],
                          command=lambda k=key: self._do_action(ActionField.VISIBILITY, k)
                          ).pack(side="left", padx=6, pady=6)

        imp_tab = self.action_tabs.add("⬆️ الاستيراد")
        ctk.CTkButton(imp_tab, text="⬆️ استيراد منتجات جديدة", width=280, height=34,
                      fg_color=COLORS["info"],
                      command=self._do_import_new).pack(side="left", padx=6, pady=6)

        br2 = ctk.CTkFrame(f, fg_color="transparent"); br2.pack(fill="x", padx=18, pady=8)
        self.dry_run_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(br2, text="🧪 وضع تجريبي", variable=self.dry_run_var,
                        font=ctk.CTkFont(size=12, weight="bold")).pack(side="left", padx=6)
        self.stop_btn = ctk.CTkButton(br2, text="⏹ إيقاف", width=100, height=32,
                                       fg_color=COLORS["danger"], state="disabled",
                                       command=self._do_stop)
        self.stop_btn.pack(side="right", padx=6)
        self.diag_btn = ctk.CTkButton(br2, text="🔬 التقرير", width=100, height=32,
                                       fg_color=COLORS["border"], state="disabled",
                                       command=self._show_last_diag)
        self.diag_btn.pack(side="right", padx=6)
        self.action_status_lbl = ctk.CTkLabel(f, text="", font=ctk.CTkFont(size=11),
                                               text_color=COLORS["text_muted"])
        self.action_status_lbl.pack(anchor="w", padx=18, pady=4)

    def _build_backup_section(self):
        f = self._card(self.main, "💾 النسخ الاحتياطي والسجلات")
        r = ctk.CTkFrame(f, fg_color="transparent"); r.pack(fill="x", padx=18, pady=12)
        ctk.CTkButton(r, text="💾 نسخ احتياطي", width=150, height=36,
                      fg_color=COLORS["border"],
                      command=self._do_backup).pack(side="left", padx=6)
        ctk.CTkButton(r, text="📂 النسخ", width=130, height=36, fg_color=COLORS["border"],
                      command=lambda: os.startfile(BACKUPS_DIR) if os.name == 'nt'
                      else self.log(f"Backups: {BACKUPS_DIR}")).pack(side="left", padx=6)
        ctk.CTkButton(r, text="📂 السجلات", width=130, height=36, fg_color=COLORS["border"],
                      command=lambda: os.startfile(LOGS_DIR) if os.name == 'nt'
                      else self.log(f"Logs: {LOGS_DIR}")).pack(side="left", padx=6)
        ctk.CTkButton(r, text="📄 حفظ تقرير", width=130, height=36,
                      fg_color=COLORS["primary"],
                      command=self._save_report).pack(side="left", padx=18)

    def _build_status_bar(self):
        bar = ctk.CTkFrame(self, height=32, fg_color=COLORS["card"], corner_radius=0)
        bar.pack(fill="x", side="bottom"); bar.pack_propagate(False)
        self.status_lbl = ctk.CTkLabel(bar, text="جاهز — v10.1.1",
                                        font=ctk.CTkFont(size=11),
                                        text_color=COLORS["text_muted"])
        self.status_lbl.pack(side="left", padx=18, pady=4)
        ctk.CTkLabel(bar, text="TVS v10.1.1 | auto-migration + fast stock + restore safety",
                     font=ctk.CTkFont(size=10),
                     text_color=COLORS["text_muted"]).pack(side="right", padx=18)

    # ---------- country ----------
    def _on_country_change(self, label):
        slot = self.country_labels.get(label)
        if not slot: return
        self._activate_country(slot)

    def _activate_country(self, slot: str, initial=False):
        info = self.registry.set_active(slot)
        g = self.registry.globals()
        rpm = g["rate_limit_per_minute"]
        self.ctx = APIContext(info["eo_key"], info["tg_key"], info["iso"], rpm)
        self.eo_products = []; self.tg_by_sku = {}; self.tg_by_name = {}
        self.results = None; self.all_items = []
        if not initial:
            try:
                self.easy_count_lbl.configure(text="0")
                self.tg_count_lbl.configure(text="0")
                for lbl in self.stat_lbls.values(): lbl.configure(text="0")
                for it in self.tree.get_children(): self.tree.delete(it)
                self.progress_bar.set(0)
            except Exception: pass
        self.cfg["active_country"] = slot
        self._refresh_key_status()
        self.log(f"🌍 الدولة → {info['label']} (iso={info['iso']}, rpm={rpm})", "success")

    # ---------- pull ----------
    def _do_pull_easy(self):
        if not self.ctx: return
        self.pull_easy_btn.configure(state="disabled")
        self.progress_bar.set(0.1); self.log("سحب EasyOrders...")
        ctx = self.ctx
        def worker():
            t0 = time.time()
            products = pull_easyorders(ctx, progress=self.log)
            self.eo_products = products or []
            el = time.time() - t0
            self.after(0, lambda: [
                self.easy_count_lbl.configure(text=f"{len(self.eo_products):,} ({el:.1f}s)"),
                self.pull_easy_btn.configure(state="normal"),
                self.progress_bar.set(0.6)])
            self.log(f"✅ EasyOrders: {len(self.eo_products)} في {el:.1f}s", "success")
        threading.Thread(target=worker, daemon=True, name="pull-eo").start()

    def _do_pull_taager(self):
        if not self.ctx: return
        self.pull_tg_btn.configure(state="disabled")
        self.progress_bar.set(0.1); self.log("سحب Taager...")
        ctx = self.ctx
        def worker():
            t0 = time.time()
            by_sku, by_name, total = pull_taager(ctx, progress=self.log)
            if by_sku is None:
                self.log("❌ فشل سحب Taager", "error")
                self.after(0, lambda: self.pull_tg_btn.configure(state="normal"))
                return
            self.tg_by_sku = by_sku; self.tg_by_name = by_name
            el = time.time() - t0
            self.after(0, lambda: [
                self.tg_count_lbl.configure(text=f"{len(by_sku):,} ({el:.1f}s)"),
                self.pull_tg_btn.configure(state="normal"),
                self.progress_bar.set(0.6)])
            self.log(f"✅ Taager: {len(by_sku)} SKU (total={total}) في {el:.1f}s", "success")
        threading.Thread(target=worker, daemon=True, name="pull-tg").start()

    # ---------- save config ----------
    def _save_config(self):
        try: age = int(self.archive_entry.get())
        except ValueError: age = 365
        try: fuzzy = float(self.fuzzy_entry.get())
        except ValueError: fuzzy = 0.85
        try: conf = float(self.conf_entry.get())
        except ValueError: conf = 0.82
        mode_label = self.mode_var.get()
        mode_key = next((k for k, v in COMPARISON_MODES.items() if v == mode_label), "combined")
        try: margin_val = float(self.margin_value_entry.get())
        except ValueError: margin_val = 80

        self.cfg["comparison_mode"] = mode_key
        self.cfg["use_sku_exact"] = self.use_sku_exact_var.get()
        self.cfg["use_sku_signature"] = self.use_sku_sig_var.get()
        self.cfg["use_name_exact"] = self.use_name_exact_var.get()
        self.cfg["use_name_fuzzy"] = self.use_name_fuzzy_var.get()
        self.cfg["name_fuzzy_min"] = max(0.5, min(1.0, fuzzy))
        self.cfg["min_confidence"] = max(0.5, min(1.0, conf))
        self.cfg["archive_age_days"] = max(30, age)
        self.cfg["pricing"]["margin_type"] = self.margin_type_var.get()
        self.cfg["pricing"]["margin_value"] = margin_val
        self.cfg["pricing"]["round_to_9"] = self.round_var.get()
        self.cfg.setdefault("restore_policy", {})
        self.cfg["restore_policy"]["only_if_tvs_zeroed"] = self.only_tvs_var.get()

        save_config(self.cfg)
        self.log("💾 تم حفظ الإعدادات", "success")
        messagebox.showinfo("تم", "تم حفظ الإعدادات بنجاح")

    # ---------- comparison ----------
    def _do_compare(self):
        if not self.eo_products:
            messagebox.showwarning("تنبيه", "اسحب EasyOrders أولاً"); return
        if not self.tg_by_sku:
            messagebox.showwarning("تنبيه", "اسحب Taager أولاً"); return

        self._save_config()
        self.compare_btn.configure(state="disabled")
        self.progress_bar.set(0.1)
        self.stop_requested = False
        self.log(f"🔍 مقارنة {len(self.eo_products)} × {len(self.tg_by_sku)} "
                 f"(نمط={self.cfg['comparison_mode']})")

        def worker():
            t0 = time.time()
            buckets, stats = run_comparison(
                self.eo_products, self.tg_by_sku, self.tg_by_name, self.cfg,
                mode=self.cfg.get("comparison_mode", "combined"),
                country=self.registry.get_active().get("iso", "") if self.registry.get_active() else "",
                stop_check=lambda: self.stop_requested,
                progress=self.log)
            self.results = buckets; self.match_stats = stats
            self.all_items = []
            for b, items in buckets.items():
                for it in items:
                    self.all_items.append({**it, "bucket": b})
            el = time.time() - t0
            self.after(0, lambda: self._compare_done(el))

        threading.Thread(target=worker, daemon=True, name="compare").start()

    def _compare_done(self, elapsed):
        self.compare_btn.configure(state="normal")
        self.progress_bar.set(1.0)
        if not self.results:
            self.log("❌ لا نتائج", "error"); return
        for k, lbl in self.stat_lbls.items():
            lbl.configure(text=str(len(self.results.get(k, []))))
        self.log(f"✅ انتهت المقارنة في {elapsed:.1f}s — "
                 f"صفر:{len(self.results.get('zero',[]))} "
                 f"استعادة:{len(self.results.get('restore',[]))} "
                 f"مراجعة:{len(self.results.get('review',[]))}", "success")
        self._refresh_table()

    def _refresh_table(self):
        if not hasattr(self, 'tree'): return
        try:
            for it in self.tree.get_children(): self.tree.delete(it)
        except Exception: pass
        if not self.all_items: return

        filt = self.filter_var.get() if hasattr(self, 'filter_var') else "all"
        search = (self.search_var.get().lower()
                  if hasattr(self, 'search_var') and self.search_var.get() else "")

        filtered = self.all_items
        if filt != "all":
            filtered = [x for x in filtered if x.get("bucket") == filt]
        if search:
            filtered = [x for x in filtered
                        if search in (x.get("name", "") or "").lower()
                        or search in (x.get("sku", "") or "").lower()]

        for rec in filtered[:2000]:
            self.tree.insert("", "end", values=(
                (rec.get("name", "") or "")[:50],
                rec.get("sku", ""),
                rec.get("quantity", 0),
                rec.get("bucket", ""),
                rec.get("confidence", 0),
                (rec.get("reason", "") or "")[:40],
            ))

    # ---------- actions ----------
    def _do_action(self, field: ActionField, action_key: str):
        if not self.results:
            messagebox.showwarning("تنبيه", "شغل المقارنة أولاً"); return
        if self.action_running:
            messagebox.showwarning("مشغول", "عملية أخرى قيد التشغيل"); return

        country_iso = (self.registry.get_active() or {}).get("iso", "")

        if field == ActionField.STOCK and action_key == "zero":
            items = list(self.results.get("zero", []))
        elif field == ActionField.STOCK and action_key in ("restore", "set_custom_qty"):
            items = list(self.results.get("restore", []))
        elif field == ActionField.VISIBILITY:
            items = list(self.results.get("review", []))
        elif field == ActionField.PRICE:
            items = [x for x in self.results.get("review", []) if x.get("price_issue")]
        else:
            items = list(self.all_items)

        if not items:
            messagebox.showinfo("تنبيه", "لا توجد عناصر مطابقة"); return

        if field == ActionField.STOCK and action_key == "restore" and self.only_tvs_var.get():
            kept = []
            skipped = 0
            for it in items:
                pid = it.get("id")
                if DB.was_zeroed_by_us(pid, country_iso):
                    st = DB.get_state(pid, country_iso) or {}
                    it["_restore_qty"] = st.get("original_qty", 0)
                    it["_restore_track"] = st.get("original_track", True)
                    it["_restore_disable"] = st.get("original_disable", False)
                    kept.append(it)
                else:
                    skipped += 1
            if skipped:
                self.log(f"🛡️ تم تخطي {skipped} منتج (لم يُصفَّر بواسطتنا)", "warning")
            items = kept
            if not items:
                messagebox.showinfo("حماية", "لا توجد منتجات صفّرناها نحن.")
                return

        if not messagebox.askyesno("تأكيد",
            f"تنفيذ '{action_key}' على {len(items)} منتج؟\n"
            f"وضع: {'تجريبي' if self.dry_run_var.get() else 'مباشر ⚠️'}"):
            return
        if not self.dry_run_var.get():
            create_backup(label=f"before_{action_key}")

        self.action_running = True; self.stop_requested = False
        self.stop_btn.configure(state="normal")
        self.diag_btn.configure(state="disabled")
        self.progress_bar.set(0)

        try: custom_qty = int(self.custom_qty_entry.get())
        except Exception: custom_qty = 50
        try:
            cp = self.custom_price_entry.get()
            custom_price = float(cp) if cp else None
        except Exception: custom_price = None

        cb_threshold = int(self.cfg.get("circuit_breaker_threshold", 5))
        patcher = SmartPatcher(self.builder, self.ctx, cb_threshold=cb_threshold)
        collector = DiagnosticCollector()
        collector.action_key = f"{field.value}.{action_key}"
        dry = self.dry_run_var.get()
        pricing_cfg = self.cfg.get("pricing", {})

        def worker():
            n = len(items)
            for i, rec in enumerate(items, 1):
                if self.stop_requested: break

                prod = rec.get("_raw") or {
                    "id": rec.get("id"), "name": rec.get("name"),
                    "sku": rec.get("sku"), "thumb": rec.get("resolved_thumb", ""),
                    "quantity": rec.get("quantity", 0),
                    "track_stock": rec.get("track_stock", False),
                    "disable_orders_for_no_stock": rec.get("disable_orders", False),
                }
                pid = rec.get("id")

                target_qty = None
                if field == ActionField.STOCK:
                    if action_key == "zero": target_qty = 0
                    elif action_key == "set_custom_qty": target_qty = custom_qty
                    elif action_key == "restore":
                        if rec.get("_restore_qty"):
                            target_qty = int(rec["_restore_qty"])
                        else:
                            st = DB.get_state(pid, country_iso)
                            if st and st.get("original_qty", 0) > 0:
                                target_qty = int(st["original_qty"])
                            else:
                                target_qty = int(self.cfg.get("default_restore_qty", 50))
                        if target_qty <= 0:
                            target_qty = int(self.cfg.get("default_restore_qty", 50))

                context = {
                    "tg_by_sku": self.tg_by_sku,
                    "target_qty": target_qty,
                    "custom_qty": custom_qty,
                    "new_price": custom_price,
                    "pricing_cfg": pricing_cfg,
                    "cost": float(rec.get("cost") or 0),
                }

                if dry:
                    collector.add("ok", "DRY", rec.get("name", ""))
                    self.log(f"[{i}/{n}] 🧪 تجريبي: {(rec.get('name','') or '')[:40]} "
                             f"qty={target_qty}")
                    self._update_progress(i, n, collector)
                    continue

                if field == ActionField.STOCK and action_key in ("zero", "set_custom_qty"):
                    DB.save_state_before_change(
                        pid, country_iso, rec.get("sku", ""),
                        action_key,
                        original_qty=int(rec.get("quantity") or 0),
                        original_track=bool(rec.get("track_stock", False)),
                        original_disable=bool(rec.get("disable_orders", False)),
                        original_hidden=bool(rec.get("hidden", False)),
                        new_qty=int(target_qty or 0))

                r = patcher.patch_v9(prod, field, action_key, context)
                if r["ok"]:
                    collector.add("ok", "OK", rec.get("name", ""))
                    self.log(f"[{i}/{n}] ✅ {(rec.get('name','') or '')[:40]} | "
                             f"HTTP {r['status']}", "success")
                    DB.log_history(pid, f"{field.value}.{action_key}",
                                    int(rec.get("quantity") or 0),
                                    int(target_qty or 0), "OK", country_iso,
                                    payload={"qty": target_qty, "flags": True})

                    if field == ActionField.STOCK and action_key == "restore":
                        DB.clear_state(pid, country_iso)

                    if r.get("learned"):
                        collector.add_learned(r["learned"])
                        self.after(0, self._persist_learned)
                else:
                    if r.get("category") == "CIRCUIT_BREAK":
                        collector.set_circuit()
                        self.log(f"🛑 Circuit Breaker @ {i}/{n}", "error")
                        self.failed_items.append(rec)
                        break
                    collector.add("fail", r.get("category", "?"),
                                   rec.get("name", ""), r.get("body", ""))
                    self.failed_items.append(rec)
                    self.log(f"[{i}/{n}] ❌ {(rec.get('name','') or '')[:40]} | "
                             f"{r.get('category','?')} | {(r.get('body') or '')[:100]}", "error")
                    DB.log_history(pid, f"{field.value}.{action_key}",
                                    int(rec.get("quantity") or 0),
                                    int(target_qty or 0), f"FAIL:{r.get('category','?')}",
                                    country_iso)
                    if r.get("learned"):
                        collector.add_learned(r["learned"])
                        self.after(0, self._persist_learned)

                self._update_progress(i, n, collector)

            collector.duration = time.time() - collector.start_t
            summary = collector.get_summary()
            self.last_summary = summary
            msg = (f"🏁 انتهى: ✅ {summary['success']} | ❌ {summary['failed']} | "
                   f"⚠️ {summary['skipped']}"
                   + (" | 🛑 CB" if summary['circuit_broken'] else ""))
            self.log(msg, "success" if summary['failed'] == 0 else "warning")
            self.after(0, lambda: self._action_done(summary))

        threading.Thread(target=worker, daemon=True,
                         name=f"action-{action_key}").start()

    def _update_progress(self, i, n, collector):
        s = collector.get_summary()
        self.after(0, lambda v=i / max(1, n): self.progress_bar.set(v))
        self.after(0, lambda t=f"{i}/{n} | ✅ {s['success']} | ❌ {s['failed']} | ⚠️ {s['skipped']}":
                   self.action_status_lbl.configure(text=t))

    def _do_stop(self):
        self.stop_requested = True
        self.log("⏹️ طلب إيقاف...", "warning")

    def _action_done(self, summary):
        self.action_running = False
        self.stop_btn.configure(state="disabled")
        self.progress_bar.set(1.0)
        self.diag_btn.configure(state="normal")
        DiagnosticWindow(self, summary)
        self._refresh_table()

    def _show_last_diag(self):
        if self.last_summary:
            DiagnosticWindow(self, self.last_summary)

    def _persist_learned(self):
        learned = self.builder.get_learned()
        if learned != self.cfg.get("learned_fields", []):
            self.cfg["learned_fields"] = learned
            save_config(self.cfg)

    # ---------- import ----------
    def _do_import_new(self):
        if not self.ctx: return
        if not self.tg_by_sku:
            messagebox.showwarning("تنبيه", "اسحب Taager أولاً"); return

        existing_slugs = set(); existing_skus = set()
        for p in self.eo_products:
            if p.get("slug"): existing_slugs.add(p["slug"])
            if p.get("sku"): existing_skus.add(norm_sku(p["sku"]))

        candidates = []
        for sku_key, entry in self.tg_by_sku.items():
            if sku_key in existing_skus: continue
            raw = entry.get("raw")
            if raw: candidates.append(raw)

        if not candidates:
            messagebox.showinfo("انتهى", "لا توجد منتجات جديدة"); return

        dry = self.dry_run_var.get()
        if not messagebox.askyesno("استيراد",
            f"استيراد {len(candidates)} منتج؟\n"
            f"وضع: {'تجريبي' if dry else '⚠️ مباشر'}"):
            return
        if not dry: create_backup(label="before_import")

        importer = ProductImporter(self.ctx, self.cfg["pricing"], self.cfg["import"])
        importer.set_existing_slugs(existing_slugs)
        collector = DiagnosticCollector()
        collector.action_key = "import"

        def worker():
            t0 = time.time()
            if dry:
                for i, tg in enumerate(candidates, 1):
                    if self.stop_requested: break
                    payload = importer.build_payload(tg)
                    if not payload:
                        collector.add("skip", "NO_NAME", "")
                    else:
                        collector.add("ok", "DRY", payload["name"])
                        self.log(f"[{i}/{len(candidates)}] 🧪 {payload['name'][:40]}")
                    self.after(0, lambda v=i / len(candidates): self.progress_bar.set(v))
            else:
                def _imp(idx_tg):
                    idx, tg = idx_tg
                    payload = importer.build_payload(tg)
                    if not payload: return (idx, "skip", "NO_NAME", "", "")
                    r = importer.create(payload)
                    if r["ok"]: return (idx, "ok", payload["name"], "", "")
                    return (idx, "fail", payload["name"], r.get("body", ""),
                            r.get("category", "?"))
                with ThreadPoolExecutor(max_workers=3) as ex:
                    futures = {ex.submit(_imp, (i, tg)): i for i, tg in enumerate(candidates, 1)}
                    for fut in as_completed(futures):
                        idx, status, name, body, cat = fut.result()
                        if status == "ok":
                            collector.add("ok", "OK", name)
                            self.log(f"[{idx}/{len(candidates)}] ✅ {name[:40]}", "success")
                        elif status == "skip":
                            collector.add("skip", "NO_NAME", "")
                        else:
                            collector.add("fail", cat, name, body)
                            self.log(f"[{idx}/{len(candidates)}] ❌ {name[:40]} | {cat}", "error")
                        self.after(0, lambda v=idx / len(candidates): self.progress_bar.set(v))

            collector.duration = time.time() - t0
            summary = collector.get_summary()
            self.last_summary = summary
            self.after(0, lambda: (DiagnosticWindow(self, summary),
                                    self.diag_btn.configure(state="normal")))

        threading.Thread(target=worker, daemon=True, name="import").start()

    # ---------- reports ----------
    def _save_report(self):
        if not self.results: return
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        p = REPORTS_DIR / f"tvs_report_{ts}.json"
        p.write_text(json.dumps({
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "version": "10.1.1",
            "country": self.registry.active,
            "comparison_mode": self.cfg.get("comparison_mode"),
            "config": self.cfg,
            "summary": {k: len(v) for k, v in self.results.items()},
            "match_statistics": dict(self.match_stats),
            "details": {k: [{kk: vv for kk, vv in it.items() if kk != "_raw"}
                             for it in v]
                        for k, v in self.results.items()},
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        self.log(f"💾 تقرير: {p.name}", "success")
        messagebox.showinfo("تم", f"تم الحفظ:\n{p}")

    def _do_backup(self):
        b = create_backup(label="manual")
        messagebox.showinfo("تم", f"تم النسخ:\n{b.name}")

    def on_close(self):
        self.stop_requested = True
        self._persist_learned()
        DB.close()
        shutdown_logging()
        self.destroy()


# ═══════════════════════════════════════════════════════════════════
# [23] ENTRY POINT
# ═══════════════════════════════════════════════════════════════════
def main():
    registry = CountryRegistry().load(ENV_FILE)
    if not registry.available:
        print("❌ لا توجد دول نشطة في .env")
        print("   Expected: {SLOT}_TAAGER_API_KEY, {SLOT}_EASYORDERS_API_KEY, {SLOT}_ACTIVE=true")
        return
    lvl = registry.globals().get("log_level", "INFO").upper()
    logger.setLevel(getattr(logging, lvl, logging.INFO))
    app = TVSApp(registry)
    app.protocol("WM_DELETE_WINDOW", app.on_close)
    app.mainloop()


if __name__ == "__main__":
    main()