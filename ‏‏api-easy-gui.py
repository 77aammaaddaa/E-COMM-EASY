#!/usr/bin/env python3
"""
=====================================================================
TechnoSync GUI — واجهة رسومية احترافية
=====================================================================
- واجهة حديثة وسلسة
- شريط تقدم مرئي
- جدول تفاعلي للنتائج
- إحصائيات مباشرة
- حفظ وتصدير النتائج
=====================================================================
"""

import os
import sys
import io
import json
import time
import threading
from datetime import datetime
from pathlib import Path
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# إصلاح الترميز
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    except Exception:
        pass

# ============================================================
# إعدادات CustomTkinter
# ============================================================
try:
    import customtkinter as ctk
    from tkinter import ttk, messagebox, filedialog
except ImportError:
    print("❌ يرجى تثبيت CustomTkinter:")
    print("   pip install customtkinter")
    sys.exit(1)

# إعدادات المظهر
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

# ============================================================
# الإعدادات الأساسية
# ============================================================
EO_KEY = os.getenv("EASYORDERS_API_KEY", "ab6d0b8f-a003-4da2-a3c1-7ff3b061b8e1")
TG_KEY = os.getenv("TAAGER_API_KEY", "TK-Dh3Fn4ViG4StXV8P59lAkbeEfTjcC6ni9h6VGxrBDNfkAg-20260518161014-009416373A10D31649ABA00EB51585BC")
EO_BASE = "https://api.easy-orders.net/api/v1/external-apps"
TG_BASE = "https://public.api.taager.com/v0"
EO_H = {"Api-Key": EO_KEY, "Accept": "application/json"}
TG_H = {"x-api-key": TG_KEY, "accept": "application/json", "User-Agent": "TechnoSync-GUI/1.0"}

SESSION = requests.Session()
SESSION.mount("https://", HTTPAdapter(max_retries=Retry(total=3, backoff_factor=1.5)))

EO_FIELDS = ",".join([
    "id", "name", "sku", "taager_code",
    "quantity", "track_stock", "disable_orders_for_no_stock",
    "hidden", "price", "sale_price", "thumb",
])

TG_AVAILABLE_VALUES = {"available", "in_stock", "true", "1"}


# ============================================================
# دوال المنطق (من السكريبت الأصلي)
# ============================================================
def safe(v):
    return "" if v is None else str(v).strip()

def norm(sku):
    return safe(sku).lower()

def fetch_taager_catalog(country="EGY", page_size=50, max_pages=100, progress_callback=None):
    """يجلب كل SKUs من Taager مع تحديث شريط التقدم"""
    catalog = {}
    page = 1
    total_expected = 0
    
    while page <= max_pages:
        params = {"country": country, "pageSize": page_size, "page": page}
        try:
            r = SESSION.get(f"{TG_BASE}/products", headers=TG_H, params=params, timeout=20)
        except requests.RequestException as e:
            if progress_callback:
                progress_callback(f"❌ فشل الاتصال بصفحة {page}: {e}", "error")
            break
        
        if r.status_code != 200:
            if progress_callback:
                progress_callback(f"⚠️ صفحة {page}: HTTP {r.status_code}", "warning")
            break
        
        try:
            body = r.json()
        except ValueError:
            if progress_callback:
                progress_callback(f"⚠️ صفحة {page}: رد ليس JSON", "warning")
            break
        
        products = body.get("products", []) if isinstance(body, dict) else []
        
        if page == 1:
            total_expected = body.get("count", 0) if isinstance(body, dict) else 0
            if progress_callback:
                progress_callback(f"📊 إجمالي متوقع: {total_expected} منتج", "info")
        
        if not products:
            break
        
        for prod in products:
            if not isinstance(prod, dict):
                continue
            variants = prod.get("variants") or []
            if not isinstance(variants, list):
                continue
            
            for v in variants:
                if not isinstance(v, dict):
                    continue
                sku_raw = safe(v.get("sku"))
                if not sku_raw:
                    continue
                
                key = norm(sku_raw)
                avail_raw = safe(v.get("availability")).lower()
                is_avail = avail_raw in TG_AVAILABLE_VALUES
                
                existing = catalog.get(key)
                if existing is None or (is_avail and not existing["available"]):
                    catalog[key] = {
                        "raw_sku": sku_raw,
                        "available": is_avail,
                        "availability": avail_raw,
                    }
        
        if progress_callback:
            progress_callback(f"🛒 Taager صفحة {page}: {len(products)} منتج | SKUs: {len(catalog)}", "info")
        
        if total_expected and page * page_size >= total_expected:
            break
        
        page += 1
        time.sleep(0.4)
    
    return catalog, total_expected

def fetch_easyorders_all(limit=100, max_pages=100, progress_callback=None):
    """يجلب كل منتجات EasyOrders مع تحديث شريط التقدم"""
    all_products = []
    page = 1
    
    while page <= max_pages:
        params = {"limit": limit, "page": page, "fields": EO_FIELDS}
        try:
            r = SESSION.get(f"{EO_BASE}/products", headers=EO_H, params=params, timeout=20)
        except requests.RequestException as e:
            if progress_callback:
                progress_callback(f"❌ فشل الاتصال بصفحة {page}: {e}", "error")
            break
        
        if r.status_code != 200:
            if progress_callback:
                progress_callback(f"⚠️ صفحة {page}: HTTP {r.status_code}", "warning")
            break
        
        try:
            body = r.json()
        except ValueError:
            if progress_callback:
                progress_callback(f"⚠️ صفحة {page}: رد ليس JSON", "warning")
            break
        
        if isinstance(body, list):
            products = body
        elif isinstance(body, dict):
            products = body.get("data", [])
            if not isinstance(products, list):
                products = []
        else:
            products = []
        
        if not products:
            break
        
        all_products.extend(p for p in products if isinstance(p, dict))
        
        if progress_callback:
            progress_callback(f"📦 EasyOrders صفحة {page}: {len(products)} منتج | تراكمي: {len(all_products)}", "info")
        
        page += 1
        time.sleep(0.4)
    
    return all_products

def categorize(eo_products, tg_catalog, progress_callback=None):
    """يصنف كل منتج EasyOrders إلى فئة"""
    results = {
        "available_match": [],
        "out_of_stock": [],
        "not_in_taager": [],
        "no_sku": [],
        "already_zero_ok": [],
    }
    
    total = len(eo_products)
    for i, p in enumerate(eo_products):
        name = safe(p.get("name")) or "?"
        sku = safe(p.get("sku")) or safe(p.get("taager_code"))
        qty_raw = p.get("quantity", 0)
        
        try:
            qty = int(qty_raw) if qty_raw is not None else 0
        except (TypeError, ValueError):
            qty = 0
        
        record = {
            "id": p.get("id"),
            "name": name,
            "sku": sku,
            "quantity": qty,
            "track_stock": p.get("track_stock"),
            "disable_orders_for_no_stock": p.get("disable_orders_for_no_stock"),
            "hidden": p.get("hidden"),
        }
        
        if not sku:
            results["no_sku"].append(record)
            continue
        
        entry = tg_catalog.get(norm(sku))
        
        if entry is None:
            record["reason"] = "not_found_in_taager_catalog"
            results["not_in_taager"].append(record)
            continue
        
        record["taager_availability"] = entry["availability"]
        
        if entry["available"]:
            results["available_match"].append(record)
            continue
        
        if qty == 0:
            results["already_zero_ok"].append(record)
        else:
            results["out_of_stock"].append(record)
        
        # تحديث التقدم كل 100 منتج
        if i % 100 == 0 and progress_callback:
            progress_callback(f"🔍 مقارنة: {i}/{total} منتج", "info")
    
    return results


# ============================================================
# الواجهة الرسومية
# ============================================================
class TechnoSyncGUI(ctk.CTk):
    def __init__(self):
        super().__init__()
        
        # إعدادات النافذة
        self.title("🚀 TechnoSync — نظام المزامنة الذكي")
        self.geometry("1200x800")
        self.minsize(1000, 700)
        
        # متغيرات
        self.is_running = False
        self.results = None
        self.tg_catalog = None
        self.eo_products = None
        
        # بناء الواجهة
        self._build_ui()
    
    def _build_ui(self):
        """بناء الواجهة الرئيسية"""
        # الشريط العلوي
        self._build_header()
        
        # المنطقة الرئيسية
        self.main_frame = ctk.CTkFrame(self)
        self.main_frame.pack(fill="both", expand=True, padx=20, pady=10)
        
        # أزرار التحكم
        self._build_controls()
        
        # شريط التقدم
        self._build_progress()
        
        # الإحصائيات
        self._build_stats()
        
        # الجدول
        self._build_table()
        
        # شريط الحالة
        self._build_status_bar()
    
    def _build_header(self):
        """الشريط العلوي"""
        header = ctk.CTkFrame(self, height=60)
        header.pack(fill="x", padx=20, pady=10)
        header.pack_propagate(False)
        
        title = ctk.CTkLabel(
            header,
            text="🚀 TechnoSync — نظام المزامنة الذكي",
            font=ctk.CTkFont(size=24, weight="bold")
        )
        title.pack(side="left", padx=20, pady=10)
        
        subtitle = ctk.CTkLabel(
            header,
            text="مقارنة جافة (Dry-Run) — EasyOrders ↔ Taager",
            font=ctk.CTkFont(size=12)
        )
        subtitle.pack(side="left", padx=10, pady=10)
    
    def _build_controls(self):
        """أزرار التحكم"""
        controls = ctk.CTkFrame(self.main_frame)
        controls.pack(fill="x", pady=10)
        
        # زر البدء
        self.start_btn = ctk.CTkButton(
            controls,
            text="▶️ ابدأ المقارنة",
            command=self._start_comparison,
            width=150,
            height=40,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color="#28a745",
            hover_color="#218838"
        )
        self.start_btn.pack(side="left", padx=10, pady=10)
        
        # زر حفظ التقرير
        self.save_btn = ctk.CTkButton(
            controls,
            text="💾 حفظ التقرير",
            command=self._save_report,
            width=150,
            height=40,
            font=ctk.CTkFont(size=14),
            state="disabled"
        )
        self.save_btn.pack(side="left", padx=10, pady=10)
        
        # زر فتح المجلد
        self.open_btn = ctk.CTkButton(
            controls,
            text="📂 فتح مجلد التقارير",
            command=self._open_reports_folder,
            width=150,
            height=40,
            font=ctk.CTkFont(size=14)
        )
        self.open_btn.pack(side="left", padx=10, pady=10)
        
        # زر مسح الجدول
        self.clear_btn = ctk.CTkButton(
            controls,
            text="🗑️ مسح",
            command=self._clear_table,
            width=100,
            height=40,
            font=ctk.CTkFont(size=14),
            fg_color="#dc3545",
            hover_color="#c82333"
        )
        self.clear_btn.pack(side="right", padx=10, pady=10)
    
    def _build_progress(self):
        """شريط التقدم"""
        progress_frame = ctk.CTkFrame(self.main_frame)
        progress_frame.pack(fill="x", pady=10)
        
        self.progress_label = ctk.CTkLabel(
            progress_frame,
            text="جاهز للبدء...",
            font=ctk.CTkFont(size=12)
        )
        self.progress_label.pack(pady=5)
        
        self.progress_bar = ctk.CTkProgressBar(progress_frame)
        self.progress_bar.pack(fill="x", padx=20, pady=10)
        self.progress_bar.set(0)
    
    def _build_stats(self):
        """الإحصائيات"""
        stats_frame = ctk.CTkFrame(self.main_frame)
        stats_frame.pack(fill="x", pady=10)
        
        # عنوان
        stats_title = ctk.CTkLabel(
            stats_frame,
            text="📊 الإحصائيات",
            font=ctk.CTkFont(size=16, weight="bold")
        )
        stats_title.pack(pady=10)
        
        # شبكة الإحصائيات
        stats_grid = ctk.CTkFrame(stats_frame, fg_color="transparent")
        stats_grid.pack(fill="x", padx=20, pady=10)
        
        # الإحصائيات
        self.stats_labels = {}
        stats_config = [
            ("available_match", "✅ متوفر", "#28a745"),
            ("out_of_stock", "🔴 يحتاج تصفير", "#dc3545"),
            ("not_in_taager", "⚠️ غير موجود", "#ffc107"),
            ("already_zero_ok", "⚪ أصلاً صفر", "#6c757d"),
            ("no_sku", "❓ بلا SKU", "#17a2b8"),
        ]
        
        for i, (key, label, color) in enumerate(stats_config):
            frame = ctk.CTkFrame(stats_grid)
            frame.grid(row=0, column=i, padx=5, pady=5, sticky="nsew")
            stats_grid.grid_columnconfigure(i, weight=1)
            
            count_label = ctk.CTkLabel(
                frame,
                text="0",
                font=ctk.CTkFont(size=28, weight="bold"),
                text_color=color
            )
            count_label.pack(pady=10)
            
            text_label = ctk.CTkLabel(
                frame,
                text=label,
                font=ctk.CTkFont(size=11)
            )
            text_label.pack(pady=5)
            
            self.stats_labels[key] = count_label
    
    def _build_table(self):
        """الجدول"""
        table_frame = ctk.CTkFrame(self.main_frame)
        table_frame.pack(fill="both", expand=True, pady=10)
        
        # عنوان
        table_title = ctk.CTkLabel(
            table_frame,
            text="📋 النتائج التفصيلية",
            font=ctk.CTkFont(size=16, weight="bold")
        )
        table_title.pack(pady=10)
        
        # شريط البحث والتصفية
        filter_frame = ctk.CTkFrame(table_frame, fg_color="transparent")
        filter_frame.pack(fill="x", padx=20, pady=5)
        
        ctk.CTkLabel(filter_frame, text="🔍 بحث:").pack(side="left", padx=5)
        self.search_var = ctk.StringVar()
        self.search_var.trace("w", self._filter_table)
        search_entry = ctk.CTkEntry(filter_frame, textvariable=self.search_var, width=200)
        search_entry.pack(side="left", padx=5)
        
        ctk.CTkLabel(filter_frame, text="تصفية:").pack(side="left", padx=(20, 5))
        self.filter_var = ctk.StringVar(value="الكل")
        filter_menu = ctk.CTkOptionMenu(
            filter_frame,
            variable=self.filter_var,
            values=["الكل", "متوفر", "يحتاج تصفير", "غير موجود", "بلا SKU"],
            command=self._filter_table
        )
        filter_menu.pack(side="left", padx=5)
        
        # الجدول
        table_container = ctk.CTkFrame(table_frame)
        table_container.pack(fill="both", expand=True, padx=20, pady=10)
        
        # إنشاء Treeview
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("Treeview", font=("Arial", 11), rowheight=25)
        style.configure("Treeview.Heading", font=("Arial", 12, "bold"))
        
        columns = ("name", "sku", "quantity", "status")
        self.tree = ttk.Treeview(table_container, columns=columns, show="headings", selectmode="browse")
        
        self.tree.heading("name", text="اسم المنتج")
        self.tree.heading("sku", text="SKU")
        self.tree.heading("quantity", text="الكمية")
        self.tree.heading("status", text="الحالة")
        
        self.tree.column("name", width=400)
        self.tree.column("sku", width=200)
        self.tree.column("quantity", width=100)
        self.tree.column("status", width=200)
        
        # Scrollbars
        vsb = ttk.Scrollbar(table_container, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(table_container, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        
        table_container.grid_rowconfigure(0, weight=1)
        table_container.grid_columnconfigure(0, weight=1)
    
    def _build_status_bar(self):
        """شريط الحالة"""
        status_bar = ctk.CTkFrame(self, height=30)
        status_bar.pack(fill="x", side="bottom")
        status_bar.pack_propagate(False)
        
        self.status_label = ctk.CTkLabel(
            status_bar,
            text="جاهز",
            font=ctk.CTkFont(size=11)
        )
        self.status_label.pack(side="left", padx=20, pady=5)
        
        self.time_label = ctk.CTkLabel(
            status_bar,
            text="",
            font=ctk.CTkFont(size=11)
        )
        self.time_label.pack(side="right", padx=20, pady=5)
    
    def _update_progress(self, message, level="info"):
        """تحديث شريط التقدم"""
        self.progress_label.configure(text=message)
        
        # تحديث اللون حسب المستوى
        colors = {
            "info": "#17a2b8",
            "success": "#28a745",
            "warning": "#ffc107",
            "error": "#dc3545"
        }
        self.progress_label.configure(text_color=colors.get(level, "#17a2b8"))
    
    def _update_stats(self, results):
        """تحديث الإحصائيات"""
        for key, label in self.stats_labels.items():
            count = len(results.get(key, []))
            label.configure(text=str(count))
    
    def _populate_table(self, results):
        """ملء الجدول بالنتائج"""
        # مسح الجدول الحالي
        for item in self.tree.get_children():
            self.tree.delete(item)
        
        # إضافة النتائج
        all_items = []
        
        for category, items in results.items():
            for item in items:
                status_map = {
                    "available_match": "✅ متوفر",
                    "out_of_stock": "🔴 يحتاج تصفير",
                    "not_in_taager": "⚠️ غير موجود",
                    "already_zero_ok": "⚪ أصلاً صفر",
                    "no_sku": "❓ بلا SKU"
                }
                
                all_items.append({
                    "name": item.get("name", "?")[:60],
                    "sku": item.get("sku", "")[:25],
                    "quantity": item.get("quantity", 0),
                    "status": status_map.get(category, "?"),
                    "category": category
                })
        
        # حفظ كل العناصر
        self.all_table_items = all_items
        
        # عرض أول 1000 عنصر فقط للأداء
        for item in all_items[:1000]:
            self.tree.insert("", "end", values=(
                item["name"],
                item["sku"],
                item["quantity"],
                item["status"]
            ))
        
        if len(all_items) > 1000:
            self._update_progress(f"📋 عرض أول 1000 من {len(all_items)} منتج", "info")
    
    def _filter_table(self, *args):
        """تصفية الجدول"""
        search_text = self.search_var.get().lower()
        filter_category = self.filter_var.get()
        
        # مسح الجدول
        for item in self.tree.get_children():
            self.tree.delete(item)
        
        # تصفية العناصر
        category_map = {
            "متوفر": "available_match",
            "يحتاج تصفير": "out_of_stock",
            "غير موجود": "not_in_taager",
            "بلا SKU": "no_sku"
        }
        
        filtered = []
        for item in self.all_table_items:
            # تصفية البحث
            if search_text:
                if search_text not in item["name"].lower() and search_text not in item["sku"].lower():
                    continue
            
            # تصفية الفئة
            if filter_category != "الكل":
                target_cat = category_map.get(filter_category)
                if item["category"] != target_cat:
                    continue
            
            filtered.append(item)
        
        # عرض النتائج المصفاة
        for item in filtered[:1000]:
            self.tree.insert("", "end", values=(
                item["name"],
                item["sku"],
                item["quantity"],
                item["status"]
            ))
        
        self._update_progress(f"🔍 عرض {len(filtered)} منتج (مصنف)", "info")
    
    def _start_comparison(self):
        """بدء المقارنة في thread منفصل"""
        if self.is_running:
            return
        
        self.is_running = True
        self.start_btn.configure(state="disabled", text="⏳ جاري المعالجة...")
        self.save_btn.configure(state="disabled")
        
        # تشغيل في thread منفصل
        thread = threading.Thread(target=self._run_comparison, daemon=True)
        thread.start()
    
    def _run_comparison(self):
        """تشغيل المقارنة"""
        start_time = time.time()
        
        try:
            # 1. جلب Taager
            self._update_progress("🛒 جاري جلب منتجات Taager...", "info")
            self.progress_bar.set(0.1)
            
            self.tg_catalog, tg_total = fetch_taager_catalog(
                country="EGY",
                page_size=50,
                progress_callback=self._update_progress
            )
            
            if not self.tg_catalog:
                self._update_progress("❌ فشل جلب Taager", "error")
                return
            
            self.progress_bar.set(0.3)
            
            # 2. جلب EasyOrders
            self._update_progress("📦 جاري جلب منتجات EasyOrders...", "info")
            
            self.eo_products = fetch_easyorders_all(
                limit=100,
                progress_callback=self._update_progress
            )
            
            if not self.eo_products:
                self._update_progress("❌ فشل جلب EasyOrders", "error")
                return
            
            self.progress_bar.set(0.6)
            
            # 3. المقارنة
            self._update_progress("🔍 جاري المقارنة...", "info")
            
            self.results = categorize(
                self.eo_products,
                self.tg_catalog,
                progress_callback=self._update_progress
            )
            
            self.progress_bar.set(0.9)
            
            # 4. تحديث الواجهة
            self.after(0, self._update_ui_after_comparison, start_time)
            
        except Exception as e:
            self.after(0, self._update_progress, f"❌ خطأ: {e}", "error")
        
        finally:
            self.is_running = False
            self.after(0, self._reset_start_button)
    
    def _update_ui_after_comparison(self, start_time):
        """تحديث الواجهة بعد المقارنة"""
        elapsed = time.time() - start_time
        
        # تحديث الإحصائيات
        self._update_stats(self.results)
        
        # ملء الجدول
        self._populate_table(self.results)
        
        # تحديث شريط التقدم
        self.progress_bar.set(1.0)
        self._update_progress(f"✅ اكتملت المقارنة في {elapsed:.1f} ثانية", "success")
        
        # تفعيل زر الحفظ
        self.save_btn.configure(state="normal")
        
        # تحديث شريط الحالة
        total = sum(len(v) for v in self.results.values())
        self.status_label.configure(text=f"✅ اكتمل — {total} منتج")
        self.time_label.configure(text=f"⏱️ {elapsed:.1f}s")
    
    def _reset_start_button(self):
        """إعادة زر البدء"""
        self.start_btn.configure(state="normal", text="▶️ ابدأ المقارنة")
    
    def _save_report(self):
        """حفظ التقرير"""
        if not self.results:
            messagebox.showwarning("تحذير", "لا توجد نتائج لحفظها")
            return
        
        # إنشاء مجلد التقارير
        os.makedirs("reports", exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        
        # حفظ JSON
        json_path = f"reports/comparison_{ts}.json"
        report = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "summary": {
                "taager_unique_skus": len(self.tg_catalog) if self.tg_catalog else 0,
                "available_match": len(self.results["available_match"]),
                "out_of_stock": len(self.results["out_of_stock"]),
                "not_in_taager": len(self.results["not_in_taager"]),
                "already_zero_ok": len(self.results["already_zero_ok"]),
                "no_sku": len(self.results["no_sku"]),
            },
            "details": self.results,
        }
        
        with open(json_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
        
        # حفظ TXT
        txt_path = f"reports/comparison_{ts}.txt"
        with open(txt_path, "w", encoding="utf-8") as fh:
            fh.write(f"تقرير المقارنة — {report['generated_at']}\n")
            fh.write("=" * 60 + "\n")
            for k, v in report["summary"].items():
                fh.write(f"{k}: {v}\n")
        
        messagebox.showinfo("نجاح", f"✅ تم حفظ التقرير في:\n{json_path}")
        self._update_progress(f"💾 تم الحفظ: {json_path}", "success")
    
    def _open_reports_folder(self):
        """فتح مجلد التقارير"""
        reports_dir = Path("reports")
        reports_dir.mkdir(exist_ok=True)
        
        if sys.platform == "win32":
            os.startfile(reports_dir)
        elif sys.platform == "darwin":
            os.system(f"open {reports_dir}")
        else:
            os.system(f"xdg-open {reports_dir}")
    
    def _clear_table(self):
        """مسح الجدول"""
        for item in self.tree.get_children():
            self.tree.delete(item)
        
        self.all_table_items = []
        self._update_progress("🗑️ تم مسح الجدول", "info")


# ============================================================
# نقطة الدخول
# ============================================================
if __name__ == "__main__":
    app = TechnoSyncGUI()
    app.mainloop()