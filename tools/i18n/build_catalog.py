# -*- coding: utf-8 -*-
"""从主程序里抽出所有可能需要翻译的中文文案，生成 locales/_keys.json。

判定规则（宁可多收，漏收会显示成中文）：
  * 收：含中文的字符串常量，且不是文档字符串、不是 print（开发者自检输出）、
        不是给 LLM 的提示词、不是做逻辑判断用的子串/比较。
  * 收：带 %s / %d 的格式模板（原文保留占位符，翻译后按整句匹配回填）。
  * 不收：注释、docstring、prompt 模板（{text}/{tgt_name} 这类）。

用法：
    python tools/i18n/build_catalog.py          # 生成 locales/_keys.json
"""
import ast
import collections
import io
import json
import os
import re
import time

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SRC = os.path.join(BASE, "SC-GameTranslator.pyw")
OUT = os.path.join(BASE, "locales", "_keys.json")
CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")

# 给大模型的提示词：翻了会改变模型行为，绝不能进语言包
PROMPT_HINTS = ("将以下文本翻译为", "你是游戏", "只输出译文，不要解释",
                "Output only the translation")
# 自检/演示用的日文样例（源码里只出现在测试数据里）
KANA = re.compile(r"[\u3040-\u30ff]")
# 这些函数体里的字符串是提示词/协议细节，不是界面文案
SKIP_FUNCS = {"_translate_cloud", "_fill_prompt", "_translate_gguf",
              "_translate_hymt3", "_translate_nllb", "_translate_argos",
              "_parse_gpu_memory", "_gguf_read", "_gguf_str"}
# 比较/判断里出现的中文不是界面文案（例如 engine_id_from_text 里的 "混元"）
LOGIC_NODES = (ast.Compare, ast.If, ast.IfExp)


class Collector(ast.NodeVisitor):
    def __init__(self):
        self.stack = []
        self.items = []
        self.docstrings = set()

    def visit_Module(self, node):
        self._mark_docstring(node)
        self.generic_visit(node)

    def visit_ClassDef(self, node):
        self._mark_docstring(node)
        self.generic_visit(node)

    def visit_FunctionDef(self, node):
        self._mark_docstring(node)
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def _mark_docstring(self, node):
        body = getattr(node, "body", None) or []
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            self.docstrings.add(id(body[0].value))

    def generic_visit(self, node):
        self.stack.append(node)
        super().generic_visit(node)
        self.stack.pop()

    def visit_Constant(self, node):
        if isinstance(node.value, str) and CJK.search(node.value):
            if id(node) not in self.docstrings:
                self.items.append((node, list(self.stack)))
        self.generic_visit(node)


def call_name(node):
    f = node.func
    parts = []
    while isinstance(f, ast.Attribute):
        parts.append(f.attr)
        f = f.value
    if isinstance(f, ast.Name):
        parts.append(f.id)
    return ".".join(reversed(parts))


def enclosing_call(chain):
    for node in reversed(chain):
        if isinstance(node, ast.Call):
            return call_name(node), node.lineno
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return "<" + getattr(node, "name", "?") + ">", node.lineno
    return "", 0


def enclosing_func(chain):
    for node in reversed(chain):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return node.name
    return ""


def is_logic_string(chain):
    """这个字符串是不是只在做比较/子串判断。"""
    for i, node in enumerate(chain):
        if isinstance(node, ast.Compare):
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ("startswith", "endswith", "find", "count"):
                return True
        if isinstance(node, ast.BoolOp):
            continue
    return False


def main():
    src = io.open(SRC, encoding="utf-8").read()
    tree = ast.parse(src)
    c = Collector()
    c.visit(tree)
    found = collections.OrderedDict()
    skipped = collections.Counter()
    for node, chain in c.items:
        val = node.value
        func = enclosing_func(chain)
        ctx, line = enclosing_call(chain)
        if any(h in val for h in PROMPT_HINTS):
            skipped["prompt"] += 1
            continue
        if KANA.search(val):
            skipped["kana"] += 1
            continue
        if func in SKIP_FUNCS:
            skipped["prompt_func"] += 1
            continue
        if ctx.split(".")[0].strip() == "print":
            skipped["print"] += 1
            continue
        if is_logic_string(chain):
            skipped["logic"] += 1
            continue
        if not val.strip():
            skipped["blank"] += 1
            continue
        found.setdefault(val, {"lines": [], "ctx": [], "file": os.path.basename(SRC)})
        if line not in found[val]["lines"]:
            found[val]["lines"].append(line)
        if ctx and ctx not in found[val]["ctx"]:
            found[val]["ctx"].append(ctx)

    data = {
        "_meta": {"source": "zh-CN", "file": os.path.basename(SRC),
                  "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
                  "count": len(found)},
        "strings": found,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with io.open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)

    print("扫描到候选文案：%d 条" % len(found))
    print("跳过：%s" % dict(skipped))
    print("输出：%s" % OUT)
    # 分类统计，便于判断翻译工作量
    buckets = collections.Counter()
    chars = collections.Counter()
    for val, meta in found.items():
        kind = "log" if any(x in ("log", "self.log", "print") for x in meta["ctx"]) else \
               ("widget" if meta["ctx"] else "other")
        for x in meta["ctx"]:
            if x in ("log", "self.log"):
                kind = "log"
            elif x.startswith(("tk.", "ttk.", "messagebox", "filedialog")) and kind != "log":
                kind = "widget"
            elif x in ("T", "tr_text") or x.startswith(("add_", "new_tab")):
                kind = "ui_helper"
        buckets[kind] += 1
        chars[kind] += len(val)
    for k, n in buckets.most_common():
        print("  %-10s %4d 条, %6d 字符" % (k, n, chars[k]))


if __name__ == "__main__":
    main()
