# -*- coding: utf-8 -*-
"""把机翻英文 + 人工校订合并成最终 locales/en.json。

流程：
  1) 以 _keys.json 的中文原文为准；
  2) 有 _en_overrides*.json 的条目用人工英文；
  3) 其余用机翻，再过一遍术语替换（VRAM/GPU/OCR/listening…）；
  4) 报告：覆盖不到的中文、术语残留、override 里对不上的键。
"""
import io
import json
import os
import re
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOCALES = os.path.join(BASE, "locales")
CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")

# 机翻常见的说法 -> 统一术语（按顺序替换，注意大小写）
TERMS = [
    ("video memory/memory", "VRAM/RAM"),
    ("Video memory/memory", "VRAM/RAM"),
    ("video memory", "VRAM"),
    ("Video memory", "VRAM"),
    ("graphics memory", "VRAM"),
    ("Graphics memory", "VRAM"),
    ("graphics card runtime library", "GPU runtime"),
    ("Graphics card runtime library", "GPU runtime"),
    ("graphics card", "GPU"),
    ("Graphics card", "GPU"),
    ("video card", "GPU"),
    ("Video card", "GPU"),
    ("computing power", "compute"),
    ("Computing power", "Compute"),
    ("operation method", "compute mode"),
    ("Operation method", "Compute mode"),
    ("operation mode", "compute mode"),
    ("Operation mode", "Compute mode"),
    ("calculation mode", "compute mode"),
    ("word retrieval", "OCR"),
    ("Word retrieval", "OCR"),
    ("word extraction", "OCR"),
    ("Word extraction", "OCR"),
    ("word picking", "OCR"),
    ("Word picking", "OCR"),
    ("word acquisition", "OCR"),
    ("Word acquisition", "OCR"),
    ("word capture", "OCR"),
    ("Word capture", "OCR"),
    ("Model management", "Model manager"),
    ("model management", "model manager"),
    ("closed captions", "subtitles"),
    ("Closed captions", "Subtitles"),
    ("Bailian", "DashScope"),
    ("warehouse name", "repository name"),
    ("Warehouse name", "Repository name"),
    ("warehouse", "repository"),
    ("Warehouse", "Repository"),
    ("Catalog/", "Folder / "),
    ("identification interface", "ASR endpoint"),
    ("Identification interface", "ASR endpoint"),
    ("recognition interface", "ASR endpoint"),
    ("identification key", "API key"),
    ("Identification key", "API key"),
    ("tiers of graphics", "layers on GPU"),
    ("pre-occupied", "reserved"),
    ("Pre-occupied", "Reserved"),
    ("pre-occupancy", "reservation"),
    ("Pre-occupancy", "Reservation"),
    ("Pre-occupation", "Reservation"),
    ("pre-occupation", "reservation"),
    ("Turn on monitoring", "Start listening"),
    ("turn on monitoring", "start listening"),
    ("start monitoring", "start listening"),
    ("Stop monitoring", "Stop listening"),
    ("stop monitoring", "stop listening"),
    ("when monitoring", "while listening"),
    ("while monitoring", "while listening"),
    ("Monitoring", "Listening"),
    ("monitoring", "listening"),
    ("sound source", "audio source"),
    ("Sound source", "Audio source"),
    ("sound channel", "audio channel"),
    ("Sound channel", "Audio channel"),
    ("human voice", "speech"),
    ("Human voice", "Speech"),
    ("subtitle interface: pure", "subtitle view: clean"),
    ("Subtitle interface: pure", "Subtitle view: clean"),
    ("subtitle interface: complete", "subtitle view: full"),
    ("Subtitle interface: complete", "Subtitle view: full"),
    ("word window", "OCR box"),
    ("Word window", "OCR box"),
    ("retrieve words", "run OCR"),
    ("Retrieve words", "Run OCR"),
    ("Get word", "OCR"),
    ("no sound", "no signal"),
    ("No sound", "No signal"),
    ("standby", "idle"),
    ("Standby", "Idle"),
    ("quantized version", "quantized model"),
    ("half files", "partial files"),
    ("half-finished files", "partial files"),
    ("sentences while speaking", "words while speaking"),
    ("as-is", "as is"),
    # 日志里的常见机翻腔
    ("Cloud identification", "Cloud ASR"),
    ("cloud identification", "cloud ASR"),
    ("Cloud recognition", "Cloud ASR"),
    ("cloud recognition", "cloud ASR"),
    ("identification interface", "ASR endpoint"),
    ("frame-select words", "select a region for OCR"),
    ("frame selection", "region selection"),
    ("cannot frame-select", "cannot select a region for OCR"),
    ("Dedicated", "Own key"),
    ("please change to the next one", "trying the next mirror"),
    ("change a recognition model", "switch to another ASR model"),
    ("recognition model", "ASR model"),
    ("Recognition model", "ASR model"),
    ("The last screen OCR was still being recognized, please wait a moment...",
     "Previous OCR is still running — please wait…"),
    ("%d words · CPU", "%d characters · CPU"),
    ("the OCR window", "the OCR box"),
    ("The OCR window", "The OCR box"),
    ("screenshot and cannot", "screenshot; cannot"),
    ("The memory usage is", "Memory usage is"),
    ("it needs to route the physical microphone", "it needs the physical microphone routed into it"),
]

# 首字母大写的短标签（机翻常常给全小写）
CAP_SOURCES = {}


def apply_terms(value):
    for a, b in TERMS:
        value = value.replace(a, b)
    return value


def load(path, default=None):
    if not os.path.isfile(path):
        return default
    with io.open(path, encoding="utf-8") as f:
        return json.load(f)


def main():
    keys = load(os.path.join(LOCALES, "_keys.json"))["strings"]
    mt = load(os.path.join(LOCALES, "en.json")).get("strings", {})
    overrides = {}
    for name in sorted(os.listdir(os.path.join(BASE, "tools", "i18n"))):
        if name.startswith("en_overrides") and name.endswith(".json"):
            part = load(os.path.join(BASE, "tools", "i18n", name))
            if isinstance(part, dict) and isinstance(part.get("strings"), dict):
                overrides.update(part["strings"])
    overrides.pop("_comment", None)

    unknown = [k for k in overrides if k not in keys]
    if unknown:
        print("!! override 里有 %d 条对不上源文案：" % len(unknown))
        for k in unknown[:30]:
            print("   ", k.replace("\n", "\\n")[:80])

    final = {}
    used_override = 0
    for key in keys:
        if key in overrides:
            final[key] = overrides[key]
            used_override += 1
        else:
            value = mt.get(key) or key
            final[key] = apply_terms(value)

    # 语言名等短条目：机翻小写开头时补大写
    for key, value in list(final.items()):
        if key in overrides or not value:
            continue
        if len(key) <= 6 and value[:1].islower() and not value.startswith(("（", "(", "%")):
            final[key] = value[:1].upper() + value[1:]

    remain_cjk = [(k, v) for k, v in final.items() if CJK.search(v)]
    identical = [k for k, v in final.items() if k == v]
    print("总条数 %d；人工 %d，机翻 %d" % (len(final), used_override,
                                          len(final) - used_override))
    print("仍含中文 %d 条；未译（值=键）%d 条" % (len(remain_cjk), len(identical)))
    for k, v in remain_cjk[:20]:
        print("   ", k.replace("\n", "\\n")[:60], "->", v.replace("\n", "\\n")[:60])

    meta = {
        "code": "en",
        "name": "English",
        "source": "zh-CN",
        "generated": __import__("time").strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(final),
        "note": "UI strings hand-reviewed; log strings machine-translated with a glossary.",
    }
    path = os.path.join(LOCALES, "en.json")
    with io.open(path, "w", encoding="utf-8") as f:
        json.dump({"_meta": meta, "strings": dict(sorted(final.items()))},
                  f, ensure_ascii=False, indent=1)
    print("写出", path)


if __name__ == "__main__":
    main()
