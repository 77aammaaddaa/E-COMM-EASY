#!/usr/bin/env python3
"""
=====================================================================
TVS — Taager EasyOrders Sync (v8.7.0 — Diagnostic Engine)
=====================================================================
الميزات الجديدة:
  [DIAG-1] APIErrorParser — يفكك أخطاء Validation
  [DIAG-2] PayloadBuilder + Learned Fields Cache
  [DIAG-3] Auto-Retry: on 400 → learn → retry
  [DIAG-4] DiagnosticCollector — تصنيف وتجميع الأخطاء
  [DIAG-5] DiagnosticWindow — تقرير تفاعلي بعد كل تشغيل
  [DIAG-6] Reset Learned Fields button
  [FIX]    EO_FIELDS موسّع (slug, sale_price, description)
  [FIX]    Retry يتضمن name + price + slug تلقائياً بعد التعلم
=====================================================================
"""

import os, sys, io, re, json, time, shutil, threading, subprocess, importlib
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
    print(f"\n⚠️ حزم مفقودة: {', '.join(missing)}\n📦 جاري التثبيت التلقائي...")
    for pkg in missing:
        installed = False
        for attempt in [
            [sys.executable, "-m", "pip", "install", pkg, "--quiet"],
            [sys.executable, "-m", "pip", "install", "--user", pkg, "--quiet"]
        ]:
            try:
                subprocess.check_call(attempt)
                print(f"✅ تم تثبيت: {pkg}"); installed = True; break
            except Exception: pass
        if not installed:
            print(f"❌ فشل تثبيت: {pkg}"); sys.exit(1)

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
EASY_DIR     = DATA_DIR / "easy"
TAAGER_DIR   = DATA_DIR / "taager"
REPORTS_DIR  = BASE_DIR / "reports"
BACKUPS_DIR  = BASE_DIR / "backups"
LOGS_DIR     = BASE_DIR / "logs"
CONFIG_FILE  = BASE_DIR / "tvs_config.json"
DB_PATH      = DATA_DIR / "state.db"

for d in [DATA_DIR, EASY_DIR, TAAGER_DIR, REPORTS_DIR, BACKUPS_DIR, LOGS_DIR]:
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
                write_to_log_file("INFO", f"Loaded .env from: {env_file}")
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
    "User-Agent": "TVS/8.7.0"
}
TG_HEADERS = {
    "x-api-key": TG_KEY, "accept": "application/json",
    "Accept-Encoding": "gzip, deflate",
    "User-Agent": "TVS/8.7.0"
}

SESSION = requests.Session()
SESSION.mount("https://", HTTPAdapter(
    pool_connections=25, pool_maxsize=25,
    max_retries=Retry(total=2, backoff_factor=1.5,
                      status_forcelist=[500, 502, 503, 504],
                      respect_retry_after_header=True)
))

# [FIX] EO_FIELDS موسّع ليشمل كل ما يحتاجه PATCH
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
    "sku_signature_len": 6,
    "sku_prefix_check": 8,
    "use_name_exact": True,
    "use_name_fuzzy": True,
    "name_fuzzy_min": 0.85,
    "min_confidence": 0.85,
    "archive_age_days": 365,
    "country": "EGY",
    "default_restore_qty": 50,
    "learned_fields": [],   # [DIAG-2] تُملأ تلقائياً عند اكتشاف حقول إجبارية
}

# ============================================================
# 4. Token Bucket
# ============================================================
class TokenBucket:
    def __init__(self, rate=0.55, capacity=6):
        self.rate, self.capacity = rate, capacity
        self.tokens, self.last = capacity, time.monotonic()
        self.lock = threading.Lock()
    def consume(self):
        with self.lock:
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.rate)
            self.last = now
            self.tokens -= 1
            if self.tokens >= 0: return 0.0
            return -self.tokens / self.rate
    def penalize(self, wait_seconds):
        with self.lock:
            self.tokens = 0
            self.last = time.monotonic() + max(0.0, wait_seconds)

PATCH_BUCKET = TokenBucket(rate=0.55, capacity=6)
GET_BUCKET   = TokenBucket(rate=2.5,  capacity=20)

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
# 6. قاعدة البيانات
# ============================================================
class StateDB:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30.0)
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA busy_timeout = 30000")
        with self.lock:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS state (
                    id TEXT PRIMARY KEY, sku TEXT, action TEXT,
                    last_qty INTEGER, original_qty INTEGER,
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS history (
                    hid INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_id TEXT, action TEXT,
                    old_qty INTEGER, new_qty INTEGER,
                    result TEXT, ts TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_history_pid ON history(product_id);
            """)
            self.conn.commit()

    def get(self, pid):
        with self.lock:
            return self.conn.execute(
                "SELECT action, original_qty, last_qty FROM state WHERE id=?", (pid,)
            ).fetchone()

    def record_zero_action(self, pid, sku, cur_qty):
        with self.lock:
            row = self.conn.execute("SELECT original_qty FROM state WHERE id=?", (pid,)).fetchone()
            existing = row[0] if row else None
            if existing is not None and existing > 0:
                orig_qty = existing
            elif cur_qty and cur_qty > 0:
                orig_qty = int(cur_qty)
            else:
                orig_qty = None

            self.conn.execute("""
                INSERT INTO state (id, sku, action, last_qty, original_qty, updated_at)
                VALUES (?, ?, 'zeroed', 0, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    sku = excluded.sku, action = 'zeroed', last_qty = 0,
                    original_qty = CASE
                        WHEN state.original_qty IS NOT NULL AND state.original_qty > 0
                            THEN state.original_qty
                        WHEN excluded.original_qty IS NOT NULL AND excluded.original_qty > 0
                            THEN excluded.original_qty
                        ELSE COALESCE(state.original_qty, excluded.original_qty)
                    END,
                    updated_at = excluded.updated_at
            """, (pid, sku, orig_qty, datetime.now(timezone.utc).isoformat()))

    def record_restore_action(self, pid, sku, restored_qty):
        with self.lock:
            self.conn.execute(
                "UPDATE state SET action='restored', last_qty=?, updated_at=? WHERE id=?",
                (restored_qty, datetime.now(timezone.utc).isoformat(), pid))

    def log_history(self, pid, action, old_qty, new_qty, result):
        with self.lock:
            self.conn.execute(
                "INSERT INTO history (product_id, action, old_qty, new_qty, result, ts) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (pid, action, old_qty, new_qty, result, datetime.now(timezone.utc).isoformat()))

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
    envf = BASE_DIR / ".env"
    if envf.exists(): shutil.copy2(envf, bdir / envf.name)
    if DB_PATH.exists():
        DB.checkpoint()
        shutil.copy2(DB_PATH, bdir / DB_PATH.name)
    write_to_log_file("INFO", f"Backup created: {bdir.name}")
    return bdir

def list_backups():
    if not BACKUPS_DIR.exists(): return []
    return [d for d in sorted(BACKUPS_DIR.iterdir(), reverse=True) if d.is_dir()]

# ============================================================
# 8. [DIAG-1] API Error Parser
# ============================================================
class APIErrorParser:
    """يفكك رسائل خطأ EasyOrders Validation."""
    # مثال: Key: 'updateProductDto.Price' Error:Field validation for 'Price' failed
    VALIDATION_PATTERN = re.compile(
        r"Key:\s*'[\w]+\.(\w+)'\s*Error:Field validation for\s*'(\w+)'",
        re.IGNORECASE
    )

    @classmethod
    def parse_missing_fields(cls, body):
        """يستخرج قائمة الحقول المفقودة."""
        if not body: return []
        return list(set(m[0] for m in cls.VALIDATION_PATTERN.findall(body)))

    @classmethod
    def classify(cls, status_code, body):
        """تصنيف الخطأ إلى فئة معروفة."""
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
        """وصف مقروء لكل فئة."""
        mapping = {
            "OK":                     "✅ نجح",
            "AUTH_INVALID_KEY":       "🔑 مفتاح API خاطئ",
            "AUTH_NO_PERMISSION":     "🚫 صلاحيات ناقصة (products:update)",
            "NOT_FOUND":              "❓ المنتج غير موجود",
            "RATE_LIMIT":             "⏱️ تجاوز حد الطلبات",
            "NETWORK_ERROR":          "🌐 خطأ شبكة",
            "SERVER_ERROR":           "💥 خطأ سيرفر EasyOrders",
            "VALIDATION_UNKNOWN":     "⚠️ خطأ Validation غير معروف",
        }
        if category.startswith("VALIDATION_MISSING:"):
            fields = category.split(":", 1)[1]
            return f"📋 حقول مطلوبة مفقودة: {fields}"
        return mapping.get(category, category)


# ============================================================
# 9. [DIAG-2] Payload Builder + Learned Fields
# ============================================================
class PayloadBuilder:
    """
    يبني payload ذكي.
    يتعلم الحقول الإجبارية من أخطاء 400 ويحفظها.
    """
    def __init__(self, learned_fields=None):
        self.required = set(learned_fields or [])
        self.lock = threading.Lock()

    def learn(self, fields):
        """تعلم حقول جديدة. Returns قائمة الحقول المكتشفة حديثاً."""
        with self.lock:
            new = set(fields) - self.required
            self.required.update(fields)
            return sorted(new)

    def get_learned(self):
        with self.lock:
            return sorted(self.required)

    def reset(self):
        with self.lock:
            self.required = set()

    def build(self, product, action_key, target_qty):
        """
        يبني payload كامل مع كل الحقول الإجبارية المعروفة.
        """
        payload = {"name": safe(product.get("name"))}

        # [DIAG-2] أضف الحقول الإجبارية المكتشفة
        for field in self.required:
            fl = field.lower()
            if fl == "price":
                payload["price"] = product.get("price", 0) or 0
            elif fl == "sale_price":
                payload["sale_price"] = product.get("sale_price", 0) or 0
            elif fl == "slug":
                payload["slug"] = safe(product.get("slug"))
            elif fl == "thumb":
                payload["thumb"] = safe(product.get("thumb"))
            elif fl == "description":
                payload["description"] = safe(product.get("description"))
            elif fl == "sku":
                payload["sku"] = safe(product.get("sku"))
            elif fl == "taager_code":
                payload["taager_code"] = safe(product.get("taager_code"))

        if target_qty is not None:
            payload["quantity"] = int(target_qty)

        if action_key == "zero":
            payload["track_stock"] = True
            payload["disable_orders_for_no_stock"] = True
        elif action_key == "restore":
            payload["track_stock"] = True
            payload["disable_orders_for_no_stock"] = False
        elif action_key == "enable_track":
            payload["track_stock"] = True
            payload["disable_orders_for_no_stock"] = True
        elif action_key == "disable_track":
            payload["track_stock"] = False
            payload["disable_orders_for_no_stock"] = False
        elif action_key == "archive":
            payload["quantity"] = 0
            payload["disable_orders_for_no_stock"] = True
            payload["hidden"] = True
        elif action_key == "unarchive":
            payload["hidden"] = False

        return payload


# ============================================================
# 10. [DIAG-4] Diagnostic Collector
# ============================================================
class DiagnosticCollector:
    """يجمع نتائج التشغيل ويصنّفها."""
    def __init__(self):
        self.lock = threading.Lock()
        self.total = 0
        self.success = 0
        self.failed = 0
        self.skipped = 0
        self.errors = Counter()
        self.error_samples = {}      # category -> [(name, body)]
        self.learned_fields = []
        self.action_key = ""
        self.duration = 0.0
        self.timestamp = datetime.now(timezone.utc).isoformat()

    def add(self, status, category, name="", body=""):
        with self.lock:
            self.total += 1
            if status == "ok":
                self.success += 1
            elif status == "skip":
                self.skipped += 1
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
            }


# ============================================================
# 11. HTTP helpers
# ============================================================
def _safe_body(r, max_len=400):
    try: return (r.text or "")[:max_len]
    except Exception: return ""

def _parse_retry_after(r, default=5):
    try:
        v = r.headers.get("Retry-After")
        if v is None: return default
        return max(1, int(float(v)))
    except Exception: return default

# ============================================================
# 12. Pulls
# ============================================================
def fetch_page(url, headers, params):
    wait = GET_BUCKET.consume()
    if wait > 0: time.sleep(wait)
    try:
        r = SESSION.get(url, headers=headers, params=params, timeout=(5.0, 15.0))
        if r.status_code == 200:
            if not r.content or not r.content.strip(): return None
            return r.json()
        elif r.status_code == 429:
            wait = _parse_retry_after(r)
            GET_BUCKET.penalize(wait); time.sleep(wait)
        return None
    except Exception: return None

def pull_easyorders(progress=None):
    if not EO_KEY: return None, "EASYORDERS_API_KEY missing"
    all_products, seen_ids = [], set()
    page = 1
    while page <= 100:
        params = {"limit": 100, "page": page, "fields": EO_FIELDS}
        data = fetch_page(f"{EO_BASE}/products", EO_HEADERS, params)
        if not data: break
        items = data if isinstance(data, list) else data.get("data", [])
        if not items: break
        for p in items:
            pid = p.get("id")
            if pid:
                if pid not in seen_ids:
                    seen_ids.add(pid); all_products.append(p)
            else:
                write_to_log_file("WARNING", f"EO item skipped (no ID): {p.get('name')}")
        if progress: progress(f"EasyOrders page {page} — total {len(all_products)}")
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

    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = {ex.submit(fetch_page, f"{TG_BASE}/products", TG_HEADERS,
                             {"country": country, "pageSize": 50, "page": p}): p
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
        any_avail = False
        for v in prod.get("variants", []):
            sku = v.get("sku")
            if not sku: continue
            is_av = str(v.get("availability", "")).lower() in TG_AVAILABLE_VALUES
            if is_av: any_avail = True
            key = norm_sku(sku)
            if key not in by_sku or (is_av and not by_sku[key]["available"]):
                by_sku[key] = {"raw_sku": sku, "available": is_av, "name_ar": pname}
        if pname:
            nk = clean_name(pname)
            if nk and (nk not in by_name or (any_avail and not by_name[nk]["available"])):
                by_name[nk] = {"available": any_avail, "name_ar": pname}
    return by_sku, by_name, total, None

# ============================================================
# 13. Matching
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
# 14. التصنيف الدقيق
# ============================================================
def _classify_matched(entry_available, q, t, d):
    if not entry_available:
        if q == 0 and t and d:
            return "skip", "correctly_zeroed"
        return "zero", f"needs_zeroing_q{q}_t{int(t)}_d{int(d)}"

    if q > 0 and t and not d:
        return "skip", "correctly_active"

    if q > 0 and not t:
        return "review", f"incomplete_track_off_q{q}_d{int(d)}"

    if q > 0 and t and d:
        return "restore", f"disabled_flag_on_q{q}"

    return "restore", f"needs_restore_q0_t{int(t)}_d{int(d)}"

def run_comparison(eo_products, tg_by_sku, tg_by_name, cfg, stop_check=None, progress=None):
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

    with ThreadPoolExecutor(max_workers=8) as ex:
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

            if m["found"]:
                bucket, reason = _classify_matched(
                    m["entry"].get("available", False), eo_qty, eo_track, eo_disable)
            else:
                if not is_tg:
                    bucket, reason = "review", "local_protected_product"
                else:
                    dt = parse_date(safe(p.get("created_at")))
                    age = days_since(dt)
                    if age and age >= archive_days:
                        bucket, reason = "archive", f"taager_orphan_old_{age}d"
                    else:
                        bucket, reason = "review", "taager_not_in_catalog"

            record = {
                "id": pid, "name": name, "sku": sku, "quantity": eo_qty,
                "track_stock": eo_track, "disable_orders": eo_disable,
                "created_at": safe(p.get("created_at")),
                "match_type": m["match_type"],
                "confidence": round(m["confidence"], 3),
                "match_details": m["details"], "reason": reason,
                "taager_available": m["entry"]["available"] if m["entry"] else None,
                # [DIAG] احتفظ بالمنتج الكامل للاستخدام في PATCH
                "_raw": p,
            }
            buckets[bucket].append(record)
            if progress and i % 250 == 0: progress(f"Compared {i}/{len(eo_products)}...")

    return buckets, match_stats

# ============================================================
# 15. Actions
# ============================================================
ACTIONS = {
    "zero":          {"label": "🔴 Zero Stock",       "quantity_target": 0},
    "restore":       {"label": "🟢 Restore + Activate","quantity_target": None},
    "enable_track":  {"label": "⚙️ Enable Track",      "quantity_target": None},
    "disable_track": {"label": "⚠️ Disable Track",     "quantity_target": None},
    "archive":       {"label": "📦 Archive",           "quantity_target": 0},
    "unarchive":     {"label": "👁️ Unarchive",         "quantity_target": None},
}

# [DIAG-3] Patcher يستخدم PayloadBuilder + Auto-Retry
class SmartPatcher:
    def __init__(self, builder):
        self.builder = builder

    def _do_patch(self, url, payload):
        try:
            r = SESSION.patch(url, headers=EO_HEADERS, json=payload, timeout=20)
            if r.status_code == 429:
                wait = _parse_retry_after(r)
                PATCH_BUCKET.penalize(wait)
                return {"ok": False, "status": 429, "body": f"Rate-limited (waited {wait}s)",
                        "category": "RATE_LIMIT"}
            return {
                "ok": 200 <= r.status_code < 300,
                "status": r.status_code,
                "body": _safe_body(r, 400),
                "category": APIErrorParser.classify(r.status_code, _safe_body(r, 400))
            }
        except requests.RequestException as e:
            return {"ok": False, "status": -1, "body": str(e)[:400],
                    "category": "NETWORK_ERROR"}

    def patch(self, product, sku, target_qty, action_key):
        """
        [DIAG-3] مسار مزدوج:
          1. جرّب مع الحقول الحالية (product endpoint)
          2. إذا فشل بـ 400 ورسالة validation → تعلّم + أعد المحاولة
          3. إذا فشل نهائياً وكان يمكن استخدام stock → fallback
        """
        wait = PATCH_BUCKET.consume()
        if wait > 0: time.sleep(wait)

        pid = product.get("id")
        url = f"{EO_BASE}/products/{pid}"

        # --- المحاولة 1: بالمعرفة الحالية ---
        payload = self.builder.build(product, action_key, target_qty)
        result = self._do_patch(url, payload)
        if result["ok"]:
            return result

        # --- المحاولة 2 (Auto-Retry): إذا فشل بـ 400 validation ---
        if result["status"] == 400:
            missing = APIErrorParser.parse_missing_fields(result["body"])
            if missing:
                newly_learned = self.builder.learn(missing)
                if newly_learned:
                    write_to_log_file("INFO",
                        f"Learned required fields: {newly_learned}")
                # إعادة بناء payload مع الحقول الجديدة
                payload2 = self.builder.build(product, action_key, target_qty)
                # تأكد من إضافة الحقول الجديدة
                if sku and "sku" in [f.lower() for f in missing] and "sku" not in payload2:
                    payload2["sku"] = sku

                result2 = self._do_patch(url, payload2)
                if result2["ok"]:
                    result2["learned"] = newly_learned
                    result2["body"] = (result2["body"] or "") + f" [learned:{','.join(newly_learned)}]"
                    return result2
                result2["learned"] = newly_learned
                result = result2  # استخدم النتيجة الجديدة

        # --- Fallback: stock endpoint (لتصفير فقط) ---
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
# 16. GUI
# ============================================================
import customtkinter as ctk
from tkinter import ttk, messagebox

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

# [DIAG-5] نافذة التشخيص التفاعلية
class DiagnosticWindow(ctk.CTkToplevel):
    def __init__(self, parent, summary, saver_callback=None):
        super().__init__(parent)
        self.title("🔬 Diagnostic Report — TVS v8.7.0")
        self.geometry("950x750")
        self.minsize(800, 600)
        self.summary = summary
        self.saver_callback = saver_callback

        # Header
        head = ctk.CTkFrame(self, fg_color="#1a1a2e", height=60)
        head.pack(fill="x", padx=10, pady=(10, 5))
        head.pack_propagate(False)
        ctk.CTkLabel(head, text="🔬 Diagnostic Report",
                     font=ctk.CTkFont(size=20, weight="bold")).pack(side="left", padx=20, pady=15)
        ctk.CTkLabel(head, text=f"Action: {summary.get('action_key', '?')} | "
                                f"Duration: {summary.get('duration', 0):.1f}s",
                     font=ctk.CTkFont(size=12), text_color="#8ab4f8"
                     ).pack(side="right", padx=20, pady=15)

        # KPI cards
        kpi_row = ctk.CTkFrame(self, fg_color="transparent")
        kpi_row.pack(fill="x", padx=10, pady=5)
        for label, value, color in [
            ("Total",    summary.get("total", 0),   "#c0c0c0"),
            ("Success",  summary.get("success", 0), "#4ade80"),
            ("Failed",   summary.get("failed", 0),  "#f87171"),
            ("Skipped",  summary.get("skipped", 0), "#fbbf24"),
        ]:
            cell = ctk.CTkFrame(kpi_row)
            cell.pack(side="left", padx=4, expand=True, fill="x")
            ctk.CTkLabel(cell, text=str(value),
                         font=ctk.CTkFont(size=26, weight="bold"),
                         text_color=color).pack(pady=(6, 2))
            ctk.CTkLabel(cell, text=label, font=ctk.CTkFont(size=11)
                         ).pack(pady=(0, 6))

        # Learned fields
        learned = summary.get("learned_fields", [])
        lf = ctk.CTkFrame(self, fg_color="#0d2818" if learned else "#1a1a2e")
        lf.pack(fill="x", padx=10, pady=5)
        ctk.CTkLabel(lf, text="🧠 Learned Required Fields (هذا التشغيل):",
                     font=ctk.CTkFont(size=13, weight="bold"),
                     text_color="#4ade80").pack(anchor="w", padx=15, pady=(8, 2))
        ctk.CTkLabel(lf,
                     text=", ".join(learned) if learned else "لا شيء جديد — النظام يعرف كل الحقول.",
                     font=ctk.CTkFont(size=12)).pack(anchor="w", padx=15, pady=(0, 8))

        # Error breakdown
        err_frame = ctk.CTkFrame(self)
        err_frame.pack(fill="both", expand=True, padx=10, pady=5)
        ctk.CTkLabel(err_frame, text="📊 Error Breakdown",
                     font=ctk.CTkFont(size=14, weight="bold")
                     ).pack(anchor="w", padx=15, pady=(10, 5))

        errors = summary.get("errors", {})
        samples = summary.get("error_samples", {})

        if not errors:
            ctk.CTkLabel(err_frame, text="✅ لا أخطاء في هذا التشغيل!",
                         font=ctk.CTkFont(size=14), text_color="#4ade80"
                         ).pack(pady=20)
        else:
            for cat, count in sorted(errors.items(), key=lambda x: -x[1]):
                row = ctk.CTkFrame(err_frame, fg_color="#2b1a1a")
                row.pack(fill="x", padx=15, pady=3)
                ctk.CTkLabel(row,
                             text=f"  × {count}  —  {APIErrorParser.humanize(cat)}",
                             font=ctk.CTkFont(size=12, weight="bold"),
                             text_color="#f87171").pack(anchor="w", padx=10, pady=(6, 2))

                # عيّنات
                for name, body in samples.get(cat, [])[:3]:
                    sample_row = ctk.CTkFrame(row, fg_color="#1a0d0d")
                    sample_row.pack(fill="x", padx=25, pady=1)
                    ctk.CTkLabel(sample_row, text=f"• {name}",
                                 font=ctk.CTkFont(size=10),
                                 text_color="#c0c0c0").pack(anchor="w", padx=8, pady=(2, 0))
                    if body:
                        ctk.CTkLabel(sample_row, text=f"   {body[:120]}",
                                     font=ctk.CTkFont(size=9),
                                     text_color="#888").pack(anchor="w", padx=8, pady=(0, 4))

        # Suggestions
        sug = ctk.CTkFrame(self, fg_color="#1a1a2e")
        sug.pack(fill="x", padx=10, pady=5)
        ctk.CTkLabel(sug, text="💡 توصيات:",
                     font=ctk.CTkFont(size=13, weight="bold"),
                     text_color="#8ab4f8").pack(anchor="w", padx=15, pady=(8, 2))
        suggestions = self._build_suggestions(summary)
        for s in suggestions:
            ctk.CTkLabel(sug, text=f"  • {s}", font=ctk.CTkFont(size=11),
                         text_color="#c0c0c0", justify="left"
                         ).pack(anchor="w", padx=20, pady=1)
        ctk.CTkLabel(sug, text="", font=ctk.CTkFont(size=10)).pack(pady=2)

        # Buttons
        btn_row = ctk.CTkFrame(self, fg_color="transparent")
        btn_row.pack(fill="x", padx=10, pady=(5, 10))
        ctk.CTkButton(btn_row, text="📋 نسخ التقرير", width=140,
                      command=self._copy_report).pack(side="left", padx=5)
        ctk.CTkButton(btn_row, text="💾 حفظ كـ JSON", width=140,
                      command=self._save_json).pack(side="left", padx=5)
        ctk.CTkButton(btn_row, text="إغلاق", width=100,
                      fg_color="#6c757d", command=self.destroy).pack(side="right", padx=5)

    def _build_suggestions(self, s):
        out = []
        errs = s.get("errors", {})
        for cat, cnt in errs.items():
            if cat == "RATE_LIMIT":
                out.append("خفّض معدل الطلبات: عدّل PATCH_BUCKET إلى rate=0.4, capacity=4")
            elif cat.startswith("VALIDATION_MISSING"):
                fields = cat.split(":", 1)[1]
                out.append(f"حقول ناقصة ({fields}) — أُضيفت تلقائياً للمحاولة التالية")
            elif cat == "AUTH_INVALID_KEY":
                out.append("راجع EASYORDERS_API_KEY في ملف .env")
            elif cat == "AUTH_NO_PERMISSION":
                out.append("المفتاح لا يملك صلاحية products:update — أنشئ مفتاحاً جديداً")
            elif cat == "NOT_FOUND":
                out.append("بعض المنتجات مُحذوفة من EasyOrders — أعد Pull EasyOrders")
            elif cat == "NETWORK_ERROR":
                out.append("تحقق من اتصال الإنترنت / VPN")
            elif cat == "SERVER_ERROR":
                out.append("خطأ من EasyOrders — أعد المحاولة بعد 5 دقائق")
        if not out:
            out.append("كل شيء يعمل بشكل صحيح ✅")
        return out

    def _copy_report(self):
        try:
            txt = json.dumps(self.summary, ensure_ascii=False, indent=2)
            self.clipboard_clear(); self.clipboard_append(txt)
            messagebox.showinfo("Copied", "Report copied to clipboard", parent=self)
        except Exception: pass

    def _save_json(self):
        try:
            ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            p = REPORTS_DIR / f"diagnostic_{ts}.json"
            p.write_text(json.dumps(self.summary, ensure_ascii=False, indent=2),
                         encoding="utf-8")
            messagebox.showinfo("Saved", f"Saved:\n{p}", parent=self)
        except Exception as e:
            messagebox.showerror("Error", str(e), parent=self)


class TVSApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("TVS v8.7.0 — Diagnostic Engine")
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

        # [DIAG-2] PayloadBuilder مع الحقول المحفوظة
        self.builder = PayloadBuilder(learned_fields=self.cfg.get("learned_fields", []))
        self.patcher = SmartPatcher(self.builder)
        self.last_summary = None

        self._build_ui()

        self.log(f"TVS v8.7.0 started at {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
        self.log(f"Base: {BASE_DIR}")
        if EO_KEY: self.log("EasyOrders API key: Loaded", "success")
        else: self.log("EasyOrders API key: MISSING", "error")
        if TG_KEY: self.log(f"Taager API key: Loaded", "success")
        else: self.log("Taager API key: MISSING", "error")
        learned = self.builder.get_learned()
        if learned:
            self.log(f"🧠 Learned fields from previous runs: {', '.join(learned)}", "info")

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
        ctk.CTkLabel(header, text="🚀 TVS v8.7.0 — Diagnostic Engine",
                     font=ctk.CTkFont(size=20, weight="bold")).pack(side="left", padx=20, pady=15)
        self.keys_status = ctk.CTkLabel(
            header, text=f"EasyOrders: {'✓' if EO_KEY else '✗'}    Taager: {'✓' if TG_KEY else '✗'}",
            font=ctk.CTkFont(size=12),
            text_color="#28a745" if (EO_KEY and TG_KEY) else "#dc3545")
        self.keys_status.pack(side="right", padx=20, pady=15)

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

        title_row = ctk.CTkFrame(frame, fg_color="transparent")
        title_row.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 4))
        ctk.CTkLabel(title_row, text="📟 Live Log",
                     font=ctk.CTkFont(size=14, weight="bold")).pack(side="left")
        ctk.CTkButton(title_row, text="📋", width=32, height=24,
                      command=self._copy_log).pack(side="right", padx=2)
        ctk.CTkButton(title_row, text="🗑", width=32, height=24, fg_color="#dc3545",
                      command=self._clear_log).pack(side="right", padx=2)

        import tkinter as tk
        container = ctk.CTkFrame(frame, fg_color="#000000")
        container.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 8))
        container.grid_rowconfigure(0, weight=1); container.grid_columnconfigure(0, weight=1)
        self.log_box = tk.Text(container, wrap="word", bg="#000", fg="#c0c0c0",
                               font=("Consolas", 9), state="disabled", relief="flat")
        self.log_box.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(container, orient="vertical", command=self.log_box.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        self.log_box.configure(yscrollcommand=vsb.set)

    def _build_data_section(self):
        frame = ctk.CTkFrame(self.main); frame.pack(fill="x", pady=5)
        ctk.CTkLabel(frame, text="📥 Step 1 — Pull Data",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", padx=15, pady=(10, 5))
        row = ctk.CTkFrame(frame, fg_color="transparent"); row.pack(fill="x", padx=15, pady=10)

        self.pull_easy_btn = ctk.CTkButton(row, text="📦 Pull EasyOrders", width=180, height=42,
                                           fg_color="#28a745", font=ctk.CTkFont(size=13, weight="bold"),
                                           command=self._do_pull_easy)
        self.pull_easy_btn.pack(side="left", padx=5)
        self.easy_count_lbl = ctk.CTkLabel(row, text="0", font=ctk.CTkFont(size=12))
        self.easy_count_lbl.pack(side="left", padx=5)

        ctk.CTkFrame(row, width=20, fg_color="transparent").pack(side="left")

        self.pull_tg_btn = ctk.CTkButton(row, text="🛒 Pull Taager", width=180, height=42,
                                         fg_color="#007bff", font=ctk.CTkFont(size=13, weight="bold"),
                                         command=self._do_pull_taager)
        self.pull_tg_btn.pack(side="left", padx=5)
        self.tg_count_lbl = ctk.CTkLabel(row, text="0", font=ctk.CTkFont(size=12))
        self.tg_count_lbl.pack(side="left", padx=5)

    def _build_config_section(self):
        frame = ctk.CTkFrame(self.main); frame.pack(fill="x", pady=5)
        ctk.CTkLabel(frame, text="⚙ Step 2 — Matching Configuration",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", padx=15, pady=(10, 5))

        opts = ctk.CTkFrame(frame, fg_color="transparent"); opts.pack(fill="x", padx=15, pady=5)
        self.var_sku_exact = ctk.BooleanVar(value=self.cfg["use_sku_exact"])
        self.var_sku_sig   = ctk.BooleanVar(value=self.cfg["use_sku_signature"])
        self.var_name_exact = ctk.BooleanVar(value=self.cfg["use_name_exact"])
        self.var_name_fuzzy = ctk.BooleanVar(value=self.cfg["use_name_fuzzy"])
        for text, var in [("SKU Exact", self.var_sku_exact), ("SKU Signature", self.var_sku_sig),
                          ("Name Exact", self.var_name_exact), ("Name Fuzzy", self.var_name_fuzzy)]:
            ctk.CTkCheckBox(opts, text=text, variable=var,
                            font=ctk.CTkFont(size=12)).pack(side="left", padx=8)

        sliders = ctk.CTkFrame(frame, fg_color="transparent"); sliders.pack(fill="x", padx=15, pady=8)

        ctk.CTkLabel(sliders, text="Fuzzy Min:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.fuzzy_val_lbl = ctk.CTkLabel(sliders, text=f"{int(self.cfg['name_fuzzy_min']*100)}%",
                                          font=ctk.CTkFont(size=12, weight="bold"), width=45)
        self.fuzzy_val_lbl.pack(side="left", padx=2)
        self.fuzzy_slider = ctk.CTkSlider(sliders, from_=0.5, to=1.0, width=140,
                                          command=lambda v: self.fuzzy_val_lbl.configure(text=f"{int(float(v)*100)}%"))
        self.fuzzy_slider.set(self.cfg["name_fuzzy_min"]); self.fuzzy_slider.pack(side="left", padx=5)

        ctk.CTkFrame(sliders, width=15, fg_color="transparent").pack(side="left")
        ctk.CTkLabel(sliders, text="Min Conf:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.conf_val_lbl = ctk.CTkLabel(sliders, text=f"{int(self.cfg['min_confidence']*100)}%",
                                         font=ctk.CTkFont(size=12, weight="bold"), width=45)
        self.conf_val_lbl.pack(side="left", padx=2)
        self.conf_slider = ctk.CTkSlider(sliders, from_=0.5, to=1.0, width=140,
                                         command=lambda v: self.conf_val_lbl.configure(text=f"{int(float(v)*100)}%"))
        self.conf_slider.set(self.cfg["min_confidence"]); self.conf_slider.pack(side="left", padx=5)

        ctk.CTkFrame(sliders, width=15, fg_color="transparent").pack(side="left")
        ctk.CTkLabel(sliders, text="Archive:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.archive_entry = ctk.CTkEntry(sliders, width=60)
        self.archive_entry.insert(0, str(self.cfg["archive_age_days"]))
        self.archive_entry.pack(side="left", padx=5)

        ctk.CTkFrame(sliders, width=15, fg_color="transparent").pack(side="left")
        ctk.CTkLabel(sliders, text="Restore Qty:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.restore_qty_entry = ctk.CTkEntry(sliders, width=60)
        self.restore_qty_entry.insert(0, str(self.cfg["default_restore_qty"]))
        self.restore_qty_entry.pack(side="left", padx=5)

        # [DIAG-6] Reset Learned
        reset_row = ctk.CTkFrame(frame, fg_color="transparent"); reset_row.pack(fill="x", padx=15, pady=(0, 8))
        self.learned_lbl = ctk.CTkLabel(reset_row,
            text=f"🧠 Learned: {', '.join(self.builder.get_learned()) or 'لا شيء'}",
            font=ctk.CTkFont(size=11), text_color="#8ab4f8")
        self.learned_lbl.pack(side="left", padx=5)
        ctk.CTkButton(reset_row, text="🔄 Reset Learned Fields", width=170, height=28,
                      fg_color="#6c757d", font=ctk.CTkFont(size=11),
                      command=self._reset_learned).pack(side="right", padx=5)

    def _build_actions_section(self):
        frame = ctk.CTkFrame(self.main, fg_color="transparent"); frame.pack(fill="x", pady=10)
        self.run_btn = ctk.CTkButton(frame, text="▶️ Run Comparison", width=220, height=45,
                                     font=ctk.CTkFont(size=14, weight="bold"),
                                     fg_color="#28a745", hover_color="#218838",
                                     command=self._do_run)
        self.run_btn.pack(side="left", padx=5)
        self.save_cfg_btn = ctk.CTkButton(frame, text="💾 Save Config", width=120, height=45,
                                          command=self._save_config)
        self.save_cfg_btn.pack(side="left", padx=5)
        self.save_report_btn = ctk.CTkButton(frame, text="📄 Save Report", width=120, height=45,
                                             state="disabled", command=self._save_report)
        self.save_report_btn.pack(side="left", padx=5)
        # [DIAG-5] Show last diagnostic
        self.diag_btn = ctk.CTkButton(frame, text="🔬 آخر تشخيص", width=140, height=45,
                                      fg_color="#17a2b8", state="disabled",
                                      command=self._show_last_diag)
        self.diag_btn.pack(side="left", padx=5)
        self.progress_bar = ctk.CTkProgressBar(self.main)
        self.progress_bar.pack(fill="x", padx=15, pady=5); self.progress_bar.set(0)

    def _build_results_section(self):
        frame = ctk.CTkFrame(self.main); frame.pack(fill="both", expand=True, pady=5)
        ctk.CTkLabel(frame, text="📊 Step 3 — Results",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", padx=15, pady=(10, 5))

        self.stats_row = ctk.CTkFrame(frame, fg_color="transparent")
        self.stats_row.pack(fill="x", padx=15, pady=5)
        self.stat_lbls = {}
        for key, label, color in [
            ("skip", "✅ Skip", "#28a745"), ("zero", "🔴 Zero", "#dc3545"),
            ("restore", "🟢 Restore", "#10b981"), ("archive", "📦 Archive", "#ffc107"),
            ("review", "🛡️ Review", "#17a2b8")]:
            cell = ctk.CTkFrame(self.stats_row)
            cell.pack(side="left", padx=4, expand=True, fill="x")
            num = ctk.CTkLabel(cell, text="0", font=ctk.CTkFont(size=22, weight="bold"),
                               text_color=color)
            num.pack(pady=3)
            ctk.CTkLabel(cell, text=label, font=ctk.CTkFont(size=10)).pack(pady=2)
            self.stat_lbls[key] = num

        filt_row = ctk.CTkFrame(frame, fg_color="transparent"); filt_row.pack(fill="x", padx=15, pady=5)
        ctk.CTkLabel(filt_row, text="🔍 Search:").pack(side="left", padx=5)
        self.search_var = ctk.StringVar()
        self.search_var.trace_add("write", lambda *a: self._refresh_table())
        ctk.CTkEntry(filt_row, textvariable=self.search_var, width=220).pack(side="left", padx=5)
        ctk.CTkLabel(filt_row, text="Filter:").pack(side="left", padx=(15, 5))
        self.filter_var = ctk.StringVar(value="All")
        ctk.CTkOptionMenu(filt_row, variable=self.filter_var,
                          values=["All", "Skip", "Zero", "Restore", "Archive", "Review"],
                          command=lambda *a: self._on_filter_change()).pack(side="left", padx=5)

        table_frame = ctk.CTkFrame(frame)
        table_frame.pack(fill="both", expand=True, padx=15, pady=10)
        table_frame.grid_rowconfigure(0, weight=1); table_frame.grid_columnconfigure(0, weight=1)

        style = ttk.Style(); style.theme_use("clam")
        style.configure("Treeview", font=("Segoe UI", 9), rowheight=22,
                        background="#2b2b2b", foreground="#fff", fieldbackground="#2b2b2b")
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"))
        style.map("Treeview", background=[("selected", "#1f6aa5")])

        cols = ("name", "sku", "qty", "state", "match_type", "status")
        self.tree = ttk.Treeview(table_frame, columns=cols, show="headings",
                                 height=8, selectmode="extended")
        for c, t, w in [("name", "Product Name", 320), ("sku", "SKU", 130),
                        ("qty", "Qty", 45), ("state", "State (T/D)", 90),
                        ("match_type", "Match Type", 120), ("status", "Status", 110)]:
            self.tree.heading(c, text=t); self.tree.column(c, width=w, anchor="w")

        vsb = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns"); hsb.grid(row=1, column=0, sticky="ew")

    def _build_product_actions_section(self):
        frame = ctk.CTkFrame(self.main, fg_color="#1a1a2e"); frame.pack(fill="x", pady=5)
        ctk.CTkLabel(frame, text="⚡ Step 4 — Product Actions",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", padx=15, pady=(10, 5))
        self.action_count_lbl = ctk.CTkLabel(frame, text="Filtered: 0 products",
                                             font=ctk.CTkFont(size=13, weight="bold"),
                                             text_color="#4ade80")
        self.action_count_lbl.pack(anchor="w", padx=15, pady=2)

        btn_row = ctk.CTkFrame(frame, fg_color="transparent"); btn_row.pack(fill="x", padx=15, pady=8)
        self.action_btns = {}
        colors = {
            "zero": ("#dc3545", "#a02020"), "restore": ("#10b981", "#059669"),
            "archive": ("#6c757d", "#5a6268"), "unarchive": ("#6c757d", "#5a6268"),
            "enable_track": ("#007bff", "#0056b3"), "disable_track": ("#fd7e14", "#c56100"),
        }
        for key in ["zero", "restore", "archive", "unarchive", "enable_track", "disable_track"]:
            act = ACTIONS[key]; fg, hover = colors[key]
            btn = ctk.CTkButton(btn_row, text=act["label"], width=135, height=40,
                                font=ctk.CTkFont(size=11, weight="bold"),
                                fg_color=fg, hover_color=hover,
                                command=lambda k=key: self._do_action(k))
            btn.pack(side="left", padx=3)
            self.action_btns[key] = btn

        opts_row = ctk.CTkFrame(frame, fg_color="transparent"); opts_row.pack(fill="x", padx=15, pady=5)
        self.dry_run_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(opts_row, text="🧪 Dry-run (no actual changes)",
                        variable=self.dry_run_var,
                        font=ctk.CTkFont(size=13, weight="bold")).pack(side="left", padx=5)
        self.stop_btn = ctk.CTkButton(opts_row, text="⏹ STOP", width=100, height=32,
                                      fg_color="#dc3545", hover_color="#a02020",
                                      state="disabled", command=self._do_stop)
        self.stop_btn.pack(side="right", padx=5)
        self.action_status_lbl = ctk.CTkLabel(frame, text="", font=ctk.CTkFont(size=11),
                                              text_color="#888")
        self.action_status_lbl.pack(anchor="w", padx=15, pady=3)

    def _build_backup_section(self):
        frame = ctk.CTkFrame(self.main); frame.pack(fill="x", pady=5)
        ctk.CTkLabel(frame, text="💾 Backup & Logs",
                     font=ctk.CTkFont(size=14, weight="bold")).pack(anchor="w", padx=15, pady=(8, 4))
        row = ctk.CTkFrame(frame, fg_color="transparent"); row.pack(fill="x", padx=15, pady=8)
        ctk.CTkButton(row, text="💾 Create Backup", width=140, height=36, fg_color="#6c757d",
                      command=self._do_backup).pack(side="left", padx=5)
        ctk.CTkButton(row, text="📂 Open Backups", width=140, height=36, fg_color="#6c757d",
                      command=lambda: os.startfile(BACKUPS_DIR)).pack(side="left", padx=5)
        ctk.CTkButton(row, text="📂 Open Logs", width=140, height=36, fg_color="#6c757d",
                      command=lambda: os.startfile(LOGS_DIR)).pack(side="left", padx=5)
        self.backup_count_lbl = ctk.CTkLabel(row, text=f"{len(list_backups())} backups",
                                             font=ctk.CTkFont(size=11))
        self.backup_count_lbl.pack(side="left", padx=15)

    def _build_status_bar(self):
        bar = ctk.CTkFrame(self, height=26, fg_color="#1a1a2e")
        bar.pack(fill="x", side="bottom"); bar.pack_propagate(False)
        self.status_lbl = ctk.CTkLabel(bar, text="Ready.", font=ctk.CTkFont(size=10))
        self.status_lbl.pack(side="left", padx=15, pady=3)

    # --- Actions ---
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
                self.log(f"✅ EasyOrders: {len(products)} products loaded.", "success")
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
        if not messagebox.askyesno("Reset", "مسح كل الحقول المُتعلَّمة؟"):
            return
        self.builder.reset()
        self.cfg["learned_fields"] = []
        save_config(self.cfg)
        self.learned_lbl.configure(text="🧠 Learned: لا شيء")
        self.log("🧠 Learned fields reset.", "warning")

    def _save_config(self):
        try: age = int(self.archive_entry.get())
        except ValueError: age = 365
        try: rq = int(self.restore_qty_entry.get())
        except ValueError: rq = 50
        if rq <= 0: rq = 50

        self.cfg = {
            "use_sku_exact": self.var_sku_exact.get(),
            "use_sku_signature": self.var_sku_sig.get(),
            "sku_signature_len": 6, "sku_prefix_check": 8,
            "use_name_exact": self.var_name_exact.get(),
            "use_name_fuzzy": self.var_name_fuzzy.get(),
            "name_fuzzy_min": round(self.fuzzy_slider.get(), 2),
            "min_confidence": round(self.conf_slider.get(), 2),
            "archive_age_days": age,
            "country": self.cfg.get("country", "EGY"),
            "default_restore_qty": rq,
            "learned_fields": self.builder.get_learned(),
        }
        save_config(self.cfg)
        self.log(f"💾 Config saved.", "success")

    def _persist_learned(self):
        """يحفظ الحقول المُتعلَّمة في config بعد كل تشغيل."""
        learned = self.builder.get_learned()
        if learned != self.cfg.get("learned_fields", []):
            self.cfg["learned_fields"] = learned
            save_config(self.cfg)
            self.learned_lbl.configure(text=f"🧠 Learned: {', '.join(learned) or 'لا شيء'}")

    def _do_run(self):
        if not self.eo_products or not self.tg_by_sku:
            messagebox.showwarning("Missing Data", "Pull EasyOrders and Taager first."); return
        self.run_btn.configure(state="disabled")
        self.stop_requested = False
        self.progress_bar.set(0.2)
        self.log(f"▶️ Comparison | EO={len(self.eo_products)} TG={len(self.tg_by_sku)}")
        def worker():
            try:
                buckets, stats = run_comparison(
                    self.eo_products, self.tg_by_sku, self.tg_by_name, self.cfg,
                    stop_check=lambda: self.stop_requested, progress=self.log)
                self.results = buckets; self.match_stats = stats
                self.after(0, self._on_run_done)
            except Exception as e:
                self.log(f"❌ Error: {e}", "error")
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
        bucket_map = {"Skip": "skip", "Zero": "zero", "Restore": "restore",
                      "Archive": "archive", "Review": "review"}
        icons = {"skip": "✅ Skip", "zero": "🔴 Zero", "restore": "🟢 Restore",
                 "archive": "📦 Archive", "review": "🛡️ Review"}
        shown = 0
        for it in self.all_items:
            if filt != "All" and it.get("bucket") != bucket_map.get(filt): continue
            if search and search not in it["name"].lower() and search not in it["sku"].lower():
                continue
            t = "T" if it.get("track_stock") else "F"
            d = "T" if it.get("disable_orders") else "F"
            self.tree.insert("", "end", values=(
                it["name"][:55], it["sku"][:22], it.get("quantity", 0),
                f"{t}/{d}", it.get("match_type", ""), icons.get(it.get("bucket"), "?")))
            shown += 1
            if shown >= 500: break
        self._update_action_count()

    def _get_filtered_items(self):
        search = self.search_var.get().lower()
        filt = self.filter_var.get()
        bm = {"Skip": "skip", "Zero": "zero", "Restore": "restore",
              "Archive": "archive", "Review": "review"}
        out = []
        for it in self.all_items:
            if filt != "All" and it.get("bucket") != bm.get(filt): continue
            if search and search not in it["name"].lower() and search not in it["sku"].lower():
                continue
            out.append(it)
        return out

    def _update_action_count(self):
        n = len(self._get_filtered_items())
        self.action_count_lbl.configure(text=f"Filtered: {n:,} products")

    def _compute_restore_qty(self, pid, cur_qty):
        prev = DB.get(pid)
        if prev and prev[1] is not None and prev[1] > 0:
            return int(prev[1]), "db_original"
        if cur_qty and cur_qty > 0:
            return int(cur_qty), "cur_qty"
        return int(self.cfg.get("default_restore_qty", 50)), "default"

    def _do_action(self, action_key):
        if self.action_running:
            messagebox.showwarning("Busy", "Another action is running."); return
        filtered = self._get_filtered_items()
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

        action = ACTIONS[action_key]; n = len(filtered); dry = self.dry_run_var.get()

        if not messagebox.askyesno("Confirm",
            f"Execute '{action['label']}' on {n} products?\n"
            f"Mode: {'DRY-RUN' if dry else '⚠️ LIVE CHANGES'}"):
            return
        if not dry: create_backup(label=f"before_{action_key}")

        self.action_running = True
        self.stop_requested = False
        for b in self.action_btns.values(): b.configure(state="disabled")
        self.run_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")

        # [DIAG-4] collector جديد لكل تشغيل
        collector = DiagnosticCollector()
        collector.action_key = action_key

        def worker():
            t0 = time.time()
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
                    target_qty, src = self._compute_restore_qty(pid, cur_qty)
                elif action_key in ("zero", "archive"):
                    target_qty = 0; src = "fixed"
                else:
                    target_qty = action.get("quantity_target"); src = "action"

                if dry:
                    collector.add("ok", "DRY", full_name)
                    self.log(f"[{i}/{n}] 🧪 DRY ({action_key}): {full_name[:35]} "
                             f"| SKU={sku} | qty={target_qty} ({src})")
                else:
                    # [DIAG-3] SmartPatcher مع auto-retry
                    r = self.patcher.patch(raw if raw else {"id": pid, "name": full_name, "sku": sku},
                                            sku, target_qty, action_key)
                    if r["ok"]:
                        collector.add("ok", "OK", full_name)
                        if r.get("learned"):
                            collector.add_learned(r["learned"])
                            self.after(0, self._persist_learned)
                        if action_key == "zero":
                            DB.record_zero_action(pid, sku, cur_qty)
                        elif action_key == "restore":
                            DB.record_restore_action(pid, sku, target_qty)
                        DB.log_history(pid, action_key, cur_qty, target_qty, "OK")
                        self.log(f"[{i}/{n}] ✅ {full_name[:35]} | SKU={sku} "
                                 f"| HTTP {r['status']}", "success")
                    else:
                        cat = r.get("category", f"HTTP_{r['status']}")
                        collector.add("fail", cat, full_name, r.get("body", ""))
                        if r.get("learned"):
                            collector.add_learned(r["learned"])
                            self.after(0, self._persist_learned)
                        err = (r.get("body") or "")[:180]
                        self.log(f"[{i}/{n}] ❌ {full_name[:35]} | "
                                 f"HTTP {r['status']} | {err}", "error")
                        DB.log_history(pid, action_key, cur_qty, target_qty, f"FAIL:{r['status']}")

                self._update_progress(i, n, collector)

            DB.commit()
            collector.duration = time.time() - t0
            summary = collector.get_summary()
            self.last_summary = summary

            msg = (f"Done in {summary['duration']:.1f}s | Total: {summary['total']} | "
                   f"✅ {summary['success']} | ❌ {summary['failed']} | ⚠️ {summary['skipped']}")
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
        # [DIAG-5] افتح نافذة التشخيص تلقائياً
        DiagnosticWindow(self, summary)

    def _show_last_diag(self):
        if self.last_summary:
            DiagnosticWindow(self, self.last_summary)

    def _save_report(self):
        if not self.results: return
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        p = REPORTS_DIR / f"tvs_report_{ts}.json"
        p.write_text(json.dumps({
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "version": "8.7.0",
            "config": self.cfg,
            "learned_fields": self.builder.get_learned(),
            "summary": {k: len(v) for k, v in self.results.items()},
            "match_statistics": dict(self.match_stats),
            "details": {k: [{kk: vv for kk, vv in it.items() if kk != "_raw"} for it in v]
                        for k, v in self.results.items()}
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        self.log(f"💾 Report: {p.name}", "success")
        messagebox.showinfo("Report Saved", f"Saved to:\n{p}")

    def _do_backup(self):
        bpath = create_backup(label="manual")
        self.backup_count_lbl.configure(text=f"{len(list_backups())} backups")
        messagebox.showinfo("Backup Done", f"Created:\n{bpath.name}")

    def on_close(self):
        self.stop_requested = True
        self._persist_learned()
        DB.close()
        self.destroy()

if __name__ == "__main__":
    app = TVSApp()
    app.protocol("WM_DELETE_WINDOW", app.on_close)
    app.mainloop()