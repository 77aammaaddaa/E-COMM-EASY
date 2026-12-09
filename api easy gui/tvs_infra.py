#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=====================================================================
tvs_infra.py — البنية التحتية والتنفيذ (HTTP, Rate Limiter, DB, Pullers, Patcher, Importer)
TVS v10.2.0 (Phase 1 Production Hardening)
Modules: [09] Rate Limiter, [10] HTTP Helpers, [12] State DB,
         [13] Backup, [14] Pullers, [19] Smart Patcher,
         [20] Importer, [21] Diagnostics
=====================================================================
"""

import json, time, shutil, random, zipfile, sqlite3, threading, re
from pathlib import Path
from datetime import datetime, timezone
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote
from dataclasses import dataclass, field

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from tvs_core import (
    APP_VERSION, BASE_DIR, CACHE_DIR, BACKUPS_DIR, CONFIG_FILE, DB_PATH,
    write_to_log_file, safe, norm_sku, clean_name,
    extract_taager_image_uuids,
    generate_slug, ensure_unique_slug,
    compute_selling_price, margin_safety_check,
)
from tvs_domain import (
    APIErrorParser, resolve_thumb, PayloadBuilder,
    ActionField, STOCK_FAST_ACTIONS, build_action_payload,
)


# ═══════════════════════════════════════════════════════════════════
# [09] RATE LIMITER — lock-free sleep + take-max penalize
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

# Includes supplier submit flags for strict supplier isolation (BUG-063) & native Taager linking (IMP-016)
EO_FIELDS = ",".join([
    "id", "name", "sku", "taager_code", "quantity", "track_stock",
    "disable_orders_for_no_stock", "hidden", "price", "sale_price",
    "cost_price", "slug", "description", "thumb", "images", "created_at",
    "is_taager_submit_active", "is_engzny_submit_active",
    "is_jamaica_submit_active", "is_ecombo_submit_active",
    "is_mosaweq_submit_active", "is_alturky_submit_active",
])

TG_AVAILABLE = {"available", "available_with_low_qty", "in_stock", "true", "1", "yes"}
TG_LOW_STOCK = {"available_with_low_qty"}


def make_session():
    s = requests.Session()
    s.mount("https://", HTTPAdapter(
        pool_connections=30, pool_maxsize=30,
        max_retries=Retry(
            total=2, backoff_factor=1.2,
            status_forcelist=[500, 502, 503, 504],
            allowed_methods=["GET", "POST", "PATCH"],
            respect_retry_after_header=True,
        ),
    ))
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
            "Accept-Encoding": "gzip, deflate", "User-Agent": f"TVS/{APP_VERSION}",
        }
        self.tg_headers = {
            "x-api-key": self.tg_key, "accept": "application/json",
            "Accept-Encoding": "gzip, deflate", "User-Agent": f"TVS/{APP_VERSION}",
        }
        self.eo_limiter = ServerProtectionLimiter(self.rpm)
        self.tg_limiter = ServerProtectionLimiter(self.rpm)
        self.session = make_session()


def _safe_body(r, max_len=400):
    try:
        return (r.text or "")[:max_len]
    except Exception:
        return ""


def _retry_after(r, default=12):
    try:
        v = r.headers.get("Retry-After")
        return max(1, int(float(v))) if v is not None else default
    except Exception:
        return default


# ═══════════════════════════════════════════════════════════════════
# [12] STATE DB (With Auto Schema Migration — BUG-039)
# ═══════════════════════════════════════════════════════════════════
class StateDB:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(
            str(path), check_same_thread=False, timeout=30.0, isolation_level=None
        )
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=30000")
            self.conn.execute("PRAGMA synchronous=NORMAL")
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
            self._migrate_schema()
            self.conn.executescript("""
                CREATE INDEX IF NOT EXISTS idx_hist_pid ON history(product_id);
                CREATE INDEX IF NOT EXISTS idx_hist_ts ON history(ts);
                CREATE INDEX IF NOT EXISTS idx_hist_country ON history(country);
                CREATE INDEX IF NOT EXISTS idx_hist_pid_action ON history(product_id, action);
                CREATE INDEX IF NOT EXISTS idx_state_sku ON state(sku);
                CREATE INDEX IF NOT EXISTS idx_state_country ON state(country);
                CREATE INDEX IF NOT EXISTS idx_alias_tg ON sku_aliases(tg_sku);
            """)

    def _migrate_schema(self):
        """Safely add any missing columns to older state.db files without losing history (BUG-039)."""
        migrations = {
            "history": [
                ("old_qty", "INTEGER DEFAULT 0"),
                ("new_qty", "INTEGER DEFAULT 0"),
                ("result", "TEXT DEFAULT ''"),
                ("ts", "TEXT DEFAULT ''"),
                ("country", "TEXT DEFAULT ''"),
                ("payload", "TEXT DEFAULT ''"),
            ],
            "state": [
                ("sku", "TEXT DEFAULT ''"),
                ("original_track", "INTEGER DEFAULT 1"),
                ("original_disable", "INTEGER DEFAULT 1"),
                ("original_hidden", "INTEGER DEFAULT 0"),
                ("current_qty", "INTEGER DEFAULT 0"),
                ("updated_at", "TEXT DEFAULT ''"),
            ],
        }
        for table, cols in migrations.items():
            try:
                existing = {
                    row[1]
                    for row in self.conn.execute(f'PRAGMA table_info("{table}")').fetchall()
                }
                for col, col_def in cols:
                    if col not in existing:
                        self.conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{col}" {col_def}')
                        write_to_log_file("INFO", f"DB migrated: added {table}.{col}")
            except Exception as e:
                write_to_log_file("WARNING", f"DB migration check failed for {table}: {e}")

    def log_history(self, pid, action, old_qty, new_qty, result, country="", payload=None):
        with self.lock:
            try:
                p_str = ""
                if payload:
                    try:
                        p_str = json.dumps(payload, ensure_ascii=False)[:800]
                    except Exception:
                        p_str = str(payload)[:800]
                self.conn.execute(
                    """INSERT INTO history(product_id, action, old_qty, new_qty,
                        result, ts, country, payload)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (pid, action, old_qty, new_qty, result,
                     datetime.now(timezone.utc).isoformat(), country, p_str),
                )
                self.conn.commit()
            except Exception as e:
                write_to_log_file("WARNING", f"DB log failed: {e}")

    def save_state_before_change(self, product_id, country, sku, action,
                                 original_qty, original_track, original_disable,
                                 original_hidden, new_qty):
        """Call ONLY after a mutating API call succeeds so failed PATCHes never corrupt state.db (BUG-004)."""
        with self.lock:
            try:
                cur = self.conn.execute(
                    "SELECT original_qty FROM state WHERE product_id=? AND country=?",
                    (product_id, country),
                )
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
                         int(bool(original_hidden)), int(new_qty or 0), now),
                    )
                else:
                    self.conn.execute(
                        """UPDATE state SET action=?, current_qty=?, updated_at=?, sku=?
                           WHERE product_id=? AND country=?""",
                        (action, int(new_qty or 0), now, sku, product_id, country),
                    )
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
                    (product_id, country),
                )
                row = cur.fetchone()
                if row:
                    return {
                        "original_qty": row[0] or 0,
                        "original_track": bool(row[1]) if row[1] is not None else True,
                        "original_disable": bool(row[2]) if row[2] is not None else True,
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
                    (product_id, country),
                )
                self.conn.commit()
            except Exception as e:
                write_to_log_file("WARNING", f"state clear failed: {e}")

    def add_alias(self, eo_sku, tg_sku, country):
        if not eo_sku or not tg_sku or not country:
            return
        with self.lock:
            try:
                self.conn.execute(
                    """INSERT OR REPLACE INTO sku_aliases(eo_sku, tg_sku, country, created_at)
                       VALUES(?,?,?,?)""",
                    (eo_sku, tg_sku, country, datetime.now(timezone.utc).isoformat()),
                )
                self.conn.commit()
            except Exception as e:
                write_to_log_file("WARNING", f"alias save failed: {e}")

    def get_aliases(self, country) -> dict:
        with self.lock:
            try:
                cur = self.conn.execute(
                    "SELECT eo_sku, tg_sku FROM sku_aliases WHERE country=?",
                    (country,),
                )
                return {row[0]: row[1] for row in cur.fetchall()}
            except Exception as e:
                write_to_log_file("WARNING", f"alias read failed: {e}")
                return {}

    def commit(self):
        with self.lock:
            try:
                self.conn.commit()
            except Exception as e:
                write_to_log_file("WARNING", f"DB commit failed: {e}")

    def checkpoint(self):
        with self.lock:
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception as e:
                write_to_log_file("WARNING", f"DB checkpoint failed: {e}")

    def close(self):
        with self.lock:
            try:
                self.conn.commit()
                self.conn.close()
            except Exception as e:
                write_to_log_file("WARNING", f"DB close failed: {e}")


DB = StateDB(DB_PATH)


# ═══════════════════════════════════════════════════════════════════
# [13] SAFE BACKUP WITH ROTATION (NEVER copies .env / api.txt — BUG-007)
# ═══════════════════════════════════════════════════════════════════
def create_backup(label="manual", max_keep=5):
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    bdir = BACKUPS_DIR / f"{label}_{ts}"
    bdir.mkdir(parents=True, exist_ok=True)
    for py_file in BASE_DIR.glob("tvs*.py"):
        try:
            shutil.copy2(py_file, bdir / py_file.name)
        except Exception as e:
            write_to_log_file("WARNING", f"Backup copy {py_file.name} failed: {e}")
    if CONFIG_FILE.exists():
        try:
            shutil.copy2(CONFIG_FILE, bdir / CONFIG_FILE.name)
        except Exception as e:
            write_to_log_file("WARNING", f"Backup copy config failed: {e}")
    # SECURITY (BUG-007): NEVER copy .env or api.txt into backups!
    if DB_PATH.exists():
        try:
            DB.checkpoint()
            shutil.copy2(DB_PATH, bdir / DB_PATH.name)
        except Exception as e:
            write_to_log_file("WARNING", f"Backup copy state.db failed: {e}")
    try:
        zip_path = BACKUPS_DIR / f"{label}_{ts}.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for f in bdir.rglob("*"):
                if f.is_file() and f.name.lower() not in (".env", "api.txt"):
                    z.write(f, f.relative_to(bdir))
    except Exception as e:
        write_to_log_file("WARNING", f"Backup zip failed: {e}")

    # Prune old backups beyond max_keep
    try:
        dirs = [d for d in sorted(BACKUPS_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True) if d.is_dir()]
        for old_dir in dirs[max_keep:]:
            shutil.rmtree(old_dir, ignore_errors=True)
        zips = [z for z in sorted(BACKUPS_DIR.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)]
        for old_zip in zips[max_keep:]:
            old_zip.unlink(missing_ok=True)
    except Exception as e:
        write_to_log_file("WARNING", f"Backup rotation failed: {e}")

    write_to_log_file("INFO", f"Backup created (secrets excluded): {bdir.name}")
    return bdir


def list_backups():
    if not BACKUPS_DIR.exists():
        return []
    return [d for d in sorted(BACKUPS_DIR.iterdir(), reverse=True) if d.is_dir()]


# ═══════════════════════════════════════════════════════════════════
# [14] PULLERS (Fixes BUG-002, BUG-003, BUG-058, BUG-060, BUG-099, BUG-103, BUG-119)
# ═══════════════════════════════════════════════════════════════════
def fetch_page_ex(ctx: APIContext, url, headers, params, limiter=None, retries=3):
    """Returns (data_or_None, status_code, error_msg)."""
    last_status = -1
    last_err = ""
    for attempt in range(retries + 1):
        if limiter:
            limiter.acquire()
        try:
            r = ctx.session.get(url, headers=headers, params=params, timeout=(6.0, 25.0))
            last_status = r.status_code
            if r.status_code == 200:
                if not r.content or not r.content.strip():
                    return None, 200, "empty_body"
                try:
                    return r.json(), 200, ""
                except Exception as e:
                    return None, 200, f"json_error:{e}"
            if r.status_code in (401, 403):
                return None, r.status_code, _safe_body(r, 200)
            if r.status_code == 429:
                wait = max(_retry_after(r, default=10), 8 * (attempt + 1))
                if limiter:
                    limiter.penalize(wait)
                if attempt < retries:
                    time.sleep(wait + random.uniform(0.3, 1.0))
                    continue
                return None, 429, f"rate_limited_{wait}s"
            if 500 <= r.status_code < 600 and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            return None, r.status_code, _safe_body(r, 200)
        except requests.RequestException as e:
            last_err = str(e)[:200]
            if attempt < retries:
                time.sleep(1.2 * (attempt + 1) + random.uniform(0, 0.5))
                continue
            return None, -1, last_err
    return None, last_status, last_err


def fetch_page(ctx: APIContext, url, headers, params, limiter=None, retries=3):
    data, _, _ = fetch_page_ex(ctx, url, headers, params, limiter=limiter, retries=retries)
    return data


def _extract_taager_variant_images(prod: dict, primary_var: dict = None) -> tuple:
    """
    Extract (primary_thumb, all_unique_images) from Taager product.
    Checks primary variant FIRST (BUG-002), then all variants, then root fallbacks.
    """
    urls = []
    if isinstance(primary_var, dict):
        for f in ("thumbnail", "thumb", "image"):
            u = safe(primary_var.get(f))
            if u:
                urls.append(u)
        for im in (primary_var.get("images") or []):
            if isinstance(im, str) and safe(im):
                urls.append(safe(im))
            elif isinstance(im, dict) and safe(im.get("url")):
                urls.append(safe(im.get("url")))

    for v in (prod.get("variants") or []):
        if not isinstance(v, dict):
            continue
        for f in ("thumbnail", "thumb", "image"):
            u = safe(v.get(f))
            if u:
                urls.append(u)
        for im in (v.get("images") or []):
            if isinstance(im, str) and safe(im):
                urls.append(safe(im))
            elif isinstance(im, dict) and safe(im.get("url")):
                urls.append(safe(im.get("url")))

    for f in ("image", "thumb", "thumbnail", "main_image", "img"):
        u = safe(prod.get(f))
        if u:
            urls.append(u)
    for f in ("images", "product_images", "media"):
        arr = prod.get(f) or []
        if isinstance(arr, list):
            for im in arr:
                if isinstance(im, str) and safe(im):
                    urls.append(safe(im))
                elif isinstance(im, dict) and safe(im.get("url")):
                    urls.append(safe(im.get("url")))

    seen = set()
    uniq = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            uniq.append(u)
    primary = uniq[0] if uniq else ""
    return primary, uniq[:10]


def _extract_taager_net_cost(variant: dict) -> tuple:
    """
    Calculate TRUE net cost from Taager variant (BUG-003, BUG-060):
    In Taager API, variant.price is consumer selling price and variant.profit is marketer commission.
    True wholesale/net cost = max(0.0, price - profit).
    Returns (net_cost, tg_price, tg_profit).
    """
    if not isinstance(variant, dict):
        return 0.0, 0.0, 0.0
    try:
        tg_price = float(variant.get("price") or 0.0)
    except Exception:
        tg_price = 0.0
    try:
        tg_profit = float(variant.get("profit") or 0.0)
    except Exception:
        tg_profit = 0.0
    if tg_price <= 0:
        return 0.0, 0.0, 0.0
    net_cost = max(0.0, tg_price - max(0.0, tg_profit))
    return round(net_cost, 2), round(tg_price, 2), round(tg_profit, 2)


def save_eo_cache(country_iso: str, products: list, ts_iso: str = None) -> str:
    """Atomically save EasyOrders products cache and return ISO timestamp."""
    ts = ts_iso or datetime.now(timezone.utc).isoformat()
    try:
        cache_file = CACHE_DIR / f"eo_{country_iso}_latest.json"
        tmp = cache_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "ts": ts,
            "count": len(products),
            "products": products,
        }, ensure_ascii=False), encoding="utf-8")
        tmp.replace(cache_file)
    except Exception as e:
        write_to_log_file("WARNING", f"EO cache write failed: {e}")
    return ts


def load_eo_cache(country_iso: str) -> tuple:
    """Load cached EasyOrders products for country_iso -> (products_list, ts_iso)."""
    cache_file = CACHE_DIR / f"eo_{country_iso}_latest.json"
    if not cache_file.exists():
        return ([], "")
    try:
        d = json.loads(cache_file.read_text(encoding="utf-8"))
        prods = d.get("products")
        if isinstance(prods, list) and prods:
            return (prods, str(d.get("ts") or ""))
    except Exception as e:
        write_to_log_file("WARNING", f"EO cache read failed ({country_iso}): {e}")
    return ([], "")


def load_taager_cache(country_iso: str) -> tuple:
    """Load cached Taager catalog for country_iso -> (by_sku, by_name, total, ts_iso)."""
    cache_file = CACHE_DIR / f"tg_{country_iso}_latest.json"
    if not cache_file.exists():
        return ({}, {}, 0, "")
    try:
        d = json.loads(cache_file.read_text(encoding="utf-8"))
        by_sku = d.get("by_sku")
        by_name = d.get("by_name")
        if isinstance(by_sku, dict) and by_sku and isinstance(by_name, dict):
            return (by_sku, by_name, int(d.get("total") or len(by_sku)), str(d.get("ts") or ""))
        # Metadata-only legacy cache: still return timestamp so user knows when it was pulled
        return ({}, {}, int(d.get("total") or 0), str(d.get("ts") or ""))
    except Exception as e:
        write_to_log_file("WARNING", f"TG cache read failed ({country_iso}): {e}")
    return ({}, {}, 0, "")


def pull_easyorders(ctx: APIContext, progress=None, max_pages=500):
    """
    Transactional EasyOrders catalog puller (Fixes BUG-058, BUG-103).
    Never overwrites cache with empty/corrupted data on auth or network failure.
    Returns list of products, or None on fatal auth/initial failure.
    """
    all_p = []
    seen = set()
    failed_pages = []
    page = 1

    while page <= max_pages:
        data, status, err = fetch_page_ex(
            ctx, f"{EO_BASE}/products", ctx.eo_headers,
            {"limit": 100, "page": page, "fields": EO_FIELDS},
            limiter=ctx.eo_limiter, retries=3,
        )
        if status in (401, 403):
            if progress:
                progress(f"❌ خطأ صلاحيات EasyOrders (HTTP {status}): {err}")
            write_to_log_file("ERROR", f"EO pull auth error {status}: {err}")
            return None

        if data is None:
            failed_pages.append(page)
            err_snip = str(err or "").replace("\n", " ")[:180]
            if progress:
                if page == 1 and err_snip:
                    progress(f"❌ فشل صفحة EasyOrders 1 (HTTP {status}): {err_snip}")
                else:
                    progress(f"⚠️ فشل صفحة EasyOrders {page} (HTTP {status}) — محاولة استرجاع...")
            if page == 1:
                write_to_log_file("ERROR", f"EO pull page 1 failed ({status}): {err}")
                return None
            if len(failed_pages) >= 3:
                write_to_log_file("ERROR", f"EO pull aborted after 3 failed pages: {failed_pages}")
                break
            page += 1
            continue

        items = data if isinstance(data, list) else data.get("data", [])
        if not items:
            break
        added = 0
        for p in items:
            pid = p.get("id")
            if pid and pid not in seen:
                seen.add(pid)
                all_p.append(p)
                added += 1
        if progress:
            progress(f"EO page {page} — total {len(all_p)} (+{added})")
        if len(items) < 100:
            break
        page += 1

    # Retry any failed middle pages once before committing cache (BUG-103)
    still_failed = []
    for fp in failed_pages:
        data, status, _ = fetch_page_ex(
            ctx, f"{EO_BASE}/products", ctx.eo_headers,
            {"limit": 100, "page": fp, "fields": EO_FIELDS},
            limiter=ctx.eo_limiter, retries=2,
        )
        if data is not None:
            items = data if isinstance(data, list) else data.get("data", [])
            for p in items:
                pid = p.get("id")
                if pid and pid not in seen:
                    seen.add(pid)
                    all_p.append(p)
        else:
            still_failed.append(fp)

    # Atomic cache save ONLY if pull succeeded with real data and zero unrecovered page drops (BUG-058)
    if all_p and not still_failed:
        save_eo_cache(ctx.country_iso, all_p)
    elif still_failed and progress:
        progress(f"⚠️ لم يُحدَّث الكاش لوجود صفحات ناقصة: {still_failed}")

    return all_p


def pull_taager(ctx: APIContext, progress=None, max_pages=200):
    """
    Taager catalog puller with:
    - Primary variant image extraction (BUG-002)
    - True net cost = price - profit (BUG-003, BUG-060)
    - available_with_low_qty tracking (BUG-099)
    - Image-UUID list per entry (BUG-070)
    - Single-product priority over bundle in by_name (BUG-119)
    - Failed-page recovery pass
    """
    country = ctx.country_iso
    first, status, err = fetch_page_ex(
        ctx, f"{TG_BASE}/products", ctx.tg_headers,
        {"country": country, "pageSize": 50, "page": 1},
        limiter=ctx.tg_limiter, retries=3,
    )
    if not first:
        if progress:
            progress(f"❌ فشل سحب Taager (HTTP {status}): {err}")
        return None, None, 0

    try:
        total = int(first.get("count", 0) or 0)
    except Exception:
        total = 0
    all_p = list(first.get("products", []) or [])
    pages = min(max_pages, (total + 49) // 50 if total > 0 else 1)

    failed_pages = set()
    if pages > 1:
        def _fetch(p):
            res, st, _ = fetch_page_ex(
                ctx, f"{TG_BASE}/products", ctx.tg_headers,
                {"country": country, "pageSize": 50, "page": p},
                limiter=ctx.tg_limiter, retries=2,
            )
            return p, res, st

        with ThreadPoolExecutor(max_workers=6, thread_name_prefix="tg-pull") as ex:
            futures = {ex.submit(_fetch, p): p for p in range(2, pages + 1)}
            for fut in as_completed(futures):
                pg = futures[fut]
                try:
                    _, res, _ = fut.result()
                    if res and isinstance(res.get("products"), list):
                        all_p.extend(res["products"])
                    else:
                        failed_pages.add(pg)
                    if progress:
                        progress(f"Taager page {pg}/{pages} — total {len(all_p)}")
                except Exception as e:
                    failed_pages.add(pg)
                    if progress:
                        progress(f"Taager page {pg} error: {e}")

    # Recovery pass for failed Taager pages
    if failed_pages:
        recovered = set()
        for pg in sorted(failed_pages):
            res, _, _ = fetch_page_ex(
                ctx, f"{TG_BASE}/products", ctx.tg_headers,
                {"country": country, "pageSize": 50, "page": pg},
                limiter=ctx.tg_limiter, retries=2,
            )
            if res and isinstance(res.get("products"), list):
                all_p.extend(res["products"])
                recovered.add(pg)
        failed_pages -= recovered
        if failed_pages and progress:
            progress(f"⚠️ {len(failed_pages)} Taager pages still failed: {sorted(failed_pages)[:8]}")

    by_sku, by_name = {}, {}
    for prod in all_p:
        if not isinstance(prod, dict):
            continue
        name_obj = prod.get("name")
        pname = name_obj.get("ar") if isinstance(name_obj, dict) else name_obj
        if not pname and isinstance(name_obj, dict):
            pname = name_obj.get("en")
        pname = safe(pname)
        is_bundle = (safe(prod.get("type")).lower() == "bundle")

        variants = [v for v in (prod.get("variants") or []) if isinstance(v, dict)]
        # Pick primary variant: prefer isPrimary & available -> available -> isPrimary -> first
        primary_var = None
        for v in variants:
            av_s = str(v.get("availability") or "").lower()
            if v.get("isPrimary") and (av_s in TG_AVAILABLE or v.get("availability") is True):
                primary_var = v
                break
        if primary_var is None:
            for v in variants:
                av_s = str(v.get("availability") or "").lower()
                if av_s in TG_AVAILABLE or v.get("availability") is True:
                    primary_var = v
                    break
        if primary_var is None and variants:
            primary_var = variants[0]

        prod_thumb, prod_images = _extract_taager_variant_images(prod, primary_var)
        prod_uuids = extract_taager_image_uuids(prod)

        any_avail = False
        any_low_stock = False
        best_avail_entry = None

        for v in variants:
            sku = safe(v.get("sku"))
            if not sku:
                continue
            av = v.get("availability")
            av_str = str(av or "").lower()
            is_av = av if isinstance(av, bool) else (av_str in TG_AVAILABLE)
            is_low = (av_str in TG_LOW_STOCK)
            if is_av:
                any_avail = True
            if is_low:
                any_low_stock = True

            net_cost, tg_price, tg_profit = _extract_taager_net_cost(v)
            v_thumb, v_images = _extract_taager_variant_images(prod, v)
            v_thumb = v_thumb or prod_thumb
            v_images = v_images or prod_images

            entry = {
                "raw_sku": sku,
                "available": is_av,
                "low_stock": is_low,
                "availability_raw": av_str,
                "name_ar": pname,
                "image": v_thumb,
                "images": v_images,
                "image_uuids": prod_uuids,
                "cost": net_cost,
                "tg_price": tg_price,
                "tg_profit": tg_profit,
                "is_bundle": is_bundle,
                "raw": prod,
            }

            key = norm_sku(sku)
            if key not in by_sku or (is_av and not by_sku[key]["available"]):
                by_sku[key] = entry

            if best_avail_entry is None:
                best_avail_entry = entry
            elif is_av and not best_avail_entry["available"]:
                best_avail_entry = entry
            elif is_av == best_avail_entry["available"] and v.get("isPrimary"):
                best_avail_entry = entry

        if pname and best_avail_entry is not None:
            nk = clean_name(pname)
            if nk:
                prev = by_name.get(nk)
                # Prefer non-bundle over bundle (BUG-119), and available over unavailable
                should_replace = (
                    prev is None
                    or (prev.get("is_bundle") and not is_bundle)
                    or (prev.get("is_bundle") == is_bundle and any_avail and not prev.get("available"))
                )
                if should_replace:
                    by_name[nk] = {
                        **best_avail_entry,
                        "available": any_avail,
                        "low_stock": any_low_stock and not any(
                            str(v.get("availability") or "").lower() == "available" for v in variants
                        ),
                    }

    if by_sku:
        try:
            cache_file = CACHE_DIR / f"tg_{country}_latest.json"
            tmp = cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "ts": datetime.now(timezone.utc).isoformat(),
                "count": len(by_sku),
                "total": total,
                "failed_pages": len(failed_pages),
                "by_sku": by_sku,
                "by_name": by_name,
            }, ensure_ascii=False), encoding="utf-8")
            tmp.replace(cache_file)
        except Exception as e:
            write_to_log_file("WARNING", f"TG cache write failed: {e}")

    return by_sku, by_name, total


# ═══════════════════════════════════════════════════════════════════
# [19] SMART PATCHER (Fixes BUG-044, BUG-059, BUG-079)
# ═══════════════════════════════════════════════════════════════════
class SmartPatcher:
    def __init__(self, builder: PayloadBuilder, ctx: APIContext, cb_threshold=5):
        self.builder = builder
        self.ctx = ctx
        self.fail_streak = 0
        self.cb_threshold = cb_threshold
        self.cb_open_until = 0.0
        self.auth_aborted = False
        self.lock = threading.Lock()

    def _is_circuit_open(self):
        with self.lock:
            return self.auth_aborted or (time.monotonic() < self.cb_open_until)

    def _record_success(self):
        with self.lock:
            self.fail_streak = 0

    def _record_failure(self):
        with self.lock:
            self.fail_streak += 1
            if self.fail_streak >= self.cb_threshold:
                self.cb_open_until = time.monotonic() + 60.0
                return True
            return False

    def _do_patch(self, url, payload, retries=3):
        if self._is_circuit_open():
            return {"ok": False, "status": 0, "body": "Circuit breaker / Auth abort",
                    "category": "CIRCUIT_BREAK"}
        for attempt in range(retries + 1):
            self.ctx.eo_limiter.acquire()
            try:
                r = self.ctx.session.patch(
                    url, headers=self.ctx.eo_headers, json=payload, timeout=25
                )
                body = _safe_body(r, 500)
                if r.status_code in (401, 403):
                    with self.lock:
                        self.auth_aborted = True
                    return {
                        "ok": False, "status": r.status_code, "body": body,
                        "category": APIErrorParser.classify(r.status_code, body),
                        "fatal_auth": True,
                    }
                if r.status_code == 429:
                    wait = max(_retry_after(r, default=12), 10 * (attempt + 1))
                    self.ctx.eo_limiter.penalize(wait)
                    if attempt < retries:
                        time.sleep(wait + random.uniform(0.4, 1.2))
                        continue
                    return {"ok": False, "status": 429,
                            "body": f"Rate-limited wait {wait}s", "category": "RATE_LIMIT"}
                if 500 <= r.status_code < 600 and attempt < retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                ok = 200 <= r.status_code < 300
                if ok:
                    self._record_success()
                else:
                    if self._record_failure():
                        return {"ok": False, "status": r.status_code,
                                "body": body, "category": "CIRCUIT_BREAK"}
                return {
                    "ok": ok, "status": r.status_code, "body": body,
                    "category": APIErrorParser.classify(r.status_code, body),
                }
            except requests.RequestException as e:
                if attempt < retries:
                    time.sleep(1.2 * (attempt + 1))
                    continue
                if self._record_failure():
                    return {"ok": False, "status": -1, "body": str(e)[:400],
                            "category": "CIRCUIT_BREAK"}
                return {"ok": False, "status": -1, "body": str(e)[:400],
                        "category": "NETWORK_ERROR"}
        return {"ok": False, "status": -1, "body": "retries exhausted",
                "category": "NETWORK_ERROR"}

    def _patch_stock_endpoint(self, sku, quantity):
        url = f"{EO_BASE}/products/sku/{quote(str(sku), safe='')}/quantity"
        return self._do_patch(url, {"quantity": max(0, int(quantity))})

    def patch_v9(self, product, action_field, action_key, context):
        pid = product.get("id")
        sku = safe(product.get("sku") or product.get("taager_code"))

        target_qty = None
        if action_field == ActionField.STOCK:
            if action_key == "zero":
                target_qty = 0
            elif action_key == "restore":
                target_qty = context.get("target_qty")
            elif action_key == "set_custom_qty":
                target_qty = context.get("custom_qty")

        matched_entry = context.get("matched_entry")
        if action_field in (ActionField.PRICE, ActionField.VISIBILITY, ActionField.LINK):
            thumb = resolve_thumb(product, context.get("tg_by_sku"), matched_entry=matched_entry)
            if not thumb:
                return {"ok": False, "status": 0,
                        "body": "لا توجد صورة", "category": "MISSING_THUMB"}

        override = build_action_payload(action_field, action_key, product, context)
        if not override:
            return {"ok": False, "status": 0, "body": "بيانات إجراء غير صالحة",
                    "category": "INVALID_PRICE" if action_field == ActionField.PRICE else "SKIPPED_PREFLIGHT"}

        # BUG-079 fix: only use fast-stock endpoint if track_stock & disable_orders_for_no_stock
        # ALREADY match the desired target flags on EasyOrders!
        desired_track = override.get("track_stock")
        desired_disable = override.get("disable_orders_for_no_stock")
        flags_already_match = (
            (desired_track is None or bool(product.get("track_stock", False)) == bool(desired_track))
            and (desired_disable is None or bool(product.get("disable_orders_for_no_stock", False)) == bool(desired_disable))
        )
        if (action_field == ActionField.STOCK and action_key in STOCK_FAST_ACTIONS
                and sku and target_qty is not None and flags_already_match):
            fast = self._patch_stock_endpoint(sku, target_qty)
            if fast["ok"]:
                fast["body"] = (fast["body"] or "") + " [fast-stock]"
                fast["applied_payload"] = {"quantity": int(target_qty)}
                return fast

        payload = self.builder.build_full(
            product, action_key=action_key, target_qty=target_qty,
            tg_by_sku=context.get("tg_by_sku"), override=override,
            matched_entry=matched_entry,
        )

        if not safe(payload.get("name")):
            return {"ok": False, "status": 0, "body": "المنتج بلا اسم",
                    "category": "SKIPPED_PREFLIGHT"}

        if (action_field == ActionField.STOCK and action_key in STOCK_FAST_ACTIONS
                and sku and target_qty is not None
                and not safe(payload.get("thumb"))):
            fast = self._patch_stock_endpoint(sku, target_qty)
            if fast["ok"]:
                fast["body"] = (fast["body"] or "") + " [fast-stock-no-thumb]"
                fast["applied_payload"] = {"quantity": int(target_qty)}
                return fast

        url = f"{EO_BASE}/products/{pid}"
        result = self._do_patch(url, payload)
        if result["ok"]:
            result["applied_payload"] = override
            return result

        # If LINK/PRICE fails 400 due to optional native fields, retry without optional extras
        if result["status"] == 400 and ("is_taager_submit_active" in payload or "cost_price" in payload):
            clean_payload = dict(payload)
            clean_payload.pop("is_taager_submit_active", None)
            clean_payload.pop("cost_price", None)
            r_opt = self._do_patch(url, clean_payload)
            if r_opt["ok"]:
                r_opt["applied_payload"] = override
                return r_opt
            result = r_opt

        if result["status"] == 400:
            missing = APIErrorParser.parse_missing(result["body"])
            if missing:
                newly = self.builder.learn(missing)
                if newly:
                    write_to_log_file("INFO", f"Learned: {newly}")
                payload2 = self.builder.build_full(
                    product, action_key=action_key, target_qty=target_qty,
                    tg_by_sku=context.get("tg_by_sku"), override=override,
                    matched_entry=matched_entry,
                )
                result2 = self._do_patch(url, payload2)
                result2["learned"] = newly
                if result2["ok"]:
                    result2["applied_payload"] = override
                    return result2
                result = result2

        if (not result["ok"] and not result.get("fatal_auth")
                and action_field == ActionField.STOCK
                and action_key in STOCK_FAST_ACTIONS
                and sku and target_qty is not None):
            fast = self._patch_stock_endpoint(sku, target_qty)
            if fast["ok"]:
                fast["body"] = (fast["body"] or "") + " [stock-fallback]"
                fast["applied_payload"] = {"quantity": int(target_qty)}
                return fast

        return result


# ═══════════════════════════════════════════════════════════════════
# [20] NATIVE TAAGER PRODUCT IMPORTER (BUG-002, BUG-003, BUG-034, BUG-044, BUG-108, IMP-016)
# ═══════════════════════════════════════════════════════════════════
_B2B_SPAM_LINE_RE = re.compile(
    r"(?i)(عمول[ةه]\s*المسوق|سعر\s*الجمل[ةه]|drive\.google\.com|للمسوقين\s*فقط|الدرايف\s*:)"
)
_SERVICE_ITEM_RE = re.compile(r"(?i)(ضمان\s*إضافي|ضمان\s*اضافي|extra\s*warranty)")


class ProductImporter:
    def __init__(self, ctx: APIContext, pricing_cfg, import_cfg, low_stock_qty=5):
        self.ctx = ctx
        self.pricing_cfg = pricing_cfg
        self.import_cfg = import_cfg
        self.low_stock_qty = max(1, int(low_stock_qty or 5))
        self._existing_slugs = set()
        self.lock = threading.Lock()

    def set_existing_slugs(self, slugs):
        with self.lock:
            self._existing_slugs = set(s for s in (slugs or []) if s)

    @staticmethod
    def _select_primary_variant(tg_product):
        variants = [v for v in (tg_product.get("variants") or []) if isinstance(v, dict)]
        for v in variants:
            av = str(v.get("availability") or "").lower()
            if v.get("isPrimary") and (av in TG_AVAILABLE or v.get("availability") is True):
                return v
        for v in variants:
            av = str(v.get("availability") or "").lower()
            if av in TG_AVAILABLE or v.get("availability") is True:
                return v
        return variants[0] if variants else None

    @staticmethod
    def _is_product_available(tg_product) -> tuple:
        """Returns (is_available, is_low_stock)."""
        variants = [v for v in (tg_product.get("variants") or []) if isinstance(v, dict)]
        any_av = False
        any_normal = False
        for v in variants:
            av = v.get("availability")
            av_s = str(av or "").lower()
            if av is True or av_s in TG_AVAILABLE:
                any_av = True
                if av_s not in TG_LOW_STOCK:
                    any_normal = True
        return any_av, (any_av and not any_normal)

    @staticmethod
    def _extract_description(tg_product, primary_var) -> str:
        parts = []
        for src in (primary_var, tg_product):
            if not isinstance(src, dict):
                continue
            for field_name in ("description", "specification"):
                val = src.get(field_name)
                if isinstance(val, dict):
                    txt = safe(val.get("ar") or val.get("en"))
                else:
                    txt = safe(val)
                if txt and txt not in ("1", "0", "-") and txt not in parts:
                    parts.append(txt)
            if parts:
                break
        if not parts:
            return ""
        raw = "\n\n".join(parts)
        cleaned_lines = [ln for ln in raw.splitlines() if not _B2B_SPAM_LINE_RE.search(ln)]
        return "\n".join(cleaned_lines).strip()[:5000]

    def build_payload(self, tg_product):
        name = self._extract_name(tg_product)
        if not name:
            return {"_skip": "NO_NAME"}
        if self.import_cfg.get("exclude_service_items", True) and _SERVICE_ITEM_RE.search(name):
            return {"_skip": "SERVICE_ITEM", "_detail": name[:50]}

        is_av, is_low = self._is_product_available(tg_product)
        if self.import_cfg.get("only_available", True) and not is_av:
            return {"_skip": "OUT_OF_STOCK"}

        primary_var = self._select_primary_variant(tg_product)
        thumb, images = _extract_taager_variant_images(tg_product, primary_var)
        if not thumb:
            return {"_skip": "MISSING_THUMB"}

        net_cost, tg_price, _ = _extract_taager_net_cost(primary_var)
        if net_cost <= 0:
            net_cost = self._extract_cost(tg_product)
        if net_cost <= 0:
            return {"_skip": "INVALID_COST"}

        price = compute_selling_price(
            net_cost,
            margin_type=self.pricing_cfg.get("margin_type", "fixed"),
            margin_value=float(self.pricing_cfg.get("margin_value", 100)),
            round_to_9=bool(self.pricing_cfg.get("round_to_9", True)),
            round_step=int(self.pricing_cfg.get("round_step", 10)),
        )
        # Margin safety gatekeeper on import (BUG-108): lift to safe floor if fixed margin falls below min %
        min_pct = float(self.pricing_cfg.get("min_margin_pct", 15))
        min_abs = float(self.pricing_cfg.get("min_margin_abs", 15))
        safety = margin_safety_check(net_cost, price, min_margin_pct=min_pct, min_margin_abs=min_abs)
        if not safety["is_safe"] and min_pct < 95:
            floor_cost_based = max(net_cost + min_abs, net_cost / (1.0 - min_pct / 100.0))
            price = compute_selling_price(
                floor_cost_based,
                margin_type="fixed", margin_value=0.0,
                round_to_9=bool(self.pricing_cfg.get("round_to_9", True)),
                round_step=int(self.pricing_cfg.get("round_step", 10)),
            )
            safety = margin_safety_check(net_cost, price, min_margin_pct=min_pct, min_margin_abs=min_abs)
        if not safety["is_safe"]:
            return {"_skip": "MARGIN_UNSAFE", "_detail": f"cost={net_cost}, price={price}, {safety['reason']}"}

        with self.lock:
            slug = ""
            if self.import_cfg.get("auto_slug", True):
                base = generate_slug(name)
                slug = ensure_unique_slug(base, self._existing_slugs)
                self._existing_slugs.add(slug)

        sku = safe(primary_var.get("sku")) if primary_var else self._extract_sku(tg_product)
        desc = self._extract_description(tg_product, primary_var)
        qty = self.low_stock_qty if is_low else 50

        # Native EasyOrders <-> Taager link fields (IMP-016)
        payload = {
            "name": name,
            "price": price,
            "cost_price": round(net_cost, 2),
            "quantity": qty,
            "track_stock": bool(self.import_cfg.get("default_track_stock", True)),
            "disable_orders_for_no_stock": bool(self.import_cfg.get("default_disable_orders", True)),
            "thumb": thumb,
            "images": images if images else [thumb],
            "sku": sku,
            "taager_code": sku,
            "is_taager_submit_active": bool(self.import_cfg.get("enable_taager_submit", True)),
        }
        if desc:
            payload["description"] = desc
        if slug:
            payload["slug"] = slug
        return payload

    def create(self, payload, retries=3):
        for attempt in range(retries + 1):
            self.ctx.eo_limiter.acquire()
            try:
                r = self.ctx.session.post(
                    f"{EO_BASE}/products",
                    headers=self.ctx.eo_headers,
                    json=payload, timeout=25,
                )
                body = _safe_body(r, 500)
                if r.status_code in (401, 403):
                    return {
                        "ok": False, "status": r.status_code, "body": body,
                        "category": APIErrorParser.classify(r.status_code, body),
                        "fatal_auth": True,
                    }
                if r.status_code == 429 and attempt < retries:
                    wait = max(_retry_after(r, default=12), 10 * (attempt + 1))
                    self.ctx.eo_limiter.penalize(wait)
                    time.sleep(wait + random.uniform(0.3, 1.0))
                    continue
                cat = APIErrorParser.classify(r.status_code, body)
                if cat in ("PLAN_LIMIT_REACHED", "STORE_INACTIVE_OR_OVERDUE"):
                    return {
                        "ok": False, "status": r.status_code, "body": body,
                        "category": cat, "fatal_limit": True,
                    }
                if r.status_code == 400 and attempt == 0 and (
                    "is_taager_submit_active" in payload or "cost_price" in payload
                ):
                    # Fallback without optional fields if store schema rejects them
                    payload = dict(payload)
                    payload.pop("is_taager_submit_active", None)
                    payload.pop("cost_price", None)
                    continue
                if cat == "DUPLICATE_PRODUCT" and attempt < retries and payload.get("slug"):
                    payload = dict(payload)
                    payload["slug"] = f"{payload['slug'][:65]}-{random.randint(100, 999)}"
                    continue
                created_obj = None
                if 200 <= r.status_code < 300:
                    try:
                        created_obj = r.json()
                    except Exception:
                        created_obj = None
                return {
                    "ok": 200 <= r.status_code < 300,
                    "status": r.status_code,
                    "body": body,
                    "created": created_obj,
                    "category": APIErrorParser.classify(r.status_code, body),
                }
            except requests.RequestException as e:
                if attempt < retries:
                    time.sleep(1.2 * (attempt + 1))
                    continue
                return {"ok": False, "status": -1, "body": str(e)[:400],
                        "category": "NETWORK_ERROR"}
        return {"ok": False, "status": -1, "body": "retries", "category": "NETWORK_ERROR"}

    @staticmethod
    def _extract_name(tg):
        n = tg.get("name")
        if isinstance(n, dict):
            return safe(n.get("ar") or n.get("en"))
        return safe(n)

    @staticmethod
    def _extract_image(tg):
        thumb, _ = _extract_taager_variant_images(tg)
        return thumb

    @staticmethod
    def _extract_cost(tg):
        for v in (tg.get("variants") or []):
            net_cost, _, _ = _extract_taager_net_cost(v)
            if net_cost > 0:
                return net_cost
        try:
            return float(tg.get("price") or 0)
        except Exception:
            return 0.0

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
            if status == "ok":
                self.success += 1
            elif status == "skip":
                self.skipped += 1
            else:
                self.failed += 1
                self.errors[category] += 1
                s = self.error_samples.setdefault(category, [])
                if len(s) < 5:
                    s.append((name[:60], body[:250] if body else ""))

    def add_learned(self, fields):
        with self.lock:
            for f in fields:
                if f not in self.learned_fields:
                    self.learned_fields.append(f)

    def set_circuit(self):
        with self.lock:
            self.circuit_broken = True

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
