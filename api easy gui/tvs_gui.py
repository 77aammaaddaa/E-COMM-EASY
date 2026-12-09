#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=====================================================================
tvs_gui.py — طبقة العرض والواجهة الرسومية (CustomTkinter GUI)
TVS v10.2.0 (Phase 1 Production Hardening)
Modules: [22] GUI (COLORS, DiagnosticWindow, TVSApp)
=====================================================================
"""

import os, json, time, threading, logging
from datetime import datetime, timezone
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

from tvs_core import (
    APP_VERSION, EO_IMPORT_COST_USD, format_cache_timestamp,
    ensure_packages, REPORTS_DIR, BACKUPS_DIR, LOGS_DIR, ENV_FILE,
    CountryRegistry, load_config, save_config,
    get_country_pricing, set_country_pricing,
    write_to_log_file, shutdown_logging, norm_sku, clean_name,
    extract_taager_image_uuids, margin_safety_check, logger,
)

ensure_packages([("customtkinter", "customtkinter")])

import customtkinter as ctk
from tkinter import ttk, messagebox

from tvs_domain import (
    APIErrorParser, COMPARISON_MODES, run_comparison,
    PayloadBuilder, ActionField,
    STOCK_ACTIONS, PRICE_ACTIONS, VISIBILITY_ACTIONS, LINK_ACTIONS,
)
from tvs_infra import (
    APIContext, DB, create_backup,
    save_eo_cache, load_eo_cache, load_taager_cache,
    pull_easyorders, pull_taager,
    SmartPatcher, ProductImporter, DiagnosticCollector,
)

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

COLORS = {
    "bg": "#0f0f13", "card": "#1a1a23", "card_hover": "#22222f",
    "primary": "#6c5ce7", "primary_hover": "#5f4bd1",
    "success": "#00b894", "warning": "#fdcb6e", "danger": "#d63031",
    "info": "#0984e3", "text": "#dfe6e9", "text_muted": "#636e72",
    "border": "#2d3436", "accent": "#a29bfe",
}


class DiagnosticWindow(ctk.CTkToplevel):
    def __init__(self, parent, summary):
        super().__init__(parent)
        self.title(f"🔬 تقرير التشخيص — v{APP_VERSION}")
        self.geometry("950x720")
        self.configure(fg_color=COLORS["bg"])
        self.summary = summary

        head = ctk.CTkFrame(self, fg_color=COLORS["card"], height=70, corner_radius=12)
        head.pack(fill="x", padx=12, pady=(12, 6)); head.pack_propagate(False)
        ctk.CTkLabel(head, text="🔬 تقرير التشخيص",
                     font=ctk.CTkFont(size=22, weight="bold"),
                     text_color=COLORS["text"]).pack(side="left", padx=24, pady=18)
        ctk.CTkLabel(head,
                     text=f"{summary.get('action_key', '?')} | {summary.get('duration', 0)}s",
                     font=ctk.CTkFont(size=13),
                     text_color=COLORS["text_muted"]).pack(side="right", padx=24)

        kpi = ctk.CTkFrame(self, fg_color="transparent")
        kpi.pack(fill="x", padx=12, pady=6)
        for lbl, val, col in [("الإجمالي", summary.get("total", 0), COLORS["text"]),
                              ("نجح", summary.get("success", 0), COLORS["success"]),
                              ("فشل", summary.get("failed", 0), COLORS["danger"]),
                              ("تخطي", summary.get("skipped", 0), COLORS["warning"])]:
            c = ctk.CTkFrame(kpi, fg_color=COLORS["card"], corner_radius=12)
            c.pack(side="left", padx=6, expand=True, fill="x")
            ctk.CTkLabel(c, text=str(val),
                         font=ctk.CTkFont(size=28, weight="bold"),
                         text_color=col).pack(pady=(14, 2))
            ctk.CTkLabel(c, text=lbl, font=ctk.CTkFont(size=12),
                         text_color=COLORS["text_muted"]).pack(pady=(0, 14))

        if summary.get("circuit_broken"):
            cb = ctk.CTkFrame(self, fg_color="#3d1a1a", corner_radius=10)
            cb.pack(fill="x", padx=12, pady=6)
            ctk.CTkLabel(cb, text="🛑 قاطع الدائرة / إيقاف الصلاحيات مفعل — راجع الأخطاء",
                         font=ctk.CTkFont(size=13, weight="bold"),
                         text_color=COLORS["danger"]).pack(padx=16, pady=12)

        learned = summary.get("learned_fields", [])
        lf = ctk.CTkFrame(self, fg_color="#0d2818" if learned else COLORS["card"], corner_radius=10)
        lf.pack(fill="x", padx=12, pady=6)
        ctk.CTkLabel(lf, text="🧠 الحقول المتعلمة:",
                     font=ctk.CTkFont(size=13, weight="bold"),
                     text_color=COLORS["success"]).pack(anchor="w", padx=16, pady=(10, 2))
        ctk.CTkLabel(lf, text=", ".join(learned) if learned else "لا يوجد",
                     font=ctk.CTkFont(size=12),
                     text_color=COLORS["text"]).pack(anchor="w", padx=16, pady=(0, 10))

        scroll = ctk.CTkScrollableFrame(self, fg_color=COLORS["card"], corner_radius=12)
        scroll.pack(fill="both", expand=True, padx=12, pady=6)
        ctk.CTkLabel(scroll, text="📊 تفاصيل الأخطاء",
                     font=ctk.CTkFont(size=14, weight="bold"),
                     text_color=COLORS["text"]).pack(anchor="w", padx=12, pady=(8, 6))
        errors = summary.get("errors", {})
        samples = summary.get("error_samples", {})
        if not errors:
            ctk.CTkLabel(scroll, text="✅ لا توجد أخطاء",
                         font=ctk.CTkFont(size=14),
                         text_color=COLORS["success"]).pack(pady=30)
        else:
            for cat, cnt in sorted(errors.items(), key=lambda x: -x[1]):
                row = ctk.CTkFrame(scroll, fg_color="#2b1a1a", corner_radius=8)
                row.pack(fill="x", padx=8, pady=4)
                ctk.CTkLabel(row, text=f"× {cnt} — {APIErrorParser.humanize(cat)}",
                             font=ctk.CTkFont(size=12, weight="bold"),
                             text_color=COLORS["danger"]).pack(anchor="w", padx=12, pady=(8, 2))
                for nm, body in samples.get(cat, [])[:3]:
                    sr = ctk.CTkFrame(row, fg_color="#1f1212", corner_radius=6)
                    sr.pack(fill="x", padx=20, pady=2)
                    ctk.CTkLabel(sr, text=f"• {nm}",
                                 font=ctk.CTkFont(size=10),
                                 text_color=COLORS["text_muted"]).pack(anchor="w", padx=8, pady=2)
                    if body:
                        ctk.CTkLabel(sr, text=f"   {body[:140]}",
                                     font=ctk.CTkFont(size=9),
                                     text_color="#666").pack(anchor="w", padx=8, pady=(0, 4))

        btns = ctk.CTkFrame(self, fg_color="transparent")
        btns.pack(fill="x", padx=12, pady=(6, 12))
        ctk.CTkButton(btns, text="💾 حفظ JSON", width=140, fg_color=COLORS["primary"],
                      hover_color=COLORS["primary_hover"],
                      command=self._save).pack(side="right", padx=6)
        ctk.CTkButton(btns, text="إغلاق", width=100, fg_color=COLORS["border"],
                      hover_color="#444", command=self.destroy).pack(side="right", padx=6)

    def _save(self):
        try:
            ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            p = REPORTS_DIR / f"diagnostic_{ts}.json"
            p.write_text(json.dumps(self.summary, ensure_ascii=False, indent=2), encoding="utf-8")
            messagebox.showinfo("تم الحفظ", f"تم الحفظ:\n{p}", parent=self)
        except Exception as e:
            messagebox.showerror("خطأ", str(e), parent=self)


class TVSApp(ctk.CTk):
    def __init__(self, registry: CountryRegistry):
        super().__init__()
        self.title(f"TVS v{APP_VERSION} — مزامنة تاجر وإيزي أوردرز متعدد الدول")
        self.geometry("1600x1000")
        self.minsize(1300, 850)
        self.configure(fg_color=COLORS["bg"])

        self.registry = registry
        self.cfg = load_config()
        self.ctx: APIContext | None = None
        self.builder = PayloadBuilder(learned_fields=self.cfg.get("learned_fields", []))

        self.eo_products = []
        self.tg_by_sku = {}
        self.tg_by_name = {}
        self.eo_cache_ts = ""
        self.tg_cache_ts = ""
        self.results = None
        self.match_stats = Counter()
        self.all_items = []
        self._tree_id_to_rec = {}
        self._country_epoch = 0  # Prevents Cross-Country Race Conditions (BUG-055)
        self.action_running = False
        self.stop_requested = False
        self.last_summary = None
        self.failed_items = []

        self._build_ui()
        if registry.active:
            self._activate_country(registry.active, initial=True)

        self.log(f"TVS v{APP_VERSION} بدأ | {datetime.now(timezone.utc).strftime('%H:%M:%S')} UTC")
        self.log(self.registry_summary())

    def registry_summary(self):
        if not self.registry.available:
            return "⚠️ لا توجد دول نشطة في .env"
        lines = ["🌍 الدول المتاحة:"]
        for s in self.registry.available:
            c = self.registry.countries[s]
            mark = "●" if s == self.registry.active else "○"
            lines.append(f"  {mark} {c['label']}  (iso={c['iso']}) "
                         f"RPM={self.registry.globals()['rate_limit_per_minute']}")
        return "\n".join(lines)

    def log(self, msg, kind="info"):
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
        tag = {"info": "INFO", "success": "OK  ", "warning": "WARN", "error": "ERR "}.get(kind, "INFO")
        line = f"[{ts}] [{tag}] {msg}"
        write_to_log_file(tag.strip(), msg)
        try:
            self.after(0, self._append_log_line, line, kind)
        except Exception:
            pass

    def _append_log_line(self, line, kind):
        if not hasattr(self, "log_box"):
            return
        colors = {"info": COLORS["text_muted"], "success": COLORS["success"],
                  "warning": COLORS["warning"], "error": COLORS["danger"]}
        try:
            self.log_box.configure(state="normal")
            self.log_box.insert("end", line + "\n", kind)
            for k, c in colors.items():
                self.log_box.tag_config(k, foreground=c)
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
            if hasattr(self, "status_lbl"):
                self.status_lbl.configure(text=line[:120])
        except Exception as e:
            write_to_log_file("DEBUG", f"UI log append failed: {e}")

    def _copy_log(self):
        try:
            self.clipboard_clear()
            self.clipboard_append(self.log_box.get("1.0", "end"))
            messagebox.showinfo("تم النسخ", "تم نسخ السجل")
        except Exception as e:
            write_to_log_file("WARNING", f"Copy log failed: {e}")

    def _clear_log(self):
        try:
            self.log_box.configure(state="normal")
            self.log_box.delete("1.0", "end")
            self.log_box.configure(state="disabled")
        except Exception as e:
            write_to_log_file("WARNING", f"Clear log failed: {e}")

    def _build_ui(self):
        header = ctk.CTkFrame(self, height=80, fg_color=COLORS["card"], corner_radius=0)
        header.pack(fill="x", padx=0, pady=0); header.pack_propagate(False)
        ctk.CTkLabel(header, text=f"🚀 TVS v{APP_VERSION}",
                     font=ctk.CTkFont(size=24, weight="bold"),
                     text_color=COLORS["primary"]).pack(side="left", padx=24, pady=18)
        ctk.CTkLabel(header, text="مزامنة مخزون + مطابقة بصمة صور + استيراد تاجر + تسعير آمن",
                     font=ctk.CTkFont(size=12),
                     text_color=COLORS["text_muted"]).pack(side="left", padx=8, pady=22)

        cf = ctk.CTkFrame(header, fg_color="transparent")
        cf.pack(side="left", padx=30, pady=15)
        ctk.CTkLabel(cf, text="🌍 الدولة:",
                     font=ctk.CTkFont(size=12, weight="bold"),
                     text_color=COLORS["text"]).pack(side="left", padx=6)
        self.country_labels = {self.registry.countries[s]["label"]: s
                               for s in self.registry.available}
        current = self.registry.active
        cur_label = next((l for l, s in self.country_labels.items() if s == current), "")
        self.country_var = ctk.StringVar(value=cur_label)
        self.country_menu = ctk.CTkOptionMenu(
            cf, variable=self.country_var,
            values=list(self.country_labels.keys()) or ["(none)"],
            command=self._on_country_change, width=220,
            fg_color=COLORS["primary"], button_color=COLORS["primary_hover"],
        )
        self.country_menu.pack(side="left", padx=6)

        ctk.CTkButton(header, text="🔄 .env", width=75, height=30,
                      fg_color=COLORS["border"], hover_color="#444",
                      command=self._reload_env).pack(side="right", padx=(6, 18), pady=18)
        self.key_status = ctk.CTkLabel(header, text="", font=ctk.CTkFont(size=12))
        self.key_status.pack(side="right", padx=8, pady=18)

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=12, pady=8)
        body.grid_columnconfigure(0, weight=4); body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        self.main = ctk.CTkScrollableFrame(body, fg_color="transparent")
        self.main.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        self._build_log_console(body)
        self._build_data_section()
        self._build_comparison_section()
        self._build_results_section()
        self._build_action_fields_section()
        self._build_backup_section()
        self._build_status_bar()
        self._refresh_key_status()

    def _refresh_key_status(self):
        if not hasattr(self, "key_status"):
            return
        c = self.registry.get_active()
        if not c:
            self.key_status.configure(text="✗ لا توجد دولة نشطة", text_color=COLORS["danger"])
            return
        ok_eo = bool(c["eo_key"]); ok_tg = bool(c["tg_key"])
        pcfg = get_country_pricing(self.cfg, c["slot"])
        txt = f"EO: {'✓' if ok_eo else '✗'}  TG: {'✓' if ok_tg else '✗'}  ISO={c['iso']}  [{pcfg.get('currency', '')}]"
        col = COLORS["success"] if (ok_eo and ok_tg) else COLORS["danger"]
        self.key_status.configure(text=txt, text_color=col)

    def _build_log_console(self, parent):
        frame = ctk.CTkFrame(parent, fg_color=COLORS["card"], corner_radius=12)
        frame.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        frame.grid_rowconfigure(1, weight=1); frame.grid_columnconfigure(0, weight=1)
        tr = ctk.CTkFrame(frame, fg_color="transparent")
        tr.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
        ctk.CTkLabel(tr, text="📟 السجل المباشر",
                     font=ctk.CTkFont(size=14, weight="bold"),
                     text_color=COLORS["text"]).pack(side="left")
        ctk.CTkButton(tr, text="📋", width=32, height=26, fg_color=COLORS["border"],
                      command=self._copy_log).pack(side="right", padx=3)
        ctk.CTkButton(tr, text="🗑", width=32, height=26, fg_color=COLORS["danger"],
                      command=self._clear_log).pack(side="right", padx=3)

        import tkinter as tk
        c = ctk.CTkFrame(frame, fg_color="#0a0a0f", corner_radius=8)
        c.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 12))
        c.grid_rowconfigure(0, weight=1); c.grid_columnconfigure(0, weight=1)
        self.log_box = tk.Text(c, wrap="word", bg="#0a0a0f", fg=COLORS["text_muted"],
                               font=("Consolas", 9), state="disabled", relief="flat", bd=0)
        self.log_box.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        vsb = ttk.Scrollbar(c, orient="vertical", command=self.log_box.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        self.log_box.configure(yscrollcommand=vsb.set)

    def _card(self, parent, title):
        f = ctk.CTkFrame(parent, fg_color=COLORS["card"], corner_radius=14,
                         border_width=1, border_color=COLORS["border"])
        f.pack(fill="x", pady=8, padx=2)
        head = ctk.CTkFrame(f, fg_color="transparent")
        head.pack(fill="x", padx=18, pady=(14, 6))
        ctk.CTkLabel(head, text=title, font=ctk.CTkFont(size=16, weight="bold"),
                     text_color=COLORS["text"]).pack(anchor="w")
        return f

    def _build_data_section(self):
        f = self._card(self.main, "📥 الخطوة 1 — سحب البيانات للدولة النشطة")
        r = ctk.CTkFrame(f, fg_color="transparent"); r.pack(fill="x", padx=18, pady=12)
        self.pull_easy_btn = ctk.CTkButton(r, text="📦 سحب EasyOrders", width=200, height=44,
                                           fg_color=COLORS["success"], hover_color="#009e7f",
                                           font=ctk.CTkFont(size=13, weight="bold"),
                                           command=self._do_pull_easy)
        self.pull_easy_btn.pack(side="left", padx=6)
        eo_col = ctk.CTkFrame(r, fg_color="transparent"); eo_col.pack(side="left", padx=8)
        self.easy_count_lbl = ctk.CTkLabel(eo_col, text="0 منتج",
                                           font=ctk.CTkFont(size=12, weight="bold"),
                                           text_color=COLORS["text"])
        self.easy_count_lbl.pack(anchor="w")
        self.easy_ts_lbl = ctk.CTkLabel(eo_col, text="🕒 لم يُسحب بعد",
                                        font=ctk.CTkFont(size=10),
                                        text_color=COLORS["text_muted"])
        self.easy_ts_lbl.pack(anchor="w")

        self.pull_tg_btn = ctk.CTkButton(r, text="🛒 سحب Taager", width=200, height=44,
                                         fg_color=COLORS["info"], hover_color="#0766b5",
                                         font=ctk.CTkFont(size=13, weight="bold"),
                                         command=self._do_pull_taager)
        self.pull_tg_btn.pack(side="left", padx=(24, 6))
        tg_col = ctk.CTkFrame(r, fg_color="transparent"); tg_col.pack(side="left", padx=8)
        self.tg_count_lbl = ctk.CTkLabel(tg_col, text="0 SKU",
                                         font=ctk.CTkFont(size=12, weight="bold"),
                                         text_color=COLORS["text"])
        self.tg_count_lbl.pack(anchor="w")
        self.tg_ts_lbl = ctk.CTkLabel(tg_col, text="🕒 لم يُسحب بعد",
                                      font=ctk.CTkFont(size=10),
                                      text_color=COLORS["text_muted"])
        self.tg_ts_lbl.pack(anchor="w")

        self.progress_bar = ctk.CTkProgressBar(f, height=8, progress_color=COLORS["primary"])
        self.progress_bar.pack(fill="x", padx=18, pady=(4, 14))
        self.progress_bar.set(0)

    def _build_comparison_section(self):
        f = self._card(self.main, "⚙️ الخطوة 2 — إعدادات المقارنة والتسعير لكل دولة")
        mr = ctk.CTkFrame(f, fg_color="transparent"); mr.pack(fill="x", padx=18, pady=8)
        ctk.CTkLabel(mr, text="🎯 النمط:", font=ctk.CTkFont(size=12, weight="bold"),
                     text_color=COLORS["text"]).pack(side="left")
        self.mode_var = ctk.StringVar(value=COMPARISON_MODES.get(
            self.cfg.get("comparison_mode", "combined"), COMPARISON_MODES["combined"]))
        ctk.CTkOptionMenu(mr, variable=self.mode_var,
                          values=list(COMPARISON_MODES.values()), width=280,
                          fg_color=COLORS["card"], button_color=COLORS["primary"]
                          ).pack(side="left", padx=12)

        togg = ctk.CTkFrame(f, fg_color="transparent"); togg.pack(fill="x", padx=18, pady=6)
        self.use_sku_exact_var = ctk.BooleanVar(value=self.cfg.get("use_sku_exact", True))
        self.use_sku_sig_var = ctk.BooleanVar(value=self.cfg.get("use_sku_signature", True))
        self.use_img_uuid_var = ctk.BooleanVar(value=self.cfg.get("use_image_uuid", True))
        self.use_name_exact_var = ctk.BooleanVar(value=self.cfg.get("use_name_exact", True))
        self.use_name_fuzzy_var = ctk.BooleanVar(value=self.cfg.get("use_name_fuzzy", True))
        for txt, var in [("SKU تام", self.use_sku_exact_var),
                         ("SKU توقيع", self.use_sku_sig_var),
                         ("🖼️ بصمة صور تاجر", self.use_img_uuid_var),
                         ("الاسم", self.use_name_exact_var),
                         ("الاسم تقريبي", self.use_name_fuzzy_var)]:
            ctk.CTkCheckBox(togg, text=txt, variable=var,
                            font=ctk.CTkFont(size=11)).pack(side="left", padx=8)

        pol = ctk.CTkFrame(f, fg_color="transparent"); pol.pack(fill="x", padx=18, pady=4)
        self.only_tvs_var = ctk.BooleanVar(
            value=self.cfg.get("restore_policy", {}).get("only_if_tvs_zeroed", True))
        ctk.CTkCheckBox(pol, text="🛡️ استعادة فقط للمنتجات التي صفّرناها نحن",
                        variable=self.only_tvs_var, font=ctk.CTkFont(size=11),
                        fg_color=COLORS["warning"]).pack(side="left", padx=5)
        self.zero_delisted_var = ctk.BooleanVar(
            value=self.cfg.get("zero_delisted_taager", True))
        ctk.CTkCheckBox(pol, text="🔴 تصفير منتجات تاجر المسحوبة من الكتالوج",
                        variable=self.zero_delisted_var, font=ctk.CTkFont(size=11),
                        fg_color=COLORS["danger"]).pack(side="left", padx=14)

        thr = ctk.CTkFrame(f, fg_color="transparent"); thr.pack(fill="x", padx=18, pady=6)
        ctk.CTkLabel(thr, text="تقارب:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.fuzzy_entry = ctk.CTkEntry(thr, width=60)
        self.fuzzy_entry.insert(0, str(self.cfg.get("name_fuzzy_min", 0.85)))
        self.fuzzy_entry.pack(side="left", padx=6)
        ctk.CTkLabel(thr, text="ثقة:", font=ctk.CTkFont(size=11)).pack(side="left", padx=8)
        self.conf_entry = ctk.CTkEntry(thr, width=60)
        self.conf_entry.insert(0, str(self.cfg.get("min_confidence", 0.85)))
        self.conf_entry.pack(side="left", padx=6)
        ctk.CTkLabel(thr, text="أرشفة (يوم):", font=ctk.CTkFont(size=11)).pack(side="left", padx=8)
        self.archive_entry = ctk.CTkEntry(thr, width=70)
        self.archive_entry.insert(0, str(self.cfg.get("archive_age_days", 365)))
        self.archive_entry.pack(side="left", padx=6)

        pr = ctk.CTkFrame(f, fg_color="transparent"); pr.pack(fill="x", padx=18, pady=8)
        self.pricing_lbl = ctk.CTkLabel(pr, text="💰 التسعير (EGP):", font=ctk.CTkFont(size=12, weight="bold"))
        self.pricing_lbl.pack(side="left")
        self.margin_type_var = ctk.StringVar(value=self.cfg["pricing"]["margin_type"])
        ctk.CTkOptionMenu(pr, variable=self.margin_type_var,
                          values=["fixed", "percent"], width=90).pack(side="left", padx=8)
        self.margin_value_entry = ctk.CTkEntry(pr, width=70)
        self.margin_value_entry.insert(0, str(self.cfg["pricing"]["margin_value"]))
        self.margin_value_entry.pack(side="left", padx=4)
        self.round_var = ctk.BooleanVar(value=self.cfg["pricing"]["round_to_9"])
        ctk.CTkCheckBox(pr, text="تقريب →9", variable=self.round_var).pack(side="left", padx=10)
        ctk.CTkLabel(pr, text="خطوة تقريب:", font=ctk.CTkFont(size=11)).pack(side="left", padx=6)
        self.round_step_entry = ctk.CTkEntry(pr, width=50)
        self.round_step_entry.insert(0, str(self.cfg["pricing"].get("round_step", 10)))
        self.round_step_entry.pack(side="left", padx=4)

        btn_row = ctk.CTkFrame(f, fg_color="transparent"); btn_row.pack(fill="x", padx=18, pady=(6, 14))
        self.compare_btn = ctk.CTkButton(btn_row, text="🔍 تشغيل المقارنة", width=220, height=42,
                                         fg_color=COLORS["primary"], hover_color=COLORS["primary_hover"],
                                         font=ctk.CTkFont(size=14, weight="bold"),
                                         command=self._do_compare)
        self.compare_btn.pack(side="left", padx=6)
        ctk.CTkButton(btn_row, text="💾 حفظ الإعدادات", width=140, height=36,
                      fg_color=COLORS["border"], command=self._save_config).pack(side="left", padx=8)

    def _build_results_section(self):
        f = self._card(self.main, "📊 الخطوة 3 — النتائج")
        stats = ctk.CTkFrame(f, fg_color="transparent"); stats.pack(fill="x", padx=18, pady=8)
        self.stat_lbls = {}
        for key, label, col in [("zero", "🔴 تصفير", COLORS["danger"]),
                                ("restore", "🟢 استعادة", COLORS["success"]),
                                ("archive", "📦 أرشفة", COLORS["text_muted"]),
                                ("review", "👁️ مراجعة", COLORS["warning"]),
                                ("skip", "⏭️ تخطي", COLORS["info"])]:
            cf = ctk.CTkFrame(stats, fg_color=COLORS["bg"], corner_radius=10,
                              border_width=1, border_color=COLORS["border"])
            cf.pack(side="left", padx=4, expand=True, fill="x")
            lbl = ctk.CTkLabel(cf, text="0",
                               font=ctk.CTkFont(size=20, weight="bold"), text_color=col)
            lbl.pack(pady=(8, 2))
            ctk.CTkLabel(cf, text=label, font=ctk.CTkFont(size=10),
                         text_color=COLORS["text_muted"]).pack(pady=(0, 8))
            self.stat_lbls[key] = lbl

        fr = ctk.CTkFrame(f, fg_color="transparent"); fr.pack(fill="x", padx=18, pady=6)
        ctk.CTkLabel(fr, text="فلترة:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.filter_var = ctk.StringVar(value="all")
        ctk.CTkOptionMenu(fr, variable=self.filter_var,
                          values=["all", "zero", "restore", "archive", "review", "skip"],
                          width=130, command=lambda _: self._refresh_table()).pack(side="left", padx=8)
        ctk.CTkLabel(fr, text="بحث:", font=ctk.CTkFont(size=11)).pack(side="left", padx=8)
        self.search_var = ctk.StringVar()
        search_entry = ctk.CTkEntry(fr, textvariable=self.search_var, width=240,
                                    placeholder_text="اسم أو SKU...")
        search_entry.pack(side="left", padx=6)
        search_entry.bind("<KeyRelease>", lambda e: self._refresh_table())

        table_frame = ctk.CTkFrame(f, fg_color=COLORS["bg"], corner_radius=10)
        table_frame.pack(fill="both", expand=True, padx=18, pady=(4, 14))
        table_frame.grid_rowconfigure(0, weight=1); table_frame.grid_columnconfigure(0, weight=1)

        style = ttk.Style(); style.theme_use("clam")
        style.configure("Treeview", background="#1a1a23", foreground=COLORS["text"],
                        fieldbackground="#1a1a23", borderwidth=0, rowheight=28)
        style.configure("Treeview.Heading", background=COLORS["card"],
                        foreground=COLORS["text"], font=("Segoe UI", 10, "bold"))
        style.map("Treeview", background=[("selected", COLORS["primary"])])

        self.tree = ttk.Treeview(
            table_frame,
            columns=("name", "sku", "tg_sku", "qty", "bucket", "match", "reason"),
            show="headings", height=12,
        )
        for col, txt, w in [("name", "الاسم", 260), ("sku", "EO SKU", 120),
                            ("tg_sku", "Taager SKU", 120), ("qty", "الكمية", 60),
                            ("bucket", "الحالة", 80), ("match", "المطابقة", 100),
                            ("reason", "السبب", 180)]:
            self.tree.heading(col, text=txt)
            self.tree.column(col, width=w, minwidth=50)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=2, pady=2)
        vsb = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        vsb.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=vsb.set)
        hsb = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        hsb.grid(row=1, column=0, sticky="ew")
        self.tree.configure(xscrollcommand=hsb.set)

    def _build_action_fields_section(self):
        f = self._card(self.main, "🚀 الخطوة 4 — تنفيذ الإجراءات")
        self.action_tabs = ctk.CTkTabview(f, fg_color=COLORS["bg"],
                                          segmented_button_fg_color=COLORS["card"],
                                          segmented_button_selected_color=COLORS["primary"])
        self.action_tabs.pack(fill="x", padx=18, pady=8)

        stock_tab = self.action_tabs.add("📦 المخزون")
        for key, act in STOCK_ACTIONS.items():
            ctk.CTkButton(stock_tab, text=act["label"], width=145, height=34,
                          fg_color=COLORS["primary"],
                          command=lambda k=key: self._do_action(ActionField.STOCK, k)
                          ).pack(side="left", padx=4, pady=6)
        cq = ctk.CTkFrame(stock_tab, fg_color="transparent"); cq.pack(side="left", padx=10)
        ctk.CTkLabel(cq, text="كمية:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.custom_qty_entry = ctk.CTkEntry(cq, width=65)
        self.custom_qty_entry.insert(0, "50")
        self.custom_qty_entry.pack(side="left", padx=4)

        price_tab = self.action_tabs.add("💰 السعر")
        pr = ctk.CTkFrame(price_tab, fg_color="transparent"); pr.pack(side="left")
        ctk.CTkLabel(pr, text="سعر:", font=ctk.CTkFont(size=11)).pack(side="left")
        self.custom_price_entry = ctk.CTkEntry(pr, width=80)
        self.custom_price_entry.pack(side="left", padx=4)
        for key, act in PRICE_ACTIONS.items():
            ctk.CTkButton(price_tab, text=act["label"], width=145, height=34,
                          fg_color=COLORS["success"],
                          command=lambda k=key: self._do_action(ActionField.PRICE, k)
                          ).pack(side="left", padx=4, pady=6)

        link_tab = self.action_tabs.add("🔗 الربط مع تاجر")
        for key, act in LINK_ACTIONS.items():
            ctk.CTkButton(link_tab, text=act["label"], width=300, height=34,
                          fg_color=COLORS["accent"], text_color="#0f0f13",
                          command=lambda k=key: self._do_action(ActionField.LINK, k)
                          ).pack(side="left", padx=6, pady=6)

        vis_tab = self.action_tabs.add("👁️ الظهور")
        for key, act in VISIBILITY_ACTIONS.items():
            ctk.CTkButton(vis_tab, text=act["label"], width=160, height=34,
                          fg_color=COLORS["border"],
                          command=lambda k=key: self._do_action(ActionField.VISIBILITY, k)
                          ).pack(side="left", padx=6, pady=6)

        imp_tab = self.action_tabs.add("⬆️ الاستيراد")
        ctk.CTkButton(imp_tab, text="⬆️ استيراد المنتجات المتاحة الجديدة من تاجر", width=300, height=34,
                      fg_color=COLORS["info"],
                      command=self._do_import_new).pack(side="left", padx=6, pady=6)
        imp_lim_fr = ctk.CTkFrame(imp_tab, fg_color="transparent"); imp_lim_fr.pack(side="left", padx=10)
        ctk.CTkLabel(imp_lim_fr, text="حد الدفعة (0=الكل):", font=ctk.CTkFont(size=11)).pack(side="left")
        self.import_limit_entry = ctk.CTkEntry(imp_lim_fr, width=65)
        self.import_limit_entry.insert(0, str(self.cfg.get("import", {}).get("batch_limit", 100)))
        self.import_limit_entry.pack(side="left", padx=4)
        ctk.CTkLabel(
            imp_tab,
            text=f"💰 رسوم استيراد تاجر في EO: ${EO_IMPORT_COST_USD:.3f}/منتج (100 منتج = $0.30) | السحب والتحديث مجاني ($0)",
            font=ctk.CTkFont(size=11),
            text_color=COLORS["warning"],
        ).pack(side="left", padx=10)

        br2 = ctk.CTkFrame(f, fg_color="transparent"); br2.pack(fill="x", padx=18, pady=8)
        self.dry_run_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(br2, text="🧪 وضع تجريبي", variable=self.dry_run_var,
                        font=ctk.CTkFont(size=12, weight="bold")).pack(side="left", padx=6)
        self.stop_btn = ctk.CTkButton(br2, text="⏹ إيقاف", width=100, height=32,
                                      fg_color=COLORS["danger"], state="disabled",
                                      command=self._do_stop)
        self.stop_btn.pack(side="right", padx=6)
        self.diag_btn = ctk.CTkButton(br2, text="🔬 التقرير", width=100, height=32,
                                      fg_color=COLORS["border"], state="disabled",
                                      command=self._show_last_diag)
        self.diag_btn.pack(side="right", padx=6)
        self.action_status_lbl = ctk.CTkLabel(f, text="", font=ctk.CTkFont(size=11),
                                              text_color=COLORS["text_muted"])
        self.action_status_lbl.pack(anchor="w", padx=18, pady=4)

    def _build_backup_section(self):
        f = self._card(self.main, "💾 النسخ الاحتياطي والسجلات")
        r = ctk.CTkFrame(f, fg_color="transparent"); r.pack(fill="x", padx=18, pady=12)
        ctk.CTkButton(r, text="💾 نسخ احتياطي (آمن بدون .env)", width=210, height=36,
                      fg_color=COLORS["border"],
                      command=self._do_backup).pack(side="left", padx=6)
        ctk.CTkButton(r, text="📂 النسخ", width=120, height=36, fg_color=COLORS["border"],
                      command=lambda: os.startfile(BACKUPS_DIR) if os.name == "nt"
                      else self.log(f"Backups: {BACKUPS_DIR}")).pack(side="left", padx=6)
        ctk.CTkButton(r, text="📂 السجلات", width=120, height=36, fg_color=COLORS["border"],
                      command=lambda: os.startfile(LOGS_DIR) if os.name == "nt"
                      else self.log(f"Logs: {LOGS_DIR}")).pack(side="left", padx=6)
        ctk.CTkButton(r, text="📄 حفظ تقرير", width=130, height=36,
                      fg_color=COLORS["primary"],
                      command=self._save_report).pack(side="left", padx=18)

    def _build_status_bar(self):
        bar = ctk.CTkFrame(self, height=32, fg_color=COLORS["card"], corner_radius=0)
        bar.pack(fill="x", side="bottom"); bar.pack_propagate(False)
        self.status_lbl = ctk.CTkLabel(bar, text=f"جاهز — v{APP_VERSION}",
                                       font=ctk.CTkFont(size=11),
                                       text_color=COLORS["text_muted"])
        self.status_lbl.pack(side="left", padx=18, pady=4)
        ctk.CTkLabel(bar, text=f"TVS v{APP_VERSION} | Phase 1 Production Ready",
                     font=ctk.CTkFont(size=10),
                     text_color=COLORS["text_muted"]).pack(side="right", padx=18)

    # ---------- country switching (Fixes BUG-055, BUG-084) ----------
    def _load_country_pricing_into_ui(self, slot: str):
        pcfg = get_country_pricing(self.cfg, slot)
        try:
            self.pricing_lbl.configure(text=f"💰 التسعير ({pcfg.get('currency', '')}):")
            self.margin_type_var.set(pcfg.get("margin_type", "fixed"))
            self.margin_value_entry.delete(0, "end")
            self.margin_value_entry.insert(0, str(pcfg.get("margin_value", 100)))
            self.round_var.set(bool(pcfg.get("round_to_9", False)))
            self.round_step_entry.delete(0, "end")
            self.round_step_entry.insert(0, str(pcfg.get("round_step", 5)))
        except Exception as e:
            write_to_log_file("WARNING", f"Pricing UI sync failed: {e}")

    def _reload_env(self):
        if self.action_running:
            messagebox.showwarning("مشغول", "أوقف العملية الحالية قبل إعادة تحميل .env")
            return
        cur = self.registry.active
        self.registry.load(ENV_FILE)
        self.country_labels = {self.registry.countries[s]["label"]: s for s in self.registry.available}
        self.country_menu.configure(values=list(self.country_labels.keys()) or ["(none)"])
        target = cur if cur in self.registry.available else self.registry.active
        if target:
            lbl = next((l for l, s in self.country_labels.items() if s == target), "")
            if lbl:
                self.country_var.set(lbl)
            self._activate_country(target)
        self.log("🔄 تم إعادة تحميل المفاتيح من .env بنجاح", "success")

    def _on_country_change(self, label):
        if self.action_running:
            messagebox.showwarning("مشغول", "لا يمكن تبديل الدولة أثناء تنفيذ عملية. أوقف العملية أولاً.")
            cur = self.registry.active
            cur_lbl = next((l for l, s in self.country_labels.items() if s == cur), "")
            if cur_lbl:
                self.country_var.set(cur_lbl)
            return
        slot = self.country_labels.get(label)
        if not slot:
            return
        self._save_config(silent=True)
        self._activate_country(slot)

    def _activate_country(self, slot: str, initial=False):
        self._country_epoch += 1  # Invalidate any in-flight background pulls/comparisons (BUG-055)
        info = self.registry.set_active(slot)
        g = self.registry.globals()
        rpm = g["rate_limit_per_minute"]
        self.ctx = APIContext(info["eo_key"], info["tg_key"], info["iso"], rpm)
        self.eo_products = []
        self.tg_by_sku = {}
        self.tg_by_name = {}
        self.eo_cache_ts = ""
        self.tg_cache_ts = ""
        self.results = None
        self.all_items = []
        self._tree_id_to_rec = {}

        # Auto-load local persistent cache for this country to avoid unnecessary re-pulls
        cached_eo, eo_ts = load_eo_cache(info["iso"])
        if cached_eo:
            self.eo_products = cached_eo
            self.eo_cache_ts = eo_ts
        cached_sku, cached_name, _, tg_ts = load_taager_cache(info["iso"])
        if cached_sku:
            self.tg_by_sku = cached_sku
            self.tg_by_name = cached_name
            self.tg_cache_ts = tg_ts
        elif tg_ts:
            self.tg_cache_ts = tg_ts

        # Load isolated learned_fields for this country
        lf_by_c = self.cfg.get("learned_fields_by_country") or {}
        self.builder = PayloadBuilder(learned_fields=lf_by_c.get(slot, self.cfg.get("learned_fields", [])))
        self._load_country_pricing_into_ui(slot)

        if not initial:
            try:
                self.pull_easy_btn.configure(state="normal")
                self.pull_tg_btn.configure(state="normal")
                for lbl in self.stat_lbls.values():
                    lbl.configure(text="0")
                for it in self.tree.get_children():
                    self.tree.delete(it)
                self.progress_bar.set(0)
            except Exception as e:
                write_to_log_file("WARNING", f"Country UI reset error: {e}")
        self._refresh_cache_labels()
        self.cfg["active_country"] = slot
        self._refresh_key_status()
        pcfg = get_country_pricing(self.cfg, slot)
        self.log(
            f"🌍 الدولة → {info['label']} (iso={info['iso']}, currency={pcfg['currency']}, rpm={rpm})",
            "success",
        )
        if self.eo_products or self.tg_by_sku:
            eo_disp, _ = format_cache_timestamp(self.eo_cache_ts)
            tg_disp, _ = format_cache_timestamp(self.tg_cache_ts)
            self.log(
                f"📂 كاش محلي جاهز بدون سحب: EO={len(self.eo_products):,} ({eo_disp}) | Taager={len(self.tg_by_sku):,} ({tg_disp})",
                "info",
            )

    def _refresh_cache_labels(self):
        try:
            eo_disp, eo_age = format_cache_timestamp(self.eo_cache_ts)
            if self.eo_products:
                self.easy_count_lbl.configure(text=f"{len(self.eo_products):,} منتج")
                eo_col = COLORS["success"] if 0 <= eo_age < 60 else (COLORS["warning"] if eo_age < 720 else COLORS["text_muted"])
                self.easy_ts_lbl.configure(text=f"🕒 آخر سحب: {eo_disp}", text_color=eo_col)
            else:
                self.easy_count_lbl.configure(text="0 منتج")
                self.easy_ts_lbl.configure(text=f"🕒 {eo_disp}", text_color=COLORS["text_muted"])

            tg_disp, tg_age = format_cache_timestamp(self.tg_cache_ts)
            if self.tg_by_sku:
                self.tg_count_lbl.configure(text=f"{len(self.tg_by_sku):,} SKU")
                tg_col = COLORS["success"] if 0 <= tg_age < 60 else (COLORS["warning"] if tg_age < 720 else COLORS["text_muted"])
                self.tg_ts_lbl.configure(text=f"🕒 آخر سحب: {tg_disp}", text_color=tg_col)
            else:
                self.tg_count_lbl.configure(text="0 SKU")
                extra = f"🕒 آخر سحب: {tg_disp} (اسحب لحفظ الكاش)" if self.tg_cache_ts else "🕒 لم يُسحب بعد"
                self.tg_ts_lbl.configure(text=extra, text_color=COLORS["text_muted"])
        except Exception:
            pass

    # ---------- pull (Epoch-guarded against BUG-055 & BUG-058) ----------
    def _do_pull_easy(self):
        if not self.ctx or self.action_running:
            return
        if self.eo_products and self.eo_cache_ts:
            disp, age_min = format_cache_timestamp(self.eo_cache_ts)
            if 0 <= age_min < 15:
                if not messagebox.askyesno(
                    "البيانات حديثة",
                    f"تم سحب EasyOrders مؤخراً ({disp}) — {len(self.eo_products):,} منتج جاهز في الكاش.\n"
                    f"هل تريد إعادة السحب الآن؟",
                ):
                    return
        self.pull_easy_btn.configure(state="disabled")
        self.progress_bar.set(0.1)
        self.log("سحب EasyOrders...")
        ctx = self.ctx
        epoch = self._country_epoch

        def worker():
            t0 = time.time()
            products = pull_easyorders(ctx, progress=self.log)
            el = time.time() - t0
            if epoch != self._country_epoch:
                self.log("⏭️ تجاهل نتيجة سحب EasyOrders لدولة سابقة", "warning")
                return
            if products is None:
                self.log("❌ فشل سحب EasyOrders (الكاش القديم محفوظ ولم يتأثر)", "error")
                self.after(0, lambda: self.pull_easy_btn.configure(state="normal"))
                return
            self.eo_products = products
            self.eo_cache_ts = datetime.now(timezone.utc).isoformat()
            self.after(0, lambda: [
                self._refresh_cache_labels(),
                self.pull_easy_btn.configure(state="normal"),
                self.progress_bar.set(0.5),
            ])
            self.log(f"✅ EasyOrders: {len(self.eo_products)} في {el:.1f}s", "success")

        threading.Thread(target=worker, daemon=True, name="pull-eo").start()

    def _do_pull_taager(self):
        if not self.ctx or self.action_running:
            return
        if self.tg_by_sku and self.tg_cache_ts:
            disp, age_min = format_cache_timestamp(self.tg_cache_ts)
            if 0 <= age_min < 15:
                if not messagebox.askyesno(
                    "البيانات حديثة",
                    f"تم سحب Taager مؤخراً ({disp}) — {len(self.tg_by_sku):,} SKU جاهز في الكاش.\n"
                    f"هل تريد إعادة السحب الآن؟",
                ):
                    return
        self.pull_tg_btn.configure(state="disabled")
        self.progress_bar.set(0.1)
        self.log("سحب Taager...")
        ctx = self.ctx
        epoch = self._country_epoch

        def worker():
            t0 = time.time()
            by_sku, by_name, total = pull_taager(ctx, progress=self.log)
            el = time.time() - t0
            if epoch != self._country_epoch:
                self.log("⏭️ تجاهل نتيجة سحب Taager لدولة سابقة", "warning")
                return
            if by_sku is None:
                self.log("❌ فشل سحب Taager", "error")
                self.after(0, lambda: self.pull_tg_btn.configure(state="normal"))
                return
            self.tg_by_sku = by_sku
            self.tg_by_name = by_name
            self.tg_cache_ts = datetime.now(timezone.utc).isoformat()
            self.after(0, lambda: [
                self._refresh_cache_labels(),
                self.pull_tg_btn.configure(state="normal"),
                self.progress_bar.set(0.5),
            ])
            self.log(f"✅ Taager: {len(by_sku)} SKU (total={total}) في {el:.1f}s", "success")

        threading.Thread(target=worker, daemon=True, name="pull-tg").start()

    # ---------- save config (Per-country isolated pricing — BUG-084) ----------
    def _save_config(self, silent=False):
        try: age = int(self.archive_entry.get())
        except ValueError: age = 365
        try: fuzzy = float(self.fuzzy_entry.get())
        except ValueError: fuzzy = 0.85
        try: conf = float(self.conf_entry.get())
        except ValueError: conf = 0.85
        mode_label = self.mode_var.get()
        mode_key = next((k for k, v in COMPARISON_MODES.items() if v == mode_label), "combined")
        try: margin_val = max(0.0, float(self.margin_value_entry.get()))
        except ValueError: margin_val = 100.0
        try: rstep = max(1, int(self.round_step_entry.get()))
        except ValueError: rstep = 5

        slot = self.registry.active or self.cfg.get("active_country") or "EGY"
        pcfg = get_country_pricing(self.cfg, slot)
        pcfg["margin_type"] = self.margin_type_var.get()
        pcfg["margin_value"] = margin_val
        pcfg["round_to_9"] = self.round_var.get()
        pcfg["round_step"] = rstep
        set_country_pricing(self.cfg, slot, pcfg)

        self.cfg["comparison_mode"] = mode_key
        self.cfg["use_sku_exact"] = self.use_sku_exact_var.get()
        self.cfg["use_sku_signature"] = self.use_sku_sig_var.get()
        self.cfg["use_image_uuid"] = self.use_img_uuid_var.get()
        self.cfg["use_name_exact"] = self.use_name_exact_var.get()
        self.cfg["use_name_fuzzy"] = self.use_name_fuzzy_var.get()
        self.cfg["name_fuzzy_min"] = max(0.5, min(1.0, fuzzy))
        self.cfg["min_confidence"] = max(0.5, min(1.0, conf))
        self.cfg["archive_age_days"] = max(30, age)
        self.cfg["zero_delisted_taager"] = self.zero_delisted_var.get()
        self.cfg.setdefault("restore_policy", {})
        self.cfg["restore_policy"]["only_if_tvs_zeroed"] = self.only_tvs_var.get()

        save_config(self.cfg)
        self.log(f"💾 تم حفظ إعدادات {slot}", "success")
        if not silent:
            messagebox.showinfo("تم", f"تم حفظ إعدادات {slot} بنجاح")

    # ---------- comparison ----------
    def _do_compare(self):
        if not self.eo_products:
            messagebox.showwarning("تنبيه", "اسحب EasyOrders أولاً"); return
        if not self.tg_by_sku:
            messagebox.showwarning("تنبيه", "اسحب Taager أولاً"); return

        self._save_config(silent=True)
        self.compare_btn.configure(state="disabled")
        self.progress_bar.set(0.1)
        self.stop_requested = False

        active_info = self.registry.get_active() or {}
        country_slot = active_info.get("slot", "EGY")
        country_iso = active_info.get("iso", country_slot)
        epoch = self._country_epoch
        aliases = DB.get_aliases(country_iso) if country_iso else {}

        self.log(
            f"🔍 مقارنة {len(self.eo_products)} × {len(self.tg_by_sku)} "
            f"({country_slot} | نمط={self.cfg['comparison_mode']})"
        )

        def worker():
            t0 = time.time()
            buckets, stats = run_comparison(
                self.eo_products, self.tg_by_sku, self.tg_by_name, self.cfg,
                mode=self.cfg.get("comparison_mode", "combined"),
                country=country_slot,
                aliases=aliases,
                was_zeroed_fn=lambda pid: DB.was_zeroed_by_us(pid, country_iso),
                stop_check=lambda: self.stop_requested,
                progress=self.log,
            )
            if epoch != self._country_epoch:
                return
            self.results = buckets
            self.match_stats = stats
            self.all_items = []
            for b, items in buckets.items():
                for it in items:
                    self.all_items.append({**it, "bucket": b})
            el = time.time() - t0
            self.after(0, lambda: self._compare_done(el))

        threading.Thread(target=worker, daemon=True, name="compare").start()

    def _compare_done(self, elapsed):
        self.compare_btn.configure(state="normal")
        self.progress_bar.set(1.0)
        if not self.results:
            self.log("❌ لا نتائج", "error"); return
        for k, lbl in self.stat_lbls.items():
            lbl.configure(text=str(len(self.results.get(k, []))))
        stats_str = ", ".join(f"{k}:{v}" for k, v in self.match_stats.most_common(6))
        self.log(
            f"✅ انتهت المقارنة في {elapsed:.1f}s — "
            f"تصفير:{len(self.results.get('zero', []))} "
            f"استعادة:{len(self.results.get('restore', []))} "
            f"مراجعة:{len(self.results.get('review', []))} | [{stats_str}]",
            "success",
        )
        self._refresh_table()

    def _refresh_table(self):
        if not hasattr(self, "tree"):
            return
        try:
            for it in self.tree.get_children():
                self.tree.delete(it)
            self._tree_id_to_rec = {}
        except Exception as e:
            write_to_log_file("DEBUG", f"Tree clear failed: {e}")
        if not self.all_items:
            return

        filt = self.filter_var.get() if hasattr(self, "filter_var") else "all"
        search = (self.search_var.get().lower()
                  if hasattr(self, "search_var") and self.search_var.get() else "")

        filtered = self.all_items
        if filt != "all":
            filtered = [x for x in filtered if x.get("bucket") == filt]
        if search:
            filtered = [
                x for x in filtered
                if search in (x.get("name", "") or "").lower()
                or search in (x.get("sku", "") or "").lower()
                or search in (x.get("matched_tg_sku", "") or "").lower()
            ]

        for rec in filtered[:2000]:
            iid = self.tree.insert("", "end", values=(
                (rec.get("name", "") or "")[:45],
                rec.get("sku", ""),
                rec.get("matched_tg_sku", ""),
                rec.get("quantity", 0),
                rec.get("bucket", ""),
                f"{rec.get('match_type', '')} ({rec.get('confidence', 0)})",
                (rec.get("reason", "") or "")[:40],
            ))
            self._tree_id_to_rec[iid] = rec

    def _get_selected_records(self):
        sel = self.tree.selection() if hasattr(self, "tree") else ()
        return [self._tree_id_to_rec[iid] for iid in sel if iid in self._tree_id_to_rec]

    def _sync_memory_after_patch(self, rec: dict, applied: dict, field=None, action_key=None):
        """Immediately update in-memory product dict, remove completed item from action bucket & refresh KPIs."""
        if not applied:
            return
        raw = rec.get("_raw")
        pid = rec.get("id")
        for k, v in applied.items():
            if isinstance(raw, dict):
                raw[k] = v
            if k == "disable_orders_for_no_stock":
                rec["disable_orders"] = bool(v)
            elif k in ("quantity", "track_stock", "hidden", "price", "sale_price", "sku", "taager_code"):
                rec[k] = v
        if "sku" in applied or "taager_code" in applied:
            rec["needs_link"] = False
            for it in self.all_items:
                if it.get("id") == pid:
                    it["needs_link"] = False
                    it["sku"] = rec.get("sku", it.get("sku"))
                    it["taager_code"] = rec.get("taager_code", it.get("taager_code"))
        # Remove from old action bucket so clicking the same button twice won't re-run on already-fixed items
        if self.results and pid:
            move_to_skip = (
                (field == ActionField.STOCK and action_key in ("zero", "restore"))
                or (field == ActionField.VISIBILITY and action_key == "archive")
            )
            if move_to_skip:
                old_b = rec.get("bucket")
                if old_b and old_b != "skip" and old_b in self.results:
                    self.results[old_b] = [x for x in self.results[old_b] if x.get("id") != pid]
                    rec["bucket"] = "skip"
                    rec["reason"] = f"done:{action_key}"
                    self.results["skip"].append(rec)
                for it in self.all_items:
                    if it.get("id") == pid:
                        it["bucket"] = "skip"
                        it["reason"] = f"done:{action_key}"
                        it["quantity"] = rec.get("quantity", it.get("quantity"))

    # ---------- actions (Fixes BUG-004, BUG-005, BUG-033, BUG-050, BUG-053, BUG-074, BUG-108, BUG-114) ----------
    def _do_action(self, field: ActionField, action_key: str):
        if not self.results:
            messagebox.showwarning("تنبيه", "شغل المقارنة أولاً"); return
        if self.action_running:
            messagebox.showwarning("مشغول", "عملية أخرى قيد التشغيل"); return

        active_info = self.registry.get_active() or {}
        country_slot = active_info.get("slot", "EGY")
        country_iso = active_info.get("iso", country_slot)
        selected_recs = self._get_selected_records()

        # Select target items accurately
        if field == ActionField.STOCK and action_key == "zero":
            items = selected_recs or list(self.results.get("zero", []))
        elif field == ActionField.STOCK and action_key == "restore":
            items = selected_recs or list(self.results.get("restore", []))
        elif field == ActionField.STOCK and action_key in ("set_custom_qty", "enable_track", "disable_track"):
            if selected_recs:
                items = selected_recs
            elif action_key == "set_custom_qty":
                items = list(self.results.get("restore", []))
            else:
                # BUG-053: Never silently apply enable/disable track to all_items without explicit choice
                items = [x for x in self.all_items if x.get("matched_tg_sku")]
        elif field == ActionField.VISIBILITY:
            if selected_recs:
                items = selected_recs
            elif action_key == "archive":
                items = list(self.results.get("archive", [])) or list(self.results.get("review", []))
            else:
                items = [x for x in self.all_items if x.get("hidden")]
        elif field == ActionField.PRICE:
            if selected_recs:
                items = selected_recs
            elif action_key == "apply_formula":
                # BUG-050: target ALL matched products with price_issue across ALL buckets
                items = [x for x in self.all_items if x.get("price_issue")]
            elif action_key == "clear_sale_price":
                items = [x for x in self.all_items if float(x.get("sale_price") or 0) > 0]
            else:
                messagebox.showwarning("تحديد مطلوب", "حدد المنتجات المطلوب تعديل سعرها من الجدول أولاً (لمنع تعديل كامل المتجر بالخطأ).")
                return
        elif field == ActionField.LINK and action_key == "sync_taager_link":
            items = selected_recs or [x for x in self.all_items if x.get("needs_link") and x.get("matched_tg_sku")]
        else:
            items = selected_recs or list(self.all_items)

        if not items:
            messagebox.showinfo("تنبيه", "لا توجد عناصر مطابقة للتنفيذ"); return

        # Restore protection (BUG-005)
        if field == ActionField.STOCK and action_key == "restore" and self.only_tvs_var.get():
            kept = []
            skipped = 0
            for it in items:
                pid = it.get("id")
                if DB.was_zeroed_by_us(pid, country_iso):
                    st = DB.get_state(pid, country_iso) or {}
                    it["_restore_qty"] = st.get("original_qty", 0)
                    it["_restore_track"] = st.get("original_track", True)
                    it["_restore_disable"] = st.get("original_disable", True)
                    kept.append(it)
                else:
                    skipped += 1
            if skipped:
                self.log(f"🛡️ تم تخطي {skipped} منتج (لم يُصفَّر بواسطتنا)", "warning")
            items = kept
            if not items:
                messagebox.showinfo("حماية", "لا توجد منتجات صفّرناها نحن — لن يُعاد تفعيل أي منتج يدوي.")
                return

        # Input validation (BUG-114)
        try:
            cp = self.custom_price_entry.get().strip()
            custom_price = float(cp) if cp else None
        except Exception:
            custom_price = None

        if field == ActionField.PRICE and action_key in ("set_custom_price", "set_sale_price"):
            if custom_price is None or custom_price <= 0:
                messagebox.showwarning("تنبيه", "يرجى إدخال سعر موجب وصحيح في خانة السعر.")
                return

        try:
            custom_qty = int(self.custom_qty_entry.get())
        except Exception:
            custom_qty = 50
        if field == ActionField.STOCK and action_key == "set_custom_qty" and custom_qty < 0:
            messagebox.showwarning("تنبيه", "الكمية يجب أن تكون 0 أو أكبر.")
            return

        if not messagebox.askyesno(
            "تأكيد",
            f"تنفيذ '{action_key}' على {len(items)} منتج في {country_slot}؟\n"
            f"وضع: {'تجريبي' if self.dry_run_var.get() else 'مباشر ⚠️'}",
        ):
            return
        if not self.dry_run_var.get():
            create_backup(label=f"before_{action_key}")

        self.action_running = True
        self.stop_requested = False
        self.stop_btn.configure(state="normal")
        self.diag_btn.configure(state="disabled")
        self.progress_bar.set(0)

        cb_threshold = int(self.cfg.get("circuit_breaker_threshold", 5))
        patcher = SmartPatcher(self.builder, self.ctx, cb_threshold=cb_threshold)
        collector = DiagnosticCollector()
        collector.action_key = f"{field.value}.{action_key}"
        dry = self.dry_run_var.get()
        pricing_cfg = get_country_pricing(self.cfg, country_slot)
        low_stock_qty = int(self.cfg.get("low_stock_qty", 5))

        def worker():
            n = len(items)
            for i, rec in enumerate(items, 1):
                if self.stop_requested:
                    break

                prod = rec.get("_raw") or {
                    "id": rec.get("id"), "name": rec.get("name"),
                    "sku": rec.get("sku"), "taager_code": rec.get("taager_code", ""),
                    "thumb": rec.get("resolved_thumb", ""),
                    "quantity": rec.get("quantity", 0),
                    "track_stock": rec.get("track_stock", False),
                    "disable_orders_for_no_stock": rec.get("disable_orders", False),
                    "hidden": rec.get("hidden", False),
                    "price": rec.get("price", 0),
                    "sale_price": rec.get("sale_price", 0),
                }
                pid = rec.get("id")
                matched_tg_sku = rec.get("matched_tg_sku", "")
                matched_entry = self.tg_by_sku.get(norm_sku(matched_tg_sku)) if matched_tg_sku else None

                # Compute target qty (respecting low_stock — BUG-099)
                target_qty = None
                if field == ActionField.STOCK:
                    if action_key == "zero":
                        target_qty = 0
                    elif action_key == "set_custom_qty":
                        target_qty = custom_qty
                    elif action_key == "restore":
                        if rec.get("taager_low_stock"):
                            target_qty = low_stock_qty
                        elif rec.get("_restore_qty"):
                            target_qty = int(rec["_restore_qty"])
                        else:
                            st = DB.get_state(pid, country_iso)
                            if st and st.get("original_qty", 0) > 0:
                                target_qty = int(st["original_qty"])
                            else:
                                target_qty = int(self.cfg.get("default_restore_qty", 50))
                        if target_qty <= 0:
                            target_qty = int(self.cfg.get("default_restore_qty", 50))

                # Margin safety gatekeeper for custom price / sale price (BUG-108)
                cost_val = float(rec.get("cost") or 0)
                if field == ActionField.PRICE and action_key in ("set_custom_price", "set_sale_price") and cost_val > 0:
                    safety = margin_safety_check(
                        cost_val, custom_price,
                        min_margin_pct=float(pricing_cfg.get("min_margin_pct", 15)),
                        min_margin_abs=float(pricing_cfg.get("min_margin_abs", 15)),
                    )
                    if not safety["is_safe"]:
                        collector.add("skip", "MARGIN_UNSAFE", rec.get("name", ""),
                                      f"cost={cost_val}, target={custom_price}, {safety['reason']}")
                        self.log(f"[{i}/{n}] 🛡️ تخطي (هامش غير آمن): {(rec.get('name', '') or '')[:35]}", "warning")
                        self._update_progress(i, n, collector)
                        continue

                context = {
                    "tg_by_sku": self.tg_by_sku,
                    "matched_entry": matched_entry,
                    "matched_tg_sku": matched_tg_sku,
                    "enable_taager_submit": bool(self.cfg.get("import", {}).get("enable_taager_submit", True)),
                    "target_qty": target_qty,
                    "custom_qty": custom_qty,
                    "restore_track": rec.get("_restore_track"),
                    "restore_disable": rec.get("_restore_disable"),
                    "new_price": custom_price if action_key != "apply_formula" else None,
                    "sale_price": custom_price,
                    "pricing_cfg": pricing_cfg,
                    "cost": cost_val,
                }

                if dry:
                    collector.add("ok", "DRY", rec.get("name", ""))
                    self.log(f"[{i}/{n}] 🧪 تجريبي: {(rec.get('name', '') or '')[:40]} qty={target_qty}")
                    self._update_progress(i, n, collector)
                    continue

                # Capture pre-change snapshot BEFORE PATCH, write to DB ONLY AFTER PATCH succeeds (BUG-004)
                pre_qty = int(rec.get("quantity") or 0)
                pre_track = bool(rec.get("track_stock", False))
                pre_disable = bool(rec.get("disable_orders", False))
                pre_hidden = bool(rec.get("hidden", False))

                r = patcher.patch_v9(prod, field, action_key, context)
                if r["ok"]:
                    if field == ActionField.STOCK and action_key in ("zero", "set_custom_qty", "enable_track", "disable_track"):
                        DB.save_state_before_change(
                            pid, country_iso, rec.get("sku", "") or matched_tg_sku,
                            action_key,
                            original_qty=pre_qty, original_track=pre_track,
                            original_disable=pre_disable, original_hidden=pre_hidden,
                            new_qty=int(target_qty if target_qty is not None else pre_qty),
                        )
                    elif field == ActionField.VISIBILITY and action_key == "archive":
                        DB.save_state_before_change(
                            pid, country_iso, rec.get("sku", "") or matched_tg_sku,
                            "archive",
                            original_qty=pre_qty, original_track=pre_track,
                            original_disable=pre_disable, original_hidden=pre_hidden,
                            new_qty=0,
                        )
                    elif field == ActionField.STOCK and action_key == "restore":
                        DB.clear_state(pid, country_iso)
                    elif field == ActionField.LINK and action_key == "sync_taager_link":
                        if rec.get("sku") and matched_tg_sku:
                            DB.add_alias(norm_sku(rec["sku"]), matched_tg_sku, country_iso)

                    self._sync_memory_after_patch(rec, r.get("applied_payload"), field=field, action_key=action_key)

                    collector.add("ok", "OK", rec.get("name", ""))
                    self.log(f"[{i}/{n}] ✅ {(rec.get('name', '') or '')[:40]} | HTTP {r['status']}", "success")
                    DB.log_history(
                        pid, f"{field.value}.{action_key}",
                        pre_qty, int(target_qty if target_qty is not None else pre_qty),
                        "OK", country_iso, payload=r.get("applied_payload"),
                    )
                    if r.get("learned"):
                        collector.add_learned(r["learned"])
                        self.after(0, self._persist_learned)
                else:
                    if r.get("category") == "CIRCUIT_BREAK" or r.get("fatal_auth"):
                        collector.set_circuit()
                        collector.add("fail", r.get("category", "CIRCUIT_BREAK"),
                                      rec.get("name", ""), r.get("body", ""))
                        self.log(f"🛑 توقف فوري ({r.get('category')}) @ {i}/{n}", "error")
                        self.failed_items.append(rec)
                        break
                    collector.add("fail", r.get("category", "?"),
                                  rec.get("name", ""), r.get("body", ""))
                    self.failed_items.append(rec)
                    self.log(
                        f"[{i}/{n}] ❌ {(rec.get('name', '') or '')[:40]} | "
                        f"{r.get('category', '?')} | {(r.get('body') or '')[:100]}",
                        "error",
                    )
                    DB.log_history(
                        pid, f"{field.value}.{action_key}",
                        pre_qty, int(target_qty or 0),
                        f"FAIL:{r.get('category', '?')}", country_iso,
                    )
                    if r.get("learned"):
                        collector.add_learned(r["learned"])
                        self.after(0, self._persist_learned)

                self._update_progress(i, n, collector)

            collector.duration = time.time() - collector.start_t
            summary = collector.get_summary()
            self.last_summary = summary
            msg = (
                f"🏁 انتهى: ✅ {summary['success']} | ❌ {summary['failed']} | "
                f"⚠️ {summary['skipped']}"
                + (" | 🛑 CB" if summary["circuit_broken"] else "")
            )
            self.log(msg, "success" if summary["failed"] == 0 else "warning")
            self.after(0, lambda: self._action_done(summary))

        threading.Thread(target=worker, daemon=True, name=f"action-{action_key}").start()

    def _update_progress(self, i, n, collector):
        s = collector.get_summary()
        self.after(0, lambda v=i / max(1, n): self.progress_bar.set(v))
        self.after(
            0,
            lambda t=f"{i}/{n} | ✅ {s['success']} | ❌ {s['failed']} | ⚠️ {s['skipped']}":
                self.action_status_lbl.configure(text=t),
        )

    def _do_stop(self):
        self.stop_requested = True
        self.log("⏹️ طلب إيقاف...", "warning")

    def _action_done(self, summary):
        self.action_running = False
        self.stop_btn.configure(state="disabled")
        self.progress_bar.set(1.0)
        self.diag_btn.configure(state="normal")
        if self.results:
            for k, lbl in self.stat_lbls.items():
                lbl.configure(text=str(len(self.results.get(k, []))))
        # Auto-save diagnostic JSON whenever live errors occurred
        if summary.get("failed", 0) > 0:
            try:
                ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                p = REPORTS_DIR / f"diagnostic_{ts}.json"
                p.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
                self.log(f"💾 حفظ تقرير الأخطاء تلقائياً: {p.name}", "warning")
            except Exception as e:
                write_to_log_file("WARNING", f"Auto-save diagnostic failed: {e}")
        DiagnosticWindow(self, summary)
        self._refresh_table()

    def _show_last_diag(self):
        if self.last_summary:
            DiagnosticWindow(self, self.last_summary)

    def _persist_learned(self):
        slot = self.registry.active or self.cfg.get("active_country") or "EGY"
        learned = self.builder.get_learned()
        self.cfg.setdefault("learned_fields_by_country", {})
        if learned != self.cfg["learned_fields_by_country"].get(slot, []):
            self.cfg["learned_fields_by_country"][slot] = learned
            self.cfg["learned_fields"] = learned
            save_config(self.cfg)

    # ---------- import (Fixes BUG-006, BUG-034, BUG-044, BUG-049, IMP-016) ----------
    def _do_import_new(self):
        if not self.ctx:
            return
        if self.action_running:
            messagebox.showwarning("مشغول", "عملية أخرى قيد التشغيل"); return
        if not self.tg_by_sku:
            messagebox.showwarning("تنبيه", "اسحب Taager أولاً"); return
        if not self.eo_products:
            if not messagebox.askyesno("تنبيه", "لم تسحب منتجات EasyOrders بعد — الاستيراد بدون سحب المتجر قد يكرر منتجات موجودة. متابعة؟"):
                return

        self._save_config(silent=True)

        # Comprehensive 4-way duplicate detection (SKU + taager_code + clean_name + Image-UUID — BUG-049)
        existing_slugs = set()
        existing_skus = set()
        existing_names = set()
        existing_img_uuids = set()
        for p in self.eo_products:
            if p.get("slug"):
                existing_slugs.add(p["slug"])
            for fk in ("sku", "taager_code"):
                if p.get(fk):
                    existing_skus.add(norm_sku(p[fk]))
            cn = clean_name(p.get("name", ""))
            if cn:
                existing_names.add(cn)
            for u in extract_taager_image_uuids(p):
                existing_img_uuids.add(u)

        candidates = []
        seen_raw_ids = set()
        skipped_oos = 0
        skipped_dup = 0
        for sku_key, entry in self.tg_by_sku.items():
            # BUG-034: Only import available Taager products!
            if not entry.get("available"):
                skipped_oos += 1
                continue
            if sku_key in existing_skus:
                skipped_dup += 1
                continue
            cn = clean_name(entry.get("name_ar", ""))
            if cn and cn in existing_names:
                skipped_dup += 1
                continue
            e_uuids = entry.get("image_uuids") or []
            if any(u in existing_img_uuids for u in e_uuids):
                skipped_dup += 1
                continue

            raw = entry.get("raw")
            if raw:
                raw_id = raw.get("_id") or raw.get("id") or id(raw)
                if raw_id not in seen_raw_ids:
                    seen_raw_ids.add(raw_id)
                    candidates.append(raw)

        self.log(f"🔎 فرز الاستيراد: {len(candidates)} جديد | تخطي {skipped_dup} مكرر | تخطي {skipped_oos} غير متوفر")
        if not candidates:
            messagebox.showinfo("انتهى", "لا توجد منتجات متاحة جديدة للاستيراد"); return

        total_new_found = len(candidates)
        try:
            batch_limit = max(0, int(self.import_limit_entry.get().strip() or "0"))
        except Exception:
            batch_limit = 100
        self.cfg.setdefault("import", {})["batch_limit"] = batch_limit
        save_config(self.cfg)
        if batch_limit > 0 and len(candidates) > batch_limit:
            candidates = candidates[:batch_limit]
            self.log(f"🛡️ تطبيق حد الدفعة: سيتم استيراد {len(candidates)} من أصل {total_new_found} منتج جديد")

        active_info = self.registry.get_active() or {}
        country_slot = active_info.get("slot", "EGY")
        dry = self.dry_run_var.get()
        est_cost = len(candidates) * EO_IMPORT_COST_USD
        limit_note = f" (من أصل {total_new_found})" if len(candidates) < total_new_found else ""
        cost_line = (
            f"💰 التكلفة التقديرية من محفظة EasyOrders: ${est_cost:.3f} (${EO_IMPORT_COST_USD:.3f} × {len(candidates)})"
            if not dry else
            f"🧪 وضع تجريبي — التكلفة $0.00 (لو مباشر: ${est_cost:.3f})"
        )
        if not messagebox.askyesno(
            "استيراد من تاجر — تأكيد التكلفة",
            f"استيراد {len(candidates)} منتج متاح وجديد{limit_note} في {country_slot}؟\n"
            f"وضع: {'تجريبي' if dry else '⚠️ مباشر'}\n"
            f"{cost_line}",
        ):
            return
        if not dry:
            create_backup(label="before_import")

        self.action_running = True
        self.stop_requested = False
        self.stop_btn.configure(state="normal")
        self.diag_btn.configure(state="disabled")
        self.progress_bar.set(0)

        pricing_cfg = get_country_pricing(self.cfg, country_slot)
        importer = ProductImporter(
            self.ctx, pricing_cfg, self.cfg.get("import", {}),
            low_stock_qty=int(self.cfg.get("low_stock_qty", 5)),
        )
        importer.set_existing_slugs(existing_slugs)
        collector = DiagnosticCollector()
        collector.action_key = f"import.{country_slot}"

        def worker():
            t0 = time.time()
            n = len(candidates)
            auth_abort = threading.Event()
            if dry:
                for i, tg in enumerate(candidates, 1):
                    if self.stop_requested:
                        break
                    payload = importer.build_payload(tg)
                    if not payload or payload.get("_skip"):
                        collector.add("skip", (payload or {}).get("_skip", "SKIP"), "", (payload or {}).get("_detail", ""))
                    else:
                        collector.add("ok", "DRY", payload["name"])
                        self.log(f"[{i}/{n}] 🧪 {payload['name'][:36]} | SKU={payload['sku']} | P={payload['price']}")
                    self._update_progress(i, n, collector)
            else:
                consec_fail = 0
                cb_lim = int(self.cfg.get("circuit_breaker_threshold", 5))
                for i, tg in enumerate(candidates, 1):
                    if self.stop_requested or auth_abort.is_set():
                        break
                    payload = importer.build_payload(tg)
                    if not payload or payload.get("_skip"):
                        skip_cat = (payload or {}).get("_skip", "SKIP")
                        collector.add("skip", skip_cat, "", (payload or {}).get("_detail", ""))
                        self._update_progress(i, n, collector)
                        continue
                    r = importer.create(payload)
                    if r["ok"]:
                        consec_fail = 0
                        collector.add("ok", "OK", payload["name"])
                        created_rec = dict(payload)
                        if isinstance(r.get("created"), dict):
                            created_rec.update({k: v for k, v in r["created"].items() if v is not None})
                        self.eo_products.append(created_rec)
                        self.log(f"[{i}/{n}] ✅ {payload['name'][:36]} | SKU={payload['sku']}", "success")
                    else:
                        consec_fail += 1
                        cat = r.get("category", "?")
                        body_snip = (r.get("body") or "").replace("\n", " ")[:140]
                        collector.add("fail", cat, payload["name"], r.get("body", ""))
                        self.log(f"[{i}/{n}] ❌ {payload['name'][:36]} | {cat} | {body_snip}", "error")
                        if r.get("fatal_auth") or r.get("fatal_limit"):
                            collector.set_circuit()
                            auth_abort.set()
                            self.log(f"🛑 إيقاف الاستيراد فوراً ({APIErrorParser.humanize(cat)})", "error")
                            break
                        if consec_fail >= cb_lim:
                            collector.set_circuit()
                            self.log(f"🛑 إيقاف الاستيراد تلقائياً بعد {cb_lim} أخطاء متتالية — راجع نص الخطأ أعلاه", "error")
                            break
                    self._update_progress(i, n, collector)

            if not dry and collector.success > 0 and self.ctx:
                save_eo_cache(self.ctx.country_iso, self.eo_products, ts_iso=self.eo_cache_ts or None)
                self.after(0, self._refresh_cache_labels)
            collector.duration = time.time() - t0
            summary = collector.get_summary()
            self.last_summary = summary
            self.after(0, lambda: self._action_done(summary))

        threading.Thread(target=worker, daemon=True, name="import").start()

    # ---------- reports ----------
    def _save_report(self):
        if not self.results:
            return
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        p = REPORTS_DIR / f"tvs_report_{ts}.json"
        p.write_text(json.dumps({
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "version": APP_VERSION,
            "country": self.registry.active,
            "comparison_mode": self.cfg.get("comparison_mode"),
            "config": self.cfg,
            "summary": {k: len(v) for k, v in self.results.items()},
            "match_statistics": dict(self.match_stats),
            "details": {
                k: [{kk: vv for kk, vv in it.items() if kk != "_raw"} for it in v]
                for k, v in self.results.items()
            },
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        self.log(f"💾 تقرير: {p.name}", "success")
        messagebox.showinfo("تم", f"تم الحفظ:\n{p}")

    def _do_backup(self):
        b = create_backup(label="manual")
        messagebox.showinfo("تم", f"تم النسخ الآمن (بدون .env):\n{b.name}")

    def on_close(self):
        self.stop_requested = True
        self._persist_learned()
        DB.close()
        shutdown_logging()
        self.destroy()


def run_app():
    registry = CountryRegistry().load(ENV_FILE)
    if not registry.available:
        print("❌ لا توجد دول نشطة في .env")
        print("   Expected: {SLOT}_TAAGER_API_KEY, {SLOT}_EASYORDERS_API_KEY, {SLOT}_ACTIVE=true")
        return
    lvl = registry.globals().get("log_level", "INFO").upper()
    logger.setLevel(getattr(logging, lvl, logging.INFO))
    app = TVSApp(registry)
    app.protocol("WM_DELETE_WINDOW", app.on_close)
    app.mainloop()
