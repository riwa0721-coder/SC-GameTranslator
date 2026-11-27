# -*- coding: utf-8 -*-
"""一次生成所有目标语言包（英文翻其它语言；繁体中文直接从简体中文转）。

用法：
    python tools/i18n/make_all.py [--only de,ja] [--workers 3] [--force]
"""
import argparse
import io
import json
import os
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TOOL = os.path.join(BASE, "tools", "i18n", "mt_translate.py")
LOCALES = os.path.join(BASE, "locales")

# 与程序里的 UI_LANGUAGES 保持一致（zh-CN 是源语言，不生成）
LANGS = ["zh-TW", "ja", "ko", "es", "pt-BR", "fr", "de", "it", "ru", "uk",
         "pl", "cs", "sk", "hu", "ro", "tr", "el", "nl", "sv", "da", "fi",
         "nb", "vi", "th", "id", "ms", "fil", "hi", "bn", "ta", "ar", "fa",
         "he"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    langs = [c.strip() for c in args.only.split(",") if c.strip()] or LANGS
    for code in langs:
        src = "zh-CN" if code == "zh-TW" else "en"
        dst = os.path.join(LOCALES, code + ".json")
        if os.path.isfile(dst) and not args.force:
            try:
                with io.open(dst, encoding="utf-8") as f:
                    n = len(json.load(f).get("strings") or {})
            except Exception:
                n = 0
            if n >= 900:
                print("== %s 已存在（%d 条），跳过" % (code, n), flush=True)
                continue
        t0 = time.time()
        print("\n===== %s <- %s (%s) =====" % (code, src, time.strftime("%H:%M:%S")),
              flush=True)
        cmd = [sys.executable, TOOL, code, "--source", src,
               "--workers", str(args.workers)]
        if args.force:
            cmd.append("--force")
        rc = subprocess.call(cmd)
        print("== %s 完成，用时 %.0f 秒，返回码 %d" % (code, time.time() - t0, rc),
              flush=True)


if __name__ == "__main__":
    main()
