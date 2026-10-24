#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=====================================================================
tvs_core.py — الأساسيات، المسارات، السجلات، الدول، النصوص، والتسعير
Modules: [01] Bootstrap -> [08] Field Mapping
=====================================================================
"""

import os, sys, io, re, json, time, threading, subprocess, importlib
import math, hashlib, unicodedata, logging, queue
from logging.handlers import RotatingFileHandler, QueueHandler, QueueListener
from pathlib import Path
from datetime import datetime, timezone
from functools import lru_cache


# ═══════════════════════════════════════════════════════════════════
# [01] BOOTSTRAP
# ═══════════════════════════════════════════════════════════════════
def ensure_packages(packages):
    missing = []
    for imp_name, pip_name in packages:
        try:
            importlib.import_module(imp_name)
        except ImportError:
            missing.append(pip_name)
    if not missing:
        return
    print(f"\n⚠️ Missing packages: {', '.join(missing)}\n📦 Installing...")
    for pkg in missing:
        ok = False
        for cmd in ([sys.executable, "-m", "pip", "install", pkg, "--quiet"],
                    [sys.executable, "-m", "pip", "install", "--user", pkg, "--quiet"]):
            try:
                subprocess.check_call(cmd)
                ok = True
                break
            except Exception:
                pass
        if not ok:
            print(f"❌ Failed: {pkg}")
            sys.exit(1)


ensure_packages([
    ("requests", "requests"),
    ("urllib3", "urllib3"),
    ("rapidfuzz", "rapidfuzz"),
])

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    except Exception:
        pass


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
if not logger.handlers:
    logger.addHandler(queue_handler)
listener = QueueListener(log_queue, _log_handler, respect_handler_level=True)
listener.start()


def write_to_log_file(level, msg):
    try:
        logger.log(getattr(logging, level.upper(), logging.INFO), msg)
    except Exception:
        pass


def shutdown_logging():
    try:
        listener.stop()
    except Exception:
        pass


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
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    if "#" in line:
                        parts = line.split("#", 1)
                        if "=" in parts[0]:
                            line = parts[0].strip()
                    k, v = line.split("=", 1)
                    k = k.strip().upper()
                    v = v.strip().strip('"').strip("'").strip()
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
    if not isinstance(override, dict):
        return base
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
_TG_SKU_RE = re.compile(r"^(EG|SA|AE|KW|QA|OM|BH|JO|IQ|MA)\d{4,}[A-Z0-9]*$", re.IGNORECASE)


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
    text = _NON_WORD.sub(" ", text)
    return _MULTI_SPACE.sub(" ", text).strip().lower()


@lru_cache(maxsize=8192)
def clean_name(name: str) -> str:
    if not name:
        return ""
    words = normalize_ar(name).split()
    out = []
    for w in words:
        if len(w) <= 1:
            continue
        if w.startswith("ال") and len(w) >= 4:
            w = w[2:]
        w = SYNONYMS.get(w, w)
        if w in STOPWORDS:
            continue
        out.append(w)
    return " ".join(out)


@lru_cache(maxsize=4096)
def _is_taager_cached(taager_code, thumb, sku):
    if taager_code:
        return True
    if thumb and "taager.com" in thumb.lower():
        return True
    if sku and _TG_SKU_RE.match(sku.upper()):
        return True
    return False


def is_taager_product(prod: dict) -> bool:
    tc = safe(prod.get("taager_code"))
    thumb = safe(prod.get("thumb")).lower()
    sku = safe(prod.get("sku"))
    if _is_taager_cached(tc, thumb, sku):
        return True
    imgs = prod.get("images") or []
    if isinstance(imgs, list):
        for img in imgs[:3]:
            s = safe(img).lower() if isinstance(img, str) else \
                safe(img.get("url", "") if isinstance(img, dict) else "").lower()
            if "taager.com" in s:
                return True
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
# [07] PRICING ENGINE
# ═══════════════════════════════════════════════════════════════════
def compute_selling_price(cost, margin_type="fixed", margin_value=80, round_to_9=True, round_step=10):
    cost = max(0.0, float(cost or 0))
    if cost <= 0:
        return 0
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
    cost = float(cost or 0)
    current_price = float(current_price or 0)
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

    @staticmethod
    def extract(tg_product: dict, source_path: str):
        if not tg_product or not source_path:
            return None
        if source_path.startswith("variants[]."):
            field = source_path.split(".", 1)[1]
            variants = tg_product.get("variants") or []
            return [v.get(field) for v in variants if isinstance(v, dict)]
        cur = tg_product
        for part in source_path.split("."):
            if isinstance(cur, dict):
                cur = cur.get(part)
            else:
                return None
        return cur