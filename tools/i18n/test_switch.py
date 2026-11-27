# -*- coding: utf-8 -*-
"""切界面语言的端到端测试：真的打开设置 → 换成 Deutsch → 保存 → 界面重建 → 检查德语。

会临时改 config.json 的 ui_lang，测试结束（含异常）后原样恢复。
用法：python tools/i18n/test_switch.py
"""
import importlib.util
import io
import json
import os
import shutil
import sys
import traceback

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CFG = os.path.join(BASE, "config.json")
BACKUP = CFG + ".i18n-test.bak"
os.environ.pop("SC_UI_LANG", None)

spec = importlib.util.spec_from_file_location(
    "sc_app", os.path.join(BASE, "SC-GameTranslator.pyw"))
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)

import tkinter as tk
from tkinter import ttk

results = {"switched": False, "german": False, "error": None}


def walk(w, fn):
    try:
        fn(w)
    except Exception:
        pass
    try:
        for c in w.winfo_children():
            walk(c, fn)
    except Exception:
        pass


def find_save_button(win):
    out = []

    def f(w):
        if w.winfo_class() in ("TButton", "Button") and str(w.cget("text")).strip() == "Save":
            out.append(w)
    walk(win, f)
    return out[0] if out else None


def find_lang_combo(win):
    out = []

    def f(w):
        if w.winfo_class() == "TCombobox":
            try:
                vals = list(w.cget("values"))
            except Exception:
                return
            if any("Deutsch" in str(v) for v in vals):
                out.append(w)
    walk(win, f)
    return out[0] if out else None


def run():
    calls = [0]

    def first():
        root = tk._default_root
        try:
            _first(root)
        except Exception:
            results["error"] = traceback.format_exc()
            try:
                root.destroy()
            except Exception:
                pass

    def _first(root):
        # 打开设置，换语言，保存
        btn = None

        def f(w):
            nonlocal btn
            if btn is None and w.winfo_class() in ("TButton", "Button"):
                if str(w.cget("text")).strip() == "Settings…":
                    btn = w
        walk(root, f)
        if btn is None:
            results["error"] = "找不到 Settings 按钮"
            return root.destroy()
        btn.invoke()
        root.update()
        win = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)][-1]
        combo = find_lang_combo(win)
        if combo is None:
            results["error"] = "找不到语言下拉框"
            return root.destroy()
        combo.set("Deutsch")
        save = find_save_button(win)
        if save is None:
            results["error"] = "找不到 Save 按钮"
            return root.destroy()
        save.invoke()

    def second():
        # 重建后的界面：检查语言
        root = tk._default_root
        lang = app.ui_language()
        results["switched"] = (lang == "de")
        texts = []

        def f(w):
            try:
                t = str(w.cget("text"))
                if t.strip():
                    texts.append(t)
            except Exception:
                pass
        walk(root, f)
        german_probe = [t for t in texts if "Audio" in t or "Übersetzung" in t]
        results["german"] = bool(german_probe)
        print("当前界面语言:", lang)
        print("德语样例:", german_probe[:4])
        print("窗口标题:", root.title())
        root.destroy()

    orig = tk.Tk.mainloop

    def patched(self, n=0):
        calls[0] += 1
        if calls[0] == 1:
            self.after(2500, first)
        elif calls[0] == 2:
            self.after(2500, second)
        orig(self, n)

    tk.Tk.mainloop = patched
    try:
        while app.run_gui():
            pass
    except Exception:
        results["error"] = traceback.format_exc()


def main():
    had = os.path.isfile(CFG)
    if had:
        shutil.copy2(CFG, BACKUP)
    try:
        cfg = {}
        if had:
            with io.open(CFG, encoding="utf-8") as f:
                cfg = json.load(f)
        cfg["ui_lang"] = "en"
        cfg["hotkeys"] = {"listen": "", "hide": "", "lock": "",
                          "ocr": "", "ocr_pick": ""}   # 避免和别的实例抢全局快捷键
        with io.open(CFG, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        run()
    finally:
        if had:
            shutil.move(BACKUP, CFG)
        elif os.path.isfile(CFG):
            os.remove(CFG)
    print("\n结果:", results)
    ok = results["switched"] and results["german"] and not results["error"]
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
