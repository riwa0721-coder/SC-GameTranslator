# -*- coding: utf-8 -*-
"""把人工校订（tools/i18n/locale_overrides/<语言>.json）合并进 locales/<语言>.json。

用法：python tools/i18n/apply_locale_overrides.py [de ja ...]
"""
import io
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOCALES = os.path.join(BASE, "locales")
OVR = os.path.join(BASE, "tools", "i18n", "locale_overrides")


def load(path):
    with io.open(path, encoding="utf-8") as f:
        return json.load(f)


def main():
    codes = sys.argv[1:] or sorted(
        os.path.splitext(n)[0] for n in os.listdir(OVR) if n.endswith(".json"))
    en_keys = set()
    en_path = os.path.join(LOCALES, "en.json")
    if os.path.isfile(en_path):
        en_keys = set(load(en_path).get("strings") or {})
    for code in codes:
        ovr_path = os.path.join(OVR, code + ".json")
        if not os.path.isfile(ovr_path):
            print("!! 没有校订文件：%s" % ovr_path)
            continue
        ovr = load(ovr_path).get("strings") or {}
        dst = os.path.join(LOCALES, code + ".json")
        if not os.path.isfile(dst):
            print("!! 语言包还不存在，跳过：%s" % dst)
            continue
        data = load(dst)
        strings = data.get("strings") or {}
        bad = [k for k in ovr if k not in strings and k not in en_keys]
        added = 0
        for key, val in ovr.items():
            if key in strings:
                strings[key] = val
            elif key in en_keys:
                strings[key] = val      # 机翻阶段漏掉的条目，用校订补上
                added += 1
        data["strings"] = dict(sorted(strings.items()))
        meta = data.setdefault("_meta", {})
        meta["count"] = len(strings)
        meta["reviewed"] = time.strftime("%Y-%m-%d")
        with io.open(dst, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        print("%-8s 校订 %3d 条（新增 %d）-> %d 条总；对不上的键 %d 个"
              % (code, len(ovr), added, len(strings), len(bad)))
        for k in bad[:8]:
            print("    ?", k.replace("\n", "\\n")[:70])


if __name__ == "__main__":
    main()
