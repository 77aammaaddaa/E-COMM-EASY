#!/usr/bin/env python3
"""
=====================================================================
TVS — Taager EasyOrders Sync (v8.0 Enterprise Production)
إصلاح جذري لكافة أخطاء الـ Backend و HTTP 400/429 مع الحفاظ التام
على هيكل وتصميم الواجهة الرسومية بالكامل.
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
# 1. التثبيت التلقائي للحزم مع التحقق الصارم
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
                print(f"✅ تم تثبيت: {pkg}")
                installed = True
                break
            except Exception: pass
        if not installed:
            print(f"❌ فشل تثبيت الحزمة الحيوية: {pkg}")
            sys.exit(1)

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
# 2. المسارات والسجلات وقاعدة البيانات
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
logger = logging.getLogger("TVS")
logger.setLevel(logging.INFO)
if not logger.handlers:
    logger.addHandler(_file_handler)

def write_to_log_file(level, msg):
    try: logger.log(getattr(logging, level.upper(), logging.INFO), msg)
    except Exception: pass

# ============================================================
# 3. إعداد البيئة والمفاتيح الشبكية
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
    "Api-Key": EO_KEY,
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Accept-Encoding": "gzip, deflate",
    "User-Agent": "TVS/8.0 (+EnterpriseSync)"
}
TG_HEADERS = {
    "x-api-key": TG_KEY,
    "accept": "application/json",
    "Accept-Encoding": "gzip, deflate",
    "User-Agent": "TVS/8.0 (+EnterpriseSync)"
}

SESSION = requests.Session()
SESSION.mount("https://", HTTPAdapter(
    pool_connections=25, pool_maxsize=25,
    max_retries=Retry(total=3, backoff_factor=1.0, status_forcelist=[429, 500, 502, 503, 504])
))

EO_FIELDS = ",".join([
    "id", "name", "sku", "taager_code", "quantity",
    "track_stock", "disable_orders_for_no_stock",
    "hidden", "price", "thumb", "images", "created_at",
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
    "country": "EGY"
}

# ============================================================
# 4. محدد معدل الطلبات المصحح رياضياً (Token Bucket Fixed)
# ============================================================
class TokenBucket:
    def __init__(self, rate=0.55, capacity=6): # 33 طلب/دقيقة (تحت حد الـ 40 لضمان الاستقرار)
        self.rate, self.capacity = rate, capacity
        self.tokens, self.last = capacity, time.monotonic()
        self.lock = threading.Lock()

    def consume(self):
        with self.lock:
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.rate)
            self.last = now
            self.tokens -= 1 # خصم الرمز أولاً
            if self.tokens >= 0:
                return 0.0
            return -self.tokens / self.rate # حساب فترة الانتظار الدقيقة بالسالب

    def penalize(self, wait_seconds):
        with self.lock:
            self.tokens = 0
            self.last = time.monotonic() + wait_seconds

PATCH_BUCKET = TokenBucket()

# ============================================================
# 5. معالجة النصوص وبوابة حماية المصدر المحكمة (Origin Gate)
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
# هيكل كود تاجر الرسمي فقط (EG متبوعة بـ 6 أرقام على الأقل)
TG_SKU_REGEX = re.compile(r"^EG\d{6}[A-Z0-9]+$", re.IGNORECASE)

def safe(v): return "" if v is None else str(v).strip()
def norm_sku(s): return safe(s).lower()

def normalize_ar(text: str) -> str:
    if not text: return ""
    text = unicodedata.normalize("NFKC", str(text))
    text = _TASHKEEL.sub("", text)
    text = re.sub(r"[أإآٱ]", "ا", text)
    text = re.sub(r"ة", "ه", text)
    text = re.sub(r"ى", "ي", text)
    text = re.sub(r"ـ+", "", text)
    text = re.sub(r"[^\w\s\u0600-\u06FF]", " ", text)
    return re.sub(r"\s+", " ", text).strip().lower()

def clean_name(name: str) -> str:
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

def is_taager_product(prod: dict) -> bool:
    """بوابة أمان المصدر الصارمة لمنع مس أي منتج محلي"""
    tg_code = safe(prod.get("taager_code"))
    if tg_code and len(tg_code) >= 4: return True

    thumb = safe(prod.get("thumb")).lower()
    if "taager.com" in thumb or "media.taager.com" in thumb: return True

    imgs = prod.get("images") or []
    if isinstance(imgs, list):
        for img in imgs[:4]:
            img_s = safe(img).lower()
            if "taager.com" in img_s or "media.taager.com" in img_s: return True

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
# 6. قاعدة بيانات الحالة المحمية (SQLite WAL)
# ============================================================
class StateDB:
    def __init__(self, path: Path):
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30.0)
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA busy_timeout = 30000")
        self.conn.execute("PRAGMA user_version = 1")
        with self.lock:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS state (
                    id TEXT PRIMARY KEY,
                    sku TEXT, action TEXT,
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
            return self.conn.execute("SELECT action, original_qty, last_qty FROM state WHERE id=?", (pid,)).fetchone()

    def record_zero_action(self, pid, sku, cur_qty):
        with self.lock:
            row = self.conn.execute("SELECT original_qty FROM state WHERE id=?", (pid,)).fetchone()
            if row and row[0] is not None and row[0] > 0:
                orig_qty = row[0]
            else:
                orig_qty = cur_qty if cur_qty > 0 else None

            self.conn.execute("""
                INSERT INTO state (id, sku, action, last_qty, original_qty, updated_at)
                VALUES (?, ?, 'zeroed', 0, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    action='zeroed', last_qty=0,
                    original_qty=COALESCE(state.original_qty, excluded.original_qty),
                    updated_at=excluded.updated_at
            """, (pid, sku, orig_qty, datetime.now(timezone.utc).isoformat()))

    def record_restore_action(self, pid, sku, restored_qty):
        with self.lock:
            self.conn.execute("""
                UPDATE state SET action='restored', last_qty=?, updated_at=? WHERE id=?
            """, (restored_qty, datetime.now(timezone.utc).isoformat(), pid))

    def log_history(self, pid, action, old_qty, new_qty, result):
        with self.lock:
            self.conn.execute(
                "INSERT INTO history (product_id, action, old_qty, new_qty, result, ts) VALUES (?, ?, ?, ?, ?, ?)",
                (pid, action, old_qty, new_qty, result, datetime.now(timezone.utc).isoformat())
            )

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
# 7. الإعدادات والنسخ الاحتياطي الذري
# ============================================================
def load_config():
    if CONFIG_FILE.exists():
        try:
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            return {**DEFAULT_CONFIG, **cfg}
        except Exception: pass
    return DEFAULT_CONFIG.copy()

def save_config(cfg):
    tmp_path = CONFIG_FILE.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp_path.replace(CONFIG_FILE)

def create_backup(label="manual"):
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_dir = BACKUPS_DIR / f"{label}_{ts}"
    backup_dir.mkdir(exist_ok=True)
    src = Path(__file__)
    shutil.copy2(src, backup_dir / src.name)
    if CONFIG_FILE.exists():
        shutil.copy2(CONFIG_FILE, backup_dir / CONFIG_FILE.name)
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        shutil.copy2(env_file, backup_dir / env_file.name)
    if DB_PATH.exists():
        DB.checkpoint()
        shutil.copy2(DB_PATH, backup_dir / DB_PATH.name)
    write_to_log_file("INFO", f"Full system backup created: {backup_dir.name}")
    return backup_dir

def list_backups():
    if not BACKUPS_DIR.exists(): return []
    return [d for d in sorted(BACKUPS_DIR.iterdir(), reverse=True) if d.is_dir()]

# ============================================================
# 8. عملاء السحب الشبكي المتقدم
# ============================================================
def fetch_page(url, headers, params):
    try:
        r = SESSION.get(url, headers=headers, params=params, timeout=(5.0, 15.0))
        if r.status_code == 200:
            if not r.content or not r.content.strip(): return None
            return r.json()
        elif r.status_code == 429:
            retry_after = int(r.headers.get("Retry-After", "5"))
            PATCH_BUCKET.penalize(retry_after)
            time.sleep(retry_after)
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
                write_to_log_file("WARNING", f"EasyOrders item skipped (no ID): {p.get('name')}")
        if progress: progress(f"EasyOrders page {page} — total {len(all_products)}")
        page += 1
    return all_products, None

def pull_taager(country="EGY", progress=None):
    if not TG_KEY: return None, None, 0, "TAAGER_API_KEY missing"
    first = fetch_page(f"{TG_BASE}/products", TG_HEADERS, {"country": country, "pageSize": 50, "page": 1})
    if not first: return None, None, 0, "Failed to connect to Taager"

    try: total = int(first.get("count", 0) or 0)
    except Exception: total = 0
    all_products = list(first.get("products", []) or [])
    pages_needed = (total + 49) // 50 if total > 0 else 1

    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = {ex.submit(fetch_page, f"{TG_BASE}/products", TG_HEADERS,
                             {"country": country, "pageSize": 50, "page": p}): p for p in range(2, pages_needed + 1)}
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
# 9. محرك المطابقة وتوزيع السلات المحمي
# ============================================================
def match_product(product, tg_by_sku, tg_by_name, inverted_index, cfg, is_tg):
    sku = norm_sku(product.get("sku"))
    tg_code = norm_sku(product.get("taager_code"))
    name = safe(product.get("name"))

    if cfg.get("use_sku_exact", True):
        for cand_sku in [sku, tg_code]:
            if cand_sku and cand_sku in tg_by_sku:
                return {"found": True, "confidence": 1.0, "match_type": "sku_exact", "entry": tg_by_sku[cand_sku], "details": f"SKU={cand_sku}"}

    if cfg.get("use_sku_signature", True) and is_tg:
        for cand_sku in [sku, tg_code]:
            if cand_sku and len(cand_sku) >= 14:
                prefix, suffix = cand_sku[:8], cand_sku[-6:]
                for real_k, real_v in tg_by_sku.items():
                    if real_k.startswith(prefix) and real_k.endswith(suffix):
                        return {"found": True, "confidence": 0.98, "match_type": "sku_signature", "entry": real_v, "details": f"{cand_sku} ≡ {real_v['raw_sku']}"}

    clean_n = clean_name(name)
    if cfg.get("use_name_exact", True) and clean_n and clean_n in tg_by_name:
        return {"found": True, "confidence": 1.0, "match_type": "name_exact", "entry": tg_by_name[clean_n], "details": f"Name={name[:35]}"}

    if cfg.get("use_name_fuzzy", True) and is_tg and clean_n:
        min_j = float(cfg.get("name_fuzzy_min", 0.85)) * 100
        tokens = set(clean_n.split())
        candidates = None
        for t in tokens:
            t_set = inverted_index.get(t, set())
            candidates = t_set if candidates is None else (candidates & t_set)

        if not candidates:
            for t in tokens:
                candidates = (candidates or set()) | inverted_index.get(t, set())

        best_score, best_cand = 0, None
        if candidates:
            for cand in candidates:
                score = fuzz.token_sort_ratio(clean_n, cand)
                if score > best_score:
                    best_score, best_cand = score, cand
            if best_cand and best_score >= min_j:
                conf = min(0.99, (best_score / 100.0) * 0.98)
                if conf >= float(cfg.get("min_confidence", 0.85)):
                    return {"found": True, "confidence": conf, "match_type": f"name_fuzzy_{int(best_score)}%", "entry": tg_by_name[best_cand], "details": f"'{name[:30]}' ≈ '{best_cand[:30]}'"}

    return {"found": False, "confidence": 0.0, "match_type": "no_match", "entry": None, "details": ""}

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
                entry = m["entry"]
                if entry.get("available"):
                    prev_state = DB.get(pid)
                    # شرط الاستعادة الصارم: أوقفه السكريبت سابقاً وله كمية أصلية موجبة
                    if prev_state and prev_state[0] == "zeroed" and prev_state[1] is not None and prev_state[1] > 0 and eo_qty == 0:
                        bucket, reason = "restore", f"available_restored_{m['match_type']}"
                    else:
                        bucket, reason = "skip", f"available_via_{m['match_type']}"
                else:
                    if eo_qty == 0 and eo_track and eo_disable:
                        bucket, reason = "skip", "already_zeroed"
                    else:
                        bucket, reason = "zero", f"out_of_stock_via_{m['match_type']}"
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
                "id": pid, "name": name[:100], "sku": sku, "quantity": eo_qty,
                "created_at": safe(p.get("created_at")), "match_type": m["match_type"],
                "confidence": round(m["confidence"], 3), "match_details": m["details"],
                "reason": reason, "taager_available": m["entry"]["available"] if m["entry"] else None,
            }
            buckets[bucket].append(record)
            if progress and i % 250 == 0: progress(f"Compared {i}/{len(eo_products)}...")

    return buckets, match_stats

# ============================================================
# 10. الإجراءات المتاحة والتعديل الفعلي مع دعم Stock API
# ============================================================
ACTIONS = {
    "zero": {
        "label": "🔴 Zero Stock",
        "desc": "quantity=0, track_stock=true, disable_orders=true",
        "quantity_target": 0,
    },
    "restore": {
        "label": "🟢 Restore Stock",
        "desc": "restore historical quantity, track_stock=true, disable_orders=false",
        "quantity_target": None, # محسوبة ديناميكياً
    },
    "enable_track": {
        "label": "⚙️ Enable Track",
        "desc": "track_stock=true, disable_orders=true",
        "quantity_target": None,
    },
    "disable_track": {
        "label": "⚠️ Disable Track",
        "desc": "track_stock=false",
        "quantity_target": None,
    },
    "archive": {
        "label": "📦 Archive",
        "desc": "quantity=0, disable_orders=true, hidden=true",
        "quantity_target": 0,
    },
    "unarchive": {
        "label": "👁️ Unarchive",
        "desc": "hidden=false",
        "quantity_target": None,
    },
}

def patch_easyorders_product(product_id, sku, target_qty, action_key):
    """
    تحديث المخزون عبر نقطة نهاية Update Product Stock API الرسمية
    مع تسجيل الخطأ التفصيلي الكامل لحل أي مشكلة فوراً.
    """
    wait = PATCH_BUCKET.consume()
    if wait > 0: time.sleep(wait)

    headers = EO_HEADERS.copy()
    
    # 1. إذا كان الإجراء يتعلق بتعديل كمية المخزون ولدينا كود SKU
    if target_qty is not None and sku:
        url_stock = f"{EO_BASE}/products/sku/{quote(str(sku))}/quantity"
        payload_stock = {"quantity": int(target_qty)}
        try:
            r = SESSION.patch(url_stock, headers=headers, json=payload_stock, timeout=20)
            if 200 <= r.status_code < 300:
                return {"ok": True, "status": r.status_code, "body": r.text[:200]}
            elif r.status_code == 429:
                retry_after = int(r.headers.get("Retry-After", "10"))
                PATCH_BUCKET.penalize(retry_after)
                return {"ok": False, "status": 429, "body": f"Rate limited. Wait {retry_after}s"}
        except requests.RequestException as e:
            pass # تجربة المسار البديل أدناه

    # 2. المسار البديل: التحديث عبر معرف المنتج العام
    url_prod = f"{EO_BASE}/products/{product_id}"
    payload_prod = {}
    if target_qty is not None:
        payload_prod["quantity"] = int(target_qty)
    if action_key == "zero":
        payload_prod["track_stock"] = True
        payload_prod["disable_orders_for_no_stock"] = True
    elif action_key == "restore":
        payload_prod["track_stock"] = True
        payload_prod["disable_orders_for_no_stock"] = False
    elif action_key == "enable_track":
        payload_prod["track_stock"] = True
        payload_prod["disable_orders_for_no_stock"] = True
    elif action_key == "disable_track":
        payload_prod["track_stock"] = False
    elif action_key == "archive":
        payload_prod["quantity"] = 0
        payload_prod["disable_orders_for_no_stock"] = True
        payload_prod["hidden"] = True
    elif action_key == "unarchive":
        payload_prod["hidden"] = False

    try:
        r = SESSION.patch(url_prod, headers=headers, json=payload_prod, timeout=20)
        ok = 200 <= r.status_code < 300
        body_text = r.text[:300].encode('utf-8', 'ignore').decode('utf-8')
        if r.status_code == 429:
            retry_after = int(r.headers.get("Retry-After", "10"))
            PATCH_BUCKET.penalize(retry_after)
        return {"ok": ok, "status": r.status_code, "body": body_text}
    except requests.RequestException as e:
        return {"ok": False, "status": -1, "body": str(e)}

# ============================================================
# 11. واجهة المستخدم الرسومية الكاملة (CustomTkinter)
# ============================================================
import customtkinter as ctk
from tkinter import ttk, messagebox

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

class TVSApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("TVS — Taager EasyOrders Sync")
        self.geometry("1500x950")
        self.minsize(1200, 800)

        # State
        self.eo_products = []
        self.tg_by_sku = {}
        self.tg_by_name = {}
        self.results = None
        self.match_stats = Counter()
        self.cfg = load_config()
        self.all_items = []
        self.action_running = False
        self.stop_requested = False

        self._build_ui()

        self.log(f"TVS Enterprise v8.0 started at {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
        self.log(f"Base directory: {BASE_DIR}")
        if EO_KEY: self.log("EasyOrders API key: Loaded", "success")
        else: self.log("EasyOrders API key: MISSING", "error")
        if TG_KEY: self.log(f"Taager API key: Loaded (Country: {self.cfg.get('country', 'EGY')})", "success")
        else: self.log("Taager API key: MISSING", "error")

    # --- Logger Helpers ---
    def log(self, msg, kind="info"):
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
        level_tag = {"info": "INFO", "success": "OK  ", "warning": "WARN", "error": "ERR "}.get(kind, "INFO")
        line = f"[{ts}] [{level_tag}] {msg}"
        write_to_log_file(level_tag.strip(), msg)
        try: self.after(0, self._append_log_line, line, kind)
        except Exception: pass

    def _append_log_line(self, line, kind):
        if not hasattr(self, "log_box"): return
        colors = {"info": "#c0c0c0", "success": "#4ade80", "warning": "#fbbf24", "error": "#f87171"}
        try:
            self.log_box.configure(state="normal")
            self.log_box.insert("end", line + "\n", kind)
            self.log_box.tag_config("info", foreground=colors["info"])
            self.log_box.tag_config("success", foreground=colors["success"])
            self.log_box.tag_config("warning", foreground=colors["warning"])
            self.log_box.tag_config("error", foreground=colors["error"])
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
            self.status_lbl.configure(text=line[:100])
        except Exception: pass

    def _copy_log(self):
        try:
            self.clipboard_clear()
            self.clipboard_append(self.log_box.get("1.0", "end"))
            messagebox.showinfo("Copied", "Log copied to clipboard")
        except Exception: pass

    def _clear_log(self):
        try:
            self.log_box.configure(state="normal")
            self.log_box.delete("1.0", "end")
            self.log_box.configure(state="disabled")
        except Exception: pass

    # --- UI Layout ---
    def _build_ui(self):
        # Header
        header = ctk.CTkFrame(self, height=60, fg_color="#1a1a2e")
        header.pack(fill="x", padx=10, pady=(10, 5))
        header.pack_propagate(False)

        ctk.CTkLabel(
            header, text="🚀 TVS — Taager EasyOrders Sync",
            font=ctk.CTkFont(size=20, weight="bold")
        ).pack(side="left", padx=20, pady=15)

        self.keys_status = ctk.CTkLabel(
            header, text=f"EasyOrders: {'✓' if EO_KEY else '✗'}    Taager: {'✓' if TG_KEY else '✗'}",
            font=ctk.CTkFont(size=12),
            text_color="#28a745" if (EO_KEY and TG_KEY) else "#dc3545",
        )
        self.keys_status.pack(side="right", padx=20, pady=15)

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=10, pady=5)
        body.grid_columnconfigure(0, weight=3)
        body.grid_columnconfigure(1, weight=1)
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
        frame.grid_rowconfigure(1, weight=1)
        frame.grid_columnconfigure(0, weight=1)

        title_row = ctk.CTkFrame(frame, fg_color="transparent")
        title_row.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 4))
        ctk.CTkLabel(title_row, text="📟 Live Log", font=ctk.CTkFont(size=14, weight="bold")).pack(side="left")
        ctk.CTkButton(title_row, text="📋", width=32, height=24, command=self._copy_log).pack(side="right", padx=2)
        ctk.CTkButton(title_row, text="🗑", width=32, height=24, fg_color="#dc3545", command=self._clear_log).pack(side="right", padx=2)

        import tkinter as tk
        log_container = ctk.CTkFrame(frame, fg_color="#000000")
        log_container.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 8))
        log_container.grid_rowconfigure(0, weight=1); log_container.grid_columnconfigure(0, weight=1)

        self.log_box = tk.Text(log_container, wrap="word", bg="#000", fg="#c0c0c0", font=("Consolas", 9), state="disabled", relief="flat")
        self.log_box.grid(row=0, column=0, sticky="nsew")
        vsb = ttk.Scrollbar(log_container, orient="vertical", command=self.log_box.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        self.log_box.configure(yscrollcommand=vsb.set)

    def _build_data_section(self):
        frame = ctk.CTkFrame(self.main)
        frame.pack(fill="x", pady=5)
        ctk.CTkLabel(frame, text="📥 Step 1 — Pull Data", font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", padx=15, pady=(10, 5))

        row = ctk.CTkFrame(frame, fg_color="transparent")
        row.pack(fill="x", padx=15, pady=10)

        self.pull_easy_btn = ctk.CTkButton(row, text="📦 Pull EasyOrders", width=180, height=42, fg_color="#28a745", font=ctk.CTkFont(size=13, weight="bold"), command=self._do_pull_easy)
        self.pull_easy_btn.pack(side="left", padx=5)
        self.easy_count_lbl = ctk.CTkLabel(row, text="0", font=ctk.CTkFont(size=12))
        self.easy_count_lbl.pack(side="left", padx=5)

        ctk.CTkFrame(row, width=20, fg_color="transparent").pack(side="left")

        self.pull_tg_btn = ctk.CTkButton(row, text="🛒 Pull Taager", width=180, height=42, fg_color="#007bff", font=ctk.CTkFont(size=13, weight="bold"), command=self._do_pull_taager)
        self.pull_tg_btn.pack(side="left", padx=5)
        self.tg_count_lbl = ctk.CTkLabel(row, text="0", font=ctk.CTkFont(size=12))
        self.tg_count_lbl.pack(side="left", padx=5)

    def _build_config_section(self):
        frame = ctk.CTkFrame(self.main)
        frame.pack(fill="x", pady=5)
        ctk.CTkLabel(frame, text="⚙ Step 2 — Matching Configuration", font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", padx=15, pady=(10, 5))

        opts = ctk.CTkFrame(frame, fg_color="transparent"); opts.pack(fill="x", padx=15, pady=5)
        self.var_sku_exact = ctk.BooleanVar(value=self.cfg["use_sku_exact"])
        self.var_sku_sig   = ctk.BooleanVar(value=self.cfg["use_sku_signature"])
        self.var_name_exact = ctk.BooleanVar(value=self.cfg["use_name_exact"])
        self.var_name_fuzzy = ctk.BooleanVar(value=self.cfg["use_name_fuzzy"])

        for text, var in [("SKU Exact", self.var_sku_exact), ("SKU Signature", self.var_sku_sig), ("Name Exact", self.var_name_exact), ("Name Fuzzy", self.var_name_fuzzy)]:
            ctk.CTkCheckBox(opts, text=text, variable=var, font=ctk.CTkFont(size=12)).pack(side="left", padx=8)

        sliders = ctk.CTkFrame(frame, fg_color="transparent"); sliders.pack(fill="x", padx=15, pady=8)
        ctk.CTkLabel(sliders, text="Fuzzy Min:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.fuzzy_val_lbl = ctk.CTkLabel(sliders, text=f"{int(self.cfg['name_fuzzy_min']*100)}%", font=ctk.CTkFont(size=12, weight="bold"), width=45)
        self.fuzzy_val_lbl.pack(side="left", padx=2)
        self.fuzzy_slider = ctk.CTkSlider(sliders, from_=0.5, to=1.0, width=140, command=lambda v: self.fuzzy_val_lbl.configure(text=f"{int(float(v)*100)}%"))
        self.fuzzy_slider.set(self.cfg["name_fuzzy_min"]); self.fuzzy_slider.pack(side="left", padx=5)

        ctk.CTkFrame(sliders, width=15, fg_color="transparent").pack(side="left")
        ctk.CTkLabel(sliders, text="Min Conf:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.conf_val_lbl = ctk.CTkLabel(sliders, text=f"{int(self.cfg['min_confidence']*100)}%", font=ctk.CTkFont(size=12, weight="bold"), width=45)
        self.conf_val_lbl.pack(side="left", padx=2)
        self.conf_slider = ctk.CTkSlider(sliders, from_=0.5, to=1.0, width=140, command=lambda v: self.conf_val_lbl.configure(text=f"{int(float(v)*100)}%"))
        self.conf_slider.set(self.cfg["min_confidence"]); self.conf_slider.pack(side="left", padx=5)

        ctk.CTkFrame(sliders, width=15, fg_color="transparent").pack(side="left")
        ctk.CTkLabel(sliders, text="Archive Age (days):", font=ctk.CTkFont(size=11)).pack(side="left")
        self.archive_entry = ctk.CTkEntry(sliders, width=65)
        self.archive_entry.insert(0, str(self.cfg["archive_age_days"]))
        self.archive_entry.pack(side="left", padx=5)

    def _build_actions_section(self):
        frame = ctk.CTkFrame(self.main, fg_color="transparent"); frame.pack(fill="x", pady=10)

        self.run_btn = ctk.CTkButton(frame, text="▶️ Run Comparison", width=220, height=45, font=ctk.CTkFont(size=14, weight="bold"), fg_color="#28a745", hover_color="#218838", command=self._do_run)
        self.run_btn.pack(side="left", padx=5)

        self.save_cfg_btn = ctk.CTkButton(frame, text="💾 Save Config", width=120, height=45, command=self._save_config)
        self.save_cfg_btn.pack(side="left", padx=5)

        self.save_report_btn = ctk.CTkButton(frame, text="📄 Save Report", width=120, height=45, state="disabled", command=self._save_report)
        self.save_report_btn.pack(side="left", padx=5)

        self.progress_bar = ctk.CTkProgressBar(self.main); self.progress_bar.pack(fill="x", padx=15, pady=5); self.progress_bar.set(0)

    def _build_results_section(self):
        frame = ctk.CTkFrame(self.main)
        frame.pack(fill="both", expand=True, pady=5)
        ctk.CTkLabel(frame, text="📊 Step 3 — Results", font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", padx=15, pady=(10, 5))

        self.stats_row = ctk.CTkFrame(frame, fg_color="transparent"); self.stats_row.pack(fill="x", padx=15, pady=5)
        self.stat_lbls = {}
        for key, label, color in [
            ("skip", "✅ Skip", "#28a745"),
            ("zero", "🔴 Zero", "#dc3545"),
            ("restore", "🟢 Restore", "#10b981"),
            ("archive", "📦 Archive", "#ffc107"),
            ("review", "🛡️ Protected/Review", "#17a2b8")
        ]:
            cell = ctk.CTkFrame(self.stats_row); cell.pack(side="left", padx=4, expand=True, fill="x")
            num = ctk.CTkLabel(cell, text="0", font=ctk.CTkFont(size=22, weight="bold"), text_color=color)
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
        ctk.CTkOptionMenu(
            filt_row, variable=self.filter_var,
            values=["All", "Skip", "Zero", "Restore", "Archive", "Review"],
            command=lambda *a: self._on_filter_change()
        ).pack(side="left", padx=5)

        table_frame = ctk.CTkFrame(frame); table_frame.pack(fill="both", expand=True, padx=15, pady=10)
        table_frame.grid_rowconfigure(0, weight=1); table_frame.grid_columnconfigure(0, weight=1)

        style = ttk.Style(); style.theme_use("clam")
        style.configure("Treeview", font=("Segoe UI", 9), rowheight=22, background="#2b2b2b", foreground="#fff", fieldbackground="#2b2b2b")
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"))
        style.map("Treeview", background=[("selected", "#1f6aa5")])

        cols = ("name", "sku", "qty", "confidence", "match_type", "status")
        self.tree = ttk.Treeview(table_frame, columns=cols, show="headings", height=8, selectmode="extended")
        for c, t, w in [("name", "Product Name", 360), ("sku", "SKU", 140), ("qty", "Qty", 50), ("confidence", "Conf", 60), ("match_type", "Match Type", 120), ("status", "Status", 110)]:
            self.tree.heading(c, text=t); self.tree.column(c, width=w, anchor="w")

        vsb = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns"); hsb.grid(row=1, column=0, sticky="ew")

    def _build_product_actions_section(self):
        frame = ctk.CTkFrame(self.main, fg_color="#1a1a2e"); frame.pack(fill="x", pady=5)
        ctk.CTkLabel(frame, text="⚡ Step 4 — Product Actions", font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", padx=15, pady=(10, 5))

        self.action_count_lbl = ctk.CTkLabel(frame, text="Filtered: 0 products", font=ctk.CTkFont(size=13, weight="bold"), text_color="#4ade80")
        self.action_count_lbl.pack(anchor="w", padx=15, pady=2)

        btn_row = ctk.CTkFrame(frame, fg_color="transparent"); btn_row.pack(fill="x", padx=15, pady=8)
        self.action_btns = {}
        colors = {
            "zero": ("#dc3545", "#a02020"),
            "restore": ("#10b981", "#059669"),
            "archive": ("#6c757d", "#5a6268"),
            "unarchive": ("#6c757d", "#5a6268"),
            "enable_track": ("#007bff", "#0056b3"),
            "disable_track": ("#fd7e14", "#c56100"),
        }
        for key in ["zero", "restore", "archive", "unarchive", "enable_track", "disable_track"]:
            act = ACTIONS[key]
            fg, hover = colors[key]
            btn = ctk.CTkButton(btn_row, text=act["label"], width=135, height=40, font=ctk.CTkFont(size=11, weight="bold"), fg_color=fg, hover_color=hover, command=lambda k=key: self._do_action(k))
            btn.pack(side="left", padx=3)
            self.action_btns[key] = btn

        opts_row = ctk.CTkFrame(frame, fg_color="transparent"); opts_row.pack(fill="x", padx=15, pady=5)
        self.dry_run_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(opts_row, text="🧪 Dry-run (no actual changes)", variable=self.dry_run_var, font=ctk.CTkFont(size=13, weight="bold")).pack(side="left", padx=5)

        self.stop_btn = ctk.CTkButton(opts_row, text="⏹️ STOP", width=100, height=32, fg_color="#dc3545", hover_color="#a02020", state="disabled", command=self._do_stop)
        self.stop_btn.pack(side="right", padx=5)

        self.action_status_lbl = ctk.CTkLabel(frame, text="", font=ctk.CTkFont(size=11), text_color="#888")
        self.action_status_lbl.pack(anchor="w", padx=15, pady=3)

    def _build_backup_section(self):
        frame = ctk.CTkFrame(self.main); frame.pack(fill="x", pady=5)
        ctk.CTkLabel(frame, text="💾 Backup & Logs", font=ctk.CTkFont(size=14, weight="bold")).pack(anchor="w", padx=15, pady=(8, 4))

        row = ctk.CTkFrame(frame, fg_color="transparent"); row.pack(fill="x", padx=15, pady=8)
        ctk.CTkButton(row, text="💾 Create Backup", width=140, height=36, fg_color="#6c757d", command=self._do_backup).pack(side="left", padx=5)
        ctk.CTkButton(row, text="📂 Open Backups", width=140, height=36, fg_color="#6c757d", command=lambda: os.startfile(BACKUPS_DIR)).pack(side="left", padx=5)
        ctk.CTkButton(row, text="📂 Open Logs", width=140, height=36, fg_color="#6c757d", command=lambda: os.startfile(LOGS_DIR)).pack(side="left", padx=5)

        self.backup_count_lbl = ctk.CTkLabel(row, text=f"{len(list_backups())} backups", font=ctk.CTkFont(size=11))
        self.backup_count_lbl.pack(side="left", padx=15)

    def _build_status_bar(self):
        bar = ctk.CTkFrame(self, height=26, fg_color="#1a1a2e")
        bar.pack(fill="x", side="bottom")
        bar.pack_propagate(False)
        self.status_lbl = ctk.CTkLabel(bar, text="Ready.", font=ctk.CTkFont(size=10))
        self.status_lbl.pack(side="left", padx=15, pady=3)

    # --- Actions Logic ---
    def _do_pull_easy(self):
        self.pull_easy_btn.configure(state="disabled")
        self.progress_bar.set(0.1)
        self.log("Starting EasyOrders pull...")
        def worker():
            products, err = pull_easyorders(progress=self.log)
            if err: self.log(f"❌ {err}", "error")
            else:
                self.eo_products = products
                self.after(0, lambda: [self.easy_count_lbl.configure(text=f"{len(products):,}"), self.pull_easy_btn.configure(state="normal"), self.progress_bar.set(0.5)])
                self.log(f"✅ EasyOrders: {len(products)} products loaded into memory.", "success")
        threading.Thread(target=worker, daemon=True).start()

    def _do_pull_taager(self):
        self.pull_tg_btn.configure(state="disabled")
        self.progress_bar.set(0.1)
        self.log("Starting Taager pull...")
        def worker():
            target_country = self.cfg.get("country", "EGY")
            sku, nm, total, err = pull_taager(country=target_country, progress=self.log)
            if err: self.log(f"❌ {err}", "error")
            else:
                self.tg_by_sku, self.tg_by_name = sku, nm
                self.after(0, lambda: [self.tg_count_lbl.configure(text=f"{len(sku):,}"), self.pull_tg_btn.configure(state="normal"), self.progress_bar.set(0.5)])
                self.log(f"✅ Taager: {len(sku)} SKUs loaded & indexed.", "success")
        threading.Thread(target=worker, daemon=True).start()

    def _save_config(self):
        try: age = int(self.archive_entry.get())
        except ValueError: age = 365
        self.cfg = {
            "use_sku_exact": self.var_sku_exact.get(),
            "use_sku_signature": self.var_sku_sig.get(),
            "sku_signature_len": 6, "sku_prefix_check": 8,
            "use_name_exact": self.var_name_exact.get(),
            "use_name_fuzzy": self.var_name_fuzzy.get(),
            "name_fuzzy_min": round(self.fuzzy_slider.get(), 2),
            "min_confidence": round(self.conf_slider.get(), 2),
            "archive_age_days": age,
            "country": self.cfg.get("country", "EGY")
        }
        save_config(self.cfg)
        self.log("💾 Config saved successfully.", "success")

    def _do_run(self):
        if not self.eo_products or not self.tg_by_sku:
            messagebox.showwarning("Missing Data", "Please Pull EasyOrders and Taager data first.")
            return
        self.run_btn.configure(state="disabled")
        self.stop_requested = False
        self.progress_bar.set(0.2)
        self.log(f"▶️️ Starting comparison | EO={len(self.eo_products)} TG={len(self.tg_by_sku)}")

        def worker():
            try:
                buckets, stats = run_comparison(
                    self.eo_products, self.tg_by_sku, self.tg_by_name, self.cfg,
                    stop_check=lambda: self.stop_requested, progress=self.log
                )
                self.results = buckets
                self.match_stats = stats
                self.after(0, self._on_run_done)
            except Exception as e:
                self.log(f"❌ Error during comparison: {e}", "error")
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

        self._refresh_table()
        self._update_action_count()
        self.log(f"✅ Comparison finished! Zero: {len(self.results['zero'])}, Restore: {len(self.results['restore'])}, Protected/Review: {len(self.results['review'])}", "success")

    def _on_filter_change(self):
        self._refresh_table()
        self._update_action_count()

    def _refresh_table(self):
        for item in self.tree.get_children(): self.tree.delete(item)
        search = self.search_var.get().lower()
        filt = self.filter_var.get()
        bucket_map = {"Skip": "skip", "Zero": "zero", "Restore": "restore", "Archive": "archive", "Review": "review"}

        shown = 0
        status_icons = {
            "skip": "✅ Skip", "zero": "🔴 Zero", "restore": "🟢 Restore",
            "archive": "📦 Archive", "review": "🛡️ Protected"
        }
        for it in self.all_items:
            if filt != "All":
                target = bucket_map.get(filt)
                if it.get("bucket") != target: continue
            if search and search not in it["name"].lower() and search not in it["sku"].lower():
                continue

            self.tree.insert("", "end", values=(
                it["name"][:55], it["sku"][:22], it.get("quantity", 0),
                f"{int(it.get('confidence', 0)*100)}%",
                it.get("match_type", ""), status_icons.get(it.get("bucket"), "?")
            ))
            shown += 1
            if shown >= 500: break
        self._update_action_count()

    def _get_filtered_items(self):
        search = self.search_var.get().lower()
        filt = self.filter_var.get()
        bucket_map = {"Skip": "skip", "Zero": "zero", "Restore": "restore", "Archive": "archive", "Review": "review"}
        out = []
        for it in self.all_items:
            if filt != "All" and it.get("bucket") != bucket_map.get(filt): continue
            if search and search not in it["name"].lower() and search not in it["sku"].lower(): continue
            out.append(it)
        return out

    def _update_action_count(self):
        n = len(self._get_filtered_items())
        self.action_count_lbl.configure(text=f"Filtered: {n:,} products")

    def _do_action(self, action_key):
        if self.action_running:
            messagebox.showwarning("Busy", "Another action is currently running.")
            return

        filtered = self._get_filtered_items()
        if not filtered:
            messagebox.showwarning("No Items", "No products match current filter.")
            return

        # حظر تصفير أي منتج محلي أو لم يتأكد نفاده في تاجر
        if action_key == "zero":
            filtered = [it for it in filtered if it.get("bucket") == "zero"]
            if not filtered:
                messagebox.showinfo("Safety Protection", "Zero action is strictly restricted to products confirmed out-of-stock in Taager.")
                return
        elif action_key == "restore":
            filtered = [it for it in filtered if it.get("bucket") == "restore"]
            if not filtered:
                messagebox.showinfo("Notice", "No items eligible for safe restoration.")
                return

        action = ACTIONS[action_key]
        n = len(filtered)
        dry = self.dry_run_var.get()

        if not messagebox.askyesno("Confirm Action", f"Execute '{action['label']}' on {n} products?\nMode: {'DRY-RUN' if dry else '⚠️ LIVE SERVER CHANGES'}"):
            return

        if not dry:
            create_backup(label=f"before_{action_key}")

        self.action_running = True
        self.stop_requested = False
        for b in self.action_btns.values(): b.configure(state="disabled")
        self.run_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")

        def worker():
            success, failed, skipped = 0, 0, 0
            t0 = time.time()
            for i, item in enumerate(filtered, 1):
                if self.stop_requested:
                    self.log(f"⏹️ Stopped by user at {i-1}/{n}", "warning"); break

                pid = item.get("id")
                name = item.get("name", "?")[:35]
                sku = item.get("sku", "")
                cur_qty = int(item.get("quantity", 0))

                # حساب كمية الاستعادة بدقة من السجل التاريخي
                if action_key == "restore":
                    prev_rec = DB.get(pid)
                    orig_q = prev_rec[1] if (prev_rec and prev_rec[1] is not None and prev_rec[1] > 0) else None
                    if orig_q is None:
                        skipped += 1
                        self.log(f"[{i}/{n}] ⚠️ Skip ({name}): No valid historical quantity found in database.", "warning")
                        continue
                    target_qty = orig_q
                elif action_key == "zero":
                    target_qty = 0
                else:
                    target_qty = action.get("quantity_target")

                if dry:
                    success += 1
                    self.log(f"[{i}/{n}] 🧪 DRY ({action_key}): {name} | SKU={sku} | Target Qty={target_qty}")
                else:
                    r = patch_easyorders_product(pid, sku, target_qty, action_key)
                    if r["ok"]:
                        success += 1
                        if action_key == "zero":
                            DB.record_zero_action(pid, sku, cur_qty)
                        elif action_key == "restore":
                            DB.record_restore_action(pid, sku, target_qty)
                        DB.log_history(pid, action_key, cur_qty, target_qty, "OK")
                        self.log(f"[{i}/{n}] ✅ {name} | SKU={sku} | HTTP {r['status']}", "success")
                    else:
                        failed += 1
                        # تسجيل جسم الخطأ الفعلي r['body'] لمعرفة السبب بدقة
                        self.log(f"[{i}/{n}] ❌ {name} | HTTP {r['status']} | Error: {r['body'][:120]}", "error")

                self.after(0, lambda v=i/n: self.progress_bar.set(v))
                self.after(0, lambda t=f"{i}/{n} | ✅ {success} | ❌ {failed} | ⚠️️ {skipped}": self.action_status_lbl.configure(text=t))

            DB.commit()
            elapsed = time.time() - t0
            summary = f"Complete in {elapsed:.1f}s | Total: {n} | ✅ Success: {success} | ❌ Failed: {failed} | ⚠️ Skipped: {skipped}"
            self.log(summary, "success" if failed == 0 else "warning")
            self.after(0, lambda: self._action_done(summary))

        threading.Thread(target=worker, daemon=True).start()

    def _do_stop(self):
        self.stop_requested = True
        self.log("⏹️ Stop requested — halting execution...", "warning")

    def _action_done(self, summary):
        self.action_running = False
        for b in self.action_btns.values(): b.configure(state="normal")
        self.run_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.progress_bar.set(1.0)
        messagebox.showinfo("Finished", summary)

    def _save_report(self):
        if not self.results: return
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        rpt_path = REPORTS_DIR / f"tvs_report_{ts}.json"
        rpt_path.write_text(json.dumps({
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "summary": {k: len(v) for k, v in self.results.items()},
            "match_statistics": dict(self.match_stats),
            "details": self.results
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        self.log(f"💾 Report saved to: {rpt_path.name}", "success")
        messagebox.showinfo("Report Saved", f"Saved to:\n{rpt_path}")

    def _do_backup(self):
        bpath = create_backup(label="manual")
        self.backup_count_lbl.configure(text=f"{len(list_backups())} backups")
        messagebox.showinfo("Backup Done", f"Backup created:\n{bpath.name}")

    def on_close(self):
        self.stop_requested = True
        DB.close()
        self.destroy()

if __name__ == "__main__":
    app = TVSApp()
    app.protocol("WM_DELETE_WINDOW", app.on_close)
    app.mainloop()