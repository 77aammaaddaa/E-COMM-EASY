#!/usr/bin/env python3
"""
=====================================================================
TVS — Taager EasyOrders Sync (v8.8.0 — Stateless + Adaptive Router)
=====================================================================
المعمار الجديد:
  [ARCH-2] ServerProtectionLimiter — 30 RPM صارم (2s interval)
  [ARCH-3] Stateless Comparison — لا يوجد وراثة قرارات من DB
  [ARCH-5] Adaptive Endpoint Router:
             - كمية فقط → /products/sku/{sku}/quantity
             - مع أعلام   → /products/{id} + payload كامل
  [ARCH-5] Thumb Auto-Fill — من thumb → images[0] → Taager → SKIP
  [ARCH-6] Circuit Breaker — إيقاف بعد 3 أخطاء متتالية
  [ARCH-6] Arabic Error Parser
  [L1] Live Test 1 Item + Retry Failed + CSV Export
  [L2] Pre-Flight Schema Guard
=====================================================================
"""

import os, sys, io, re, json, time, shutil, threading, subprocess, importlib, csv
import unicodedata, sqlite3, logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from datetime import datetime, timezone
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote

# ============================================================
# 1. التثبيت التلقائي
# ============================================================
def ensure_packages(packages):
    missing = []
    for imp_name, pip_name in packages:
        try: importlib.import_module(imp_name)
        except ImportError: missing.append(pip_name)
    if not missing: return
    print(f"\n⚠️ حزم مفقودة: {', '.join(missing)}\n📦 جاري التثبيت...")
    for pkg in missing:
        installed = False
        for attempt in [
            [sys.executable, "-m", "pip", "install", pkg, "--quiet"],
            [sys.executable, "-m", "pip", "install", "--user", pkg, "--quiet"]
        ]:
            try:
                subprocess.check_call(attempt)
                print(f"✅ {pkg}"); installed = True; break
            except Exception: pass
        if not installed:
            print(f"❌ فشل: {pkg}"); sys.exit(1)

ensure_packages([
    ("requests", "requests"), ("urllib3", "urllib3"),
    ("customtkinter", "customtkinter"), ("rapidfuzz", "rapidfuzz")
])

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from rapidfuzz import fuzz

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try: sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    except Exception: pass

# ============================================================
# 2. المسارات
# ============================================================
BASE_DIR     = Path(__file__).parent.resolve()
DATA_DIR     = BASE_DIR / "data"
CACHE_DIR    = DATA_DIR / "cache"
REPORTS_DIR  = BASE_DIR / "reports"
BACKUPS_DIR  = BASE_DIR / "backups"
LOGS_DIR     = BASE_DIR / "logs"
CONFIG_FILE  = BASE_DIR / "tvs_config.json"
DB_PATH      = DATA_DIR / "state.db"

for d in [DATA_DIR, CACHE_DIR, REPORTS_DIR, BACKUPS_DIR, LOGS_DIR]:
    d.mkdir(parents=True, exist_ok=True)

_file_handler = RotatingFileHandler(
    LOGS_DIR / f"tvs_{datetime.now(timezone.utc).strftime('%Y%m%d')}.log",
    maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8", delay=True
)
_file_handler.setFormatter(logging.Formatter("[%(asctime)s] [%(levelname)-7s] %(message)s", "%Y-%m-%d %H:%M:%S"))
logger = logging.getLogger("TVS"); logger.setLevel(logging.INFO)
if not logger.handlers: logger.addHandler(_file_handler)

def write_to_log_file(level, msg):
    try: logger.log(getattr(logging, level.upper(), logging.INFO), msg)
    except Exception: pass

# ============================================================
# 3. .env و API
# ============================================================
def load_env():
    for env_file in [BASE_DIR / ".env", BASE_DIR.parent / ".env"]:
        if env_file.exists():
            try:
                for line in env_file.read_text(encoding="utf-8-sig").splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line: continue
                    k, v = line.split("=", 1)
                    os.environ[k.strip()] = v.strip()
                return
            except Exception: pass
load_env()

EO_KEY = os.getenv("EASYORDERS_API_KEY", "")
TG_KEY = os.getenv("TAAGER_API_KEY", "")
EO_BASE = "https://api.easy-orders.net/api/v1/external-apps"
TG_BASE = "https://public.api.taager.com/v0"

EO_HEADERS = {
    "Api-Key": EO_KEY, "Accept": "application/json",
    "Content-Type": "application/json",
    "Accept-Encoding": "gzip, deflate",
    "User-Agent": "TVS/8.8.0"
}
TG_HEADERS = {
    "x-api-key": TG_KEY, "accept": "application/json",
    "Accept-Encoding": "gzip, deflate",
    "User-Agent": "TVS/8.8.0"
}

SESSION = requests.Session()
SESSION.mount("https://", HTTPAdapter(
    pool_connections=25, pool_maxsize=25,
    max_retries=Retry(total=2, backoff_factor=1.5,
                      status_forcelist=[500, 502, 503, 504],
                      respect_retry_after_header=True)
))

EO_FIELDS = ",".join([
    "id", "name", "sku", "taager_code", "quantity",
    "track_stock", "disable_orders_for_no_stock",
    "hidden", "price", "sale_price", "slug", "description",
    "thumb", "images", "created_at",
])
TG_AVAILABLE_VALUES = {"available", "available_with_low_qty", "in_stock", "true", "1"}

DEFAULT_CONFIG = {
    "use_sku_exact": True,
    "use_sku_signature": True,
    "use_name_exact": True,
    "use_name_fuzzy": True,
    "name_fuzzy_min": 0.85,
    "min_confidence": 0.85,
    "archive_age_days": 365,
    "country": "EGY",
    "default_restore_qty": 50,
    "learned_fields": [],
    "max_rpm": 30,
    "circuit_breaker_threshold": 3,
}

# ============================================================
# 4. [ARCH-2] ServerProtectionLimiter — 30 RPM صارم
# ============================================================
class ServerProtectionLimiter:
    """
    يضمن عدم تجاوز 30 طلباً في الدقيقة.
    الفاصل الأدنى: 2.0 ثانية (60/30).
    """
    def __init__(self, max_per_minute=30):
        self.interval = 60.0 / float(max_per_minute)
        self.last_request_time = 0.0
        self.lock = threading.Lock()

    def acquire(self):
        with self.lock:
            now = time.monotonic()
            elapsed = now - self.last_request_time
            if elapsed < self.interval:
                time.sleep(self.interval - elapsed)
            self.last_request_time = time.monotonic()

    def penalize(self, wait_seconds):
        with self.lock:
            self.last_request_time = time.monotonic() + max(0.0, wait_seconds)

EO_LIMITER = ServerProtectionLimiter(max_per_minute=30)
TG_LIMITER = ServerProtectionLimiter(max_per_minute=30)

# ============================================================
# 5. النصوص و Origin Gate
# ============================================================
STOPWORDS = {
    "عرض", "قطعتين", "ثلاث", "قطع", "طقم", "مجموعة", "باكيدج", "باقة", "الأصلي",
    "أصلي", "تريند", "شحن", "مجاني", "كواليتي", "عالي", "خصم", "جديد", "حصري",
    "مجانا", "احترافي", "متطور", "حديث", "من", "في", "على", "مع", "ال", "و", "أو",
    "the", "and", "of", "for", "with"
}
SYNONYMS = {
    "كوتشي": "حذاء", "شوز": "حذاء", "جزمة": "حذاء", "سنيكرز": "حذاء",
    "شنطة": "حقيبة", "حقيبه": "حقيبة", "موبايل": "هاتف", "جوال": "هاتف",
    "محمول": "هاتف", "سويتشرت": "سويتشيرت", "بنطلون": "بنطال"
}
_TASHKEEL = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED]")
TG_SKU_REGEX = re.compile(r"^EG\d{4,}[A-Z0-9]*$", re.IGNORECASE)

def safe(v): return "" if v is None else str(v).strip()
def norm_sku(s): return safe(s).lower()

def normalize_ar(text):
    if not text: return ""
    text = unicodedata.normalize("NFKC", str(text))
    text = _TASHKEEL.sub("", text)
    text = re.sub(r"[أإآٱ]", "ا", text)
    text = re.sub(r"ة", "ه", text)
    text = re.sub(r"ى", "ي", text)
    text = re.sub(r"ـ+", "", text)
    text = re.sub(r"[^\w\s\u0600-\u06FF]", " ", text)
    return re.sub(r"\s+", " ", text).strip().lower()

def clean_name(name):
    if not name: return ""
    words = normalize_ar(name).split()
    cleaned = []
    for w in words:
        if len(w) <= 1: continue
        if w.startswith("ال") and len(w) >= 4: w = w[2:]
        w = SYNONYMS.get(w, w)
        if w in STOPWORDS: continue
        cleaned.append(w)
    return " ".join(cleaned)

def is_taager_product(prod):
    tg_code = safe(prod.get("taager_code"))
    if tg_code and len(tg_code) >= 4: return True
    thumb = safe(prod.get("thumb")).lower()
    if "taager.com" in thumb: return True
    imgs = prod.get("images") or []
    if isinstance(imgs, list):
        for img in imgs[:4]:
            if "taager.com" in safe(img).lower(): return True
    sku = safe(prod.get("sku")).upper()
    if TG_SKU_REGEX.match(sku): return True
    return False

def parse_date(s):
    if not s: return None
    try:
        s = s.strip().replace("Z", "+00:00")
        s = re.sub(r"(\.\d{6})\d+", r"\1", s)
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception: return None

def days_since(dt):
    return None if dt is None else (datetime.now(timezone.utc) - dt).days

# ============================================================
# 6. قاعدة البيانات (فقط للسجل التاريخي — لا تصنيف)
# ============================================================
class StateDB:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30.0)
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA busy_timeout = 30000")
        with self.lock:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS history (
                    hid INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_id TEXT, action TEXT,
                    old_qty INTEGER, new_qty INTEGER,
                    result TEXT, ts TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_history_pid ON history(product_id);
            """)
            self.conn.commit()

    def log_history(self, pid, action, old_qty, new_qty, result):
        with self.lock:
            try:
                self.conn.execute(
                    "INSERT INTO history (product_id, action, old_qty, new_qty, result, ts) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (pid, action, old_qty, new_qty, result, datetime.now(timezone.utc).isoformat()))
            except Exception: pass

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

# ============================================================
# 7. Config & Backup
# ============================================================
def load_config():
    if CONFIG_FILE.exists():
        try:
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            return {**DEFAULT_CONFIG, **cfg}
        except Exception: pass
    return DEFAULT_CONFIG.copy()

def save_config(cfg):
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CONFIG_FILE)

def create_backup(label="manual"):
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    bdir = BACKUPS_DIR / f"{label}_{ts}"
    bdir.mkdir(exist_ok=True)
    src = Path(__file__)
    shutil.copy2(src, bdir / src.name)
    if CONFIG_FILE.exists(): shutil.copy2(CONFIG_FILE, bdir / CONFIG_FILE.name)
    if DB_PATH.exists():
        DB.checkpoint(); shutil.copy2(DB_PATH, bdir / DB_PATH.name)
    write_to_log_file("INFO", f"Backup: {bdir.name}")
    return bdir

def list_backups():
    if not BACKUPS_DIR.exists(): return []
    return [d for d in sorted(BACKUPS_DIR.iterdir(), reverse=True) if d.is_dir()]

# ============================================================
# 8. [ARCH-6] API Error Parser (يدعم العربية)
# ============================================================
class APIErrorParser:
    VALIDATION_PATTERN = re.compile(
        r"Key:\s*'[\w]+\.(\w+)'\s*Error:Field validation for\s*'(\w+)'",
        re.IGNORECASE)

    ARABIC_PATTERNS = {
        "يجب وضع صورة": ["thumb", "images"],
        "الصورة مطلوبة": ["thumb"],
        "يجب وضع اسم":  ["name"],
        "الاسم مطلوب":   ["name"],
        "يجب وضع سعر":  ["price"],
        "السعر مطلوب":   ["price"],
        "الرابط الدائم": ["slug"],
        "slug مطلوب":    ["slug"],
    }

    @classmethod
    def parse_missing_fields(cls, body):
        if not body: return []
        go = list(set(m[0] for m in cls.VALIDATION_PATTERN.findall(body)))
        ar = []
        for msg, fields in cls.ARABIC_PATTERNS.items():
            if msg in body: ar.extend(fields)
        return list(set(go + ar))

    @classmethod
    def classify(cls, status_code, body):
        if status_code == 200: return "OK"
        if status_code == 401: return "AUTH_INVALID_KEY"
        if status_code == 403: return "AUTH_NO_PERMISSION"
        if status_code == 404: return "NOT_FOUND"
        if status_code == 429: return "RATE_LIMIT"
        if status_code == -1:  return "NETWORK_ERROR"
        if status_code == 400:
            missing = cls.parse_missing_fields(body or "")
            if missing:
                return f"VALIDATION_MISSING:{','.join(sorted(missing))}"
            return "VALIDATION_UNKNOWN"
        if 500 <= status_code < 600: return "SERVER_ERROR"
        return f"HTTP_{status_code}"

    @classmethod
    def humanize(cls, category):
        mapping = {
            "OK": "✅ نجح",
            "AUTH_INVALID_KEY": "🔑 مفتاح API خاطئ",
            "AUTH_NO_PERMISSION": "🚫 صلاحيات ناقصة (products:update)",
            "NOT_FOUND": "❓ المنتج غير موجود",
            "RATE_LIMIT": "⏱️ تجاوز حد الطلبات",
            "NETWORK_ERROR": "🌐 خطأ شبكة",
            "SERVER_ERROR": "💥 خطأ سيرفر EasyOrders",
            "VALIDATION_UNKNOWN": "⚠️ Validation غير معروف",
            "MISSING_THUMB": "🖼️ لا توجد صورة للمنتج",
            "SKIPPED_PREFLIGHT": "⏭️ تخطي استباقي",
            "CIRCUIT_BREAK": "🛑 قاطع الدائرة",
        }
        if category.startswith("VALIDATION_MISSING:"):
            return f"📋 حقول مفقودة: {category.split(':', 1)[1]}"
        return mapping.get(category, category)

# ============================================================
# 9. [ARCH-5] Thumb Resolver — من EO أو Taager
# ============================================================
def resolve_thumb(product, tg_by_sku=None):
    """
    يعيد أفضل رابط صورة متاح:
      1. thumb من EasyOrders
      2. images[0] من EasyOrders
      3. image/thumb من Taager cache
      4. "" → يعني لا صورة
    """
    thumb = safe(product.get("thumb"))
    if thumb: return thumb

    imgs = product.get("images") or []
    if isinstance(imgs, list):
        for img in imgs:
            s = safe(img)
            if s: return s

    # من Taager
    if tg_by_sku:
        key = norm_sku(product.get("sku") or product.get("taager_code"))
        entry = tg_by_sku.get(key)
        if entry:
            for f in ("image", "thumb", "thumbnail", "img"):
                v = safe(entry.get(f))
                if v: return v
    return ""

# ============================================================
# 10. [ARCH-5] PayloadBuilder
# ============================================================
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

    def build_full(self, product, action_key, target_qty, tg_by_sku=None):
        """يبني payload كامل للمسار الثقيل /products/{id}."""
        thumb = resolve_thumb(product, tg_by_sku)
        images = product.get("images") or []
        if not images and thumb: images = [thumb]

        payload = {
            "name":  safe(product.get("name")),
            "thumb": thumb,
            "images": images,
        }

        for f in ("price", "sale_price", "slug", "description"):
            v = product.get(f)
            if v not in (None, ""):
                payload[f] = v

        for field in self.required:
            fl = field.lower()
            if fl in payload: continue
            if fl == "price": payload["price"] = product.get("price", 0) or 0
            elif fl == "slug": payload["slug"] = safe(product.get("slug"))
            elif fl == "thumb": payload["thumb"] = thumb

        if target_qty is not None:
            payload["quantity"] = int(target_qty)

        flags = self._flags_for(action_key)
        payload.update(flags)

        if action_key == "archive":
            payload["quantity"] = 0
            payload["hidden"] = True
        elif action_key == "unarchive":
            payload["hidden"] = False

        return payload

    def build_stock(self, target_qty):
        """يبني payload خفيف للمسار السريع /products/sku/{sku}/quantity."""
        return {"quantity": int(target_qty or 0)}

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

# ============================================================
# 11. [ARCH-5] Adaptive Endpoint Router
# ============================================================
# الإجراءات التي لا تلمس الأعلام → stock endpoint
STOCK_ONLY_ACTIONS = set()  # لا يوجد حالياً، الكل يحتاج product إلا لو أضفنا "quantity_only"
# الإجراءات التي تحتاج product endpoint (لأنها تعدل الأعلام)
FULL_ENDPOINT_ACTIONS = {"zero", "restore", "enable_track", "disable_track", "archive", "unarchive"}

# ============================================================
# 12. [ARCH-6 + L1] Diagnostic Collector
# ============================================================
class DiagnosticCollector:
    def __init__(self):
        self.lock = threading.Lock()
        self.total = 0
        self.success = 0
        self.failed = 0
        self.skipped = 0
        self.errors = Counter()
        self.error_samples = {}
        self.learned_fields = []
        self.action_key = ""
        self.duration = 0.0
        self.circuit_broken = False
        self.timestamp = datetime.now(timezone.utc).isoformat()

    def add(self, status, category, name="", body=""):
        with self.lock:
            self.total += 1
            if status == "ok": self.success += 1
            elif status == "skip": self.skipped += 1
            else:
                self.failed += 1
                self.errors[category] += 1
                samples = self.error_samples.setdefault(category, [])
                if len(samples) < 5:
                    samples.append((name[:60], body[:250] if body else ""))

    def add_learned(self, fields):
        with self.lock:
            for f in fields:
                if f not in self.learned_fields:
                    self.learned_fields.append(f)

    def get_summary(self):
        with self.lock:
            return {
                "timestamp": self.timestamp,
                "action_key": self.action_key,
                "duration": self.duration,
                "total": self.total,
                "success": self.success,
                "failed": self.failed,
                "skipped": self.skipped,
                "errors": dict(self.errors),
                "error_samples": {k: list(v) for k, v in self.error_samples.items()},
                "learned_fields": list(self.learned_fields),
                "circuit_broken": self.circuit_broken,
            }

# ============================================================
# 13. HTTP Helpers
# ============================================================
def _safe_body(r, max_len=400):
    try: return (r.text or "")[:max_len]
    except Exception: return ""

def _parse_retry_after(r, default=10):
    try:
        v = r.headers.get("Retry-After")
        if v is None: return default
        return max(1, int(float(v)))
    except Exception: return default

# ============================================================
# 14. Pulls
# ============================================================
def fetch_page(url, headers, params, limiter=None):
    if limiter: limiter.acquire()
    try:
        r = SESSION.get(url, headers=headers, params=params, timeout=(5.0, 15.0))
        if r.status_code == 200:
            if not r.content or not r.content.strip(): return None
            return r.json()
        elif r.status_code == 429:
            wait = _parse_retry_after(r)
            if limiter: limiter.penalize(wait)
            time.sleep(wait)
        return None
    except Exception: return None

def pull_easyorders(progress=None):
    if not EO_KEY: return None, "EASYORDERS_API_KEY missing"
    all_products, seen_ids = [], set()
    page = 1
    while page <= 100:
        params = {"limit": 100, "page": page, "fields": EO_FIELDS}
        data = fetch_page(f"{EO_BASE}/products", EO_HEADERS, params, limiter=None)
        if not data: break
        items = data if isinstance(data, list) else data.get("data", [])
        if not items: break
        for p in items:
            pid = p.get("id")
            if pid and pid not in seen_ids:
                seen_ids.add(pid); all_products.append(p)
        if progress: progress(f"EO page {page} — total {len(all_products)}")
        page += 1
    return all_products, None

def pull_taager(country="EGY", progress=None):
    if not TG_KEY: return None, None, 0, "TAAGER_API_KEY missing"
    first = fetch_page(f"{TG_BASE}/products", TG_HEADERS,
                       {"country": country, "pageSize": 50, "page": 1})
    if not first: return None, None, 0, "Failed to connect to Taager"

    try: total = int(first.get("count", 0) or 0)
    except Exception: total = 0
    all_products = list(first.get("products", []) or [])
    pages_needed = (total + 49) // 50 if total > 0 else 1

    with ThreadPoolExecutor(max_workers=6) as ex:
        futures = {ex.submit(fetch_page, f"{TG_BASE}/products", TG_HEADERS,
                             {"country": country, "pageSize": 50, "page": p}, TG_LIMITER): p
                   for p in range(2, pages_needed + 1)}
        for fut in as_completed(futures):
            res = fut.result()
            if res and isinstance(res.get("products"), list):
                all_products.extend(res["products"])
            if progress: progress(f"Taager page {futures[fut]}/{pages_needed}")

    by_sku, by_name = {}, {}
    for prod in all_products:
        if not isinstance(prod, dict): continue
        name_obj = prod.get("name")
        pname = name_obj.get("ar") if isinstance(name_obj, dict) else name_obj
        if not pname and isinstance(name_obj, dict): pname = name_obj.get("en")

        # [ARCH-5] استخراج صورة من Taager
        tg_image = ""
        for f in ("image", "thumb", "thumbnail", "main_image", "img"):
            v = safe(prod.get(f))
            if v: tg_image = v; break
        if not tg_image:
            for f in ("images", "product_images"):
                imgs = prod.get(f) or []
                if isinstance(imgs, list) and imgs:
                    tg_image = safe(imgs[0]); break

        any_avail = False
        for v in prod.get("variants", []):
            sku = v.get("sku")
            if not sku: continue
            is_av = str(v.get("availability", "")).lower() in TG_AVAILABLE_VALUES
            if is_av: any_avail = True
            key = norm_sku(sku)
            if key not in by_sku or (is_av and not by_sku[key]["available"]):
                by_sku[key] = {
                    "raw_sku": sku, "available": is_av, "name_ar": pname,
                    "image": tg_image,
                }

        if pname:
            nk = clean_name(pname)
            if nk and (nk not in by_name or (any_avail and not by_name[nk]["available"])):
                by_name[nk] = {"available": any_avail, "name_ar": pname, "image": tg_image}

    return by_sku, by_name, total, None

# ============================================================
# 15. Matching
# ============================================================
def match_product(product, tg_by_sku, tg_by_name, inverted_index, cfg, is_tg):
    sku = norm_sku(product.get("sku"))
    tg_code = norm_sku(product.get("taager_code"))
    name = safe(product.get("name"))

    if cfg.get("use_sku_exact", True):
        for c in [sku, tg_code]:
            if c and c in tg_by_sku:
                return {"found": True, "confidence": 1.0, "match_type": "sku_exact",
                        "entry": tg_by_sku[c], "details": f"SKU={c}"}

    if cfg.get("use_sku_signature", True) and is_tg:
        for c in [sku, tg_code]:
            if c and len(c) >= 14:
                pre, suf = c[:8], c[-6:]
                for rk, rv in tg_by_sku.items():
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
            cands = s if cands is None else (cands & s)
        if not cands:
            for t in tokens:
                cands = (cands or set()) | inverted_index.get(t, set())
        best_s, best_c = 0, None
        if cands:
            for c in cands:
                score = fuzz.token_sort_ratio(clean_n, c)
                if score > best_s: best_s, best_c = score, c
            if best_c and best_s >= min_j:
                conf = min(0.99, (best_s / 100.0) * 0.98)
                if conf >= float(cfg.get("min_confidence", 0.85)):
                    return {"found": True, "confidence": conf,
                            "match_type": f"name_fuzzy_{int(best_s)}%",
                            "entry": tg_by_name[best_c],
                            "details": f"'{name[:30]}' ≈ '{best_c[:30]}'"}
    return {"found": False, "confidence": 0.0, "match_type": "no_match",
            "entry": None, "details": ""}

# ============================================================
# 16. [ARCH-3] Stateless Comparison — لا DB lookups
# ============================================================
def run_comparison(eo_products, tg_by_sku, tg_by_name, cfg, stop_check=None, progress=None):
    """
    مقارنة لحظية عابرة — لا تعتمد على أي حالة سابقة.
    كل تصنيف يُبنى حصرياً من بيانات هذه الجلسة.
    """
    buckets = {"skip": [], "zero": [], "restore": [], "archive": [], "review": []}
    match_stats = Counter()
    archive_days = int(cfg.get("archive_age_days", 365))

    inverted_index = defaultdict(set)
    for nk in tg_by_name:
        for tok in nk.split():
            inverted_index[tok].add(nk)

    def eval_prod(p):
        is_tg = is_taager_product(p)
        m = match_product(p, tg_by_sku, tg_by_name, inverted_index, cfg, is_tg)
        return p, m, is_tg

    with ThreadPoolExecutor(max_workers=6) as ex:
        futures = [ex.submit(eval_prod, p) for p in eo_products]
        for i, fut in enumerate(as_completed(futures), 1):
            if stop_check and stop_check(): break
            p, m, is_tg = fut.result()
            match_stats[m["match_type"]] += 1

            sku = safe(p.get("sku") or p.get("taager_code"))
            name = safe(p.get("name")) or "?"
            pid = p.get("id")
            eo_qty = int(p.get("quantity") or 0)
            eo_track = bool(p.get("track_stock", False))
            eo_disable = bool(p.get("disable_orders_for_no_stock", False))

            # ═══════ تصنيف لحظي بدون DB ═══════
            if m["found"]:
                is_available = m["entry"].get("available", False)
                if is_available:
                    # Taager متوفر → الهدف: q>0, track=T, disable=F
                    if eo_qty == 0 or eo_disable or not eo_track:
                        bucket, reason = "restore", "available_needs_activation"
                    else:
                        bucket, reason = "skip", "already_active"
                else:
                    # Taager غير متوفر → الهدف: q=0, track=T, disable=T
                    if eo_qty == 0 and eo_track and eo_disable:
                        bucket, reason = "skip", "already_properly_zeroed"
                    else:
                        bucket, reason = "zero", "out_of_stock_needs_zeroing"
            else:
                if not is_tg:
                    bucket, reason = "review", "local_protected_product"
                else:
                    dt = parse_date(safe(p.get("created_at")))
                    age = days_since(dt)
                    if age and age >= archive_days:
                        bucket, reason = "archive", f"taager_orphan_{age}d"
                    else:
                        bucket, reason = "review", "taager_not_in_current_feed"

            # [ARCH-5] resolve thumb مسبقاً (سيساعد Pre-Flight Guard)
            resolved_thumb = resolve_thumb(p, tg_by_sku)

            record = {
                "id": pid, "name": name, "sku": sku, "quantity": eo_qty,
                "track_stock": eo_track, "disable_orders": eo_disable,
                "created_at": safe(p.get("created_at")),
                "match_type": m["match_type"],
                "confidence": round(m["confidence"], 3),
                "match_details": m["details"], "reason": reason,
                "taager_available": m["entry"]["available"] if m["entry"] else None,
                "resolved_thumb": resolved_thumb,
                "_raw": p,
            }
            buckets[bucket].append(record)
            if progress and i % 250 == 0: progress(f"Compared {i}/{len(eo_products)}...")

    return buckets, match_stats

# ============================================================
# 17. Actions
# ============================================================
ACTIONS = {
    "zero":          {"label": "🔴 Zero Stock",       "quantity_target": 0},
    "restore":       {"label": "🟢 Restore + Activate","quantity_target": None},
    "enable_track":  {"label": "⚙️ Enable Track",      "quantity_target": None},
    "disable_track": {"label": "⚠️ Disable Track",     "quantity_target": None},
    "archive":       {"label": "📦 Archive",           "quantity_target": 0},
    "unarchive":     {"label": "👁️ Unarchive",         "quantity_target": None},
}

# ============================================================
# 18. [ARCH-5,6, L2] Smart Patcher مع Adaptive Router + Pre-Flight + Auto-Learn
# ============================================================
class SmartPatcher:
    def __init__(self, builder):
        self.builder = builder

    def _do_patch(self, url, payload):
        EO_LIMITER.acquire()
        try:
            r = SESSION.patch(url, headers=EO_HEADERS, json=payload, timeout=20)
            body = _safe_body(r, 400)
            if r.status_code == 429:
                wait = _parse_retry_after(r)
                EO_LIMITER.penalize(wait)
                return {"ok": False, "status": 429,
                        "body": f"Rate-limited (waited {wait}s)",
                        "category": "RATE_LIMIT"}
            return {"ok": 200 <= r.status_code < 300,
                    "status": r.status_code, "body": body,
                    "category": APIErrorParser.classify(r.status_code, body)}
        except requests.RequestException as e:
            return {"ok": False, "status": -1,
                    "body": str(e)[:400], "category": "NETWORK_ERROR"}

    def patch(self, product, sku, target_qty, action_key, tg_by_sku=None):
        """
        [ARCH-5] Adaptive Router:
          - إذا الإجراء يحتاج أعلام → /products/{id} + payload كامل
          - إذا لا يحتاج → /products/sku/{sku}/quantity (إن SKU متاح)
        [L2] Pre-Flight Guard:
          - إذا لا توجد صورة ولم نكن نستطيع جلبها → MISSING_THUMB (skip)
        [ARCH-6] Auto-Learn: عند 400 → تعلّم → إعادة محاولة
        """
        pid = product.get("id")

        # ═══════ Pre-Flight Guard ═══════
        if action_key in FULL_ENDPOINT_ACTIONS:
            thumb = resolve_thumb(product, tg_by_sku)
            if not thumb:
                return {"ok": False, "status": 0,
                        "body": "لا توجد صورة متاحة للمنتج (EasyOrders أو Taager)",
                        "category": "MISSING_THUMB"}

        # ═══════ المسار السريع: stock endpoint ═══════
        if action_key in STOCK_ONLY_ACTIONS and sku and target_qty is not None:
            url = f"{EO_BASE}/products/sku/{quote(str(sku), safe='')}/quantity"
            payload = self.builder.build_stock(target_qty)
            return self._do_patch(url, payload)

        # ═══════ المسار الكامل: product endpoint ═══════
        url = f"{EO_BASE}/products/{pid}"
        payload = self.builder.build_full(product, action_key, target_qty, tg_by_sku)

        # فحص ما قبل الإرسال: name إجباري
        if not safe(payload.get("name")):
            return {"ok": False, "status": 0, "body": "المنتج بلا اسم",
                    "category": "SKIPPED_PREFLIGHT"}

        # محاولة 1
        result = self._do_patch(url, payload)
        if result["ok"]: return result

        # محاولة 2 (Auto-Retry) عند 400 validation
        if result["status"] == 400:
            missing = APIErrorParser.parse_missing_fields(result["body"])
            if missing:
                newly = self.builder.learn(missing)
                if newly:
                    write_to_log_file("INFO", f"Learned: {newly}")
                # إعادة بناء مع الحقول الجديدة
                payload2 = self.builder.build_full(product, action_key, target_qty, tg_by_sku)
                result2 = self._do_patch(url, payload2)
                if result2["ok"]:
                    result2["learned"] = newly
                    result2["body"] = (result2["body"] or "") + f" [learned:{','.join(newly)}]"
                    return result2
                result2["learned"] = newly
                result = result2

        # Fallback: stock endpoint (لتصفير فقط)
        if (not result["ok"] and action_key in ("zero", "archive")
            and target_qty == 0 and sku):
            url2 = f"{EO_BASE}/products/sku/{quote(str(sku), safe='')}/quantity"
            r2 = self._do_patch(url2, {"quantity": 0})
            if r2["ok"]:
                r2["body"] = (r2["body"] or "") + " [stock-fallback]"
                r2["category"] = "OK"
                return r2

        return result

# ============================================================
# 19. GUI
# ============================================================
import customtkinter as ctk
from tkinter import ttk, messagebox

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")


class DiagnosticWindow(ctk.CTkToplevel):
    def __init__(self, parent, summary):
        super().__init__(parent)
        self.title("🔬 Diagnostic Report — v8.8.0")
        self.geometry("950x720")
        self.summary = summary

        head = ctk.CTkFrame(self, fg_color="#1a1a2e", height=60)
        head.pack(fill="x", padx=10, pady=(10, 5)); head.pack_propagate(False)
        ctk.CTkLabel(head, text="🔬 Diagnostic Report",
                     font=ctk.CTkFont(size=20, weight="bold")).pack(side="left", padx=20, pady=15)
        ctk.CTkLabel(head,
                     text=f"Action: {summary.get('action_key','?')} | "
                          f"Duration: {summary.get('duration',0):.1f}s",
                     font=ctk.CTkFont(size=12), text_color="#8ab4f8"
                     ).pack(side="right", padx=20, pady=15)

        kpi = ctk.CTkFrame(self, fg_color="transparent")
        kpi.pack(fill="x", padx=10, pady=5)
        for lbl, val, col in [("Total", summary.get("total",0), "#c0c0c0"),
                              ("Success", summary.get("success",0), "#4ade80"),
                              ("Failed", summary.get("failed",0), "#f87171"),
                              ("Skipped", summary.get("skipped",0), "#fbbf24")]:
            c = ctk.CTkFrame(kpi); c.pack(side="left", padx=4, expand=True, fill="x")
            ctk.CTkLabel(c, text=str(val), font=ctk.CTkFont(size=26, weight="bold"),
                         text_color=col).pack(pady=(6, 2))
            ctk.CTkLabel(c, text=lbl, font=ctk.CTkFont(size=11)).pack(pady=(0, 6))

        if summary.get("circuit_broken"):
            cb = ctk.CTkFrame(self, fg_color="#4a1a1a")
            cb.pack(fill="x", padx=10, pady=5)
            ctk.CTkLabel(cb, text="🛑 Circuit Breaker: تم إيقاف التنفيذ بعد 3 أخطاء متتالية",
                         font=ctk.CTkFont(size=13, weight="bold"),
                         text_color="#f87171").pack(padx=15, pady=10)

        learned = summary.get("learned_fields", [])
        lf = ctk.CTkFrame(self, fg_color="#0d2818" if learned else "#1a1a2e")
        lf.pack(fill="x", padx=10, pady=5)
        ctk.CTkLabel(lf, text="🧠 Learned Fields (هذا التشغيل):",
                     font=ctk.CTkFont(size=13, weight="bold"),
                     text_color="#4ade80").pack(anchor="w", padx=15, pady=(8, 2))
        ctk.CTkLabel(lf, text=", ".join(learned) if learned else "لا شيء جديد",
                     font=ctk.CTkFont(size=12)).pack(anchor="w", padx=15, pady=(0, 8))

        err = ctk.CTkFrame(self); err.pack(fill="both", expand=True, padx=10, pady=5)
        ctk.CTkLabel(err, text="📊 Error Breakdown",
                     font=ctk.CTkFont(size=14, weight="bold")
                     ).pack(anchor="w", padx=15, pady=(10, 5))

        errors = summary.get("errors", {})
        samples = summary.get("error_samples", {})
        if not errors:
            ctk.CTkLabel(err, text="✅ لا أخطاء!",
                         font=ctk.CTkFont(size=14), text_color="#4ade80"
                         ).pack(pady=20)
        else:
            for cat, cnt in sorted(errors.items(), key=lambda x: -x[1]):
                row = ctk.CTkFrame(err, fg_color="#2b1a1a")
                row.pack(fill="x", padx=15, pady=3)
                ctk.CTkLabel(row,
                             text=f"  × {cnt}  —  {APIErrorParser.humanize(cat)}",
                             font=ctk.CTkFont(size=12, weight="bold"),
                             text_color="#f87171").pack(anchor="w", padx=10, pady=(6, 2))
                for nm, body in samples.get(cat, [])[:3]:
                    sr = ctk.CTkFrame(row, fg_color="#1a0d0d"); sr.pack(fill="x", padx=25, pady=1)
                    ctk.CTkLabel(sr, text=f"• {nm}", font=ctk.CTkFont(size=10),
                                 text_color="#c0c0c0").pack(anchor="w", padx=8, pady=(2, 0))
                    if body:
                        ctk.CTkLabel(sr, text=f"   {body[:120]}",
                                     font=ctk.CTkFont(size=9), text_color="#888"
                                     ).pack(anchor="w", padx=8, pady=(0, 4))

        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.pack(fill="x", padx=10, pady=(5, 10))
        ctk.CTkButton(btns, text="📋 نسخ", width=100,
                      command=self._copy).pack(side="left", padx=5)
        ctk.CTkButton(btns, text="💾 حفظ JSON", width=130,
                      command=self._save).pack(side="left", padx=5)
        ctk.CTkButton(btns, text="إغلاق", width=100, fg_color="#6c757d",
                      command=self.destroy).pack(side="right", padx=5)

    def _copy(self):
        try:
            self.clipboard_clear()
            self.clipboard_append(json.dumps(self.summary, ensure_ascii=False, indent=2))
            messagebox.showinfo("Copied", "Report copied", parent=self)
        except Exception: pass

    def _save(self):
        try:
            ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            p = REPORTS_DIR / f"diagnostic_{ts}.json"
            p.write_text(json.dumps(self.summary, ensure_ascii=False, indent=2), encoding="utf-8")
            messagebox.showinfo("Saved", f"Saved:\n{p}", parent=self)
        except Exception as e:
            messagebox.showerror("Error", str(e), parent=self)


class TVSApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("TVS v8.8.0 — Adaptive Sync Engine")
        self.geometry("1500x950")
        self.minsize(1200, 800)

        self.eo_products = []
        self.tg_by_sku, self.tg_by_name = {}, {}
        self.results = None
        self.match_stats = Counter()
        self.cfg = load_config()
        self.all_items = []
        self.action_running = False
        self.stop_requested = False
        self.last_summary = None
        self.failed_items = []   # [L1] للاحتفاظ بالفاشلين

        self.builder = PayloadBuilder(learned_fields=self.cfg.get("learned_fields", []))
        self.patcher = SmartPatcher(self.builder)

        self._build_ui()

        self.log(f"TVS v8.8.0 started at {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
        self.log(f"Base: {BASE_DIR}")
        if EO_KEY: self.log("EasyOrders key: Loaded", "success")
        else: self.log("EasyOrders key: MISSING", "error")
        if TG_KEY: self.log("Taager key: Loaded", "success")
        else: self.log("Taager key: MISSING", "error")
        learned = self.builder.get_learned()
        if learned: self.log(f"🧠 Learned: {', '.join(learned)}")

    # --- Logging ---
    def log(self, msg, kind="info"):
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
        tag = {"info": "INFO", "success": "OK  ", "warning": "WARN", "error": "ERR "}.get(kind, "INFO")
        line = f"[{ts}] [{tag}] {msg}"
        write_to_log_file(tag.strip(), msg)
        try: self.after(0, self._append_log_line, line, kind)
        except Exception: pass

    def _append_log_line(self, line, kind):
        if not hasattr(self, "log_box"): return
        colors = {"info": "#c0c0c0", "success": "#4ade80",
                  "warning": "#fbbf24", "error": "#f87171"}
        try:
            self.log_box.configure(state="normal")
            self.log_box.insert("end", line + "\n", kind)
            for k, c in colors.items(): self.log_box.tag_config(k, foreground=c)
            self.log_box.see("end"); self.log_box.configure(state="disabled")
            self.status_lbl.configure(text=line[:100])
        except Exception: pass

    def _copy_log(self):
        try:
            self.clipboard_clear(); self.clipboard_append(self.log_box.get("1.0", "end"))
            messagebox.showinfo("Copied", "Log copied")
        except Exception: pass

    def _clear_log(self):
        try:
            self.log_box.configure(state="normal")
            self.log_box.delete("1.0", "end"); self.log_box.configure(state="disabled")
        except Exception: pass

    # --- UI ---
    def _build_ui(self):
        header = ctk.CTkFrame(self, height=60, fg_color="#1a1a2e")
        header.pack(fill="x", padx=10, pady=(10, 5)); header.pack_propagate(False)
        ctk.CTkLabel(header, text="🚀 TVS v8.8.0 — Adaptive Sync",
                     font=ctk.CTkFont(size=20, weight="bold")).pack(side="left", padx=20, pady=15)
        ctk.CTkLabel(header,
                     text=f"EasyOrders: {'✓' if EO_KEY else '✗'}   Taager: {'✓' if TG_KEY else '✗'}",
                     font=ctk.CTkFont(size=12),
                     text_color="#28a745" if (EO_KEY and TG_KEY) else "#dc3545"
                     ).pack(side="right", padx=20, pady=15)

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=10, pady=5)
        body.grid_columnconfigure(0, weight=3); body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        self.main = ctk.CTkScrollableFrame(body, fg_color="transparent")
        self.main.grid(row=0, column=0, sticky="nsew", padx=(0, 5))

        self._build_log_console(body)
        self._build_data_section()
        self._build_config_section()
        self._build_actions_section()
        self._build_results_section()
        self._build_product_actions_section()
        self._build_backup_section()
        self._build_status_bar()

    def _build_log_console(self, parent):
        frame = ctk.CTkFrame(parent, fg_color="#0d0d0d")
        frame.grid(row=0, column=1, sticky="nsew", padx=(5, 0))
        frame.grid_rowconfigure(1, weight=1); frame.grid_columnconfigure(0, weight=1)

        tr = ctk.CTkFrame(frame, fg_color="transparent")
        tr.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 4))
        ctk.CTkLabel(tr, text="📟 Live Log",
                     font=ctk.CTkFont(size=14, weight="bold")).pack(side="left")
        ctk.CTkButton(tr, text="📋", width=32, height=24,
                      command=self._copy_log).pack(side="right", padx=2)
        ctk.CTkButton(tr, text="🗑", width=32, height=24, fg_color="#dc3545",
                      command=self._clear_log).pack(side="right", padx=2)

        import tkinter as tk
        c = ctk.CTkFrame(frame, fg_color="#000000")
        c.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 8))
        c.grid_rowconfigure(0, weight=1); c.grid_columnconfigure(0, weight=1)
        self.log_box = tk.Text(c, wrap="word", bg="#000", fg="#c0c0c0",
                               font=("Consolas", 9), state="disabled", relief="flat")
        self.log_box.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(c, orient="vertical", command=self.log_box.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        self.log_box.configure(yscrollcommand=vsb.set)

    def _build_data_section(self):
        f = ctk.CTkFrame(self.main); f.pack(fill="x", pady=5)
        ctk.CTkLabel(f, text="📥 Step 1 — Pull Data",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", padx=15, pady=(10, 5))
        r = ctk.CTkFrame(f, fg_color="transparent"); r.pack(fill="x", padx=15, pady=10)

        self.pull_easy_btn = ctk.CTkButton(r, text="📦 Pull EasyOrders", width=180, height=42,
                                           fg_color="#28a745", font=ctk.CTkFont(size=13, weight="bold"),
                                           command=self._do_pull_easy)
        self.pull_easy_btn.pack(side="left", padx=5)
        self.easy_count_lbl = ctk.CTkLabel(r, text="0", font=ctk.CTkFont(size=12))
        self.easy_count_lbl.pack(side="left", padx=5)
        ctk.CTkFrame(r, width=20, fg_color="transparent").pack(side="left")

        self.pull_tg_btn = ctk.CTkButton(r, text="🛒 Pull Taager", width=180, height=42,
                                         fg_color="#007bff", font=ctk.CTkFont(size=13, weight="bold"),
                                         command=self._do_pull_taager)
        self.pull_tg_btn.pack(side="left", padx=5)
        self.tg_count_lbl = ctk.CTkLabel(r, text="0", font=ctk.CTkFont(size=12))
        self.tg_count_lbl.pack(side="left", padx=5)

    def _build_config_section(self):
        f = ctk.CTkFrame(self.main); f.pack(fill="x", pady=5)
        ctk.CTkLabel(f, text="⚙ Step 2 — Configuration",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", padx=15, pady=(10, 5))

        opts = ctk.CTkFrame(f, fg_color="transparent"); opts.pack(fill="x", padx=15, pady=5)
        self.var_sku_exact = ctk.BooleanVar(value=self.cfg["use_sku_exact"])
        self.var_sku_sig   = ctk.BooleanVar(value=self.cfg["use_sku_signature"])
        self.var_name_exact = ctk.BooleanVar(value=self.cfg["use_name_exact"])
        self.var_name_fuzzy = ctk.BooleanVar(value=self.cfg["use_name_fuzzy"])
        for text, var in [("SKU Exact", self.var_sku_exact), ("SKU Signature", self.var_sku_sig),
                          ("Name Exact", self.var_name_exact), ("Name Fuzzy", self.var_name_fuzzy)]:
            ctk.CTkCheckBox(opts, text=text, variable=var,
                            font=ctk.CTkFont(size=12)).pack(side="left", padx=8)

        sl = ctk.CTkFrame(f, fg_color="transparent"); sl.pack(fill="x", padx=15, pady=8)

        ctk.CTkLabel(sl, text="Fuzzy:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.fuzzy_val = ctk.CTkLabel(sl, text=f"{int(self.cfg['name_fuzzy_min']*100)}%",
                                      font=ctk.CTkFont(size=12, weight="bold"), width=45)
        self.fuzzy_val.pack(side="left", padx=2)
        self.fuzzy_slider = ctk.CTkSlider(sl, from_=0.5, to=1.0, width=120,
                                          command=lambda v: self.fuzzy_val.configure(text=f"{int(float(v)*100)}%"))
        self.fuzzy_slider.set(self.cfg["name_fuzzy_min"]); self.fuzzy_slider.pack(side="left", padx=5)

        ctk.CTkFrame(sl, width=10, fg_color="transparent").pack(side="left")
        ctk.CTkLabel(sl, text="Conf:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.conf_val = ctk.CTkLabel(sl, text=f"{int(self.cfg['min_confidence']*100)}%",
                                     font=ctk.CTkFont(size=12, weight="bold"), width=45)
        self.conf_val.pack(side="left", padx=2)
        self.conf_slider = ctk.CTkSlider(sl, from_=0.5, to=1.0, width=120,
                                         command=lambda v: self.conf_val.configure(text=f"{int(float(v)*100)}%"))
        self.conf_slider.set(self.cfg["min_confidence"]); self.conf_slider.pack(side="left", padx=5)

        ctk.CTkFrame(sl, width=10, fg_color="transparent").pack(side="left")
        ctk.CTkLabel(sl, text="Archive:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.archive_entry = ctk.CTkEntry(sl, width=60)
        self.archive_entry.insert(0, str(self.cfg["archive_age_days"]))
        self.archive_entry.pack(side="left", padx=5)

        ctk.CTkFrame(sl, width=10, fg_color="transparent").pack(side="left")
        ctk.CTkLabel(sl, text="Restore Qty:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.restore_qty_entry = ctk.CTkEntry(sl, width=60)
        self.restore_qty_entry.insert(0, str(self.cfg["default_restore_qty"]))
        self.restore_qty_entry.pack(side="left", padx=5)

        rr = ctk.CTkFrame(f, fg_color="transparent"); rr.pack(fill="x", padx=15, pady=(0, 8))
        self.learned_lbl = ctk.CTkLabel(rr,
            text=f"🧠 Learned: {', '.join(self.builder.get_learned()) or 'لا شيء'}",
            font=ctk.CTkFont(size=11), text_color="#8ab4f8")
        self.learned_lbl.pack(side="left", padx=5)
        ctk.CTkButton(rr, text="🔄 Reset Learned", width=150, height=28,
                      fg_color="#6c757d", font=ctk.CTkFont(size=11),
                      command=self._reset_learned).pack(side="right", padx=5)

    def _build_actions_section(self):
        f = ctk.CTkFrame(self.main, fg_color="transparent"); f.pack(fill="x", pady=10)
        self.run_btn = ctk.CTkButton(f, text="▶️ Run Comparison", width=200, height=45,
                                     font=ctk.CTkFont(size=14, weight="bold"),
                                     fg_color="#28a745", hover_color="#218838",
                                     command=self._do_run)
        self.run_btn.pack(side="left", padx=5)
        ctk.CTkButton(f, text="💾 Save Config", width=110, height=45,
                      command=self._save_config).pack(side="left", padx=5)
        self.save_report_btn = ctk.CTkButton(f, text="📄 Save Report", width=110, height=45,
                                             state="disabled", command=self._save_report)
        self.save_report_btn.pack(side="left", padx=5)
        self.diag_btn = ctk.CTkButton(f, text="🔬 Diagnostics", width=120, height=45,
                                      fg_color="#17a2b8", state="disabled",
                                      command=self._show_last_diag)
        self.diag_btn.pack(side="left", padx=5)

        self.progress_bar = ctk.CTkProgressBar(self.main)
        self.progress_bar.pack(fill="x", padx=15, pady=5); self.progress_bar.set(0)

    def _build_results_section(self):
        f = ctk.CTkFrame(self.main); f.pack(fill="both", expand=True, pady=5)
        ctk.CTkLabel(f, text="📊 Step 3 — Results",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", padx=15, pady=(10, 5))

        sr = ctk.CTkFrame(f, fg_color="transparent"); sr.pack(fill="x", padx=15, pady=5)
        self.stat_lbls = {}
        for key, label, color in [
            ("skip","✅ Skip","#28a745"), ("zero","🔴 Zero","#dc3545"),
            ("restore","🟢 Restore","#10b981"), ("archive","📦 Archive","#ffc107"),
            ("review","🛡️ Review","#17a2b8")]:
            c = ctk.CTkFrame(sr); c.pack(side="left", padx=4, expand=True, fill="x")
            n = ctk.CTkLabel(c, text="0", font=ctk.CTkFont(size=22, weight="bold"), text_color=color)
            n.pack(pady=3)
            ctk.CTkLabel(c, text=label, font=ctk.CTkFont(size=10)).pack(pady=2)
            self.stat_lbls[key] = n

        fr = ctk.CTkFrame(f, fg_color="transparent"); fr.pack(fill="x", padx=15, pady=5)
        ctk.CTkLabel(fr, text="🔍 Search:").pack(side="left", padx=5)
        self.search_var = ctk.StringVar()
        self.search_var.trace_add("write", lambda *a: self._refresh_table())
        ctk.CTkEntry(fr, textvariable=self.search_var, width=220).pack(side="left", padx=5)
        ctk.CTkLabel(fr, text="Filter:").pack(side="left", padx=(15, 5))
        self.filter_var = ctk.StringVar(value="All")
        ctk.CTkOptionMenu(fr, variable=self.filter_var,
                          values=["All","Skip","Zero","Restore","Archive","Review","Failed"],
                          command=lambda *a: self._on_filter_change()).pack(side="left", padx=5)

        tf = ctk.CTkFrame(f); tf.pack(fill="both", expand=True, padx=15, pady=10)
        tf.grid_rowconfigure(0, weight=1); tf.grid_columnconfigure(0, weight=1)

        style = ttk.Style(); style.theme_use("clam")
        style.configure("Treeview", font=("Segoe UI", 9), rowheight=22,
                        background="#2b2b2b", foreground="#fff", fieldbackground="#2b2b2b")
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"))
        style.map("Treeview", background=[("selected", "#1f6aa5")])

        cols = ("name", "sku", "qty", "state", "match_type", "thumb", "status")
        self.tree = ttk.Treeview(tf, columns=cols, show="headings", height=8, selectmode="extended")
        for c, t, w in [("name","Product",280), ("sku","SKU",130), ("qty","Qty",45),
                        ("state","T/D",60), ("match_type","Match",110),
                        ("thumb","🖼️",40), ("status","Status",110)]:
            self.tree.heading(c, text=t); self.tree.column(c, width=w, anchor="w")

        vsb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(tf, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns"); hsb.grid(row=1, column=0, sticky="ew")

    def _build_product_actions_section(self):
        f = ctk.CTkFrame(self.main, fg_color="#1a1a2e"); f.pack(fill="x", pady=5)
        ctk.CTkLabel(f, text="⚡ Step 4 — Product Actions",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", padx=15, pady=(10, 5))
        self.action_count_lbl = ctk.CTkLabel(f, text="Filtered: 0",
                                             font=ctk.CTkFont(size=13, weight="bold"),
                                             text_color="#4ade80")
        self.action_count_lbl.pack(anchor="w", padx=15, pady=2)

        br = ctk.CTkFrame(f, fg_color="transparent"); br.pack(fill="x", padx=15, pady=8)
        self.action_btns = {}
        colors = {
            "zero":("#dc3545","#a02020"), "restore":("#10b981","#059669"),
            "archive":("#6c757d","#5a6268"), "unarchive":("#6c757d","#5a6268"),
            "enable_track":("#007bff","#0056b3"), "disable_track":("#fd7e14","#c56100"),
        }
        for key in ["zero","restore","archive","unarchive","enable_track","disable_track"]:
            act = ACTIONS[key]; fg, h = colors[key]
            btn = ctk.CTkButton(br, text=act["label"], width=135, height=40,
                                font=ctk.CTkFont(size=11, weight="bold"),
                                fg_color=fg, hover_color=h,
                                command=lambda k=key: self._do_action(k))
            btn.pack(side="left", padx=3)
            self.action_btns[key] = btn

        # [L1] صف إضافي: Live Test + Retry Failed + Export CSV
        br2 = ctk.CTkFrame(f, fg_color="transparent"); br2.pack(fill="x", padx=15, pady=5)
        ctk.CTkLabel(br2, text="Test:", font=ctk.CTkFont(size=12, weight="bold")).pack(side="left")
        self.live_test_var = ctk.StringVar(value="restore")
        ctk.CTkOptionMenu(br2, variable=self.live_test_var,
                          values=list(ACTIONS.keys()),
                          width=150).pack(side="left", padx=5)
        ctk.CTkButton(br2, text="🧪 Live Test (1 item)", width=170, height=34,
                      fg_color="#fbbf24", text_color="#000",
                      font=ctk.CTkFont(size=12, weight="bold"),
                      command=self._do_live_test).pack(side="left", padx=5)

        ctk.CTkButton(br2, text="🔁 Retry Failed", width=140, height=34,
                      fg_color="#17a2b8", state="disabled",
                      font=ctk.CTkFont(size=12, weight="bold"),
                      command=self._do_retry_failed).pack(side="left", padx=5)

        ctk.CTkButton(br2, text="📄 Export Errors CSV", width=170, height=34,
                      fg_color="#6c757d", state="disabled",
                      font=ctk.CTkFont(size=12, weight="bold"),
                      command=self._export_errors_csv).pack(side="left", padx=5)

        orow = ctk.CTkFrame(f, fg_color="transparent"); orow.pack(fill="x", padx=15, pady=5)
        self.dry_run_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(orow, text="🧪 Dry-run", variable=self.dry_run_var,
                        font=ctk.CTkFont(size=13, weight="bold")).pack(side="left", padx=5)
        self.stop_btn = ctk.CTkButton(orow, text="⏹ STOP", width=100, height=32,
                                      fg_color="#dc3545", state="disabled",
                                      command=self._do_stop)
        self.stop_btn.pack(side="right", padx=5)

        self.action_status_lbl = ctk.CTkLabel(f, text="", font=ctk.CTkFont(size=11),
                                              text_color="#888")
        self.action_status_lbl.pack(anchor="w", padx=15, pady=3)

    def _build_backup_section(self):
        f = ctk.CTkFrame(self.main); f.pack(fill="x", pady=5)
        ctk.CTkLabel(f, text="💾 Backup & Logs",
                     font=ctk.CTkFont(size=14, weight="bold")).pack(anchor="w", padx=15, pady=(8, 4))
        r = ctk.CTkFrame(f, fg_color="transparent"); r.pack(fill="x", padx=15, pady=8)
        ctk.CTkButton(r, text="💾 Backup", width=120, height=36, fg_color="#6c757d",
                      command=self._do_backup).pack(side="left", padx=5)
        ctk.CTkButton(r, text="📂 Open Backups", width=140, height=36, fg_color="#6c757d",
                      command=lambda: os.startfile(BACKUPS_DIR)).pack(side="left", padx=5)
        ctk.CTkButton(r, text="📂 Open Logs", width=140, height=36, fg_color="#6c757d",
                      command=lambda: os.startfile(LOGS_DIR)).pack(side="left", padx=5)
        self.backup_count_lbl = ctk.CTkLabel(r, text=f"{len(list_backups())} backups",
                                             font=ctk.CTkFont(size=11))
        self.backup_count_lbl.pack(side="left", padx=15)

    def _build_status_bar(self):
        bar = ctk.CTkFrame(self, height=26, fg_color="#1a1a2e")
        bar.pack(fill="x", side="bottom"); bar.pack_propagate(False)
        self.status_lbl = ctk.CTkLabel(bar, text="Ready.", font=ctk.CTkFont(size=10))
        self.status_lbl.pack(side="left", padx=15, pady=3)

    # ============ Actions ============
    def _do_pull_easy(self):
        self.pull_easy_btn.configure(state="disabled")
        self.progress_bar.set(0.1); self.log("Starting EasyOrders pull...")
        def worker():
            products, err = pull_easyorders(progress=self.log)
            if err: self.log(f"❌ {err}", "error")
            else:
                self.eo_products = products
                self.after(0, lambda: [
                    self.easy_count_lbl.configure(text=f"{len(products):,}"),
                    self.pull_easy_btn.configure(state="normal"),
                    self.progress_bar.set(0.5)])
                self.log(f"✅ EasyOrders: {len(products)} products.", "success")
        threading.Thread(target=worker, daemon=True).start()

    def _do_pull_taager(self):
        self.pull_tg_btn.configure(state="disabled")
        self.progress_bar.set(0.1); self.log("Starting Taager pull...")
        def worker():
            tc = self.cfg.get("country", "EGY")
            sku, nm, total, err = pull_taager(country=tc, progress=self.log)
            if err: self.log(f"❌ {err}", "error")
            else:
                self.tg_by_sku, self.tg_by_name = sku, nm
                self.after(0, lambda: [
                    self.tg_count_lbl.configure(text=f"{len(sku):,}"),
                    self.pull_tg_btn.configure(state="normal"),
                    self.progress_bar.set(0.5)])
                self.log(f"✅ Taager: {len(sku)} SKUs indexed.", "success")
        threading.Thread(target=worker, daemon=True).start()

    def _reset_learned(self):
        if not messagebox.askyesno("Reset", "مسح الحقول المُتعلَّمة؟"): return
        self.builder.reset()
        self.cfg["learned_fields"] = []
        save_config(self.cfg)
        self.learned_lbl.configure(text="🧠 Learned: لا شيء")
        self.log("🧠 Reset", "warning")

    def _save_config(self):
        try: age = int(self.archive_entry.get())
        except ValueError: age = 365
        try: rq = int(self.restore_qty_entry.get())
        except ValueError: rq = 50
        if rq <= 0: rq = 50

        self.cfg = {
            "use_sku_exact": self.var_sku_exact.get(),
            "use_sku_signature": self.var_sku_sig.get(),
            "use_name_exact": self.var_name_exact.get(),
            "use_name_fuzzy": self.var_name_fuzzy.get(),
            "name_fuzzy_min": round(self.fuzzy_slider.get(), 2),
            "min_confidence": round(self.conf_slider.get(), 2),
            "archive_age_days": age,
            "country": self.cfg.get("country", "EGY"),
            "default_restore_qty": rq,
            "learned_fields": self.builder.get_learned(),
            "max_rpm": 30,
            "circuit_breaker_threshold": 3,
        }
        save_config(self.cfg)
        self.log("💾 Config saved.", "success")

    def _persist_learned(self):
        learned = self.builder.get_learned()
        if learned != self.cfg.get("learned_fields", []):
            self.cfg["learned_fields"] = learned
            save_config(self.cfg)
            self.learned_lbl.configure(text=f"🧠 Learned: {', '.join(learned) or 'لا شيء'}")

    def _do_run(self):
        if not self.eo_products or not self.tg_by_sku:
            messagebox.showwarning("Missing", "Pull both data sources first."); return

        # [ARCH-3] تصفير الحالة السابقة تماماً
        self.results = None
        self.all_items = []
        self.failed_items = []
        for item in self.tree.get_children(): self.tree.delete(item)
        for lbl in self.stat_lbls.values(): lbl.configure(text="0")

        self.run_btn.configure(state="disabled")
        self.stop_requested = False
        self.progress_bar.set(0.2)
        self.log(f"▶️ Fresh Comparison | EO={len(self.eo_products)} TG={len(self.tg_by_sku)}")

        def worker():
            try:
                buckets, stats = run_comparison(
                    self.eo_products, self.tg_by_sku, self.tg_by_name, self.cfg,
                    stop_check=lambda: self.stop_requested, progress=self.log)
                self.results = buckets; self.match_stats = stats
                self.after(0, self._on_run_done)
            except Exception as e:
                self.log(f"❌ {e}", "error")
                self.after(0, lambda: self.run_btn.configure(state="normal"))
        threading.Thread(target=worker, daemon=True).start()

    def _on_run_done(self):
        self.run_btn.configure(state="normal")
        self.save_report_btn.configure(state="normal")
        self.progress_bar.set(1.0)
        for key, lbl in self.stat_lbls.items():
            lbl.configure(text=str(len(self.results.get(key, []))))
        self.all_items = []
        for bucket, items in self.results.items():
            for it in items: self.all_items.append({**it, "bucket": bucket})
        self._refresh_table(); self._update_action_count()
        self.log(f"✅ Done! Zero={len(self.results['zero'])} "
                 f"Restore={len(self.results['restore'])} "
                 f"Skip={len(self.results['skip'])} "
                 f"Review={len(self.results['review'])}", "success")

    def _on_filter_change(self):
        self._refresh_table(); self._update_action_count()

    def _refresh_table(self):
        for item in self.tree.get_children(): self.tree.delete(item)
        search = self.search_var.get().lower()
        filt = self.filter_var.get()
        bm = {"Skip":"skip","Zero":"zero","Restore":"restore",
              "Archive":"archive","Review":"review"}
        icons = {"skip":"✅ Skip","zero":"🔴 Zero","restore":"🟢 Restore",
                 "archive":"📦 Archive","review":"🛡️ Review"}

        # "Failed" filter
        if filt == "Failed":
            failed_ids = {it.get("id") for it in self.failed_items}
            items = [it for it in self.all_items if it.get("id") in failed_ids]
        else:
            items = self.all_items
            if filt != "All" and bm.get(filt):
                items = [it for it in items if it.get("bucket") == bm[filt]]

        shown = 0
        for it in items:
            if search and search not in it["name"].lower() and search not in it["sku"].lower():
                continue
            t = "T" if it.get("track_stock") else "F"
            d = "T" if it.get("disable_orders") else "F"
            thumb_flag = "✅" if it.get("resolved_thumb") else "❌"
            self.tree.insert("", "end", values=(
                it["name"][:55], it["sku"][:22], it.get("quantity", 0),
                f"{t}/{d}", it.get("match_type", ""), thumb_flag,
                icons.get(it.get("bucket"), "?")))
            shown += 1
            if shown >= 500: break
        self._update_action_count()

    def _get_filtered_items(self):
        search = self.search_var.get().lower()
        filt = self.filter_var.get()
        bm = {"Skip":"skip","Zero":"zero","Restore":"restore",
              "Archive":"archive","Review":"review"}

        if filt == "Failed":
            failed_ids = {it.get("id") for it in self.failed_items}
            items = [it for it in self.all_items if it.get("id") in failed_ids]
        else:
            items = self.all_items
            if filt != "All" and bm.get(filt):
                items = [it for it in items if it.get("bucket") == bm[filt]]

        out = []
        for it in items:
            if search and search not in it["name"].lower() and search not in it["sku"].lower():
                continue
            out.append(it)
        return out

    def _update_action_count(self):
        n = len(self._get_filtered_items())
        self.action_count_lbl.configure(text=f"Filtered: {n:,}")

    def _compute_restore_qty(self, item):
        """[ARCH-3] بدون DB — القيمة الحالية أو الافتراضية"""
        cur = int(item.get("quantity", 0))
        if cur > 0: return cur, "current"
        return int(self.cfg.get("default_restore_qty", 50)), "default"

    def _do_action(self, action_key, custom_items=None):
        if self.action_running:
            messagebox.showwarning("Busy", "Another action is running."); return

        filtered = custom_items if custom_items else self._get_filtered_items()
        if not filtered:
            messagebox.showwarning("No Items", "No products match current filter."); return

        if action_key == "zero":
            filtered = [it for it in filtered if it.get("bucket") == "zero"]
            if not filtered:
                messagebox.showinfo("Safety", "Zero only applies to bucket=zero."); return
        elif action_key == "restore":
            filtered = [it for it in filtered if it.get("bucket") == "restore"]
            if not filtered:
                messagebox.showinfo("Notice", "No items eligible for restore."); return

        action = ACTIONS[action_key]
        n = len(filtered); dry = self.dry_run_var.get()

        if not messagebox.askyesno("Confirm",
            f"Execute '{action['label']}' on {n} products?\n"
            f"Mode: {'DRY-RUN' if dry else '⚠️ LIVE CHANGES'}"):
            return
        if not dry: create_backup(label=f"before_{action_key}")

        self.action_running = True
        self.stop_requested = False
        self.failed_items = []
        for b in self.action_btns.values(): b.configure(state="disabled")
        self.run_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")

        collector = DiagnosticCollector()
        collector.action_key = action_key

        def worker():
            t0 = time.time()
            consecutive_errors = 0
            cb_threshold = int(self.cfg.get("circuit_breaker_threshold", 3))

            for i, item in enumerate(filtered, 1):
                if self.stop_requested:
                    self.log(f"⏹️ Stopped at {i-1}/{n}", "warning"); break

                pid = item.get("id")
                full_name = item.get("name", "") or ""
                sku = item.get("sku", "") or ""
                cur_qty = int(item.get("quantity", 0))
                raw = item.get("_raw") or {}

                if not full_name.strip():
                    collector.add("skip", "MISSING_NAME", full_name)
                    self.log(f"[{i}/{n}] ⚠️ Skip (no name) | SKU={sku}", "warning")
                    self._update_progress(i, n, collector)
                    continue

                if action_key == "restore":
                    target_qty, src = self._compute_restore_qty(item)
                elif action_key in ("zero", "archive"):
                    target_qty = 0; src = "fixed"
                else:
                    target_qty = action.get("quantity_target"); src = "action"

                if dry:
                    collector.add("ok", "DRY", full_name)
                    self.log(f"[{i}/{n}] 🧪 DRY ({action_key}): {full_name[:35]} "
                             f"| SKU={sku} | qty={target_qty} ({src})")
                else:
                    r = self.patcher.patch(
                        raw if raw else {"id": pid, "name": full_name, "sku": sku},
                        sku, target_qty, action_key, self.tg_by_sku)

                    if r["ok"]:
                        collector.add("ok", "OK", full_name)
                        consecutive_errors = 0
                        if r.get("learned"):
                            collector.add_learned(r["learned"])
                            self.after(0, self._persist_learned)
                        DB.log_history(pid, action_key, cur_qty, target_qty, "OK")
                        self.log(f"[{i}/{n}] ✅ {full_name[:35]} | SKU={sku} "
                                 f"| HTTP {r['status']}", "success")
                    else:
                        cat = r.get("category", f"HTTP_{r['status']}")
                        collector.add("fail", cat, full_name, r.get("body", ""))
                        self.failed_items.append(item)
                        consecutive_errors += 1

                        if r.get("learned"):
                            collector.add_learned(r["learned"])
                            self.after(0, self._persist_learned)

                        err = (r.get("body") or "")[:180]
                        self.log(f"[{i}/{n}] ❌ {full_name[:35]} | "
                                 f"HTTP {r['status']} | {err}", "error")
                        DB.log_history(pid, action_key, cur_qty, target_qty, f"FAIL:{r['status']}")

                        # [ARCH-6] Circuit Breaker
                        if consecutive_errors >= cb_threshold:
                            collector.circuit_broken = True
                            self.log(f"🛑 Circuit Breaker: {cb_threshold} أخطاء متتالية — توقف", "error")
                            break

                self._update_progress(i, n, collector)

            DB.commit()
            collector.duration = time.time() - t0
            summary = collector.get_summary()
            self.last_summary = summary

            msg = (f"Done in {summary['duration']:.1f}s | Total: {summary['total']} | "
                   f"✅ {summary['success']} | ❌ {summary['failed']} | ⚠️ {summary['skipped']}"
                   + (" | 🛑 CB" if summary['circuit_broken'] else ""))
            self.log(msg, "success" if summary['failed'] == 0 else "warning")
            self.after(0, lambda: self._action_done(summary))

        threading.Thread(target=worker, daemon=True).start()

    def _update_progress(self, i, n, collector):
        s = collector.get_summary()
        self.after(0, lambda v=i/max(1,n): self.progress_bar.set(v))
        self.after(0, lambda t=f"{i}/{n} | ✅ {s['success']} | ❌ {s['failed']} | ⚠️ {s['skipped']}":
                   self.action_status_lbl.configure(text=t))

    def _do_stop(self):
        self.stop_requested = True
        self.log("⏹️ Stop requested...", "warning")

    def _action_done(self, summary):
        self.action_running = False
        for b in self.action_btns.values(): b.configure(state="normal")
        self.run_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.progress_bar.set(1.0)
        self.diag_btn.configure(state="normal")

        # [L1] فعّل أزرار Retry/Export حسب الحالة
        if self.failed_items:
            try: self.retry_btn.configure(state="normal")
            except Exception: pass
            try: self.export_btn.configure(state="normal")
            except Exception: pass

        DiagnosticWindow(self, summary)
        self._refresh_table()

    def _show_last_diag(self):
        if self.last_summary: DiagnosticWindow(self, self.last_summary)

    # [L1] Live Test 1 Item
    def _do_live_test(self):
        action_key = self.live_test_var.get()
        filtered = self._get_filtered_items()
        if not filtered:
            messagebox.showwarning("No Items", "No products in filtered view."); return

        # فلترة آمنة حسب الإجراء
        if action_key == "zero":
            filtered = [it for it in filtered if it.get("bucket") == "zero"]
        elif action_key == "restore":
            filtered = [it for it in filtered if it.get("bucket") == "restore"]
        if not filtered:
            messagebox.showinfo("No match", f"لا منتجات تناسب '{action_key}' في الفلتر الحالي."); return

        item = filtered[0]
        full_name = item.get("name", "")
        sku = item.get("sku", "")
        raw = item.get("_raw") or {"id": item["id"], "name": full_name, "sku": sku}

        if action_key == "restore":
            target_qty, src = self._compute_restore_qty(item)
        elif action_key in ("zero", "archive"):
            target_qty = 0; src = "fixed"
        else:
            target_qty = ACTIONS[action_key].get("quantity_target"); src = "action"

        # بناء payload للعرض
        payload_preview = self.builder.build_full(raw, action_key, target_qty, self.tg_by_sku)

        preview = (
            f"🧪 Live Test (1 item)\n\n"
            f"Action: {action_key}\n"
            f"Product: {full_name}\n"
            f"SKU: {sku}\n"
            f"Target Qty: {target_qty} ({src})\n\n"
            f"Payload to send:\n{json.dumps(payload_preview, ensure_ascii=False, indent=2)[:800]}\n\n"
            f"⚠️ سيُرسل طلب LIVE حقيقي لهذا المنتج فقط.\nمتابعة؟"
        )
        if not messagebox.askyesno("Live Test", preview): return

        self.log(f"🧪 LIVE TEST: {full_name[:35]} | SKU={sku} | action={action_key}")

        def worker():
            r = self.patcher.patch(raw, sku, target_qty, action_key, self.tg_by_sku)
            status = "✅ نجح" if r["ok"] else "❌ فشل"
            self.log(f"🧪 Live Test Result: {status} | HTTP {r['status']} | "
                     f"{(r.get('body') or '')[:200]}",
                     "success" if r["ok"] else "error")
        threading.Thread(target=worker, daemon=True).start()

    # [L1] Retry Failed
    def _do_retry_failed(self):
        if not self.failed_items:
            messagebox.showinfo("Empty", "لا توجد عناصر فاشلة."); return
        action_key = self.last_summary.get("action_key") if self.last_summary else None
        if not action_key:
            messagebox.showwarning("No action", "لا يمكن تحديد الإجراء السابق."); return

        if not messagebox.askyesno("Retry Failed",
            f"إعادة المحاولة على {len(self.failed_items)} منتج فاشل؟\n"
            f"Action: {action_key}"):
            return
        # نعيد استخدام _do_action مع custom_items
        self._do_action(action_key, custom_items=list(self.failed_items))

    # [L1] Export Errors CSV
    def _export_errors_csv(self):
        if not self.last_summary: return
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        path = REPORTS_DIR / f"errors_{ts}.csv"
        try:
            with path.open("w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(["action", "category", "product_name", "error_body"])
                errors = self.last_summary.get("errors", {})
                samples = self.last_summary.get("error_samples", {})
                for cat, cnt in errors.items():
                    for nm, body in samples.get(cat, []):
                        w.writerow([self.last_summary.get("action_key", ""), cat, nm, body])
            self.log(f"📄 Errors exported: {path.name}", "success")
            messagebox.showinfo("Saved", f"Saved:\n{path}")
        except Exception as e:
            messagebox.showerror("Error", str(e))

    def _save_report(self):
        if not self.results: return
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        p = REPORTS_DIR / f"tvs_report_{ts}.json"
        p.write_text(json.dumps({
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "version": "8.8.0",
            "config": self.cfg,
            "learned_fields": self.builder.get_learned(),
            "summary": {k: len(v) for k, v in self.results.items()},
            "match_statistics": dict(self.match_stats),
            "details": {k: [{kk: vv for kk, vv in it.items() if kk != "_raw"} for it in v]
                        for k, v in self.results.items()}
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        self.log(f"💾 Report: {p.name}", "success")
        messagebox.showinfo("Saved", f"Saved:\n{p}")

    def _do_backup(self):
        bpath = create_backup(label="manual")
        self.backup_count_lbl.configure(text=f"{len(list_backups())} backups")
        messagebox.showinfo("Done", f"Backup:\n{bpath.name}")

    def on_close(self):
        self.stop_requested = True
        self._persist_learned()
        DB.close()
        self.destroy()


if __name__ == "__main__":
    app = TVSApp()
    app.protocol("WM_DELETE_WINDOW", app.on_close)
    app.mainloop()