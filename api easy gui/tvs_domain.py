#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=====================================================================
tvs_domain.py — منطق الأعمال النقي (المطابقة، المقارنة، بناء الحزم، والإجراءات)
TVS v10.2.0 (Phase 1 Production Hardening)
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
    extract_taager_image_uuids, extract_numbers_and_pack_signature,
    parse_date, days_since, generate_slug,
    compute_selling_price, margin_safety_check, get_country_pricing,
)


# ═══════════════════════════════════════════════════════════════════
# [11] ERROR PARSER
# ═══════════════════════════════════════════════════════════════════
class APIErrorParser:
    VALIDATION_RE = re.compile(
        r"Key:\s*'[\w]+\.(\w+)'\s*Error:Field validation for\s*'(\w+)'", re.IGNORECASE
    )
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
        if 200 <= status < 300: return "OK"
        if status == 401: return "AUTH_INVALID_KEY"
        if status == 403: return "AUTH_NO_PERMISSION"
        if status == 404: return "NOT_FOUND"
        if status == 429: return "RATE_LIMIT"
        if status == -1:  return "NETWORK_ERROR"
        if status == 400:
            low = (body or "").lower()
            if any(k in low for k in ("not active", "over due", "overdue", "insufficient", "balance", "wallet", "الرصيد", "غير نشط", "مستحق")):
                return "STORE_INACTIVE_OR_OVERDUE"
            if any(k in low for k in ("limit", "quota", "maximum", "plan", "upgrade", "الحد الأقصى", "الحد الاقصى", "الباقة", "الباقه")):
                return "PLAN_LIMIT_REACHED"
            if any(k in low for k in ("slug", "already exists", "duplicate", "موجود بالفعل", "مستخدم بالفعل", "رابط المنتج محجوز", "محجوز")):
                return "DUPLICATE_PRODUCT"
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
            "MARGIN_UNSAFE": "💸 هامش غير آمن", "INVALID_PRICE": "⚠️ سعر غير صالح",
            "STORE_INACTIVE_OR_OVERDUE": "💳 المتجر غير نشط أو رصيد محفظة EasyOrders غير كافٍ/عليه مستحقات",
            "PLAN_LIMIT_REACHED": "🛑 وصلت للحد الأقصى للمنتجات في الباقة",
            "DUPLICATE_PRODUCT": "♻️ منتج/رابط مكرر في المتجر",
        }
        if category.startswith("VALIDATION_MISSING:"):
            return f"📋 حقول مفقودة: {category.split(':', 1)[1]}"
        return M.get(category, category)


# ═══════════════════════════════════════════════════════════════════
# [15] MATCHING (SKU + Signature + Image-UUID + Safe Name/Fuzzy)
# ═══════════════════════════════════════════════════════════════════
def build_sku_signature_index(tg_by_sku: dict):
    prefix_map = defaultdict(list)
    suffix_map = defaultdict(list)
    for k in sorted(tg_by_sku.keys()):
        if len(k) >= 14:
            prefix_map[k[:8]].append(k)
            suffix_map[k[-6:]].append(k)
    return prefix_map, suffix_map


def build_image_uuid_index(tg_by_sku: dict):
    """Map media.taager.com/<uuid> -> list of Taager SKU entries (BUG-070 / IMP-004 / IMP-025)."""
    idx = defaultdict(list)
    seen_per_uuid = defaultdict(set)
    for sku_key, entry in tg_by_sku.items():
        uuids = entry.get("image_uuids") or []
        if not uuids and isinstance(entry.get("raw"), dict):
            uuids = extract_taager_image_uuids(entry["raw"])
        for u in uuids:
            if sku_key not in seen_per_uuid[u]:
                seen_per_uuid[u].add(sku_key)
                idx[u].append(entry)
    return idx


def _token_jaccard(a: str, b: str) -> float:
    ta, tb = set(a.split()), set(b.split())
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / float(len(ta | tb))


def _compatible_model_and_pack(eo_name: str, tg_name: str) -> bool:
    """Prevent false fuzzy/image match between single product vs bundle or mismatched model numbers (BUG-038, BUG-073)."""
    eo_nums, eo_pack = extract_numbers_and_pack_signature(eo_name)
    tg_nums, tg_pack = extract_numbers_and_pack_signature(tg_name)
    if eo_pack != tg_pack:
        return False
    # If both names specify model/capacity numbers and they don't overlap, reject
    if eo_nums and tg_nums and not (eo_nums & tg_nums):
        return False
    return True


def match_product(product, tg_by_sku, tg_by_name, inverted_index,
                  sku_prefix_map, sku_suffix_map, cfg, is_tg,
                  aliases=None, img_uuid_index=None):
    sku = norm_sku(product.get("sku"))
    tg_code = norm_sku(product.get("taager_code"))
    name = safe(product.get("name"))

    # 1. Explicit learned SKU aliases (state.db)
    if aliases:
        for c in (sku, tg_code):
            if c and c in aliases:
                tg_key = norm_sku(aliases[c])
                if tg_key in tg_by_sku:
                    return {
                        "found": True, "confidence": 1.0, "match_type": "sku_alias",
                        "entry": tg_by_sku[tg_key], "details": f"alias {c}→{tg_key}",
                    }

    # 2. Exact SKU / taager_code match
    if cfg.get("use_sku_exact", True):
        for c in (sku, tg_code):
            if c and c in tg_by_sku:
                return {
                    "found": True, "confidence": 1.0, "match_type": "sku_exact",
                    "entry": tg_by_sku[c], "details": f"SKU={c}",
                }

    # 3. Deterministic SKU signature match (prefix 8 + suffix 6)
    if cfg.get("use_sku_signature", True) and is_tg:
        for c in (sku, tg_code):
            if c and len(c) >= 14:
                pre, suf = c[:8], c[-6:]
                cand_keys = sorted(
                    set(sku_prefix_map.get(pre, [])) & set(sku_suffix_map.get(suf, []))
                )
                for rk in cand_keys:
                    rv = tg_by_sku[rk]
                    if rk.startswith(pre) and rk.endswith(suf):
                        return {
                            "found": True, "confidence": 0.98,
                            "match_type": "sku_signature", "entry": rv,
                            "details": f"{c} ≡ {rv['raw_sku']}",
                        }

    # 4. Taager Media Image-UUID Fingerprint Match (BUG-070 — solves 95% KSA & 83% EGY!)
    if cfg.get("use_image_uuid", True) and img_uuid_index:
        eo_uuids = extract_taager_image_uuids(product)
        if eo_uuids:
            cand_entries = {}
            for u in eo_uuids:
                for entry in img_uuid_index.get(u, []):
                    cand_entries[norm_sku(entry.get("raw_sku"))] = entry
            if len(cand_entries) == 1:
                entry = next(iter(cand_entries.values()))
                # Still verify bundle vs single compatibility if names exist
                tg_nm = safe(entry.get("name_ar"))
                if not (name and tg_nm) or _compatible_model_and_pack(name, tg_nm):
                    return {
                        "found": True, "confidence": 0.97,
                        "match_type": "image_uuid", "entry": entry,
                        "details": f"IMG-UUID → {entry.get('raw_sku', '')}",
                    }
            elif len(cand_entries) > 1:
                # Disambiguate multiple variants/bundles sharing an image using name similarity
                clean_eo = clean_name(name)
                scored = []
                for entry in cand_entries.values():
                    tg_nm = safe(entry.get("name_ar"))
                    if name and tg_nm and not _compatible_model_and_pack(name, tg_nm):
                        continue
                    sim = fuzz.token_sort_ratio(clean_eo, clean_name(tg_nm)) if clean_eo else 0
                    scored.append((sim, bool(entry.get("available")), entry))
                if scored:
                    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
                    best_sim, _, best_entry = scored[0]
                    if best_sim >= 55 or len(scored) == 1:
                        return {
                            "found": True,
                            "confidence": round(min(0.97, max(0.90, best_sim / 100.0)), 3),
                            "match_type": "image_uuid", "entry": best_entry,
                            "details": f"IMG-UUID({int(best_sim)}%) → {best_entry.get('raw_sku', '')}",
                        }

    # 5. Exact normalized name match
    clean_n = clean_name(name)
    if cfg.get("use_name_exact", True) and is_tg and clean_n and clean_n in tg_by_name:
        entry = tg_by_name[clean_n]
        if _compatible_model_and_pack(name, safe(entry.get("name_ar"))):
            return {
                "found": True, "confidence": 1.0, "match_type": "name_exact",
                "entry": entry, "details": f"Name={name[:35]}",
            }

    # 6. Guarded Fuzzy Name Match (fixes BUG-073, BUG-098, BUG-128)
    if cfg.get("use_name_fuzzy", True) and is_tg and clean_n:
        min_j = float(cfg.get("name_fuzzy_min", 0.85)) * 100.0
        min_conf = float(cfg.get("min_confidence", 0.85))
        tokens = set(clean_n.split())
        cands = None
        for t in tokens:
            s = inverted_index.get(t, set())
            if cands is None:
                cands = set(s)
            else:
                inter = cands & s
                cands = inter if len(inter) >= 3 else (cands | s)
            if cands and len(cands) > 500:
                break
        if not cands:
            for t in tokens:
                cands = (cands or set()) | inverted_index.get(t, set())
                if len(cands) > 500:
                    break
        if cands:
            cand_list = list(cands)[:800]
            best = process.extract(clean_n, cand_list, scorer=fuzz.token_sort_ratio, limit=5)
            for cand, score, _ in best:
                if score < min_j:
                    continue
                entry = tg_by_name[cand]
                tg_nm = safe(entry.get("name_ar"))
                if not _compatible_model_and_pack(name, tg_nm):
                    continue
                jac = _token_jaccard(clean_n, cand)
                len_ratio = min(len(clean_n), len(cand)) / float(max(len(clean_n), len(cand), 1))
                if jac < 0.60 or len_ratio < 0.65:
                    continue
                # Fixed BUG-128: no artificial * 0.98 cap blocking high confidence
                conf = round(min(0.99, score / 100.0), 4)
                if conf >= min_conf:
                    return {
                        "found": True, "confidence": conf,
                        "match_type": f"name_fuzzy_{int(score)}%",
                        "entry": entry,
                        "details": f"'{name[:28]}' ≈ '{cand[:28]}' (J={jac:.2f})",
                    }

    return {
        "found": False, "confidence": 0.0, "match_type": "no_match",
        "entry": None, "details": "",
    }


# ═══════════════════════════════════════════════════════════════════
# [16] COMPARISON ENGINE
# ═══════════════════════════════════════════════════════════════════
COMPARISON_MODES = {
    "sku_only": "🔑 مقارنة الأكواد فقط",
    "stock":    "📦 مقارنة المخزون والتوفر",
    "price":    "💰 مقارنة الأسعار والهوامش",
    "combined": "🎯 مقارنة شاملة (مخزون + سعر)",
}


def resolve_thumb(product, tg_by_sku=None, matched_entry=None):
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
    entry = matched_entry
    if not entry and tg_by_sku:
        key = norm_sku(product.get("sku") or product.get("taager_code"))
        entry = tg_by_sku.get(key)
    if isinstance(entry, dict):
        for f in ("image", "thumb", "thumbnail", "img"):
            v = safe(entry.get(f))
            if v:
                return v
        e_imgs = entry.get("images") or []
        if isinstance(e_imgs, list) and e_imgs:
            return safe(e_imgs[0])
    return ""


class ComparisonResult:
    __slots__ = (
        "product", "match", "is_taager", "bucket", "reason",
        "stock_issue", "price_issue", "needs_link",
        "issues", "resolved_thumb", "cost", "suggested_price", "margin",
        "matched_tg_sku", "matched_tg_name", "taager_low_stock",
    )

    def __init__(self):
        self.product = None
        self.match = None
        self.is_taager = False
        self.bucket = "review"
        self.reason = ""
        self.stock_issue = None
        self.price_issue = None
        self.needs_link = False
        self.issues = []
        self.resolved_thumb = ""
        self.cost = 0.0
        self.suggested_price = 0
        self.margin = None
        self.matched_tg_sku = ""
        self.matched_tg_name = ""
        self.taager_low_stock = False

    def to_record(self):
        p = self.product
        return {
            "id": p.get("id"),
            "name": safe(p.get("name")),
            "sku": safe(p.get("sku") or p.get("taager_code")),
            "taager_code": safe(p.get("taager_code")),
            "matched_tg_sku": self.matched_tg_sku,
            "matched_tg_name": self.matched_tg_name,
            "needs_link": self.needs_link,
            "quantity": int(p.get("quantity") or 0),
            "track_stock": bool(p.get("track_stock")),
            "disable_orders": bool(p.get("disable_orders_for_no_stock")),
            "hidden": bool(p.get("hidden")),
            "price": p.get("price"),
            "sale_price": p.get("sale_price"),
            "created_at": safe(p.get("created_at")),
            "match_type": self.match["match_type"] if self.match else "no_match",
            "confidence": round(self.match["confidence"], 3) if self.match else 0,
            "match_details": self.match["details"] if self.match else "",
            "reason": self.reason,
            "bucket": self.bucket,
            "issues": list(self.issues),
            "stock_issue": self.stock_issue,
            "price_issue": self.price_issue,
            "resolved_thumb": self.resolved_thumb,
            "taager_available": self.match["entry"]["available"]
                if self.match and self.match.get("entry") else None,
            "taager_low_stock": self.taager_low_stock,
            "cost": self.cost,
            "suggested_price": self.suggested_price,
            "margin": self.margin,
            "_raw": p,
        }


def run_comparison(eo_products, tg_by_sku, tg_by_name, cfg,
                   mode="combined", country="",
                   aliases=None, was_zeroed_fn=None,
                   stop_check=None, progress=None):
    buckets = {"skip": [], "zero": [], "restore": [], "archive": [], "review": []}
    match_stats = Counter()
    archive_days = int(cfg.get("archive_age_days", 365))
    pricing_cfg = get_country_pricing(cfg, country or cfg.get("active_country", "EGY"))
    restore_policy = cfg.get("restore_policy", {})
    only_tvs = bool(restore_policy.get("only_if_tvs_zeroed", True))
    zero_delisted = bool(cfg.get("zero_delisted_taager", True))

    inverted = defaultdict(set)
    for nk in tg_by_name:
        for tok in nk.split():
            inverted[tok].add(nk)

    sku_prefix_map, sku_suffix_map = build_sku_signature_index(tg_by_sku)
    img_uuid_index = build_image_uuid_index(tg_by_sku)
    aliases = aliases or {}

    def eval_one(p):
        r = ComparisonResult()
        r.product = p
        r.is_taager = is_taager_product(p)
        r.match = match_product(
            p, tg_by_sku, tg_by_name, inverted,
            sku_prefix_map, sku_suffix_map, cfg, r.is_taager,
            aliases=aliases, img_uuid_index=img_uuid_index,
        )
        entry = r.match.get("entry") if r.match else None
        r.resolved_thumb = resolve_thumb(p, tg_by_sku, matched_entry=entry)

        if entry and isinstance(entry, dict):
            r.cost = float(entry.get("cost") or 0.0)
            r.matched_tg_sku = safe(entry.get("raw_sku"))
            r.matched_tg_name = safe(entry.get("name_ar"))
            r.taager_low_stock = bool(entry.get("low_stock", False))
            if not r.resolved_thumb and entry.get("image"):
                r.resolved_thumb = safe(entry.get("image"))
            # Detect whether EO product is missing native Taager SKU/code link (IMP-016)
            eo_sku = norm_sku(p.get("sku"))
            eo_tc = norm_sku(p.get("taager_code"))
            tg_sku_norm = norm_sku(r.matched_tg_sku)
            if tg_sku_norm and (eo_sku != tg_sku_norm or eo_tc != tg_sku_norm):
                r.needs_link = True
                r.issues.append("needs_taager_link")

        eo_qty = int(p.get("quantity") or 0)
        eo_track = bool(p.get("track_stock", False))
        eo_disable = bool(p.get("disable_orders_for_no_stock", False))
        eo_hidden = bool(p.get("hidden", False))

        # --- STOCK EVALUATION (Fixes BUG-054, BUG-068, BUG-099, BUG-113, BUG-123) ---
        if r.match["found"] and entry:
            is_av = bool(entry.get("available", False))
            if is_av:
                # A product is ONLY blocked/inactive if qty == 0 AND stock tracking blocks orders
                is_blocked_oos = (eo_qty <= 0 and eo_track)
                if is_blocked_oos:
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
                elif r.taager_low_stock and eo_qty > int(cfg.get("low_stock_qty", 5)):
                    r.issues.append("taager_low_stock_warning")
            else:
                # Out of stock on Taager -> MUST be qty=0, track_stock=True, disable_orders_for_no_stock=True
                if not eo_hidden and not (eo_qty == 0 and eo_track and eo_disable):
                    r.stock_issue = "needs_zero"
                    r.issues.append("stock_not_zeroed")
        elif r.is_taager and not eo_hidden:
            # Confirmed Taager product completely missing/delisted from current feed (BUG-068)
            if zero_delisted and not (eo_qty == 0 and eo_track and eo_disable):
                r.stock_issue = "needs_zero_delisted"
                r.issues.append("delisted_taager_active")

        # --- PRICING EVALUATION (Fixes BUG-003, BUG-048, BUG-050, BUG-064, BUG-069, BUG-089) ---
        if r.match["found"] and r.cost > 0:
            try:
                base_p = float(p.get("price") or 0)
            except Exception:
                base_p = 0.0
            try:
                sale_p = float(p.get("sale_price") or 0)
            except Exception:
                sale_p = 0.0
            cur_price = sale_p if (0 < sale_p < base_p or (base_p <= 0 and sale_p > 0)) else base_p

            safety = margin_safety_check(
                r.cost, cur_price,
                min_margin_pct=float(pricing_cfg.get("min_margin_pct", 15)),
                min_margin_abs=float(pricing_cfg.get("min_margin_abs", 20)),
            )
            r.margin = safety
            r.suggested_price = compute_selling_price(
                r.cost,
                margin_type=pricing_cfg.get("margin_type", "fixed"),
                margin_value=float(pricing_cfg.get("margin_value", 100)),
                round_to_9=bool(pricing_cfg.get("round_to_9", True)),
                round_step=int(pricing_cfg.get("round_step", 10)),
            )
            if not safety["is_safe"]:
                r.price_issue = {
                    "current": cur_price, "base_price": base_p, "sale_price": sale_p,
                    "cost": r.cost, "suggested": r.suggested_price,
                    "reason": safety["reason"],
                    "margin_abs": safety["margin_abs"],
                    "margin_pct": safety["margin_pct"],
                }
                r.issues.append(f"price_{safety['reason']}")

        r.bucket, r.reason = _assign_bucket(r, mode, archive_days)
        return r

    max_workers = cfg.get("max_workers") if isinstance(cfg.get("max_workers"), int) else 6
    max_workers = max(2, min(12, max_workers))
    total = len(eo_products)
    chunk_size = 500
    processed = 0
    raw_results = []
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
                raw_results.append(r)
                processed += 1
                if progress and processed % 100 == 0:
                    progress(f"Compared {processed}/{total}...")

    # 1-to-1 Collision Detection for fuzzy/name matches (BUG-098)
    fuzzy_claims = defaultdict(list)
    for r in raw_results:
        if r.match and r.match.get("found") and r.match["match_type"].startswith("name_fuzzy"):
            if r.matched_tg_sku:
                fuzzy_claims[norm_sku(r.matched_tg_sku)].append(r)
    for tg_k, claimants in fuzzy_claims.items():
        if len(claimants) > 1:
            claimants.sort(key=lambda x: x.match["confidence"], reverse=True)
            for loser in claimants[1:]:
                loser.issues.append("fuzzy_collision_review")
                loser.bucket = "review"
                loser.reason = f"collision:{loser.matched_tg_sku}"

    for r in raw_results:
        match_stats[r.match["match_type"]] += 1
        buckets[r.bucket].append(r.to_record())

    return buckets, match_stats


def _assign_bucket(r: ComparisonResult, mode: str, archive_days: int):
    eo_hidden = bool(r.product.get("hidden", False))

    if not r.match["found"]:
        if not r.is_taager:
            return "review", "local_or_other_supplier"
        if eo_hidden:
            return "skip", "already_hidden"
        if r.stock_issue == "needs_zero_delisted" and mode in ("stock", "combined"):
            return "zero", "delisted_from_taager_feed"
        dt = parse_date(safe(r.product.get("created_at")))
        age = days_since(dt)
        if age and age >= archive_days:
            return "archive", f"orphan_{age}d"
        return "review", "not_in_current_feed"

    if mode == "sku_only":
        return ("review", "needs_taager_link") if r.needs_link else ("skip", "matched_sku")
    if mode == "stock":
        if r.stock_issue == "needs_restore": return "restore", "available_reactivation"
        if r.stock_issue == "needs_zero":    return "zero", "out_of_stock"
        return "skip", "stock_ok"
    if mode == "price":
        if r.price_issue: return "review", f"price_{r.price_issue['reason']}"
        return "skip", "price_ok"

    # Combined mode
    if r.stock_issue == "needs_restore": return "restore", "available_reactivation"
    if r.stock_issue == "needs_zero":    return "zero", "out_of_stock"
    if r.price_issue:                    return "review", f"price_{r.price_issue['reason']}"
    if r.needs_link:                     return "review", "needs_taager_link"
    return "skip", "all_healthy"


# ═══════════════════════════════════════════════════════════════════
# [17] PAYLOAD BUILDER (Fixes BUG-005, BUG-054, BUG-083)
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

    def build_full(self, product, action_key, target_qty, tg_by_sku=None,
                   override=None, matched_entry=None):
        thumb = resolve_thumb(product, tg_by_sku, matched_entry=matched_entry)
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

        # Preserve existing stock/visibility state so price/link patches never wipe them (BUG-083)
        payload = {
            "name": safe(product.get("name")),
            "thumb": thumb,
            "images": norm_images[:10],
            "quantity": int(product.get("quantity") or 0),
            "track_stock": bool(product.get("track_stock", False)),
            "disable_orders_for_no_stock": bool(product.get("disable_orders_for_no_stock", False)),
            "hidden": bool(product.get("hidden", False)),
        }
        for f in ("price", "sale_price", "slug", "description", "sku", "taager_code", "cost_price"):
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
            payload["quantity"] = max(0, int(target_qty))

        payload.update(self._flags_for(action_key))
        if override:
            payload.update(override)

        if not safe(payload.get("name")):
            payload["name"] = safe(product.get("name")) or "Unnamed Product"
        return payload

    @staticmethod
    def _flags_for(action_key):
        # BUG-054 fix: restore & enable_track keep disable_orders_for_no_stock=True by default
        if action_key in ("zero", "enable_track", "restore", "set_custom_qty"):
            return {"track_stock": True, "disable_orders_for_no_stock": True}
        if action_key == "disable_track":
            return {"track_stock": False, "disable_orders_for_no_stock": False}
        if action_key == "archive":
            return {"hidden": True, "quantity": 0, "track_stock": True, "disable_orders_for_no_stock": True}
        if action_key == "unarchive":
            return {"hidden": False}
        return {}


# ═══════════════════════════════════════════════════════════════════
# [18] ACTION ENGINE (Fixes BUG-005, BUG-048, BUG-054, BUG-114, IMP-016)
# ═══════════════════════════════════════════════════════════════════
class ActionField(str, Enum):
    STOCK = "stock"
    PRICE = "price"
    VISIBILITY = "visibility"
    IMPORT = "import"
    LINK = "link"


STOCK_ACTIONS = {
    "zero":           {"label": "🔴 تصفير النافذ"},
    "restore":        {"label": "🟢 استعادة المتاح"},
    "set_custom_qty": {"label": "✏️ كمية مخصصة"},
    "enable_track":   {"label": "⚙️ تفعيل التتبع"},
    "disable_track":  {"label": "♾️ مخزون مفتوح"},
}
PRICE_ACTIONS = {
    "apply_formula":    {"label": "🧮 معادلة الربح"},
    "set_custom_price": {"label": "💵 سعر مخصص"},
    "set_sale_price":   {"label": "🏷️ سعر تخفيض"},
    "clear_sale_price": {"label": "🧹 إلغاء التخفيض"},
}
VISIBILITY_ACTIONS = {
    "archive":   {"label": "📦 أرشفة"},
    "unarchive": {"label": "👁️ إظهار"},
}
LINK_ACTIONS = {
    "sync_taager_link": {"label": "🔗 ربط أكواد تاجر (SKU + taager_code)"},
}
IMPORT_ACTIONS = {
    "import_new": {"label": "⬆️ استيراد جديد من تاجر"},
}
ACTION_GROUPS = {
    ActionField.STOCK: STOCK_ACTIONS,
    ActionField.PRICE: PRICE_ACTIONS,
    ActionField.VISIBILITY: VISIBILITY_ACTIONS,
    ActionField.LINK: LINK_ACTIONS,
    ActionField.IMPORT: IMPORT_ACTIONS,
}

STOCK_FAST_ACTIONS = {"zero", "restore", "set_custom_qty"}


def build_action_payload(field, action_key, product, context):
    if field == ActionField.STOCK:
        if action_key == "zero":
            return {"quantity": 0, "track_stock": True, "disable_orders_for_no_stock": True}
        if action_key == "restore":
            qty = max(1, int(context.get("target_qty") or 50))
            # BUG-005 & BUG-054: honor saved original_track/original_disable, safe default True/True
            orig_track = context.get("restore_track")
            orig_disable = context.get("restore_disable")
            return {
                "quantity": qty,
                "track_stock": True if orig_track is None else bool(orig_track),
                "disable_orders_for_no_stock": True if orig_disable is None else bool(orig_disable),
            }
        if action_key == "set_custom_qty":
            qty = max(0, int(context.get("custom_qty", 0)))
            return {"quantity": qty, "track_stock": True, "disable_orders_for_no_stock": True}
        if action_key == "disable_track":
            return {"track_stock": False, "disable_orders_for_no_stock": False}
        if action_key == "enable_track":
            return {"track_stock": True, "disable_orders_for_no_stock": True}
        return {}

    if field == ActionField.PRICE:
        cur_base = float(product.get("price") or 0)
        cur_sale = float(product.get("sale_price") or 0)

        if action_key == "clear_sale_price":
            return {"price": max(1, int(round(cur_base))), "sale_price": 0}

        if action_key == "set_sale_price":
            sp = float(context.get("sale_price") or context.get("new_price") or 0)
            if sp < 0:
                return {}
            # Preserve base price! Do NOT overwrite base price with sale_price (BUG-048/114)
            base_out = int(round(cur_base)) if cur_base > sp else int(round(sp))
            return {"price": base_out, "sale_price": int(round(sp))}

        new_price = context.get("new_price")
        if new_price is None and action_key == "apply_formula":
            pcfg = context.get("pricing_cfg", {})
            new_price = compute_selling_price(
                context.get("cost", 0),
                margin_type=pcfg.get("margin_type", "fixed"),
                margin_value=float(pcfg.get("margin_value", 100)),
                round_to_9=bool(pcfg.get("round_to_9", True)),
                round_step=int(pcfg.get("round_step", 10)),
            )
        np_int = int(round(float(new_price or 0)))
        if np_int <= 0:
            return {}
        payload = {"price": np_int}
        # BUG-048 fix: clear stale sale_price whenever raising/recomputing price so old discount never sells at a loss!
        if cur_sale > 0:
            payload["sale_price"] = 0
        cost = float(context.get("cost") or 0)
        if cost > 0:
            payload["cost_price"] = round(cost, 2)
        return payload

    if field == ActionField.VISIBILITY:
        if action_key == "archive":
            return {"hidden": True, "quantity": 0, "track_stock": True, "disable_orders_for_no_stock": True}
        if action_key == "unarchive":
            return {"hidden": False}
        return {}

    if field == ActionField.LINK:
        if action_key == "sync_taager_link":
            tg_sku = safe(context.get("matched_tg_sku"))
            if not tg_sku:
                return {}
            payload = {
                "sku": tg_sku,
                "taager_code": tg_sku,
                "is_taager_submit_active": bool(context.get("enable_taager_submit", True)),
            }
            cost = float(context.get("cost") or 0)
            if cost > 0:
                payload["cost_price"] = round(cost, 2)
            return payload
        return {}

    return {}
