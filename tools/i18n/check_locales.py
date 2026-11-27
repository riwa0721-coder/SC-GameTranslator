# -*- coding: utf-8 -*-
"""语言包体检：覆盖率、缺条目、占位符、疑似没翻（和英文一模一样）。"""
import io
import json
import os
import re
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
L = os.path.join(BASE, "locales")
PH = re.compile(r"%(?:\([^)]*\))?[-+ #0]*\d*(?:\.\d+)?[hlL]?[diouxXeEfFgGcrsa]")
en = json.load(io.open(os.path.join(L, "en.json"), encoding="utf-8"))["strings"]
codes = sys.argv[1:] or sorted(
    os.path.splitext(n)[0] for n in os.listdir(L)
    if n.endswith(".json") and n not in ("en.json", "_keys.json"))
for code in codes:
    p = os.path.join(L, code + ".json")
    if not os.path.isfile(p):
        print("%-8s 缺失" % code)
        continue
    strings = json.load(io.open(p, encoding="utf-8"))["strings"]
    missing = [k for k in en if k not in strings or not strings.get(k)]
    badph = [k for k in strings if len(PH.findall(k)) != len(PH.findall(strings[k]))]
    same = [k for k in strings if strings[k].strip() == en[k].strip() and k not in ("CPU", "GPU")]
    print("%-8s %4d 条  缺 %3d  占位符异常 %2d  与英文相同 %3d"
          % (code, len(strings), len(missing), len(badph), len(same)))
    for k in missing[:5]:
        print("    缺:", k.replace("\n", "\\n")[:70])
