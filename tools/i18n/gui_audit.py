# -*- coding: utf-8 -*-
"""界面翻译走查工具：用指定语言真的把界面建出来，递归扫控件里还没翻的中文，
并把每个窗口截图存到 appdata/i18n-audit/ 下，方便人眼复核。

用法：
    python tools/i18n/gui_audit.py de
    python tools/i18n/gui_audit.py ja --shots
"""
import ctypes
import importlib.util
import io
import json
import os
import re
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
OUT_DIR = os.path.join(BASE, "appdata", "i18n-audit")

lang = sys.argv[1] if len(sys.argv) > 1 else "de"
want_shots = "--shots" in sys.argv
os.environ["SC_UI_LANG"] = lang

spec = importlib.util.spec_from_file_location(
    "sc_app", os.path.join(BASE, "SC-GameTranslator.pyw"))
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)

import tkinter as tk
from tkinter import ttk

# 「没翻」用中文原文集合判断，而不是「含中日韩字」——否则日语/繁体界面会误报
_keys_path = os.path.join(BASE, "locales", "_keys.json")
if os.path.isfile(_keys_path):
    _keys = set(json.load(io.open(_keys_path, encoding="utf-8"))["strings"])
else:
    _keys = set((app._read_locale("en") or ({}, 0))[0])
_templates = []
for _k in _keys:
    if "%" in _k:
        _item = app._compile_template(_k, _k)
        if _item is not None:
            _templates.append(_item[1])


def is_untranslated(text):
    if text in _keys:
        return True
    for rx in _templates:
        if rx.fullmatch(text):
            return True
    return False

os.makedirs(OUT_DIR, exist_ok=True)
untranslated = {}
shots = []


# ---------------------------------------------------------------- 扫描
def widget_text(w):
    out = []
    for opt in ("text", "label"):
        try:
            v = w.cget(opt)
        except Exception:
            continue
        if isinstance(v, str) and v.strip():
            out.append(v)
    return out


def walk(w, rows):
    for text in widget_text(w):
        if is_untranslated(text):
            rows.append((w.winfo_class(), text))
    try:
        children = w.winfo_children()
    except Exception:
        return
    for c in children:
        walk(c, rows)


def window_title(w):
    try:
        return w.title()
    except Exception:
        return ""


def audit(win, name, note="", quiet=False):
    rows = []
    walk(win, rows)
    title = window_title(win)
    if is_untranslated(title):
        rows.insert(0, ("title", title))
    untranslated[name] = rows
    if quiet:
        return
    uniq = []
    for cls, text in rows:
        line = "%s: %s" % (cls, text.replace("\n", "\\n"))
        if line not in uniq:
            uniq.append(line)
    print("\n== %s %s ==" % (name, note))
    print("   未翻 %d 条（去重 %d）" % (len(rows), len(uniq)))
    for line in uniq[:40]:
        print("   " + line)


# ---------------------------------------------------------------- 截图
user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class BIH(ctypes.Structure):
    _fields_ = [("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_int32),
                ("biHeight", ctypes.c_int32), ("biPlanes", ctypes.c_uint16),
                ("biBitCount", ctypes.c_uint16), ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32), ("biXPelsPerMeter", ctypes.c_int32),
                ("biYPelsPerMeter", ctypes.c_int32), ("biClrUsed", ctypes.c_uint32),
                ("biClrImportant", ctypes.c_uint32)]


def shot(win, name):
    if not want_shots:
        return
    try:
        win.update_idletasks()
        hwnd = user32.GetAncestor(win.winfo_id(), 2)
        rect = RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w, h = rect.right - rect.left, rect.bottom - rect.top
        if w < 20 or h < 20:
            return
        hdc_screen = user32.GetDC(0)
        hdc = gdi32.CreateCompatibleDC(hdc_screen)
        hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
        gdi32.SelectObject(hdc, hbmp)
        if not user32.PrintWindow(hwnd, hdc, 2):
            gdi32.BitBlt(hdc, 0, 0, w, h, hdc_screen, rect.left, rect.top, 0x00CC0020)
        bi = BIH()
        bi.biSize = ctypes.sizeof(BIH)
        bi.biWidth = w
        bi.biHeight = -h
        bi.biPlanes = 1
        bi.biBitCount = 32
        buf = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(hdc, hbmp, 0, h, buf, ctypes.byref(bi), 0)
        sys.path.insert(0, os.path.join(BASE, "libs"))
        from PIL import Image
        img = Image.frombuffer("RGBA", (w, h), buf.raw, "raw", "BGRA", 0, 1)
        path = os.path.join(OUT_DIR, "%s-%s.png" % (lang, name))
        img.convert("RGB").save(path, "PNG")
        shots.append(path)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc)
        user32.ReleaseDC(0, hdc_screen)
    except Exception as e:
        print("   shot failed:", e)


# ---------------------------------------------------------------- 找控件
def walk_find(w, text, out):
    try:
        try:
            if str(w.cget("text")).strip() == text:
                out.append(w)
        except Exception:
            pass
        for c in w.winfo_children():
            walk_find(c, text, out)
    except Exception:
        pass


def find_button(w, text):
    found = []
    walk_find(w, text, found)
    return found[0] if found else None


def tops_of(root):
    return [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]


def newest_toplevel(root, known):
    for w in reversed(tops_of(root)):
        if w not in known:
            return w
    return None


# ---------------------------------------------------------------- 走查流程
def run():
    known = set()
    state = {"settings": None, "current": None}
    queue = []

    def later(fn, ms=900):
        queue.append((fn, ms))

    def tick():
        if not queue:
            return finish()
        fn, ms = queue.pop(0)
        try:
            fn()
        except Exception as e:
            print("!! step failed:", e)
        tk._default_root.after(ms, tick)

    def step_main():
        root = tk._default_root
        audit(root, "main")
        shot(root, "main")
        btn = find_button(root, app.tr_text("设置…"))
        if btn is None:
            print("!! 找不到「设置…」按钮")
            return finish()
        btn.invoke()
        later(step_settings, 1400)

    def step_settings():
        root = tk._default_root
        win = newest_toplevel(root, known)
        state["settings"] = win
        if win is not None:
            known.add(win)
        if win is None:
            return finish()
        win.update_idletasks()
        audit(win, "settings")
        shot(win, "settings")
        try:
            nb = next(c for c in win.winfo_children() if isinstance(c, ttk.Notebook))
            for i in range(len(nb.tabs())):
                nb.select(i)
                win.update()
                time.sleep(0.12)
                shot(win, "settings-tab%d" % i)
            nb.select(0)
        except Exception as e:
            print("   tabs:", e)
        # 依次打开子窗口看一遍
        for label, name in (("云端接口分配…", "cloud-api"),
                            ("填写识别接口…", "cloud-asr"),
                            ("算力分配…", "compute"),
                            ("模型管理…", "models")):
            btn = find_button(win, app.tr_text(label))
            if btn is None and label == "云端接口分配…":
                btn = find_button(win, app.tr_text("云端接口分配…"))
            if btn is not None:
                later(lambda b=btn, n=name: open_dialog(b, n), 1000)
        later(finish, 1200)

    def open_dialog(btn, name):
        root = tk._default_root
        btn.invoke()
        root.update()
        x = newest_toplevel(root, known)
        if x is None:
            audit(root, name, "（没弹出新窗口）")
            return
        known.add(x)
        x.update_idletasks()
        audit(x, name)
        shot(x, name)
        try:
            x.destroy()
        except Exception:
            pass

    def finish():
        root = tk._default_root
        try:
            for w in tops_of(root):
                w.destroy()
        except Exception:
            pass
        try:
            root.destroy()
        except Exception:
            pass

    orig_mainloop = tk.Tk.mainloop

    def patched(self, n=0):
        self.after(2500, step_main)
        self.after(2600, tick)
        orig_mainloop(self, n)

    tk.Tk.mainloop = patched
    app.run_gui()

    report = {"lang": lang, "windows": {}, "counts": {}, "shots": shots}
    for name, rows in untranslated.items():
        report["windows"][name] = sorted(set(("%s: %s" % (c, t)) for c, t in rows))
        report["counts"][name] = len(report["windows"][name])
    path = os.path.join(OUT_DIR, "%s-untranslated.json" % lang)
    with io.open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    print("\n== 汇总 %s ==" % lang)
    for name, n in report["counts"].items():
        print("   %-12s %d" % (name, n))
    print("   报告 -> %s" % path)


if __name__ == "__main__":
    run()
