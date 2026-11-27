# -*- coding: utf-8 -*-
"""i18n 内核自测：查表、模板回填、Tk 控件挂钩、回退链。"""
import importlib.util
import io
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["SC_UI_LANG"] = "de"
locales = os.path.join(BASE, "locales")
os.makedirs(locales, exist_ok=True)
with io.open(os.path.join(locales, "de.json"), "w", encoding="utf-8") as f:
    json.dump({"_meta": {"code": "de", "name": "Deutsch"},
               "strings": {"开始监听": "Zuhören starten",
                           "已安装 · %s": "Installiert · %s",
                           "「%s」已卸载，释放 %s。": "„%s“ wurde entfernt, %s frei.",
                           "%s (%s)": "%s (%s)",
                           "隐藏字幕": "Untertitel ausblenden"}},
              f, ensure_ascii=False)
with io.open(os.path.join(locales, "en.json"), "w", encoding="utf-8") as f:
    json.dump({"_meta": {"code": "en"},
               "strings": {"开始监听": "Start listening",
                           "已安装 · %s": "Installed · %s",
                           "未安装": "Not installed"}}, f, ensure_ascii=False)

spec = importlib.util.spec_from_file_location(
    "app", os.path.join(BASE, "SC-GameTranslator.pyw"))
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)

print("system lang:", app.system_ui_language())
print("applied:", app.i18n_apply({"ui_lang": "de"}))
print("exact:", app.tr_text("开始监听"))
print("template:", app.tr_text("已安装 · 5 MB"))
print("template2:", app.tr_text("「NLLB-200」已卸载，释放 600 MB。"))
print("fallback en:", app.tr_text("未安装"))
print("unknown:", app.tr_text("完全没收录的句子"))
print("lang display:", app.lang_display("ja"), "/", app.lang_display("zh-TW"))
print("rtl:", app.ui_is_rtl())
print("bad count:", app._I18N["bad"])

import tkinter as tk
from tkinter import ttk

app.i18n_patch_tk(tk, ttk)
app.i18n_patch_dialogs()
root = tk.Tk()
root.title("测试标题")
root.withdraw()
lb = tk.Label(root, text="开始监听")
print("widget:", lb.cget("text"))
lb.configure(text="隐藏字幕")
print("configure:", lb.cget("text"))
nb = ttk.Notebook(root)
tab = ttk.Frame(nb)
nb.add(tab, text="开始监听")
print("notebook tab:", nb.tab(tab, "text"))
btn = ttk.Button(root, text="未安装")
print("ttk:", btn.cget("text"))
root.destroy()

# 切回中文：原样输出
app.set_ui_language("zh-CN")
print("zh exact:", app.tr_text("开始监听"))
print("zh template:", app.tr_text("已安装 · 5 MB"))
