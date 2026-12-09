#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=====================================================================
tvs_core.py — الأساسيات، المسارات، السجلات، الدول، النصوص، والتسعير
TVS v10.2.0 (Phase 1 Production Hardening)
Modules: [01] Bootstrap -> [08] Field Mapping
=====================================================================
"""

import os, sys, io, re, json, time, threading, importlib
import math, hashlib, unicodedata, logging, queue
from logging.handlers import RotatingFileHandler, QueueHandler, QueueListener
from pathlib import Path
from datetime import datetime, timezone
from functools import lru_cache


# ═══════════════════════════════════════════════════════════════════
# [01] BOOTSTRAP (No silent pip install on import — BUG-CORE fix)
# ═══════════════════════════════════════════════════════════════════
def check_required_packages(packages):
    missing = []
    for imp_name, pip_name in packages:
        try:
            importlib.import_module(imp_name)
        except ImportError:
            missing.append(pip_name)
    return missing


def ensure_packages(packages):
    """Validate required packages without running pip install during import."""
    missing = check_required_packages(packages)
    if missing:
        pkg_str = " ".join(missing)
        raise ImportError(
            f"Missing required Python packages: {', '.join(missing)}. "
            f"Install with: pip install {pkg_str}"
        )


if sys.stdout and getattr(sys.stdout, "encoding", None) and sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════
# [02] PATHS & LOGGING
# ═══════════════════════════════════════════════════════════════════
APP_VERSION = "10.2.2"
EO_IMPORT_COST_USD = 0.003  # EasyOrders Taager import fee per product ($1 = 333 products)


def format_cache_timestamp(ts_iso: str) -> tuple:
    """Return (arabic_display_str, age_minutes) from an ISO-8601 UTC timestamp."""
    if not ts_iso:
        return ("لم يُسحب بعد", -1.0)
    try:
        dt = datetime.fromisoformat(str(ts_iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        age_min = max(0.0, (now - dt).total_seconds() / 60.0)
        local_str = dt.astimezone().strftime("%m-%d %H:%M")
        if age_min < 1:
            age_txt = "الآن"
        elif age_min < 60:
            age_txt = f"منذ {int(age_min)} د"
        elif age_min < 1440:
            hrs = int(age_min // 60)
            rem_m = int(age_min % 60)
            age_txt = f"منذ {hrs} س" + (f" و{rem_m} د" if rem_m >= 5 else "")
        else:
            days = int(age_min // 1440)
            age_txt = f"منذ {days} يوم"
        return (f"{local_str} ({age_txt})", age_min)
    except Exception:
        return (str(ts_iso)[:16], -1.0)

BASE_DIR    = Path(__file__).parent.resolve()
DATA_DIR    = BASE_DIR / "data"
CACHE_DIR   = DATA_DIR / "cache"
REPORTS_DIR = BASE_DIR / "reports"
BACKUPS_DIR = BASE_DIR / "backups"
LOGS_DIR    = BASE_DIR / "logs"
CONFIG_FILE = BASE_DIR / "tvs_config.json"
ENV_FILE    = BASE_DIR / ".env"
DB_PATH     = DATA_DIR / "state.db"

for _d in (DATA_DIR, CACHE_DIR, REPORTS_DIR, BACKUPS_DIR, LOGS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

_log_file = LOGS_DIR / f"tvs_{datetime.now(timezone.utc).strftime('%Y%m%d')}.log"
_log_handler = RotatingFileHandler(
    _log_file, maxBytes=10 * 1024 * 1024, backupCount=10, encoding="utf-8"
)
_log_handler.setFormatter(logging.Formatter(
    "[%(asctime)s] [%(levelname)-7s] [%(threadName)s] %(message)s", "%Y-%m-%d %H:%M:%S"
))
log_queue = queue.Queue(-1)
queue_handler = QueueHandler(log_queue)
logger = logging.getLogger("TVS")
logger.setLevel(logging.INFO)
if not logger.handlers:
    logger.addHandler(queue_handler)
listener = QueueListener(log_queue, _log_handler, respect_handler_level=True)
listener.start()

_LEVEL_ALIASES = {
    "OK": logging.INFO,
    "INFO": logging.INFO,
    "WARN": logging.WARNING,
    "WARNING": logging.WARNING,
    "ERR": logging.ERROR,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
    "DEBUG": logging.DEBUG,
}


def write_to_log_file(level, msg):
    try:
        lvl = _LEVEL_ALIASES.get(str(level).strip().upper(), logging.INFO)
        logger.log(lvl, msg)
    except Exception:
        pass


def shutdown_logging():
    try:
        listener.stop()
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════
# [03] COUNTRY REGISTRY & PER-COUNTRY DEFAULTS
# ═══════════════════════════════════════════════════════════════════
ISO_NAMES = {
    "EGY": "مصر", "KSA": "السعودية", "SAU": "السعودية", "UAE": "الإمارات",
    "ARE": "الإمارات", "KWT": "الكويت", "IRQ": "العراق", "QAT": "قطر",
    "OMN": "عمان", "BHR": "البحرين", "JOR": "الأردن", "MAR": "المغرب",
}

COUNTRY_PRICING_DEFAULTS = {
    "EGY": {
        "currency": "EGP", "margin_type": "fixed", "margin_value": 100.0,
        "round_to_9": True, "round_step": 10,
        "min_margin_pct": 15.0, "min_margin_abs": 30.0,
    },
    "KSA": {
        "currency": "SAR", "margin_type": "fixed", "margin_value": 35.0,
        "round_to_9": False, "round_step": 5,
        "min_margin_pct": 15.0, "min_margin_abs": 15.0,
    },
    "SAU": {
        "currency": "SAR", "margin_type": "fixed", "margin_value": 35.0,
        "round_to_9": False, "round_step": 5,
        "min_margin_pct": 15.0, "min_margin_abs": 15.0,
    },
    "UAE": {
        "currency": "AED", "margin_type": "fixed", "margin_value": 35.0,
        "round_to_9": False, "round_step": 5,
        "min_margin_pct": 15.0, "min_margin_abs": 15.0,
    },
    "ARE": {
        "currency": "AED", "margin_type": "fixed", "margin_value": 35.0,
        "round_to_9": False, "round_step": 5,
        "min_margin_pct": 15.0, "min_margin_abs": 15.0,
    },
    "KWT": {
        "currency": "KWD", "margin_type": "percent", "margin_value": 30.0,
        "round_to_9": False, "round_step": 1,
        "min_margin_pct": 15.0, "min_margin_abs": 2.0,
    },
    "QAT": {
        "currency": "QAR", "margin_type": "fixed", "margin_value": 35.0,
        "round_to_9": False, "round_step": 5,
        "min_margin_pct": 15.0, "min_margin_abs": 15.0,
    },
    "OMN": {
        "currency": "OMR", "margin_type": "percent", "margin_value": 30.0,
        "round_to_9": False, "round_step": 1,
        "min_margin_pct": 15.0, "min_margin_abs": 2.0,
    },
    "BHR": {
        "currency": "BHD", "margin_type": "percent", "margin_value": 30.0,
        "round_to_9": False, "round_step": 1,
        "min_margin_pct": 15.0, "min_margin_abs": 2.0,
    },
    "JOR": {
        "currency": "JOD", "margin_type": "percent", "margin_value": 30.0,
        "round_to_9": False, "round_step": 1,
        "min_margin_pct": 15.0, "min_margin_abs": 3.0,
    },
    "IRQ": {
        "currency": "IQD", "margin_type": "percent", "margin_value": 30.0,
        "round_to_9": False, "round_step": 1000,
        "min_margin_pct": 15.0, "min_margin_abs": 5000.0,
    },
    "MAR": {
        "currency": "MAD", "margin_type": "fixed", "margin_value": 60.0,
        "round_to_9": True, "round_step": 10,
        "min_margin_pct": 15.0, "min_margin_abs": 25.0,
    },
}


def _parse_env_value(raw_val: str) -> str:
    """Parse .env value safely without truncating '#' inside quoted strings."""
    v = raw_val.strip()
    if not v:
        return ""
    if (v[0] == '"' and v[-1] == '"' and len(v) >= 2) or (
        v[0] == "'" and v[-1] == "'" and len(v) >= 2
    ):
        return v[1:-1].strip()
    # Strip inline comment only when '#' is preceded by whitespace
    m = re.search(r"\s+#", v)
    if m:
        v = v[:m.start()].strip()
    return v.strip('"').strip("'").strip()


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
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip().upper()
                    v = _parse_env_value(v)
                    if k:
                        env[k] = v
            except Exception as e:
                write_to_log_file("WARNING", f".env parse error: {e}")

        for k, v in env.items():
            if v:
                os.environ[k] = v
        self._raw_env = env

        slots = set()
        for k in env:
            m = re.match(r"^([A-Z]{2,4})_ACTIVE$", k)
            if m:
                slots.add(m.group(1))
        for k in env:
            m = re.match(r"^([A-Z]{2,4})_(TAAGER|EASYORDERS)_", k)
            if m:
                slots.add(m.group(1))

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
                for s in has_keys_slots:
                    self.countries[s]["active"] = True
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
# [04] CONFIG (With Per-Country Isolated Pricing — BUG-084)
# ═══════════════════════════════════════════════════════════════════
DEFAULT_CONFIG = {
    "use_sku_exact": True,
    "use_sku_signature": True,
    "use_image_uuid": True,
    "use_name_exact": True,
    "use_name_fuzzy": True,
    "name_fuzzy_min": 0.85,
    "min_confidence": 0.85,
    "archive_age_days": 365,
    "default_restore_qty": 50,
    "low_stock_qty": 5,
    "zero_delisted_taager": True,
    "learned_fields": [],
    "learned_fields_by_country": {},
    "max_rpm": 35,
    "circuit_breaker_threshold": 5,
    "active_country": "",
    "comparison_mode": "combined",
    "action_field": "stock",
    "restore_policy": {
        "only_if_tvs_zeroed": True,
        "fallback_qty": 25,
    },
    "pricing": {
        "margin_type": "fixed", "margin_value": 100.0,
        "round_to_9": True, "round_step": 10,
        "min_margin_pct": 15.0, "min_margin_abs": 30.0, "currency": "EGP",
    },
    "pricing_by_country": {},
    "field_mapping": {},
    "import": {
        "auto_slug": True,
        "default_track_stock": True,
        "default_disable_orders": True,
        "enable_taager_submit": True,
        "only_available": True,
    },
    "ui": {"theme": "dark", "language": "ar"},
}


def _deep_merge(base, override):
    if not isinstance(override, dict):
        return base
    for k, v in override.items():
        if k in base and isinstance(base[k], dict) and isinstance(v, dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def get_country_pricing(cfg: dict, country_key: str) -> dict:
    """Return isolated pricing config for a specific country slot/ISO."""
    key = safe(country_key).upper()
    base = json.loads(json.dumps(
        COUNTRY_PRICING_DEFAULTS.get(key, COUNTRY_PRICING_DEFAULTS["EGY"])
    ))
    by_country = cfg.get("pricing_by_country") or {}
    if key and key in by_country and isinstance(by_country[key], dict):
        _deep_merge(base, by_country[key])
    # Sanitize dangerous 0-margin config unless explicitly positive
    try:
        base["margin_value"] = max(0.0, float(base.get("margin_value", 0.0)))
    except Exception:
        base["margin_value"] = COUNTRY_PRICING_DEFAULTS.get(key, COUNTRY_PRICING_DEFAULTS["EGY"])["margin_value"]
    try:
        base["min_margin_pct"] = max(0.0, float(base.get("min_margin_pct", 15.0)))
    except Exception:
        base["min_margin_pct"] = 15.0
    try:
        base["min_margin_abs"] = max(0.0, float(base.get("min_margin_abs", 15.0)))
    except Exception:
        base["min_margin_abs"] = 15.0
    try:
        base["round_step"] = max(1, int(base.get("round_step", 5)))
    except Exception:
        base["round_step"] = 5
    base["round_to_9"] = bool(base.get("round_to_9", False))
    return base


def set_country_pricing(cfg: dict, country_key: str, pricing_dict: dict):
    """Persist pricing config under the active country slot without polluting others."""
    key = safe(country_key).upper()
    if not key:
        cfg["pricing"] = dict(pricing_dict)
        return
    cfg.setdefault("pricing_by_country", {})
    cfg["pricing_by_country"][key] = dict(pricing_dict)
    cfg["pricing"] = dict(pricing_dict)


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
    cfg["max_rpm"] = max(5, min(120, int(cfg.get("max_rpm", 35))))
    # Ensure safe import default (disable orders when stock hits 0)
    cfg.setdefault("import", {})
    cfg["import"].setdefault("enable_taager_submit", True)
    cfg["import"].setdefault("only_available", True)
    return cfg


_config_lock = threading.Lock()


def save_config(cfg: dict):
    with _config_lock:
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(CONFIG_FILE)


# ═══════════════════════════════════════════════════════════════════
# [05] TEXT UTILS, IMAGE-UUID EXTRACTION & SUPPLIER ISOLATION
# ═══════════════════════════════════════════════════════════════════
_TASHKEEL = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED]")
_NON_WORD = re.compile(r"[^\w\s\u0600-\u06FF]+")
_MULTI_SPACE = re.compile(r"\s+")
_TG_SKU_RE = re.compile(r"^(EG|SA|AE|KW|QA|OM|BH|JO|IQ|MA)\d{4,}[A-Z0-9]*$", re.IGNORECASE)
_TG_MEDIA_UUID_RE = re.compile(
    r"media\.taager\.com/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)
_SIZE_TOKENS = {"s", "m", "l", "x", "xs", "xl", "xxl", "xxxl", "2xl", "3xl", "4xl"}
_PACK_WORDS_RAW = {
    "عرض", "قطعتين", "قطعتان", "ثلاث", "قطع", "قطعه", "قطعة",
    "طقم", "مجموعه", "مجموعة", "باكيدج", "باقه", "باقة", "بكج", "بوكس",
    "عرضين", "توفير", "مضاعف", "دوبل", "زوج", "اثنين", "اتنين",
}

# Promotional noise only — NEVER strip bundle/quantity words (BUG-038 fix)
_RAW_STOPWORDS = {
    "الاصلي", "اصلي", "الأصلي", "أصلي", "تريند", "شحن", "مجاني", "كواليتي",
    "عالي", "خصم", "جديد", "حصري", "مجانا", "احترافي", "متطور", "حديث",
    "من", "في", "على", "مع", "ال", "و", "أو", "او", "هديه", "هدية", "مجانيه",
    "the", "and", "of", "for", "with", "a", "an",
}
_RAW_SYNONYMS = {
    "كوتشي": "حذاء", "شوز": "حذاء", "جزمة": "حذاء", "سنيكرز": "حذاء",
    "شنطة": "حقيبة", "حقيبه": "حقيبة", "موبايل": "هاتف", "جوال": "هاتف",
    "محمول": "هاتف", "سويتشرت": "سويتشيرت", "بنطلون": "بنطال",
    "شاحن": "شاحن", "سماعه": "سماعه", "سماعة": "سماعه",
}


def safe(v): return "" if v is None else str(v).strip()
def norm_sku(s): return safe(s).lower().replace(" ", "").replace("-", "")


@lru_cache(maxsize=8192)
def normalize_ar(text: str) -> str:
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", str(text))
    text = _TASHKEEL.sub("", text)
    text = re.sub(r"[أإآٱ]", "ا", text)
    text = text.replace("ة", "ه").replace("ى", "ي").replace("ـ", "")
    # Convert Arabic-Indic digits to ASCII digits for consistent model/pack matching
    text = text.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    text = _NON_WORD.sub(" ", text)
    return _MULTI_SPACE.sub(" ", text).strip().lower()


# Build normalized lookup dicts so normalize_ar() output ALWAYS matches (BUG-109 fix)
STOPWORDS = {normalize_ar(w) for w in _RAW_STOPWORDS if normalize_ar(w)}
SYNONYMS = {normalize_ar(k): normalize_ar(v) for k, v in _RAW_SYNONYMS.items()}
PACK_WORDS = {normalize_ar(w) for w in _PACK_WORDS_RAW}


@lru_cache(maxsize=8192)
def clean_name(name: str) -> str:
    """Normalize product name while preserving digits, sizes, and bundle/pack words (BUG-038, BUG-073, BUG-109)."""
    if not name:
        return ""
    words = normalize_ar(name).split()
    out = []
    for w in words:
        if len(w) <= 1 and not w.isdigit() and w not in _SIZE_TOKENS:
            continue
        if w.startswith("ال") and len(w) >= 4:
            w = w[2:]
        w = SYNONYMS.get(w, w)
        if w in STOPWORDS:
            continue
        out.append(w)
    return " ".join(out)


def extract_numbers_and_pack_signature(name: str) -> tuple:
    """Return (numbers_set, has_pack_word) to prevent cross-matching single vs multi-pack or different models."""
    normed = normalize_ar(name)
    tokens = normed.split()
    nums = set(re.findall(r"\d+(?:\.\d+)?", normed))
    has_pack = any(t in PACK_WORDS for t in tokens) or ("+" in safe(name))
    return nums, has_pack


def extract_taager_image_uuids(obj: dict) -> list:
    """Extract ordered unique media.taager.com UUIDs from either EasyOrders or Taager product dicts (BUG-070)."""
    if not isinstance(obj, dict):
        return []
    urls = []
    for f in ("thumb", "thumbnail", "image", "main_image", "img"):
        v = safe(obj.get(f))
        if v:
            urls.append(v)
    for f in ("images", "media", "product_images"):
        arr = obj.get(f) or []
        if isinstance(arr, list):
            for im in arr:
                if isinstance(im, str) and im:
                    urls.append(im)
                elif isinstance(im, dict):
                    u = safe(im.get("url") or im.get("src"))
                    if u:
                        urls.append(u)
    for v in (obj.get("variants") or []):
        if isinstance(v, dict):
            for f in ("thumbnail", "thumb", "image"):
                u = safe(v.get(f))
                if u:
                    urls.append(u)
            for im in (v.get("images") or []):
                if isinstance(im, str) and im:
                    urls.append(im)
                elif isinstance(im, dict):
                    u = safe(im.get("url") or im.get("src"))
                    if u:
                        urls.append(u)
    seen = set()
    uuids = []
    for u in urls:
        for m in _TG_MEDIA_UUID_RE.findall(u):
            low = m.lower()
            if low not in seen:
                seen.add(low)
                uuids.append(low)
    return uuids


_OTHER_SUPPLIER_FLAGS = (
    "is_engzny_submit_active",
    "is_jamaica_submit_active",
    "is_ecombo_submit_active",
    "is_mosaweq_submit_active",
    "is_alturky_submit_active",
)
_OTHER_SUPPLIER_KEYWORDS = ("angazny", "engzny", "jamaica", "ecombo", "mosaweq", "انجزني", "أنجزني", "جامايكا")


def is_taager_product(prod: dict) -> bool:
    """Strict Taager supplier classifier preventing false positives on Engzny/Jamaica/Local products (BUG-063)."""
    if not isinstance(prod, dict):
        return False

    # Explicit native EasyOrders Taager flag
    if bool(prod.get("is_taager_submit_active")):
        return True

    # Valid Taager SKU pattern in taager_code or sku
    tc = safe(prod.get("taager_code"))
    sku = safe(prod.get("sku"))
    has_valid_tg_sku = bool(
        (tc and _TG_SKU_RE.match(tc.upper())) or (sku and _TG_SKU_RE.match(sku.upper()))
    )
    if has_valid_tg_sku:
        return True

    # Taager media CDN proof
    if extract_taager_image_uuids(prod):
        return True
    thumb = safe(prod.get("thumb")).lower()
    if "taager.com" in thumb:
        return True
    for img in (prod.get("images") or [])[:5]:
        s = safe(img).lower() if isinstance(img, str) else safe(
            img.get("url", "") if isinstance(img, dict) else ""
        ).lower()
        if "taager.com" in s:
            return True

    # If another supplier submit flag is active or taager_code holds non-Taager supplier tag, reject!
    if any(bool(prod.get(flag)) for flag in _OTHER_SUPPLIER_FLAGS):
        return False
    tc_low = tc.lower()
    if tc_low and any(kw in tc_low for kw in _OTHER_SUPPLIER_KEYWORDS):
        return False

    return False


def parse_date(s):
    if not s:
        return None
    try:
        s = s.strip().replace("Z", "+00:00")
        s = re.sub(r"(\.\d{6})\d+", r"\1", s)
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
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
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", str(text))
    text = _TASHKEEL.sub("", text)
    out = []
    for ch in text:
        if ch in _AR2LAT:
            out.append(_AR2LAT[ch])
        elif ch.isascii() and (ch.isalnum() or ch in " -_"):
            out.append(ch.lower())
        elif ch.isspace():
            out.append(" ")
        else:
            out.append(" ")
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
    if slug not in existing:
        return slug
    base = slug
    for i in range(2, 1000):
        cand = f"{base}-{i}"
        if cand not in existing:
            return cand
    h = hashlib.md5(f"{slug}{time.time()}".encode()).hexdigest()[:4]
    return f"{base}-{h}"


# ═══════════════════════════════════════════════════════════════════
# [07] PRICING ENGINE (BUG-003, BUG-069, BUG-104 fixes)
# ═══════════════════════════════════════════════════════════════════
def compute_selling_price(cost, margin_type="fixed", margin_value=100,
                          round_to_9=True, round_step=10):
    """
    Compute selling price from TRUE net_cost (= taager price - profit).
    Never rounds DOWN below target raw_price (fixes BUG-104).
    Supports psychological -9 rounding (EGY) AND step-ceil rounding like nearest 5 SAR/AED (KSA/UAE).
    """
    cost = max(0.0, float(cost or 0))
    if cost <= 0:
        return 0
    mv = max(0.0, float(margin_value or 0))
    if margin_type == "percent":
        raw_price = cost * (1.0 + mv / 100.0)
    else:
        raw_price = cost + mv

    step = max(1, int(round_step or 1))
    if round_to_9 and step > 1:
        # Always pick the smallest (k * step - 1) that is >= raw_price
        k = math.ceil((raw_price + 1.0) / step)
        price = k * step - 1
    elif step > 1:
        # Ceil to nearest step (e.g., nearest 5 SAR/AED)
        price = math.ceil(raw_price / step) * step
    else:
        price = math.ceil(raw_price)

    return max(1, int(round(price)))


def margin_safety_check(cost, current_price, min_margin_pct=15, min_margin_abs=20):
    cost = float(cost or 0)
    current_price = float(current_price or 0)
    if cost <= 0:
        return {"is_safe": False, "reason": "no_cost", "margin_abs": 0.0, "margin_pct": 0.0, "markup_pct": 0.0}
    if current_price <= 0:
        return {"is_safe": False, "reason": "no_price", "margin_abs": 0.0, "margin_pct": 0.0, "markup_pct": 0.0}
    abs_m = current_price - cost
    pct_m = (abs_m / current_price * 100.0) if current_price > 0 else 0.0
    markup_pct = (abs_m / cost * 100.0) if cost > 0 else 0.0
    if abs_m < float(min_margin_abs):
        return {
            "is_safe": False, "reason": "below_abs",
            "margin_abs": round(abs_m, 2), "margin_pct": round(pct_m, 2),
            "markup_pct": round(markup_pct, 2),
        }
    if pct_m < float(min_margin_pct):
        return {
            "is_safe": False, "reason": "below_pct",
            "margin_abs": round(abs_m, 2), "margin_pct": round(pct_m, 2),
            "markup_pct": round(markup_pct, 2),
        }
    return {
        "is_safe": True, "reason": "ok",
        "margin_abs": round(abs_m, 2), "margin_pct": round(pct_m, 2),
        "markup_pct": round(markup_pct, 2),
    }


# ═══════════════════════════════════════════════════════════════════
# [08] FIELD MAPPING
# ═══════════════════════════════════════════════════════════════════
DEFAULT_FIELD_MAP = {
    "identifier": {"label": "الكود التعريفي", "taager_source": "variants[].sku",
                   "easyorders_targets": ["sku", "taager_code"],
                   "primary_target": "sku", "editable": True},
    "name": {"label": "اسم المنتج", "taager_source": "name.ar",
             "easyorders_targets": ["name"], "primary_target": "name", "editable": True},
    "primary_image": {"label": "الصورة الرئيسية", "taager_source": "variants[].thumbnail",
                      "easyorders_targets": ["thumb"], "primary_target": "thumb", "editable": True},
    "all_images": {"label": "كل الصور", "taager_source": "variants[].images",
                   "easyorders_targets": ["images"], "primary_target": "images", "editable": True},
    "availability": {"label": "التوفر", "taager_source": "variants[].availability",
                     "easyorders_targets": ["quantity", "track_stock", "disable_orders_for_no_stock"],
                     "primary_target": "quantity", "editable": False},
    "cost": {"label": "صافي التكلفة", "taager_source": "variants[].price - variants[].profit",
             "easyorders_targets": ["cost_price"], "primary_target": "cost_price", "editable": True},
    "selling_price": {"label": "سعر البيع", "taager_source": "__computed__",
                      "easyorders_targets": ["price", "sale_price"],
                      "primary_target": "price", "editable": True},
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
        e = self.map.get(key)
        return e["primary_target"] if e else None

    def set_primary_target(self, key, new_target):
        e = self.map.get(key)
        if not e or not e.get("editable"):
            return False
        if new_target not in e["easyorders_targets"]:
            return False
        e["primary_target"] = new_target
        return True

    def diff_from_default(self):
        out = {}
        for k, v in self.map.items():
            d = DEFAULT_FIELD_MAP.get(k)
            if d and v.get("primary_target") != d.get("primary_target"):
                out[k] = {"primary_target": v["primary_target"]}
        return out
