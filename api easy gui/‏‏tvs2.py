#!/usr/bin/env python3
"""
=====================================================================
TVS — Full Field Discovery
=====================================================================
- Pulls sample product from ALL active countries × BOTH platforms
- Recursively dumps EVERY field path (nested dicts + lists)
- Saves raw JSON samples for offline inspection
- Compares fields across countries to detect schema drift
=====================================================================
"""

import os, sys, io, re, json, time
from pathlib import Path
from datetime import datetime

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# UTF-8 stdout
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    except Exception:
        pass

# ─── Paths ───
BASE_DIR = Path(__file__).parent.resolve()
ENV_FILE = BASE_DIR / ".env"
OUT_DIR  = BASE_DIR / "field_discovery"
OUT_DIR.mkdir(exist_ok=True)

# ─── HTTP ───
SESSION = requests.Session()
SESSION.mount("https://", HTTPAdapter(
    max_retries=Retry(total=2, backoff_factor=1.5),
    pool_connections=10, pool_maxsize=10,
))
EO_BASE = "https://api.easy-orders.net/api/v1/external-apps"
TG_BASE = "https://public.api.taager.com/v0"


# ═══════════════════════════════════════════════════════════════════
# .env loader
# ═══════════════════════════════════════════════════════════════════
def load_env():
    env = {}
    if not ENV_FILE.exists():
        return env
    for line in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def discover_countries(env):
    """Return {slot: {iso, eo, tg}} for active countries."""
    slots = set()
    for k in env:
        m = re.match(r"^([A-Z]{2,4})_ACTIVE$", k)
        if m:
            slots.add(m.group(1))
    countries = {}
    for slot in sorted(slots):
        eo = env.get(f"{slot}_EASYORDERS_API_KEY", "")
        tg = env.get(f"{slot}_TAAGER_API_KEY", "")
        iso = env.get(f"{slot}_COUNTRY_CODE", slot)
        active = env.get(f"{slot}_ACTIVE", "").lower() in ("1", "true", "yes")
        if active and eo and tg:
            countries[slot] = {"iso": iso, "eo": eo, "tg": tg}
    return countries


# ═══════════════════════════════════════════════════════════════════
# Recursive path dumper
# ═══════════════════════════════════════════════════════════════════
def dump_paths(obj, prefix="", depth=0, max_depth=8, out=None):
    """Return list of (path, type, sample) tuples."""
    if out is None:
        out = []
    if depth > max_depth:
        return out

    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else k
            t = type(v).__name__
            if isinstance(v, dict):
                sample = "{...}"
            elif isinstance(v, list):
                sample = f"[{len(v)} items]"
            else:
                s = "" if v is None else str(v)
                sample = s[:80] + ("..." if len(s) > 80 else "")
            out.append((path, t, sample))
            dump_paths(v, path, depth + 1, max_depth, out)

    elif isinstance(obj, list) and obj:
        path = f"{prefix}[0]"
        out.append((path, f"list[{len(obj)}]", ""))
        dump_paths(obj[0], path, depth + 1, max_depth, out)

    return out


# ═══════════════════════════════════════════════════════════════════
# Sample pullers
# ═══════════════════════════════════════════════════════════════════
EO_EXPLICIT_FIELDS = ",".join([
    "id", "name", "sku", "taager_code", "quantity", "track_stock",
    "disable_orders_for_no_stock", "hidden", "price", "sale_price",
    "slug", "description", "thumb", "images", "created_at",
    "categories", "variations", "variants", "store_id", "position",
    "custom_currency", "is_free_shipping", "show_landing_in_same_page",
    "is_quantity_hidden", "is_header_hidden", "is_checkout_before_description",
    "hide_related_products", "is_digital", "is_cloaking_active",
])


def pull_easyorders_sample(key, variant="default"):
    """variant: 'default' | 'explicit_fields'"""
    url = f"{EO_BASE}/products"
    headers = {"Api-Key": key, "Accept": "application/json"}
    params = {"limit": 1, "page": 1}
    if variant == "explicit_fields":
        params["fields"] = EO_EXPLICIT_FIELDS

    try:
        r = SESSION.get(url, headers=headers, params=params, timeout=20)
        if r.status_code != 200:
            return None, f"HTTP {r.status_code}"
        body = r.json()
        if isinstance(body, list):
            items = body
        elif isinstance(body, dict):
            items = body.get("data", [])
            if not isinstance(items, list):
                items = []
        else:
            items = []
        return (items[0] if items else None), None
    except Exception as e:
        return None, str(e)


def pull_taager_sample(key, country_iso):
    url = f"{TG_BASE}/products"
    headers = {"x-api-key": key, "accept": "application/json",
               "User-Agent": "FieldDiscovery/1.0"}
    params = {"country": country_iso, "pageSize": 1, "page": 1}
    try:
        r = SESSION.get(url, headers=headers, params=params, timeout=20)
        if r.status_code != 200:
            return None, f"HTTP {r.status_code}"
        body = r.json()
        items = body.get("products", []) if isinstance(body, dict) else []
        if not isinstance(items, list):
            items = []
        return (items[0] if items else None), None
    except Exception as e:
        return None, str(e)


# ═══════════════════════════════════════════════════════════════════
# Printing helpers
# ═══════════════════════════════════════════════════════════════════
def hr(char="═", n=90):
    print(char * n)


def header(title):
    print()
    hr()
    print(f"  {title}")
    hr()


def print_paths(paths):
    if not paths:
        print("  (no paths)")
        return
    print(f"  {'Path':<58} {'Type':<14} Sample")
    hr("─")
    for p, t, s in paths:
        print(f"  {p[:56]:<58} {t:<14} {s[:70]}")


# ═══════════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════════
def main():
    print()
    hr("═")
    print("  TVS — FULL FIELD DISCOVERY REPORT")
    print(f"  Generated: {datetime.now().isoformat(timespec='seconds')}")
    hr("═")

    if not ENV_FILE.exists():
        print(f"\n❌ .env not found: {ENV_FILE}")
        return 1

    env = load_env()
    countries = discover_countries(env)

    if not countries:
        print("\n❌ No active countries found in .env")
        print("   Expected: {SLOT}_EASYORDERS_API_KEY, {SLOT}_TAAGER_API_KEY, {SLOT}_ACTIVE=true")
        return 1

    print(f"\n🌍 Active countries: {', '.join(countries.keys())}\n")

    all_results = {}

    for slot, cfg in countries.items():
        header(f"🌍 {slot}  (ISO={cfg['iso']})")

        # ═══ EasyOrders ═══
        print(f"\n📦 EasyOrders — {slot}")

        print("  [A] GET /products?limit=1  (default schema)")
        eo_default, err_a = pull_easyorders_sample(cfg["eo"], "default")
        if err_a:
            print(f"      ❌ {err_a}")
        else:
            print(f"      ✅ OK")
        time.sleep(0.4)

        print("  [B] GET /products?limit=1&fields=<explicit list>")
        eo_explicit, err_b = pull_easyorders_sample(cfg["eo"], "explicit_fields")
        if err_b:
            print(f"      ❌ {err_b}")
        else:
            print(f"      ✅ OK")
        time.sleep(0.4)

        # ═══ Taager ═══
        print(f"\n🛒 Taager — {slot}")
        print("  [A] GET /products?pageSize=1&page=1")
        tg, err_tg = pull_taager_sample(cfg["tg"], cfg["iso"])
        if err_tg:
            print(f"      ❌ {err_tg}")
        else:
            print(f"      ✅ OK")
        time.sleep(0.4)

        # ═══ Dump paths ═══
        eo_paths_d = dump_paths(eo_default) if eo_default else []
        eo_paths_e = dump_paths(eo_explicit) if eo_explicit else []
        tg_paths   = dump_paths(tg) if tg else []

        if eo_paths_d:
            print(f"\n  📋 EasyOrders DEFAULT fields: {len(eo_paths_d)} paths")
            print_paths(eo_paths_d)

        if eo_paths_e:
            set_d = {p for p, _, _ in eo_paths_d}
            extra = [x for x in eo_paths_e if x[0] not in set_d]
            if extra:
                print(f"\n  🆕 EasyOrders EXTRA fields (with explicit request): {len(extra)}")
                print_paths(extra)
            else:
                print(f"\n  ⚠️ No extra EO fields with explicit request (same as default)")

        if tg_paths:
            print(f"\n  📋 Taager fields: {len(tg_paths)} paths")
            print_paths(tg_paths)

        # ═══ Save ═══
        country_dir = OUT_DIR / slot
        country_dir.mkdir(exist_ok=True)

        if eo_default:
            (country_dir / "easyorders_default.json").write_text(
                json.dumps(eo_default, ensure_ascii=False, indent=2), encoding="utf-8")
        if eo_explicit:
            (country_dir / "easyorders_explicit.json").write_text(
                json.dumps(eo_explicit, ensure_ascii=False, indent=2), encoding="utf-8")
        if tg:
            (country_dir / "taager_sample.json").write_text(
                json.dumps(tg, ensure_ascii=False, indent=2), encoding="utf-8")

        (country_dir / "easyorders_paths.txt").write_text(
            "\n".join(f"{p} | {t} | {s}" for p, t, s in eo_paths_d + eo_paths_e),
            encoding="utf-8")
        (country_dir / "taager_paths.txt").write_text(
            "\n".join(f"{p} | {t} | {s}" for p, t, s in tg_paths),
            encoding="utf-8")

        all_results[slot] = {
            "iso": cfg["iso"],
            "eo_default_count":  len(eo_paths_d),
            "eo_explicit_count": len(eo_paths_e),
            "tg_count":          len(tg_paths),
            "eo_default_paths":  [p for p, _, _ in eo_paths_d],
            "eo_explicit_paths": [p for p, _, _ in eo_paths_e],
            "tg_paths":          [p for p, _, _ in tg_paths],
        }

        print(f"\n  💾 Saved: {country_dir}/")

    # ═══ Cross-country comparison ═══
    header("📊 CROSS-COUNTRY SCHEMA COMPARISON")

    print(f"\n  {'Country':<8} {'EO default':<12} {'EO explicit':<12} {'Taager':<12}")
    hr("─")
    for slot, r in all_results.items():
        print(f"  {slot:<8} {r['eo_default_count']:<12} "
              f"{r['eo_explicit_count']:<12} {r['tg_count']:<12}")

    # Common EO fields
    print(f"\n  📋 EasyOrders fields common to ALL countries:")
    hr("─")
    eo_common = None
    for r in all_results.values():
        s = set(r["eo_default_paths"])
        eo_common = s if eo_common is None else (eo_common & s)
    if eo_common:
        for p in sorted(eo_common):
            print(f"    • {p}")

    # Common TG fields
    print(f"\n  📋 Taager fields common to ALL countries:")
    hr("─")
    tg_common = None
    for r in all_results.values():
        s = set(r["tg_paths"])
        tg_common = s if tg_common is None else (tg_common & s)
    if tg_common:
        for p in sorted(tg_common):
            print(f"    • {p}")

    # ═══ Field presence in EO — useful for matching engine ═══
    header("🎯 CRITICAL FIELDS FOR MATCHING ENGINE")

    critical_eo = ["id", "name", "sku", "taager_code",
                   "quantity", "track_stock", "disable_orders_for_no_stock",
                   "thumb", "images", "price", "sale_price",
                   "slug", "description", "created_at",
                   "variants", "categories"]

    print(f"\n  {'Field':<35} {'Present?'}")
    hr("─")
    for f in critical_eo:
        found_in = [s for s, r in all_results.items()
                    if any(p == f or p.startswith(f + ".") or p.startswith(f + "[")
                           for p in r["eo_explicit_paths"] or r["eo_default_paths"])]
        status = "✅ " + ",".join(found_in) if found_in else "❌ MISSING"
        print(f"  {f:<35} {status}")

    # ═══ Save summary ═══
    summary_path = OUT_DIR / "summary.json"
    summary_path.write_text(
        json.dumps(all_results, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n💾 Full summary: {summary_path}")
    print(f"💾 All samples:  {OUT_DIR}")
    print()

    hr("═")
    print("  DONE")
    hr("═")
    return 0


if __name__ == "__main__":
    sys.exit(main())