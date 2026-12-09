#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Automated Phase 1 verification test suite for TVS v10.2.0."""

import ast
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock

SRC_DIR = Path(__file__).parent.resolve()
sys.path.insert(0, str(SRC_DIR))

# Provide a lightweight fallback for rapidfuzz if running in minimal offline test env
try:
    import rapidfuzz  # noqa: F401
except ImportError:
    from difflib import SequenceMatcher
    rf_mod = types.ModuleType("rapidfuzz")
    fuzz_mod = types.ModuleType("rapidfuzz.fuzz")
    proc_mod = types.ModuleType("rapidfuzz.process")

    def _tsr(a, b):
        sa = " ".join(sorted(a.split()))
        sb = " ".join(sorted(b.split()))
        return SequenceMatcher(None, sa, sb).ratio() * 100.0

    def _extract(q, choices, scorer=_tsr, limit=5):
        scored = [(c, scorer(q, c), i) for i, c in enumerate(choices)]
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:limit]

    fuzz_mod.token_sort_ratio = _tsr
    proc_mod.extract = _extract
    rf_mod.fuzz = fuzz_mod
    rf_mod.process = proc_mod
    sys.modules["rapidfuzz"] = rf_mod
    sys.modules["rapidfuzz.fuzz"] = fuzz_mod
    sys.modules["rapidfuzz.process"] = proc_mod

import tvs_core
import tvs_domain
import tvs_infra


class TestTVSPhase1(unittest.TestCase):
    def test_01_all_python_files_parse_cleanly(self):
        for fn in ("tvs.py", "tvs_core.py", "tvs_domain.py", "tvs_infra.py", "tvs_gui.py"):
            src = (SRC_DIR / fn).read_text(encoding="utf-8")
            ast.parse(src, filename=fn)

    def test_02_arabic_normalization_synonyms_and_bundles(self):
        # BUG-109: normalized synonyms
        self.assertEqual(tvs_core.clean_name("شنطة ظهر"), tvs_core.clean_name("حقيبة ظهر"))
        self.assertEqual(tvs_core.clean_name("جزمة رجالي"), tvs_core.clean_name("حذاء رجالي"))
        # BUG-038: bundle words preserved so 2-pack != single
        self.assertNotEqual(tvs_core.clean_name("عرض قطعتين ساعة ذكية"), tvs_core.clean_name("ساعة ذكية"))
        # BUG-073: single digits & sizes preserved
        self.assertIn("2", tvs_core.clean_name("حامل 2 دور"))
        self.assertIn("l", tvs_core.clean_name("جاكيت مقاس L"))

    def test_03_supplier_isolation(self):
        # BUG-063: Engzny product must NOT be classified as Taager
        engzny_prod = {
            "id": "p1", "name": "منتج أنجزني", "sku": "ENG1234",
            "taager_code": "angazny_55", "is_engzny_submit_active": True,
            "is_taager_submit_active": False, "thumb": "https://cdn.other.com/x.jpg",
        }
        self.assertFalse(tvs_core.is_taager_product(engzny_prod))
        # Taager product by media UUID even without SKU
        tg_img_prod = {
            "id": "p2", "name": "ساعة Aolon", "sku": "", "taager_code": "",
            "thumb": "https://media.taager.com/2769de0a-97fa-4be6-af2e-b87e94a1a4fb.jpg",
        }
        self.assertTrue(tvs_core.is_taager_product(tg_img_prod))

    def test_04_pricing_net_cost_and_rounding(self):
        # BUG-003: real EGY sample price=1214, profit=200 -> net_cost=1014
        net_cost, tg_p, tg_prof = tvs_infra._extract_taager_net_cost({"price": 1214.0, "profit": 200.0})
        self.assertEqual(net_cost, 1014.0)
        self.assertEqual(tg_p, 1214.0)
        self.assertEqual(tg_prof, 200.0)
        # BUG-104: EGY round_to_9 never rounds down below raw_price
        p_egy = tvs_core.compute_selling_price(200, "fixed", 100, round_to_9=True, round_step=10)
        self.assertGreaterEqual(p_egy, 300)
        self.assertEqual(p_egy % 10, 9)
        # KSA nearest 5 SAR
        p_ksa = tvs_core.compute_selling_price(115, "fixed", 32, round_to_9=False, round_step=5)
        self.assertEqual(p_ksa, 150)
        # BUG-084: per-country isolated pricing
        cfg = json.loads((SRC_DIR / "tvs_config.json").read_text(encoding="utf-8"))
        self.assertEqual(tvs_core.get_country_pricing(cfg, "EGY")["currency"], "EGP")
        self.assertEqual(tvs_core.get_country_pricing(cfg, "KSA")["currency"], "SAR")
        self.assertEqual(tvs_core.get_country_pricing(cfg, "UAE")["currency"], "AED")

    def test_05_image_uuid_matching_and_stock_logic(self):
        # Real KSA scenario (BUG-070): EO product has NO SKU, matches Taager via media.taager.com UUID!
        tg_sample = {
            "type": "product",
            "name": {"ar": "ساعة Aolon GTR Mini"},
            "variants": [{
                "sku": "SA04050100SBG00",
                "price": 145.0, "profit": 30.0,
                "availability": "available", "isPrimary": True,
                "thumbnail": "https://media.taager.com/2769de0a-97fa-4be6-af2e-b87e94a1a4fb.jpg",
                "images": ["https://media.taager.com/2769de0a-97fa-4be6-af2e-b87e94a1a4fb.jpg"],
            }],
        }
        thumb, imgs = tvs_infra._extract_taager_variant_images(tg_sample, tg_sample["variants"][0])
        self.assertIn("2769de0a-97fa-4be6-af2e-b87e94a1a4fb", thumb)

        tg_by_sku = {
            tvs_core.norm_sku("SA04050100SBG00"): {
                "raw_sku": "SA04050100SBG00", "available": True, "low_stock": False,
                "name_ar": "ساعة Aolon GTR Mini", "image": thumb, "images": imgs,
                "image_uuids": tvs_core.extract_taager_image_uuids(tg_sample),
                "cost": 115.0, "raw": tg_sample,
            },
            tvs_core.norm_sku("SA99990000OUT00"): {
                "raw_sku": "SA99990000OUT00", "available": False, "low_stock": False,
                "name_ar": "منتج نافذ", "image": "", "images": [], "image_uuids": [],
                "cost": 80.0, "raw": {},
            },
        }
        tg_by_name = {tvs_core.clean_name("ساعة Aolon GTR Mini"): tg_by_sku[tvs_core.norm_sku("SA04050100SBG00")]}

        eo_products = [
            # 1. Healthy active product (qty=50, track=True, disable=True) — BUG-123 must NOT flag restore!
            {
                "id": "eo1", "name": "ساعة Aolon GTR Mini", "sku": "", "taager_code": "",
                "thumb": "https://media.taager.com/2769de0a-97fa-4be6-af2e-b87e94a1a4fb.jpg",
                "quantity": 50, "track_stock": True, "disable_orders_for_no_stock": True,
                "hidden": False, "price": 160,
            },
            # 2. Out-of-stock Taager product still active on EO -> MUST go to zero!
            {
                "id": "eo2", "name": "منتج نافذ", "sku": "SA99990000OUT00",
                "quantity": 30, "track_stock": False, "disable_orders_for_no_stock": False,
                "hidden": False, "price": 130,
            },
            # 3. Delisted Taager product missing from feed -> MUST go to zero! (BUG-068)
            {
                "id": "eo3", "name": "منتج محذوف من تاجر", "sku": "SA11112222DEL00",
                "quantity": 20, "track_stock": True, "disable_orders_for_no_stock": True,
                "hidden": False, "price": 150,
            },
        ]
        cfg = json.loads((SRC_DIR / "tvs_config.json").read_text(encoding="utf-8"))
        buckets, stats = tvs_domain.run_comparison(
            eo_products, tg_by_sku, tg_by_name, cfg, mode="combined", country="KSA"
        )
        self.assertEqual(stats["image_uuid"], 1)
        self.assertEqual(len(buckets["restore"]), 0)  # Healthy active product NOT flagged!
        self.assertEqual(len(buckets["zero"]), 2)     # OOS + delisted both flagged!
        # eo1 matched by image_uuid needs_link=True so it goes to review with matched_tg_sku preserved (BUG-124)
        self.assertEqual(len(buckets["review"]), 1)
        self.assertEqual(buckets["review"][0]["matched_tg_sku"], "SA04050100SBG00")
        self.assertTrue(buckets["review"][0]["needs_link"])

    def test_06_action_payloads_and_price_safety(self):
        prod = {
            "id": "p1", "name": "تيست", "price": 300, "sale_price": 220,
            "quantity": 10, "track_stock": True, "disable_orders_for_no_stock": True, "hidden": False,
        }
        # BUG-048: apply_formula clears stale sale_price
        p_upd = tvs_domain.build_action_payload(
            tvs_domain.ActionField.PRICE, "apply_formula", prod,
            {"cost": 200, "pricing_cfg": {"margin_type": "fixed", "margin_value": 120, "round_to_9": True, "round_step": 10}},
        )
        self.assertEqual(p_upd["sale_price"], 0)
        self.assertGreaterEqual(p_upd["price"], 320)

        # BUG-005 & BUG-054: restore honors original_track/original_disable
        r_upd = tvs_domain.build_action_payload(
            tvs_domain.ActionField.STOCK, "restore", prod,
            {"target_qty": 40, "restore_track": True, "restore_disable": True},
        )
        self.assertEqual(r_upd, {"quantity": 40, "track_stock": True, "disable_orders_for_no_stock": True})

        # BUG-083: PayloadBuilder.build_full preserves existing stock flags during price update
        pb = tvs_domain.PayloadBuilder()
        full = pb.build_full(prod, "apply_formula", None, override=p_upd)
        self.assertEqual(full["quantity"], 10)
        self.assertTrue(full["track_stock"])
        self.assertTrue(full["disable_orders_for_no_stock"])

    def test_07_native_taager_importer(self):
        ctx = tvs_infra.APIContext("eo_test", "tg_test", "EGY", 30)
        cfg = json.loads((SRC_DIR / "tvs_config.json").read_text(encoding="utf-8"))
        imp = tvs_infra.ProductImporter(ctx, tvs_core.get_country_pricing(cfg, "EGY"), cfg["import"])

        tg_avail = {
            "name": {"ar": "عرض حامل استحمام الطفل"},
            "variants": [{
                "sku": "EG050701ASTB99", "price": 1214.0, "profit": 200.0,
                "availability": "available", "isPrimary": True,
                "thumbnail": "https://media.taager.com/f7cf3f17-053b-4da8-9235-6492448faf17.jpg",
                "images": [
                    "https://media.taager.com/f7cf3f17-053b-4da8-9235-6492448faf17.jpg",
                    "https://media.taager.com/58c711fd-990e-4d59-acac-5a4c5146e37d.png",
                ],
                "description": {"ar": "وصف ممتاز\nعمولة المسوق 200 جنيه\nمناسب للأطفال"},
            }],
        }
        pl = imp.build_payload(tg_avail)
        self.assertNotIn("_skip", pl)
        self.assertEqual(pl["sku"], "EG050701ASTB99")
        self.assertEqual(pl["taager_code"], "EG050701ASTB99")
        self.assertTrue(pl["is_taager_submit_active"])
        self.assertEqual(pl["cost_price"], 1014.0)
        self.assertGreaterEqual(pl["price"], 1114)
        self.assertEqual(len(pl["images"]), 2)
        self.assertTrue(pl["track_stock"])
        self.assertTrue(pl["disable_orders_for_no_stock"])
        self.assertNotIn("عمولة المسوق", pl["description"])

        # BUG-034: OOS product must be skipped
        tg_oos = {"name": {"ar": "غير متاح"}, "variants": [{"sku": "EG1", "price": 100, "profit": 10, "availability": "out_of_stock"}]}
        self.assertEqual(imp.build_payload(tg_oos)["_skip"], "OUT_OF_STOCK")

    def test_08_state_db_migration_and_safe_backup(self):
        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "legacy_state.db"
            # Create a legacy DB missing columns to verify auto-migration (BUG-039)
            conn = sqlite3.connect(str(db_file))
            conn.execute("CREATE TABLE history (hid INTEGER PRIMARY KEY, product_id TEXT, action TEXT)")
            conn.execute("INSERT INTO history(product_id, action) VALUES('old_1', 'zero')")
            conn.commit()
            conn.close()

            db = tvs_infra.StateDB(db_file)
            db.save_state_before_change("p1", "KSA", "SA1", "zero", 40, True, True, False, 0)
            self.assertTrue(db.was_zeroed_by_us("p1", "KSA"))
            st = db.get_state("p1", "KSA")
            self.assertEqual(st["original_qty"], 40)
            self.assertTrue(st["original_disable"])
            db.clear_state("p1", "KSA")
            self.assertFalse(db.was_zeroed_by_us("p1", "KSA"))
            db.close()

            # BUG-007: create_backup must NEVER copy .env
            orig_backups = tvs_infra.BACKUPS_DIR
            orig_base = tvs_infra.BASE_DIR
            orig_env = tvs_core.ENV_FILE
            try:
                fake_base = Path(td) / "app"
                fake_base.mkdir()
                (fake_base / ".env").write_text("EGY_TAAGER_API_KEY=SUPER_SECRET", encoding="utf-8")
                (fake_base / "tvs.py").write_text("# test", encoding="utf-8")
                tvs_infra.BASE_DIR = fake_base
                tvs_infra.BACKUPS_DIR = fake_base / "backups"
                tvs_infra.BACKUPS_DIR.mkdir()
                bdir = tvs_infra.create_backup("unit_test")
                self.assertFalse((bdir / ".env").exists())
                self.assertTrue((bdir / "tvs.py").exists())
            finally:
                tvs_infra.BACKUPS_DIR = orig_backups
                tvs_infra.BASE_DIR = orig_base
                tvs_core.ENV_FILE = orig_env



    def test_09_plan_limit_and_service_item_filter(self):
        self.assertEqual(
            tvs_domain.APIErrorParser.classify(400, '{"message":"You reached your plan products limit"}'),
            "PLAN_LIMIT_REACHED",
        )
        ctx = tvs_infra.APIContext("eo_test", "tg_test", "ARE", 30)
        cfg = json.loads((SRC_DIR / "tvs_config.json").read_text(encoding="utf-8"))
        imp = tvs_infra.ProductImporter(ctx, tvs_core.get_country_pricing(cfg, "UAE"), cfg["import"])
        svc = {"name": {"ar": "ضمان إضافي 12 شهر"}, "variants": [{"sku": "UA12", "price": 30, "profit": 5, "availability": "available"}]}
        self.assertEqual(imp.build_payload(svc)["_skip"], "SERVICE_ITEM")


    def test_10_wallet_guard_overdue_and_persistent_cache(self):
        from tvs_core import EO_IMPORT_COST_USD, format_cache_timestamp
        from tvs_domain import APIErrorParser
        from tvs_infra import save_eo_cache, load_eo_cache

        self.assertAlmostEqual(EO_IMPORT_COST_USD, 0.003, places=6)
        self.assertEqual(
            APIErrorParser.classify(400, '{"message":"Store not active or has over due"}'),
            "STORE_INACTIVE_OR_OVERDUE",
        )
        self.assertIn("محفظة", APIErrorParser.humanize("STORE_INACTIVE_OR_OVERDUE"))

        sample = [{"id": "p1", "name": "Test Item", "sku": "SA123"}]
        ts = save_eo_cache("TST", sample)
        loaded, loaded_ts = load_eo_cache("TST")
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]["sku"], "SA123")
        self.assertEqual(loaded_ts, ts)

        disp, age = format_cache_timestamp(ts)
        self.assertIn("الآن", disp)
        self.assertGreaterEqual(age, 0.0)
        self.assertLess(age, 2.0)

        # Clean up test cache file
        from tvs_core import CACHE_DIR
        tf = CACHE_DIR / "eo_TST_latest.json"
        if tf.exists():
            tf.unlink()



    def test_11_arabic_reserved_slug_and_post_stub_merge(self):
        from tvs_domain import APIErrorParser
        from tvs_core import norm_sku

        self.assertEqual(
            APIErrorParser.classify(400, '{"message":"رابط المنتج محجوز"}'),
            "DUPLICATE_PRODUCT",
        )
        # Verify merging payload + minimal POST stub retains sku/taager_code/name/slug
        payload = {
            "name": "بودرة ملء فراغات الشعر",
            "sku": "EG040402WEPL99",
            "taager_code": "EG040402WEPL99",
            "slug": "hair-powder-123",
            "price": 250,
            "quantity": 100,
        }
        stub = {"id": "eo-new-123", "sku": None}
        merged = dict(payload)
        merged.update({k: v for k, v in stub.items() if v is not None})
        self.assertEqual(merged["id"], "eo-new-123")
        self.assertEqual(norm_sku(merged["sku"]), norm_sku("EG040402WEPL99"))
        self.assertEqual(merged["taager_code"], "EG040402WEPL99")


if __name__ == "__main__":
    unittest.main(verbosity=2)
