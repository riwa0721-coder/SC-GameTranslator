# -*- coding: utf-8 -*-
"""用批量机器翻译生成语言包（默认从中文原文翻，也可从英文翻其它语言）。

用法：
    python tools/i18n/mt_translate.py en                  # 中文原文 -> 英文
    python tools/i18n/mt_translate.py de --source en      # 英文 -> 德文
    python tools/i18n/mt_translate.py ja --source en --workers 3

说明：
  * 批量走换行分隔（每行一条），字符串内部的换行先换成私用区字符 U+E000，
    回读时再换回来；行数对不上的批次自动退化成逐条翻译。
  * 占位符（%s / %d / %.2f）数量不一致的条目会重试，仍不一致就保留源文并记进
    _meta.untranslated，运行时按模板回退，不会让 % 格式化抛异常。
  * 已有译文默认跳过（可反复跑、断点续传）；--force 全部重翻。
"""
import argparse
import io
import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOCALES = os.path.join(BASE, "locales")
KEYS_FILE = os.path.join(LOCALES, "_keys.json")
SENT = "\ue000"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
ENDPOINT = "https://translate.googleapis.com/translate_a/single"
CLIENTS5 = "https://clients5.google.com/translate_a/t"
PH = re.compile(r"%(?:\([^)]*\))?[-+ #0]*\d*(?:\.\d+)?[hlL]?[diouxXeEfFgGcrsa]")
LOCK = threading.Lock()
STATS = {"ok": 0, "fail": 0, "retry": 0}


def ph_count(s):
    return len([m for m in PH.finditer(s) if m.group(0) != "%%"])


def _join_texts(texts):
    return "\n".join(t.replace("\n", SENT) for t in texts)


def _split_lines(out):
    return [line.replace(SENT, "\n") for line in out.split("\n")]


def _google_a(joined, src, tgt, timeout):
    q = urllib.parse.urlencode({"client": "gtx", "sl": src, "tl": tgt,
                                "dt": "t", "q": joined})
    req = urllib.request.Request(ENDPOINT + "?" + q, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    return "".join(seg[0] for seg in data[0] if seg and seg[0])


def _google_clients5(joined, src, tgt, timeout):
    """备用入口：translate.googleapis.com 被限流（429）时换这个域名，配额是分开的。"""
    q = urllib.parse.urlencode({"client": "dict-chrome-ex", "sl": src,
                                "tl": tgt, "q": joined})
    req = urllib.request.Request(CLIENTS5 + "?" + q, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = json.loads(r.read().decode("utf-8"))
    if isinstance(raw, list):
        if raw and isinstance(raw[0], list):
            return "".join(x[0] for x in raw if x and isinstance(x[0], str))
        if raw and isinstance(raw[0], str):
            return "\n".join(raw)
    raise RuntimeError("unexpected clients5 response")


def translate(texts, src, tgt, timeout=30):
    joined = _join_texts(texts)
    try:
        return _split_lines(_google_a(joined, src, tgt, timeout))
    except urllib.error.HTTPError as e:
        if e.code not in (429, 500, 502, 503, 504):
            raise
    except Exception:
        pass
    return _split_lines(_google_clients5(joined, src, tgt, timeout))


def translate_one(text, src, tgt):
    for attempt in range(4):
        try:
            res = translate([text], src, tgt)
            if len(res) == 1 and res[0].strip():
                return res[0]
        except Exception:
            pass
        time.sleep(1.2 * (attempt + 1))
    return None


def translate_batch(items, src, tgt, batch_size=20):
    """items: [(key, text)] -> {key: translated}

    遇到 429/503 不立刻退化成逐条（那样请求数会翻几十倍，越限越死），
    而是等一会儿整批重试；确实拿不到就先留空，之后用 repair 脚本补。
    """
    out = {}
    for start in range(0, len(items), batch_size):
        chunk = items[start:start + batch_size]
        texts = [t for _k, t in chunk]
        got = None
        rate_limited = False
        for attempt in range(4):
            try:
                got = translate(texts, src, tgt)
                if len(got) == len(texts):
                    break
                got = None
            except urllib.error.HTTPError as e:
                if e.code in (429, 503):
                    rate_limited = True
                    time.sleep(25 + 15 * attempt)
                else:
                    time.sleep(3)
            except Exception:
                time.sleep(3)
        if got is None and not rate_limited:
            # 长度对不上（不是限流）：退化成逐条，保证行数正确
            for key, text in chunk:
                one = translate_one(text, src, tgt)
                if one:
                    out[key] = one
                else:
                    with LOCK:
                        STATS["fail"] += 1
        elif got is not None:
            for (key, text), tr in zip(chunk, got):
                out[key] = tr
        else:
            with LOCK:
                STATS["fail"] += len(chunk)
        with LOCK:
            STATS["ok"] += len(chunk)
        print("    %d/%d" % (min(start + batch_size, len(items)), len(items)),
              flush=True)
        time.sleep(1.2)
    return out


def load_keys():
    with io.open(KEYS_FILE, encoding="utf-8") as f:
        data = json.load(f)
    return list(data["strings"].keys())


def load_locale(code):
    path = os.path.join(LOCALES, code + ".json")
    if not os.path.isfile(path):
        return {}
    try:
        with io.open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data.get("strings") or {}
    except Exception:
        return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("target")
    ap.add_argument("--source", default="zh-CN")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--batch", type=int, default=30)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    tgt = args.target
    src = args.source
    if src == "zh-CN":
        keys = load_keys()
        src_map = {k: k for k in keys}
    else:
        src_map = load_locale(src)
        if not src_map:
            sys.exit("源语言包不存在或为空：%s" % src)

    old = load_locale(tgt)
    todo = []
    for key, text in src_map.items():
        if not args.force and old.get(key):
            continue
        todo.append((key, text))
    if args.limit:
        todo = todo[:args.limit]
    print("语言 %s：共 %d 条，待翻 %d 条（已有 %d）"
          % (tgt, len(src_map), len(todo), len(src_map) - len(todo)))

    result = dict(old)
    if todo:
        # 分片并发
        n = max(1, args.workers)
        size = int(math.ceil(len(todo) / float(n)))
        chunks = [todo[i:i + size] for i in range(0, len(todo), size)]
        with ThreadPoolExecutor(max_workers=n) as pool:
            futures = [pool.submit(translate_batch, c, src, tgt, args.batch)
                       for c in chunks]
            for fut in as_completed(futures):
                result.update(fut.result())

    # 校验占位符；不一致的记下来，运行时自动回退
    bad = []
    for key, text in src_map.items():
        tr = result.get(key)
        if not tr:
            continue
        if ph_count(key) != ph_count(tr):
            bad.append(key)
            one = translate_one(text, src, tgt)
            if one and ph_count(key) == ph_count(one):
                result[key] = one
            else:
                result.pop(key, None)

    meta = {
        "code": tgt,
        "name": tgt,
        "source": src,
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(result),
        "engine": "Google Translate (batched)",
        "untranslated": sorted(set(bad)),
    }
    path = os.path.join(LOCALES, tgt + ".json")
    with io.open(path, "w", encoding="utf-8") as f:
        json.dump({"_meta": meta, "strings": dict(sorted(result.items()))},
                  f, ensure_ascii=False, indent=1)
    print("写出 %s：%d 条（占位符异常 %d 条）" % (path, len(result), len(bad)))
    print("统计：%s" % STATS)


if __name__ == "__main__":
    main()
