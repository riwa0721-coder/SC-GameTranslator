# -*- coding: utf-8 -*-
"""修补语言包：缺条目补翻；长句「还是英文」的重翻一遍。

只处理两种情况，避免动到人工校订过的短词：
  1. en.json 里有、语言包里没有（或空值）的条目；
  2. 值仍是英文长句（与英文完全相同、至少两个词、长度 > 12）。

用法：
    python tools/i18n/repair_locales.py            # 全部语言
    python tools/i18n/repair_locales.py hu fil
"""
import io
import json
import os
import re
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(BASE, "tools", "i18n"))
import mt_translate as mt  # noqa: E402

L = os.path.join(BASE, "locales")
WORD = re.compile(r"[A-Za-z]{2,}")


def is_englishy(key, value, en_value):
    if value.strip() != en_value.strip():
        return False
    if len(key) <= 12 or len(WORD.findall(value)) < 2:
        return False
    return True


def main():
    codes = sys.argv[1:] or sorted(
        os.path.splitext(n)[0] for n in os.listdir(L)
        if n.endswith(".json") and n not in ("en.json", "_keys.json", "zh-CN.json"))
    en = json.load(io.open(os.path.join(L, "en.json"), encoding="utf-8"))["strings"]
    for code in codes:
        path = os.path.join(L, code + ".json")
        if not os.path.isfile(path):
            print("%-6s 缺失，跳过" % code)
            continue
        data = json.load(io.open(path, encoding="utf-8"))
        strings = data.get("strings") or {}
        missing = [k for k in en if not strings.get(k)]
        englishy = [k for k, v in strings.items()
                    if k in en and is_englishy(k, v, en[k])]
        todo = missing + [k for k in englishy if k not in missing]
        if not todo:
            print("%-6s 不需要修补" % code)
            continue
        print("%-6s 待修补 %d 条（缺 %d，英文 %d）"
              % (code, len(todo), len(missing), len(englishy)), flush=True)
        items = [(k, en[k]) for k in todo]
        fixed = 0
        for start in range(0, len(items), 25):
            chunk = items[start:start + 25]
            texts = [t for _k, t in chunk]
            got = None
            for attempt in range(3):
                try:
                    got = mt.translate(texts, "en", code)
                    if len(got) == len(texts):
                        break
                    got = None
                except Exception:
                    time.sleep(4)
            if got is None:
                got = [None] * len(texts)
            for (key, src), tr in zip(chunk, got):
                if not tr or not tr.strip() or mt.ph_count(key) != mt.ph_count(tr):
                    continue                # 批量结果占位符坏了，下面逐条再试
                strings[key] = tr
                fixed += 1
            print("    %d/%d" % (min(start + 25, len(items)), len(items)), flush=True)
            time.sleep(1.0)

        # 还没补上的：逐条重试（批量翻译容易把 %s 拆坏，逐条一般没问题）
        for key, src in items:
            if strings.get(key):
                continue
            if "%-50s" in key and strings.get("无法打开"):
                strings[key] = "  %-50s " + strings["无法打开"]
                fixed += 1
                continue
            for attempt in range(3):
                one = mt.translate_one(src, "en", code)
                if one and mt.ph_count(key) == mt.ph_count(one):
                    strings[key] = one
                    fixed += 1
                    break
                time.sleep(2)
        data["strings"] = dict(sorted(strings.items()))
        meta = data.setdefault("_meta", {})
        meta["count"] = len(strings)
        meta["repaired"] = time.strftime("%Y-%m-%d")
        with io.open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        print("%-6s 修补 %d 条 -> 共 %d 条" % (code, fixed, len(strings)))


if __name__ == "__main__":
    main()
