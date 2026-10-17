#!/usr/bin/env python3
"""Verify all API keys for EGY, KSA, UAE — BUG-FIXED."""

import requests

KEYS = {
    "EGY": {
        "easy": "ab6d0b8f-a003-4da2-a3c1-7ff3b061b8e1",
        "taager": "TK-Dh3Fn4ViG4StXV8P59lAkbeEfTjcC6ni9h6VGxrBDNfkAg-20260518161014-009416373A10D31649ABA00EB51585BC",
    },
    "KSA": {
        "easy": "337377e0-7f8e-481b-adb4-d0717fd277fd",
        "taager": "TK-fKTgQ2w1I6u005oui2wy4lvgkfzqk_P95IydEk6HP3grdA-20261013130900-86BC00D714847C41F44EBCFFD7A45EAE",
    },
    "UAE": {
        "easy": "db9b3e85-bb99-436f-a99f-99139e2e8922",
        "taager": "TK-HdxC1b5iLJleyONpUjCWivWgrNn_GeIiJfozYrv-4mwquA-20261012233211-B2652C33E3516E6C36B4247F6896B9C6",
    },
}

COUNTRY_CODE = {"EGY": "EGY", "KSA": "SAU", "UAE": "ARE"}


def verify_easy(key):
    """EasyOrders — handle both list and dict responses."""
    url = "https://api.easy-orders.net/api/v1/external-apps/products"
    try:
        r = requests.get(url,
                         headers={"Api-Key": key, "Accept": "application/json"},
                         params={"limit": 1}, timeout=15)
        if r.status_code != 200:
            return {"status": r.status_code, "ok": False}

        body = r.json()

        # ✅ الإصلاح: تعامل مع الحالتين
        if isinstance(body, list):
            count = len(body)
        elif isinstance(body, dict):
            count = body.get("total") or body.get("count")
            if count is None and isinstance(body.get("data"), list):
                count = len(body["data"])
        else:
            count = "?"

        return {"status": r.status_code, "ok": True, "count": count}
    except Exception as e:
        return {"status": -1, "ok": False, "error": str(e)}


def verify_taager(key, country):
    """Taager — returns dict with count."""
    url = "https://public.api.taager.com/v0/products"
    try:
        r = requests.get(url,
                         headers={"x-api-key": key, "accept": "application/json"},
                         params={"country": country, "pageSize": 1, "page": 1},
                         timeout=15)
        if r.status_code != 200:
            return {"status": r.status_code, "ok": False}

        body = r.json()
        count = body.get("count") if isinstance(body, dict) else None
        return {"status": r.status_code, "ok": True, "count": count}
    except Exception as e:
        return {"status": -1, "ok": False, "error": str(e)}


print("=" * 72)
print("  KEY VERIFICATION REPORT — TVS (BUG-FIXED)")
print("=" * 72)

summary = {}

for country, keys in KEYS.items():
    print(f"\n🌍 {country}")
    print("-" * 72)

    eo = verify_easy(keys["easy"])
    eo_status = "✅ OK" if eo["ok"] else "❌ FAIL"
    eo_extra = f"  (total: {eo['count']})" if eo.get("count") else ""
    print(f"  EasyOrders  : {eo_status}  (HTTP {eo['status']}){eo_extra}")
    if eo.get("error"): print(f"                {eo['error']}")

    tg = verify_taager(keys["taager"], COUNTRY_CODE[country])
    tg_status = "✅ OK" if tg["ok"] else "❌ FAIL"
    tg_extra = f"  (products: {tg['count']})" if tg.get("count") else ""
    print(f"  Taager      : {tg_status}  (HTTP {tg['status']}){tg_extra}")
    if tg.get("error"): print(f"                {tg['error']}")

    summary[country] = {"easy_ok": eo["ok"], "taager_ok": tg["ok"]}

print("\n" + "=" * 72)
print("  SUMMARY")
print("=" * 72)
for country, s in summary.items():
    eo_icon = "✅" if s["easy_ok"] else "❌"
    tg_icon = "✅" if s["taager_ok"] else "❌"
    full = "🟢 READY" if (s["easy_ok"] and s["taager_ok"]) else "🟡 PARTIAL" if (s["easy_ok"] or s["taager_ok"]) else "🔴 DOWN"
    print(f"  {country}  EasyOrders: {eo_icon}   Taager: {tg_icon}   →  {full}")

print("\n" + "=" * 72)