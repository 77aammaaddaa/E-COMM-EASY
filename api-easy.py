#!/usr/bin/env python3
"""
=====================================================================
TechnoSync — المطابقة الصارمة (ثقة ≥ 95% فقط)
=====================================================================
منطق المطابقة:
  1. SKU Exact                    → 100%
  2. SKU Signature (آخر 6 أحرف)   → 95%
  3. Name Exact                   → 100%
  4. Name Strict Fuzzy (Jaccard)  → 95%

كل ما دون 95% = غير مطابق (يتيم)
=====================================================================
"""

import os
import sys
import io
import re
import json
import time
import argparse
from datetime import datetime, timezone
from collections import Counter, defaultdict

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    except Exception:
        pass

# ============================================================
# الإعدادات
# ============================================================
EO_KEY = os.getenv("EASYORDERS_API_KEY", "ab6d0b8f-a003-4da2-a3c1-7ff3b061b8e1")
TG_KEY = os.getenv("TAAGER_API_KEY", "TK-Dh3Fn4ViG4StXV8P59lAkbeEfTjcC6ni9h6VGxrBDNfkAg-20260518161014-009416373A10D31649ABA00EB51585BC")

EO_BASE = "https://api.easy-orders.net/api/v1/external-apps"
TG_BASE = "https://public.api.taager.com/v0"

EO_H = {"Api-Key": EO_KEY, "Accept": "application/json"}
TG_H = {"x-api-key": TG_KEY, "accept": "application/json", "User-Agent": "StrictMatch/1.0"}

SESSION = requests.Session()
SESSION.mount("https://", HTTPAdapter(max_retries=Retry(total=3, backoff_factor=1.5)))

EO_FIELDS = ",".join([
    "id", "name", "sku", "taager_code",
    "quantity", "track_stock", "disable_orders_for_no_stock",
    "hidden", "price", "thumb", "created_at",
])

TG_AVAILABLE = {"available", "available_with_low_qty", "in_stock", "true", "1"}

# ⚙️ إعدادات صارمة
SKU_SIG_LEN = 6            # طول التوقيع (آخر أحرف)
SKU_PREFIX_CHECK = 8       # أول N أحرف يجب أن تتطابق أيضاً (check إضافي)
NAME_JACCARD_MIN = 0.90    # حد أدنى لمطابقة الاسم
NAME_LEN_TOLERANCE = 0.20  # فرق الطول المسموح (20%)
MIN_CONFIDENCE = 0.95      # الحد الأدنى للقبول

# فترة الانتظار
SLEEP_EO = 2.0
SLEEP_TG = 2.0

ARCHIVE_AGE_DAYS = 365


# ============================================================
# أدوات
# ============================================================
def hr(n=76, ch="─"):
    print(ch * n)


def safe(v):
    return "" if v is None else str(v).strip()


def norm_sku(s):
    return safe(s).lower()


def norm_name(s):
    """تطبيع قوي للاسم"""
    s = safe(s).lower()
    # إزالة الرموز الترقيمية
    s = re.sub(r"[•\-\u2013\u2014_|/\\.،,\(\)\[\]{}""'':;!?#@$%^&*+=~`]+", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def name_tokens(s):
    """كلمات الاسم (≥2 أحرف، بدون كلمات شائعة)"""
    stop_words = {"من", "في", "على", "مع", "ال", "الـ", "و", "أو", "the", "and", "of", "for", "with"}
    tokens = set()
    for t in norm_name(s).split():
        if len(t) >= 2 and t not in stop_words:
            tokens.add(t)
    return tokens


def sku_signature(sku, n=SKU_SIG_LEN):
    """آخر N أحرف من SKU = التوقيع الفريد"""
    s = norm_sku(sku)
    return s[-n:] if len(s) >= n else s


def sku_prefix(sku, n=SKU_PREFIX_CHECK):
    """أول N أحرف من SKU"""
    s = norm_sku(sku)
    return s[:n] if len(s) >= n else s


def name_jaccard(name1, name2):
    """معامل Jaccard بين مجموعتي الكلمات"""
    t1 = name_tokens(name1)
    t2 = name_tokens(name2)
    if not t1 or not t2:
        return 0.0
    return len(t1 & t2) / len(t1 | t2)


def name_len_ratio(name1, name2):
    """نسبة الطول بين الاسمين (0-1)"""
    l1 = len(norm_name(name1))
    l2 = len(norm_name(name2))
    if l1 == 0 or l2 == 0:
        return 0.0
    return min(l1, l2) / max(l1, l2)


def parse_date(s):
    if not s:
        return None
    try:
        s = s.strip().replace("Z", "+00:00")
        m = re.match(r"^(.+?\.\d{6})\d*(.*)$", s)
        if m:
            s = m.group(1) + (m.group(2) or "")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


def days_since(dt):
    if dt is None:
        return None
    return (datetime.now(timezone.utc) - dt).days


# ============================================================
# جلب EasyOrders
# ============================================================
def fetch_eo():
    print("📦 [EasyOrders] جلب المنتجات...")
    all_products = []
    page = 1
    while page <= 100:
        params = {"limit": 100, "page": page, "fields": EO_FIELDS}
        try:
            r = SESSION.get(f"{EO_BASE}/products", headers=EO_H, params=params, timeout=20)
        except requests.RequestException as e:
            print(f"   ❌ صفحة {page}: {e}")
            break
        if r.status_code != 200:
            break
        try:
            body = r.json()
        except ValueError:
            break
        products = body if isinstance(body, list) else (body.get("data", []) if isinstance(body, dict) else [])
        if not isinstance(products, list) or not products:
            break
        all_products.extend(p for p in products if isinstance(p, dict))
        print(f"   └─ صفحة {page}: {len(products)} | تراكمي: {len(all_products)}")
        page += 1
        time.sleep(SLEEP_EO)
    print(f"✅ [EasyOrders] {len(all_products)} منتج\n")
    return all_products


# ============================================================
# جلب Taager + بناء الفهارس
# ============================================================
def fetch_tg(country="EGY"):
    print(f"🛒 [Taager] جلب كل المنتجات (country={country})...")
    by_sku = {}          # {full_sku: entry}
    by_name = {}         # {normalized_name: entry}
    by_signature = defaultdict(list)  # {signature: [full_skus]}
    page = 1
    total = 0

    while page <= 100:
        params = {"country": country, "pageSize": 50, "page": page}
        try:
            r = SESSION.get(f"{TG_BASE}/products", headers=TG_H, params=params, timeout=20)
        except requests.RequestException as e:
            print(f"   ❌ صفحة {page}: {e}")
            break
        if r.status_code != 200:
            break
        try:
            body = r.json()
        except ValueError:
            break
        products = body.get("products", []) if isinstance(body, dict) else []
        if page == 1:
            total = body.get("count", 0) if isinstance(body, dict) else 0
            print(f"   📊 إجمالي متوقع: {total}")

        if not products:
            break

        for prod in products:
            if not isinstance(prod, dict):
                continue
            name_obj = prod.get("name")
            if isinstance(name_obj, dict):
                pname = safe(name_obj.get("ar")) or safe(name_obj.get("en"))
            else:
                pname = safe(name_obj)

            introduced_at = safe(prod.get("introducedAt"))
            variants = prod.get("variants") or []
            if not isinstance(variants, list):
                continue

            any_avail = False
            for v in variants:
                if not isinstance(v, dict):
                    continue
                sku = safe(v.get("sku"))
                if not sku:
                    continue
                key = norm_sku(sku)
                av = safe(v.get("availability")).lower()
                is_av = av in TG_AVAILABLE
                if is_av:
                    any_avail = True

                existing = by_sku.get(key)
                if existing is None or (is_av and not existing["available"]):
                    by_sku[key] = {
                        "available": is_av,
                        "availability": av,
                        "raw_sku": sku,
                        "name_ar": pname,
                        "introduced_at": introduced_at,
                    }

            # فهرس الاسم
            if pname:
                nk = norm_name(pname)
                if nk:
                    existing = by_name.get(nk)
                    if existing is None or (any_avail and not existing["available"]):
                        by_name[nk] = {
                            "available": any_avail,
                            "availability": "available" if any_avail else "out_of_stock",
                            "name_ar": pname,
                            "sku": "",
                            "introduced_at": introduced_at,
                        }

        print(f"   └─ صفحة {page}: {len(products)} | SKUs: {len(by_sku)} | أسماء: {len(by_name)}")
        if total and page * 50 >= total:
            break
        page += 1
        time.sleep(SLEEP_TG)

    # فهرس التوقيعات
    for sku_key in by_sku.keys():
        if len(sku_key) >= SKU_SIG_LEN:
            by_signature[sku_signature(sku_key)].append(sku_key)

    print(f"✅ [Taager] {len(by_sku)} SKU | {len(by_name)} اسم | {len(by_signature)} توقيع\n")
    return by_sku, by_name, by_signature


# ============================================================
# المطابقة الصارمة
# ============================================================
def strict_match(product, tg_by_sku, tg_by_name, tg_by_signature):
    """
    يبحث عن مطابقة بثقة ≥ MIN_CONFIDENCE فقط.
    returns: dict {found, confidence, match_type, entry, details}
    """
    sku = safe(product.get("sku")) or safe(product.get("taager_code"))
    name = safe(product.get("name"))

    # ══════════════════════════════════════════════
    # المستوى 1: SKU Exact → 100%
    # ══════════════════════════════════════════════
    if sku:
        key = norm_sku(sku)
        if key in tg_by_sku:
            return {
                "found": True,
                "confidence": 1.0,
                "match_type": "sku_exact",
                "entry": tg_by_sku[key],
                "details": f"SKU={sku}",
            }

    # ══════════════════════════════════════════════
    # المستوى 2: SKU Signature → ≥95%
    #   شرطان إلزاميان:
    #     1. آخر 6 أحرف متطابقة
    #     2. أول 8 أحرف متطابقة
    # ══════════════════════════════════════════════
    if sku and len(sku) >= SKU_SIG_LEN + 4:
        sig = sku_signature(sku)
        prefix = sku_prefix(sku)
        candidates = tg_by_signature.get(sig, [])

        for cand_key in candidates:
            cand_raw = tg_by_sku[cand_key]["raw_sku"]
            # شرط 1: التوقيع متطابق (مضمون من الفهرس)
            # شرط 2: البادئة متطابقة
            if sku_prefix(cand_raw) == prefix:
                # ✅ اجتاز كلا الشرطين
                return {
                    "found": True,
                    "confidence": 0.98,
                    "match_type": "sku_signature",
                    "entry": tg_by_sku[cand_key],
                    "details": f"{sku} ≡ {cand_raw} (توقيع {sig})",
                }

    # ══════════════════════════════════════════════
    # المستوى 3: Name Exact → 100%
    # ══════════════════════════════════════════════
    if name:
        nk = norm_name(name)
        if nk and nk in tg_by_name:
            return {
                "found": True,
                "confidence": 1.0,
                "match_type": "name_exact",
                "entry": tg_by_name[nk],
                "details": f"الاسم: {name[:50]}",
            }

    # ══════════════════════════════════════════════
    # المستوى 4: Name Strict Fuzzy → ≥95%
    #   شروط إلزامية:
    #     1. Jaccard ≥ 90%
    #     2. فرق الطول ≤ 20%
    #     3. عدد الكلمات متساوٍ (أو ± 1 فقط)
    # ══════════════════════════════════════════════
    if name:
        t_eo = name_tokens(name)
        if len(t_eo) >= 2:  # نحتاج على الأقل كلمتين للمطابقة الآمنة
            best = None
            for tg_nk, entry in tg_by_name.items():
                jaccard = name_jaccard(name, tg_nk)
                if jaccard < NAME_JACCARD_MIN:
                    continue

                len_ratio = name_len_ratio(name, entry["name_ar"])
                if len_ratio < (1.0 - NAME_LEN_TOLERANCE):
                    continue

                t_tg = name_tokens(tg_nk)
                word_diff = abs(len(t_eo) - len(t_tg))
                if word_diff > 1:
                    continue

                if best is None or jaccard > best["jaccard"]:
                    best = {
                        "jaccard": jaccard,
                        "entry": entry,
                        "name": entry["name_ar"],
                        "word_diff": word_diff,
                    }

            if best:
                # ثقة = jaccard * 0.95 (لضمان عدم تجاوز 100)
                conf = min(0.99, best["jaccard"] * 0.98)
                if conf >= MIN_CONFIDENCE:
                    return {
                        "found": True,
                        "confidence": conf,
                        "match_type": f"name_fuzzy_{int(best['jaccard']*100)}",
                        "entry": best["entry"],
                        "details": f"'{name[:35]}' ≈ '{best['name'][:35]}' (J={int(best['jaccard']*100)}%)",
                    }

    # ══════════════════════════════════════════════
    # لا مطابقة موثوقة → مرفوض
    # ══════════════════════════════════════════════
    return {
        "found": False,
        "confidence": 0.0,
        "match_type": "no_match",
        "entry": None,
        "details": "",
    }


# ============================================================
# التصنيف
# ============================================================
def classify(product, match_result):
    if match_result["found"]:
        entry = match_result["entry"]
        if entry["available"]:
            return "skip", f"available_via_{match_result['match_type']}"
        else:
            return "zero", f"out_of_stock_via_{match_result['match_type']}"

    # لا مطابقة → نستخدم العمر
    eo_date = parse_date(safe(product.get("created_at")))
    age = days_since(eo_date)
    if age is None:
        return "review", "no_match_no_date"
    if age >= ARCHIVE_AGE_DAYS:
        return "archive", f"orphan_old_{age}d"
    return "review", f"orphan_recent_{age}d"


# ============================================================
# المحرك
# ============================================================
def run(eo_products, tg_by_sku, tg_by_name, tg_by_signature):
    print("=" * 76)
    print("  🔬 التحليل الصارم — ثقة ≥ 95% فقط")
    print("=" * 76)

    buckets = {"skip": [], "zero": [], "archive": [], "review": []}
    match_stats = Counter()
    confidence_hist = defaultdict(int)

    total = len(eo_products)
    t0 = time.time()

    for i, p in enumerate(eo_products, 1):
        m = strict_match(p, tg_by_sku, tg_by_name, tg_by_signature)
        match_stats[m["match_type"]] += 1

        # هيستوجرام الثقة
        if m["found"]:
            conf_bucket = int(m["confidence"] * 100)
            confidence_hist[conf_bucket] += 1

        category, reason = classify(p, m)

        record = {
            "id": p.get("id"),
            "name": safe(p.get("name"))[:80],
            "sku": safe(p.get("sku")) or safe(p.get("taager_code")),
            "quantity": p.get("quantity"),
            "created_at": safe(p.get("created_at")),
            "match_type": m["match_type"],
            "confidence": m["confidence"],
            "match_details": m["details"],
            "category": category,
            "reason": reason,
            "taager_available": m["entry"]["available"] if m["entry"] else None,
        }
        buckets[category].append(record)

        if i % 500 == 0:
            print(f"   ⏳ {i}/{total}...")

    elapsed = time.time() - t0
    print(f"✅ اكتمل في {elapsed:.1f} ثانية\n")
    return buckets, match_stats, confidence_hist


# ============================================================
# التقرير
# ============================================================
def print_report(buckets, match_stats, confidence_hist):
    total = sum(len(v) for v in buckets.values())

    print("\n" + "=" * 76)
    print("  📊 تقرير المطابقة الصارمة (≥95%)")
    print("=" * 76)

    # ─── مستويات المطابقة ───
    print(f"\n  🔗 توزيع مستويات المطابقة:")
    hr()
    print(f"  {'المستوى':<30} {'العدد':>8} {'النسبة':>10}")
    hr()

    for mt in ["sku_exact", "sku_signature", "name_exact"]:
        c = match_stats.get(mt, 0)
        pct = c / total * 100 if total else 0
        print(f"  {'🟢 ' + mt:<30} {c:>8} {pct:>9.1f}%")

    # fuzzy بكل مستوياته
    fuzzy_total = 0
    for mt, c in sorted(match_stats.items()):
        if mt.startswith("name_fuzzy"):
            fuzzy_total += c
            pct = c / total * 100
            print(f"  {'🟡 ' + mt:<30} {c:>8} {pct:>9.1f}%")

    no_match = match_stats.get("no_match", 0)
    pct_nm = no_match / total * 100 if total else 0
    print(f"  {'❌ no_match (يتيم)':<30} {no_match:>8} {pct_nm:>9.1f}%")
    hr()

    matched_total = total - no_match
    print(f"  📊 إجمالي المطابق: {matched_total} ({matched_total/total*100:.1f}%)")

    # ─── التصنيف ───
    print(f"\n  🎯 التصنيف النهائي:")
    hr()
    print(f"  {'1️⃣  ✅ SKIP (متوفر في Taager)':<50} {len(buckets['skip']):>8}")
    print(f"  {'2️⃣  🔴 ZERO (يحتاج تصفير)':<50} {len(buckets['zero']):>8}")
    print(f"  {'3️⃣  📦 ARCHIVE (قديم + يتيم)':<50} {len(buckets['archive']):>8}")
    print(f"  {'3️⃣  🟡 REVIEW (حديث + يتيم)':<50} {len(buckets['review']):>8}")
    hr()
    print(f"  {'الإجمالي':<50} {total:>8}")

    # ─── هيستوجرام الثقة ───
    if confidence_hist:
        print(f"\n  📈 توزيع الثقة للمطابقات الناجحة:")
        hr()
        for conf in sorted(confidence_hist.keys(), reverse=True):
            c = confidence_hist[conf]
            bar = "█" * min(50, c // 5)
            print(f"  {conf:>3}%  {c:>5}  {bar}")

    # ─── عينات SKIP ───
    print(f"\n  ✅ SKIP — كل مستويات المطابقة ({len(buckets['skip'])})")
    hr()
    seen = set()
    shown = 0
    for r in buckets["skip"]:
        if r["match_type"] not in seen:
            seen.add(r["match_type"])
            conf = int(r["confidence"] * 100)
            print(f"  [{r['match_type']:<20} {conf}%] {r['match_details'][:70]}")
            shown += 1
            if shown >= 10:
                break

    # ─── عينات ZERO ───
    if buckets["zero"]:
        print(f"\n  🔴 ZERO — يحتاج تصفير ({len(buckets['zero'])})")
        hr()
        for i, r in enumerate(buckets["zero"][:10], 1):
            print(f"  [{i:>3}] {r['name'][:40]:<42} | {r['match_details'][:60]}")

    # ─── ARCHIVE ───
    print(f"\n  📦 ARCHIVE — أول 10 ({len(buckets['archive'])})")
    hr()
    for i, r in enumerate(buckets["archive"][:10], 1):
        print(f"  [{i:>3}] {r['name'][:45]:<47} | SKU={r['sku'][:20]:<22}")

    # ─── REVIEW ───
    print(f"\n  🟡 REVIEW — أول 10 ({len(buckets['review'])})")
    hr()
    for i, r in enumerate(buckets["review"][:10], 1):
        print(f"  [{i:>3}] {r['name'][:45]:<47} | SKU={r['sku'][:20]:<22}")


# ============================================================
# حفظ
# ============================================================
def save_report(buckets, match_stats, confidence_hist):
    os.makedirs("reports", exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = f"reports/strict_match_{ts}.json"

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "config": {
            "min_confidence": MIN_CONFIDENCE,
            "sku_sig_len": SKU_SIG_LEN,
            "sku_prefix_check": SKU_PREFIX_CHECK,
            "name_jaccard_min": NAME_JACCARD_MIN,
            "name_len_tolerance": NAME_LEN_TOLERANCE,
            "archive_age_days": ARCHIVE_AGE_DAYS,
        },
        "summary": {
            "total": sum(len(v) for v in buckets.values()),
            "skip": len(buckets["skip"]),
            "zero": len(buckets["zero"]),
            "archive": len(buckets["archive"]),
            "review": len(buckets["review"]),
        },
        "match_type_distribution": dict(match_stats),
        "confidence_histogram": dict(confidence_hist),
        "skip_sample": buckets["skip"][:200],
        "zero_all": buckets["zero"],
        "archive_sample": buckets["archive"][:500],
        "review_all": buckets["review"],
    }

    with open(path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    print(f"\n💾 تقرير محفوظ: {path}")


# ============================================================
# نقطة الدخول
# ============================================================
def main():
    parser = argparse.ArgumentParser(prog="strict_match")
    parser.add_argument("--country", default="EGY")
    parser.add_argument("--no-save", action="store_true")
    args = parser.parse_args()

    print("╔" + "═" * 74 + "╗")
    print("║  TechnoSync — المطابقة الصارمة (ثقة ≥ 95%)".ljust(74) + "║")
    print("╚" + "═" * 74 + "╝")

    start = time.time()

    tg_by_sku, tg_by_name, tg_by_signature = fetch_tg(country=args.country)
    if not tg_by_sku:
        print("❌ فهرس Taager فارغ.")
        return 1

    eo_products = fetch_eo()
    if not eo_products:
        print("❌ لا منتجات.")
        return 1

    buckets, match_stats, conf_hist = run(eo_products, tg_by_sku, tg_by_name, tg_by_signature)
    print_report(buckets, match_stats, conf_hist)

    if not args.no_save:
        save_report(buckets, match_stats, conf_hist)

    print(f"\n⏱️  المدة الإجمالية: {time.time() - start:.1f} ثانية")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n⏹️  تم الإيقاف.")
        sys.exit(130)