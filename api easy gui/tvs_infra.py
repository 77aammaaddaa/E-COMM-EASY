#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=====================================================================
tvs_infra.py — البنية التحتية والتنفيذ (HTTP, Rate Limiter, DB, Pullers, Patcher)
Modules: [09] Rate Limiter, [10] HTTP Helpers, [12] State DB,
         [13] Backup, [14] Pullers, [19] Smart Patcher,
         [20] Importer, [21] Diagnostics
=====================================================================
"""

import json, time, shutil, random, zipfile, sqlite3, threading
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
    BASE_DIR, CACHE_DIR, BACKUPS_DIR, CONFIG_FILE, ENV_FILE, DB_PATH,
    write_to_log_file, safe, norm_sku, clean_name,
    generate_slug, ensure_unique_slug, compute_selling_price,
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
            "Accept-Encoding": "gzip, deflate", "User-Agent": "TVS/10.1.0",
        }
        self.tg_headers = {
            "x-api-key": self.tg_key, "accept": "application/json",
            "Accept-Encoding": "gzip, deflate", "User-Agent": "TVS/10.1.0",
        }
        self.eo_limiter = ServerProtectionLimiter(self.rpm)
        self.tg_limiter = ServerProtectionLimiter(self.rpm)
        self.session = make_session()


def _safe_body(r, max_len=400):
    try:
        return (r.text or "")[:max_len]
    except Exception:
        return ""


def _retry_after(r, default=10):
    try:
        v = r.headers.get("Retry-After")
        return max(1, int(float(v))) if v is not None else default
    except Exception:
        return default


# ═══════════════════════════════════════════════════════════════════
# [12] STATE DB
# ═══════════════════════════════════════════════════════════════════
class StateDB:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False,
                                    timeout=30.0, isolation_level=None)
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
                CREATE INDEX IF NOT EXISTS idx_hist_pid ON history(product_id);
                CREATE INDEX IF NOT EXISTS idx_hist_ts ON history(ts);
                CREATE INDEX IF NOT EXISTS idx_hist_country ON history(country);
                CREATE INDEX IF NOT EXISTS idx_hist_pid_action ON history(product_id, action);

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
                CREATE INDEX IF NOT EXISTS idx_state_sku ON state(sku);
                CREATE INDEX IF NOT EXISTS idx_state_country ON state(country);

                CREATE TABLE IF NOT EXISTS sku_aliases (
                    eo_sku TEXT NOT NULL,
                    tg_sku TEXT NOT NULL,
                    country TEXT NOT NULL,
                    created_at TEXT,
                    PRIMARY KEY (eo_sku, country)
                );
                CREATE INDEX IF NOT EXISTS idx_alias_tg ON sku_aliases(tg_sku);
            """)

    def log_history(self, pid, action, old_qty, new_qty, result,
                    country="", payload=None):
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
                     datetime.now(timezone.utc).isoformat(), country, p_str))
                self.conn.commit()
            except Exception as e:
                write_to_log_file("WARNING", f"DB log failed: {e}")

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

    def commit(self):
        with self.lock:
            try:
                self.conn.commit()
            except Exception:
                pass

    def checkpoint(self):
        with self.lock:
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass

    def close(self):
        with self.lock:
            try:
                self.conn.commit()
                self.conn.close()
            except Exception:
                pass


DB = StateDB(DB_PATH)


# ═══════════════════════════════════════════════════════════════════
# [13] BACKUP
# ═══════════════════════════════════════════════════════════════════
def create_backup(label="manual"):
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    bdir = BACKUPS_DIR / f"{label}_{ts}"
    bdir.mkdir(parents=True, exist_ok=True)
    for py_file in BASE_DIR.glob("tvs*.py"):
        try:
            shutil.copy2(py_file, bdir / py_file.name)
        except Exception:
            pass
    if CONFIG_FILE.exists():
        try:
            shutil.copy2(CONFIG_FILE, bdir / CONFIG_FILE.name)
        except Exception:
            pass
    if ENV_FILE.exists():
        try:
            shutil.copy2(ENV_FILE, bdir / ENV_FILE.name)
        except Exception:
            pass
    if DB_PATH.exists():
        try:
            DB.checkpoint()
            shutil.copy2(DB_PATH, bdir / DB_PATH.name)
        except Exception:
            pass
    try:
        zip_path = BACKUPS_DIR / f"{label}_{ts}.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for f in bdir.rglob("*"):
                if f.is_file():
                    z.write(f, f.relative_to(bdir))
    except Exception:
        pass
    write_to_log_file("INFO", f"Backup: {bdir.name}")
    return bdir


def list_backups():
    if not BACKUPS_DIR.exists():
        return []
    return [d for d in sorted(BACKUPS_DIR.iterdir(), reverse=True) if d.is_dir()]


# ═══════════════════════════════════════════════════════════════════
# [14] PULLERS
# ═══════════════════════════════════════════════════════════════════
def fetch_page(ctx: APIContext, url, headers, params, limiter=None, retries=3):
    for attempt in range(retries + 1):
        if limiter:
            limiter.acquire()
        try:
            r = ctx.session.get(url, headers=headers, params=params, timeout=(5.0, 20.0))
            if r.status_code == 200:
                if not r.content or not r.content.strip():
                    return None
                try:
                    return r.json()
                except Exception:
                    return None
            if r.status_code == 429:
                wait = _retry_after(r, default=5 * (attempt + 1))
                if limiter:
                    limiter.penalize(wait)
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
    all_p = []
    seen = set()
    page = 1
    consecutive_empty = 0
    while page <= max_pages:
        data = fetch_page(ctx, f"{EO_BASE}/products", ctx.eo_headers,
                          {"limit": 100, "page": page, "fields": EO_FIELDS},
                          limiter=ctx.eo_limiter, retries=2)
        if not data:
            consecutive_empty += 1
            if consecutive_empty >= 3:
                break
            page += 1
            continue
        consecutive_empty = 0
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
    try:
        total = int(first.get("count", 0) or 0)
    except Exception:
        total = 0
    all_p = list(first.get("products", []) or [])
    pages = min(max_pages, (total + 49) // 50 if total > 0 else 1)

    failed_pages = set()
    if pages > 1:
        def _fetch(p):
            res = fetch_page(ctx, f"{TG_BASE}/products", ctx.tg_headers,
                             {"country": country, "pageSize": 50, "page": p},
                             limiter=ctx.tg_limiter, retries=2)
            return p, res
        with ThreadPoolExecutor(max_workers=6, thread_name_prefix="tg-pull") as ex:
            futures = {ex.submit(_fetch, p): p for p in range(2, pages + 1)}
            for fut in as_completed(futures):
                pg = futures[fut]
                try:
                    _, res = fut.result()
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

    if failed_pages and progress:
        progress(f"⚠️ {len(failed_pages)} Taager pages failed: {sorted(failed_pages)[:8]}")

    by_sku, by_name = {}, {}
    for prod in all_p:
        if not isinstance(prod, dict):
            continue
        name_obj = prod.get("name")
        pname = name_obj.get("ar") if isinstance(name_obj, dict) else name_obj
        if not pname and isinstance(name_obj, dict):
            pname = name_obj.get("en")

        tg_img = ""
        for f in ("image", "thumb", "thumbnail", "main_image", "img"):
            v = safe(prod.get(f))
            if v:
                tg_img = v
                break
        if not tg_img:
            for f in ("images", "product_images"):
                arr = prod.get(f) or []
                if isinstance(arr, list) and arr:
                    first_img = arr[0]
                    if isinstance(first_img, str):
                        tg_img = first_img
                    elif isinstance(first_img, dict):
                        tg_img = safe(first_img.get("url"))
                    break

        any_avail = False
        best_cost = 0.0
        for v in prod.get("variants", []):
            sku = v.get("sku")
            if not sku:
                continue
            av = v.get("availability")
            is_av = av if isinstance(av, bool) else (str(av or "").lower() in TG_AVAILABLE)
            if is_av:
                any_avail = True
            try:
                cost_val = float(v.get("price") or 0)
            except Exception:
                cost_val = 0.0
            if cost_val > best_cost:
                best_cost = cost_val
            key = norm_sku(sku)
            if key not in by_sku or (is_av and not by_sku[key]["available"]):
                by_sku[key] = {
                    "raw_sku": sku, "available": is_av, "name_ar": pname,
                    "image": tg_img, "cost": cost_val, "raw": prod,
                }
        if pname:
            nk = clean_name(pname)
            if nk and (nk not in by_name or (any_avail and not by_name[nk]["available"])):
                by_name[nk] = {"available": any_avail, "name_ar": pname,
                               "image": tg_img, "cost": best_cost, "raw": prod}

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
        with self.lock:
            self.fail_streak = 0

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
                    time.sleep(1.2 * (attempt + 1))
                    continue
                ok = 200 <= r.status_code < 300
                if ok:
                    self._record_success()
                else:
                    if self._record_failure():
                        return {"ok": False, "status": r.status_code,
                                "body": body, "category": "CIRCUIT_BREAK"}
                return {"ok": ok, "status": r.status_code, "body": body,
                        "category": APIErrorParser.classify(r.status_code, body)}
            except requests.RequestException as e:
                if attempt < retries:
                    time.sleep(1.0 * (attempt + 1))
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
        return self._do_patch(url, {"quantity": int(quantity)})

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
                if newly:
                    write_to_log_file("INFO", f"Learned: {newly}")
                payload2 = self.builder.build_full(
                    product, action_key=action_key, target_qty=target_qty,
                    tg_by_sku=context.get("tg_by_sku"), override=override)
                result2 = self._do_patch(url, payload2)
                result2["learned"] = newly
                if result2["ok"]:
                    return result2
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
        if not name:
            return None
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
            "name": name, "price": price, "quantity": 50,
            "track_stock": bool(self.import_cfg.get("default_track_stock", True)),
            "disable_orders_for_no_stock": bool(self.import_cfg.get("default_disable_orders", False)),
            "thumb": thumb, "images": [thumb] if thumb else [],
            "sku": sku, "taager_code": sku,
        }
        if slug:
            payload["slug"] = slug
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
                    time.sleep(wait)
                    continue
                return {"ok": 200 <= r.status_code < 300, "status": r.status_code,
                        "body": body,
                        "category": APIErrorParser.classify(r.status_code, body)}
            except requests.RequestException as e:
                if attempt < retries:
                    time.sleep(1.0 * (attempt + 1))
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
        for f in ("image", "thumb", "thumbnail", "main_image", "img"):
            v = safe(tg.get(f))
            if v:
                return v
        for f in ("images", "media", "product_images"):
            arr = tg.get(f) or []
            if isinstance(arr, list) and arr:
                first = arr[0]
                if isinstance(first, str):
                    return first
                if isinstance(first, dict):
                    return safe(first.get("url"))
        return ""

    @staticmethod
    def _extract_cost(tg):
        for v in (tg.get("variants") or []):
            if isinstance(v, dict):
                p = v.get("price")
                if p:
                    try:
                        return float(p)
                    except Exception:
                        pass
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