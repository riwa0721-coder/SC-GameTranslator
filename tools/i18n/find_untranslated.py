# -*- coding: utf-8 -*-
"""找「译文其实还是英文」的条目：非拉丁文字的语言里，长句却一个目标文字都没有。"""
import io
import json
import os
import re
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
L = os.path.join(BASE, "locales")
SCRIPTS = {
    "ru": r"[\u0400-\u04FF]", "uk": r"[\u0400-\u04FF]", "bg": r"[\u0400-\u04FF]",
    "el": r"[\u0370-\u03FF]", "ar": r"[\u0600-\u06FF]", "fa": r"[\u0600-\u06FF]",
    "he": r"[\u0590-\u05FF]", "hi": r"[\u0900-\u097F]", "bn": r"[\u0980-\u09FF]",
    "ta": r"[\u0B80-\u0BFF]", "th": r"[\u0E00-\u0E7F]",
    "ja": r"[\u3040-\u30FF\u4E00-\u9FFF]", "ko": r"[\uAC00-\uD7AF]",
    "zh-TW": r"[\u4E00-\u9FFF]", "zh-CN": r"[\u4E00-\u9FFF]",
}
LATIN_WORD = re.compile(r"[A-Za-z]{3,}")


def main():
    codes = sys.argv[1:] or sorted(SCRIPTS)
    total = 0
    for code in codes:
        path = os.path.join(L, code + ".json")
        if not os.path.isfile(path):
            continue
        strings = json.load(io.open(path, encoding="utf-8"))["strings"]
        script = re.compile(SCRIPTS[code])
        bad = []
        for key, val in strings.items():
            if len(val) < 12 or not LATIN_WORD.search(val):
                continue
            if script.search(val):
                continue
            # 纯技术串（路径/模型名/URL）不算
            if re.fullmatch(r"[\sA-Za-z0-9_./:()\[\]{}<>%,·+\-–—\"'`~!?*#@&=|\\^$]+", val):
                continue
            bad.append((key, val))
        total += len(bad)
        print("%-8s 疑似英文残留 %d 条" % (code, len(bad)))
        for k, v in bad[:6]:
            print("    %-38s => %s" % (k.replace("\n", " ")[:38],
                                       v.replace("\n", " ")[:70]))
    print("合计", total)


if __name__ == "__main__":
    main()
