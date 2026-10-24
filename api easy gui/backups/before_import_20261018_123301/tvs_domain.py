#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=====================================================================
tvs_domain.py — منطق الأعمال النقي (المطابقة، المقارنة، بناء الحزم، والإجراءات)
Modules: [11] Error Parser, [15] Matching, [16] Comparison,
         [17] Payload Builder, [18] Action Engine
=====================================================================
"""

import re, threading
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from enum import Enum
from rapidfuzz import fuzz, process

from tvs_core import (
    safe, norm_sku, clean_name, is_taager_product,
    parse_date, days_since, generate_slug,
    compute_selling_price, margin_safety_check,
)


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
        if not body:
            return []
        go = list(set(m[0] for m in cls.VALIDATION_RE.findall(body)))
        ar = []
        for msg, fields in cls.ARABIC_PATTERNS.items():
            if msg in body:
                ar.extend(fields)
        return list(set(go + ar))

    @classmethod
    def classify(cls, status, body):
        if status == 200: return "OK"
        if status == 401: return "AUTH_INVALID_KEY"
        if status == 403: return "AUTH_NO_PERMISSION"
        if status == 404: return "NOT_FOUND"
        if status == 429: return "RATE_LIMIT"
        if status == -1:  return "NETWORK_ERROR"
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
    if cfg.get("use_name_exact", True) and is_tg and clean_n and clean_n in tg_by_name:
        return {"found": True, "confidence": 1.0, "match_type": "name_exact",
                "entry": tg_by_name[clean_n], "details": f"Name={name[:35]}"}

    if cfg.get("use_name_fuzzy", True) and is_tg and clean_n:
        min_j = float(cfg.get("name_fuzzy_min", 0.85)) * 100
        tokens = set(clean_n.split())
        cands = None
        for t in tokens:
            s = inverted_index.get(t, set())
            if cands is None:
                cands = set(s)
            else:
                inter = cands & s
                if len(inter) >= 3:
                    cands = inter
                else:
                    cands = cands | s
            if cands and len(cands) > 500:
                break
        if not cands:
            for t in tokens:
                cands = (cands or set()) | inverted_index.get(t, set())
                if len(cands) > 500:
                    break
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
    if thumb:
        return thumb
    imgs = product.get("images") or []
    if isinstance(imgs, list):
        for img in imgs:
            if isinstance(img, str) and safe(img):
                return safe(img)
            if isinstance(img, dict):
                u = safe(img.get("url") or img.get("src"))
                if u:
                    return u
    if tg_by_sku:
        key = norm_sku(product.get("sku") or product.get("taager_code"))
        entry = tg_by_sku.get(key)
        if entry:
            for f in ("image", "thumb", "thumbnail", "img"):
                v = safe(entry.get(f))
                if v:
                    return v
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
                   mode="combined", country="",
                   aliases=None, was_zeroed_fn=None,
                   stop_check=None, progress=None):
    buckets = {"skip": [], "zero": [], "restore": [], "archive": [], "review": []}
    match_stats = Counter()
    archive_days = int(cfg.get("archive_age_days", 365))
    pricing_cfg = cfg.get("pricing", {})
    restore_policy = cfg.get("restore_policy", {})
    only_tvs = bool(restore_policy.get("only_if_tvs_zeroed", True))

    inverted = defaultdict(set)
    for nk in tg_by_name:
        for tok in nk.split():
            inverted[tok].add(nk)

    sku_prefix_map, sku_suffix_map = build_sku_signature_index(tg_by_sku)
    aliases = aliases or {}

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
            if not r.resolved_thumb and entry.get("image"):
                r.resolved_thumb = safe(entry.get("image"))

        eo_qty = int(p.get("quantity") or 0)
        eo_track = bool(p.get("track_stock", False))
        eo_disable = bool(p.get("disable_orders_for_no_stock", False))

        if r.match["found"] and entry:
            is_av = entry.get("available", False)
            if is_av:
                if eo_qty == 0 or eo_disable or not eo_track:
                    if only_tvs and country and was_zeroed_fn is not None:
                        pid = p.get("id")
                        if not was_zeroed_fn(pid):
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
            try:
                cur_price = float(p.get("sale_price") or p.get("price") or 0)
            except Exception:
                cur_price = 0.0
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
            if stop_check and stop_check():
                break
            chunk = eo_products[start:start + chunk_size]
            futures = [ex.submit(eval_one, p) for p in chunk]
            for fut in as_completed(futures):
                if stop_check and stop_check():
                    break
                r = fut.result()
                match_stats[r.match["match_type"]] += 1
                buckets[r.bucket].append(r.to_record())
                processed += 1
                if progress and processed % 100 == 0:
                    progress(f"Compared {processed}/{total}...")
    return buckets, match_stats


def _assign_bucket(r: ComparisonResult, mode: str, archive_days: int):
    if not r.match["found"]:
        if not r.is_taager:
            return "review", "local_protected"
        dt = parse_date(safe(r.product.get("created_at")))
        age = days_since(dt)
        if age and age >= archive_days:
            return "archive", f"orphan_{age}d"
        return "review", "not_in_current_feed"
    if mode == "sku_only":
        return "skip", "matched_sku"
    if mode == "stock":
        if r.stock_issue == "needs_restore": return "restore", "available_reactivation"
        if r.stock_issue == "needs_zero":    return "zero", "out_of_stock"
        return "skip", "already_ok"
    if mode == "price":
        if r.price_issue: return "review", f"price_{r.price_issue['reason']}"
        return "skip", "price_ok"
    if mode == "variants":
        if r.variant_issue: return "review", "variant_mismatch"
        return "skip", "variants_ok"
    if r.stock_issue == "needs_restore": return "restore", "available_reactivation"
    if r.stock_issue == "needs_zero":    return "zero", "out_of_stock"
    if r.price_issue:                    return "review", f"price_{r.price_issue['reason']}"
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
        with self.lock:
            return sorted(self.required)

    def reset(self):
        with self.lock:
            self.required = set()

    def build_full(self, product, action_key, target_qty, tg_by_sku=None, override=None):
        thumb = resolve_thumb(product, tg_by_sku)
        images = product.get("images") or []
        norm_images = []
        if isinstance(images, list):
            for im in images:
                if isinstance(im, str) and safe(im):
                    norm_images.append(safe(im))
                elif isinstance(im, dict):
                    u = safe(im.get("url") or im.get("src"))
                    if u:
                        norm_images.append(u)
        if not norm_images and thumb:
            norm_images = [thumb]

        payload = {
            "name": safe(product.get("name")),
            "thumb": thumb,
            "images": norm_images[:10],
        }
        for f in ("price", "sale_price", "slug", "description", "sku", "taager_code"):
            v = product.get(f)
            if v not in (None, ""):
                payload[f] = v

        for f in self.required:
            fl = f.lower()
            if fl in payload and payload[fl]:
                continue
            if fl == "price":
                payload["price"] = product.get("price", 0) or 0
            elif fl == "slug":
                payload["slug"] = safe(product.get("slug")) or generate_slug(payload.get("name", ""))
            elif fl == "thumb":
                payload["thumb"] = thumb
            elif fl == "images":
                payload["images"] = norm_images[:10]
            elif fl == "name":
                payload["name"] = safe(product.get("name")) or "Unnamed"

        if target_qty is not None:
            payload["quantity"] = int(target_qty)

        payload.update(self._flags_for(action_key))
        if override:
            payload.update(override)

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
    STOCK = "stock"
    PRICE = "price"
    VISIBILITY = "visibility"
    IMPORT = "import"


STOCK_ACTIONS = {
    "zero":           {"label": "🔴 تصفير المخزون"},
    "restore":        {"label": "🟢 استعادة المخزون"},
    "set_custom_qty": {"label": "✏️ كمية مخصصة"},
    "disable_track":  {"label": "♾️ مخزون مفتوح"},
    "enable_track":   {"label": "⚙️ تفعيل التتبع"},
}
PRICE_ACTIONS = {
    "apply_formula":    {"label": "🧮 معادلة الربح"},
    "set_custom_price": {"label": "💵 سعر مخصص"},
    "set_sale_price":   {"label": "🏷️ سعر تخفيض"},
}
VISIBILITY_ACTIONS = {
    "archive":   {"label": "📦 أرشفة"},
    "unarchive": {"label": "👁️ إظهار"},
}
IMPORT_ACTIONS = {
    "import_new":    {"label": "⬆️ استيراد جديد"},
    "import_update": {"label": "🔄 تحديث الكل"},
}
ACTION_GROUPS = {
    ActionField.STOCK: STOCK_ACTIONS,
    ActionField.PRICE: PRICE_ACTIONS,
    ActionField.VISIBILITY: VISIBILITY_ACTIONS,
    ActionField.IMPORT: IMPORT_ACTIONS,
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
        if action_key == "archive":   return {"hidden": True, "quantity": 0}
        if action_key == "unarchive": return {"hidden": False}
        return {}
    return {}