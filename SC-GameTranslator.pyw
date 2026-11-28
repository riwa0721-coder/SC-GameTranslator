# -*- coding: utf-8 -*-
"""SC-GameTranslator · 游戏语音实时翻译（离线可用）

流程：捕获游戏/语音聊天声音 → 英文语音识别 → 中文字幕 → 桌面悬浮窗显示

用法：
    双击 启动.bat
    或：python SC-GameTranslator.pyw
    模型增删：「设置… → 工具」里的「模型管理…」（可装/卸识别模型、翻译模型，也能加自己的模型）
屏幕取词：
    黄色取词框对准游戏文字，Ctrl+F12 取词；Ctrl+Shift+F12 全屏拉框。
    默认用本地 PP-OCRv5（更准，约 22MB），可在「设置…」切到 Windows OCR。
云端识别：
    「识别模型」可选「云端识别 Qwen3-ASR-Flash」，点「设置… → 云端接口 → 填写识别接口…」填地址/模型/Key；
    识别和翻译两条链路可以自由组合（云端识别 + 本地/云端翻译都行）。
自检：
    python SC-GameTranslator.pyw --selftest        # 引擎与音频通道自检
    python SC-GameTranslator.pyw --selftest-hymt3  # 混元MT3 本地翻译自检
    python SC-GameTranslator.pyw --selftest-models # 模型清单/占用/翻译方式自检
    python SC-GameTranslator.pyw --selftest-i18n   # 界面语言包自检（覆盖率/占位符）
    python SC-GameTranslator.pyw --selftest-gpu    # 显卡/算力自检（CPU vs 显卡实测）
    python SC-GameTranslator.pyw --install-gpu-runtime  # 下载显卡运行库（约 715MB）
    python SC-GameTranslator.pyw --selftest-lid 1.wav 2.wav   # 语种识别自检
    python SC-GameTranslator.pyw --selftest-ocr [图片]        # 屏幕取词 OCR 自检
    python SC-GameTranslator.pyw --selftest-cloud-asr 1.wav   # 云端识别自检
    python SC-GameTranslator.pyw --selftest-gui    # 界面自检

界面语言：
    默认跟随 Windows 显示语言，可在「设置… → 界面」里手动指定（保存后界面立即重建）。
    翻译表是 locales/<语言代码>.json，缺条目自动回退英文、再回退中文；
    自检命令：--selftest-i18n；走查工具：tools/i18n/gui_audit.py <语言代码> --shots
    调试时可用环境变量 SC_UI_LANG=de 强制某个语言，不动 config.json。

算力：
    主界面「运算方式」可选 自动 / 仅 CPU / 仅显卡 / CPU+显卡同时；
    「设置… → 工具」里的「算力分配…」能细化到每个阶段（识别/翻译/语种识别）用哪，并调节显存上限、
    显存预占用、给游戏留的显存、CPU 线程、内存上限/预占用。
"""

# 版本信息：发布新版本时同步更新这里的版本号
APP_NAME = "SC-GameTranslator"
APP_VERSION = "0.2.0"

import json
import hashlib
import os
import queue
import re
import shutil
import ssl
import stat
import subprocess
import sys
import ctypes
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(BASE, "libs"))
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
# 所有第三方数据目录都收在本项目内，避免污染系统目录
os.environ.setdefault("XDG_DATA_HOME", os.path.join(BASE, "appdata"))
os.environ.setdefault("XDG_CONFIG_HOME", os.path.join(BASE, "appdata"))
os.environ.setdefault("XDG_CACHE_HOME", os.path.join(BASE, "appdata"))
os.environ.setdefault("HF_HOME", os.path.join(BASE, ".hfhome"))
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
# 代理环境常要额外信任根证书：SC_CA_BUNDLE 一处设置，顺带喂给 requests / OpenSSL / curl。
# （自己实现的下载走 _urlopen，见下面「HTTPS 证书兜底」）
_CA_ENV = os.environ.get("SC_CA_BUNDLE")
if _CA_ENV and os.path.isfile(_CA_ENV):
    _CA_ENV = os.path.abspath(_CA_ENV)
    os.environ.setdefault("REQUESTS_CA_BUNDLE", _CA_ENV)
    os.environ.setdefault("SSL_CERT_FILE", _CA_ENV)
    os.environ.setdefault("CURL_CA_BUNDLE", _CA_ENV)

import numpy as np

SAMPLE_RATE = 16000
BLOCK = 1600            # 100ms
PREROLL_BLOCKS = 5      # 500ms 预录，避免吞字（游戏喊话开头常很轻）
SILENCE_MS_END = 380    # 停顿多久判定一句话结束（太长会把一句话切碎）
MIN_SPEECH_MS = 220     # 太短的片段才丢弃（220ms 已能识别 "A site" 这类短喊话）
MAX_SPEECH_MS = 8000    # 一句话最长切分，保证字幕持续滚动

CONFIG_PATH = os.path.join(BASE, "config.json")
MODELS_DIR = os.path.join(BASE, "models")

# ---- 下载中断与进度 ---------------------------------------------------------
# 全局取消标志：模型下载时用户点「取消下载」就置位，_download_file 在下一个
# 数据块处退出并删掉 .part 半截文件。用计数器判断"当前有没有下载在跑"，
# 这样界面能决定要不要显示取消按钮，也能让卸载操作先等下载真正停下。
_DOWNLOAD_CANCEL = threading.Event()
_DOWNLOAD_STATE = {"active": 0}
_DOWNLOAD_LOCK = threading.Lock()


class DownloadCancelled(Exception):
    """用户主动取消下载（不是错误，界面里按"已取消"处理）。"""


def download_active():
    with _DOWNLOAD_LOCK:
        return _DOWNLOAD_STATE["active"] > 0


def cancel_downloads():
    """请求取消进行中的下载；没有下载在跑时什么也不做。"""
    with _DOWNLOAD_LOCK:
        if _DOWNLOAD_STATE["active"] > 0:
            _DOWNLOAD_CANCEL.set()


def wait_downloads(timeout=10.0):
    """等所有下载退出（给卸载/退出程序用），返回是否已全部停下。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not download_active():
            return True
        time.sleep(0.1)
    return not download_active()


def _download_begin():
    with _DOWNLOAD_LOCK:
        # 从"零个下载"起步时清掉上次的取消标记，避免误伤新任务
        if _DOWNLOAD_STATE["active"] == 0:
            _DOWNLOAD_CANCEL.clear()
        _DOWNLOAD_STATE["active"] += 1


def _download_end():
    with _DOWNLOAD_LOCK:
        _DOWNLOAD_STATE["active"] = max(0, _DOWNLOAD_STATE["active"] - 1)
        if _DOWNLOAD_STATE["active"] == 0:
            _DOWNLOAD_CANCEL.clear()


def _fmt_speed(bytes_per_sec):
    if bytes_per_sec >= 1048576:
        return "%.1f MB/s" % (bytes_per_sec / 1048576)
    return "%.0f KB/s" % (bytes_per_sec / 1024)


def _fmt_remain(secs):
    secs = int(max(0, secs))
    if secs >= 3600:
        return tr_text("%d 小时 %d 分") % (secs // 3600, (secs % 3600) // 60)
    if secs >= 60:
        return tr_text("%d 分 %d 秒") % (secs // 60, secs % 60)
    return tr_text("%d 秒") % secs


# ---------------------------------------------------------------- HTTPS 证书兜底
#
# Windows 上 ssl 默认只信系统证书库。虚拟机 / 公司代理做 HTTPS 拦截（自签根证书）、
# 或者系统根证书太旧时，下载模型会报：
#   <urlopen error [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed:
#    unable to get local issuer certificate (_ssl.c:1005)>
# 云端识别/翻译接口也是同样的问题。这里的处理顺序：
#   1) 用 certifi 的 CA 包（libs\certifi 自带，223KB）+ Windows 系统证书库做校验；
#   2) 再加载 SC_CA_BUNDLE 指向的证书（把代理的根证书导出成 .pem 指向它，就能保持严格校验）；
#   3) 仍然失败时，临时跳过校验把文件下完，并提示一次怎么恢复严格校验。
# 环境变量：
#   SC_CA_BUNDLE=C:\path\ca.pem   追加信任这个 CA（推荐，保持严格校验）
#   SC_SSL_STRICT=1               禁止第 3 步：证书不对就直接失败，不跳过校验
#   SC_SSL_NO_VERIFY=1            一上来就不校验（不推荐，只用于临时排障）
_SSL_CTX_CACHE = {}
_SSL_WARNED = set()


def _ssl_ca_files():
    """收集可用的 CA 证书文件（SC_CA_BUNDLE、certifi、libs 里的 cacert.pem）。"""
    cands = []
    env_ca = os.environ.get("SC_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE")
    if env_ca:
        cands.append(env_ca)
    try:
        import certifi

        cands.append(certifi.where())
    except Exception:
        pass
    cands.append(os.path.join(BASE, "libs", "certifi", "cacert.pem"))
    out, seen = [], set()
    for p in cands:
        if not p:
            continue
        p = os.path.abspath(p)
        if p in seen:
            continue
        seen.add(p)
        if os.path.isfile(p):
            out.append(p)
    return out


def _ssl_context(insecure=False):
    """证书校验用的 SSLContext（缓存），insecure=True 时返回不校验的上下文。"""
    key = "insecure" if insecure else "verify"
    ctx = _SSL_CTX_CACHE.get(key)
    if ctx is not None:
        return ctx
    if insecure:
        ctx = ssl._create_unverified_context()
    else:
        ctx = ssl.create_default_context()
        try:
            ctx.load_default_certs()          # Windows 系统证书库
        except Exception:
            pass
        for cafile in _ssl_ca_files():
            try:
                ctx.load_verify_locations(cafile=cafile)
            except Exception:
                pass
        env_ca = os.environ.get("SC_CA_BUNDLE")
        if env_ca and not os.path.isfile(env_ca) and "ca_missing" not in _SSL_WARNED:
            _SSL_WARNED.add("ca_missing")
            print("[警告] SC_CA_BUNDLE 指向的文件不存在：%s" % env_ca)
    _SSL_CTX_CACHE[key] = ctx
    return ctx


def _is_cert_error(exc):
    """判断异常链里是否有证书校验失败（urlopen 常把它包在 URLError.reason 里）。"""
    cur, seen = exc, set()
    for _ in range(8):
        if cur is None:
            return False
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        text = str(cur)
        if "CERTIFICATE_VERIFY_FAILED" in text or "certificate verify failed" in text:
            return True
        if text in seen:
            return False
        seen.add(text)
        cur = (getattr(cur, "reason", None) or getattr(cur, "__cause__", None)
               or getattr(cur, "__context__", None))
    return False


def _ssl_hint():
    return ("HTTPS 证书校验失败：多半是虚拟机/公司代理做了 HTTPS 拦截（根证书不在系统里），"
            "或系统根证书太旧。要严格校验的话，把代理的根证书导出成 .pem，"
            "设环境变量 SC_CA_BUNDLE=该文件路径 后重启程序；设 SC_SSL_STRICT=1 可禁止下面的跳过校验。")


def _urlopen(req, timeout=30, log=None):
    """带证书兜底的 urlopen：严格校验失败时按配置退回「不校验」并提示一次。"""
    say = log or print
    if os.environ.get("SC_SSL_NO_VERIFY", "").strip().lower() in ("1", "true", "yes", "on"):
        return urllib.request.urlopen(req, timeout=timeout,
                                     context=_ssl_context(insecure=True))
    try:
        return urllib.request.urlopen(req, timeout=timeout, context=_ssl_context())
    except Exception as e:
        if not _is_cert_error(e):
            raise
        if os.environ.get("SC_SSL_STRICT", "").strip().lower() in ("1", "true", "yes", "on"):
            raise RuntimeError(_ssl_hint()) from e
        host = ""
        try:
            host = urllib.parse.urlsplit(getattr(req, "full_url", str(req))).netloc
        except Exception:
            pass
        if "fallback" not in _SSL_WARNED:
            _SSL_WARNED.add("fallback")
            say("[警告] %s%s" % (_ssl_hint(), ("（%s）" % host) if host else ""))
            say("        本次已临时跳过证书校验继续下载，不影响功能。")
        return urllib.request.urlopen(req, timeout=timeout,
                                      context=_ssl_context(insecure=True))

MODEL_REPOS = {
    "tiny.en": "Systran/faster-whisper-tiny.en",
    "base.en": "Systran/faster-whisper-base.en",
    "small.en": "Systran/faster-whisper-small.en",
    "medium.en": "Systran/faster-whisper-medium.en",
    # 多语种（带 .en 的是纯英文模型，不带的可识别近百种语言并自动检测语种）
    "tiny": "Systran/faster-whisper-tiny",
    "base": "Systran/faster-whisper-base",
    "small": "Systran/faster-whisper-small",
    "medium": "Systran/faster-whisper-medium",
    "large-v3": "Systran/faster-whisper-large-v3",
}
MODEL_FILES = ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt")

# NLLB-200：覆盖 200 种语言的本地翻译模型（CTranslate2 int8）
NLLB_REPO = "JustFrederik/nllb-200-distilled-600M-ct2-int8"
NLLB_DIR = "nllb200"
NLLB_FILES = ("config.json", "model.bin", "sentencepiece.bpe.model",
              "shared_vocabulary.txt", "special_tokens_map.json", "tokenizer_config.json")

# 腾讯混元 Hy-MT3-1.8B：102 语种翻译模型，本地 GGUF + llama.cpp 推理
HYMT3_DIR = "hy-mt3-1.8b"
HYMT3_GGUF = "Hy-MT3-1.8B-Q4_K_M.gguf"
HYMT3_SOURCES = (
    # 国内直连更快（实测 20+MB/s），失败再退回 hf-mirror
    "https://www.modelscope.cn/models/Tencent-Hunyuan/HY-MT3-1.8B-GGUF/resolve/master/" + HYMT3_GGUF,
    "https://hf-mirror.com/tencent/Hy-MT3-1.8B-GGUF/resolve/main/" + HYMT3_GGUF,
)
LLAMA_DIR = os.path.join(BASE, "tools", "llama.cpp")
LLAMA_SERVER = os.path.join(LLAMA_DIR, "llama-server.exe")
# 显卡版运行时单独放一个目录，CPU 版保持原样：
#   tools/llama.cpp         CPU 版（一直可用，不需要显卡）
#   tools/llama.cpp-cuda    CUDA 版（显卡加速翻译，另带 cuBLAS/cuDART，Whisper 也要用它）
#   tools/llama.cpp-vulkan  Vulkan 版（非 NVIDIA 显卡可选，体积小）
LLAMA_CUDA_DIR = os.path.join(BASE, "tools", "llama.cpp-cuda")
LLAMA_VULKAN_DIR = os.path.join(BASE, "tools", "llama.cpp-vulkan")
LLAMA_RELEASE = "https://github.com/ggml-org/llama.cpp/releases/download/b12728/"
LLAMA_ZIP_URL = LLAMA_RELEASE + "llama-b12728-bin-win-cpu-x64.zip"
LLAMA_CUDA_ZIP_URL = LLAMA_RELEASE + "llama-b12728-bin-win-cuda-12.4-x64.zip"
LLAMA_CUDART_ZIP_URL = LLAMA_RELEASE + "cudart-llama-bin-win-cuda-12.4-x64.zip"
LLAMA_VULKAN_ZIP_URL = LLAMA_RELEASE + "llama-b12728-bin-win-vulkan-x64.zip"

# ---------------------------------------------------------------- 算力（CPU / 显卡）
#
# 运算方式（config["compute"]["mode"]）：
#   auto   自动：有可用显卡就用显卡，没有就 CPU（每个阶段单独回退）
#   cpu    仅 CPU：不碰显卡，完全不占显存
#   gpu    仅显卡：识别、翻译都尽量放显卡；显存不够或运行库缺失时自动回退并写日志
#   hybrid CPU+显卡同时：识别在显卡、翻译在 CPU，两条流水线并行；
#         翻译是 GGUF 时改成「分层卸载」——一部分层放显卡、其余留 CPU，一次推理两边都算
COMPUTE_MODES = ("auto", "cpu", "gpu", "hybrid")
COMPUTE_MODE_LABELS = {
    "auto": "自动（有显卡就用显卡）",
    "cpu": "仅 CPU（不占显存）",
    "gpu": "仅显卡（GPU）",
    "hybrid": "CPU + 显卡 同时",
}
COMPUTE_MODE_BY_LABEL = dict((v, k) for k, v in COMPUTE_MODE_LABELS.items())
# 主界面状态行用的短名（完整标签太长，一行放不下）
COMPUTE_MODE_SHORT = {"auto": "自动", "cpu": "仅 CPU", "gpu": "仅显卡",
                      "hybrid": "CPU + 显卡"}
DEVICE_LABELS = {"auto": "跟随运算方式", "cpu": "CPU", "gpu": "显卡"}
DEVICE_BY_LABEL = dict((v, k) for k, v in DEVICE_LABELS.items())


# 下面几个 *_label / *_from_label 是给下拉框用的：显示名跟着界面语言，
# 但写回配置的永远是稳定代码，不受语言影响。
def compute_mode_label(mode):
    return tr_text(COMPUTE_MODE_LABELS.get(mode, mode))


def compute_mode_from_label(label):
    for mode in COMPUTE_MODES:
        if tr_text(COMPUTE_MODE_LABELS[mode]) == label:
            return mode
    return COMPUTE_MODE_BY_LABEL.get(label, "auto")


def device_label(code):
    return tr_text(DEVICE_LABELS.get(code, code))


def device_from_label(label):
    for code in DEVICE_LABELS:
        if tr_text(DEVICE_LABELS[code]) == label:
            return code
    return DEVICE_BY_LABEL.get(label, "auto")

COMPUTE_STAGES = (("asr", "语音识别"), ("mt", "翻译"), ("lid", "语种识别"))

COMPUTE_DEFAULTS = {
    "mode": "auto",              # 运算方式：见 COMPUTE_MODES
    "gpu_index": 0,              # 用第几张显卡（多卡时）
    "asr_device": "auto",        # 单阶段覆盖：auto / cpu / gpu
    "mt_device": "auto",
    "lid_device": "auto",
    "gpu_mem_limit_mb": 0,       # 本程序显存上限；0 = 自动（空闲显存 − 预留）
    "gpu_keep_free_mb": 768,     # 给游戏/桌面留的显存，不碰
    "gpu_reserve_mb": 0,         # 预占用显存（先占住，免得被别的程序抢走）
    "cpu_threads": 0,            # 0 = 自动（核数 − 2，最多 8）
    "ram_limit_mb": 0,           # 进程内存软上限；0 = 自动
    "ram_reserve_mb": 0,         # 内存预占用
    "llama_backend": "auto",     # auto / cuda / vulkan / cpu
    "mt_parallel": True,         # 混合模式下让翻译和识别真正并行
}

# Qwen3-ASR：阿里通义千问开源语音识别（52 语种 + 22 种中文方言）
QWEN_ASR_MODELS = {
    "qwen3-asr-0.6b": "Qwen/Qwen3-ASR-0.6B-hf",
    "qwen3-asr-1.7b": "Qwen/Qwen3-ASR-1.7B-hf",
}
QWEN_ASR_FILES = ("config.json", "generation_config.json", "model.safetensors",
                  "processor_config.json", "tokenizer.json", "tokenizer_config.json",
                  "chat_template.jinja")
QWEN_ASR_SOURCE = "https://www.modelscope.cn/models/%s/resolve/master/%s"
QWEN_ASR_MIRROR = "https://hf-mirror.com/%s/resolve/main/%s"
QWEN_LANG_NAMES = {
    "Arabic": "ar", "Cantonese": "yue", "Chinese": "zh", "Czech": "cs",
    "Danish": "da", "Dutch": "nl", "English": "en", "Filipino": "tl",
    "Finnish": "fi", "French": "fr", "German": "de", "Greek": "el",
    "Hindi": "hi", "Hungarian": "hu", "Indonesian": "id", "Italian": "it",
    "Japanese": "ja", "Korean": "ko", "Macedonian": "mk", "Malay": "ms",
    "Persian": "fa", "Polish": "pl", "Portuguese": "pt", "Romanian": "ro",
    "Russian": "ru", "Spanish": "es", "Swedish": "sv", "Thai": "th",
    "Turkish": "tr", "Vietnamese": "vi",
}

# 语种识别（LID）：VoxLingua107 ECAPA-TDNN，21M 参数 / 107 语种，纯 CPU 单条 15–40ms。
# Whisper 只在开头 30 秒窗口里猜一次语种，遇到游戏里 1–2 秒的短句经常猜错；
# 猜错后它不会报错，而是“顺着错误语种”写出一段看着像翻译的胡说。所以自动检测
# 模式下先用这个小模型把语种判准，再去解码。
LID_DIR = "langid"
LID_REPO = "christopherthompson81/voxlingua107-lid-onnx"
LID_FILES = ("voxlingua107.onnx", "lang_map.json")
LID_ALIAS = {"iw": "he", "jw": "jv"}   # VoxLingua107 用的是旧版 ISO 代码
LID_MIN_SECONDS = 0.7      # 短于这个时长不判：再短谁都判不准
LID_MAX_SECONDS = 4.0      # 判语种时最多用这么长的音频
LID_MIN_CONF = 0.40        # 低于这个置信度当没判出来
LID_USE_CONF = 0.55        # 置信度够高才敢拿去强制 ASR 的语种
LID_VOTE_DECAY = 0.82      # 每判一次历史票数打折（越近的话越算数）
LID_SWITCH_MARGIN = 1.7    # 换语种要有这么大优势，避免来回跳

# ---------------------------------------------------------------- 翻译方式 / 识别模型清单
#
# 翻译方式在 config 里存稳定的 engine_id（不再靠中文名里有没有“混元”“云端”做判断），
# 这样用户可以自由增删模型而不会把选项弄乱。老配置没有 engine_id 时按下表从旧名字回推。
ENGINE_LOCAL = "local"
ENGINE_HYMT3 = "hymt3"
ENGINE_CLOUD = "cloud"
ENGINE_NONE = "none"
GGUF_ENGINE_PREFIX = "gguf:"       # 用户自己添加的 GGUF 翻译模型：gguf:<自定义 id>

ENGINE_LABELS = {
    ENGINE_LOCAL: "离线翻译（免费·无需密钥）",
    ENGINE_HYMT3: "混元MT3 1.8B（本地·更准）",
    ENGINE_CLOUD: "云端翻译（需密钥）",
    ENGINE_NONE: "只显示原文",
}
ENGINE_ORDER = [ENGINE_LOCAL, ENGINE_HYMT3, ENGINE_CLOUD, ENGINE_NONE]

# Whisper 各尺寸的大致下载体积（MB），只用于界面提示
WHISPER_MB = {"tiny": 75, "tiny.en": 75, "base": 145, "base.en": 145,
              "small": 465, "small.en": 465, "medium": 1500, "medium.en": 1500,
              "large-v3": 3100}
ASR_LABELS = {
    "base": "base（多语种·推荐）",
    "small": "small（多语种·更准）",
    "tiny": "tiny（多语种·最快）",
    "qwen3-asr-0.6b": "Qwen3-ASR-0.6B（多语种·较慢）",
    "qwen3-asr-1.7b": "Qwen3-ASR-1.7B（多语种·更准·很慢）",
    "base.en": "base.en（仅英语）",
    "small.en": "small.en（仅英语·更准）",
    "tiny.en": "tiny.en（仅英语·最快）",
    "medium": "medium（多语种·大模型）",
    "medium.en": "medium.en（仅英语·大模型）",
    "large-v3": "large-v3（多语种·最大最慢）",
}
# 云端识别：阿里云百炼 Qwen3-ASR-Flash（本地 Qwen3-ASR-1.7B 的云端版）
CLOUD_ASR_ID = "cloud-qwen3-asr"
ASR_LABELS[CLOUD_ASR_ID] = "云端识别 Qwen3-ASR-Flash（联网·需密钥）"
# 内置识别模型的排列顺序（模型管理窗口和下拉框都按它排）
ASR_ORDER = [CLOUD_ASR_ID, "base", "small", "tiny", "qwen3-asr-0.6b",
             "qwen3-asr-1.7b", "base.en", "small.en", "tiny.en", "medium",
             "medium.en", "large-v3"]
# 内置里默认不往主界面下拉框塞的大模型：装好才出现，避免下拉框太长
ASR_BIG = {"medium", "medium.en", "large-v3"}

# Whisper 语种代码 -> (中文名, NLLB 语种代码)。NLLB 为 None 表示该语言不支持本地翻译。
LANG_TABLE = {
    "en": ("英语", "eng_Latn"), "zh": ("中文", "zho_Hans"),
    "ja": ("日语", "jpn_Jpan"), "ko": ("韩语", "kor_Hang"),
    "ru": ("俄语", "rus_Cyrl"), "fr": ("法语", "fra_Latn"),
    "de": ("德语", "deu_Latn"), "es": ("西班牙语", "spa_Latn"),
    "pt": ("葡萄牙语", "por_Latn"), "it": ("意大利语", "ita_Latn"),
    "ar": ("阿拉伯语", "arb_Arab"), "hi": ("印地语", "hin_Deva"),
    "tr": ("土耳其语", "tur_Latn"), "vi": ("越南语", "vie_Latn"),
    "th": ("泰语", "tha_Thai"), "id": ("印尼语", "ind_Latn"),
    "ms": ("马来语", "zsm_Latn"), "nl": ("荷兰语", "nld_Latn"),
    "pl": ("波兰语", "pol_Latn"), "uk": ("乌克兰语", "ukr_Cyrl"),
    "sv": ("瑞典语", "swe_Latn"), "da": ("丹麦语", "dan_Latn"),
    "fi": ("芬兰语", "fin_Latn"), "no": ("挪威语", "nob_Latn"),
    "cs": ("捷克语", "ces_Latn"), "sk": ("斯洛伐克语", "slk_Latn"),
    "hu": ("匈牙利语", "hun_Latn"), "ro": ("罗马尼亚语", "ron_Latn"),
    "bg": ("保加利亚语", "bul_Cyrl"), "el": ("希腊语", "ell_Grek"),
    "he": ("希伯来语", "heb_Hebr"), "fa": ("波斯语", "pes_Arab"),
    "ur": ("乌尔都语", "urd_Arab"), "bn": ("孟加拉语", "ben_Beng"),
    "ta": ("泰米尔语", "tam_Taml"), "te": ("泰卢固语", "tel_Telu"),
    "ml": ("马拉雅拉姆语", "mal_Mlym"), "kn": ("卡纳达语", "kan_Knda"),
    "mr": ("马拉地语", "mar_Deva"), "gu": ("古吉拉特语", "guj_Gujr"),
    "pa": ("旁遮普语", "pan_Guru"), "ne": ("尼泊尔语", "npi_Deva"),
    "si": ("僧伽罗语", "sin_Sinh"), "my": ("缅甸语", "mya_Mymr"),
    "km": ("高棉语", "khm_Khmr"), "lo": ("老挝语", "lao_Laoo"),
    "tl": ("菲律宾语", "tgl_Latn"), "jv": ("爪哇语", "jav_Latn"),
    "su": ("巽他语", "sun_Latn"), "ceb": ("宿务语", "ceb_Latn"),
    "sw": ("斯瓦希里语", "swh_Latn"), "am": ("阿姆哈拉语", "amh_Ethi"),
    "ha": ("豪萨语", "hau_Latn"), "yo": ("约鲁巴语", "yor_Latn"),
    "ig": ("伊博语", "ibo_Latn"), "zu": ("祖鲁语", "zul_Latn"),
    "xh": ("科萨语", "xho_Latn"), "af": ("南非荷兰语", "afr_Latn"),
    "so": ("索马里语", "som_Latn"), "sn": ("绍纳语", "sna_Latn"),
    "mg": ("马尔加什语", "plt_Latn"), "ny": ("齐切瓦语", "nya_Latn"),
    "ln": ("林加拉语", "lin_Latn"), "wo": ("沃洛夫语", "wol_Latn"),
    "wol": ("沃洛夫语", "wol_Latn"),
    "ca": ("加泰罗尼亚语", "cat_Latn"), "gl": ("加利西亚语", "glg_Latn"),
    "eu": ("巴斯克语", "eus_Latn"), "hr": ("克罗地亚语", "hrv_Latn"),
    "sr": ("塞尔维亚语", "srp_Cyrl"), "sl": ("斯洛文尼亚语", "slv_Latn"),
    "bs": ("波斯尼亚语", "bos_Latn"), "mk": ("马其顿语", "mkd_Cyrl"),
    "sq": ("阿尔巴尼亚语", "als_Latn"), "lt": ("立陶宛语", "lit_Latn"),
    "lv": ("拉脱维亚语", "lvs_Latn"), "et": ("爱沙尼亚语", "est_Latn"),
    "is": ("冰岛语", "isl_Latn"), "ga": ("爱尔兰语", "gle_Latn"),
    "cy": ("威尔士语", "cym_Latn"), "mt": ("马耳他语", "mlt_Latn"),
    "lb": ("卢森堡语", "ltz_Latn"), "hy": ("亚美尼亚语", "hye_Armn"),
    "ka": ("格鲁吉亚语", "kat_Geor"), "az": ("阿塞拜疆语", "azj_Latn"),
    "kk": ("哈萨克语", "kaz_Cyrl"), "ky": ("吉尔吉斯语", "kir_Cyrl"),
    "uz": ("乌兹别克语", "uzn_Latn"), "tk": ("土库曼语", "tuk_Latn"),
    "tg": ("塔吉克语", "tgk_Cyrl"), "mn": ("蒙古语", "khk_Cyrl"),
    "bo": ("藏语", "bod_Tibt"), "ug": ("维吾尔语", "uig_Arab"),
    "ps": ("普什图语", "pbt_Arab"), "ku": ("库尔德语", "kmr_Latn"),
    "sd": ("信德语", "snd_Arab"), "yi": ("意第绪语", "ydd_Hebr"),
    "la": ("拉丁语", None), "eo": ("世界语", "epo_Latn"),
    "haw": ("夏威夷语", None), "mi": ("毛利语", "mri_Latn"),
    "sm": ("萨摩亚语", "smo_Latn"), "to": ("汤加语", None),
    "fj": ("斐济语", "fij_Latn"), "ht": ("海地克里奥尔语", "hat_Latn"),
    "qu": ("克丘亚语", "quy_Latn"), "ay": ("艾马拉语", "ayr_Latn"),
    "gn": ("瓜拉尼语", "grn_Latn"), "sa": ("梵语", "san_Deva"),
    "yue": ("粤语", "yue_Hant"),
    "be": ("白俄罗斯语", "bel_Cyrl"), "tt": ("鞑靼语", "tat_Cyrl"),
    "ba": ("巴什基尔语", "bak_Cyrl"), "fo": ("法罗语", "fao_Latn"),
    "gd": ("苏格兰盖尔语", "gla_Latn"), "oc": ("奥克语", "oci_Latn"),
    "sc": ("撒丁语", "srd_Latn"), "li": ("林堡语", "lim_Latn"),
    "rw": ("卢旺达语", "kin_Latn"), "rn": ("隆迪语", "run_Latn"),
    "lg": ("卢干达语", "lug_Latn"), "st": ("塞索托语", "sot_Latn"),
    "tn": ("茨瓦纳语", "tsn_Latn"), "ts": ("宗加语", "tso_Latn"),
    "ss": ("斯威士语", "ssw_Latn"), "tw": ("契维语", "twi_Latn"),
    "ee": ("埃维语", "ewe_Latn"), "bm": ("班巴拉语", "bam_Latn"),
    "or": ("奥里亚语", "ory_Orya"), "as": ("阿萨姆语", "asm_Beng"),
    "mai": ("迈蒂利语", "mai_Deva"), "bho": ("博杰普尔语", "bho_Deva"),
    "awa": ("阿瓦德语", "awa_Deva"), "hne": ("恰蒂斯加尔语", "hne_Deva"),
    "mag": ("摩揭陀语", "mag_Deva"), "sat": ("桑塔利语", "sat_Beng"),
    "mni": ("曼尼普尔语", "mni_Beng"), "lus": ("米佐语", "lus_Latn"),
    "shn": ("掸语", "shn_Mymr"), "kac": ("克钦语", "kac_Latn"),
    "zsm": ("标准马来语", "zsm_Latn"), "min": ("米南加保语", "min_Latn"),
    "ban": ("巴厘语", "ban_Latn"), "bug": ("布吉语", "bug_Latn"),
    "ace": ("亚齐语", "ace_Latn"), "bjn": ("班查语", "bjn_Latn"),
    "ilo": ("伊洛卡诺语", "ilo_Latn"), "pag": ("邦阿西楠语", "pag_Latn"),
    "war": ("瓦莱语", "war_Latn"), "tpi": ("托克皮辛语", "tpi_Latn"),
    "kea": ("佛得角克里奥尔语", "kea_Latn"), "pap": ("帕皮阿门托语", "pap_Latn"),
    "prs": ("达里语", "prs_Arab"), "ckb": ("中库尔德语", "ckb_Arab"),
    "kas": ("克什米尔语", "kas_Arab"), "dz": ("宗卡语", "dzo_Tibt"),
    "ti": ("提格利尼亚语", "tir_Ethi"), "om": ("奥罗莫语", "gaz_Latn"),
    "nso": ("北索托语", "nso_Latn"), "tum": ("通布卡语", "tum_Latn"),
    "sag": ("桑戈语", "sag_Latn"), "kon": ("刚果语", "kon_Latn"),
    "lua": ("卢巴语", "lua_Latn"), "kmb": ("金邦杜语", "kmb_Latn"),
    "umb": ("姆本杜语", "umb_Latn"), "cjk": ("乔克韦语", "cjk_Latn"),
    "kik": ("基库尤语", "kik_Latn"), "luo": ("卢奥语", "luo_Latn"),
    "kam": ("坎巴语", "kam_Latn"), "nus": ("努埃尔语", "nus_Latn"),
    "dik": ("丁卡语", "dik_Latn"), "fon": ("丰语", "fon_Latn"),
    "mos": ("莫西语", "mos_Latn"), "dyu": ("迪乌拉语", "dyu_Latn"),
    "kab": ("卡拜尔语", "kab_Latn"), "tzm": ("中阿特拉斯塔马塞特语", "tzm_Tfng"),
    "taq": ("塔马舍克语", "taq_Latn"), "fuv": ("富拉语", "fuv_Latn"),
    "aka": ("阿肯语", "aka_Latn"),
    "ast": ("阿斯图里亚斯语", "ast_Latn"), "szl": ("西里西亚语", "szl_Latn"),
    "ltg": ("拉特加莱语", "ltg_Latn"), "vec": ("威尼斯语", "vec_Latn"),
    "lmo": ("伦巴底语", "lmo_Latn"), "lij": ("利古里亚语", "lij_Latn"),
    "scn": ("西西里语", "scn_Latn"), "fur": ("弗留利语", "fur_Latn"),
    "nn": ("新挪威语", "nno_Latn"), "crh": ("克里米亚鞑靼语", "crh_Latn"),
    "azb": ("南阿塞拜疆语", "azb_Arab"), "acm": ("伊拉克阿拉伯语", "acm_Arab"),
    "apc": ("黎凡特阿拉伯语", "apc_Arab"), "arz": ("埃及阿拉伯语", "arz_Arab"),
    "ary": ("摩洛哥阿拉伯语", "ary_Arab"), "aeb": ("突尼斯阿拉伯语", "aeb_Arab"),
    "ars": ("纳季阿拉伯语", "ars_Arab"), "acq": ("也门阿拉伯语", "acq_Arab"),
    "ajp": ("南黎凡特阿拉伯语", "ajp_Arab"),
}

# 识别语种选项：自动检测 + 常用语言手动指定
LANG_CHOICES = ["自动检测（推荐）"] + [
    "%s (%s)" % (LANG_TABLE[c][0], c) for c in
    ["en", "ja", "ko", "ru", "fr", "de", "es", "pt", "it", "ar", "hi", "tr",
     "vi", "th", "id", "ms", "nl", "pl", "uk", "yue"]
]


def lang_name(code):
    if not code:
        return "未知"
    return LANG_TABLE.get(code, (code, None))[0]


def nllb_code(code):
    return LANG_TABLE.get(code, (None, None))[1]


DEFAULT_CONFIG = {
    "device_id": "",
    "device_name": "",
    "ui_lang": "auto",            # 界面语言：auto = 跟随系统；其它值见 UI_LANGUAGES
    "model_size": "base",
    "src_lang": "auto",           # auto = AI 自动检测语种
    "target_lang": "zh",          # 译文语言
    "lid": True,                  # 自动检测时用 VoxLingua107 判语种（更准）
    "engine": ENGINE_LABELS[ENGINE_LOCAL],   # 翻译方式的中文名（只为老配置兼容/给人看）
    "engine_id": ENGINE_LOCAL,               # 翻译方式的稳定 id，真正决定用哪个引擎
    "custom_models": [],          # 用户自己添加的识别/翻译模型（见「设置… → 工具」）
    "preview": True,
    "sensitivity": 2.5,          # 越大越不灵敏
    "cloud_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "cloud_model": "qwen-plus",
    "cloud_api_key": "",
    # 云端翻译接口：下面是共用默认；语音字幕 / 屏幕取词可以各自覆盖，
    # 留空表示沿用共用配置，从而做到两条链路各用各的服务商/密钥。
    "voice_cloud_base_url": "",
    "voice_cloud_model": "",
    "voice_cloud_api_key": "",
    "ocr_cloud_base_url": "",
    "ocr_cloud_model": "",
    "ocr_cloud_api_key": "",
    # 云端语音识别（Qwen3-ASR-Flash）：留空时地址/模型用默认，Key 用共用云端 Key
    "cloud_asr_base_url": "",
    "cloud_asr_model": "",
    "cloud_asr_api_key": "",
    # 屏幕取词（窗口翻译）单独选翻译方式；空 = 跟随「语音翻译」
    "ocr_mt_engine_id": "",
    "overlay_x": 60,
    "overlay_y": 640,
    "overlay_w": 900,
    "overlay_h": 260,
    "overlay_alpha": 0.92,       # 底板透明度（真 alpha；0 会让滚轮事件穿透到游戏，
                                 # 设置里因此标了「不建议为 0」）
    "text_alpha": 1.0,           # 字幕文字透明度（真 alpha，1.0 = 实心不透明）
    "history_limit": 500,
    "font_size": 20,
    "overlay_visible": True,
    "overlay_locked": False,
    # 屏幕取词窗（读屏幕上游戏文字的空心取景框）：位置/大小/是否显示/是否锁定
    "ocr_x": 120,
    "ocr_y": 180,
    "ocr_w": 720,
    "ocr_h": 180,
    "ocr_visible": True,
    "ocr_locked": False,
    "ocr_lang": "auto",          # auto / en / ja / zh / follow（跟随「原文语种」）
    "ocr_engine": "ppocr",       # ppocr（本地 PP-OCRv5，更准）/ windows / auto
    "compute": dict(COMPUTE_DEFAULTS),   # 算力：CPU / 显卡 / 资源分配（见「算力分配…」窗口）
    # 后两项是屏幕取词快捷键；老配置里没有这两项时按这里的默认值生效
    "hotkeys": {"listen": "Alt+T", "hide": "Alt+H", "lock": "Alt+L",
                "ocr": "Ctrl+F12", "ocr_pick": "Ctrl+Shift+F12"},
}


# ---------------------------------------------------------------- 界面多语言（i18n）
#
# 设计：界面文案以「中文原文」为键。代码里照常写 tk.Label(text="开始监听")：
# 控件创建 / configure、日志输出、弹窗在显示前统一过一遍 tr_text()，
#   1) 先在 locales/<语言代码>.json 里查整句译文；
#   2) 查不到就按「格式模板」匹配（"已安装 · %s" 这类带占位符的整句），
#      译文可以自由换语序，占位符按出现顺序回填；
#   3) 再查不到回退英文；最后回退中文原文。
# 好处：语言包先交一半也能用（缺的条目显示英文/中文，不会空白或崩），
# 补一条文案只要在 JSON 里加一行，不用动代码。
#
# 语言包格式（UTF-8 JSON）：
#   {"_meta": {"code": "de", "name": "Deutsch", "source": "zh-CN"},
#    "strings": {"开始监听": "Zuhören starten", "已安装 · %s": "Installiert · %s"}}
# 占位符数量对不上的条目会在加载时丢弃（避免 % 格式化直接抛异常）。

LOCALES_DIR = os.path.join(BASE, "locales")
UI_LANG_AUTO = "auto"

# 支持的界面语言（代码, 自称）。下拉框直接显示自称，跟当前界面语言无关。
UI_LANGUAGES = (
    ("zh-CN", "简体中文"),
    ("zh-TW", "繁體中文"),
    ("en", "English"),
    ("ja", "日本語"),
    ("ko", "한국어"),
    ("es", "Español"),
    ("pt-BR", "Português (Brasil)"),
    ("fr", "Français"),
    ("de", "Deutsch"),
    ("it", "Italiano"),
    ("ru", "Русский"),
    ("uk", "Українська"),
    ("pl", "Polski"),
    ("cs", "Čeština"),
    ("sk", "Slovenčina"),
    ("hu", "Magyar"),
    ("ro", "Română"),
    ("tr", "Türkçe"),
    ("el", "Ελληνικά"),
    ("nl", "Nederlands"),
    ("sv", "Svenska"),
    ("da", "Dansk"),
    ("fi", "Suomi"),
    ("nb", "Norsk bokmål"),
    ("vi", "Tiếng Việt"),
    ("th", "ไทย"),
    ("id", "Bahasa Indonesia"),
    ("ms", "Bahasa Melayu"),
    ("fil", "Filipino"),
    ("hi", "हिन्दी"),
    ("bn", "বাংলা"),
    ("ta", "தமிழ்"),
    ("ar", "العربية"),
    ("fa", "فارسی"),
    ("he", "עברית"),
)
UI_LANG_CODES = tuple(c for c, _n in UI_LANGUAGES)
UI_LANG_RTL = frozenset(("ar", "fa", "he", "ur"))

# Windows LCID -> 本程序语言代码。先查整条 LCID（中文/葡萄牙语要看地区），
# 再退回主语言 ID；都不认识就回退英文。
_LCID_SPECIAL = {
    0x0404: "zh-TW", 0x0C04: "zh-TW", 0x1404: "zh-TW",     # 台湾 / 香港 / 澳门
    0x0804: "zh-CN", 0x1004: "zh-CN", 0x0004: "zh-CN",     # 大陆 / 新加坡
    0x0416: "pt-BR", 0x0816: "pt-BR",
    0x0464: "fil", 0x0464: "fil",
}
_WIN_PRIMARY_LANG = {
    0x01: "ar", 0x02: "bg", 0x04: "zh-CN", 0x05: "cs", 0x06: "da", 0x07: "de",
    0x08: "el", 0x09: "en", 0x0A: "es", 0x0B: "fi", 0x0C: "fr", 0x0D: "he",
    0x0E: "hu", 0x10: "it", 0x11: "ja", 0x12: "ko", 0x13: "nl", 0x14: "nb",
    0x15: "pl", 0x16: "pt-BR", 0x18: "ro", 0x19: "ru", 0x1B: "sk", 0x1D: "sv",
    0x1E: "th", 0x1F: "tr", 0x21: "id", 0x22: "uk", 0x26: "lv", 0x27: "lt",
    0x29: "fa", 0x2A: "vi", 0x2B: "hy", 0x2C: "az", 0x2D: "eu", 0x2F: "mk",
    0x37: "ka", 0x39: "hi", 0x3E: "ms", 0x3F: "kk", 0x40: "sw", 0x41: "uz",
    0x42: "tt", 0x43: "bn", 0x44: "pa", 0x45: "gu", 0x46: "or", 0x47: "ta",
    0x48: "te", 0x49: "kn", 0x4A: "ml", 0x4B: "as", 0x4C: "mr", 0x4E: "mn",
    0x50: "cy", 0x51: "km", 0x52: "lo", 0x53: "my", 0x54: "gl", 0x5A: "fil",
    0x5B: "ms", 0x5D: "si", 0x5E: "he", 0x61: "ne", 0x6A: "fil", 0x6E: "fil",
    0x70: "fil",
}

# 语言代码别名（浏览器 / 环境变量 / 老配置里常见的写法）
_LANG_ALIASES = {
    "zh": "zh-CN", "zh-hans": "zh-CN", "zh-cn": "zh-CN", "zh-sg": "zh-CN",
    "zh-hans-cn": "zh-CN", "zh-hant": "zh-TW", "zh-tw": "zh-TW",
    "zh-hk": "zh-TW", "zh-mo": "zh-TW", "zh-hant-tw": "zh-TW",
    "pt": "pt-BR", "pt-br": "pt-BR", "pt-pt": "pt-BR",
    "no": "nb", "nb": "nb", "nn": "nb", "nob": "nb",
    "in": "id", "id-id": "id", "iw": "he", "he-il": "he",
    "tl": "fil", "fil-ph": "fil", "en-us": "en", "en-gb": "en",
    "es-es": "es", "es-mx": "es", "de-de": "de", "fr-fr": "fr",
    "ja-jp": "ja", "ko-kr": "ko", "ru-ru": "ru", "uk-ua": "uk",
    "ar-sa": "ar", "fa-ir": "fa", "hi-in": "hi", "bn-bd": "bn",
    "ta-in": "ta", "th-th": "th", "vi-vn": "vi", "ms-my": "ms",
}

_I18N = {
    "code": "zh-CN",       # 当前界面语言
    "catalog": {},         # 整句表：中文原文 -> 译文
    "fallback": {},        # 英文表（当前语言缺条目时兜底）
    "templates": [],       # [(score, regex, 译文分段)]
    "fallback_templates": [],
    "cache": {},           # 运行时查表缓存（日志量不小，避免每句都跑正则）
    "bad": 0,              # 占位符对不上被丢弃的条目数
}


def ui_language_name(code):
    for c, name in UI_LANGUAGES:
        if c == code:
            return name
    return code or ""


def ui_language_choices():
    """设置里的语言下拉框：第一项是「跟随系统（当前判定到的语言）」。"""
    auto = tr_text("跟随系统（%s）") % ui_language_name(system_ui_language())
    return [(UI_LANG_AUTO, auto)] + list(UI_LANGUAGES)


def i18n_locale_hint(code):
    """设置里显示一行状态：语言包在不在、装了多少条。"""
    if not code or code == UI_LANG_AUTO:
        return tr_text("当前跟随系统：%s") % ui_language_name(system_ui_language())
    norm = normalize_lang_code(code) or code
    if norm == "zh-CN":
        return tr_text("内置简体中文（界面文案的源语言）")
    loaded = _read_locale(norm)
    if loaded is None:
        return tr_text("缺少语言包文件，界面将回退英文")
    return tr_text("语言包已加载：%d 条译文") % len(loaded[0])


def open_locale_dir():
    """打开语言包目录，方便自己补翻译。"""
    try:
        os.makedirs(LOCALES_DIR, exist_ok=True)
        os.startfile(LOCALES_DIR)
        return True
    except Exception:
        return False


def normalize_lang_code(raw):
    """把 en-US / zh_Hans_CN / LANG 变量这类写法归一成本程序的语言代码。"""
    raw = str(raw or "").strip().replace("_", "-").lower()
    if not raw:
        return None
    if raw in _LANG_ALIASES:
        return _LANG_ALIASES[raw]
    for code in UI_LANG_CODES:
        if code.lower() == raw:
            return code
    base = raw.split("-")[0]
    if base in _LANG_ALIASES:
        return _LANG_ALIASES[base]
    for code in UI_LANG_CODES:
        if code.lower().split("-")[0] == base:
            return code
    return None


def _code_from_lcid(lcid):
    try:
        lcid = int(lcid)
    except Exception:
        return None
    code = _LCID_SPECIAL.get(lcid)
    if code:
        return code
    code = _WIN_PRIMARY_LANG.get(lcid & 0x3FF)
    if not code:
        return None
    # 只认我们真做了语言包的语言；其它退回英文，别把界面弄成一半乱码
    return normalize_lang_code(code)


def system_ui_language():
    """当前 Windows 界面语言；判断不出来时回退英文。"""
    if os.name == "nt":
        try:
            lcid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            code = _code_from_lcid(lcid)
            if code:
                return code
        except Exception:
            pass
    for name in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        raw = (os.environ.get(name) or "").strip()
        if raw:
            code = normalize_lang_code(raw.split(":")[0].split(".")[0])
            if code:
                return code
    return "en"


# ---- 格式模板：带 %s / %d / %.2f 的文案也能按整句匹配后回填

_I18N_FORMAT = re.compile(
    r"%(?:\([^)]*\))?[-+ #0]*\d*(?:\.\d+)?[hlL]?[diouxXeEfFgGcrsa]")


def _split_format(text):
    """把格式串拆成 [('lit', 文本) | ('ph', 占位符)]，%% 当作一个字面量 %。"""
    parts = []
    i, n = 0, len(text)
    while i < n:
        if text[i] != "%":
            j = text.find("%", i)
            if j < 0:
                j = n
            parts.append(("lit", text[i:j]))
            i = j
        elif text.startswith("%%", i):
            parts.append(("lit", "%"))
            i += 2
        else:
            m = _I18N_FORMAT.match(text, i)
            if m is None:
                parts.append(("lit", "%"))
                i += 1
            else:
                parts.append(("ph", m.group(0)))
                i = m.end()
    return parts


def _format_count(text):
    return sum(1 for kind, _v in _split_format(text) if kind == "ph")


_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")


def _translate_fragment(text):
    """模板里回填的一段文字如果本身就是一条已翻译的界面名（模型名/语种名等），
    也顺手翻掉，避免出现「Загрузка「base（多语种）」」这种半中半外。"""
    if not text or not _CJK_RE.search(text):
        return text
    hit = _I18N["catalog"].get(text)
    if hit is not None:
        return hit
    fallback = _I18N["fallback"]
    if fallback:
        hit = fallback.get(text)
        if hit is not None:
            return hit
    return text


def _render_template(dst_parts, groups):
    out = []
    gi = 0
    for kind, value in dst_parts:
        if kind == "lit":
            out.append(value)
        else:
            if gi >= len(groups):
                return None
            out.append(_translate_fragment(groups[gi]))
            gi += 1
    if gi != len(groups):
        return None
    return "".join(out)


def _compile_template(src, dst):
    """把一条「源模板 + 译文模板」编成正则和回填方案；不安全就返回 None。"""
    src_parts = _split_format(src)
    dst_parts = _split_format(dst)
    n_src = sum(1 for kind, _v in src_parts if kind == "ph")
    n_dst = sum(1 for kind, _v in dst_parts if kind == "ph")
    if n_src == 0 or n_src != n_dst:
        return None
    literal = "".join(v for kind, v in src_parts if kind == "lit").strip()
    if len(literal) < 1:
        return None                     # 纯 "%s" 之类的模板匹配一切，跳过
    pattern = []
    for kind, value in src_parts:
        pattern.append(re.escape(value) if kind == "lit" else "(.+?)")
    try:
        rx = re.compile("".join(pattern), re.S)
    except re.error:
        return None
    score = len(literal) * 2 + sum(len(v) for k, v in dst_parts if k == "lit")
    return (score, rx, dst_parts)


def _build_templates(catalog):
    out = []
    for src, dst in catalog.items():
        if "%" not in src and "%" not in dst:
            continue
        item = _compile_template(src, dst)
        if item is not None:
            out.append(item)
    out.sort(key=lambda x: -x[0])       # 固定文字越长越优先，避免短的抢匹配
    return out


def _read_locale(code):
    """读一个语言包，返回 (整句表, 被丢弃的条目数)；文件不存在返回 None。"""
    path = os.path.join(LOCALES_DIR, code + ".json")
    try:
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    strings = data.get("strings")
    if not isinstance(strings, dict):
        strings = data
    out = {}
    bad = 0
    for key, value in strings.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        if not key.strip() or not value.strip() or key.startswith("_"):
            continue
        if _format_count(key) != _format_count(value):
            bad += 1
            continue
        out[key] = value
    return out, bad


def set_ui_language(code):
    """切换界面语言并加载语言包（缺包时退回英文）。返回实际生效的语言代码。"""
    norm = normalize_lang_code(code) or "en"
    catalog = {}
    bad = 0
    if norm != "zh-CN":
        loaded = _read_locale(norm)
        if loaded is None and norm != "en":
            norm = "en"                 # 没这个语言包：先上英文，别整成空白界面
            loaded = _read_locale("en")
        if loaded is not None:
            catalog, bad = loaded
    fallback = {}
    if norm not in ("zh-CN", "en"):
        fb = _read_locale("en")
        if fb is not None:
            fallback = fb[0]
    _I18N.update({
        "code": norm,
        "catalog": catalog,
        "fallback": fallback,
        "templates": _build_templates(catalog),
        "fallback_templates": _build_templates(fallback),
        "cache": {},
        "bad": bad,
    })
    return norm


def i18n_apply(cfg=None):
    """按配置/环境变量决定界面语言。cfg["ui_lang"]=auto 表示跟随系统。"""
    code = UI_LANG_AUTO
    if isinstance(cfg, dict):
        code = str(cfg.get("ui_lang") or UI_LANG_AUTO)
    env = (os.environ.get("SC_UI_LANG") or "").strip()
    if env:
        code = env
    if code in ("", UI_LANG_AUTO, "system", "default"):
        code = system_ui_language()
    return set_ui_language(code)


def ui_language():
    return _I18N["code"]


def ui_is_rtl():
    return _I18N["code"] in UI_LANG_RTL


def _translate(s):
    for catalog, templates in ((_I18N["catalog"], _I18N["templates"]),
                               (_I18N["fallback"], _I18N["fallback_templates"])):
        if not catalog:
            continue
        hit = catalog.get(s)
        if hit is not None:
            return hit
        for _score, rx, dst_parts in templates:
            m = rx.fullmatch(s)
            if m is not None:
                out = _render_template(dst_parts, m.groups())
                if out is not None:
                    return out
    return s


def tr_text(text):
    """把一条界面文案翻成当前语言；翻不到就原样返回。"""
    if not isinstance(text, str) or not text:
        return text
    if _I18N["code"] == "zh-CN":
        return text
    cache = _I18N["cache"]
    out = cache.get(text)
    if out is not None:
        return out
    try:
        out = _translate(text)
    except Exception:
        out = text
    if len(cache) > 6000:
        cache.clear()
    cache[text] = out
    return out


def T(text):
    """显式翻译。控件/日志/弹窗已自动翻，这里只给 StringVar、拼接文案等用。"""
    return tr_text(text)


def Tf(text, *args):
    """翻译带 %s 的文案再格式化；译文占位符数量不对时退回原文，绝不抛异常。"""
    fmt = tr_text(text)
    try:
        return fmt % args
    except Exception:
        try:
            return text % args
        except Exception:
            return text


def lang_display(code):
    """语种在界面上的显示名（跟随界面语言）。"""
    if not code:
        return T("未知")
    entry = LANG_TABLE.get(code)
    if entry is None:
        return str(code)
    return tr_text(entry[0])


# ---- 把翻译挂到 Tk 控件 / 弹窗上（只改显示，不碰任何逻辑判断用的字符串）

_I18N_TK_PATCHED = [False]


def _text_units(text):
    """按「一个汉字 = 两个字符宽」估算控件需要的字符宽度。"""
    n = 0
    for ch in str(text):
        n += 2 if ord(ch) > 0x2E7F else 1
    return n


def _rtl_options(opts, widget_name=""):
    """阿拉伯语/希伯来语等从右往左的语言：文字靠右排，看起来才自然。

    Tk 不做界面镜像，这里只把「控件内的文字对齐」改成右对齐；整体网格仍是左到右。
    只对确实有 -anchor/-justify 选项的控件下手（ttk 的按钮、LabelFrame 没有）。
    """
    if not ui_is_rtl() or not isinstance(opts, dict):
        return
    raw = str(widget_name).lower()
    is_ttk = raw.startswith("ttk::")
    name = raw[5:] if is_ttk else raw
    if is_ttk and name != "label":
        return                       # ttk 按钮/勾选框没有 -anchor
    if name not in ("label", "tlabel", "button", "checkbutton", "radiobutton"):
        return
    opts.setdefault("anchor", "e")
    if "wraplength" in opts or "\n" in str(opts.get("text") or ""):
        opts.setdefault("justify", "right")


def _grow_width(opts, widget_name=""):
    """译文比中文长时把 width 放大，避免下拉框/按钮把文字切成半截。

    下拉框留个上限：长选项（"跟随语音翻译（云端翻译（需密钥））"这类）本来在
    中文界面也放不下，撑太宽会把整行挤出窗口，展开下拉列表时仍能看到全文。
    """
    text = opts.get("text")
    values = opts.get("values")
    is_combo = "combobox" in str(widget_name).lower()
    if isinstance(text, str) and text:
        need = _text_units(text)
    elif isinstance(values, (list, tuple)) and values:
        need = max(_text_units(v) for v in values) + 1
    else:
        return
    cap = 34 if is_combo else 80
    cur = opts.get("width")
    if cur is None:
        if values is not None and need > 20:
            opts["width"] = min(need, cap)      # Combobox 默认 20 字符
        return
    try:
        cur = int(cur)
    except Exception:
        return
    if need > cur:
        opts["width"] = max(cur, min(need, cap))


def i18n_patch_tk(tk, ttk=None):
    """控件级自动翻译：tk.Label(text=...) 之类不用逐处改，创建和 configure 时自动查表。"""
    if _I18N_TK_PATCHED[0]:
        return
    _I18N_TK_PATCHED[0] = True
    orig_init = tk.Widget.__init__

    def widget_init(self, master, widgetName, cnf=None, kw=None, extra=()):
        if kw:
            text = kw.get("text")
            if isinstance(text, str):
                kw = dict(kw)
                kw["text"] = tr_text(text)
                _grow_width(kw, widgetName)
                _rtl_options(kw, widgetName)
            elif kw.get("values") is not None:
                kw = dict(kw)
                _grow_width(kw, widgetName)
        if cnf and isinstance(cnf, dict) and isinstance(cnf.get("text"), str):
            cnf = dict(cnf)
            cnf["text"] = tr_text(cnf["text"])
        return orig_init(self, master, widgetName, cnf or {}, kw or {}, extra)

    tk.Widget.__init__ = widget_init

    orig_configure = tk.Misc.configure

    def configure(self, cnf=None, **kw):
        wclass = ""
        cur_w = 0
        try:
            wclass = self.winfo_class()
            cur_w = int(float(self.cget("width") or 0))
        except Exception:
            pass

        def fix(opts):
            if not isinstance(opts, dict):
                return opts
            if isinstance(opts.get("text"), str):
                opts["text"] = tr_text(opts["text"])
            if ("text" in opts or opts.get("values") is not None) \
                    and "width" not in opts and cur_w > 0:
                opts["width"] = cur_w
            if "text" in opts or "values" in opts:
                _grow_width(opts, wclass)
            if "text" in opts:
                _rtl_options(opts, wclass)
            return opts

        if cnf is not None and isinstance(cnf, dict):
            cnf = fix(dict(cnf))
        kw = fix(kw)
        return orig_configure(self, cnf, **kw)

    tk.Misc.configure = configure
    tk.Misc.config = configure

    orig_title = tk.Wm.wm_title

    def wm_title(self, string=None):
        if isinstance(string, str):
            string = tr_text(string)
        return orig_title(self, string)

    tk.Wm.wm_title = wm_title
    tk.Wm.title = wm_title

    orig_create_text = tk.Canvas.create_text

    def create_text(self, *args, **kw):
        if isinstance(kw.get("text"), str):
            kw["text"] = tr_text(kw["text"])
        return orig_create_text(self, *args, **kw)

    tk.Canvas.create_text = create_text

    if ttk is not None:
        orig_add = ttk.Notebook.add

        def notebook_add(self, child, **kw):
            if isinstance(kw.get("text"), str):
                kw["text"] = tr_text(kw["text"])
            return orig_add(self, child, **kw)

        ttk.Notebook.add = notebook_add


def i18n_patch_dialogs(messagebox=None, filedialog=None):
    """messagebox / 文件对话框的标题和正文也自动翻。"""
    if messagebox is not None and not getattr(messagebox, "_sc_i18n", False):
        messagebox._sc_i18n = True
        for name in ("showinfo", "showwarning", "showerror", "askquestion",
                     "askyesno", "askokcancel", "askyesnocancel",
                     "askretrycancel"):
            orig = getattr(messagebox, name, None)
            if orig is None:
                continue

            def make(fn):
                def inner(title=None, message=None, **kw):
                    if isinstance(title, str):
                        title = tr_text(title)
                    if isinstance(message, str):
                        message = tr_text(message)
                    if isinstance(kw.get("detail"), str):
                        kw["detail"] = tr_text(kw["detail"])
                    return fn(title, message, **kw)
                return inner
            setattr(messagebox, name, make(orig))
    if filedialog is not None and not getattr(filedialog, "_sc_i18n", False):
        filedialog._sc_i18n = True
        for name in ("askopenfilename", "askopenfilenames",
                     "asksaveasfilename", "askdirectory"):
            orig = getattr(filedialog, name, None)
            if orig is None:
                continue

            def make(fn):
                def inner(*args, **kw):
                    if isinstance(kw.get("title"), str):
                        kw["title"] = tr_text(kw["title"])
                    return fn(*args, **kw)
                return inner
            setattr(filedialog, name, make(orig))


# ---------------------------------------------------------------- 全局快捷键 / 鼠标穿透

MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN = 0x0001, 0x0002, 0x0004, 0x0008
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312

_VK_NAMES = {}
for _c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
    _VK_NAMES[ord(_c)] = _c
for _i in range(10):
    _VK_NAMES[0x30 + _i] = str(_i)
for _i in range(1, 13):
    _VK_NAMES[0x6F + _i] = "F%d" % _i          # F1=0x70
_VK_NAMES.update({
    0x20: "Space", 0x09: "Tab", 0x0D: "Enter", 0x1B: "Esc", 0x08: "Backspace",
    0x2E: "Delete", 0x2D: "Insert", 0x24: "Home", 0x23: "End",
    0x21: "PageUp", 0x22: "PageDown",
    0x25: "Left", 0x26: "Up", 0x27: "Right", 0x28: "Down",
    0xBC: ",", 0xBE: ".", 0xBF: "/", 0xBA: ";", 0xDE: "'",
    0xDB: "[", 0xDD: "]", 0xBD: "-", 0xBB: "=", 0xDC: "\\", 0xC0: "`",
})
_NAME_VK = dict((v.upper(), k) for k, v in _VK_NAMES.items())
for _n, _v in (("ESC", 0x1B), ("ESCAPE", 0x1B), ("SPACE", 0x20),
               ("PGUP", 0x21), ("PGDN", 0x22), ("DEL", 0x2E), ("INS", 0x2D)):
    _NAME_VK[_n] = _v


def modifiers_from_event(ev):
    """从 Tk 事件取修饰键。

    不能只用 GetAsyncKeyState：事件送到 Python 时物理按键可能已松开，会全部读成 0。
    也不能直接用 ev.state：Windows 上它会残留上一次的 Alt 位（0x20000），
    把 Ctrl+Shift+F5 误判成 Ctrl+Alt+Shift+F5。
    做法：以 ev.state 为基础，Alt 位再用真实按键状态交叉校验。
    """
    st = getattr(ev, "state", 0) or 0
    mods = 0
    if st & 0x0001:
        mods |= MOD_SHIFT
    if st & 0x0004:
        mods |= MOD_CONTROL
    if st & 0x0008 or st & 0x20000:
        mods |= MOD_ALT
    if st & 0x40000:
        mods |= MOD_WIN

    u = ctypes.windll.user32
    def down(vk):
        return bool(u.GetAsyncKeyState(vk) & 0x8000)

    # 真实仍按住的补上（覆盖 ev.state 漏报的情况）
    if down(0x11):
        mods |= MOD_CONTROL
    if down(0x10):
        mods |= MOD_SHIFT
    if down(0x5B) or down(0x5C):
        mods |= MOD_WIN
    # Alt：只有 ev.state 报了、且真实没按住、且本次事件不是 Alt 相关时才剔除残留
    if (mods & MOD_ALT) and not down(0x12):
        ks = (getattr(ev, "keysym", "") or "")
        if not ks.startswith("Alt"):
            # 再确认左右 Alt 都没按住，才判定为残留
            if not down(0xA4) and not down(0xA5):
                mods &= ~MOD_ALT
    return mods


_MOD_VKS = {
    0x10: MOD_SHIFT, 0xA0: MOD_SHIFT, 0xA1: MOD_SHIFT,
    0x11: MOD_CONTROL, 0xA2: MOD_CONTROL, 0xA3: MOD_CONTROL,
    0x12: MOD_ALT, 0xA4: MOD_ALT, 0xA5: MOD_ALT,
    0x5B: MOD_WIN, 0x5C: MOD_WIN,
}


class KeyRecorder:
    """录制组合键：用低级键盘钩子在「按键真实按下」的瞬间取修饰键状态。

    为什么不用 Tk 的 <KeyPress>：
      1) Alt 组合键常被窗口菜单/焦点控件吞掉，事件根本不产生；
      2) 事件送到 Python 时物理键可能已松开，GetAsyncKeyState 读成 0；
      3) ev.state 在 Windows 上会残留上一次的 Alt 位。
    钩子回调发生在按键当刻，此时按下的修饰键一定还按着，判定准确。
    """

    def __init__(self, on_combo, log=print):
        self.on_combo = on_combo        # 回调 (mods, vk)
        self.log = log
        self._hook = None
        self._proc = None
        self._thread = None
        self._tid = None
        self._ready = threading.Event()
        self._active = False
        self._mods = 0
        self._done = False

    def start(self):
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3)
        return self._hook is not None

    def _loop(self):
        from ctypes import wintypes

        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        self._tid = k.GetCurrentThreadId()

        HOOKPROC = ctypes.CFUNCTYPE(
            ctypes.c_long, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                        ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                        ("dwExtraInfo", ctypes.c_void_p)]

        def handler(nCode, wParam, lParam):
            try:
                if nCode == 0 and self._active and not self._done:
                    info = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    vk = int(info.vkCode)
                    down = wParam in (0x0100, 0x0104)      # WM_KEYDOWN / WM_SYSKEYDOWN
                    up = wParam in (0x0101, 0x0105)
                    if vk in _MOD_VKS:
                        if down:
                            self._mods |= _MOD_VKS[vk]
                        elif up:
                            # 左右同名修饰键都松开才清除
                            bit = _MOD_VKS[vk]
                            still = False
                            for mvk, bit2 in _MOD_VKS.items():
                                if bit2 == bit and (u.GetAsyncKeyState(mvk) & 0x8000):
                                    still = True
                                    break
                            if not still:
                                self._mods &= ~bit
                    elif down and vk in _VK_NAMES:
                        mods = self._mods
                        # 双保险：钩子当刻再读一次真实状态
                        for mvk, bit in _MOD_VKS.items():
                            if u.GetAsyncKeyState(mvk) & 0x8000:
                                mods |= bit
                        self._done = True
                        self._active = False
                        try:
                            self.on_combo(mods, vk)
                        except Exception as e:
                            self.log("录制回调出错：%s" % e)
                        return 1        # 吞掉该按键，避免触发别的界面动作
            except Exception:
                pass
            return u.CallNextHookEx(self._hook, nCode, wParam, lParam)

        self._proc = HOOKPROC(handler)
        u.SetWindowsHookExW.restype = ctypes.c_void_p
        u.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, ctypes.c_void_p, wintypes.DWORD]
        u.CallNextHookEx.restype = ctypes.c_long
        u.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        self._hook = u.SetWindowsHookExW(13, self._proc, None, 0)   # WH_KEYBOARD_LL
        if not self._hook:
            self.log("键盘钩子安装失败（错误码 %d）" % ctypes.GetLastError())
        self._ready.set()

        msg = wintypes.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))
        if self._hook:
            u.UnhookWindowsHookEx(ctypes.c_void_p(self._hook))
            self._hook = None

    def begin(self):
        self._mods = 0
        self._done = False
        self._active = True

    def cancel(self):
        self._active = False

    def stop(self):
        self._active = False
        if self._tid:
            ctypes.windll.user32.PostThreadMessageW(self._tid, 0x0012, 0, 0)


def vk_from_event(ev):
    """从 Tk 事件取虚拟键码。Windows 中 ev.keycode 就是 VK，优先用它。"""
    kc = getattr(ev, "keycode", 0) or 0
    # 修饰键本身不算主按键
    if kc in (0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x14, 0x90):
        return None
    if kc in _VK_NAMES:
        return kc
    ks = (ev.keysym or "").upper()
    if ks in _NAME_VK:
        return _NAME_VK[ks]
    return None


def parse_hotkey(text):
    """'Ctrl+Alt+T' -> (修饰键掩码, 虚拟键码)；不合法抛 ValueError。"""
    parts = [p.strip() for p in str(text).replace(" ", "").split("+") if p.strip()]
    if not parts:
        raise ValueError("快捷键不能为空")
    mods = 0
    key = None
    alias = {"CTRL": MOD_CONTROL, "CONTROL": MOD_CONTROL, "ALT": MOD_ALT,
             "SHIFT": MOD_SHIFT, "WIN": MOD_WIN, "WINDOWS": MOD_WIN}
    for p in parts:
        up = p.upper()
        if up in alias:
            mods |= alias[up]
        else:
            if key is not None:
                raise ValueError("只能有一个主按键")
            if up not in _NAME_VK:
                raise ValueError("无法识别的按键：%s" % p)
            key = _NAME_VK[up]
    if key is None:
        raise ValueError("缺少主按键（如 T、F5）")
    if mods == 0:
        raise ValueError("必须至少搭配 Ctrl / Alt / Shift / Win 之一，避免与游戏按键冲突")
    return mods, key


def format_hotkey(mods, vk):
    names = []
    if mods & MOD_CONTROL:
        names.append("Ctrl")
    if mods & MOD_ALT:
        names.append("Alt")
    if mods & MOD_SHIFT:
        names.append("Shift")
    if mods & MOD_WIN:
        names.append("Win")
    names.append(_VK_NAMES.get(vk, "0x%02X" % vk))
    return "+".join(names)


def hotkey_available(text):
    """试注册一次判断是否被别的程序占用，立即释放。返回 (可用?, 说明)。"""
    import ctypes

    try:
        mods, vk = parse_hotkey(text)
    except ValueError as e:
        return False, str(e)
    u = ctypes.windll.user32
    test_id = 0x7F31
    ok = u.RegisterHotKey(None, test_id, mods | MOD_NOREPEAT, vk)
    if ok:
        u.UnregisterHotKey(None, test_id)
        return True, "可用"
    return False, "已被其他程序占用（错误码 %d）" % ctypes.GetLastError()


class GlobalHotkeys:
    """在独立线程里注册并接收全局快捷键。

    关键：Windows 把 WM_HOTKEY 投递给「调用 RegisterHotKey 的那个线程」，
    所以注册与注销都必须在该线程内完成，否则永远收不到通知。
    """

    def __init__(self, log=print):
        self.log = log
        self._thread = None
        self._tid = None
        self._ready = threading.Event()
        self._actions = {}      # id -> callable
        self._keys = {}         # id -> (mods, vk)
        self._next_id = 0x5100
        self._running = False
        self._jobs = queue.Queue()

    def start(self):
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3)

    def _loop(self):
        from ctypes import wintypes

        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        self._tid = k.GetCurrentThreadId()
        msg = wintypes.MSG()
        u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)   # 强制创建消息队列
        self._ready.set()
        while self._running:
            # 用 MsgWaitForMultipleObjects 同时等消息和跨线程任务
            while True:
                try:
                    job = self._jobs.get_nowait()
                except queue.Empty:
                    break
                job()
            ret = u.MsgWaitForMultipleObjects(0, None, False, 50, 0x04FF)
            if not self._running:
                break
            while u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                if msg.message == 0x0012:      # WM_QUIT
                    self._running = False
                    break
                if msg.message == WM_HOTKEY:
                    fn = self._actions.get(int(msg.wParam))
                    if fn:
                        try:
                            fn()
                        except Exception as e:
                            self.log("快捷键动作出错：%s" % e)
        for hid in list(self._keys):
            u.UnregisterHotKey(None, hid)
        self._keys.clear()
        self._actions.clear()

    def _run_in_thread(self, fn, timeout=3.0):
        """把操作交给监听线程执行并等待结果。"""
        done = threading.Event()
        box = {}

        def job():
            try:
                box["r"] = fn()
            except Exception as e:
                box["e"] = e
            finally:
                done.set()

        self._jobs.put(job)
        if self._tid:
            ctypes.windll.user32.PostThreadMessageW(self._tid, 0x0000, 0, 0)  # WM_NULL 唤醒
        if not done.wait(timeout):
            return False, "快捷键服务无响应"
        if "e" in box:
            return False, str(box["e"])
        return box.get("r", (False, "未知错误"))

    def bind(self, hotkey_text, action):
        """注册一个全局快捷键。返回 (成功?, 说明)。"""
        try:
            mods, vk = parse_hotkey(hotkey_text)
        except ValueError as e:
            return False, str(e)
        if not self._thread or not self._thread.is_alive():
            return False, "快捷键服务未启动"

        def do():
            hid = self._next_id
            self._next_id += 1
            ok = ctypes.windll.user32.RegisterHotKey(None, hid, mods | MOD_NOREPEAT, vk)
            if not ok:
                return False, "已被其他程序占用（错误码 %d）" % ctypes.GetLastError()
            self._actions[hid] = action
            self._keys[hid] = (mods, vk)
            return True, format_hotkey(mods, vk)

        return self._run_in_thread(do)

    def unbind_all(self):
        if not self._thread or not self._thread.is_alive():
            return

        def do():
            for hid in list(self._keys):
                ctypes.windll.user32.UnregisterHotKey(None, hid)
            self._keys.clear()
            self._actions.clear()
            return True, "ok"

        self._run_in_thread(do)

    def stop(self):
        self._running = False
        self.unbind_all()
        if self._tid:
            ctypes.windll.user32.PostThreadMessageW(self._tid, 0x0012, 0, 0)  # WM_QUIT


# Windows 鼠标穿透：锁定后字幕窗不再接收任何鼠标事件
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080


def set_click_through(hwnd, enabled):
    """开启后鼠标点击/滚轮会穿过字幕窗落到游戏上，光标也不会变成文本样式。

    注意：不能随意加 WS_EX_LAYERED。分层窗口必须再调用 SetLayeredWindowAttributes
    或 UpdateLayeredWindow 设置分层属性，否则整个窗口不会绘制内容（表现为纯黑空白板）。
    Tk 的 -alpha 已经自行管理分层，这里只动 TRANSPARENT 一位。
    （不要加 NOACTIVATE：实测它会让 TRANSPARENT 失效，点击仍被窗口接住。）

    也不要再跟一次 SWP_FRAMECHANGED：改 EXSTYLE 本身立即生效，但 FRAMECHANGED
    会让分层窗口的内容被清掉；Tk 在 alpha 值没变时不会重新提交图层，结果就是
    「纯净字幕」下文字层整层空掉，只剩黑边层的黑影（2026-11-27 修复）。
    """
    import ctypes

    u = ctypes.windll.user32
    get_ex = getattr(u, "GetWindowLongPtrW", u.GetWindowLongW)
    set_ex = getattr(u, "SetWindowLongPtrW", u.SetWindowLongW)
    style = get_ex(hwnd, GWL_EXSTYLE)
    if enabled:
        style |= WS_EX_TRANSPARENT
    else:
        style &= ~WS_EX_TRANSPARENT
    set_ex(hwnd, GWL_EXSTYLE, style)
    return bool(style & WS_EX_TRANSPARENT)


def get_click_through(hwnd):
    import ctypes

    u = ctypes.windll.user32
    get_ex = getattr(u, "GetWindowLongPtrW", u.GetWindowLongW)
    return bool(get_ex(hwnd, GWL_EXSTYLE) & WS_EX_TRANSPARENT)


# ---------------------------------------------------------------- 屏幕取词（截图 + Windows OCR）
#
# 取词窗只是一个“取景框”，不改动游戏画面：按快捷键时把框住的屏幕区域截下来，
# 交给 Windows 自带的 OCR（Windows.Media.Ocr，离线、不用下载模型），再把识别
# 文本送进现有翻译引擎，最后以【屏幕】标记追加到字幕历史，和语音识别文本区分开。
#
# Windows OCR 按语言包工作，一个引擎只擅长一种语言。这里把 English / 日本語 /
# 简体中文 三个引擎都跑一遍，再按每一行的书写系统挑最合适的结果（有假名用日文、
# 有汉字用中文、否则用英文），所以中/日/英混排的界面也能读。
#
# 实现上不直接调 WinRT：Python 3.13 没有现成的 WinRT 绑定，改用 PowerShell 5.1
# （Windows 自带，支持 WinRT）跑一段内嵌脚本，图片用 InMemoryRandomAccessStream
# 读进内存，避开 StorageFile 对普通目录的访问限制。

OCR_ENGINE_LANGS = ("en-US", "ja", "zh-Hans-CN")
OCR_LANG_OPTIONS = [
    ("auto", "自动（中/日/英）"),
    ("en", "English（英文）"),
    ("ja", "日本語（日文）"),
    ("zh", "简体中文"),
    ("follow", "跟随「原文语种」"),
]
OCR_LANG_LABELS = dict(OCR_LANG_OPTIONS)
OCR_LANG_BY_LABEL = dict((label, code) for code, label in OCR_LANG_OPTIONS)
OCR_ENGINE_BY_CODE = {"en": "en-US", "ja": "ja", "zh": "zh-Hans-CN",
                      "yue": "zh-Hans-CN"}
OCR_CODE_BY_ENGINE = {"en-US": "en", "ja": "ja", "zh-Hans-CN": "zh"}
OCR_MAX_CHARS = 1200          # 一次最多识别这么多字，避免把整屏 UI 都丢去翻译

# 取词引擎：PP-OCRv5（本地 ONNX，明显更准） / Windows 自带 OCR / 自动
OCR_BACKEND_OPTIONS = [
    ("ppocr", "PP-OCRv5 本地（更准·首次约 22MB）"),
    ("windows", "Windows 自带（免下载）"),
    ("auto", "自动（优先 PP-OCR，失败用 Windows）"),
]
OCR_BACKEND_LABELS = dict(OCR_BACKEND_OPTIONS)
OCR_BACKEND_BY_LABEL = dict((label, code) for code, label in OCR_BACKEND_OPTIONS)


def ocr_lang_label(code):
    return tr_text(OCR_LANG_LABELS.get(code, code))


def ocr_lang_from_label(label):
    for code, text in OCR_LANG_OPTIONS:
        if tr_text(text) == label:
            return code
    return OCR_LANG_BY_LABEL.get(label, "auto")


def ocr_backend_label(code):
    return tr_text(OCR_BACKEND_LABELS.get(code, code))


def ocr_backend_from_label(label):
    for code, text in OCR_BACKEND_OPTIONS:
        if tr_text(text) == label:
            return code
    return OCR_BACKEND_BY_LABEL.get(label, "auto")

# PP-OCRv5 移动端模型（PaddleOCR / RapidOCR 的 ONNX 转换版）：
#   det 4.8MB + rec 16.6MB + dict 74KB，一个识别模型覆盖 中/英/日，
#   CPU 单次屏幕取词约 0.1–0.3 秒，比 Windows OCR 准得多。
PPOCR_DIR = "ppocrv5"
PPOCR_DET, PPOCR_REC, PPOCR_DICT = "det.onnx", "rec.onnx", "dict.txt"
PPOCR_FILES = (PPOCR_DET, PPOCR_REC, PPOCR_DICT)
PPOCR_MIN_SIZE = {PPOCR_DET: 4 * 1024 * 1024, PPOCR_REC: 15 * 1024 * 1024,
                  PPOCR_DICT: 50 * 1024}
_PPOCR_BASE = ("https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/"
               "v3.10.0")
PPOCR_URLS = {
    PPOCR_DET: _PPOCR_BASE + "/onnx/PP-OCRv5/det/ch_PP-OCRv5_det_mobile.onnx",
    PPOCR_REC: _PPOCR_BASE + "/onnx/PP-OCRv5/rec/ch_PP-OCRv5_rec_mobile.onnx",
    PPOCR_DICT: _PPOCR_BASE + "/paddle/PP-OCRv5/rec/"
                "ch_PP-OCRv5_rec_mobile/ppocrv5_dict.txt",
}
PPOCR_SHA256 = {
    PPOCR_DET: "4d97c44a20d30a81aad087d6a396b08f786c4635742afc391f6621f5c6ae78ae",
    PPOCR_REC: "5825fc7ebf84ae7a412be049820b4d86d77620f204a041697b0494669b1742c5",
    PPOCR_DICT: "d1979e9f794c464c0d2e0b70a7fe14dd978e9dc644c0e71f14158cdf8342af1b",
}

# PowerShell 5.1 跑 Windows.Media.Ocr 的脚本。只用了 ASCII，PowerShell 读文件
# 不会遇到编码问题；图片以字节读进内存流，不依赖 WinRT 的文件访问权限。
_OCR_PS = r'''
param(
  [Parameter(Mandatory=$true)][string]$ImagePath,
  [Parameter(Mandatory=$true)][string]$OutPath,
  [string]$Langs = "en-US,ja,zh-Hans-CN"
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await($WinRtTask, $ResultType) {
  $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
  $netTask = $asTask.Invoke($null, @($WinRtTask))
  $netTask.Wait(-1) | Out-Null
  $netTask.Result
}

[Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.DataWriter,Windows.Storage.Streams,ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.SoftwareBitmap,Windows.Graphics.Imaging,ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime] | Out-Null
[Windows.Globalization.Language,Windows.Globalization,ContentType=WindowsRuntime] | Out-Null

$bytes = [System.IO.File]::ReadAllBytes($ImagePath)
$stream = [Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
$writer = [Windows.Storage.Streams.DataWriter]::new($stream)
$writer.WriteBytes($bytes)
$null = Await ($writer.StoreAsync()) ([uint32])
$null = $writer.DetachStream()
$stream.Seek(0) | Out-Null

$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

$items = @()
foreach ($tag in ($Langs -split ',')) {
  $tag = $tag.Trim()
  if (-not $tag) { continue }
  $entry = [ordered]@{ lang = $tag; ok = $false; text = ""; lines = @(); error = "" }
  try {
    $language = [Windows.Globalization.Language]::new($tag)
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($language)
    if ($null -eq $engine) {
      $entry.error = "no-engine"
    } else {
      $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
      $lines = @()
      foreach ($line in $result.Lines) {
        $words = @($line.Words)
        $x = 0.0; $y = 0.0; $w = 0.0; $h = 0.0
        if ($words.Count -gt 0) {
          $r0 = $words[0].BoundingRect
          $r1 = $words[$words.Count - 1].BoundingRect
          $x = [math]::Round([double]$r0.X, 1)
          $y = [math]::Round([double]$r0.Y, 1)
          $w = [math]::Round([double]$r1.X + [double]$r1.Width - [double]$r0.X, 1)
          $h = [math]::Round([double]$r0.Height, 1)
        }
        $lines += [ordered]@{ text = $line.Text; x = $x; y = $y; w = $w; h = $h }
      }
      $entry.lines = $lines
      $entry.text = (($lines | ForEach-Object { $_.text }) -join "`n")
      $entry.ok = $true
    }
  } catch {
    $entry.error = $_.Exception.Message
  }
  $items += $entry
}

$json = ConvertTo-Json -InputObject $items -Depth 6 -Compress
[System.IO.File]::WriteAllText($OutPath, $json, (New-Object System.Text.UTF8Encoding($false)))
'''

_OCR_SCRIPT_PATH = os.path.join(BASE, "appdata", "win_ocr.ps1")
_OCR_TMP_DIR = os.path.join(BASE, "appdata", "ocr")
_OCR_RUN_LOCK = threading.Lock()
_OCR_READY = [None]

_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_OCR_CJK_CHARS = (r"\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf"
                  r"\u4e00-\u9fff\uf900-\ufaff\uff01-\uff60")
_OCR_CJK_SPACE_RE = re.compile(
    r"(?<=[%s])\s+(?=[%s])" % (_OCR_CJK_CHARS, _OCR_CJK_CHARS))


def _powershell_path():
    """找 Windows PowerShell 5.1（WinRT 支持比 PowerShell 7 稳）。"""
    p = shutil.which("powershell.exe")
    if p:
        return p
    full = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                        r"System32\WindowsPowerShell\v1.0\powershell.exe")
    return full if os.path.isfile(full) else None


def windows_ocr_ready():
    """Pillow + PowerShell 都在才认为 Windows OCR 可用（结果缓存）。"""
    if _OCR_READY[0] is None:
        ok = False
        try:
            import PIL  # noqa: F401       # 图片保存/裁剪要用
            ok = _powershell_path() is not None
        except Exception:
            ok = False
        _OCR_READY[0] = bool(ok)
    return _OCR_READY[0]


def ppocr_onnx_ready():
    """PP-OCR 依赖 onnxruntime + Pillow；模型文件缺失可以自动下载。"""
    try:
        import PIL  # noqa: F401
        import onnxruntime  # noqa: F401
        return True
    except Exception:
        return False


def ocr_backend_ready(engine=None):
    """取词引擎是否具备运行条件（PP-OCR 的模型缺失时仍算可用，可下载）。"""
    engine = str(engine or "ppocr").strip().lower()
    if engine == "windows":
        return windows_ocr_ready()
    if engine == "ppocr":
        return ppocr_onnx_ready()
    return ppocr_onnx_ready() or windows_ocr_ready()


_PPOCR_LOCK = threading.Lock()


def ppocr_dir():
    return os.path.join(MODELS_DIR, PPOCR_DIR)


def _ppocr_file_ok(name, path=None):
    p = path or os.path.join(ppocr_dir(), name)
    try:
        return (os.path.isfile(p)
                and os.path.getsize(p) >= PPOCR_MIN_SIZE.get(name, 1))
    except Exception:
        return False


def ppocr_ready():
    return all(_ppocr_file_ok(name) for name in PPOCR_FILES)


def _verify_ppocr(name, path):
    want = PPOCR_SHA256.get(name)
    if not want:
        return
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    if h.hexdigest().lower() != want:
        raise RuntimeError("%s 校验失败（文件可能没下完整）" % name)


def ensure_ppocr(log=print):
    """确保 PP-OCRv5 三个模型文件齐全（约 22MB，只下一次）。"""
    with _PPOCR_LOCK:
        d = ppocr_dir()
        if ppocr_ready():
            return d
        # 用户在「模型管理…」里主动卸载过，不偷偷下回来
        _require_not_removed("ppocrv5", "PP-OCRv5 屏幕取词模型")
        os.makedirs(d, exist_ok=True)
        todo = [name for name in PPOCR_FILES if not _ppocr_file_ok(name)]
        if todo:
            log("首次使用 PP-OCRv5 屏幕取词，正在下载模型（约 22MB，只下一次）…")
        for name in todo:
            dst = os.path.join(d, name)
            _download_file(PPOCR_URLS[name], dst, log)
            _verify_ppocr(name, dst)
        if not ppocr_ready():
            raise RuntimeError("PP-OCRv5 模型文件不完整")
        log("PP-OCRv5 取词模型已就绪（约 22MB）。")
        return d


def _ensure_ocr_script():
    """把内嵌的 OCR 脚本写到 appdata，返回路径；内容变了会自动更新。"""
    try:
        os.makedirs(os.path.dirname(_OCR_SCRIPT_PATH), exist_ok=True)
        if os.path.isfile(_OCR_SCRIPT_PATH):
            try:
                with open(_OCR_SCRIPT_PATH, "r", encoding="utf-8-sig",
                          newline="") as f:
                    cur = f.read().replace("\r\n", "\n")
                if cur == _OCR_PS:
                    return _OCR_SCRIPT_PATH
            except Exception:
                pass
        tmp = _OCR_SCRIPT_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8-sig", newline="\r\n") as f:
            f.write(_OCR_PS)
        os.replace(tmp, _OCR_SCRIPT_PATH)
        return _OCR_SCRIPT_PATH
    except Exception:
        return None


def screen_scale():
    """DPI 缩放系数：Tk 坐标（逻辑像素）→ 屏幕截图（物理像素）。

    程序没有声明 DPI 感知，Windows 在 125% / 150% 缩放下会把坐标虚拟化；
    截图必须乘回这个系数，取词框才和屏幕区域严格对齐。
    """
    try:
        u = ctypes.windll.user32
        g = ctypes.windll.gdi32
        u.GetDC.restype = ctypes.c_void_p
        g.GetDeviceCaps.argtypes = [ctypes.c_void_p, ctypes.c_int]
        hdc = u.GetDC(0)
        if not hdc:
            return 1.0
        try:
            phys = int(g.GetDeviceCaps(hdc, 8))       # HORZRES
        finally:
            u.ReleaseDC(0, hdc)
        virt = int(u.GetSystemMetrics(0))             # SM_CXSCREEN
        if phys > 0 and virt > 0:
            return max(1.0, min(4.0, phys / float(virt)))
    except Exception:
        pass
    return 1.0


def grab_region(x, y, w, h):
    """按 Tk 屏幕坐标截一块图，返回 PIL.Image；失败返回 None。"""
    try:
        from PIL import ImageGrab
    except Exception:
        return None
    try:
        s = screen_scale()
        u = ctypes.windll.user32
        vx = int(u.GetSystemMetrics(76))              # SM_XVIRTUALSCREEN
        vy = int(u.GetSystemMetrics(77))              # SM_YVIRTUALSCREEN
        box = (int(round(x * s)) - vx, int(round(y * s)) - vy,
               int(round((x + w) * s)) - vx, int(round((y + h) * s)) - vy)
        if box[2] - box[0] < 2 or box[3] - box[1] < 2:
            return None
        try:
            return ImageGrab.grab(bbox=box, all_screens=True)
        except Exception:
            return ImageGrab.grab(bbox=box)
    except Exception:
        return None


def grab_primary():
    """截主屏幕（全屏框选用的底图），失败返回 None。"""
    try:
        from PIL import ImageGrab
        return ImageGrab.grab(all_screens=False)
    except Exception:
        return None


def run_windows_ocr(image, langs=None):
    """调 Windows OCR 识别 PIL 图片，返回 {'ok':bool,'items':[...],'error':str}。"""
    langs = list(langs or OCR_ENGINE_LANGS)
    try:
        os.makedirs(_OCR_TMP_DIR, exist_ok=True)
    except Exception as e:
        return {"ok": False, "items": [], "error": "无法创建临时目录：%s" % e}
    script = _ensure_ocr_script()
    if not script:
        return {"ok": False, "items": [], "error": "OCR 脚本写入失败"}
    ps = _powershell_path()
    if not ps:
        return {"ok": False, "items": [], "error": "找不到 Windows PowerShell"}
    stem = "shot_%d_%d" % (os.getpid(), time.time_ns() % 1000000000)
    img_path = os.path.join(_OCR_TMP_DIR, stem + ".png")
    out_path = os.path.join(_OCR_TMP_DIR, stem + ".json")
    try:
        image.convert("RGB").save(img_path, "PNG")
    except Exception as e:
        return {"ok": False, "items": [], "error": "保存截图失败：%s" % e}

    cmd = [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-File", script, "-ImagePath", img_path, "-OutPath", out_path,
           "-Langs", ",".join(langs)]
    si = None
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
    try:
        with _OCR_RUN_LOCK:
            proc = subprocess.run(
                cmd, cwd=BASE, capture_output=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                startupinfo=si)
        if proc.returncode != 0:
            err = (proc.stderr or b"").decode("utf-8", "ignore").strip()
            return {"ok": False, "items": [],
                    "error": "Windows OCR 调用失败：%s" % (err[-400:] or proc.returncode)}
        with open(out_path, "r", encoding="utf-8-sig") as f:
            items = json.load(f)
        if isinstance(items, dict):
            items = [items]
        return {"ok": True, "items": items or [], "error": ""}
    except subprocess.TimeoutExpired:
        return {"ok": False, "items": [], "error": "Windows OCR 超时"}
    except Exception as e:
        return {"ok": False, "items": [], "error": "Windows OCR 出错：%s" % e}
    finally:
        for p in (img_path, out_path):
            try:
                os.remove(p)
            except Exception:
                pass


def _clean_ocr_line(text):
    """清掉 Windows OCR 在汉字/假名之间塞的空格和多余空白。"""
    t = str(text or "").replace("\u00a0", " ").strip()
    if not t:
        return ""
    t = _OCR_CJK_SPACE_RE.sub("", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    return t.strip()


def _line_script(text):
    """判断一行文字更像哪种语言：看假名/汉字/拉丁字母的比例。

    Windows 的日文引擎读中文时偶尔会蹦出一两个假名，不能一看到假名就当日文；
    假名要够多（或相对汉字比例够高）才算日文。
    """
    kana = len(_KANA_RE.findall(text))
    cjk = len(_CJK_RE.findall(text))
    latin = len(re.findall(r"[A-Za-z]", text))
    if kana and kana * 5 >= cjk and kana * 3 >= latin:
        return "ja"
    if cjk and cjk * 2 >= latin:
        return "zh"
    return "en"


def _pick_ocr_line(items):
    """同一行有多个语种的识别结果时，按书写系统挑最合适的那条。"""
    if not items:
        return None
    want = [_line_script(it["text"]) for it in items]
    for script, prefix in (("ja", "ja"), ("zh", "zh"), ("en", "en")):
        if script in want:
            for it in items:
                if _line_script(it["text"]) == script and \
                        it["lang"].lower().startswith(prefix):
                    return it
            for it in items:
                if _line_script(it["text"]) == script:
                    return it
    return items[0]


def text_lang(text):
    """按假名/汉字/拉丁字母比例判断一段文字主要是什么语种。"""
    kana = len(_KANA_RE.findall(text))
    cjk = len(_CJK_RE.findall(text))
    latin = len(re.findall(r"[A-Za-z]", text))
    if kana and kana * 5 >= cjk and kana * 3 >= latin:
        return "ja"
    if cjk * 2 >= latin:
        return "zh"
    return "en"


def merge_ocr_results(items):
    """把多语种 OCR 的逐行结果按位置合并，返回 (文本, 语种, 行列表)。"""
    cand = []
    for item in items or []:
        if not item.get("ok"):
            continue
        tag = str(item.get("lang") or "")
        for ln in item.get("lines") or []:
            txt = _clean_ocr_line(ln.get("text"))
            if not txt:
                continue
            try:
                y = float(ln.get("y") or 0.0)
                h = float(ln.get("h") or 0.0)
            except Exception:
                y, h = 0.0, 0.0
            if h <= 0:
                h = 18.0
            cand.append({"lang": tag, "text": txt, "y": y + h / 2.0, "h": h})
    if not cand:
        return "", None, []

    cand.sort(key=lambda c: (c["y"], c["text"]))
    groups = []
    for c in cand:
        hit = None
        for g in groups:
            if abs(c["y"] - g["y"]) <= max(10.0, 0.7 * max(c["h"], g["h"])):
                hit = g
                break
        if hit is None:
            groups.append({"y": c["y"], "h": c["h"], "items": [c]})
        else:
            hit["items"].append(c)
            n = len(hit["items"])
            hit["y"] = (hit["y"] * (n - 1) + c["y"]) / n
            hit["h"] = max(hit["h"], c["h"])

    lines, seen = [], set()
    for g in groups:
        pick = _pick_ocr_line(g["items"])
        if not pick:
            continue
        key = re.sub(r"\s+", "", pick["text"]).lower()
        if not key or key in seen:
            continue
        seen.add(key)
        lines.append(pick)
    if not lines:
        return "", None, []
    # 控制长度：截断时行列表和文本一起截，避免“显示 1200 字、翻译却拿到整屏”
    kept, total = [], 0
    for ln in lines:
        add = len(ln["text"]) + 1
        if kept and total + add > OCR_MAX_CHARS:
            break
        kept.append(ln)
        total += add
    lines = kept or lines[:1]
    text = "\n".join(ln["text"] for ln in lines).strip()
    if len(text) > OCR_MAX_CHARS:
        text = text[:OCR_MAX_CHARS].rstrip()
    return text, text_lang("".join(ln["text"] for ln in lines)), lines


# ---- PP-OCRv5：本地 ONNX（CPU）文字检测 + 识别
#
# 纯 numpy + onnxruntime 实现，不引 opencv/paddle：
#   1. DB 检测模型输出文字区域概率图，按行/列投影切出每行文字框；
#   2. CTC 识别模型逐行识别（48px 高），一个模型覆盖 中/英/日；
#   3. 用识别置信度过滤掉图标、边框等误检。
# 游戏里的横向对话/UI 文字足够；竖排/大角度旋转文字不支持。
_PPOCR_ENGINE = None
_PPOCR_ENGINE_LOCK = threading.Lock()


def _clean_ppocr_text(text):
    t = str(text or "").replace("\u3000", " ").strip()
    if not t:
        return ""
    t = _OCR_CJK_SPACE_RE.sub("", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    return t.strip()


class PpocrEngine:
    """PP-OCRv5 移动端（ONNX · CPU）：DB 检测 + CTC 识别。

    模型约 22MB，单次取词 0.1–0.3 秒；比 Windows OCR 对游戏字体/中文更准，
    而且中/英/日混排时每一行会按书写系统自动标语种。
    """

    def __init__(self, log=print):
        self.log = log
        self.det = None
        self.rec = None
        self.det_in = None
        self.rec_in = None
        self.chars = None
        self.lock = threading.Lock()
        self.run_lock = threading.Lock()

    @property
    def ready(self):
        return self.rec is not None

    def load(self):
        with self.lock:
            if self.rec is not None:
                return True
            import onnxruntime as ort
            d = ensure_ppocr(self.log)
            so = ort.SessionOptions()
            threads = max(1, min(4, (os.cpu_count() or 4) - 2))
            so.intra_op_num_threads = threads
            so.inter_op_num_threads = 1
            so.log_severity_level = 3
            t0 = time.time()
            self.det = ort.InferenceSession(
                os.path.join(d, PPOCR_DET), sess_options=so,
                providers=["CPUExecutionProvider"])
            self.rec = ort.InferenceSession(
                os.path.join(d, PPOCR_REC), sess_options=so,
                providers=["CPUExecutionProvider"])
            self.det_in = self.det.get_inputs()[0].name
            self.rec_in = self.rec.get_inputs()[0].name
            with open(os.path.join(d, PPOCR_DICT), "r", encoding="utf-8") as f:
                table = f.read().splitlines()
            # CTC 输出：0 = blank，1..N = 字典，N+1 = 空格
            self.chars = [""] + table + [" "]
            self.log("屏幕取词模型 PP-OCRv5 已加载（%d 字 · CPU %d 线程 · %.1fs）"
                     % (len(table), threads, time.time() - t0))
            return True

    def _detect(self, img):
        from PIL import Image
        w, h = img.size
        limit = 960
        ratio = 1.0 if max(w, h) <= limit else limit / float(max(w, h))
        nw = max(32, int(round(w * ratio / 32.0)) * 32)
        nh = max(32, int(round(h * ratio / 32.0)) * 32)
        im = img.convert("RGB").resize((nw, nh), Image.BICUBIC)
        a = np.asarray(im).astype(np.float32) / 255.0
        a = ((a - np.array([0.485, 0.456, 0.406], dtype=np.float32))
             / np.array([0.229, 0.224, 0.225], dtype=np.float32))
        a = a.transpose(2, 0, 1)[None]
        out = self.det.run([self.det.get_outputs()[0].name],
                           {self.det_in: a})[0]
        return out[0, 0], nw / float(max(1, w)), nh / float(max(1, h))

    def _boxes(self, img):
        prob, sx, sy = self._detect(img)
        mask = prob > 0.3
        h, w = mask.shape
        if h < 4 or w < 4:
            return []
        row_counts = mask.sum(axis=1)
        rows = row_counts >= max(2, int(w * 0.002))
        bands = []
        y = 0
        while y < h:
            if not rows[y]:
                y += 1
                continue
            y0 = y
            while y < h and rows[y]:
                y += 1
            if y - y0 >= 3:
                bands.append((y0, y))
        boxes = []
        for y0, y1 in bands:
            cols = mask[y0:y1].any(axis=0)
            runs = []
            x = 0
            while x < w:
                if not cols[x]:
                    x += 1
                    continue
                x0 = x
                while x < w and cols[x]:
                    x += 1
                if x - x0 >= 2:
                    runs.append([x0, y0, x, y1])
            if not runs:
                continue
            # 同一行里被空格切开的几段合并（间距小于约一个字高才并）
            merged = [runs[0]]
            for b in runs[1:]:
                gap = b[0] - merged[-1][2]
                if gap < max(8, 0.9 * (y1 - y0)):
                    merged[-1][2] = b[2]
                    merged[-1][1] = min(merged[-1][1], b[1])
                    merged[-1][3] = max(merged[-1][3], b[3])
                else:
                    merged.append(b)
            for x0, by0, x1, by1 in merged:
                if x1 - x0 < 3 or by1 - by0 < 3:
                    continue
                if float(prob[by0:by1, x0:x1].mean()) < 0.3:
                    continue
                bh = by1 - by0
                pad_y = max(2, int(round(bh * 0.35)))
                pad_x = max(2, int(round(bh * 0.35)))
                X0 = max(0, int(round(x0 / sx)) - pad_x)
                Y0 = max(0, int(round(by0 / sy)) - pad_y)
                X1 = min(img.width, int(round(x1 / sx)) + pad_x)
                Y1 = min(img.height, int(round(by1 / sy)) + pad_y)
                if X1 - X0 >= 4 and Y1 - Y0 >= 4:
                    boxes.append((X0, Y0, X1, Y1))
        return boxes

    def _recognize(self, img, box):
        from PIL import Image
        crop = img.crop(box).convert("RGB")
        w, h = crop.size
        if w < 4 or h < 3:
            return "", 0.0
        img_h = 48
        img_w = max(8, min(1600, int(round(w * img_h / float(h)))))
        im = crop.resize((img_w, img_h), Image.BICUBIC)
        a = np.asarray(im).astype(np.float32) / 255.0
        a = (a - 0.5) / 0.5
        a = a.transpose(2, 0, 1)[None]
        out = self.rec.run([self.rec.get_outputs()[0].name],
                           {self.rec_in: a})[0][0]
        # 模型输出已经是每帧的 softmax 概率（行和 = 1），不要再 softmax 一次
        probs = out
        idx = probs.argmax(axis=1)
        maxp = probs.max(axis=1)
        chars, confs = [], []
        prev = -1
        for i, k in enumerate(idx):
            k = int(k)
            if k != 0 and k != prev and 0 <= k < len(self.chars):
                ch = self.chars[k]
                if ch:
                    chars.append(ch)
                    confs.append(float(maxp[i]))
            prev = k
        text = _clean_ppocr_text("".join(chars))
        return text, (float(np.mean(confs)) if confs else 0.0)

    def ocr(self, img):
        self.load()
        with self.run_lock:
            boxes = self._boxes(img)
            lines, seen = [], set()
            for box in boxes:
                text, conf = self._recognize(img, box)
                if not text or conf < 0.3:
                    continue
                key = re.sub(r"\s+", "", text).lower()
                if not key or key in seen:
                    continue
                seen.add(key)
                code = text_lang(text)
                tag = {"en": "en-US", "ja": "ja", "zh": "zh-Hans-CN"}.get(
                    code, "en-US")
                lines.append({"lang": tag, "text": text, "conf": conf,
                              "box": box, "y": (box[1] + box[3]) / 2.0,
                              "h": box[3] - box[1]})
            if not lines:
                return "", None, []
            lines.sort(key=lambda ln: (ln["box"][1], ln["box"][0]))
            kept, total = [], 0
            for ln in lines:
                add = len(ln["text"]) + 1
                if kept and total + add > OCR_MAX_CHARS:
                    break
                kept.append(ln)
                total += add
            lines = kept
            text = "\n".join(ln["text"] for ln in lines)
            return text, text_lang(text), lines


def ppocr_ocr(image, log=print):
    """用 PP-OCRv5 识别一张图，返回 (text, lang, lines)。"""
    global _PPOCR_ENGINE
    with _PPOCR_ENGINE_LOCK:
        if _PPOCR_ENGINE is None:
            _PPOCR_ENGINE = PpocrEngine(log)
        eng = _PPOCR_ENGINE
    try:
        return eng.ocr(image)
    except Exception:
        # 加载/推理失败就把单例丢掉，下次重新加载（例如模型刚下载完）
        with _PPOCR_ENGINE_LOCK:
            if _PPOCR_ENGINE is eng:
                _PPOCR_ENGINE = None
        raise


def unload_ppocr():
    """释放 PP-OCR 的 ONNX 会话（卸载模型/换引擎前调用，避免文件被占用）。"""
    global _PPOCR_ENGINE
    with _PPOCR_ENGINE_LOCK:
        eng = _PPOCR_ENGINE
        _PPOCR_ENGINE = None
    if eng is not None:
        try:
            eng.det = None
            eng.rec = None
            eng.chars = None
        except Exception:
            pass
        try:
            import gc
            gc.collect()
        except Exception:
            pass


def ocr_langs_for(mode="auto", follow_lang=None):
    """取词语言设置 → Windows OCR 语言标签列表（以及要强制使用的语种代码）。"""
    mode = str(mode or "auto").strip().lower()
    if mode == "follow":
        code = str(follow_lang or "auto").strip().lower()
        if code in OCR_ENGINE_BY_CODE:
            return [OCR_ENGINE_BY_CODE[code]], code
        return list(OCR_ENGINE_LANGS), None
    if mode in OCR_ENGINE_BY_CODE:
        return [OCR_ENGINE_BY_CODE[mode]], mode
    return list(OCR_ENGINE_LANGS), None


def perform_ocr(image, mode="auto", follow_lang=None, engine=None, log=print):
    """截图 → 取词引擎 → (text, lang, lines, error)。

    engine: ppocr / windows / auto；auto 优先 PP-OCRv5，失败退回 Windows OCR。
    """
    engine = str(engine or "ppocr").strip().lower()
    if engine not in ("ppocr", "windows", "auto"):
        engine = "auto"

    pp_err = None
    if engine in ("ppocr", "auto"):
        if ppocr_onnx_ready():
            try:
                text, lang, lines = ppocr_ocr(image, log)
                if text:
                    return text, lang, lines, ""
                pp_err = "没有识别到文字"
            except Exception as e:
                pp_err = "PP-OCRv5 出错：%s" % e
                try:
                    log("PP-OCRv5 取词失败：%s" % e)
                except Exception:
                    pass
        else:
            pp_err = "缺少 onnxruntime / Pillow"
        if engine == "ppocr":
            return "", None, [], pp_err or "PP-OCRv5 不可用"
        if pp_err:
            try:
                log("PP-OCRv5 不可用（%s），改用 Windows OCR。" % pp_err)
            except Exception:
                pass

    if not windows_ocr_ready():
        return "", None, [], "Windows OCR 需要 Pillow 和 Windows PowerShell"
    langs, forced = ocr_langs_for(mode, follow_lang)
    res = run_windows_ocr(image, langs)
    if not res.get("ok"):
        return "", None, [], res.get("error") or "OCR 调用失败"
    text, lang, lines = merge_ocr_results(res.get("items") or [])
    if not text:
        detail = "；".join("%s: %s" % (it.get("lang"), it.get("error"))
                          for it in res.get("items") or [] if it.get("error"))
        return "", None, [], "没有识别到文字" + ("（%s）" % detail if detail else "")
    if forced:
        lang = forced
    return text, lang, lines, ""


def translate_ocr_lines(engine, text, lang, lines, scope="ocr"):
    """按行语种分组翻译：英/中/日混排时，各自用对应语种翻，别一锅端。

    连续同语种的行合成一段（保留上下文），不同语种之间再拼回去，顺序不变。
    """
    groups = []
    for ln in lines or []:
        code = OCR_CODE_BY_ENGINE.get(str(ln.get("lang") or ""), lang or "en")
        if groups and groups[-1][0] == code:
            groups[-1][1].append(ln.get("text") or "")
        else:
            groups.append((code, [ln.get("text") or ""]))
    groups = [(c, t) for c, t in groups if any(x.strip() for x in t)]
    if not groups:
        return engine.translate(text, lang or "en", scope=scope) or ""
    if len(groups) == 1:
        return engine.translate("\n".join(groups[0][1]), groups[0][0],
                                scope=scope) or ""
    outs = []
    for code, texts in groups:
        chunk = "\n".join(texts)
        outs.append(engine.translate(chunk, code, scope=scope) or chunk)
    return "\n".join(outs)


# ---------------------------------------------------------------- 字幕黑边（真 per-pixel alpha）
#
# Tk 的 Text 只能把文字画在窗口里，"黑边"只是抗锯齿留下的一圈毛边，粗细跟着
# 字形栅格化变化，边缘会抖成锯齿，也没法真正描边。这里单独开一个原生分层窗口：
# 用 GDI 把每条可见文字在周围 1~2 像素的偏移上各画一遍，取亮度当 alpha，
# 再用 UpdateLayeredWindow 贴到文字层下面。字形来自和 Tk 相同的 GDI 字体，
# 位置也用 Tk 的 bbox / 基线，所以黑边和正文严格对齐；边缘是真正的逐像素
# alpha，能和游戏画面平滑混合，接近影视字幕的描边效果。

try:
    _SUB_U32 = ctypes.WinDLL("user32")
    _SUB_G32 = ctypes.WinDLL("gdi32")
    _SUB_K32 = ctypes.WinDLL("kernel32")
except Exception:                       # 非 Windows 环境：直接禁用描边
    _SUB_U32 = _SUB_G32 = _SUB_K32 = None

_SUB_WS_POPUP = 0x80000000
_SUB_WS_EX_LAYERED = 0x00080000
_SUB_WS_EX_TRANSPARENT = 0x00000020
_SUB_WS_EX_TOOLWINDOW = 0x00000080
_SUB_WS_EX_TOPMOST = 0x00000008
_SUB_WS_EX_NOACTIVATE = 0x08000000
_SUB_ULW_ALPHA = 0x00000002
_SUB_SW_SHOWNOACTIVATE = 4
_SUB_SWP_NOACTIVATE = 0x0010


class _SUB_BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte),
                ("AlphaFormat", ctypes.c_ubyte)]


class _SUB_BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_long),
                ("biHeight", ctypes.c_long), ("biPlanes", ctypes.c_uint16),
                ("biBitCount", ctypes.c_uint16), ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", ctypes.c_uint32),
                ("biClrImportant", ctypes.c_uint32)]


class _SUB_BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _SUB_BITMAPINFOHEADER), ("bmiColors", ctypes.c_uint32 * 3)]


_SUB_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint,
                                  ctypes.c_size_t, ctypes.c_ssize_t)


class _SUB_WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("style", ctypes.c_uint),
                ("lpfnWndProc", _SUB_WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", ctypes.c_void_p),
                ("hIcon", ctypes.c_void_p), ("hCursor", ctypes.c_void_p),
                ("hbrBackground", ctypes.c_void_p), ("lpszMenuName", ctypes.c_wchar_p),
                ("lpszClassName", ctypes.c_wchar_p), ("hIconSm", ctypes.c_void_p)]


def _sub_wndproc(hwnd, msg, wparam, lparam):
    try:
        return _SUB_U32.DefWindowProcW(hwnd, msg, wparam, lparam)
    except Exception:
        return 0


if _SUB_U32 is not None:
    _SUB_U32.CreateWindowExW.restype = ctypes.c_void_p
    _SUB_U32.CreateWindowExW.argtypes = [
        ctypes.c_uint32, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    _SUB_U32.RegisterClassExW.restype = ctypes.c_uint16
    _SUB_U32.RegisterClassExW.argtypes = [ctypes.c_void_p]
    _SUB_U32.GetDC.restype = ctypes.c_void_p
    _SUB_U32.GetDC.argtypes = [ctypes.c_void_p]
    _SUB_U32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _SUB_U32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_uint]
    _SUB_U32.GetAncestor.restype = ctypes.c_void_p
    _SUB_U32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    _SUB_U32.DefWindowProcW.restype = ctypes.c_ssize_t
    _SUB_U32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                        ctypes.c_size_t, ctypes.c_ssize_t]
    _SUB_U32.UpdateLayeredWindow.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32]
    _SUB_K32.GetModuleHandleW.restype = ctypes.c_void_p
    _SUB_K32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
    _SUB_G32.CreateCompatibleDC.restype = ctypes.c_void_p
    _SUB_G32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    _SUB_G32.CreateDIBSection.restype = ctypes.c_void_p
    _SUB_G32.CreateDIBSection.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_uint32]
    _SUB_G32.SelectObject.restype = ctypes.c_void_p
    _SUB_G32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _SUB_G32.DeleteObject.argtypes = [ctypes.c_void_p]
    _SUB_G32.CreateFontW.restype = ctypes.c_void_p
    _SUB_G32.CreateFontW.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_wchar_p]
    _SUB_G32.SetBkMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _SUB_G32.SetTextColor.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    _SUB_G32.SetTextAlign.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    _SUB_G32.TextOutW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_wchar_p, ctypes.c_int]

# 原文里的中日韩字会被拆到单独的中文字体标签（en_cjk / ocr_en_cjk ...）；
# 这里只负责判断字符是不是中日韩字，供插入时拆分使用。
def _sub_is_cjk(ch):
    try:
        o = ord(ch)
    except Exception:
        return False
    return (0x2E80 <= o <= 0x9FFF or 0xAC00 <= o <= 0xD7AF
            or 0xF900 <= o <= 0xFAFF or 0xFF00 <= o <= 0xFFEF
            or 0x20000 <= o <= 0x2FA1F)


class SubtitleOutline:
    """影视字幕风格的黑边层（独立分层窗口，per-pixel alpha）。

    - 字形用和 Tk 同一个 GDI 字体、同一个基线和 x 起点，黑边和正文严格对齐；
    - 把同一行文字在周围 1~2px 的偏移上各画一遍，取亮度当 alpha，形成均匀描边；
    - 用 UpdateLayeredWindow 输出，边缘和游戏画面做真正的抗锯齿混合。
    """

    def __init__(self, text_widget, overlay):
        self.tw = text_widget
        self.ov = overlay
        self.ok = False
        self.hwnd = None
        self._proc = None
        self._fonts = {}
        self._font_specs = {}
        self._offsets = {}
        self._screen_dc = None
        self._mem_dc = None
        self._dib = None
        self._bits = None
        self._old = None
        self._size = (0, 0)
        if _SUB_U32 is None:
            return
        try:
            self._create()
            self.ok = True
        except Exception:
            self.ok = False

    # ---- 原生窗口
    def _create(self):
        hinst = _SUB_K32.GetModuleHandleW(None)
        cls = _SUB_WNDCLASSEXW()
        cls.cbSize = ctypes.sizeof(_SUB_WNDCLASSEXW)
        self._proc = _SUB_WNDPROC(_sub_wndproc)
        cls.lpfnWndProc = self._proc
        cls.hInstance = hinst
        cls.lpszClassName = "DshSubtitleOutline"
        _SUB_U32.RegisterClassExW(ctypes.byref(cls))   # 类已存在也没关系
        ex = (_SUB_WS_EX_LAYERED | _SUB_WS_EX_TRANSPARENT | _SUB_WS_EX_TOOLWINDOW
              | _SUB_WS_EX_TOPMOST | _SUB_WS_EX_NOACTIVATE)
        self.hwnd = _SUB_U32.CreateWindowExW(
            ex, "DshSubtitleOutline", "", _SUB_WS_POPUP, 0, 0, 10, 10,
            None, None, hinst, None)
        if not self.hwnd:
            raise ctypes.WinError()
        self._screen_dc = _SUB_U32.GetDC(None)
        self._mem_dc = _SUB_G32.CreateCompatibleDC(self._screen_dc)
        if not self._mem_dc:
            raise ctypes.WinError()

    def _ensure(self, w, h):
        if self._size == (w, h) and self._dib:
            return
        if self._dib:
            _SUB_G32.SelectObject(self._mem_dc, self._old)
            _SUB_G32.DeleteObject(self._dib)
            self._dib = self._bits = None
        bmi = _SUB_BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_SUB_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h          # 自上而下
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0
        bits = ctypes.c_void_p()
        self._dib = _SUB_G32.CreateDIBSection(
            self._mem_dc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not self._dib:
            raise ctypes.WinError()
        self._bits = bits
        self._old = _SUB_G32.SelectObject(self._mem_dc, self._dib)
        self._size = (w, h)

    # ---- 字体 / 描边宽度
    def _font_spec(self, tag):
        if tag in self._font_specs:
            return self._font_specs[tag]
        try:
            import tkinter.font as tkfont
            base = tag[:-5] if tag.endswith("@cjk") else tag
            spec = self.tw.tag_cget(base, "font") or ""
            if not spec:
                spec = self.tw.cget("font")
            f = tkfont.Font(root=self.tw, font=spec)
            act = f.actual()
            fam = act["family"]
            key = (fam, int(act["size"]), act["weight"] == "bold")
        except Exception:
            key = ("Microsoft YaHei UI", 14, False)
        self._font_specs[tag] = key
        return key

    def _hfont(self, tag):
        key = self._font_spec(tag)
        if key in self._fonts:
            return self._fonts[key]
        hf = None
        try:
            fam, size, bold = key
            scaling = float(self.tw.tk.call("tk", "scaling"))
            px = max(5, int(round(abs(size) * (scaling if size > 0 else 1.0))))
            hf = _SUB_G32.CreateFontW(
                -px, 0, 0, 0, 700 if bold else 400, 0, 0, 0,
                1, 0, 0, 2, 0, fam)      # DEFAULT_CHARSET / PROOF_QUALITY（灰度 AA）
        except Exception:
            hf = None
        self._fonts[key] = hf
        return hf

    def invalidate_fonts(self):
        for hf in list(self._fonts.values()):
            try:
                if hf:
                    _SUB_G32.DeleteObject(hf)
            except Exception:
                pass
        self._fonts.clear()
        self._font_specs.clear()
        self._offsets.clear()

    def _off(self, tag):
        key = self._font_spec(tag)
        if key in self._offsets:
            return self._offsets[key]
        offs = [(0, 0)]
        try:
            scaling = float(self.tw.tk.call("tk", "scaling"))
            px = abs(int(key[1])) * (scaling if key[1] > 0 else 1.0)
            # 影视字幕描边约占字高的 5~7%：19px 字号用 1px，27px 用 2px
            r = max(1, min(3, int(round(px / 16.0))))
        except Exception:
            r = 1
        offs = [(dx, dy) for dx in range(-r, r + 1) for dy in range(-r, r + 1)
                if dx or dy]
        self._offsets[key] = offs
        return offs

    # ---- 几何 / 层级
    def _ov_hwnd(self):
        wid = self.ov.winfo_id()
        return _SUB_U32.GetAncestor(wid, 2) or wid

    def place(self, x, y, w, h):
        """贴到文字层正下方（同时更新位置/大小）。"""
        if not self.ok:
            return
        try:
            _SUB_U32.SetWindowPos(self.hwnd, self._ov_hwnd(), int(x), int(y),
                                  max(1, int(w)), max(1, int(h)), _SUB_SWP_NOACTIVATE)
        except Exception:
            pass

    def show(self):
        if self.ok:
            try:
                _SUB_U32.ShowWindow(self.hwnd, _SUB_SW_SHOWNOACTIVATE)
            except Exception:
                pass

    def hide(self):
        if self.ok:
            try:
                _SUB_U32.ShowWindow(self.hwnd, 0)
            except Exception:
                pass

    def destroy(self):
        if self.ok and self.hwnd:
            try:
                _SUB_U32.DestroyWindow(self.hwnd)
            except Exception:
                pass
        self.ok = False

    # ---- 渲染
    def _runs(self):
        tw = self.tw
        runs = []
        # 语音字幕、屏幕取词字幕、以及原文里单独拆出来的中日韩字都要描边。
        tags = ("zh", "en", "ts", "lang", "preview_en", "preview_zh",
                "ocr_tag", "ocr_zh", "ocr_en",
                "en_cjk", "preview_en_cjk", "ocr_en_cjk")
        try:
            tw.update_idletasks()
        except Exception:
            pass
        try:
            tx = tw.winfo_rootx() - self.ov.winfo_rootx()
            ty = tw.winfo_rooty() - self.ov.winfo_rooty()
            h = max(1, tw.winfo_height())
            y = 0
            guard = 0
            prev = None
            while y < h and guard < 240:
                guard += 1
                idx = tw.index("@0,%d" % int(y))
                info = tw.dlineinfo(idx)
                if not info:
                    y += 8
                    continue
                _x, dy, _w, lh, base = info
                if prev is not None and dy <= prev:
                    break
                prev = dy
                end = tw.index("%s display lineend" % idx)
                base_y = ty + dy + base
                i = idx
                g2 = 0
                while tw.compare(i, "<", end) and g2 < 2000:
                    g2 += 1
                    tag = next((t for t in tw.tag_names(i) if t in tags), None)
                    if tag is None:
                        i = tw.index("%s+1c" % i)
                        continue
                    j = i
                    g3 = 0
                    while tw.compare(j, "<", end) and g3 < 2000:
                        g3 += 1
                        t2 = next((t for t in tw.tag_names(j) if t in tags), None)
                        if t2 != tag:
                            break
                        j = tw.index("%s+1c" % j)
                    b = tw.bbox(i)
                    text = tw.get(i, j)
                    if b and text:
                        runs.append((int(b[0] + tx), int(base_y), text, tag))
                    i = j
                y = dy + lh
        except Exception:
            pass
        return runs

    def _paint(self, runs, core_only=False):
        """把可见文字画进 DIB：core_only=True 只画字形本体，否则画各偏移的并集。"""
        w, h = self._size
        ctypes.memset(self._bits, 0, w * h * 4)
        _SUB_G32.SetBkMode(self._mem_dc, 1)          # TRANSPARENT
        _SUB_G32.SetTextColor(self._mem_dc, 0xFFFFFF)
        _SUB_G32.SetTextAlign(self._mem_dc, 0x18)    # TA_LEFT | TA_BASELINE
        for (x, y, text, tag) in runs:
            hf = self._hfont(tag)
            if not hf:
                continue
            _SUB_G32.SelectObject(self._mem_dc, hf)
            n = len(text.encode("utf-16-le")) // 2
            if n <= 0:
                continue
            if core_only:
                offs = ((0, 0),)
            else:
                offs = ((0, 0),) + tuple(self._off(tag))
            for dx, dy in offs:
                _SUB_G32.TextOutW(self._mem_dc, x + dx, y + dy, text, n)
        arr = np.frombuffer(ctypes.string_at(self._bits, w * h * 4),
                            dtype=np.uint8).reshape((h, w, 4))
        return arr[:, :, :3].max(axis=2).copy()

    def render(self, alpha=1.0):
        if not self.ok:
            return
        try:
            if not self.ov.winfo_ismapped():
                return
            w = max(1, self.ov.winfo_width())
            h = max(1, self.ov.winfo_height())
            if w < 20 or h < 30:
                return
            runs = self._runs()
            self._ensure(w, h)
            union = self._paint(runs, core_only=False)
            core = self._paint(runs, core_only=True)
            # 只保留字形外侧那一圈：并集减掉字形本身。这样文字半透明时
            # 底色不会透出一块黑，只有描边是黑的。
            ring = np.clip(union.astype(np.int16) - core.astype(np.int16), 0, 255)
            a = ring.astype(np.uint8)
            if alpha < 0.999:
                k = max(0, min(255, int(round(float(alpha) * 255))))
                a = (a.astype(np.uint16) * k // 255).astype(np.uint8)
            # 1px 偏移描边的外缘会有一点台阶感，轻微柔化后更接近影视字幕的描边
            try:
                from PIL import Image as _PILImage, ImageFilter as _PILFilter
                a = np.asarray(_PILImage.fromarray(a, "L").filter(
                    _PILFilter.GaussianBlur(0.5)))
            except Exception:
                pass
            out = np.zeros((h, w, 4), dtype=np.uint8)
            out[:, :, 3] = a
            ctypes.memmove(self._bits, out.tobytes(), w * h * 4)
            blend = _SUB_BLENDFUNCTION(0, 0, 255, 1)     # AC_SRC_ALPHA
            pt_dst = ctypes.c_long * 2
            dst = pt_dst(self.ov.winfo_rootx(), self.ov.winfo_rooty())
            size = (ctypes.c_long * 2)(w, h)
            src = (ctypes.c_long * 2)(0, 0)
            _SUB_U32.UpdateLayeredWindow(
                self.hwnd, self._screen_dc, ctypes.byref(dst), ctypes.byref(size),
                self._mem_dc, ctypes.byref(src), 0, ctypes.byref(blend),
                _SUB_ULW_ALPHA)
        except Exception:
            pass


# ---------------------------------------------------------------- 配置

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    raw = {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            cfg.update(raw)
    except Exception:
        raw = {}
    # 老配置只有「翻译方式」中文名，没有 engine_id：回推一次，界面和引擎都用稳定 id
    if not str((raw or {}).get("engine_id") or "").strip():
        cfg["engine_id"] = engine_id_from_text(cfg.get("engine") or "")
    clean = ENGINE_LABELS.get(cfg["engine_id"])
    if clean:
        cfg["engine"] = clean
    if not isinstance(cfg.get("custom_models"), list):
        cfg["custom_models"] = []
    # 老配置的 hotkeys 里没有后加的屏幕取词快捷键：只给这两个补默认值；
    # 已被用户明确清空（存成 ""）的项不会被顶回来。
    hks = cfg.get("hotkeys")
    if not isinstance(hks, dict):
        hks = {}
    for _key in ("ocr", "ocr_pick"):
        hks.setdefault(_key, DEFAULT_CONFIG["hotkeys"][_key])
    cfg["hotkeys"] = hks
    # 算力配置单独归一（补默认值、挡住手改坏的值），返回的是新 dict，
    # 不会去改 DEFAULT_CONFIG 里的那份
    cfg["compute"] = compute_cfg(cfg)
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ---------------------------------------------------------------- 模型目录通用工具
#
# 模型管理窗口靠这几个小工具干活：算体积、安全删除、记录“用户主动卸载过”的标记，
# 以及登记/移除用户自己添加的模型。

REMOVED_MARK = os.path.join(MODELS_DIR, ".removed.json")
ARGOS_PKG_DIR = os.path.join(BASE, "appdata", "argos-translate", "packages")
# 只有这些目录里的文件才允许程序删除，防止误删用户其它文件
DELETE_ROOTS = (MODELS_DIR, os.path.join(BASE, "tools"), ARGOS_PKG_DIR)


def format_size(n):
    """字节数 -> 人能看的体积文本。"""
    n = float(n or 0)
    if n >= 1024 ** 3:
        return "%.2f GB" % (n / 1024 ** 3)
    if n >= 1024 * 1024:
        return "%.0f MB" % (n / 1048576.0)
    if n > 0:
        return "%.1f MB" % (n / 1048576.0)
    return "0 MB"


def _norm(path):
    return os.path.normcase(os.path.abspath(path))


def _inside(path, root):
    """path 是否在 root 之内（含 root 本身）。"""
    try:
        p, r = _norm(path), _norm(root)
    except Exception:
        return False
    return p == r or p.startswith(r + os.sep)


def _path_size(path):
    """文件或整个目录的体积（字节）。"""
    try:
        if os.path.isfile(path):
            return os.path.getsize(path)
    except OSError:
        return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def _remove_path(path, retries=5):
    """删除文件或目录（Windows 上只读/被占用时重试几次）。删干净返回 True。

    下载过程中 .part 文件是打开着的，直接删会失败；调用方应先用
    cancel_downloads() + wait_downloads() 让写文件的线程松手。
    """
    if not os.path.exists(path):
        return True
    for attempt in range(max(1, retries)):
        try:
            if os.path.isdir(path):
                # 先把只读属性去掉，rmtree 才不会因为个别文件半途而废
                for root, _dirs, files in os.walk(path):
                    for name in files:
                        try:
                            os.chmod(os.path.join(root, name), stat.S_IWRITE)
                        except OSError:
                            pass

                def onerror(func, p, _exc):
                    try:
                        os.chmod(p, stat.S_IWRITE)
                        func(p)
                    except Exception:
                        pass

                shutil.rmtree(path, onerror=onerror)
            else:
                try:
                    os.remove(path)
                except PermissionError:
                    os.chmod(path, stat.S_IWRITE)
                    os.remove(path)
        except OSError:
            if attempt == max(1, retries) - 1:
                break
            time.sleep(0.3 * (attempt + 1))
            continue
        if not os.path.exists(path):
            return True
    return not os.path.exists(path)


def removed_model_ids():
    """用户主动卸载过的模型 id（这些模型不会再被后台自动下载回来）。"""
    try:
        with open(REMOVED_MARK, "r", encoding="utf-8") as f:
            data = json.load(f)
        return set(x for x in data if isinstance(x, str))
    except Exception:
        return set()


def set_model_removed(mid, removed=True):
    ids = removed_model_ids()
    if removed:
        ids.add(mid)
    else:
        ids.discard(mid)
    try:
        os.makedirs(MODELS_DIR, exist_ok=True)
        with open(REMOVED_MARK, "w", encoding="utf-8") as f:
            json.dump(sorted(ids), f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _require_not_removed(mid, label):
    """已卸载的模型不允许被悄悄下载回来。"""
    if mid in removed_model_ids():
        raise RuntimeError("%s 已在「模型管理」中卸载；如需使用，请在「设置… → 工具」里点「模型管理…」重新安装。"
                           % label)


def argos_package_dirs():
    import glob

    return sorted(glob.glob(os.path.join(ARGOS_PKG_DIR, "translate-en_zh*")))


def argos_ready():
    return bool(argos_package_dirs())


# ---------- 用户自己添加的模型（登记在 config["custom_models"]）

def custom_models(cfg=None, kind=None):
    cfg = cfg if cfg is not None else load_config()
    out = []
    for ent in (cfg.get("custom_models") or []):
        if not isinstance(ent, dict) or not ent.get("id"):
            continue
        if kind and ent.get("kind") != kind:
            continue
        out.append(ent)
    return out


def find_custom_model(mid, kind=None, cfg=None):
    for ent in custom_models(cfg, kind):
        if ent.get("id") == mid:
            return ent
    return None


def unique_model_id(name, cfg=None):
    """把用户起的名字变成不重复的模型 id（也用作 models 下的目录名）。"""
    import re

    cfg = cfg if cfg is not None else load_config()
    base = re.sub(r"[^0-9A-Za-z._-]+", "-", name or "").strip("-._") or "custom"
    used = set(e.get("id") for e in custom_models(cfg))
    mid, i = base, 2
    while mid in used:
        mid = "%s-%d" % (base, i)
        i += 1
    return mid


def add_custom_model(ent, cfg=None):
    cfg = cfg if cfg is not None else load_config()
    lst = list(cfg.get("custom_models") or [])
    lst.append(ent)
    cfg["custom_models"] = lst
    save_config(cfg)
    return ent


def drop_custom_model(mid, cfg=None):
    cfg = cfg if cfg is not None else load_config()
    cfg["custom_models"] = [e for e in (cfg.get("custom_models") or [])
                            if e.get("id") != mid]
    save_config(cfg)


# ---------- 翻译方式（引擎）id

def engine_id_from_text(text):
    """把老配置里的中文名翻译方式回推成稳定 id。"""
    t = text or ""
    if t.startswith(GGUF_ENGINE_PREFIX):
        return t
    if "混元" in t:
        return ENGINE_HYMT3
    if "云端" in t:
        return ENGINE_CLOUD
    if "关闭" in t or "原文" in t:
        return ENGINE_NONE
    return ENGINE_LOCAL


def engine_id_of(cfg):
    cfg = cfg if cfg is not None else load_config()
    eid = (cfg.get("engine_id") or "").strip()
    if not eid:
        eid = engine_id_from_text(cfg.get("engine") or "")
    if eid.startswith(GGUF_ENGINE_PREFIX):
        mid = eid[len(GGUF_ENGINE_PREFIX):]
        if find_custom_model(mid, "mt", cfg) is None:
            return ENGINE_LOCAL          # 自定义模型已被删掉，别卡在一个不存在的引擎上
    if eid not in ENGINE_LABELS and not eid.startswith(GGUF_ENGINE_PREFIX):
        return ENGINE_LOCAL
    return eid


def engine_label_of(cfg):
    """当前翻译方式的“干净”中文名（不带未安装等状态后缀）。"""
    eid = engine_id_of(cfg)
    if eid in ENGINE_LABELS:
        return ENGINE_LABELS[eid]
    if eid.startswith(GGUF_ENGINE_PREFIX):
        ent = find_custom_model(eid[len(GGUF_ENGINE_PREFIX):], "mt", cfg)
        if ent is not None:
            return "GGUF：%s（本地）" % (ent.get("name") or ent["id"])
    return ENGINE_LABELS[ENGINE_LOCAL]


# ---------- 两条链路各自的翻译方式 / 云端接口

SCOPE_LABELS = {"voice": "语音字幕", "ocr": "屏幕取词"}


def scope_label(scope):
    return SCOPE_LABELS.get(scope, "语音字幕")


def cloud_conf(cfg, scope="voice"):
    """取某个链路实际使用的云端配置：专用覆盖 > （取词跟随语音时）语音覆盖 > 共用。

    返回 {'base','model','key'}；专用项的字段留空就自动沿用上一级。
    """
    cfg = cfg if cfg is not None else load_config()
    prefix = "voice_" if scope == "voice" else ("ocr_" if scope == "ocr" else "")
    follow_voice = (scope == "ocr"
                    and not str(cfg.get("ocr_mt_engine_id") or "").strip())

    def pick(field):
        if prefix:
            v = str(cfg.get(prefix + field) or "").strip()
            if v:
                return v
        if follow_voice:
            v = str(cfg.get("voice_" + field) or "").strip()
            if v:
                return v
        return str(cfg.get(field) or "").strip()

    return {
        "base": pick("cloud_base_url")
                or "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": pick("cloud_model") or "qwen-plus",
        "key": pick("cloud_api_key"),
    }


CLOUD_ASR_DEFAULT_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"
CLOUD_ASR_DEFAULT_MODEL = "qwen3-asr-flash"
# Qwen3-ASR-Flash 支持的语言代码（官方 OpenAI 兼容接口）
ASR_CLOUD_LANGS = {"zh", "yue", "en", "ja", "de", "ko", "ru", "fr", "pt",
                   "ar", "it", "es", "hi", "id", "th", "tr", "uk", "vi",
                   "cs", "da", "fil", "fi", "is", "ms", "no", "pl", "sv"}


def cloud_asr_conf(cfg):
    """云端识别配置：专用 Key > 语音云端 Key > 共用云端 Key；地址/模型留空用百炼默认。"""
    cfg = cfg if cfg is not None else load_config()
    base = str(cfg.get("cloud_asr_base_url") or "").strip().rstrip("/")
    if not base:
        base = CLOUD_ASR_DEFAULT_BASE
    elif base.lower().endswith("/chat/completions"):
        base = base[:-len("/chat/completions")].rstrip("/")
    elif not base.lower().startswith(("http://", "https://")):
        base = "https://" + base
    model = str(cfg.get("cloud_asr_model") or "").strip() or CLOUD_ASR_DEFAULT_MODEL
    key = (str(cfg.get("cloud_asr_api_key") or "").strip()
           or str(cfg.get("voice_cloud_api_key") or "").strip()
           or str(cfg.get("cloud_api_key") or "").strip())
    if key.lower().startswith("bearer "):
        key = key[7:].strip()
    return {"base": base, "model": model, "key": key}


def cloud_asr_lang(code):
    """把本程序的语种代码转成 Qwen3-ASR 的语言参数；不支持返回 None（自动）。"""
    code = str(code or "").strip().lower()
    if code in ASR_CLOUD_LANGS:
        return code
    if code == "tl":
        return "fil"
    if code in ("nb", "nn"):
        return "no"
    return None


def engine_id_for(cfg, scope="voice"):
    """某条链路实际使用的翻译方式。

    语音用 engine_id；屏幕取词用 ocr_mt_engine_id，空/无效时跟随语音。
    """
    cfg = cfg if cfg is not None else load_config()
    if scope == "ocr":
        eid = str(cfg.get("ocr_mt_engine_id") or "").strip()
        if eid and eid != "follow":
            if eid.startswith(GGUF_ENGINE_PREFIX):
                mid = eid[len(GGUF_ENGINE_PREFIX):]
                if find_custom_model(mid, "mt", cfg) is not None:
                    return eid
            elif eid in ENGINE_LABELS:
                return eid
    return engine_id_of(cfg)


def engine_label_for(cfg, scope="voice"):
    """某条链路当前翻译方式的名字（取词跟随语音时带说明）。"""
    cfg = cfg if cfg is not None else load_config()
    if scope == "ocr":
        raw = str(cfg.get("ocr_mt_engine_id") or "").strip()
        if not raw or raw == "follow":
            return tr_text(engine_label_of(cfg)) + tr_text("（跟随语音）")
        eid = engine_id_for(cfg, scope)
        if eid in ENGINE_LABELS:
            return ENGINE_LABELS[eid]
        if eid.startswith(GGUF_ENGINE_PREFIX):
            ent = find_custom_model(eid[len(GGUF_ENGINE_PREFIX):], "mt", cfg)
            if ent is not None:
                return "GGUF：%s（本地）" % (ent.get("name") or ent["id"])
    return engine_label_of(cfg)


def engine_choices(cfg=None, scope="voice"):
    """返回 [(下拉框显示名, 引擎 id, 干净名称)]；显示名会标注缺模型/缺密钥状态。

    显示名按当前界面语言翻译，第三项「干净名称」保持中文——它会写进 config 的
    engine 字段，是给老配置兼容用的，不能跟着界面语言变。
    """
    cfg = cfg if cfg is not None else load_config()
    out = []
    for eid in ENGINE_ORDER:
        label = ENGINE_LABELS[eid]
        hint = ""
        if eid == ENGINE_HYMT3:
            if not hymt3_ready():
                hint = "〔未安装〕"
        elif eid == ENGINE_LOCAL:
            if not (argos_ready() or nllb_ready()):
                hint = "〔缺翻译模型〕"
            elif not nllb_ready():
                hint = "〔仅英→中〕"
        elif eid == ENGINE_CLOUD and not cloud_conf(cfg, scope)["key"]:
            hint = "〔未填密钥〕"
        out.append((tr_text(label) + tr_text(hint), eid, label))
    for ent in custom_models(cfg, "mt"):
        eid = GGUF_ENGINE_PREFIX + ent["id"]
        label = "GGUF：%s（本地）" % (ent.get("name") or ent["id"])
        path = ent.get("path") or ""
        hint = "" if (os.path.isfile(path) and os.path.getsize(path) > 1024 * 1024) \
            else "〔文件缺失〕"
        out.append((tr_text(label) + tr_text(hint), eid, label))
    # 自定义模型可能重名：显示名加 id 区分，别让两个选项撞在一起
    seen = set()
    fixed = []
    for label, eid, clean in out:
        if label in seen:
            label = "%s [%s]" % (label, eid)
        seen.add(label)
        fixed.append((label, eid, clean))
    return fixed


# ---------- 语音识别模型的小工具

def asr_kind(key):
    """识别模型类型：cloud（云端 API）/ qwen（transformers）/ whisper。"""
    if key == CLOUD_ASR_ID:
        return "cloud"
    if key in QWEN_ASR_MODELS:
        return "qwen"
    return "whisper"


def asr_label(key):
    if key in ASR_LABELS:
        return ASR_LABELS[key]
    ent = find_custom_model(key, "asr")
    if ent is not None:
        return ent.get("label") or ent.get("name") or key
    return key or "未选择"


def asr_is_english_only(key):
    ent = find_custom_model(key, "asr")
    if ent is not None:
        return bool(ent.get("english_only"))
    return (key or "").endswith(".en")


def whisper_dir_ready(path):
    """faster-whisper / CTranslate2 模型目录是否完整。

    CT2 加载 Whisper 需要 config.json + model.bin + 词表（vocabulary.txt/json），
    faster-whisper 还要 tokenizer.json（缺了它会偷偷联网去下）。
    """
    if not path or not os.path.isdir(path):
        return False
    for name in ("config.json", "model.bin", "tokenizer.json"):
        f = os.path.join(path, name)
        if not os.path.isfile(f) or os.path.getsize(f) < 512:
            return False
    for name in ("vocabulary.txt", "vocabulary.json"):
        f = os.path.join(path, name)
        if os.path.isfile(f) and os.path.getsize(f) >= 512:
            return True
    return False


def asr_ready(key):
    """某个识别模型是否已经能直接用（云端识别不看模型文件，只看接口配置）。"""
    if not key:
        return False
    if key == CLOUD_ASR_ID:
        return True
    if asr_kind(key) == "qwen":
        return qwen_asr_ready(key)
    ent = find_custom_model(key, "asr")
    if ent is not None:
        return whisper_dir_ready(ent.get("path") or "")
    return whisper_dir_ready(os.path.join(MODELS_DIR, key))


def cloud_asr_ready(cfg=None):
    return bool(cloud_asr_conf(cfg)["key"])


# ---------------------------------------------------------------- 模型准备

def download_whisper_model(ent, log=print):
    """按 HuggingFace 仓库下载 faster-whisper(CTranslate2) 模型到 models/<id>。"""
    repo = (ent.get("repo") or "").strip()
    if not repo:
        raise RuntimeError("没有填 HuggingFace 仓库地址")
    target = ent.get("path") or os.path.join(MODELS_DIR, ent["id"])
    os.makedirs(target, exist_ok=True)
    # 这三个缺一不可（缺 tokenizer.json 时 faster-whisper 会偷偷联网下载）
    for name in ("config.json", "model.bin", "tokenizer.json"):
        dst = os.path.join(target, name)
        if os.path.isfile(dst) and os.path.getsize(dst) > 1024:
            continue
        log("下载识别模型文件 %s …" % name)
        _download_file("https://hf-mirror.com/%s/resolve/main/%s" % (repo, name),
                       dst, log, timeout=60)
    # 词表必须有（CT2 加载 Whisper 时要它），vocabulary.txt 没有就试 vocabulary.json
    vocab_ok = False
    for name in ("vocabulary.txt", "vocabulary.json"):
        dst = os.path.join(target, name)
        if os.path.isfile(dst) and os.path.getsize(dst) >= 512:
            vocab_ok = True
            break
        try:
            _download_file("https://hf-mirror.com/%s/resolve/main/%s" % (repo, name),
                           dst, log, timeout=60)
            if os.path.getsize(dst) >= 512:
                vocab_ok = True
                break
        except DownloadCancelled:
            raise
        except Exception as e:
            log("  没有 %s（%s）" % (name, e))
    if not vocab_ok:
        raise RuntimeError("这个仓库缺少 vocabulary.txt / vocabulary.json，"
                           "不是完整的 CTranslate2 Whisper 模型：%s" % repo)
    # 下面这个仓库不一定有，缺了也能跑
    dst = os.path.join(target, "preprocessor_config.json")
    if not (os.path.isfile(dst) and os.path.getsize(dst) > 0):
        try:
            _download_file("https://hf-mirror.com/%s/resolve/main/%s"
                           % (repo, "preprocessor_config.json"), dst, log, timeout=60)
        except DownloadCancelled:
            raise
        except Exception as e:
            log("  可选文件 preprocessor_config.json 跳过（%s）" % e)
    if not whisper_dir_ready(target):
        raise RuntimeError("模型文件不完整：%s" % target)
    return target


def ensure_model(size, log=print):
    """确保本地有可加载的模型目录（直接下载真实文件，不用符号链接）。"""
    ent = find_custom_model(size, "asr")
    if ent is not None:
        # 用户自己添加的识别模型：本地目录直接用，HF 仓库下载的按需补齐
        if ent.get("repo"):
            target = ent.get("path") or os.path.join(MODELS_DIR, ent["id"])
            if not whisper_dir_ready(target):
                download_whisper_model(ent, log)
            return target
        path = ent.get("path") or ""
        if not whisper_dir_ready(path):
            raise RuntimeError("自定义识别模型文件不完整：%s"
                               "（请在「设置… → 工具」里的「模型管理…」重新定位或删除后重加）" % (path or "未设置"))
        return path

    target = os.path.join(MODELS_DIR, size)
    repo = MODEL_REPOS.get(size)
    if not repo:
        raise ValueError("不支持的模型：%s" % size)
    _require_not_removed(size, "识别模型 %s" % size)
    os.makedirs(target, exist_ok=True)

    for name in MODEL_FILES:
        dst = os.path.join(target, name)
        if os.path.exists(dst) and os.path.getsize(dst) > 1024:
            continue
        url = "https://hf-mirror.com/%s/resolve/main/%s" % (repo, name)
        log("下载模型文件 %s …" % name)
        # 走统一的下载函数：可取消、带测速、超时换源、失败清 .part
        _download_file(url, dst, log, timeout=60)
    return target


def nllb_ready():
    """NLLB-200 是否可用（只看真正必需的大文件，元数据很小不算缺）。"""
    d = os.path.join(MODELS_DIR, NLLB_DIR)
    for name in ("model.bin", "sentencepiece.bpe.model", "shared_vocabulary.txt"):
        f = os.path.join(d, name)
        if not os.path.isfile(f) or os.path.getsize(f) < 1024:
            return False
    return True


def ensure_nllb(log=print):
    """确保 200 语种翻译模型就绪（约 620MB，仅首次下载）。"""
    _require_not_removed("nllb200", "NLLB-200 多语种翻译模型")
    target = os.path.join(MODELS_DIR, NLLB_DIR)
    os.makedirs(target, exist_ok=True)
    for name in NLLB_FILES:
        dst = os.path.join(target, name)
        if os.path.exists(dst) and os.path.getsize(dst) > 64:
            continue
        url = "https://hf-mirror.com/%s/resolve/main/%s" % (NLLB_REPO, name)
        log("下载多语种翻译模型 %s …" % name)
        # 走统一的下载函数：可取消、带测速、超时换源、失败清 .part
        _download_file(url, dst, log, timeout=60)
    return target


def _download_file(url, dst, log=print, timeout=30):
    """带进度、测速和中断的下载：先写 .part，成功后再改名。

    - 每收一块检查一次取消标志（cancel_downloads() 置位），取消后删掉半截文件；
    - timeout 是「多久收不到数据就放弃」，调用方据此决定要不要换下一个源；
    - 日志带速度和剩余时间，慢的时候能分清是在动还是卡死。
    """
    tmp = dst + ".part"
    name = url.split("?")[0].rsplit("/", 1)[-1]
    log("  下载 %s" % name)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    _download_begin()
    try:
        with _urlopen(req, timeout=timeout, log=log) as r, open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            if total:
                log("  共 %.1f MB" % (total / 1048576))
            done = 0
            last_bytes = 0
            last_log = time.time()
            while True:
                if _DOWNLOAD_CANCEL.is_set():
                    raise DownloadCancelled("用户取消下载")
                chunk = r.read(512 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                now = time.time()
                if now - last_log >= 3.0:
                    speed = (done - last_bytes) / max(0.05, now - last_log)
                    if total:
                        left = max(0, total - done)
                        log("  %.0f%%（%.1f/%.1f MB，%s，剩约 %s）" % (
                            done * 100.0 / total, done / 1048576, total / 1048576,
                            _fmt_speed(speed), _fmt_remain(left / max(1.0, speed))))
                    else:
                        log("  %.1f MB（%s）" % (done / 1048576, _fmt_speed(speed)))
                    last_log = now
                    last_bytes = done
            if total and done < total:
                raise RuntimeError("下载不完整：%.1f/%.1f MB（连接中断）"
                                   % (done / 1048576, total / 1048576))
        os.replace(tmp, dst)
        log("  完成 %s（%.1f MB）" % (name, os.path.getsize(dst) / 1048576))
    except BaseException:
        # 取消/失败/换源都要把半截文件清掉，别把磁盘占成"不完整模型"
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    finally:
        _download_end()


def hymt3_path():
    return os.path.join(MODELS_DIR, HYMT3_DIR, HYMT3_GGUF)


_HYMT3_LOCK = threading.Lock()


def hymt3_ready():
    p = hymt3_path()
    return os.path.exists(p) and os.path.getsize(p) > 100 * 1024 * 1024


def ensure_hymt3(log=print):
    """确保混元 Hy-MT3-1.8B 的 GGUF 权重就绪（约 1.35GB，仅首次下载）。"""
    with _HYMT3_LOCK:
        p = hymt3_path()
        if hymt3_ready():
            return p
        _require_not_removed("hymt3", "混元MT3 1.8B 翻译模型")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        last = None
        for url in HYMT3_SOURCES:
            try:
                log("首次使用混元MT3，正在下载模型（约 1.35GB，只需一次）…")
                _download_file(url, p, log, timeout=60)
                log("混元MT3 模型下载完成（%.2f GB）" % (os.path.getsize(p) / 1073741824))
                return p
            except DownloadCancelled:
                raise
            except Exception as e:
                last = e
                log("该下载源失败（%s），尝试下一个源…" % e)
        raise RuntimeError("混元MT3 模型下载失败：%s" % last)


def qwen_asr_dir(key):
    return os.path.join(MODELS_DIR, key)


def qwen_asr_ready(key):
    d = qwen_asr_dir(key)
    return all(os.path.exists(os.path.join(d, n)) and os.path.getsize(os.path.join(d, n)) > 0
               for n in QWEN_ASR_FILES)


def ensure_qwen_asr(key, log=print):
    """确保 Qwen3-ASR 权重就绪（0.6B 约 1.56GB / 1.7B 约 4.1GB）。"""
    repo = QWEN_ASR_MODELS.get(key)
    if not repo:
        raise ValueError("不支持的语音识别模型：%s" % key)
    _require_not_removed(key, "识别模型 %s" % key)
    target = qwen_asr_dir(key)
    os.makedirs(target, exist_ok=True)
    for name in QWEN_ASR_FILES:
        dst = os.path.join(target, name)
        if os.path.exists(dst) and os.path.getsize(dst) > 0:
            continue
        ok = False
        for url in (QWEN_ASR_SOURCE % (repo, name), QWEN_ASR_MIRROR % (repo, name)):
            try:
                log("下载 Qwen3-ASR 文件 %s …" % name)
                _download_file(url, dst, log, timeout=60)
                ok = True
                break
            except DownloadCancelled:
                raise
            except Exception as e:
                log("下载源失败（%s），换下一个…" % e)
        if not ok:
            raise RuntimeError("Qwen3-ASR 下载失败：%s" % name)
    return target


def langid_dir():
    return os.path.join(MODELS_DIR, LID_DIR)


def langid_ready():
    d = langid_dir()
    return all(os.path.exists(os.path.join(d, n)) and os.path.getsize(os.path.join(d, n)) > 1024
               for n in LID_FILES)


def ensure_langid(log=print):
    """确保语种识别模型就绪（ONNX 约 83MB，仅首次下载）。"""
    _require_not_removed("langid", "语种识别模型")
    target = langid_dir()
    os.makedirs(target, exist_ok=True)
    for name in LID_FILES:
        dst = os.path.join(target, name)
        if os.path.exists(dst) and os.path.getsize(dst) > 1024:
            continue
        log("首次使用语种识别，正在下载 %s（约 83MB，只下一次）…" % name)
        url = "https://hf-mirror.com/%s/resolve/main/%s" % (LID_REPO, name)
        _download_file(url, dst, log, timeout=60)
    return target


def llama_backend_dir(backend="cpu"):
    backend = (backend or "cpu").lower()
    if backend == "cuda":
        return LLAMA_CUDA_DIR
    if backend == "vulkan":
        return LLAMA_VULKAN_DIR
    return LLAMA_DIR


def llama_server_path(backend="cpu"):
    return os.path.join(llama_backend_dir(backend), "llama-server.exe")


def _dir_names(path):
    try:
        return [n.lower() for n in os.listdir(path)]
    except OSError:
        return []


def llama_backend_ready(backend="cpu"):
    """该后端是不是真的能跑（可执行文件 + 对应的显卡内核 DLL 都在）。"""
    backend = (backend or "cpu").lower()
    d = llama_backend_dir(backend)
    if not os.path.isfile(os.path.join(d, "llama-server.exe")):
        return False
    names = _dir_names(d)
    if backend == "cuda":
        # llama.cpp 的 CUDA 版：ggml-cuda.dll + cuBLAS/cuDART（运行库单独一个包）
        return ("ggml-cuda.dll" in names and "cublas64_12.dll" in names
                and "cublaslt64_12.dll" in names and "cudart64_12.dll" in names)
    if backend == "vulkan":
        return any("vulkan" in n for n in names)
    return True


# 显卡运行库目录：加进 PATH 后 CTranslate2 / torch 也能找到 cuBLAS
_GPU_ENV_DIRS = set()
_DLL_HANDLES = []


def prepare_gpu_env(backend=None, log=None):
    """把显卡运行库目录加入 DLL 搜索路径（本进程内有效）。

    为什么需要：CTranslate2 的 CUDA 版只自带 cudnn，cuBLAS/cuDART 要系统提供；
    llama.cpp 的 CUDA 运行库包里正好有这两个 DLL，装一次两边都能用。
    """
    dirs = []
    for be in ((backend,) if backend else ("cuda", "vulkan")):
        d = llama_backend_dir(be)
        if os.path.isdir(d):
            dirs.append(d)
    for d in dirs:
        key = _norm(d)
        if key in _GPU_ENV_DIRS:
            continue
        _GPU_ENV_DIRS.add(key)
        try:
            if hasattr(os, "add_dll_directory"):
                _DLL_HANDLES.append(os.add_dll_directory(d))
        except Exception:
            pass
        try:
            parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
            if not any(_norm(p) == key for p in parts):
                os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
        except Exception:
            pass
        if log is not None:
            log("显卡运行库目录已加入搜索路径：%s" % d)
    return bool(dirs)


def ensure_llama_backend(backend="cpu", log=print):
    """确保指定后端的 llama-server.exe 就绪（需要时下载）。

    backend: cpu（约 25MB） / cuda（主程序 342MB + 运行库 373MB） / vulkan（约 37MB）
    """
    backend = (backend or "cpu").lower()
    if backend not in ("cpu", "cuda", "vulkan"):
        backend = "cpu"
    if llama_backend_ready(backend):
        prepare_gpu_env(backend)
        return llama_server_path(backend)
    rid = "llama-runtime" if backend == "cpu" else "llama-runtime-%s" % backend
    label = {"cpu": "llama.cpp 推理运行时",
             "cuda": "llama.cpp 显卡运行库（CUDA）",
             "vulkan": "llama.cpp 显卡运行库（Vulkan）"}[backend]
    _require_not_removed(rid, label)
    with _LLAMA_DL_LOCK:
        if llama_backend_ready(backend):
            prepare_gpu_env(backend)
            return llama_server_path(backend)
        d = llama_backend_dir(backend)
        os.makedirs(d, exist_ok=True)
        jobs = {
            "cpu": [("llama-runtime.zip", LLAMA_ZIP_URL, 25)],
            # CUDA 版分两个包：主程序（含 ggml-cuda.dll）+ CUDA 运行库（cuBLAS/cuDART）
            "cuda": [("llama-cuda.zip", LLAMA_CUDA_ZIP_URL, 342),
                     ("llama-cudart.zip", LLAMA_CUDART_ZIP_URL, 373)],
            "vulkan": [("llama-vulkan.zip", LLAMA_VULKAN_ZIP_URL, 37)],
        }[backend]
        import zipfile

        for name, url, mb in jobs:
            zp = os.path.join(d, name)
            try:
                log("下载 %s（约 %d MB）…" % (label, mb))
                _download_file(url, zp, log, timeout=60)
                log("解压 %s …" % name)
                with zipfile.ZipFile(zp) as z:
                    z.extractall(d)
            finally:
                try:
                    os.remove(zp)
                except OSError:
                    pass
        if not os.path.isfile(os.path.join(d, "llama-server.exe")):
            raise RuntimeError("llama-server.exe 未找到，请手动解压运行库到 %s" % d)
        if not llama_backend_ready(backend):
            raise RuntimeError("%s 运行库不完整（缺显卡内核 DLL）：%s" % (label, d))
        prepare_gpu_env(backend, log)
        log("%s 已就绪" % label)
        return os.path.join(d, "llama-server.exe")


def ensure_llama_server(log=print):
    """兼容旧调用：确保 CPU 版 llama.cpp 运行时存在。"""
    return ensure_llama_backend("cpu", log)


_LLAMA_DL_LOCK = threading.Lock()


# ---------------------------------------------------------------- 算力探测（显卡 / 运行库）

def compute_cfg(cfg=None):
    """取出归一化后的算力配置（补默认值，挡住手改坏的值）。"""
    out = dict(COMPUTE_DEFAULTS)
    raw = (cfg or {}).get("compute")
    if isinstance(raw, dict):
        for k in COMPUTE_DEFAULTS:
            if k in raw:
                out[k] = raw[k]
    mode = str(out.get("mode") or "auto").strip().lower()
    out["mode"] = mode if mode in COMPUTE_MODES else "auto"
    for k in ("asr_device", "mt_device", "lid_device"):
        v = str(out.get(k) or "auto").strip().lower()
        out[k] = v if v in ("auto", "cpu", "gpu") else "auto"
    be = str(out.get("llama_backend") or "auto").strip().lower()
    out["llama_backend"] = be if be in ("auto", "cuda", "vulkan", "cpu") else "auto"
    for k in ("gpu_index", "gpu_mem_limit_mb", "gpu_keep_free_mb", "gpu_reserve_mb",
              "cpu_threads", "ram_limit_mb", "ram_reserve_mb"):
        try:
            out[k] = max(0, int(out.get(k) or 0))
        except (TypeError, ValueError):
            out[k] = COMPUTE_DEFAULTS[k]
    out["mt_parallel"] = bool(out.get("mt_parallel", True))
    return out


_SMI_CACHE = {"at": 0.0, "gpus": None, "error": ""}
_SMI_LOCK = threading.Lock()


def _smi_path():
    p = shutil.which("nvidia-smi")
    if p:
        return p
    for cand in (r"C:\Windows\System32\nvidia-smi.exe",
                 r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"):
        if os.path.isfile(cand):
            return cand
    return None


def _smi(args, timeout=6):
    exe = _smi_path()
    if not exe:
        return None
    try:
        p = subprocess.run([exe] + args, capture_output=True, text=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return None
    if p.returncode != 0:
        return None
    return p.stdout


def probe_gpus(refresh=False, ttl=2.0):
    """读 nvidia-smi 拿显卡型号、显存总量/占用/空闲。

    返回 {"ok": bool, "gpus": [{"index","name","total_mb","used_mb","free_mb","driver"}],
          "error": str}。没有 NVIDIA 显卡时 ok=False，不抛异常。
    """
    now = time.time()
    with _SMI_LOCK:
        if (not refresh and _SMI_CACHE["gpus"] is not None
                and now - _SMI_CACHE["at"] < ttl):
            return {"ok": bool(_SMI_CACHE["gpus"]), "gpus": list(_SMI_CACHE["gpus"]),
                    "error": _SMI_CACHE["error"]}
        out = _smi(["--query-gpu=index,name,memory.total,memory.used,memory.free,"
                    "driver_version", "--format=csv,noheader,nounits"])
        gpus = []
        for line in (out or "").strip().splitlines():
            parts = [x.strip() for x in line.split(",")]
            if len(parts) < 6:
                continue
            try:
                gpus.append({
                    "index": int(parts[0]),
                    "name": parts[1],
                    "total_mb": int(float(parts[2])),
                    "used_mb": int(float(parts[3])),
                    "free_mb": int(float(parts[4])),
                    "driver": parts[5],
                })
            except (TypeError, ValueError):
                continue
        _SMI_CACHE["gpus"] = gpus
        _SMI_CACHE["at"] = now
        _SMI_CACHE["error"] = "" if gpus else (
            "未检测到 NVIDIA 显卡（nvidia-smi 不可用）" if _smi_path() is None
            else "nvidia-smi 没有返回显卡信息")
        return {"ok": bool(gpus), "gpus": gpus, "error": _SMI_CACHE["error"]}


CUDA_RUNTIME_DLLS = ("cublas64_12.dll", "cublasLt64_12.dll", "cudart64_12.dll")
_CUDA_STATUS = None
_CUDA_LOCK = threading.Lock()


def cuda_runtime_status(refresh=False):
    """CTranslate2 显卡推理需要的 CUDA 12 运行库是否加载得起来。

    返回 (可用?, 说明)。第一次会先把 llama.cpp 的 CUDA 运行库目录加进 PATH。
    """
    global _CUDA_STATUS
    with _CUDA_LOCK:
        if (not refresh and _CUDA_STATUS is not None
                and time.time() - _CUDA_STATUS[2] < 5):
            return _CUDA_STATUS[0], _CUDA_STATUS[1]
        prepare_gpu_env("cuda")
        missing = []
        for name in CUDA_RUNTIME_DLLS:
            try:
                ctypes.WinDLL(name)
            except Exception:
                missing.append(name)
        ok = not missing
        msg = "CUDA 运行库就绪" if ok else (
            "缺少 %s（在「设置… → 工具 → 算力分配…」里点「下载显卡运行库」可自动装好）" % "、".join(missing))
        _CUDA_STATUS = (ok, msg, time.time())
        return ok, msg


_TORCH_INFO = None
_ORT_PROVIDERS = None


def torch_cuda_info(refresh=False):
    """torch 是不是 CUDA 版、能不能用显卡（Qwen3-ASR 走 torch）。"""
    global _TORCH_INFO
    if _TORCH_INFO is not None and not refresh:
        return dict(_TORCH_INFO)
    info = {"version": "", "cuda": False, "build": "", "error": ""}
    try:
        import torch

        info["version"] = torch.__version__
        info["build"] = torch.version.cuda or ""
        info["cuda"] = bool(torch.cuda.is_available())
        if info["cuda"]:
            try:
                info["name"] = torch.cuda.get_device_name(0)
            except Exception:
                pass
    except Exception as e:
        info["error"] = str(e)
    _TORCH_INFO = info
    return dict(info)


def onnx_providers(refresh=False):
    """onnxruntime 可用的执行后端（CUDA/DirectML/CPU）。"""
    global _ORT_PROVIDERS
    if _ORT_PROVIDERS is not None and not refresh:
        return list(_ORT_PROVIDERS)
    try:
        import onnxruntime as ort

        _ORT_PROVIDERS = list(ort.get_available_providers())
    except Exception:
        _ORT_PROVIDERS = []
    return list(_ORT_PROVIDERS)


def process_rss_mb():
    """本进程实际占用内存（MB）。"""
    try:
        import psutil

        return int(psutil.Process().memory_info().rss / 1048576)
    except Exception:
        pass
    try:
        class _PMC(ctypes.Structure):
            _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]

        pmc = _PMC()
        pmc.cb = ctypes.sizeof(_PMC)
        psapi = ctypes.windll.psapi
        if psapi.GetProcessMemoryInfo(ctypes.windll.kernel32.GetCurrentProcess(),
                                      ctypes.byref(pmc), pmc.cb):
            return int(pmc.WorkingSetSize / 1048576)
    except Exception:
        pass
    return 0


# ---------------------------------------------------------------- GGUF 头解析 / 显存估算
#
# 显存预算要落到「放几层」上，所以得知道 GGUF 有多少层、多大。

_GGUF_CACHE = {}


def _gguf_read(r, n):
    b = r.read(n)
    if len(b) != n:
        raise ValueError("GGUF 文件被截断")
    return b


def _gguf_u32(r):
    import struct

    return struct.unpack("<I", _gguf_read(r, 4))[0]


def _gguf_u64(r):
    import struct

    return struct.unpack("<Q", _gguf_read(r, 8))[0]


def _gguf_str(r):
    n = _gguf_u64(r)
    if n > (1 << 20):
        raise ValueError("GGUF 字符串异常长")
    return _gguf_read(r, n).decode("utf-8", "replace")


_GGUF_SCALARS = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i",
                 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}
_GGUF_SIZES = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}


def _gguf_scalar(r, t):
    import struct

    if t == 8:                     # 字符串（比如 general.architecture）
        return _gguf_str(r)
    if t == 9:                     # 数组：这里用不上，按原样跳过
        _gguf_skip(r, t)
        return None
    fmt = _GGUF_SCALARS.get(t)
    if fmt is None:
        raise ValueError("GGUF 标量类型不支持：%d" % t)
    return struct.unpack(fmt, _gguf_read(r, _GGUF_SIZES[t]))[0]


def _gguf_skip(r, t):
    if t in _GGUF_SIZES:
        _gguf_read(r, _GGUF_SIZES[t])
    elif t == 8:
        _gguf_str(r)
    elif t == 9:
        et = _gguf_u32(r)
        n = _gguf_u64(r)
        if et == 8:
            for _ in range(n):
                _gguf_str(r)
        elif et in _GGUF_SIZES:
            _gguf_read(r, _GGUF_SIZES[et] * n)
        else:
            raise ValueError("GGUF 数组类型不支持：%d" % et)
    else:
        raise ValueError("GGUF 值类型不支持：%d" % t)


def gguf_meta(path):
    """读 GGUF 头：层数、上下文长度、词向量维度、文件大小。

    解析失败不抛异常，返回 {}，上层按「不知道层数」保守处理。
    """
    key = None
    try:
        st = os.stat(path)
        key = (os.path.abspath(path), int(st.st_mtime), st.st_size)
        cached = _GGUF_CACHE.get(key)
        if cached is not None:
            return dict(cached)
        info = {"path": path, "size": st.st_size, "file_mb": st.st_size / 1048576.0,
                "arch": "", "layers": 0, "ctx": 0, "embd": 0, "tensors": 0}
        with open(path, "rb") as f:
            if _gguf_read(f, 4) != b"GGUF":
                raise ValueError("不是 GGUF 文件")
            info["version"] = _gguf_u32(f)
            info["tensors"] = _gguf_u64(f)
            nkv = _gguf_u64(f)
            for _ in range(nkv):
                k = _gguf_str(f)
                t = _gguf_u32(f)
                if k.endswith(".block_count") or k == "block_count":
                    info["layers"] = int(_gguf_scalar(f, t) or 0)
                elif k.endswith(".context_length"):
                    info["ctx"] = int(_gguf_scalar(f, t) or 0)
                elif k.endswith(".embedding_length"):
                    info["embd"] = int(_gguf_scalar(f, t) or 0)
                elif k == "general.architecture":
                    info["arch"] = str(_gguf_scalar(f, t) or "")
                else:
                    _gguf_skip(f, t)
        _GGUF_CACHE[key] = info
        return dict(info)
    except Exception:
        return {}


def _file_mb(path):
    try:
        return os.path.getsize(path) / 1048576.0
    except OSError:
        return 0.0


def estimate_whisper_vram_mb(model_dir, compute_type="float16"):
    """Whisper（CTranslate2）放显卡大约吃多少显存。

    model.bin 是 int8 权重：float16 推理要把权重放宽到 2 字节/参数，
    int8_float16 则保持 1 字节，所以两者差一倍。系数按实测留了余量。
    """
    mb = _file_mb(os.path.join(model_dir or "", "model.bin"))
    if not mb:
        return 0
    ct = str(compute_type or "")
    if ct.startswith("float16"):
        return int(mb * 1.9 + 200)
    if ct.startswith("int8"):
        return int(mb * 1.05 + 160)
    return int(mb * 2.0 + 200)


def estimate_ct2_vram_mb(model_dir):
    """NLLB / Argos（CTranslate2）放显卡大约吃多少显存。"""
    mb = _file_mb(os.path.join(model_dir or "", "model.bin"))
    if not mb:
        mb = _file_mb(os.path.join(model_dir or "", "model", "model.bin"))
    return int(mb * 1.6 + 200) if mb else 0


def estimate_qwen_vram_mb(model_dir):
    """Qwen3-ASR（transformers）放显卡大约吃多少显存。"""
    total = 0.0
    try:
        for name in os.listdir(model_dir):
            if name.endswith((".safetensors", ".bin")):
                total += _file_mb(os.path.join(model_dir, name))
    except OSError:
        return 0
    return int(total * 1.2 + 900) if total else 0


# ---------------------------------------------------------------- 显存 / 内存预占用

class VramReservation:
    """用 CUDA 驱动接口直接占住一块显存。

    不依赖 torch、也不需要 CUDA Toolkit，只要装了 NVIDIA 驱动就行：
    先 cuMemAlloc 一块，进程活着就一直占着，别的程序（包括游戏）申请不到这块，
    等本程序真正要加载模型时再 release 让出来，避免「刚好差一点显存」的崩溃。
    """

    def __init__(self, log=print):
        self.log = log
        self.mb = 0
        self.error = ""
        self._dll = None
        self._ctx = None
        self._ptr = None

    def _load(self):
        if self._dll is not None:
            return True
        try:
            dll = ctypes.WinDLL("nvcuda.dll")
        except Exception as e:
            self.error = "没有 NVIDIA 驱动（%s）" % e
            return False
        try:
            dll.cuInit.argtypes = [ctypes.c_uint]
            dll.cuInit.restype = ctypes.c_int
            dll.cuDeviceGet.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int]
            dll.cuDeviceGet.restype = ctypes.c_int
            dll.cuDevicePrimaryCtxRetain.argtypes = [ctypes.POINTER(ctypes.c_void_p),
                                                     ctypes.c_int]
            dll.cuDevicePrimaryCtxRetain.restype = ctypes.c_int
            dll.cuCtxSetCurrent.argtypes = [ctypes.c_void_p]
            dll.cuCtxSetCurrent.restype = ctypes.c_int
            dll.cuMemAlloc_v2.argtypes = [ctypes.POINTER(ctypes.c_uint64),
                                         ctypes.c_size_t]
            dll.cuMemAlloc_v2.restype = ctypes.c_int
            dll.cuMemFree_v2.argtypes = [ctypes.c_uint64]
            dll.cuMemFree_v2.restype = ctypes.c_int
        except AttributeError as e:
            self.error = "CUDA 驱动接口不完整（%s）" % e
            return False
        res = dll.cuInit(0)
        if res not in (0, 1):
            self.error = "cuInit 失败（错误码 %d）" % res
            return False
        self._dll = dll
        return True

    def reserve(self, mb, device_index=0):
        mb = int(mb or 0)
        if mb <= 0:
            return True
        if self._ptr is not None and self.mb >= mb:
            return True
        self.release()
        if not self._load():
            return False
        dll = self._dll
        dev = ctypes.c_int(0)
        if dll.cuDeviceGet(ctypes.byref(dev), int(device_index)) != 0:
            self.error = "找不到第 %d 张显卡" % device_index
            return False
        ctx = ctypes.c_void_p()
        if dll.cuDevicePrimaryCtxRetain(ctypes.byref(ctx), dev) != 0:
            self.error = "拿不到显卡上下文"
            return False
        self._ctx = ctx
        if dll.cuCtxSetCurrent(ctx) != 0:
            self.error = "切换显卡上下文失败"
            return False
        ptr = ctypes.c_uint64(0)
        res = dll.cuMemAlloc_v2(ctypes.byref(ptr), ctypes.c_size_t(mb * 1048576))
        if res != 0:
            self.error = "显存分配失败（错误码 %d，多半是显存不够）" % res
            return False
        self._ptr = ptr
        self.mb = mb
        self.error = ""
        return True

    def release(self):
        if self._dll is not None and self._ptr is not None:
            try:
                if self._ctx is not None:
                    self._dll.cuCtxSetCurrent(self._ctx)
                self._dll.cuMemFree_v2(self._ptr)
            except Exception:
                pass
        self._ptr = None
        self.mb = 0


class RamReservation:
    """预占用一块内存（真的写一遍，让系统把物理页提交下来）。"""

    def __init__(self):
        self.mb = 0
        self._buf = None

    def reserve(self, mb):
        mb = int(mb or 0)
        self.release()
        if mb <= 0:
            return True
        try:
            buf = bytearray(mb * 1048576)
            step = 4096
            # 逐页写一遍：不写的话系统可能只是「保留」，没有真正提交物理内存
            buf[::step] = b"\x00" * ((len(buf) + step - 1) // step)
        except (MemoryError, OverflowError, ValueError):
            return False
        self._buf = buf
        self.mb = mb
        return True

    def release(self):
        self._buf = None
        self.mb = 0


# ---------------------------------------------------------------- 算力调度

class ComputeManager:
    """把「算力配置」翻译成每个阶段真正用的设备/线程/显存，并负责资源预占和监控。

    规划原则：先按运算方式挑设备 → 再看硬件和运行库是否真支持 → 最后看显存预算
    够不够。任何一步不满足就回退到 CPU，并把原因写进日志，绝不硬上到崩溃。
    """

    def __init__(self, log=print):
        self.log = log
        self.cfg = {}
        self._lock = threading.RLock()
        self._caps = None
        self._caps_at = 0.0
        self._caps_key = None
        self._vram = VramReservation(log)
        self._ram = RamReservation()
        self._monitor = None
        self._monitor_stop = threading.Event()
        self._snap = {}
        self._warned = set()
        self._ram_warn_at = 0.0

    # -- 配置绑定
    def bind(self, cfg=None, log=None):
        with self._lock:
            if cfg is not None:
                self.cfg = cfg
            if log is not None:
                self.log = log
            self._caps = None
            self._caps_at = 0.0
            self._vram.log = self.log
        return self

    def options(self):
        return compute_cfg(self.cfg)

    def invalidate(self):
        with self._lock:
            self._caps = None
            self._caps_at = 0.0
            self._caps_key = None

    def _once(self, key, msg):
        """同一句提醒只写一次，免得日志刷屏。"""
        if key in self._warned:
            return
        self._warned.add(key)
        self.log(msg)

    # -- 硬件 / 运行库能力
    def gpu(self, refresh=False):
        gpus = probe_gpus(refresh=refresh)["gpus"] or []
        idx = self.options()["gpu_index"]
        for g in gpus:
            if g["index"] == idx:
                return g
        return gpus[0] if gpus else None

    def cpu_threads(self):
        o = self.options()
        cores = os.cpu_count() or 4
        if o["cpu_threads"] > 0:
            return max(1, min(o["cpu_threads"], cores))
        return max(1, min(8, cores - 2))

    def vram_budget_mb(self, gpu=None):
        """本程序最多能用多少显存（MB）。

        自动模式 = min(空闲显存, 总显存) − 给游戏留的那部分；设了上限就再取小。
        预占用中的显存算「可以还给模型」的部分：真正加载模型前会先 release，
        所以这里把已预占用的量加回空闲显存里（否则一开预占用就全变 CPU）。
        """
        o = self.options()
        gpu = gpu or self.gpu(refresh=True)
        if not gpu:
            return 0
        free = (gpu.get("free_mb") or 0) + self._vram.mb
        room = max(0, min(free, gpu.get("total_mb") or 0) - o["gpu_keep_free_mb"])
        if o["gpu_mem_limit_mb"] > 0:
            room = min(room, o["gpu_mem_limit_mb"])
        return room

    def llama_backend_name(self, force_gpu=False):
        """当前该用哪个 llama.cpp 后端（cuda / vulkan / cpu）。"""
        o = self.options()
        pref = o["llama_backend"]
        if pref in ("cuda", "vulkan"):
            if llama_backend_ready(pref) and (pref != "cuda" or self.gpu()):
                return pref
            self._once("llama-pref-missing",
                       "指定的 llama.cpp %s 后端没装好，按可用性自动选择。" % pref.upper())
        if o["mode"] == "cpu" and not force_gpu:
            return "cpu"
        if self.gpu() and llama_backend_ready("cuda"):
            return "cuda"
        if llama_backend_ready("vulkan"):
            return "vulkan"
        return "cpu"

    def capabilities(self, refresh=False):
        """硬件 + 运行库快照（缓存几秒，界面刷新和模型加载共用）。"""
        with self._lock:
            key = json.dumps(self.options(), sort_keys=True)
            now = time.time()
            if (not refresh and self._caps is not None and self._caps_key == key
                    and now - self._caps_at < 4):
                return self._caps
            o = self.options()
            gpus = probe_gpus(refresh=refresh)["gpus"] or []
            gpu = None
            for g in gpus:
                if g["index"] == o["gpu_index"]:
                    gpu = g
                    break
            gpu = gpu or (gpus[0] if gpus else None)
            cuda_ok, cuda_msg = cuda_runtime_status(refresh=refresh)
            caps = {
                "mode": o["mode"],
                "gpu": gpu,
                "gpus": gpus,
                "gpu_index": (gpu or {}).get("index", o["gpu_index"]),
                "budget_mb": self.vram_budget_mb(gpu),
                "total_budget_mb": self.vram_budget_mb(gpu),
                "cuda_ok": cuda_ok,
                "cuda_msg": cuda_msg,
                "llama_backend": self.llama_backend_name(
                    force_gpu=(o.get("mt_device") == "gpu")),
                "threads": self.cpu_threads(),
                "torch": torch_cuda_info(),
                "ort": onnx_providers(),
            }
            self._caps, self._caps_at, self._caps_key = caps, now, key
            return caps

    # -- 各阶段的设备规划
    def _want_gpu(self, stage):
        """这一阶段「想不想」用显卡（只按用户选择，不看硬件）。"""
        o = self.options()
        ov = o.get("%s_device" % stage, "auto")
        if ov == "gpu":
            return True, "已指定用显卡"
        if ov == "cpu":
            return False, "已指定用 CPU"
        mode = o["mode"]
        if mode == "cpu":
            return False, "运算方式：仅 CPU"
        if mode == "gpu":
            return True, "运算方式：仅显卡"
        if mode == "hybrid":
            if stage == "asr":
                return True, "CPU+显卡：识别走显卡，翻译走 CPU，两条流水线并行"
            return False, "CPU+显卡：%s放在 CPU，和显卡上的识别同时跑" % (
                "翻译" if stage == "mt" else "语种识别")
        return True, "自动：有可用显卡就用"

    def _no_gpu_reason(self, caps, want, why):
        """想用显卡但用不了：给一句人话。"""
        if not want:
            return why
        if not caps["gpu"]:
            return "没检测到 NVIDIA 显卡，改用 CPU"
        if not caps["cuda_ok"]:
            return "CUDA 运行库没装（%s），改用 CPU" % caps["cuda_msg"]
        return why

    def asr_plan(self, size=None):
        """语音识别用哪、用什么精度。"""
        caps = self.capabilities()
        o = self.options()
        size = size or self.cfg.get("model_size") or "base"
        want, why = self._want_gpu("asr")
        plan = {"device": "cpu", "compute_type": "int8", "device_index": 0,
                "cpu_threads": caps["threads"], "reason": "", "label": "CPU"}
        kind = asr_kind(size)
        if kind == "qwen":
            d = qwen_asr_dir(size)
            if not want:
                plan["reason"] = why
                return plan
            if not caps["torch"].get("cuda"):
                plan["reason"] = ("当前 torch 是 CPU 版（%s），Qwen3-ASR 用不了显卡；"
                                  "想用显卡请装 CUDA 版 torch"
                                  % (caps["torch"].get("version") or "未知"))
                return plan
            need = estimate_qwen_vram_mb(d)
            if need and need > caps["budget_mb"]:
                plan["reason"] = ("显存预算不够（Qwen3-ASR 约需 %d MB，可用 %d MB），改用 CPU"
                                  % (need, caps["budget_mb"]))
                return plan
            plan.update(device="cuda", compute_type="float16",
                        device_index=caps["gpu_index"],
                        label="显卡 CUDA（%s）" % (caps["gpu"] or {}).get("name", ""))
            plan["reason"] = "%s · %s" % (why, caps["torch"].get("version") or "")
            return plan

        path = asr_model_path(size, self.cfg)
        if not os.path.isdir(path) and not os.path.isfile(path):
            plan["reason"] = "模型还没下载，先按 CPU 规划"
            return plan
        if not want:
            plan["reason"] = why
            return plan
        if not caps["gpu"] or not caps["cuda_ok"]:
            plan["reason"] = self._no_gpu_reason(caps, want, why)
            return plan
        est16 = estimate_whisper_vram_mb(path, "float16")
        if est16 and est16 <= caps["budget_mb"]:
            plan.update(device="cuda", compute_type="float16",
                        device_index=caps["gpu_index"],
                        label="显卡 CUDA（%s）" % (caps["gpu"] or {}).get("name", ""))
            plan["reason"] = "%s · 预计占显存 %d MB / 可用 %d MB" % (
                why, est16, caps["budget_mb"])
            return plan
        est8 = estimate_whisper_vram_mb(path, "int8_float16")
        if est8 and est8 <= caps["budget_mb"]:
            plan.update(device="cuda", compute_type="int8_float16",
                        device_index=caps["gpu_index"],
                        label="显卡 CUDA · int8（%s）" % (caps["gpu"] or {}).get("name", ""))
            plan["reason"] = ("显存放不下 float16（约 %d MB），改用 int8 精度"
                              "（约 %d MB，可用 %d MB）"
                              % (est16, est8, caps["budget_mb"]))
            return plan
        plan["reason"] = ("显存预算不够（Whisper 约需 %d MB，可用 %d MB），改用 CPU"
                          % (est8 or est16, caps["budget_mb"]))
        return plan

    def cpu_asr_plan(self):
        """显卡上加载失败时的 CPU 兜底方案（精度还是 int8，最快）。"""
        return {"device": "cpu", "compute_type": "int8", "device_index": 0,
                "cpu_threads": self.cpu_threads(), "label": "CPU",
                "reason": "显卡加载失败，改用 CPU"}

    def qwen_plan(self, size=None):
        """Qwen3-ASR（torch）用的设备和精度。"""
        plan = self.asr_plan(size)
        if plan["device"] == "cuda":
            # Ampere（算力 8.0）及以上才用 bf16，老卡退回 fp16
            bf16 = True
            try:
                import torch

                cap = torch.cuda.get_device_capability(0)
                bf16 = int(cap[0]) >= 8
            except Exception:
                bf16 = True
            plan["dtype"] = "bfloat16" if bf16 else "float16"
        else:
            plan["dtype"] = "bfloat16"
        return plan

    def ct2_plan(self, path, stage="mt", label="翻译"):
        """NLLB / Argos（CTranslate2）用哪、什么精度。"""
        caps = self.capabilities()
        want, why = self._want_gpu(stage)
        plan = {"device": "cpu", "compute_type": "int8", "device_index": 0,
                "cpu_threads": caps["threads"], "reason": why, "label": "CPU"}
        if not want:
            return plan
        if not caps["gpu"] or not caps["cuda_ok"]:
            plan["reason"] = self._no_gpu_reason(caps, want, why)
            return plan
        need = estimate_ct2_vram_mb(path)
        if need and need > caps["budget_mb"]:
            plan["reason"] = ("显存预算不够（%s约需 %d MB，可用 %d MB），改用 CPU"
                              % (label, need, caps["budget_mb"]))
            return plan
        plan.update(device="cuda", compute_type="int8_float16",
                    device_index=caps["gpu_index"],
                    label="显卡 CUDA（%s）" % (caps["gpu"] or {}).get("name", ""))
        plan["reason"] = "%s · 预计占显存 %d MB / 可用 %d MB" % (
            why, need, caps["budget_mb"])
        return plan

    def lid_plan(self):
        """语种识别（ONNX Runtime）用哪。"""
        caps = self.capabilities()
        o = self.options()
        want, why = self._want_gpu("lid")
        plan = {"providers": ["CPUExecutionProvider"], "intra_threads": min(4, caps["threads"]),
                "reason": why, "label": "CPU"}
        if want:
            for name in ("CUDAExecutionProvider", "DmlExecutionProvider"):
                if name in caps["ort"]:
                    plan["providers"] = [name, "CPUExecutionProvider"]
                    plan["label"] = "显卡 %s" % name
                    plan["reason"] = "%s · %s" % (why, name)
                    break
            else:
                plan["reason"] = "onnxruntime 没有显卡后端（当前：%s），语种识别留在 CPU" % (
                    "、".join(caps["ort"]) or "无")
        return plan

    def llama_plan(self, model_path=None):
        """GGUF 翻译（llama.cpp）用哪个后端、显卡放几层。"""
        caps = self.capabilities()
        o = self.options()
        ov = o.get("mt_device", "auto")
        if ov == "cpu":
            backend = "cpu"
        else:
            backend = self.llama_backend_name(force_gpu=(ov == "gpu"))
        meta = gguf_meta(model_path) if model_path else {}
        layers = int(meta.get("layers") or 0)
        file_mb = float(meta.get("file_mb") or 0)
        max_layers = layers + 1          # 加上输出层
        plan = {"backend": backend, "ngl": 0, "reason": "", "layers": layers,
                "max_layers": max_layers, "threads": caps["threads"]}
        if backend == "cpu":
            plan["reason"] = self._llama_cpu_reason(caps)
            return plan
        budget = caps["budget_mb"]
        per_layer = (file_mb / max_layers) if (file_mb and max_layers) else 0.0
        if not per_layer:
            # 读不出层数（罕见的老格式/自定义模型）：显存够就全放，不够就退回 CPU
            need_all = file_mb * 1.28 + 220 if file_mb else 2000
            if budget >= need_all:
                plan["ngl"] = 999
                plan["reason"] = ("%s · 全部层放显卡（GGUF 头读不出层数，按显存全放）"
                                  % ("CUDA" if plan["backend"] == "cuda" else "Vulkan"))
                return plan
            plan["backend"] = "cpu"
            plan["reason"] = ("读不出 GGUF 层数、显存也放不下（可用 %d MB），翻译用 CPU"
                              % budget)
            return plan
        # 只有「运算方式=同时」且没手动指定设备时才做分层（CPU 和显卡各算一半）
        if o["mode"] == "hybrid" and ov == "auto":
            # 混合模式：显卡放一半左右的层、其余留在 CPU，一次推理两边同时算
            fit = int(max(0, budget * 0.75) / per_layer)
            half = max(1, max_layers // 2)
            plan["ngl"] = max(0, min(fit, half, max_layers - 1))
        else:
            need_all = int(file_mb * 1.28 + 220)
            if budget >= need_all:
                plan["ngl"] = 999
            else:
                plan["ngl"] = max(0, int(max(0, budget * 0.8) / per_layer))
        if plan["ngl"] <= 0:
            plan["backend"] = "cpu"
            plan["reason"] = ("显存预算不够放模型（%s，可用 %d MB），翻译退回 CPU"
                              % (format_size(file_mb * 1048576), budget))
            return plan
        be_label = "CUDA" if plan["backend"] == "cuda" else "Vulkan"
        if plan["ngl"] >= max_layers and max_layers:
            plan["reason"] = "%s · 全部 %d 层放显卡（预计 %.0f MB / 可用 %d MB）" % (
                be_label, max_layers, file_mb * 1.28 + 220, budget)
        else:
            plan["reason"] = "%s · 显卡卸载 %d/%d 层，其余层在 CPU 上一起算（分层并行）" % (
                be_label, plan["ngl"], max_layers)
        return plan

    def _llama_cpu_reason(self, caps):
        o = self.options()
        if o["mode"] == "cpu":
            return "运算方式：仅 CPU"
        if not caps["gpu"]:
            return "没检测到 NVIDIA 显卡，翻译用 CPU"
        if not (llama_backend_ready("cuda") or llama_backend_ready("vulkan")):
            return "还没装显卡运行库（「设置… → 工具 → 算力分配…」→「下载显卡运行库」），翻译先用 CPU"
        return "翻译用 CPU"

    # -- 会话级资源预占用
    def begin_session(self, log=None):
        """开始监听前：按配置预占用显存/内存，并启动用量监控。"""
        log = log or self.log
        o = self.options()
        gpu = self.gpu(refresh=True)
        if o["mode"] != "cpu" and gpu and o["gpu_reserve_mb"] > 0:
            room = max(0, min(gpu.get("free_mb") or 0, gpu.get("total_mb") or 0)
                       - o["gpu_keep_free_mb"])
            want = min(o["gpu_reserve_mb"], room)
            if want < o["gpu_reserve_mb"]:
                log("显存只剩 %d MB 可用，预占用按 %d MB 算（配置里是 %d MB）"
                    % (room, want, o["gpu_reserve_mb"]))
            if self._vram.reserve(want, o["gpu_index"]):
                log("已预占用显存 %d MB（模型加载时会临时让出来，避免显存不够）" % want)
            else:
                log("显存预占用失败：%s" % self._vram.error)
        if o["ram_reserve_mb"] > 0:
            if self._ram.reserve(o["ram_reserve_mb"]):
                log("已预占用内存 %d MB" % o["ram_reserve_mb"])
            else:
                log("内存预占用失败（内存不够），跳过")
        self.start_monitor()
        self._log_plan(log)

    def end_session(self):
        """停止监听后：释放预占用。"""
        if self._vram.mb:
            self._vram.release()
            self.log("已释放预占用的显存")
        if self._ram.mb:
            self._ram.release()
            self.log("已释放预占用的内存")

    def release_reservations(self):
        self._vram.release()
        self._ram.release()

    def make_room_for_gpu(self, need_mb=0):
        """模型要上显卡前，先把预占用的显存让出来（不然可能刚好差一点）。"""
        if self._vram.mb > 0:
            self.log("模型要上显卡，先让出预占用的 %d MB 显存" % self._vram.mb)
            self._vram.release()

    def reserve_vram_now(self, mb=None):
        """立刻预占用一段显存（界面上的「测试/重新预占用」用）。"""
        o = self.options()
        mb = int(mb if mb is not None else o["gpu_reserve_mb"])
        if mb <= 0:
            return False, "预占用显存设成了 0，没有需要占用的部分"
        before = self.gpu(refresh=True) or {}
        if not self._vram.reserve(mb, o["gpu_index"]):
            return False, self._vram.error or "显存分配失败"
        after = self.gpu(refresh=True) or {}
        return True, "已预占用 %d MB 显存（显存占用 %d → %d MB）" % (
            mb, before.get("used_mb", 0), after.get("used_mb", 0))

    def release_vram_now(self):
        if self._vram.mb > 0:
            mb = self._vram.mb
            self._vram.release()
            return True, "已释放预占用的 %d MB 显存" % mb
        return False, "当前没有预占用显存"

    def _log_plan(self, log=None):
        log = log or self.log
        caps = self.capabilities()
        o = self.options()
        log("算力：%s" % COMPUTE_MODE_LABELS.get(o["mode"], o["mode"]))
        if caps["gpu"]:
            log("显卡：%s · 驱动 %s · 空闲显存 %d/%d MB · 本程序预算 %d MB"
                % (caps["gpu"]["name"], caps["gpu"].get("driver") or "?",
                   caps["gpu"]["free_mb"], caps["gpu"]["total_mb"], caps["budget_mb"]))
        else:
            log("显卡：%s" % (probe_gpus()["error"] or "未检测到"))
        log("CPU：%d 线程" % caps["threads"])

    # -- 用量监控（给界面显示）
    def start_monitor(self, interval=2.0):
        if self._monitor is not None and self._monitor.is_alive():
            return
        self._monitor_stop.clear()
        self._monitor = threading.Thread(target=self._monitor_loop, args=(interval,),
                                         daemon=True, name="compute-monitor")
        self._monitor.start()

    def stop_monitor(self):
        self._monitor_stop.set()

    def _monitor_loop(self, interval):
        while not self._monitor_stop.wait(interval):
            try:
                self._snap = self._read_snapshot()
                self._check_ram_limit()
            except Exception:
                pass

    def _check_ram_limit(self):
        """内存超过设定上限时提醒一次（30 秒内不重复），不影响运行。"""
        o = self.options()
        limit = o["ram_limit_mb"]
        rss = self._snap.get("rss_mb") or 0
        if limit <= 0 or not rss or rss <= limit:
            self._ram_warn_at = 0.0
            return
        now = time.time()
        if now - self._ram_warn_at < 30:
            return
        self._ram_warn_at = now
        self.log("内存占用 %d MB，已超过设定的上限 %d MB；可换小一点的识别模型，"
                 "或在「设置… → 工具 → 算力分配…」里把上限调大。" % (rss, limit))

    def _read_snapshot(self):
        gpu = self.gpu(refresh=True)
        return {
            "at": time.time(),
            "gpu": gpu,
            "mode": self.options()["mode"],
            "threads": self.cpu_threads(),
            "rss_mb": process_rss_mb(),
            "vram_reserved_mb": self._vram.mb,
            "ram_reserved_mb": self._ram.mb,
            "budget_mb": self.vram_budget_mb(gpu),
        }

    def snapshot(self):
        if not self._snap:
            try:
                self._snap = self._read_snapshot()
            except Exception:
                self._snap = {}
        return dict(self._snap)

    def summary_text(self, short=False):
        """主界面显示的一行算力状态（short=True 时把显卡名缩到最短）。"""
        snap = self.snapshot()
        o = self.options()
        parts = [tr_text(COMPUTE_MODE_SHORT.get(o["mode"], o["mode"]))]
        gpu = snap.get("gpu")
        if o["mode"] != "cpu" and gpu:
            name = gpu["name"]
            if short:
                for token in ("NVIDIA ", "GeForce ", "AMD ", "Radeon ", "Intel ",
                              " Laptop GPU", " Graphics", "GPU"):
                    name = name.replace(token, "")
                name = " ".join(name.split())[:16] or tr_text("显卡")
            parts.append(name)
            parts.append(tr_text("显存 %.1f/%.1f GB") % (gpu["used_mb"] / 1024.0,
                                                       gpu["total_mb"] / 1024.0))
            if snap.get("vram_reserved_mb"):
                parts.append(tr_text("预占 %d MB") % snap["vram_reserved_mb"])
        else:
            parts.append(tr_text("不占显存"))
        if snap.get("threads"):
            parts.append(tr_text("%d 线程") % snap["threads"])
        if snap.get("rss_mb"):
            parts.append(tr_text("内存 %d MB") % snap["rss_mb"])
        return " · ".join(parts)

    def describe(self, refresh=False):
        """给「算力分配…」窗口用的多行说明。"""
        caps = self.capabilities(refresh=refresh)
        o = self.options()
        gpu = caps["gpu"]
        lines = []
        lines.append(tr_text("运算方式：%s") % compute_mode_label(o["mode"]))
        if gpu:
            lines.append(tr_text("显卡：%s（第 %d 张）· 显存 %d/%d MB · 驱动 %s")
                         % (gpu["name"], gpu["index"], gpu["used_mb"],
                            gpu["total_mb"], gpu.get("driver") or "?"))
            lines.append(tr_text("显存预算：%d MB（上限 %s，给其它程序留 %d MB）")
                         % (caps["total_budget_mb"],
                            (tr_text("自动") if not o["gpu_mem_limit_mb"]
                             else "%d MB" % o["gpu_mem_limit_mb"]),
                            o["gpu_keep_free_mb"]))
        else:
            lines.append(tr_text("显卡：未检测到（%s）")
                         % (probe_gpus()["error"] or tr_text("无")))
        lines.append(tr_text("CUDA 运行库：%s") % tr_text(caps["cuda_msg"]))
        lines.append(tr_text("llama.cpp 显卡后端：%s")
                     % tr_text({"cuda": "CUDA 已就绪", "vulkan": "Vulkan 已就绪",
                                "cpu": "未启用（翻译走 CPU）"}[caps["llama_backend"]]))
        ti = caps["torch"]
        lines.append(tr_text("torch：%s（%s）")
                     % (ti.get("version") or tr_text("未安装"),
                        tr_text("CUDA 可用") if ti.get("cuda") else tr_text("只用 CPU")))
        lines.append(tr_text("CPU 线程：%d") % caps["threads"])
        # 三个阶段实际会落在哪、为什么
        try:
            ap = self.asr_plan(self.cfg.get("model_size"))
            lines.append(tr_text("  · 语音识别：%s") % tr_text(ap["label"]))
            if ap.get("reason"):
                lines.append("    %s" % tr_text(ap["reason"]))
        except Exception:
            pass
        try:
            lines.append(tr_text("  · 翻译：%s") % self._mt_label())
        except Exception:
            pass
        try:
            lines.append(tr_text("  · 语种识别：%s") % tr_text(self.lid_plan()["label"]))
        except Exception:
            pass
        snap = self.snapshot()
        lines.append(tr_text("预占用：显存 %d MB · 内存 %d MB")
                     % (snap.get("vram_reserved_mb", 0),
                        snap.get("ram_reserved_mb", 0)))
        if snap.get("rss_mb"):
            lines.append(tr_text("本程序当前内存：%d MB") % snap["rss_mb"])
        return "\n".join(lines)

    def _mt_label(self):
        """当前翻译方式会落在哪（给状态显示用）。"""
        eid = engine_id_of(self.cfg)
        if eid == ENGINE_HYMT3:
            return "%s（%s）" % ("混元MT3", self.llama_plan(hymt3_path())["reason"])
        if eid.startswith(GGUF_ENGINE_PREFIX):
            mid = eid[len(GGUF_ENGINE_PREFIX):]
            ent = find_custom_model(mid, "mt", self.cfg) or {}
            if not ent.get("path"):
                return "自定义 GGUF（文件不在）"
            return "自定义 GGUF（%s）" % self.llama_plan(ent["path"])["reason"]
        if eid == ENGINE_CLOUD:
            return "云端（不占本地算力）"
        if eid == ENGINE_NONE:
            return "只显示原文"
        p = None
        if argos_ready():
            cands = argos_package_dirs()
            if cands:
                p = os.path.join(sorted(cands)[-1], "model")
        if p is None:
            p = os.path.join(MODELS_DIR, NLLB_DIR)
        plan = self.ct2_plan(p, "mt", "离线翻译")
        return "%s（%s）" % (plan["label"], plan["reason"])


_COMPUTE = None
_COMPUTE_LOCK = threading.Lock()


def get_compute(cfg=None, log=None, refresh=False):
    """全局算力管理器（界面和引擎共用同一份，资源状态才不会被拆开看）。"""
    global _COMPUTE
    with _COMPUTE_LOCK:
        if _COMPUTE is None or refresh:
            _COMPUTE = ComputeManager(log or print)
        if cfg is not None:
            _COMPUTE.bind(cfg, log)
    return _COMPUTE


def asr_model_path(size, cfg=None):
    """识别模型目录（内置的在 models/ 下，自定义的按登记路径）。"""
    size = size or ""
    ent = find_custom_model(size, "asr", cfg)
    if ent and ent.get("path"):
        return ent["path"]
    return os.path.join(MODELS_DIR, size)


class GgufClient:
    """本地 GGUF 翻译模型（llama.cpp 子进程 + 本地 HTTP，完全离线）。

    混元MT3 和用户自己添加的 GGUF 模型都走这里，区别只有权重路径和提示词模板。
    以子进程方式启动 llama-server（只监听 127.0.0.1），首次启动要加载权重
    （1.8B 量化约 1~3 秒），之后每句约 0.1 秒（显卡）/ 0.3 秒（CPU）。
    用 CPU 版还是显卡版运行时、显卡放几层，由算力配置决定（见 ComputeManager）。
    """

    CREATE_NO_WINDOW = 0x08000000
    # 提示词模板：{text} {src_name} {tgt_name} 会被替换
    PROMPT_CHAT = "将以下文本翻译为{tgt_name}，注意只需要输出翻译后的结果，不要额外解释：\n\n{text}"
    PROMPT_PLAIN = ("Translate the following text into {tgt_name}. "
                    "Output only the translation, with no explanation:\n\n{text}")
    PROMPT_CHOICES = [("聊天式（混元/通用，推荐）", PROMPT_CHAT),
                      ("直译式（NLLB/OPUS 类）", PROMPT_PLAIN)]

    def __init__(self, model_path=None, log=print, prompt=None, name="GGUF 模型"):
        self.model_path = model_path
        self.log = log
        self.prompt = prompt or self.PROMPT_CHAT
        self.name = name
        self.proc = None
        self.port = None
        self._logf = None
        self._lock = threading.Lock()
        self._atexit = False
        self.compute = get_compute(log=log)
        self.backend = None
        self.ngl = 0

    @staticmethod
    def _free_port():
        import socket

        s = socket.socket()
        try:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]
        finally:
            s.close()

    def _resolve_model(self):
        """返回要加载的 GGUF 路径（子类可以在这里按需准备权重）。"""
        return self.model_path

    def start(self):
        """启动并等待模型加载完成（幂等，可重复调用）。"""
        with self._lock:
            if self.proc is not None and self.proc.poll() is None:
                return
            model = self._resolve_model()
            if not model or not os.path.isfile(model):
                raise RuntimeError("找不到 GGUF 模型文件：%s" % (model or "未设置"))
            self.model_path = model
            # 按算力配置决定：CPU 版 / CUDA 版 / Vulkan 版，显卡放几层
            plan = self.compute.llama_plan(model)
            backend = plan["backend"]
            self.backend, self.ngl = backend, plan["ngl"]
            server = ensure_llama_backend(backend, self.log)
            if backend != "cpu":
                self.compute.make_room_for_gpu()
            self.port = self._free_port()
            threads = plan["threads"]
            cmd = [server, "-m", model, "--host", "127.0.0.1",
                   "--port", str(self.port), "-c", "4096", "-t", str(threads),
                   "-ngl", str(self.ngl), "--no-webui", "--no-ui-mcp-proxy"]
            env = dict(os.environ)
            if backend == "cuda":
                # 多卡时只让 llama.cpp 看见选中的那张
                env["CUDA_VISIBLE_DEVICES"] = str(self.compute.options()["gpu_index"])
            logp = os.path.join(BASE, "appdata", "gguf-last-server.log")
            os.makedirs(os.path.dirname(logp), exist_ok=True)
            self._logf = open(logp, "w", encoding="utf-8")
            t0 = time.time()
            self.log("正在加载 %s（%s，%s）…"
                     % (self.name, {"cuda": "显卡 CUDA", "vulkan": "显卡 Vulkan",
                                    "cpu": "CPU"}[backend], plan["reason"]))
            self.proc = subprocess.Popen(
                cmd, stdout=self._logf, stderr=subprocess.STDOUT, env=env,
                creationflags=self.CREATE_NO_WINDOW)
            if not self._atexit:
                # 程序异常退出时也顺手收掉子进程，避免残留大模型服务
                import atexit

                atexit.register(self.stop)
                self._atexit = True
            while time.time() - t0 < 120:
                if self.proc.poll() is not None:
                    raise RuntimeError("llama-server 启动失败，详见 appdata/gguf-last-server.log")
                try:
                    with urllib.request.urlopen(
                            "http://127.0.0.1:%d/health" % self.port, timeout=2) as r:
                        if r.status == 200:
                            self.log("%s 已就绪（%s，%.1fs）"
                                     % (self.name, {"cuda": "显卡 CUDA",
                                                    "vulkan": "显卡 Vulkan",
                                                    "cpu": "CPU"}[backend],
                                        time.time() - t0))
                            return
                except Exception:
                    pass
                time.sleep(0.3)
            self.stop()
            raise RuntimeError("llama-server 启动超时")

    @staticmethod
    def _clean(text):
        text = (text or "").strip()
        # 去掉模型偶尔包上的引号
        for q in ('"', "'", "“", "”", "「", "」"):
            if len(text) >= 2 and text.startswith(q) and text.endswith(q):
                text = text[1:-1].strip()
        text = " ".join(text.splitlines()).strip()
        return text

    def _fill_prompt(self, text, src_name, tgt_name):
        out = self.prompt or self.PROMPT_CHAT
        for key, val in (("{text}", text), ("{src_name}", src_name or "原文"),
                         ("{tgt_name}", tgt_name or "中文")):
            out = out.replace(key, val)
        return out

    def translate(self, text, tgt_name="中文", src_name="英语", timeout=30):
        """翻译一句，返回译文；失败抛异常。"""
        self.start()
        prompt = self._fill_prompt(text, src_name, tgt_name)
        payload = {
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.2,
            "top_p": 0.6,
            "top_k": 20,
            "repetition_penalty": 1.05,
            "max_tokens": 256,
            "stream": False,
        }
        req = urllib.request.Request(
            "http://127.0.0.1:%d/v1/chat/completions" % self.port,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            obj = json.loads(r.read().decode("utf-8"))
        choices = obj.get("choices") or [{}]
        out = (choices[0].get("message") or {}).get("content", "")
        return self._clean(out)

    def stop(self):
        """关闭子进程，释放内存。"""
        p = self.proc
        self.proc = None
        if p is not None:
            try:
                p.terminate()
                p.wait(timeout=5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
        if self._logf is not None:
            try:
                self._logf.close()
            except Exception:
                pass
            self._logf = None


class HyMT3Client(GgufClient):
    """腾讯混元 Hy-MT3-1.8B 本地翻译（GGUF 权重 + llama.cpp，需要时自动下载）。"""

    def __init__(self, log=print):
        super().__init__(None, log, prompt=self.PROMPT_CHAT, name="混元MT3-1.8B")

    def _resolve_model(self):
        return ensure_hymt3(self.log)


# ---------------------------------------------------------------- 模型目录（可自由增删）
#
# 「模型管理…」窗口只认这张表：装 = 调 install()，卸 = 删 delete 里的路径并让模型
# 不再被后台偷偷下载回来；自定义模型额外登记在 config["custom_models"] 里。

def _whisper_entry(key):
    d = os.path.join(MODELS_DIR, key)
    return {
        "id": key, "kind": "asr", "label": asr_label(key),
        "note": "Whisper · " + tr_text("仅英语" if key.endswith(".en")
                                       else "多语种（可自动检测语种）"),
        "approx": WHISPER_MB.get(key, 0) * 1024 * 1024,
        "paths": [d], "delete": [d],
        "ready": lambda: whisper_dir_ready(d),
        "install": lambda log: ensure_model(key, log),
        "removable": True,
    }


def _qwen_entry(key):
    d = qwen_asr_dir(key)
    mb = 1560 if "0.6" in key else 4100
    return {
        "id": key, "kind": "asr", "label": asr_label(key),
        "note": "Qwen3-ASR · 52 语种 + 22 种中文方言",
        "approx": mb * 1024 * 1024,
        "paths": [d], "delete": [d],
        "ready": lambda: qwen_asr_ready(key),
        "install": lambda log: ensure_qwen_asr(key, log),
        "removable": True,
    }


def _lid_entry():
    d = langid_dir()
    return {
        "id": "langid", "kind": "aux", "label": "语种识别 VoxLingua107（辅助）",
        "note": "自动检测语种时用 · 107 语种 · 纯 CPU 一条 15–40ms",
        "approx": 83 * 1024 * 1024,
        "paths": [d], "delete": [d],
        "ready": langid_ready,
        "install": lambda log: ensure_langid(log),
        "removable": True,
    }


def _ppocr_entry():
    d = ppocr_dir()
    return {
        "id": "ppocrv5", "kind": "aux",
        "label": "屏幕取词 PP-OCRv5（本地·更准）",
        "note": "PaddleOCR PP-OCRv5 移动端 ONNX · 中/英/日 · 纯 CPU · 约 22MB",
        "approx": 22 * 1024 * 1024,
        "paths": [d], "delete": [d],
        "ready": ppocr_ready,
        "install": lambda log: ensure_ppocr(log),
        "removable": True,
    }


def _argos_entry():
    dirs = argos_package_dirs()
    return {
        "id": "argos-en-zh", "kind": "mt", "engine": ENGINE_LOCAL,
        "label": "离线翻译·英中轻量包（Argos，随程序附带）",
        "note": "英语→中文优先用它，最快 · 随程序附带，不能在这里卸载",
        "approx": 0,
        "paths": dirs, "delete": [],        # 自带的语言包不删，避免把基础功能弄没
        "ready": argos_ready,
        "install": None,
        "removable": False,
    }


def _nllb_entry():
    d = os.path.join(MODELS_DIR, NLLB_DIR)
    return {
        "id": "nllb200", "kind": "mt", "engine": ENGINE_LOCAL,
        "label": "NLLB-200 多语种翻译（本地）",
        "note": "200 语种 · 离线翻译在非英语时用它，也是其它方式的兜底",
        "approx": 620 * 1024 * 1024,
        "paths": [d], "delete": [d],
        "ready": nllb_ready,
        "install": lambda log: ensure_nllb(log),
        "removable": True,
    }


def _hymt3_entry():
    p = hymt3_path()
    return {
        "id": "hymt3", "kind": "mt", "engine": ENGINE_HYMT3,
        "label": "混元MT3 1.8B（本地翻译）",
        "note": "102 语种 · 需要 llama.cpp 运行时",
        "approx": 1382 * 1024 * 1024,
        "paths": [os.path.dirname(p)], "delete": [p],
        "ready": hymt3_ready,
        "install": lambda log: ensure_hymt3(log),
        "removable": True,
    }


def _llama_entry():
    return {
        "id": "llama-runtime", "kind": "mt", "label": "llama.cpp 推理运行时（CPU）",
        "note": "混元MT3 和自定义 GGUF 共用，删了下次用会重新下载",
        "approx": 63 * 1024 * 1024,
        "paths": [LLAMA_DIR], "delete": [LLAMA_DIR],
        "ready": lambda: llama_backend_ready("cpu"),
        "install": lambda log: ensure_llama_backend("cpu", log),
        "removable": True,
    }


def _llama_gpu_entry(backend):
    """显卡版 llama.cpp 运行时（CUDA 包同时给 Whisper/NLLB 提供 cuBLAS）。"""
    d = llama_backend_dir(backend)
    if backend == "cuda":
        label = "显卡运行库（CUDA 12 · 识别/翻译都能加速）"
        note = ("装好后显卡加速可用：Whisper 识别、NLLB/Argos 翻译、混元MT3。"
                "约 715MB，只需下一次")
        approx = 715 * 1024 * 1024
    else:
        label = "显卡运行库（Vulkan · 只能加速 GGUF 翻译）"
        note = "非 NVIDIA 显卡用；识别和离线翻译仍走 CPU。约 37MB"
        approx = 37 * 1024 * 1024
    return {
        "id": "llama-runtime-%s" % backend, "kind": "mt", "label": label,
        "note": note,
        "approx": approx,
        "paths": [d], "delete": [d],
        "ready": lambda b=backend: llama_backend_ready(b),
        "install": lambda log, b=backend: ensure_llama_backend(b, log),
        "removable": True,
    }


def _cloud_entry(cfg=None):
    cfg = cfg if cfg is not None else load_config()
    vkey = bool(cloud_conf(cfg, "voice")["key"])
    okey = bool(cloud_conf(cfg, "ocr")["key"])
    return {
        "id": "cloud", "kind": "mt", "engine": ENGINE_CLOUD,
        "label": ENGINE_LABELS[ENGINE_CLOUD],
        "note": "联网 · 不占磁盘 · 语音%s / 取词%s（「设置…→云端接口分配」可各填各的）"
                % ("已填密钥" if vkey else "没填密钥",
                   "已填密钥" if okey else "没填密钥"),
        "approx": 0, "paths": [], "delete": [],
        "ready": lambda: (vkey or okey),
        "install": None, "removable": False,
    }


def _none_entry():
    return {
        "id": "none", "kind": "mt", "engine": ENGINE_NONE,
        "label": ENGINE_LABELS[ENGINE_NONE],
        "note": "不翻译，只把识别出的原文显示在字幕上",
        "approx": 0, "paths": [], "delete": [],
        "ready": lambda: True, "install": None, "removable": False,
    }


def custom_asr_entries(cfg=None):
    out = []
    for ent in custom_models(cfg, "asr"):
        path = ent.get("path") or ""
        inside = bool(path) and _inside(path, MODELS_DIR)
        out.append({
            "id": ent["id"], "kind": "asr", "custom": True, "custom_id": ent["id"],
            "label": ent.get("label") or ent.get("name") or ent["id"],
            "note": "%s · %s" % ("从 HuggingFace 下载" if ent.get("repo") else "本地目录",
                                 path or "（未设置）"),
            "approx": 0,
            "paths": [path] if path else [],
            "delete": [path] if inside else [],
            "external": not inside,
            "ready": lambda p=path: whisper_dir_ready(p),
            "install": (lambda log, e=ent: download_whisper_model(e, log))
                       if ent.get("repo") else None,
            "removable": True,
        })
    return out


def custom_mt_entries(cfg=None):
    out = []
    for ent in custom_models(cfg, "mt"):
        path = ent.get("path") or ""
        inside = bool(path) and _inside(path, MODELS_DIR)
        eid = GGUF_ENGINE_PREFIX + ent["id"]
        can_dl = bool(ent.get("url"))
        out.append({
            "id": eid, "kind": "mt", "custom": True, "custom_id": ent["id"],
            "engine": eid,
            "label": "GGUF：%s（本地）" % (ent.get("name") or ent["id"]),
            "note": "自定义 GGUF · %s" % (path or "（未设置）"),
            "approx": 0,
            "paths": [path] if path else [],
            "delete": [path] if inside else [],
            "external": not inside,
            "ready": lambda p=path: (bool(p) and os.path.isfile(p)
                                     and os.path.getsize(p) > 1024 * 1024),
            "install": (lambda log, e=ent: download_gguf_model(e, log)) if can_dl else None,
            "removable": True,
        })
    return out


def _cloud_asr_entry(cfg=None):
    cfg = cfg if cfg is not None else load_config()
    conf = cloud_asr_conf(cfg)
    has_key = bool(conf["key"])
    return {
        "id": CLOUD_ASR_ID, "kind": "asr",
        "label": ASR_LABELS[CLOUD_ASR_ID],
        "note": "联网 · 不占磁盘 · %s · %s（在「设置… → 云端接口」里改地址 / 模型 / Key）"
                % (conf["model"], "已填密钥" if has_key else "还没填密钥"),
        "approx": 0, "paths": [], "delete": [],
        "ready": lambda: has_key,
        "install": None, "removable": False,
    }


def builtin_asr_entries(cfg=None):
    """内置识别模型（按 ASR_ORDER 排）。"""
    out = []
    for key in ASR_ORDER:
        if key == CLOUD_ASR_ID:
            out.append(_cloud_asr_entry(cfg))
        elif key in MODEL_REPOS:
            out.append(_whisper_entry(key))
        elif key in QWEN_ASR_MODELS:
            out.append(_qwen_entry(key))
    return out


def model_entries(cfg=None, kind=None):
    """模型管理窗口的数据源。kind: asr / aux / mt，None = 全部。"""
    out = []
    if kind in (None, "asr"):
        out.extend(builtin_asr_entries(cfg))
        out.extend(custom_asr_entries(cfg))
    if kind in (None, "aux"):
        out.append(_lid_entry())
        out.append(_ppocr_entry())
    if kind in (None, "mt"):
        out.extend([_argos_entry(), _nllb_entry(), _hymt3_entry(), _llama_entry(),
                    _llama_gpu_entry("cuda"), _llama_gpu_entry("vulkan"),
                    _cloud_entry(cfg), _none_entry()])
        out.extend(custom_mt_entries(cfg))
    return out


def model_disk_usage(entries):
    """这些模型实际占用的磁盘体积（同一路径只算一次）。"""
    seen = {}
    for ent in entries:
        for p in ent.get("paths") or []:
            if p and os.path.exists(p):
                seen[_norm(p)] = _path_size(p)
    return sum(seen.values())


def install_model(entry, log=print):
    """下载/安装一个模型。先清掉「已卸载」标记，装成功后也不留标记。"""
    fn = entry.get("install")
    if fn is None:
        raise RuntimeError("该模型不需要下载")
    if not entry.get("custom"):
        set_model_removed(entry["id"], False)
    res = fn(log)
    if not entry.get("custom"):
        set_model_removed(entry["id"], False)
    return res


def uninstall_model(entry, log=print, cfg=None):
    """卸载模型：删掉程序目录里的文件（外部目录只取消登记），并防止它被自动下回来。

    返回释放的字节数。
    """
    # 先量体积：取消下载会把 .part 清掉，取消之后再量就不准了
    targets = []
    freed = 0
    for p in entry.get("delete") or []:
        if not p or not os.path.exists(p):
            continue
        if not any(_inside(p, root) for root in DELETE_ROOTS):
            log("跳过程序目录外的文件：%s（只取消登记，不删除）" % p)
            continue
        targets.append(p)
        freed += _path_size(p)

    # 正在下载就先取消并等它松手：.part 文件被占用时删不动，硬删只会留下垃圾
    if download_active():
        log("检测到正在下载，先取消…")
        cancel_downloads()
        if not wait_downloads(10.0):
            log("下载线程没能在 10 秒内停下，可能还有文件被占用。")

    failed = []
    for p in targets:
        if not _remove_path(p):
            failed.append(p)
    # 目录还留着（比如删到一半被占用）就顺手清掉里面的 .part 半截文件，
    # 别让“卸载过的模型”还占着几个 GB；只在模型自己的目录里动手，不碰别处
    for p in entry.get("paths") or []:
        if not p or not os.path.isdir(p):
            continue
        if not any(_inside(p, root) for root in DELETE_ROOTS):
            continue
        try:
            names = os.listdir(p)
        except OSError:
            continue
        for name in names:
            if name.endswith(".part"):
                fp = os.path.join(p, name)
                freed += _path_size(fp)
                _remove_path(fp)
    if entry.get("custom"):
        drop_custom_model(entry.get("custom_id") or entry["id"], cfg)
    else:
        set_model_removed(entry["id"], True)
    if failed:
        log("以下文件没删掉（可能仍被占用，可稍后重试）：%s"
            % "，".join(os.path.basename(x) for x in failed))
    return freed


def clean_model_leftovers(log=print):
    """清理下载残留：huggingface 缓存目录（models/models--*）和所有 .part 半截文件。"""
    freed = 0
    if not os.path.isdir(MODELS_DIR):
        return 0
    for name in os.listdir(MODELS_DIR):
        p = os.path.join(MODELS_DIR, name)
        if name.startswith("models--") and os.path.isdir(p):
            freed += _path_size(p)
            _remove_path(p)
    for root, _dirs, files in os.walk(MODELS_DIR):
        for name in files:
            if name.endswith(".part"):
                p = os.path.join(root, name)
                freed += _path_size(p)
                _remove_path(p)
    return freed


def download_gguf_model(ent, log=print):
    """按登记里记的网址重新下载自定义 GGUF 模型。"""
    url = (ent.get("url") or "").strip()
    if not url:
        raise RuntimeError("没有记下载网址，请删除后重新添加")
    target = ent.get("path") or os.path.join(MODELS_DIR, "custom-mt", ent["id"] + ".gguf")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    log("下载自定义翻译模型 %s …" % (ent.get("name") or ent["id"]))
    _download_file(url, target, log, timeout=60)
    if not (os.path.isfile(target) and os.path.getsize(target) > 1024 * 1024):
        raise RuntimeError("下载的文件不像 GGUF 模型：%s" % target)
    return target


# ---------------------------------------------------------------- 音频设备

def list_input_sources():
    """返回 [(显示名, 设备id)]：优先系统回环（游戏声音），也可选麦克风。"""
    import soundcard as sc

    out = []
    for mic in sc.all_microphones(include_loopback=True):
        kind = "回环" if getattr(mic, "isloopback", False) else "麦克风"
        out.append(("%s｜%s" % (kind, mic.name), mic.id))
    return out


def probe_channel_levels(device_ids, seconds=2.0):
    """并发探测各通道当前音量，返回 {设备id: RMS峰值}。用于判断通道是否真的有声音。"""
    import soundcard as sc

    results = {}
    lock = threading.Lock()

    def scan(did):
        peak = 0.0
        try:
            m = sc.get_microphone(id=did, include_loopback=True)
            with m.recorder(samplerate=SAMPLE_RATE, channels=1, blocksize=BLOCK) as rec:
                t0 = time.time()
                while time.time() - t0 < seconds:
                    x = np.asarray(rec.record(numframes=BLOCK), dtype=np.float32)
                    if x.ndim > 1:
                        x = x[:, 0]
                    if x.size:
                        peak = max(peak, float(np.sqrt(np.mean(x * x))))
        except Exception:
            peak = -1.0
        with lock:
            results[did] = peak

    ths = [threading.Thread(target=scan, args=(d,), daemon=True) for d in device_ids]
    for t in ths:
        t.start()
    for t in ths:
        t.join(timeout=seconds + 6)
    return results


def pick_working_microphone(log=print):
    """快速探测真实麦克风，返回第一个有信号的；都没有则返回 None。

    系统默认麦克风可能是 Sonar 这类虚拟设备（未路由物理麦克风时全静音），
    直接用它会导致"麦克风没反应"，所以优先挑真实有信号的设备。
    """
    import soundcard as sc

    mics = [m for m in sc.all_microphones(include_loopback=True)
            if not getattr(m, "isloopback", False)]
    if not mics:
        return None
    levels = probe_channel_levels([m.id for m in mics], seconds=0.6)
    best = max(mics, key=lambda m: levels.get(m.id, -1))
    if levels.get(best.id, -1) > 0.0005:
        log("已自动选择有信号的麦克风：%s" % best.name)
        return best
    return None


# ---------------------------------------------------------------- 语种识别

_SCRIPT_BLOCKS = (
    ("han", ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF))),
    ("kana", ((0x3040, 0x30FF), (0x31F0, 0x31FF))),
    ("hangul", ((0x1100, 0x11FF), (0x3130, 0x318F), (0xAC00, 0xD7AF))),
    ("cyrillic", ((0x0400, 0x052F),)),
    ("greek", ((0x0370, 0x03FF),)),
    ("arabic", ((0x0600, 0x06FF), (0x0750, 0x077F), (0xFB50, 0xFDFF))),
    ("hebrew", ((0x0590, 0x05FF),)),
    ("thai", ((0x0E00, 0x0E7F),)),
    ("devanagari", ((0x0900, 0x097F),)),
    ("latin", ((0x0041, 0x005A), (0x0061, 0x007A), (0x00C0, 0x024F), (0x1E00, 0x1EFF))),
)

# 这些语种应该出现的书写系统；没列到的默认按拉丁字母算
_LANG_SCRIPTS = {
    "ja": ("kana", "han"), "zh": ("han",), "ko": ("hangul",),
    "ru": ("cyrillic",), "uk": ("cyrillic",), "bg": ("cyrillic",),
    "ar": ("arabic",), "fa": ("arabic",), "ur": ("arabic",),
    "he": ("hebrew",), "th": ("thai",), "hi": ("devanagari",), "el": ("greek",),
}


def dominant_script(text):
    """粗略判断文本主要用哪种书写系统，返回 (名称, 占比)。"""
    counts = {}
    for ch in text:
        o = ord(ch)
        if o < 0x41:
            continue
        for name, blocks in _SCRIPT_BLOCKS:
            if any(a <= o <= b for a, b in blocks):
                counts[name] = counts.get(name, 0) + 1
                break
    total = sum(counts.values())
    if not total:
        return None, 0.0
    name = max(counts, key=counts.get)
    return name, counts[name] / float(total)


def script_conflicts(lang, text):
    """文本的书写系统和判出来的语种是不是明显打架（只用来否决，不主判）。"""
    if not lang or not text:
        return False
    script, share = dominant_script(text)
    if not script or share < 0.6:
        return False
    return script not in _LANG_SCRIPTS.get(lang, ("latin",))


class LangID:
    """VoxLingua107 ECAPA-TDNN 语种识别（ONNX Runtime）。

    模型直接吃 16kHz 单声道波形（float32, [-1,1]），一进两出：107 类 logits
    + 256 维 embedding；fbank 预处理已经折进计算图，不需要 torch / torchaudio。
    设备按算力配置走：onnxruntime 有 CUDA/DirectML 后端就用显卡，否则 CPU。
    """

    def __init__(self, log=print):
        self.log = log
        self.sess = None
        self.input_name = "audio"
        self.output_name = "logits"
        self.codes = []      # 下标 -> 本应用使用的语种代码
        self.cands = None    # 候选下标（去掉本应用不支持的冷门语种）
        self.failed = False
        self.compute = get_compute(log=log)

    @property
    def ready(self):
        return self.sess is not None

    def load(self):
        if self.sess is not None or self.failed:
            return self.ready
        try:
            import onnxruntime as ort

            d = ensure_langid(self.log)
            plan = self.compute.lid_plan()
            so = ort.SessionOptions()
            so.intra_op_num_threads = plan.get("intra_threads", 2)
            so.inter_op_num_threads = 1
            so.log_severity_level = 3
            t0 = time.time()
            try:
                self.sess = ort.InferenceSession(
                    os.path.join(d, "voxlingua107.onnx"),
                    sess_options=so, providers=plan["providers"])
            except Exception as e:
                if plan["providers"] == ["CPUExecutionProvider"]:
                    raise
                self.log("语种识别用显卡后端失败（%s），改用 CPU。" % e)
                self.sess = ort.InferenceSession(
                    os.path.join(d, "voxlingua107.onnx"),
                    sess_options=so, providers=["CPUExecutionProvider"])
                plan["label"] = "CPU"
            self.input_name = self.sess.get_inputs()[0].name
            outs = [o.name for o in self.sess.get_outputs()]
            self.output_name = "logits" if "logits" in outs else outs[0]
            with open(os.path.join(d, "lang_map.json"), "r", encoding="utf-8") as f:
                labels = json.load(f)
            self.codes = []
            for i in range(len(labels)):
                iso = (labels.get(str(i)) or {}).get("iso", "")
                self.codes.append(LID_ALIAS.get(iso, iso))
            # 只在应用支持的语种里挑：短句时能显著减少“被冷门语种抢走”的错误
            keep = [i for i, c in enumerate(self.codes) if c in LANG_TABLE]
            self.cands = keep if len(keep) > 20 else None
            self.log("语种识别模型已就绪：VoxLingua107 ECAPA · %d 语种 · %s · %d 线程（%.1fs）"
                     % (len(self.codes), plan["label"],
                        plan.get("intra_threads", 2), time.time() - t0))
            return True
        except Exception as e:
            self.failed = True
            self.log("语种识别模型不可用（不影响正常识别）：%s" % e)
            return False

    def predict(self, audio):
        """返回 (语种代码, 置信度, 前三名)；失败返回 (None, 0.0, [])。"""
        if self.sess is None:
            return None, 0.0, []
        try:
            x = np.asarray(audio, dtype=np.float32).reshape(1, -1)
            if not np.all(np.isfinite(x)):
                x = np.nan_to_num(x)
            logits = np.asarray(
                self.sess.run([self.output_name], {self.input_name: x})[0])[0]
            p = np.exp(logits - float(np.max(logits)))
            p /= (float(p.sum()) or 1.0)
            if self.cands:
                mask = np.zeros_like(p)
                mask[self.cands] = p[self.cands]
                p = mask / (float(mask.sum()) or 1.0)
            order = np.argsort(p)[::-1][:3]
            top = [(self.codes[i], float(p[i])) for i in order]
            return top[0][0], top[0][1], top
        except Exception as e:
            self.log("语种识别出错：%s" % e)
            return None, 0.0, []


class LangTracker:
    """语种投票 + 迟滞。

    同一局游戏里语种很少来回变，所以不采信单句结果：累计最近几次的加权票数，
    新语种要明显领先（LID_SWITCH_MARGIN 倍）才切换，避免字幕语种乱跳。
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.scores = {}
        self.confs = {}      # 每个语种的置信度滑动平均
        self.pending = None  # (语种, 连续高置信票数)
        self.current = None
        self.conf = 0.0

    def reset(self):
        with self.lock:
            self.scores.clear()
            self.confs.clear()
            self.pending = None
            self.current = None
            self.conf = 0.0

    def vote(self, lang, conf, seconds):
        if not lang or conf < LID_MIN_CONF or seconds <= 0:
            return self.current, self.conf
        w = (conf - LID_MIN_CONF + 0.08) * min(float(seconds), 3.0)
        with self.lock:
            for k in list(self.scores):
                self.scores[k] *= LID_VOTE_DECAY
            self.scores[lang] = self.scores.get(lang, 0.0) + w
            self.confs[lang] = 0.6 * self.confs.get(lang, conf) + 0.4 * conf
            if len(self.scores) > 3:
                for k, _v in sorted(self.scores.items(), key=lambda kv: kv[1])[:-3]:
                    self.scores.pop(k, None)
            total = sum(self.scores.values()) or 1.0
            best = max(self.scores, key=self.scores.get)

            # 连续两次高置信度的“另一个语种”说明真的换语言了（换房间/换队友），
            # 否则一开始判错就会一直粘在错的语种上出不来
            if lang != self.current and conf >= 0.7:
                if self.pending and self.pending[0] == lang:
                    self.pending = (lang, self.pending[1] + 1)
                else:
                    self.pending = (lang, 1)
            else:
                self.pending = None

            share = self.scores[best] / total
            cur_conf = self.confs.get(best, 0.0) * (0.5 + 0.5 * min(1.0, share))
            if self.current is None:
                self.current, self.conf = best, cur_conf
            elif best == self.current:
                self.conf = cur_conf
            else:
                cur = self.scores.get(self.current, 0.0)
                forced = bool(self.pending and self.pending[0] == best and self.pending[1] >= 2)
                if forced or (self.scores[best] >= cur * LID_SWITCH_MARGIN
                              and self.scores[best] >= 0.45):
                    self.current, self.conf = best, cur_conf
                    self.pending = None
            return self.current, self.conf

    def demote(self, lang):
        """本句识别出来的文字和这个语种对不上时，减掉它的票。"""
        with self.lock:
            if lang in self.scores:
                self.scores[lang] *= 0.3


# ---------------------------------------------------------------- 语音识别 + 翻译

class Engine:
    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        self.model = None
        self.model_size = None
        self.qwen_processor = None
        self.asr_kind = "whisper"
        self.asr_multilingual = True
        self.asr_device = "cpu"          # 实际加载到的设备（cpu / cuda）
        self.argos = None
        self.nllb = None
        self.hy = None
        self.gguf = None                  # 自定义 GGUF 翻译模型
        self.gguf_id = None
        self.last_lang = None
        self.last_lang_prob = 0.0
        self.lock = threading.Lock()
        self._argos_lock = threading.Lock()
        self._nllb_lock = threading.Lock()
        self._mt_init_lock = threading.Lock()   # 翻译模型初始化的锁（翻译线程和预热线程会撞）
        # 语种识别（自动检测模式下用）
        self.lid = None
        self.lid_lock = threading.Lock()
        self.tracker = LangTracker()
        self._lid_tail = np.zeros(0, dtype=np.float32)
        self._lid_raw = (None, 0.0)      # 本句原始判定（未经投票）
        self.compute = get_compute(cfg, log)
        self._qwen_device = "cpu"
        self._qwen_dtype = None
        self._cloud_merge_roles = {"voice": False, "ocr": False}
        #  云端模型不认 system 角色时，改把要求并进 user（两条链路各自记忆）
        self._cloud_lang_warned = set()   # 云端识别不支持的语种只提示一次

    # -- 语种识别
    def load_lid(self):
        """加载语种识别模型（失败只记日志，不影响正常识别）。"""
        with self.lid_lock:
            if self.lid is not None and self.lid.ready:
                return True
            if self.lid is None:
                self.lid = LangID(self.log)
            return self.lid.load()

    def _lid_window(self, audio):
        """把上一句的尾巴和这一句拼起来，凑够判语种用的窗口。"""
        a = np.asarray(audio, dtype=np.float32).reshape(-1)
        prev = self._lid_tail
        if prev.size and prev.size <= SAMPLE_RATE:
            a = np.concatenate([prev, a])
        if a.size > SAMPLE_RATE * LID_MAX_SECONDS:
            a = a[-int(SAMPLE_RATE * LID_MAX_SECONDS):]
        return a

    def _lid_pick(self, audio, preview=False):
        """判语种，返回 (语种, 置信度)；没判出来返回 (None, 0.0)。"""
        lid = self.lid
        if lid is None or not lid.ready:
            return None, 0.0
        win = self._lid_window(audio)
        if preview:
            # 预览只是半截音频，不判也不投票，沿用已经定下来的语种
            return self.tracker.current, self.tracker.conf
        if win.size < SAMPLE_RATE * LID_MIN_SECONDS:
            return self.tracker.current, self.tracker.conf
        self._lid_tail = np.asarray(audio, dtype=np.float32)[-int(SAMPLE_RATE * 0.8):]
        lang, conf, top = lid.predict(win)
        self._lid_raw = (lang, conf)
        before = self.tracker.current
        cur, c = self.tracker.vote(lang, conf, win.size / float(SAMPLE_RATE))
        if cur and before and cur != before:
            alt = ", ".join("%s %.0f%%" % (lang_display(k), v * 100) for k, v in top[1:3])
            self.log("语种切换：%s（置信度 %.0f%%，次选 %s）"
                     % (lang_display(cur), c * 100, alt or "无"))
        return cur, c

    # -- 语音识别
    def load_asr(self, size):
        if self.model is not None and self.model_size == size:
            return
        if size == CLOUD_ASR_ID and self.asr_kind == "cloud" \
                and self.model_size == size:
            return
        self._unload_asr()
        self.compute.bind(self.cfg, self.log)
        if asr_kind(size) == "cloud":
            conf = cloud_asr_conf(self.cfg)
            if not conf["key"]:
                raise RuntimeError("云端识别还没填 API Key。请在「设置… → 云端接口」里填写。")
            self.model = None
            self.qwen_processor = None
            self.model_size = size
            self.asr_kind = "cloud"
            self.asr_multilingual = True
            self.asr_device = "cloud"
            self.log("语音识别：云端 %s（接口 %s）" % (conf["model"], conf["base"]))
            self.log("语音会发送到该服务商；云端识别只出整句，边说边出字自动停用。")
            return
        if asr_kind(size) == "qwen":
            self._load_qwen_asr(size)
            return
        # 先把模型准备好，再算设备（这样刚下载完的模型也能直接上显卡），
        # 并把显卡运行库目录加进 DLL 搜索路径，之后才导入 ctranslate2
        path = ensure_model(size, self.log)
        prepare_gpu_env("cuda")
        plan = self.compute.asr_plan(size)
        self._log_asr_plan(plan)
        from faster_whisper import WhisperModel

        if plan["device"] != "cpu":
            self.compute.make_room_for_gpu()
        t0 = time.time()
        try:
            self.model = WhisperModel(path, device=plan["device"],
                                      device_index=plan["device_index"],
                                      compute_type=plan["compute_type"],
                                      cpu_threads=plan["cpu_threads"],
                                      num_workers=1, local_files_only=True)
        except Exception as e:
            if plan["device"] == "cpu":
                raise
            self.log("显卡加载语音识别失败（%s），自动改用 CPU 重试。" % e)
            plan = self.compute.cpu_asr_plan()
            self.model = WhisperModel(path, device="cpu", compute_type="int8",
                                      cpu_threads=plan["cpu_threads"],
                                      num_workers=1, local_files_only=True)
        self.asr_device = plan["device"]
        self.model_size = size
        self.asr_kind = "whisper"
        # 以模型自己的信息为准（自定义模型可能没有 .en 后缀）
        try:
            self.asr_multilingual = bool(self.model.model.is_multilingual)
        except Exception:
            self.asr_multilingual = not asr_is_english_only(size)
        kind = "多语种（可自动检测语种）" if self.asr_multilingual else "纯英文"
        self.log("语音识别模型已加载：%s · %s · %s · %d 线程（%.1fs）"
                 % (asr_label(size), kind, plan["label"], plan["cpu_threads"],
                    time.time() - t0))

    def _log_asr_plan(self, plan):
        if plan.get("reason"):
            self.log("识别设备：%s（%s）" % (plan["label"], plan["reason"]))

    def _unload_asr(self):
        self.model = None
        self.qwen_processor = None
        self.asr_kind = "whisper"
        self.asr_multilingual = True
        self.asr_device = "cpu"
        self._free_gpu_cache()
        try:
            import gc

            gc.collect()
        except Exception:
            pass

    def _free_gpu_cache(self):
        """让 torch 把不用的显存还给系统（没装 torch 或没用显卡时什么也不做）。"""
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    def _load_qwen_asr(self, size):
        import torch
        from transformers import AutoModelForMultimodalLM, AutoProcessor

        d = ensure_qwen_asr(size, self.log)
        plan = self.compute.qwen_plan(size)
        self._log_asr_plan(plan)
        dtype = torch.bfloat16 if plan.get("dtype") == "bfloat16" else torch.float16
        gpu_idx = int(plan.get("device_index") or 0)
        qwen_dev = "cuda:%d" % gpu_idx
        if plan["device"] == "cuda":
            try:
                torch.cuda.set_device(gpu_idx)
                budget = self.compute.vram_budget_mb()
                total = (self.compute.gpu() or {}).get("total_mb") or 0
                if total > 0 and budget > 0:
                    # 给 torch 划一条显存红线，越界它自己会报 OOM 而不是把游戏挤崩
                    torch.cuda.set_per_process_memory_fraction(
                        min(1.0, budget / float(total)))
                self.compute.make_room_for_gpu()
                torch.cuda.init()
            except Exception as e:
                self.log("设置 torch 显存上限失败（不影响使用）：%s" % e)
        t0 = time.time()
        self.qwen_processor = AutoProcessor.from_pretrained(d)
        try:
            self.model = AutoModelForMultimodalLM.from_pretrained(
                d, dtype=dtype, low_cpu_mem_usage=True)
        except Exception as e:
            if plan["device"] == "cpu":
                raise
            self.log("%s 加载到显卡失败（%s），改用 CPU。" % (size, e))
            plan = self.compute.cpu_asr_plan()
            dtype = torch.bfloat16
            self.model = AutoModelForMultimodalLM.from_pretrained(
                d, dtype=dtype, low_cpu_mem_usage=True)
        if plan["device"] == "cuda":
            self.model.to(qwen_dev)
        else:
            try:
                torch.set_num_threads(plan["cpu_threads"])
            except Exception:
                pass
        self.model.eval()
        self._qwen_device = qwen_dev if plan["device"] == "cuda" else "cpu"
        self._qwen_dtype = dtype
        self.asr_device = plan["device"]
        self.model_size = size
        self.asr_kind = "qwen"
        self.log("%s 已加载（%s，%d 线程，%.1fs）%s"
                 % (size, plan["label"], plan["cpu_threads"], time.time() - t0,
                    "" if plan["device"] == "cuda" else "，CPU 推理较慢"))

    def transcribe(self, audio, preview=False, _retry=False):
        """返回识别文本；检测到的语种记录在 last_lang。"""
        if self.asr_kind == "cloud":
            return self._transcribe_cloud(audio, preview)
        if self.asr_kind == "qwen":
            return self._transcribe_qwen(audio)
        want = (self.cfg.get("src_lang") or "auto").strip()
        multilingual = self.asr_multilingual

        # 自动检测模式：先用小模型把语种判准，再让 Whisper 按这个语种解码。
        # 判不准（或没装模型）就退回 Whisper 自己的检测。
        lid_lang, lid_conf = None, 0.0
        if not preview:
            self._lid_raw = (None, 0.0)    # 别把上一句的判定带到这一句
        if (multilingual and self.cfg.get("lid", True)
                and (not want or want == "auto")):
            lid_lang, lid_conf = self._lid_pick(audio, preview)

        if not multilingual:
            lang = "en"                     # 纯英文模型只能识别英语
        elif want and want != "auto":
            lang = want
        elif lid_lang and lid_conf >= LID_USE_CONF:
            lang = lid_lang                 # 有把握：直接指定语种解码
        else:
            lang = None                     # None = 让模型自动检测语种

        # 这一句的原始判定强烈指向别的语种，说明粘住的语种是错的：换语种重解一次
        # （只在自动检测时发生，概率很低；多花一次解码，换回正确文字）
        raw_lang, raw_conf = self._lid_raw
        if (not _retry and not preview and lang and raw_lang and raw_lang != lang
                and raw_conf >= 0.75):
            self.log("这一句更像%s（%.0f%%），按它重新识别"
                     % (lang_display(raw_lang), raw_conf * 100))
            self.tracker.current = raw_lang
            self.tracker.conf = max(self.tracker.conf, raw_conf)
            return self.transcribe(audio, preview=preview, _retry=True)

        segs, info = self.model.transcribe(
            audio,
            language=lang,
            task="transcribe",
            beam_size=1,
            best_of=1,
            temperature=0.0,
            vad_filter=False,
            condition_on_previous_text=False,
            no_speech_threshold=0.9,
        )
        detected = getattr(info, "language", None) or lang or "en"
        prob = float(getattr(info, "language_probability", 0.0) or 0.0)
        if lang and lid_lang == lang:
            # 语种是我们指定的，Whisper 只会照抄这个值，概率用 LID 的
            detected, prob = lang, lid_conf
        texts, probs = [], []
        for s in segs:
            t = (s.text or "").strip()
            if t:
                texts.append(t)
                probs.append(getattr(s, "no_speech_prob", 0.0))
        if not texts:
            return ""
        # 整段都像“非语音”时，多半是噪声幻觉；阈值放宽，别误杀轻声说话
        if probs and min(probs) > 0.9:
            return ""
        text = " ".join(texts).strip()
        # 允许 "A"/"B"/"1" 这类单字报点，只丢弃纯标点
        if not any(ch.isalnum() for ch in text):
            return ""
        # 交叉校验：识别出来的文字和语种对不上，说明这一句的语种判断可疑，
        # 减掉它的票，下一句别再用它去强制解码。（预览是半截音频，不参与）
        if lid_lang and not preview and script_conflicts(detected, text):
            script, _share = dominant_script(text)
            self.log("识别出的文字以%s为主，和判出的%s对不上，这次不采信语种识别"
                     % (script or "未知书写系统", lang_display(detected)))
            self.tracker.demote(detected)
            prob = min(prob, 0.5)
        self.last_lang = detected
        self.last_lang_prob = prob
        return text

    def _transcribe_qwen(self, audio):
        """Qwen3-ASR 本地识别（transformers，显卡或 CPU）。"""
        try:
            import torch

            want = (self.cfg.get("src_lang") or "auto").strip()
            kwargs = {}
            if want and want != "auto":
                kwargs["language"] = want
            inputs = self.qwen_processor.apply_transcription_request(
                audio=np.asarray(audio, dtype=np.float32), **kwargs)
            dtype = self._qwen_dtype or torch.bfloat16
            inputs = inputs.to(self._qwen_device or "cpu", dtype)
            with torch.inference_mode():
                out = self.model.generate(**inputs, max_new_tokens=256)
            gen = out[:, inputs["input_ids"].shape[1]:]
            parsed = self.qwen_processor.decode(gen, return_format="parsed")[0]
            text = (parsed.get("transcription") or "").strip()
            lang = (parsed.get("language") or "").strip()
            code = QWEN_LANG_NAMES.get(lang)
            if not code and lang:
                low = lang.lower()
                if "cantonese" in low:
                    code = "yue"
                elif ("chinese" in low or "wu" in low or "minnan" in low
                      or any(k in low for k in (
                          "sichuan", "dongbei", "hebei", "henan", "hubei", "hunan",
                          "jiangxi", "shandong", "shaanxi", "shanxi", "anhui",
                          "fujian", "gansu", "guizhou", "ningxia", "tianjin",
                          "yunnan", "zhejiang"))):
                    code = "zh"
            if code:
                self.last_lang = code
                self.last_lang_prob = 0.99
            elif want and want != "auto":
                self.last_lang = want
                self.last_lang_prob = 0.99
            else:
                self.last_lang = self.last_lang or "en"
                self.last_lang_prob = 0.9
            if not any(ch.isalnum() for ch in text):
                return ""
            return text
        except Exception as e:
            self.log("Qwen3-ASR 识别出错：%s" % e)
            return ""

    def _transcribe_cloud(self, audio, preview=False):
        """云端 Qwen3-ASR-Flash（OpenAI 兼容接口，base64 WAV）。

        只做整句：Pipeline 的预览片段每 100ms 一次，云端请求又慢又花钱，
        所以 preview 直接返回空，最终断句时再发一次。
        """
        if preview:
            return ""
        conf = cloud_asr_conf(self.cfg)
        if not conf["key"]:
            self.log("云端识别：未填写 API Key，跳过。")
            return ""
        try:
            import base64
            import io
            import wave

            a = np.asarray(audio, dtype=np.float32).reshape(-1)
            if a.size == 0:
                return ""
            pcm = (np.clip(a, -1.0, 1.0) * 32767.0).astype(np.int16)
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(SAMPLE_RATE)
                wf.writeframes(pcm.tobytes())
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            payload = {
                "model": conf["model"],
                "messages": [{
                    "role": "user",
                    "content": [{
                        "type": "input_audio",
                        "input_audio": {"data": "data:audio/wav;base64," + b64},
                    }],
                }],
                "stream": False,
                "asr_options": {"enable_itn": True},
            }
            want = (self.cfg.get("src_lang") or "auto").strip().lower()
            lang = cloud_asr_lang(want) if want and want != "auto" else None
            if lang:
                payload["asr_options"]["language"] = lang
            elif want and want != "auto":
                if want not in self._cloud_lang_warned:
                    self._cloud_lang_warned.add(want)
                    self.log("云端识别不支持指定语种 %s，交给模型自动判断。"
                             % lang_display(want))
            req = urllib.request.Request(
                conf["base"].rstrip("/") + "/chat/completions",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer " + conf["key"]})
            t0 = time.time()
            with _urlopen(req, timeout=30, log=self.log) as r:
                obj = json.loads(r.read().decode("utf-8", "ignore"))
            choice = (obj.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):
                text = "".join(str(p.get("text") or "") for p in content
                               if isinstance(p, dict))
            else:
                text = str(content or "")
            text = " ".join(str(text).split()).strip()
            if not text or not any(ch.isalnum() for ch in text):
                return ""
            detected = None
            for ann in msg.get("annotations") or []:
                if isinstance(ann, dict) and ann.get("language"):
                    detected = str(ann["language"]).strip().lower()
                    break
            if detected:
                if detected.startswith("zh"):
                    detected = "zh"
                elif detected.startswith("en"):
                    detected = "en"
                elif detected.startswith("ja"):
                    detected = "ja"
                elif detected == "fil":
                    detected = "tl"
            code = detected or lang or (want if want != "auto" else None) \
                or text_lang(text)
            if code == "fil":
                code = "tl"
            self.last_lang = code
            self.last_lang_prob = 0.9
            self.log("云端识别（%.1fs）：%s" % (time.time() - t0, text))
            return text
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "ignore")
            except Exception:
                pass
            self.log("云端识别失败 HTTP %s：%s（接口 %s，模型 %s）"
                     % (e.code, body[:300], conf["base"], conf["model"]))
        except Exception as e:
            self.log("云端识别失败：%s（接口 %s，模型 %s）"
                     % (e, conf["base"], conf["model"]))
        return ""

    # -- 翻译
    def translate(self, text, src_lang=None, scope="voice"):
        eid = engine_id_for(self.cfg, scope)
        if eid == ENGINE_NONE:
            return ""
        src = src_lang or self.last_lang or "en"
        tgt = self.cfg.get("target_lang") or "zh"
        if src == tgt:
            return ""                       # 原文已是目标语言，无需翻译
        label = scope_label(scope)
        if eid == ENGINE_HYMT3:
            out = self._translate_hymt3(text, src, tgt)
            if out:
                return out
            self.log("%s：混元MT3 暂不可用，已用离线翻译兜底" % label)
        elif eid.startswith(GGUF_ENGINE_PREFIX):
            out = self._translate_gguf(text, src, tgt, eid[len(GGUF_ENGINE_PREFIX):])
            if out:
                return out
            self.log("%s：自定义 GGUF 暂不可用，已用离线翻译兜底" % label)
        elif eid == ENGINE_CLOUD:
            out = self._translate_cloud(text, src, tgt, scope)
            if out:
                return out
            self.log("%s：云端不可用，已用离线翻译兜底" % label)
        return self._translate_local(text, src, tgt)

    def _translate_local(self, text, src, tgt):
        """本地翻译：英→中走轻量 Argos，其余语种走 NLLB-200。"""
        if src == "en" and tgt == "zh":
            out = self._translate_argos(text)
            if out:
                return out
        return self._translate_nllb(text, src, tgt)

    def _translate_hymt3(self, text, src, tgt):
        """混元 Hy-MT3-1.8B 本地翻译（llama.cpp，全离线）。"""
        try:
            hy = self.hy
            if hy is None:
                # 预热线程和翻译线程可能同时到这儿，只允许起一个 llama-server
                with self._mt_init_lock:
                    if self.hy is None:
                        self.hy = HyMT3Client(self.log)
                    hy = self.hy
            return hy.translate(text, lang_name(tgt), lang_name(src))
        except Exception as e:
            self.log("混元MT3 翻译出错：%s" % e)
            return ""

    def _translate_gguf(self, text, src, tgt, mid):
        """用户自己添加的 GGUF 翻译模型（llama.cpp，全离线）。"""
        ent = find_custom_model(mid, "mt", self.cfg)
        if ent is None:
            self.log("找不到自定义翻译模型：%s（可能已在「模型管理」里删除）" % mid)
            return ""
        path = ent.get("path") or ""
        if not (os.path.isfile(path) and os.path.getsize(path) > 1024 * 1024):
            self.log("自定义翻译模型文件不存在：%s" % (path or "（未设置）"))
            return ""
        try:
            client = self.gguf if self.gguf_id == mid else None
            if client is None:
                with self._mt_init_lock:
                    if self.gguf_id != mid or self.gguf is None:
                        self._stop_gguf()
                        self.gguf = GgufClient(path, self.log,
                                               prompt=ent.get("prompt") or GgufClient.PROMPT_CHAT,
                                               name=ent.get("name") or mid)
                        self.gguf_id = mid
                    client = self.gguf
            return client.translate(text, lang_name(tgt), lang_name(src))
        except Exception as e:
            self.log("自定义 GGUF 翻译出错：%s" % e)
            return ""

    def _stop_gguf(self):
        if self.gguf is not None:
            try:
                self.gguf.stop()
            except Exception:
                pass
            self.gguf = None
            self.gguf_id = None

    def init_argos(self):
        """直接加载本地翻译模型，完全离线（不触发任何资源下载）。"""
        if self.argos is not None:
            return self.argos
        with self._mt_init_lock:
            if self.argos is not None:
                return self.argos
            import sentencepiece as spm
            import ctranslate2

            cands = argos_package_dirs()
            if not cands:
                raise RuntimeError("未找到离线翻译语言包（translate-en_zh）")
            pkg = sorted(cands)[-1]
            with open(os.path.join(pkg, "model", "config.json"), "r", encoding="utf-8") as f:
                mcfg = json.load(f)
            sp = spm.SentencePieceProcessor()
            sp.load(os.path.join(pkg, "sentencepiece.model"))
            plan = self.compute.ct2_plan(os.path.join(pkg, "model"), "mt", "Argos 离线翻译")
            translator = self._make_ct2_translator(os.path.join(pkg, "model"), plan,
                                                   "Argos 离线翻译")
            self.argos = (sp, translator, mcfg)
            self.log("离线翻译模型已加载（%s，%d 线程）"
                     % (plan["label"], plan["cpu_threads"]))
            return self.argos

    def _make_ct2_translator(self, model_dir, plan, label):
        """按规划创建 CTranslate2 翻译器：显卡失败自动退回 CPU，绝不把程序搞崩。"""
        import ctranslate2

        if plan["device"] != "cpu":
            self.compute.make_room_for_gpu()
        try:
            return ctranslate2.Translator(
                model_dir, device=plan["device"], compute_type=plan["compute_type"],
                device_index=plan["device_index"],
                intra_threads=plan["cpu_threads"], inter_threads=1)
        except Exception as e:
            if plan["device"] == "cpu":
                raise
            self.log("%s在显卡上初始化失败（%s），改用 CPU。" % (label, e))
            return ctranslate2.Translator(
                model_dir, device="cpu", compute_type="int8",
                intra_threads=plan["cpu_threads"], inter_threads=1)

    def _translate_argos(self, text):
        try:
            sp, translator, mcfg = self.init_argos()
            outs = []
            for sent in self._split_sentences(text):
                pieces = sp.encode(sent, out_type=str)
                src = [mcfg["bos_token"]] + pieces + [mcfg["eos_token"]]
                with self._argos_lock:
                    res = translator.translate_batch([src], beam_size=2, max_decoding_length=200)
                out = res[0].hypotheses[0]
                zh = sp.decode([p for p in out if p not in ("<s>", "</s>", "<unk>")])
                zh = zh.replace("▁", " ").strip()
                if zh:
                    outs.append(zh)
            zh = " ".join(outs).strip()
            # 简单规整：中文标点半角转全角，避免字幕里混排难看
            zh = zh.replace(",", "，").replace("!", "！").replace("?", "？").replace(";", "；")
            return zh.strip()
        except Exception as e:
            self.log("离线翻译出错：%s" % e)
            return ""

    @staticmethod
    def _split_sentences(text):
        import re

        parts = re.split(r"(?<=[.!?])\s+", text.strip())
        parts = [p.strip() for p in parts if p.strip()]
        return parts or [text.strip()]

    def warmup(self):
        """预热翻译模型，避免第一句字幕等待过久。"""
        eid = engine_id_of(self.cfg)
        if eid == ENGINE_HYMT3:
            try:
                self._translate_hymt3("Hello, watch out.", "en", "zh")
            except Exception as e:
                self.log("混元MT3 预热失败：%s" % e)
            return
        if eid.startswith(GGUF_ENGINE_PREFIX):
            try:
                self._translate_gguf("Hello, watch out.", "en", "zh",
                                     eid[len(GGUF_ENGINE_PREFIX):])
            except Exception as e:
                self.log("自定义 GGUF 预热失败：%s" % e)
            return
        if eid != ENGINE_LOCAL:
            return
        try:
            self._translate_argos("Hello, watch out.")
        except Exception:
            pass

    def shutdown(self):
        """释放本地翻译进程/内存/显存。"""
        self._unload_asr()
        if self.hy is not None:
            try:
                self.hy.stop()
            except Exception:
                pass
            self.hy = None
        self._stop_gguf()
        self.nllb = None
        self.argos = None
        self.lid = None
        # 把预占用的显存/内存还回去，别让游戏吃亏
        try:
            self.compute.end_session()
        except Exception:
            pass
        self._free_gpu_cache()
        try:
            import gc

            gc.collect()
        except Exception:
            pass

    # -- NLLB-200：覆盖 200 种语言的本地翻译
    def init_nllb(self):
        if self.nllb is not None:
            return self.nllb
        with self._mt_init_lock:
            if self.nllb is not None:
                return self.nllb
            import sentencepiece as spm

            d = ensure_nllb(self.log)
            # 语言码位于词表 256000 之后，必须用 shared_vocabulary.txt 校验，
            # 直接用 sentencepiece 模型查语言码会得到 id=0（错误）。
            vocab = [l.rstrip("\n") for l in
                     open(os.path.join(d, "shared_vocabulary.txt"), encoding="utf-8")]
            valid = set(vocab)
            sp = spm.SentencePieceProcessor()
            sp.load(os.path.join(d, "sentencepiece.bpe.model"))
            plan = self.compute.ct2_plan(d, "mt", "NLLB-200")
            tr = self._make_ct2_translator(d, plan, "NLLB-200")
            self.nllb = (sp, tr, valid)
            self.log("多语种翻译模型已加载（NLLB-200，支持 200 种语言 · %s · %d 线程）"
                     % (plan["label"], plan["cpu_threads"]))
            return self.nllb

    def _translate_nllb(self, text, src, tgt):
        s_code, t_code = nllb_code(src), nllb_code(tgt)
        if not s_code or not t_code:
            self.log("暂不支持 %s → %s 的本地翻译" % (lang_display(src), lang_display(tgt)))
            return ""
        try:
            sp, tr, valid = self.init_nllb()
            if s_code not in valid or t_code not in valid:
                self.log("模型词表缺少语言码：%s / %s" % (s_code, t_code))
                return ""
            outs = []
            for sent in self._split_sentences(text):
                pieces = sp.encode(sent, out_type=str)
                source = [s_code] + pieces + ["</s>"]
                with self._nllb_lock:
                    res = tr.translate_batch([source], target_prefix=[[t_code]],
                                             beam_size=2, max_decoding_length=200,
                                             replace_unknowns=True)
                out = res[0].hypotheses[0]
                out = [p for p in out
                       if p not in ("<s>", "</s>", "<unk>", "<pad>", s_code, t_code)]
                zh = sp.decode(out).replace("▁", " ").strip()
                if zh:
                    outs.append(zh)
            zh = " ".join(outs).strip()
            if tgt == "zh":
                zh = zh.replace(",", "，").replace("!", "！").replace("?", "？").replace(";", "；")
            return zh.strip()
        except Exception as e:
            self.log("多语种翻译出错：%s" % e)
            return ""

    @staticmethod
    def _cloud_post(url, key, payload):
        """发一次 OpenAI 兼容的 /chat/completions，返回译文。"""
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
        })
        with _urlopen(req, timeout=12, log=print) as r:
            obj = json.loads(r.read().decode("utf-8"))
        return obj["choices"][0]["message"]["content"].strip()

    @staticmethod
    def _cloud_hint(code, body, model):
        """把服务商的错误码翻成一句人话，方便对着日志改配置。"""
        if code == 401:
            return "密钥无效，检查是否填了别的服务商的 Key"
        if code == 403:
            if "FreeTierOnly" in body or "Free quota" in body:
                return "免费额度已用完：需在百炼控制台充值，或关掉「仅用免费额度」"
            return "没有这个模型的调用权限（未开通或欠费）"
        if code == 404:
            if "model_not_supported" in body:
                return ("模型 %s 不支持 OpenAI 兼容接口（语音/TTS 类模型都这样），"
                        "文本翻译请用 qwen-plus、qwen-mt-plus 这类模型" % model)
            return "模型 %s 不存在或没开通" % model
        if code == 429:
            return "请求太密集被限流，稍等一下再试"
        return ""

    def _translate_cloud(self, text, src="en", tgt="zh", scope="voice"):
        conf = cloud_conf(self.cfg, scope)
        key = (conf["key"] or "").strip()
        label = scope_label(scope)
        if key.lower().startswith("bearer "):   # 有人会把整个 Authorization 值粘进来
            key = key[7:].strip()
        if not key:
            self.log("%s：未填写云端密钥，改用本地翻译" % label)
            return ""
        base = (conf["base"] or "").strip().rstrip("/")
        if base.lower().startswith(("ws://", "wss://")):
            self.log("%s：云端接口地址是 WebSocket 实时语音端点，做不了文本翻译；"
                     "请填 OpenAI 兼容地址，例如 "
                     "https://dashscope.aliyuncs.com/compatible-mode/v1" % label)
            return ""
        if base and not base.lower().startswith(("http://", "https://")):
            base = "https://" + base
        url = base + "/chat/completions"
        model = conf["model"] or "qwen-plus"
        if scope == "ocr":
            inst = ("你是游戏屏幕文字翻译。把%s文字译成简短自然的%s，"
                    "只输出译文，不要解释。")
        else:
            inst = ("你是游戏语音实时字幕翻译。把%s口语译成简短自然的%s，"
                    "游戏黑话按玩家说法译（one shot=残血、mid=中路、push=推进），"
                    "只输出译文，不要解释。")
        inst = inst % (lang_name(src), lang_name(tgt))

        def make(merge):
            """merge=True 时不发 system 角色（qwen-mt 系列只认 user/assistant）。"""
            msgs = ([{"role": "user", "content": inst + "\n\n" + text}] if merge else
                    [{"role": "system", "content": inst},
                     {"role": "user", "content": text}])
            return {"model": model, "messages": msgs,
                    "temperature": 0.2, "max_tokens": 200}

        merge = bool(self._cloud_merge_roles.get(scope))
        try:
            return self._cloud_post(url, key, make(merge))
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "ignore")
            except Exception:
                pass
            if not merge and e.code == 400 and "Role must be in" in body:
                try:
                    out = self._cloud_post(url, key, make(True))
                except Exception as e2:
                    self.log("%s云端翻译失败：%s（地址 %s，模型 %s）"
                             % (label, e2, url, model))
                    return ""
                self._cloud_merge_roles[scope] = True
                return out
            self.log("%s云端翻译失败 HTTP %s %s（地址 %s，模型 %s）%s"
                     % (label, e.code, body[:200], url, model,
                        self._cloud_hint(e.code, body, model)))
        except Exception as e:
            self.log("%s云端翻译失败：%s（地址 %s，模型 %s）"
                     % (label, e, url, model))
        return ""


# ---------------------------------------------------------------- 采集 + 识别流水线

class Pipeline(threading.Thread):
    """采集 → 识别（可走显卡）→ 翻译（可走 CPU）→ 字幕。

    识别和翻译拆成两个线程：识别这边一解出文字就把活儿丢给翻译线程，自己接着
    处理下一句。所以「仅显卡」时识别在显卡上跑、「CPU+显卡 同时」时识别用显卡、
    翻译用 CPU，两边真正同时在干活，不互相等。
    """

    def __init__(self, cfg, engine, emit, log):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.engine = engine
        self.emit = emit            # 回调：(英文, 中文, 是否预览)
        self.log = log
        self.running = True
        self.final_q = queue.Queue()
        self.partial_q = queue.Queue(maxsize=1)
        self.capture = Capture(self.cfg, self.final_q, self.partial_q, self.log)
        # 翻译队列：终稿按识别顺序进、按顺序出（单线程消费，字幕不会错序）
        self.mt_q = queue.Queue(maxsize=32)
        self._mt_thread = None
        self._mt_stop = threading.Event()
        self.mt_parallel = bool(compute_cfg(cfg).get("mt_parallel", True))

    def run(self):
        self.capture.start()
        self._mt_thread = threading.Thread(target=self._mt_loop, daemon=True,
                                           name="mt-worker")
        self._mt_thread.start()
        while self.running:
            # 终稿优先：先把已经识别完的句子送进翻译队列，避免预览把终稿拖慢
            audio = None
            try:
                audio = self.final_q.get_nowait()
            except queue.Empty:
                pass
            if audio is None:
                try:
                    audio = self.partial_q.get_nowait()
                except queue.Empty:
                    audio = None
                if audio is not None:
                    self._process_audio(audio, preview=True)
                    continue
                try:
                    audio = self.final_q.get(timeout=0.15)
                except queue.Empty:
                    continue
            self._process_audio(audio, preview=False)

    def _process_audio(self, audio, preview):
        if not self.running:
            return
        t0 = time.time()
        try:
            with self.engine.lock:
                text = self.engine.transcribe(audio, preview=preview)
                lang = self.engine.last_lang
                prob = self.engine.last_lang_prob
            if not text:
                return
            if preview:
                self.emit(text, "", True, lang, prob)
                return
            if not self.mt_parallel:
                # 关掉并行时退回老做法：识别完当场翻译，字幕逐个出（最省资源）
                out = self.engine.translate(text, lang)
                self.emit(text, out, False, lang, prob)
                return
            # 识别（可能在显卡上）和翻译（可能在 CPU 上）分开跑，才能真并行
            self.mt_q.put_nowait((text, lang, prob, time.time() - t0))
        except queue.Full:
            self.log("翻译跟不上识别速度，这一句先显示原文")
            try:
                self.emit(text, "", False, lang, prob)
            except Exception:
                pass
        except Exception as e:
            self.log("识别出错：%s" % e)

    def _mt_loop(self):
        """翻译线程：单线程按顺序处理，保证字幕顺序和说话顺序一致。"""
        while not self._mt_stop.is_set() or not self.mt_q.empty():
            try:
                text, lang, prob, asr_dt = self.mt_q.get(timeout=0.2)
            except queue.Empty:
                continue
            out = ""
            t0 = time.time()
            try:
                out = self.engine.translate(text, lang)
            except Exception as e:
                self.log("翻译出错：%s" % e)
            if self._mt_stop.is_set():
                continue        # 已经停止监听，别再往字幕窗补一条
            try:
                self.emit(text, out, False, lang, prob)
            except Exception as e:
                self.log("显示字幕出错：%s" % e)
            if out:
                dt = time.time() - t0
                if dt > 1.2:
                    self.log("这句翻译用了 %.1fs（识别 %.1fs）" % (dt, asr_dt))

    def stop(self):
        self.running = False
        self.capture.running = False
        self._mt_stop.set()
        t = self._mt_thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)


class Capture(threading.Thread):
    def __init__(self, cfg, final_q, partial_q, log):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.final_q = final_q
        self.partial_q = partial_q
        self.log = log
        self.running = True
        self.buf = []
        self.preroll = []
        self.in_speech = False
        self.speech_ms = 0
        self.silence_ms = 0
        self.last_partial = 0.0
        self.noise = 0.002
        self.last_rms = 0.0
        self.carry = np.zeros(0, dtype=np.float32)   # 太短没发的音频，等下一句拼上
        self.carry_time = 0.0

    def run(self):
        import soundcard as sc

        device = self.cfg.get("device_id")
        try:
            mic = None
            is_mic = str(device).startswith("{0.0.1.")
            # 容错：历史配置里可能把设备名当成了 ID（或设备已变动）
            if device and not str(device).startswith("{"):
                for m in sc.all_microphones(include_loopback=True):
                    if m.name == device or device.endswith(m.name):
                        device = m.id
                        self.cfg["device_id"] = m.id
                        is_mic = not getattr(m, "isloopback", False)
                        break
            if device:
                try:
                    mic = sc.get_microphone(id=device, include_loopback=not is_mic)
                except Exception:
                    mic = None
            if mic is None:
                if is_mic:
                    mic = pick_working_microphone(self.log)
                    if mic is None:
                        mic = sc.default_microphone()
                        self.log("未找到有信号的麦克风，回退到默认：%s" % mic.name)
                else:
                    spk = sc.default_speaker()
                    mic = sc.get_microphone(id=str(spk.id), include_loopback=True)
                    self.log("指定设备不可用，已回退到默认输出：%s" % spk.name)
            self.log("开始采集：%s" % getattr(mic, "name", device))
            with mic.recorder(samplerate=SAMPLE_RATE, channels=1, blocksize=BLOCK) as rec:
                while self.running:
                    data = rec.record(numframes=BLOCK)
                    if data is None or len(data) == 0:
                        continue
                    x = np.asarray(data, dtype=np.float32)
                    if x.ndim > 1:
                        x = x[:, 0]
                    self._feed(x)
        except Exception as e:
            self.log("音频采集中断：%s" % e)
            self.log(traceback.format_exc(limit=2))

    def _feed(self, x):
        rms = float(np.sqrt(np.mean(x * x)) + 1e-9)
        self.last_rms = rms
        sens = float(self.cfg.get("sensitivity", 2.5))
        # 阈值 = 底噪 * 灵敏度，并设上下限，避免底噪被语音带飞后永远触发不了
        thr = min(max(self.noise * sens, 0.0035), 0.045)
        speech = rms > thr

        if not self.in_speech:
            # 只在「明显低于当前阈值」时更新底噪，防止把人声当成噪声学进去
            if rms < thr * 0.6:
                self.noise = 0.97 * self.noise + 0.03 * rms
            # 太短的残留音频最多等 2 秒，过期丢掉，避免拼到很久以后的句子上
            if self.carry.size and time.time() - self.carry_time > 2.0:
                self.carry = np.zeros(0, dtype=np.float32)
            self.preroll.append(x)
            if len(self.preroll) > PREROLL_BLOCKS:
                self.preroll.pop(0)
            if speech:
                self.in_speech = True
                self.buf = list(self.preroll)
                if self.carry.size:
                    self.buf.insert(0, self.carry)
                    self.carry = np.zeros(0, dtype=np.float32)
                self.speech_ms = len(self.buf) * 100
                self.silence_ms = 0
                self.preroll = []
            return

        self.buf.append(x)
        self.speech_ms += 100
        self.silence_ms = 0 if speech else self.silence_ms + 100

        if self.silence_ms >= SILENCE_MS_END:
            self._finalize()
            return
        if self.speech_ms >= MAX_SPEECH_MS:
            self._finalize(keep_tail=True)
            return

        # 边说边预览
        now = time.time()
        if (self.cfg.get("preview", True) and self.speech_ms >= 1200
                and now - self.last_partial >= 0.7 and self.silence_ms == 0):
            self.last_partial = now
            audio = self._join(self.buf)[-SAMPLE_RATE * 5:]
            self._put_partial(audio)

    def _put_partial(self, audio):
        try:
            while True:
                self.partial_q.get_nowait()
        except queue.Empty:
            pass
        try:
            self.partial_q.put_nowait(audio)
        except queue.Full:
            pass

    @staticmethod
    def _join(blocks):
        if not blocks:
            return np.zeros(0, dtype=np.float32)
        a = np.concatenate(blocks).astype(np.float32)
        peak = float(np.max(np.abs(a))) if a.size else 0.0
        if peak > 0.01:
            a = a * min(0.9 / peak, 8.0)   # 音量归一，利于识别
        return np.clip(a, -1.0, 1.0)

    def _finalize(self, keep_tail=False):
        audio = self._join(self.buf)
        tail = self.buf[-2:] if keep_tail else []
        self.buf = list(tail)
        self.speech_ms = len(self.buf) * 100
        self.silence_ms = 0
        self.in_speech = bool(tail)
        if audio.size >= SAMPLE_RATE * MIN_SPEECH_MS // 1000:
            self.final_q.put(audio)
        elif audio.size:
            # 太短先留着，下一句说话时拼到开头，别直接丢掉
            self.carry = audio[-SAMPLE_RATE * 3 // 2:]
            self.carry_time = time.time()


# ---------------------------------------------------------------- 模型管理窗口

def open_model_manager(parent, cfg, log, on_change=None, before_uninstall=None,
                       is_running=None):
    """模型管理窗口：查看占用、安装/卸载模型、添加自定义识别/翻译模型。

    cfg 传的是主窗口那份配置字典，改完直接 save_config，界面和引擎共享同一份，
    不会出现「窗口里装好了、主界面还看不到」的情况。
    """
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog

    i18n_patch_dialogs(messagebox, filedialog)   # 模型管理窗口里的弹窗/选择框也翻译

    win = tk.Toplevel(parent)
    win.title("模型管理")
    win.geometry("900x680")
    win.minsize(760, 480)
    win.transient(parent)

    busy = {}          # 模型 id -> True，表示正在下载

    def state_busy():
        try:
            return bool(is_running and is_running())
        except Exception:
            return False

    def open_path(path):
        try:
            if not os.path.isdir(path):
                os.makedirs(path, exist_ok=True)
            os.startfile(path)
        except Exception as e:
            log("打开目录失败：%s" % e)

    head = tk.Frame(win)
    head.pack(fill="x", padx=14, pady=(10, 0))
    tk.Label(head, text="模型管理", font=("Microsoft YaHei UI", 12, "bold")).pack(side="left")
    total_var = tk.StringVar(value="")
    tk.Label(head, textvariable=total_var, fg="#555").pack(side="right")

    def do_cancel_download():
        if download_active():
            cancel_downloads()
            log("已请求取消下载，正在停止…")
        else:
            log("当前没有正在下载的模型。")

    cancel_btn = ttk.Button(head, text="取消下载", width=10,
                            command=do_cancel_download, state="disabled")
    cancel_btn.pack(side="right", padx=(0, 12))

    def _poll_cancel_btn():
        # 有下载在跑才让点，避免误以为能取消别的操作
        try:
            cancel_btn.configure(state="normal" if download_active() else "disabled")
            win.after(800, _poll_cancel_btn)
        except Exception:
            pass

    win.after(800, _poll_cancel_btn)
    tk.Label(win, anchor="w", fg="#666", justify="left", wraplength=860,
             text="识别模型、翻译模型都在这里装和卸；下载进度看主窗口日志。"
                  "「已卸载」的模型不会被后台偷偷下载回来。").pack(fill="x", padx=14)

    nb = ttk.Notebook(win)
    nb.pack(fill="both", expand=True, padx=12, pady=8)

    tabs = {}
    for key, title in (("asr", "语音识别模型"), ("mt", "翻译方式 / 翻译模型")):
        tab = tk.Frame(nb)
        nb.add(tab, text=title)
        canvas = tk.Canvas(tab, highlightthickness=0, bg="#ffffff")
        vsb = ttk.Scrollbar(tab, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg="#ffffff")
        inner.bind("<Configure>", lambda e, c=canvas: c.configure(scrollregion=c.bbox("all")))
        wid = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>",
                    lambda e, c=canvas, w=wid: c.itemconfigure(w, width=e.width))
        canvas.configure(yscrollcommand=vsb.set)
        canvas.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        def on_wheel(ev, c=canvas):
            c.yview_scroll(-1 if ev.delta > 0 else 1, "units")

        canvas.bind("<MouseWheel>", on_wheel)
        inner.bind("<MouseWheel>", on_wheel)
        tabs[key] = (inner, canvas, on_wheel)

    def entry_size(entry):
        return sum(_path_size(p) for p in (entry.get("paths") or [])
                   if p and os.path.exists(p))

    def bind_wheel(widget, canvas):
        """整行都能用滚轮（只绑外框的话，鼠标压在文字上就滚不动）。"""
        def on_wheel(ev, c=canvas):
            c.yview_scroll(-1 if ev.delta > 0 else 1, "units")

        try:
            widget.bind("<MouseWheel>", on_wheel)
        except Exception:
            return
        for child in widget.winfo_children():
            bind_wheel(child, canvas)

    def entry_status(entry):
        """返回 (状态文字, 颜色)。"""
        if entry["id"] in busy:
            return "正在下载…", "#b45309"
        if entry["id"] == "none":
            return "无需模型", "#666666"
        if entry["id"] == "cloud":
            ok = entry["ready"]()
            return ("已填密钥 · 0 MB" if ok else "未填密钥 · 0 MB",
                    "#1a7f37" if ok else "#b45309")
        used = entry_size(entry)
        if entry["ready"]():
            return "已安装 · %s" % format_size(used), "#1a7f37"
        if entry.get("custom") and entry.get("install") is None:
            return "文件缺失", "#c5221f"
        if not entry.get("custom") and entry["id"] in removed_model_ids():
            return "已卸载", "#c5221f"
        if used > 512 * 1024:
            return "不完整 · %s" % format_size(used), "#b45309"
        approx = entry.get("approx") or 0
        # 「未安装」和「 · 约 145 MB」是两段拼起来的，得分别翻再拼，整句匹配不到
        tail = (tr_text(" · 约 %s") % format_size(approx)) if approx else ""
        return tr_text("未安装") + tail, "#666666"

    def after_change():
        rebuild()
        if on_change is not None:
            try:
                on_change()
            except Exception:
                pass

    def after_uninstall_selection(entry):
        """卸载的正好是当前在用的模型：自动换一个能用的，别让下次启动直接报错。"""
        changed = False
        if entry["kind"] == "asr" and cfg.get("model_size") == entry["id"]:
            cfg["model_size"] = "base"
            for key in ASR_ORDER:
                if asr_ready(key):
                    cfg["model_size"] = key
                    break
            else:
                for ent in custom_models(cfg, "asr"):
                    if asr_ready(ent["id"]):
                        cfg["model_size"] = ent["id"]
                        break
            changed = True
            log("当前识别模型已换成「%s」。" % asr_label(cfg["model_size"]))
        if entry["kind"] == "mt":
            eid_now = entry.get("engine") or ""
            # 只有「整个翻译方式就是这一个模型」时才强制切走；
            # NLLB/Argos 属于离线翻译内部零件，卸掉一个不换翻译方式
            if eid_now and eid_now != ENGINE_LOCAL and engine_id_of(cfg) == eid_now:
                cfg["engine_id"] = ENGINE_NONE
                cfg["engine"] = ENGINE_LABELS[ENGINE_NONE]
                changed = True
                log("当前翻译方式已换成「只显示原文」，重新安装后可再切回来。")
            elif (eid_now == ENGINE_LOCAL and entry["id"] == "nllb200"
                  and not nllb_ready()):
                log("NLLB 已卸载：英语→中文仍可用（Argos），其它语种的本地翻译会停掉。")
        if changed:
            save_config(cfg)

    def build_row(inner, canvas, entry):
        ready = bool(entry["ready"]())
        bg = "#fbfbfd" if entry["kind"] != "aux" else "#f4f6fb"
        row = tk.Frame(inner, bg=bg)
        row.pack(fill="x", padx=6, pady=2)

        left = tk.Frame(row, bg=bg)
        left.pack(side="left", fill="x", expand=True, padx=(8, 4), pady=4)
        tk.Label(left, text=entry["label"], bg=bg, anchor="w",
                 justify="left", wraplength=380,
                 font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
        tk.Label(left, text=entry["note"], bg=bg, fg="#777", anchor="w",
                 justify="left", wraplength=380,
                 font=("Microsoft YaHei UI", 8)).pack(anchor="w")

        status, color = entry_status(entry)
        tk.Label(row, text=status, fg=color, bg=bg, width=18, anchor="w",
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(2, 4))

        # ---- 右侧按钮（先 pack 的在最右边）
        def add_btn(text, cmd, width=8, state="normal"):
            b = ttk.Button(row, text=text, width=width, command=cmd, state=state)
            b.pack(side="right", padx=2, pady=3)
            return b

        paths = [p for p in (entry.get("paths") or []) if p and os.path.exists(p)]
        add_btn("打开目录", lambda: open_path(
            paths[0] if paths and os.path.isdir(paths[0]) else
            (os.path.dirname(paths[0]) if paths else MODELS_DIR)), width=9)

        if entry.get("removable") and (ready or entry_size(entry) > 0):
            def do_uninstall():
                used = entry_size(entry)
                if entry.get("custom") and entry.get("external"):
                    msg = ("「%s」不在程序目录里，卸载只会取消登记，不会删除磁盘文件。\n\n继续？"
                           % entry["label"])
                else:
                    msg = ("确定卸载「%s」吗？\n\n将删除约 %s 的本地文件；"
                           "以后可以在本窗口重新安装。"
                           % (entry["label"], format_size(used)))
                if not messagebox.askyesno("卸载模型", msg, parent=win):
                    return
                if before_uninstall is not None:
                    try:
                        before_uninstall()
                    except Exception as e:
                        log("停止监听时出错（继续卸载）：%s" % e)
                log("正在卸载「%s」…" % entry["label"])
                try:
                    freed = uninstall_model(entry, log, cfg)
                except Exception as e:
                    log("卸载失败：%s" % e)
                    messagebox.showerror(
                        "卸载失败",
                        "有文件正在被占用。请先停止监听/关掉程序再删，或稍后再试。\n\n%s" % e,
                        parent=win)
                    return
                log("「%s」已卸载，释放 %s。" % (entry["label"], format_size(freed)))
                after_uninstall_selection(entry)
                after_change()
            add_btn("卸载", do_uninstall, width=6)

        if entry.get("install") is not None and not ready:
            def do_install():
                if entry["id"] in busy:
                    return
                busy[entry["id"]] = True
                rebuild()
                log("开始下载「%s」…" % entry["label"])

                def work():
                    try:
                        install_model(entry, log)
                        log("「%s」安装完成。" % entry["label"])
                    except DownloadCancelled:
                        log("已取消「%s」的下载，半截文件已清除。" % entry["label"])
                    except Exception as e:
                        log("「%s」安装失败：%s" % (entry["label"], e))
                    finally:
                        busy.pop(entry["id"], None)
                        try:
                            win.after(0, after_change)
                        except Exception:
                            pass
                threading.Thread(target=work, daemon=True).start()
            if entry["id"] in busy:
                add_btn("取消", lambda: (cancel_downloads(),
                                         log("已请求取消「%s」的下载…" % entry["label"])),
                        width=6)
            else:
                add_btn("下载安装", do_install, width=9)

        if entry.get("custom") and not ready and entry.get("install") is None:
            def do_relocate():
                if entry["kind"] == "asr":
                    d = filedialog.askdirectory(parent=win, title="选择 faster-whisper 模型目录")
                    if not d:
                        return
                    if not whisper_dir_ready(d):
                        messagebox.showerror(
                            "目录不对",
                            "这个目录里没有完整的模型文件"
                            "（需要 config.json、model.bin、tokenizer.json、"
                            "vocabulary.txt）。", parent=win)
                        return
                    path = os.path.abspath(d)
                else:
                    f = filedialog.askopenfilename(
                        parent=win, title="选择 GGUF 模型文件",
                        filetypes=[("GGUF 模型", "*.gguf"), ("所有文件", "*.*")])
                    if not f:
                        return
                    path = os.path.abspath(f)
                ent = find_custom_model(entry.get("custom_id") or entry["id"],
                                        entry["kind"], cfg)
                if ent is None:
                    return
                ent["path"] = path
                save_config(cfg)
                log("「%s」的路径已改为 %s" % (entry["label"], path))
                after_change()
            add_btn("重新定位", do_relocate, width=9)

        if entry["kind"] == "asr" or entry.get("engine"):
            eid = entry.get("engine") or entry["id"]
            current = (cfg.get("model_size") if entry["kind"] == "asr"
                       else engine_id_of(cfg)) == eid

            def do_select():
                if entry["kind"] == "asr":
                    cfg["model_size"] = entry["id"]
                    if not ready:
                        note = ("（还没下载，开始监听时会后台下载）"
                                if entry.get("install") is not None
                                else "（模型文件缺失，请先「重新定位」）")
                    elif state_busy():
                        note = "（正在监听，先停止再开始才生效）"
                    else:
                        note = "（下次开始监听生效）"
                    log("识别模型已设为「%s」%s" % (entry["label"], note))
                else:
                    cfg["engine_id"] = eid
                    cfg["engine"] = engine_label_of(cfg)
                    log("翻译方式已设为「%s」，立即生效。"
                        % (ENGINE_LABELS.get(eid) or entry["label"]))
                save_config(cfg)
                after_change()
            add_btn("当前使用" if current else "设为当前", do_select, width=9,
                    state="disabled" if current else "normal")

        bind_wheel(row, canvas)

    def rebuild():
        for key in ("asr", "mt"):
            inner = tabs[key][0]
            for child in inner.winfo_children():
                child.destroy()

        inner, canvas, _wheel = tabs["asr"]
        head_lbl = tk.Label(inner, text="语音识别模型（越往后越准，也越慢；点「设为当前」后开始监听生效）",
                            bg="#ffffff", fg="#333", anchor="w",
                            font=("Microsoft YaHei UI", 9, "bold"))
        head_lbl.pack(fill="x", padx=10, pady=(8, 2))
        bind_wheel(head_lbl, canvas)
        for ent in model_entries(cfg, "asr"):
            build_row(inner, canvas, ent)
        aux_lbl = tk.Label(inner, text="辅助模型", bg="#ffffff", fg="#333", anchor="w",
                           font=("Microsoft YaHei UI", 9, "bold"))
        aux_lbl.pack(fill="x", padx=10, pady=(10, 2))
        bind_wheel(aux_lbl, canvas)
        for ent in model_entries(cfg, "aux"):
            build_row(inner, canvas, ent)
        tk.Frame(inner, height=6, bg="#ffffff").pack()

        inner, canvas, _wheel = tabs["mt"]
        mt_lbl = tk.Label(inner, text="翻译方式（本地的要点「下载安装」，云端只要密钥）",
                          bg="#ffffff", fg="#333", anchor="w",
                          font=("Microsoft YaHei UI", 9, "bold"))
        mt_lbl.pack(fill="x", padx=10, pady=(8, 2))
        bind_wheel(mt_lbl, canvas)
        for ent in model_entries(cfg, "mt"):
            build_row(inner, canvas, ent)
        tk.Frame(inner, height=6, bg="#ffffff").pack()

        total_var.set(tr_text("模型总占用：%s")
                      % format_size(model_disk_usage(model_entries(cfg))))

    # ---- 添加自定义模型
    def open_add_dialog():
        dlg = tk.Toplevel(win)
        dlg.title("添加自定义模型")
        dlg.geometry("780x500")
        dlg.minsize(700, 460)
        dlg.transient(win)

        nbd = ttk.Notebook(dlg)
        nbd.pack(fill="both", expand=True, padx=12, pady=10)

        # ========== 识别模型 ==========
        t1 = tk.Frame(nbd)
        nbd.add(t1, text="语音识别模型")
        tk.Label(t1, justify="left", wraplength=700, fg="#555",
                 text="支持 faster-whisper / CTranslate2 模型：可以用现成的模型目录，"
                      "也可以填 HuggingFace 仓库名自动下载。\n"
                      "模型目录里需要有 config.json、model.bin、tokenizer.json "
                      "和词表（vocabulary.txt 或 vocabulary.json）。"
                 ).pack(anchor="w", padx=10, pady=(10, 6))

        src_var = tk.StringVar(value="folder")
        path1 = tk.StringVar()
        name1 = tk.StringVar()
        en1 = tk.BooleanVar(value=False)

        rf = tk.Frame(t1)
        rf.pack(anchor="w", padx=10)
        tk.Radiobutton(rf, text="本地已有目录", variable=src_var, value="folder").pack(side="left")
        tk.Radiobutton(rf, text="从 HuggingFace 下载", variable=src_var,
                       value="repo").pack(side="left", padx=14)

        row1 = tk.Frame(t1)
        row1.pack(fill="x", padx=10, pady=(8, 2))
        tk.Label(row1, text="目录 / 仓库", width=12, anchor="w").pack(side="left")
        tk.Entry(row1, textvariable=path1, width=52).pack(side="left")

        def browse1():
            d = filedialog.askdirectory(parent=dlg, title="选择 faster-whisper 模型目录")
            if d:
                path1.set(d)
                if not name1.get().strip():
                    name1.set(os.path.basename(d.rstrip("\\/")) or "自定义模型")
        browse1_btn = ttk.Button(row1, text="浏览…", width=8, command=browse1)
        browse1_btn.pack(side="left", padx=6)

        def on_source_mode(*_a):
            # 填仓库名时「浏览…」没意义，直接置灰
            browse1_btn.configure(
                state="normal" if src_var.get() == "folder" else "disabled")
            path1.set("")
        src_var.trace_add("write", on_source_mode)

        row2 = tk.Frame(t1)
        row2.pack(fill="x", padx=10, pady=2)
        tk.Label(row2, text="显示名称", width=12, anchor="w").pack(side="left")
        tk.Entry(row2, textvariable=name1, width=30).pack(side="left")
        tk.Checkbutton(t1, text="这是纯英语模型（只有 .en 模型才勾）",
                       variable=en1).pack(anchor="w", padx=10, pady=(6, 0))
        tk.Label(t1, justify="left", wraplength=700, fg="#777",
                 text="仓库名示例：Systran/faster-whisper-medium.en（走 hf-mirror 下载，"
                      "medium 约 1.5GB）。").pack(anchor="w", padx=10, pady=(6, 0))

        # ========== 翻译模型 ==========
        t2 = tk.Frame(nbd)
        nbd.add(t2, text="翻译模型（GGUF）")
        tk.Label(t2, justify="left", wraplength=700, fg="#555",
                 text="支持 GGUF 格式的翻译模型（llama.cpp 推理，CPU 可用）。"
                      "可以选本地文件，也可以填下载网址。\n"
                      "建议用 1B~7B 的量化版本；混元MT3 已在列表里，不用重复添加。"
                 ).pack(anchor="w", padx=10, pady=(10, 6))

        path2 = tk.StringVar()
        name2 = tk.StringVar()
        row3 = tk.Frame(t2)
        row3.pack(fill="x", padx=10, pady=(4, 2))
        tk.Label(row3, text="GGUF 文件/网址", width=12, anchor="w").pack(side="left")
        tk.Entry(row3, textvariable=path2, width=52).pack(side="left")

        def browse2():
            f = filedialog.askopenfilename(
                parent=dlg, title="选择 GGUF 模型文件",
                filetypes=[("GGUF 模型", "*.gguf"), ("所有文件", "*.*")])
            if f:
                path2.set(f)
                if not name2.get().strip():
                    name2.set(os.path.splitext(os.path.basename(f))[0])
        ttk.Button(row3, text="浏览…", width=8, command=browse2).pack(side="left", padx=6)

        row4 = tk.Frame(t2)
        row4.pack(fill="x", padx=10, pady=2)
        tk.Label(row4, text="显示名称", width=12, anchor="w").pack(side="left")
        tk.Entry(row4, textvariable=name2, width=30).pack(side="left")

        row5 = tk.Frame(t2)
        row5.pack(fill="x", padx=10, pady=(8, 2))
        tk.Label(row5, text="提示词模板", width=12, anchor="w").pack(side="left")
        tpl_names = [tr_text(n) for n, _tpl in GgufClient.PROMPT_CHOICES]
        tpl_var = tk.StringVar(value=tpl_names[0])
        tpl_combo = ttk.Combobox(row5, textvariable=tpl_var, width=34, state="readonly",
                                 values=tpl_names + [tr_text("自定义…")])
        tpl_combo.pack(side="left")

        tpl_text = tk.Text(t2, height=4, width=84, wrap="word")
        tpl_text.pack(fill="x", padx=10, pady=4)
        tpl_text.insert("1.0", GgufClient.PROMPT_CHAT)

        def on_tpl(_evt=None):
            for (name, tpl), shown in zip(GgufClient.PROMPT_CHOICES, tpl_names):
                if shown == tpl_var.get():
                    tpl_text.delete("1.0", "end")
                    tpl_text.insert("1.0", tpl)
                    return
        tpl_combo.bind("<<ComboboxSelected>>", on_tpl)
        tk.Label(t2, justify="left", wraplength=700, fg="#777",
                 text="模板里 {text} 是原文，{src_name} 是原文语言，{tgt_name} 是目标语言。"
                      "换成别的翻译模型时，输出格式不对就调这里。").pack(
            anchor="w", padx=10)

        foot = tk.Frame(dlg)
        foot.pack(fill="x", padx=12, pady=(0, 10))

        def show_err(msg):
            messagebox.showerror("添加失败", msg, parent=dlg)

        def add_asr():
            mode = src_var.get()
            raw = path1.get().strip().strip('"')
            if not raw:
                show_err("请先选择模型目录，或填写 HuggingFace 仓库名。")
                return
            if mode == "folder":
                if not os.path.isdir(raw):
                    show_err("目录不存在：%s" % raw)
                    return
                if not whisper_dir_ready(raw):
                    show_err("这个目录里没有完整的模型文件\n"
                             "（需要 config.json、model.bin、tokenizer.json、"
                             "vocabulary.txt）。")
                    return
                name = name1.get().strip() or os.path.basename(raw.rstrip("\\/")) or "自定义模型"
                mid = unique_model_id(name, cfg)
                ent = {"id": mid, "kind": "asr", "name": name,
                       "label": "%s（自定义）" % name, "path": os.path.abspath(raw),
                       "english_only": bool(en1.get()) or name.lower().endswith(".en")}
                add_custom_model(ent, cfg)
                log("已添加识别模型「%s」：%s" % (name, ent["path"]))
            else:
                repo = raw.strip("/")
                if "/" not in repo:
                    show_err("仓库名要带作者，例如 Systran/faster-whisper-medium.en")
                    return
                name = name1.get().strip() or repo.split("/")[-1]
                mid = unique_model_id(name, cfg)
                target = os.path.join(MODELS_DIR, mid)
                ent = {"id": mid, "kind": "asr", "name": name,
                       "label": "%s（自定义）" % name, "repo": repo, "path": target,
                       "english_only": bool(en1.get()) or name.lower().endswith(".en")}
                add_custom_model(ent, cfg)
                busy[mid] = True
                log("已添加识别模型「%s」，开始从 %s 下载…" % (name, repo))

                def work():
                    try:
                        download_whisper_model(ent, log)
                        log("「%s」下载完成。" % name)
                    except DownloadCancelled:
                        log("已取消「%s」的下载，半截文件已清除。" % name)
                    except Exception as e:
                        log("「%s」下载失败：%s" % (name, e))
                    finally:
                        busy.pop(mid, None)
                        try:
                            win.after(0, after_change)
                        except Exception:
                            pass
                threading.Thread(target=work, daemon=True).start()
            dlg.destroy()
            after_change()

        def add_mt():
            raw = path2.get().strip().strip('"')
            if not raw:
                show_err("请先选择 GGUF 文件，或填写下载网址。")
                return
            tpl = tpl_text.get("1.0", "end").strip() or GgufClient.PROMPT_CHAT
            if not re.search(r"\{(text|src_name|tgt_name)\}", tpl):
                show_err("提示词模板里至少要有一个 {text} 之类的占位符。")
                return
            is_url = raw.lower().startswith(("http://", "https://"))
            if is_url:
                name = name2.get().strip() or raw.split("/")[-1].rsplit(".", 1)[0]
                mid = unique_model_id(name, cfg)
                target = os.path.join(MODELS_DIR, "custom-mt", mid + ".gguf")
                ent = {"id": mid, "kind": "mt", "name": name,
                       "label": "GGUF：%s（本地）" % name, "path": target,
                       "url": raw, "prompt": tpl}
                add_custom_model(ent, cfg)
                busy[GGUF_ENGINE_PREFIX + mid] = True
                log("已添加翻译模型「%s」，开始下载…" % name)

                def work():
                    try:
                        download_gguf_model(ent, log)
                        log("「%s」下载完成。" % name)
                    except DownloadCancelled:
                        log("已取消「%s」的下载，半截文件已清除。" % name)
                    except Exception as e:
                        log("「%s」下载失败：%s" % (name, e))
                    finally:
                        busy.pop(GGUF_ENGINE_PREFIX + mid, None)
                        try:
                            win.after(0, after_change)
                        except Exception:
                            pass
                threading.Thread(target=work, daemon=True).start()
            else:
                if not os.path.isfile(raw):
                    show_err("文件不存在：%s" % raw)
                    return
                if os.path.getsize(raw) < 1024 * 1024:
                    show_err("这个文件太小，不像 GGUF 模型。")
                    return
                magic = b""
                try:
                    with open(raw, "rb") as f:
                        magic = f.read(4)
                except Exception:
                    pass
                if magic != b"GGUF" and not messagebox.askyesno(
                        "文件格式可疑",
                        "这个文件开头不是 GGUF 标记，可能不是 llama.cpp 能用的模型。\n\n仍然添加？",
                        parent=dlg):
                    return
                name = name2.get().strip() or os.path.splitext(os.path.basename(raw))[0]
                mid = unique_model_id(name, cfg)
                ent = {"id": mid, "kind": "mt", "name": name,
                       "label": "GGUF：%s（本地）" % name,
                       "path": os.path.abspath(raw), "prompt": tpl}
                add_custom_model(ent, cfg)
                log("已添加翻译模型「%s」：%s" % (name, ent["path"]))
            # 加完直接切过去，省得再去下拉框找一遍
            cfg["engine_id"] = GGUF_ENGINE_PREFIX + mid
            cfg["engine"] = engine_label_of(cfg)
            save_config(cfg)
            log("翻译方式已切到新加的「%s」。" % name)
            dlg.destroy()
            after_change()

        def on_add():
            if nbd.index(nbd.select()) == 0:
                add_asr()
            else:
                add_mt()

        ttk.Button(foot, text="添加", command=on_add).pack(side="right")
        ttk.Button(foot, text="取消", command=dlg.destroy).pack(side="right", padx=8)

    def do_clean():
        if busy:
            messagebox.showinfo("先等下载完", "有模型正在下载，等它下完再清理。", parent=win)
            return
        if not messagebox.askyesno(
                "清理下载残留",
                "将删除 models 目录里的 huggingface 缓存目录（models--*）和所有 .part 半截文件。\n\n"
                "已装好的模型不受影响。继续？", parent=win):
            return
        try:
            freed = clean_model_leftovers(log)
        except Exception as e:
            log("清理残留失败：%s" % e)
            return
        log("清理完成，释放 %s。" % format_size(freed))
        after_change()

    foot = tk.Frame(win)
    foot.pack(fill="x", padx=12, pady=(0, 10))
    ttk.Button(foot, text="添加自定义模型…", command=open_add_dialog).pack(side="left")
    ttk.Button(foot, text="打开模型目录",
               command=lambda: open_path(MODELS_DIR)).pack(side="left", padx=8)
    ttk.Button(foot, text="清理下载残留", command=do_clean).pack(side="left")
    ttk.Button(foot, text="关闭", command=win.destroy).pack(side="right")

    def on_close():
        if on_change is not None:
            try:
                on_change()
            except Exception:
                pass
        win.destroy()

    win.protocol("WM_DELETE_WINDOW", on_close)
    rebuild()


# ---------------------------------------------------------------- 界面

def run_gui():
    import tkinter as tk
    from tkinter import ttk, messagebox

    cfg = load_config()
    # 界面语言：先定语言再建控件（auto = 跟随系统语言，可在「设置… → 界面」里改）
    i18n_apply(cfg)
    i18n_patch_tk(tk, ttk)            # 控件文字在创建/configure 时自动查表翻译
    i18n_patch_dialogs(messagebox)    # messagebox 标题与正文
    root = tk.Tk()
    root.title("%s v%s" % (APP_NAME, APP_VERSION))
    root.geometry("1040x660")
    root.minsize(940, 540)
    FONT_FORM = ("Microsoft YaHei UI", 9)

    log_box = tk.Text(root, height=14, bg="#f7f7f9", relief="flat", font=("Microsoft YaHei UI", 10))
    # 先创建日志框（建控件时就要往里写日志），最后再 pack：让它吃掉剩余高度，
    # 控件区永远在上方，窗口默认大小也不会把底部按钮挤出窗口。

    def log(msg):
        try:
            msg = tr_text(str(msg))      # 日志也走翻译；模板类消息按整句匹配后回填
        except Exception:
            pass
        log_box.insert("end", "[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
        log_box.see("end")

    state = {"pipe": None, "engine": None, "got_text": False, "watch": None,
             "preview_mark": None, "locked": bool(cfg.get("overlay_locked", False)),
             "hotkeys": None, "compute": get_compute(cfg, log),
             "compute_win": None, "settings_win": None,
             "ui_restart": False,
             # 屏幕取词：锁定 / 正在识别 / 取词翻译用的临时引擎 / 全屏框选窗
             "ocr_locked": bool(cfg.get("ocr_locked", False)),
             "ocr_busy": False, "ocr_mt_engine": None, "ocr_pick_win": None}

    # ---- 悬浮字幕窗（保留历史，可滚动回看）
    #
    # 三个 Toplevel 叠成一套，全部交给 Windows 分层窗口（layered window）做真透明，
    # 不再用「把文字颜色往背景色里调」来假装透明度：
    #
    #   panel  底板层：整窗同一种深色，窗口 alpha = 「字幕窗透明度」。
    #          它是真的半透明窗口，能透过它看到后面的游戏；窗口本身只覆盖当前
    #          字幕占用的那一条区域，字幕以外的部分完全透明、不挡画面。
    #   ov     文字层：用 -transparentcolor 把背景色抠成透明，窗口里只剩文字笔画
    #          是实像素；整层再单独设 alpha = 「字幕文字透明度」。
    #          文字和底板是两个窗口，所以互不影响：底板调到最透明，文字照样能以
    #          1.0 的实心白字显示清楚；把文字调低，才是真的半透明（能透过字看到游戏）。
    #   chrome 顶栏/底栏/右下角：实色不透明，既不跟底板变透明，也不跟文字变淡。
    #
    # 早期版本把文字画在不透明深色块上，再用 SetWindowRgn 裁出形状，文字透明度靠
    # 颜色混合模拟——结果字幕区域根本透不出游戏画面，低透明度下文字还会一起变灰。
    PANEL = "#0e0e12"
    KEY_COLOR = "#0e0e12"      # 抠色键；与底板同色，文字抗锯齿边缘会自然成为一圈暗描边
    CHROME_H = 26              # 顶栏/底栏高度，文字层要给它让出同样高度

    def _new_layer(bg):
        w = tk.Toplevel(root)
        w.withdraw()                      # 先隐藏，布局完成后再显示，避免半渲染
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.configure(bg=bg)
        w.geometry("%dx%d+%d+%d" % (cfg["overlay_w"], cfg.get("overlay_h", 260),
                                    cfg["overlay_x"], cfg["overlay_y"]))
        return w

    panel = _new_layer(PANEL)
    ov = _new_layer(KEY_COLOR)
    chrome = _new_layer(KEY_COLOR)
    try:
        panel.attributes("-alpha", float(cfg.get("overlay_alpha", 0.92)))
    except Exception:
        pass
    try:
        # 窗口里 KEY_COLOR 的像素完全透明（Windows 专用）。
        # 不支持时退化成不透明深色底，功能不受影响，只是看不到游戏。
        ov.attributes("-transparentcolor", KEY_COLOR)
        chrome.attributes("-transparentcolor", KEY_COLOR)
    except Exception:
        pass

    # 顶部条：三个开关（带快捷键）+ 最新 + 清空（放在 chrome 层，实色）
    grip = tk.Frame(chrome, bg="#1b1b22", height=CHROME_H)
    grip.pack(fill="x", side="top")
    grip.pack_propagate(False)
    follow_var = tk.BooleanVar(value=True)

    def mk_btn(text, cmd, fg="#c8cdd6"):
        b = tk.Button(grip, text=text, command=cmd, bg="#1b1b22", fg=fg,
                      activebackground="#2f2f3a", activeforeground="#ffffff",
                      relief="flat", bd=0, font=("Microsoft YaHei UI", 9),
                      cursor="hand2", padx=7, pady=1)
        b.pack(side="left", padx=(4, 0), pady=2)
        return b

    listen_btn = mk_btn("开启监听", lambda: toggle_listen())
    hide_btn = mk_btn("隐藏字幕", lambda: toggle_overlay())
    lock_btn = mk_btn("锁定：关", lambda: toggle_lock())

    grip_lbl = tk.Label(grip, text="", bg="#1b1b22", fg="#6b7280",
                        font=("Microsoft YaHei UI", 9), anchor="w")
    grip_lbl.pack(side="left", fill="x", expand=True, padx=(8, 0))

    def jump_bottom():
        subs.yview_moveto(1.0)
        follow_var.set(True)
        refresh_grip()
        try:
            refresh_backdrop_now()
        except Exception:
            pass

    def clear_subs():
        subs.configure(state="normal")
        subs.delete("1.0", "end")
        subs.configure(state="disabled")
        state["preview_mark"] = None
        jump_bottom()
        try:
            refresh_backdrop_soon()
        except Exception:
            pass

    tk.Button(grip, text="清空", command=clear_subs, bg="#1b1b22", fg="#9aa0aa",
              activebackground="#2a2a33", activeforeground="#ffffff",
              relief="flat", bd=0, font=("Microsoft YaHei UI", 9),
              cursor="hand2", padx=6).pack(side="right", padx=(0, 6), pady=2)
    tk.Button(grip, text="最新", command=jump_bottom, bg="#1b1b22", fg="#9aa0aa",
              activebackground="#2a2a33", activeforeground="#ffffff",
              relief="flat", bd=0, font=("Microsoft YaHei UI", 9),
              cursor="hand2", padx=6).pack(side="right", padx=(0, 2), pady=2)

    def hk_text(key):
        hks = cfg.get("hotkeys", {}) or {}
        # 老配置的 hotkeys 里没有后加的取词键，缺失时按默认值显示/注册
        v = hks[key] if key in hks else DEFAULT_CONFIG["hotkeys"].get(key, "")
        return v or "未设置"

    def refresh_grip():
        """刷新三个开关的文字与颜色。快捷键只在字幕下方提示一次，此处不重复。"""
        running = state["pipe"] is not None
        listen_btn.configure(
            text="停止监听" if running else "开启监听",
            fg="#7fd18a" if not running else "#e8836f")
        hide_btn.configure(text="隐藏字幕")
        locked = state["locked"]
        lock_btn.configure(
            text="锁定：开" if locked else "锁定：关",
            fg="#d8a657" if locked else "#c8cdd6")
        if locked:
            grip_lbl.configure(text="完整界面：可拖动/缩放", fg="#d8a657")
        elif not follow_var.get():
            grip_lbl.configure(text="已暂停跟随，点「最新」回到实时", fg="#d8a657")
        else:
            grip_lbl.configure(text="拖此条移动", fg="#6b7280")
        try:
            ui_btn.configure(text="字幕界面：完整" if locked else "字幕界面：纯净")
        except Exception:
            pass
        try:
            refresh_hints()
        except Exception:
            pass

    # ---- 字幕本体下方：三个快捷键提示 + 实时电平（chrome 层，实色不透明）
    # 必须先于 body 打包：body 用 expand=True 会占满剩余空间，
    # 若 footer 后打包就会被挤成 0 高度而完全看不见。
    footer = tk.Frame(chrome, bg="#141419", height=CHROME_H)
    footer.pack(fill="x", side="bottom")
    footer.pack_propagate(False)

    hint_lbl = tk.Label(footer, text="", bg="#141419", fg="#8b919c",
                        font=("Microsoft YaHei UI", 9), anchor="w")
    hint_lbl.pack(side="left", padx=(12, 0), fill="x", expand=True)

    level_lbl = tk.Label(footer, text="", bg="#141419", fg="#6b7280",
                         font=("Consolas", 9), anchor="e")
    level_lbl.pack(side="right", padx=(0, 12))

    # ---- 文字层：背景全用 KEY_COLOR（= 完全透明），只有文字笔画是实像素
    body = tk.Frame(ov, bg=KEY_COLOR)
    body.pack(fill="both", expand=True, side="top")

    # Windows 上 tk.Scrollbar 会画成系统浅色滚动条，在深色/透明字幕里非常突兀，
    # 这里改用自绘的细滚动条（只在内容超出一屏时显示）。画布背景也抠掉，
    # 只留滑块，底板/游戏不会被一条深色竖条挡住。
    SB_W = 7
    scrollbar = tk.Canvas(body, width=SB_W, bg=KEY_COLOR, bd=0,
                          highlightthickness=0, relief="flat")
    scrollbar.pack(side="right", fill="y")

    subs = tk.Text(body, bg=KEY_COLOR, fg="#ffffff", relief="flat", bd=0,
                   wrap="word", padx=14, pady=8, spacing1=2, spacing3=6,
                   highlightthickness=0, insertwidth=0,
                   yscrollcommand=None, cursor="arrow")
    subs.pack(side="left", fill="both", expand=True)

    sb_thumb = scrollbar.create_rectangle(1, 0, SB_W - 1, 24,
                                          fill="#3a3a45", outline="")

    def update_scrollbar(first=None, last=None):
        try:
            if first is None or last is None:
                first, last = subs.yview()
            h = max(1, scrollbar.winfo_height())
            f, l = float(first), float(last)
            if l - f >= 0.999:
                scrollbar.itemconfigure(sb_thumb, state="hidden")
            else:
                y1 = int(f * h)
                y2 = min(h, max(y1 + 14, int(l * h)))
                scrollbar.itemconfigure(sb_thumb, state="normal")
                scrollbar.coords(sb_thumb, 1, y1, SB_W - 1, y2)
        except Exception:
            pass
        try:
            schedule_backdrop()
        except Exception:
            pass

    subs.configure(yscrollcommand=update_scrollbar)
    scrollbar.bind("<Configure>", lambda e: update_scrollbar())

    fs = int(cfg.get("font_size", 20))
    subs.tag_configure("zh", font=("Microsoft YaHei UI", fs, "bold"),
                       foreground="#ffffff", spacing1=4, spacing3=1)
    subs.tag_configure("en", font=("Segoe UI", max(9, fs - 5)),
                       foreground="#8b919c", spacing3=8, lmargin1=2, lmargin2=2)
    subs.tag_configure("ts", font=("Consolas", max(8, fs - 7)), foreground="#5a6070")
    subs.tag_configure("lang", font=("Microsoft YaHei UI", max(8, fs - 6)),
                       foreground="#6fa8dc")
    subs.tag_configure("preview_zh", font=("Microsoft YaHei UI", fs, "bold"),
                       foreground="#7f8794", spacing1=4, spacing3=1)
    subs.tag_configure("preview_en", font=("Segoe UI", max(9, fs - 5)),
                       foreground="#5f6570", spacing3=8, lmargin1=2, lmargin2=2)
    # 屏幕取词结果：黄色标记 + 暖色正文，一眼和语音识别字幕分开
    subs.tag_configure("ocr_tag", font=("Microsoft YaHei UI", max(8, fs - 6)),
                       foreground="#ffb300")
    subs.tag_configure("ocr_zh", font=("Microsoft YaHei UI", fs, "bold"),
                       foreground="#ffd479", spacing1=4, spacing3=1)
    subs.tag_configure("ocr_en", font=("Segoe UI", max(9, fs - 5)),
                       foreground="#b8a06a", spacing3=8, lmargin1=2, lmargin2=2)
    # 原文里的中日韩字单独用一个中文字体标签。系统给拉丁字体回退的中文字形
    # 和 GDI 描边层的字形对不上，混在一起画会让黑边错位；拆开后描边才严丝合缝。
    subs.tag_configure("en_cjk", font=("Microsoft YaHei UI", max(9, fs - 5)),
                       foreground="#8b919c", spacing3=8, lmargin1=2, lmargin2=2)
    subs.tag_configure("preview_en_cjk", font=("Microsoft YaHei UI", max(9, fs - 5)),
                       foreground="#5f6570", spacing3=8, lmargin1=2, lmargin2=2)
    subs.tag_configure("ocr_en_cjk", font=("Microsoft YaHei UI", max(9, fs - 5)),
                       foreground="#b8a06a", spacing3=8, lmargin1=2, lmargin2=2)
    subs.configure(state="disabled")

    # 影视字幕式黑边层：贴在文字层下面，用 GDI + 逐像素 alpha 画描边
    outline = SubtitleOutline(subs, ov)
    outline_render_pending = [False]

    def refresh_outline_soon(delay=10):
        """延后一帧再画黑边：滚动后 Tk 的排版/重绘要先落定，否则黑边会慢半拍。"""
        if not outline.ok or outline_render_pending[0]:
            return
        outline_render_pending[0] = True

        def do():
            outline_render_pending[0] = False
            try:
                subs.update_idletasks()
                outline.render(float(cfg.get("text_alpha", 1.0)))
            except Exception:
                pass

        try:
            root.after(delay, do)
        except Exception:
            outline_render_pending[0] = False

    def apply_text_alpha():
        """字幕文字层的真透明度（1.0 = 实心不透明）。

        文字层本身是独立的分层窗口，这里设的是整个窗口的 alpha：文字笔画真的
        会变半透明（能透过字看到底板/游戏），而底板透明度完全不受影响。
        黑边层和文字一起淡入淡出，保持一致。
        """
        ta = float(cfg.get("text_alpha", 1.0))
        ta = max(0.05, min(1.0, ta))
        try:
            ov.attributes("-alpha", ta)
        except Exception:
            pass
        refresh_outline_soon()

    apply_text_alpha()

    def apply_panel_alpha():
        """底板层的真透明度：只调这一层，文字始终保持自己的清晰度。"""
        a = float(cfg.get("overlay_alpha", 0.92))
        a = max(0.0, min(1.0, a))
        try:
            panel.attributes("-alpha", a)
        except Exception:
            pass
        update_backdrop(force=True)

    def refresh_hints():
        """字幕下方唯一一处快捷键速查：固定功能名 + 按键，不随状态改变措辞。"""
        parts = [
            tr_text("监听 %s") % hk_text("listen"),
            tr_text("显隐 %s") % hk_text("hide"),
            tr_text("锁定 %s") % hk_text("lock"),
            tr_text("取词 %s") % hk_text("ocr"),
        ]
        hint_lbl.configure(text="   ".join(parts),
                           fg="#d8a657" if state["locked"] else "#8b919c")

    def refresh_level():
        """实时显示采集电平，便于判断通道有没有声音。"""
        if state.get("closing"):
            return
        try:
            if not root.winfo_exists():
                return
            pipe = state["pipe"]
            if pipe is None:
                level_lbl.configure(text="未监听", fg="#6b7280")
            else:
                cap = pipe.capture
                lv = getattr(cap, "last_rms", 0.0)
                thr = min(max(cap.noise * float(cfg.get("sensitivity", 2.5)), 0.0035), 0.045)
                bars = min(8, int(lv / 0.04 * 8))
                meter = "▮" * bars + "▯" * (8 - bars)
                if lv <= 0.0005:
                    txt, col = "%s 无声音" % meter, "#c5665f"
                elif cap.in_speech:
                    txt, col = "%s 说话中" % meter, "#7fd18a"
                else:
                    txt, col = "%s 待机" % meter, "#6b7280"
                lg = state.get("last_lang")
                if lg:
                    txt = "%s · %s" % (lang_display(lg), txt)
                level_lbl.configure(text=txt, fg=col)
        except Exception:
            return
        try:
            root.after(300, refresh_level)
        except Exception:
            pass

    drag = {"x": 0, "y": 0}

    def start_drag(e):
        if not state["locked"]:
            return
        drag["x"], drag["y"] = e.x_root - ov.winfo_x(), e.y_root - ov.winfo_y()

    def do_drag(e):
        if not state["locked"]:
            return
        move_layers(e.x_root - drag["x"], e.y_root - drag["y"])

    # 只有顶部条可拖动，正文留给滚动和选中复制
    for w in (grip, grip_lbl):
        w.bind("<Button-1>", start_drag)
        w.bind("<B1-Motion>", do_drag)
        w.bind("<ButtonRelease-1>", lambda e: save_overlay_pos())

    def scrollable():
        """内容是否超出一屏（不足一屏时无所谓跟随）。"""
        try:
            lo, hi = subs.yview()
            return (hi - lo) < 0.999
        except Exception:
            return False

    def at_bottom():
        try:
            if not scrollable():
                return True
            return subs.yview()[1] >= 0.999
        except Exception:
            return True

    def on_scroll(e):
        # 记录用户滚动意图：只要主动往上滚就暂停跟随
        try:
            if getattr(e, "delta", 0) > 0 or getattr(e, "num", 0) == 4:
                follow_var.set(False)
                refresh_grip()
                return
        except Exception:
            pass
        root.after(10, sync_follow)

    def sync_follow():
        follow_var.set(at_bottom())
        refresh_grip()

    def wheel_scroll(e):
        """自己滚，再同步重算底板范围，避免滚动后底板还停在旧位置。"""
        try:
            up = getattr(e, "num", 0) == 4 or getattr(e, "delta", 0) > 0
            subs.yview_scroll(-3 if up else 3, "units")
        except Exception:
            pass
        on_scroll(e)
        refresh_backdrop_now()
        return "break"      # 阻止 Text 再滚一次

    subs.bind("<MouseWheel>", wheel_scroll)
    subs.bind("<Button-4>", wheel_scroll)
    subs.bind("<Button-5>", wheel_scroll)
    scrollbar.bind("<MouseWheel>", wheel_scroll)
    scrollbar.bind("<Button-4>", wheel_scroll)
    scrollbar.bind("<Button-5>", wheel_scroll)
    # 鼠标在文字层透明（被抠色）的区域时事件会落到下面，滚轮也转给字幕区
    panel.bind("<MouseWheel>", wheel_scroll)
    panel.bind("<Button-4>", wheel_scroll)
    panel.bind("<Button-5>", wheel_scroll)

    def sb_seek(e):
        """拖动/点击自绘滚动条：按点击位置移动视图。"""
        if not state["locked"]:
            return
        try:
            h = max(1, scrollbar.winfo_height())
            f, l = subs.yview()
            span = max(0.01, l - f)
            frac = e.y / float(h) - span / 2.0
            subs.yview_moveto(max(0.0, min(1.0 - span, frac)))
            update_scrollbar()
            refresh_backdrop_now()
        except Exception:
            pass

    scrollbar.bind("<Button-1>", sb_seek)
    scrollbar.bind("<B1-Motion>", sb_seek)
    scrollbar.bind("<ButtonRelease-1>", lambda e: root.after(10, sync_follow))

    # 右下角调整窗口大小（放在 chrome 层，和底栏融为一体）
    sizer = tk.Label(chrome, text="◢", bg="#141419", fg="#4a4a55",
                     font=("Segoe UI", 9), cursor="size_nw_se")
    sizer.place(relx=1.0, rely=1.0, anchor="se")
    rs = {"w": 0, "h": 0, "x": 0, "y": 0}

    def rs_start(e):
        if not state["locked"]:
            return
        rs.update(w=ov.winfo_width(), h=ov.winfo_height(), x=e.x_root, y=e.y_root)

    def rs_move(e):
        if not state["locked"]:
            return
        w = max(320, rs["w"] + e.x_root - rs["x"])
        h = max(90, rs["h"] + e.y_root - rs["y"])
        size_layers(w, h)

    sizer.bind("<Button-1>", rs_start)
    sizer.bind("<B1-Motion>", rs_move)
    sizer.bind("<ButtonRelease-1>", lambda e: save_overlay_pos())

    def save_overlay_pos(*_):
        try:
            cfg["overlay_x"], cfg["overlay_y"] = ov.winfo_x(), ov.winfo_y()
            cfg["overlay_w"], cfg["overlay_h"] = ov.winfo_width(), ov.winfo_height()
            save_config(cfg)
        except Exception:
            pass

    ov.bind("<FocusOut>", save_overlay_pos)

    # ---- 底板只覆盖「字幕实际占用的那一条」，字幕以外的窗口区域完全透明
    #
    # 底板是独立的分层窗口，靠改窗口几何（而不是 SetWindowRgn）贴合字幕条：
    # 形状变化不会触发整窗重绘，文字插入/滚动时也更稳。
    user32 = ctypes.windll.user32

    band_cache = [None]          # (top, bottom)：当前字幕条在 ov 内的上下边界
    backdrop_sig = [None]
    backdrop_pending = [False]
    backdrop_retry = [0]

    def text_band():
        """算出当前可见字幕在 ov 坐标系里占用的上下边界；没有字幕返回 None。

        顶端固定从文字区域顶部算起（正文总是从顶部往下排，向上滚时首行会被
        裁掉），底端取最后一条可见文字的下沿，这样字幕条不会随滚动抖来抖去。
        """
        try:
            ty = subs.winfo_rooty() - ov.winfo_rooty()
            h = max(1, subs.winfo_height())
            bottom = None
            y = 0
            guard = 0
            prev = None
            while y < h and guard < 200:
                guard += 1
                idx = subs.index("@0,%d" % int(y))
                info = subs.dlineinfo(idx)
                if not info:
                    y += 8
                    continue
                _x, dy, _w, lh, _bottom = info
                # 首行可能是被滚到窗口上方一半的残行（dy 为负），不能当成"重复行"；
                # 只有 dy 不再前进时才说明已经走完可见行。
                if prev is not None and dy <= prev:
                    break
                prev = dy
                end = subs.index("%s display lineend" % idx)
                b1 = subs.bbox(idx)
                b2 = subs.bbox("%s-1c" % end) if end != idx else b1
                try:
                    line_text = subs.get(idx, end)
                except Exception:
                    line_text = ""
                if b1 and b2 and line_text.strip():
                    lb = b1[1] + b1[3] + 4
                    if lb > 0 and (bottom is None or lb > bottom):
                        bottom = lb
                y = dy + lh
            if bottom is None:
                return None
            return (ty, ty + min(h, bottom))
        except Exception:
            return None

    def place_backdrop():
        """按缓存的字幕条位置摆放底板（拖动/缩放时立即跟随，不重算文字）。"""
        b = band_cache[0]
        if b is None:
            return
        try:
            if panel.state() == "withdrawn":
                return
            top, bottom = b
            w = max(1, ov.winfo_width())
            h = max(1, ov.winfo_height())
            top = max(0, min(top, h - 1))
            bottom = max(top + 1, min(bottom, h))
            panel.geometry("%dx%d+%d+%d" % (w, bottom - top,
                                            ov.winfo_x(), ov.winfo_y() + top))
        except Exception:
            pass

    def move_layers(x, y):
        """整体移动三层：文字层、控件层立即跟上，底板按缓存字幕条同步挪。"""
        spec = "+%d+%d" % (x, y)
        for win in (ov, chrome):
            try:
                win.geometry(spec)
            except Exception:
                pass
        try:
            outline.place(x, y, ov.winfo_width(), ov.winfo_height())
        except Exception:
            pass
        b = band_cache[0]
        if b is not None:
            try:
                top, bottom = b
                if panel.state() != "withdrawn":
                    panel.geometry("%dx%d+%d+%d" % (max(1, ov.winfo_width()),
                                                    max(1, bottom - top), x, y + top))
            except Exception:
                pass

    def size_layers(w, h):
        """整体改大小：三层一起变，再按新尺寸重新贴合字幕条。"""
        spec = "%dx%d" % (w, h)
        for win in (ov, chrome):
            try:
                win.geometry(spec)
            except Exception:
                pass
        try:
            ov.update_idletasks()
        except Exception:
            pass
        try:
            outline.place(ov.winfo_x(), ov.winfo_y(), w, h)
        except Exception:
            pass
        refresh_backdrop_now()

    def _top_hwnd(win):
        try:
            wid = win.winfo_id()
            return _SUB_U32.GetAncestor(wid, 2) or wid
        except Exception:
            return None

    def order_layers():
        """层级：底板 < 黑边层 < 文字层 < 顶栏/底栏。"""
        try:
            outline.place(ov.winfo_x(), ov.winfo_y(),
                          ov.winfo_width(), ov.winfo_height())
        except Exception:
            pass
        try:
            if panel.state() != "withdrawn":
                if outline.ok:
                    _SUB_U32.SetWindowPos(
                        _top_hwnd(panel), outline.hwnd, 0, 0, 0, 0,
                        0x0001 | 0x0002 | 0x0010)    # NOSIZE | NOMOVE | NOACTIVATE
                else:
                    panel.lower(ov)
        except Exception:
            pass
        try:
            chrome.lift(ov)
        except Exception:
            pass

    def show_backdrop():
        """显示底板窗口（若被收起过），并压在文字层下面。"""
        try:
            was_hidden = panel.state() == "withdrawn"
            if was_hidden:
                panel.deiconify()
            panel.attributes("-topmost", True)
            panel.attributes("-alpha",
                             max(0.0, min(1.0, float(cfg.get("overlay_alpha", 0.92)))))
            order_layers()
            if was_hidden:
                # 重新显示时补一次鼠标穿透状态：纯净模式下它是穿透的，
                # 切回完整模式后不能还残留穿透，否则滚轮/拖动会被漏到游戏里。
                try:
                    _set_through(panel, not state["locked"])
                except Exception:
                    pass
        except Exception:
            pass

    def hide_backdrop():
        try:
            if panel.state() != "withdrawn":
                panel.withdraw()
        except Exception:
            pass

    def stack_overlay():
        """维持层级：底板 < 黑边层 < 文字 < 顶栏/底栏。"""
        order_layers()

    def update_backdrop(force=False):
        """重算字幕条并摆好底板；只有字幕条真的变了才动窗口，避免闪烁。"""
        backdrop_pending[0] = False
        if not ov.winfo_ismapped():
            return
        if force:
            backdrop_sig[0] = None
        try:
            w, h = ov.winfo_width(), ov.winfo_height()
            if w < 20 or h < 40:
                return
            band = text_band()
            if band is None:
                try:
                    has_text = bool(subs.get("1.0", "end-1c").strip())
                except Exception:
                    has_text = False
                if has_text and backdrop_retry[0] < 8:
                    # 文字已插入但排版还没算完，稍后再算（先保留旧底板，避免闪一下）
                    backdrop_retry[0] += 1
                    try:
                        root.after(60, lambda: update_backdrop(force=True))
                    except Exception:
                        pass
                    return
                if not has_text:
                    backdrop_retry[0] = 0
                    band_cache[0] = None
                    backdrop_sig[0] = None
                    hide_backdrop()
                return
            backdrop_retry[0] = 0
            top, bottom = band
            # 底边对齐到 2px：预览行换行时底板高度不会每改一个字就抖
            top = max(0, int(top))
            bottom = min(h, ((int(bottom) + 3) // 2) * 2 + 2)
            if bottom <= top:
                return
            band_cache[0] = (top, bottom)
            if float(cfg.get("overlay_alpha", 0.92)) <= 0.001:
                hide_backdrop()          # 0 = 不要底板，文字直接浮在游戏画面上
                backdrop_sig[0] = None
                return
            show_backdrop()
            sig = (top, bottom, w, h, ov.winfo_x(), ov.winfo_y())
            if sig == backdrop_sig[0]:
                return
            backdrop_sig[0] = sig
            place_backdrop()
        except Exception:
            pass

    def refresh_backdrop_now(force=False):
        """立即重算：文字插入/滚动/改设置后同步底板形状和黑边。"""
        try:
            subs.update_idletasks()
        except Exception:
            pass
        try:
            update_backdrop(force=force)
        except Exception:
            pass
        try:
            refresh_outline_soon()
        except Exception:
            pass

    backdrop_soon_pending = [False]

    def refresh_backdrop_soon(delay=60):
        """合并短时间内的多次文字变化，最多补算两次，避免频繁改窗口导致闪烁。"""
        if backdrop_soon_pending[0]:
            return
        backdrop_soon_pending[0] = True

        def first():
            refresh_backdrop_now()

            def second():
                backdrop_soon_pending[0] = False
                refresh_backdrop_now()

            try:
                root.after(300, second)
            except Exception:
                backdrop_soon_pending[0] = False

        try:
            root.after(delay, first)
        except Exception:
            backdrop_soon_pending[0] = False

    last_watch_key = [None]

    def backdrop_watchdog():
        """低频兜底：内容/滚动/尺寸真的变了才重算，避免漏更新。"""
        try:
            if ov.winfo_ismapped():
                key = (subs.index("end-1c"), subs.yview(),
                       ov.winfo_width(), ov.winfo_height(), state["locked"])
                if key != last_watch_key[0]:
                    last_watch_key[0] = key
                    refresh_backdrop_now()
        except Exception:
            pass
        try:
            root.after(600, backdrop_watchdog)
        except Exception:
            pass

    def schedule_backdrop(*_):
        if backdrop_pending[0]:
            return
        backdrop_pending[0] = True
        try:
            root.after_idle(update_backdrop)
        except Exception:
            backdrop_pending[0] = False

    def sync_chrome(*_):
        """顶栏/底栏层跟随文字层的窗口位置和大小。"""
        try:
            chrome.geometry("%dx%d+%d+%d" % (ov.winfo_width(), ov.winfo_height(),
                                             ov.winfo_x(), ov.winfo_y()))
        except Exception:
            pass

    last_size = [0, 0]

    def on_overlay_configure(event):
        sync_chrome()
        place_backdrop()
        try:
            outline.place(ov.winfo_x(), ov.winfo_y(),
                          ov.winfo_width(), ov.winfo_height())
        except Exception:
            pass
        if (event.width, event.height) != (last_size[0], last_size[1]):
            last_size[0], last_size[1] = event.width, event.height
            schedule_backdrop()

    ov.bind("<Configure>", on_overlay_configure)

    def anchor_top():
        """记住当前视图顶端所在的文本位置，用于插入后复位。"""
        try:
            return subs.index("@0,0")
        except Exception:
            return "1.0"

    def restore_top(idx):
        try:
            subs.yview(idx)
            refresh_backdrop_now()
        except Exception:
            pass

    def insert_mixed(text, latin_tag, cjk_tag):
        """把原文按脚本拆开插入：拉丁字母用 latin_tag，中日韩字用 cjk_tag。

        这样中日韩字走中文字体（不再让系统临时回退），黑边层用同一个字体画，
        位置才能严格对齐。返回插入的字符数（不含换行）。
        """
        buf = []
        cur = None
        count = 0
        for ch in str(text or ""):
            tag = cjk_tag if _sub_is_cjk(ch) else latin_tag
            if cur is None:
                cur = tag
            if tag != cur:
                subs.insert("end", "".join(buf), cur)
                count += len(buf)
                buf = []
                cur = tag
            buf.append(ch)
        if buf:
            subs.insert("end", "".join(buf), cur)
            count += len(buf)
        return count

    def append_final(en, zh, lang=None, prob=0.0):
        """把一句终稿追加到历史，永久保留。"""
        following = follow_var.get() and at_bottom()
        keep = None if following else anchor_top()
        subs.configure(state="normal")
        subs.insert("end", time.strftime("%H:%M:%S") + " ", "ts")
        if lang:
            tag = lang_display(lang)
            if prob and prob < 0.6:
                tag += "?"          # 语种把握不大时打个问号
            subs.insert("end", "[" + tag + "] ", "lang")
        subs.insert("end", (zh or en) + "\n", "zh")
        if zh and en:
            insert_mixed(en, "en", "en_cjk")
            subs.insert("end", "\n", "en")
        # 控制上限，避免长时间运行内存无限增长
        limit = int(cfg.get("history_limit", 500))
        lines = int(subs.index("end-1c").split(".")[0])
        if lines > limit * 3:
            subs.delete("1.0", "%d.0" % (lines - limit * 3 + 1))
        subs.configure(state="disabled")
        if following:
            subs.yview_moveto(1.0)
        elif keep:
            restore_top(keep)
        refresh_backdrop_soon()

    def append_ocr(text, zh, lang=None):
        """屏幕取词结果：和语音字幕共用历史，但用黄色「屏幕」标记区分。"""
        text = (text or "").strip()
        zh = (zh or "").strip()
        if not text and not zh:
            return
        # 预览行必须永远在最后：取词前先收掉，否则下一次语音定稿调 clear_preview()
        # 会把预览行连同这条屏幕字幕一起删掉。
        clear_preview()
        following = follow_var.get() and at_bottom()
        keep = None if following else anchor_top()
        subs.configure(state="normal")
        subs.insert("end", time.strftime("%H:%M:%S") + " ", "ts")
        tag = tr_text("屏幕")
        if lang:
            tag += "·" + lang_display(lang)
        subs.insert("end", "[" + tag + "] ", "ocr_tag")
        subs.insert("end", (zh or text) + "\n", "ocr_zh")
        if zh and text:
            for ln in str(text).splitlines():
                if ln.strip():
                    insert_mixed(ln.strip(), "ocr_en", "ocr_en_cjk")
                    subs.insert("end", "\n", "ocr_en")
        # 和语音字幕共用同一个条数上限
        limit = int(cfg.get("history_limit", 500))
        lines = int(subs.index("end-1c").split(".")[0])
        if lines > limit * 3:
            subs.delete("1.0", "%d.0" % (lines - limit * 3 + 1))
        subs.configure(state="disabled")
        if following:
            subs.yview_moveto(1.0)
        elif keep:
            restore_top(keep)
        refresh_backdrop_soon()

    def set_preview(en):
        """预览单独一行，随说随更新，不进入历史。"""
        following = follow_var.get()
        keep = None if following else anchor_top()
        subs.configure(state="normal")
        mark = state.get("preview_mark")
        if mark:
            try:
                subs.delete(mark, "end-1c")
            except Exception:
                pass
        state["preview_mark"] = subs.index("end-1c")
        subs.insert("end", "… ", "preview_en")
        insert_mixed(en, "preview_en", "preview_en_cjk")
        subs.insert("end", "\n", "preview_en")
        subs.configure(state="disabled")
        if following:
            subs.yview_moveto(1.0)
        elif keep:
            restore_top(keep)
        refresh_backdrop_soon()

    def clear_preview():
        mark = state.get("preview_mark")
        if not mark:
            return
        subs.configure(state="normal")
        try:
            subs.delete(mark, "end-1c")
        except Exception:
            pass
        subs.configure(state="disabled")
        state["preview_mark"] = None
        refresh_backdrop_soon()

    def apply_sub_fonts():
        f = int(cfg.get("font_size", 20))
        subs.tag_configure("zh", font=("Microsoft YaHei UI", f, "bold"))
        subs.tag_configure("preview_zh", font=("Microsoft YaHei UI", f, "bold"))
        subs.tag_configure("en", font=("Segoe UI", max(9, f - 5)))
        subs.tag_configure("preview_en", font=("Segoe UI", max(9, f - 5)))
        subs.tag_configure("ts", font=("Consolas", max(8, f - 7)))
        subs.tag_configure("lang", font=("Microsoft YaHei UI", max(8, f - 6)))
        subs.tag_configure("ocr_tag", font=("Microsoft YaHei UI", max(8, f - 6)))
        subs.tag_configure("ocr_zh", font=("Microsoft YaHei UI", f, "bold"))
        subs.tag_configure("ocr_en", font=("Segoe UI", max(9, f - 5)))
        subs.tag_configure("en_cjk", font=("Microsoft YaHei UI", max(9, f - 5)))
        subs.tag_configure("preview_en_cjk", font=("Microsoft YaHei UI", max(9, f - 5)))
        subs.tag_configure("ocr_en_cjk", font=("Microsoft YaHei UI", max(9, f - 5)))
        try:
            outline.invalidate_fonts()      # 字号变了，黑边字体要重建
        except Exception:
            pass
        refresh_backdrop_soon()

    # ---- 顶部控制区：声音与翻译一块、屏幕取词一块，日志框在下方填满
    ctrl_panel = tk.LabelFrame(root, text=" 声音与翻译 ", padx=12, pady=8,
                               font=("Microsoft YaHei UI", 9, "bold"), fg="#333")
    ctrl_panel.pack(fill="x", padx=12, pady=(10, 6))

    def add_form_label(parent, text, row, col, pady=4):
        """表单左侧名称：统一宽度，让各行的下拉框起点对齐。"""
        tk.Label(parent, text=text, font=("Microsoft YaHei UI", 9),
                 fg="#2b2f36", anchor="w", width=7).grid(
            row=row, column=col, sticky="w", padx=(0, 8), pady=pady)

    add_form_label(ctrl_panel, "声音来源", 0, 0)
    dev_combo = ttk.Combobox(ctrl_panel, width=52, state="readonly")
    dev_combo.grid(row=0, column=1, columnspan=5, sticky="w", pady=4)
    sources = []
    try:
        sources = list_input_sources()
    except Exception as e:
        log("读取音频设备失败：%s" % e)
    dev_combo["values"] = [s[0] for s in sources]
    if sources:
        idx = 0
        saved = cfg.get("device_id") or ""
        matched = False
        for i, (name, dev_id) in enumerate(sources):
            if dev_id == saved or name == saved:
                idx = i
                matched = True
                break
        if not matched:
            # 默认优先系统回环（游戏声音），其次 SteelSeries 的 Chat/Gaming
            def score(item):
                name = item[0]
                s = 0
                if "回环" in name:
                    s += 10
                if "Chat" in name:
                    s += 5
                if "Gaming" in name:
                    s += 4
                if "耳机" in name or "Headphone" in name:
                    s += 3
                return -s
            idx = sorted(range(len(sources)), key=lambda i: score(sources[i]))[0]
        dev_combo.current(idx)
        cfg["device_id"], cfg["device_name"] = sources[idx][1], sources[idx][0]

    # 识别模型下拉框：只列「已装好 + 当前选择」的模型（大模型装好才出现），
    # 想装新的/删旧的走「设置… → 工具 → 模型管理…」；一个都没装时退回列出内置项，方便直接开始。
    MODEL_VALUE_BY_LABEL = {}
    ENGINE_ID_BY_LABEL = {}

    def asr_choice_keys():
        cur = cfg.get("model_size") or "base"
        keys = []
        for key in ASR_ORDER:
            if asr_ready(key):
                keys.append(key)
        for ent in custom_models(cfg, "asr"):
            keys.append(ent["id"])
        if cur not in keys:
            keys.insert(0, cur)
        if not any(asr_ready(k) for k in keys):
            for key in ASR_ORDER:
                if key not in keys:
                    keys.append(key)
        return keys

    def asr_choice_label(key):
        # 显示名跟着界面语言走；未装/未填密钥这类后缀单独翻，拼出来的整句才自然
        label = tr_text(asr_label(key))
        if key == CLOUD_ASR_ID and not cloud_asr_ready(cfg):
            return label + tr_text("〔未填密钥〕")
        if key == cfg.get("model_size"):
            return label
        if asr_ready(key):
            return label
        if key in removed_model_ids():
            return label + tr_text("〔已卸载〕")
        return label + tr_text("〔未安装〕")

    def refresh_model_combo():
        keys = asr_choice_keys()
        pairs = {}
        for key in keys:
            label = asr_choice_label(key)
            while label in pairs:          # 自定义模型可能重名，加 id 区分
                label = "%s [%s]" % (label, key)
            pairs[label] = key
        MODEL_VALUE_BY_LABEL.clear()
        MODEL_VALUE_BY_LABEL.update(pairs)
        model_combo["values"] = list(pairs)
        cur = cfg.get("model_size") or "base"
        shown = None
        for label, key in pairs.items():
            if key == cur:
                shown = label
                break
        if shown is None:
            shown = asr_choice_label(cur)
            MODEL_VALUE_BY_LABEL[shown] = cur
            model_combo["values"] = list(MODEL_VALUE_BY_LABEL)
        model_combo.set(shown)

    def refresh_engine_combo():
        choices = engine_choices(cfg)
        ENGINE_ID_BY_LABEL.clear()
        ENGINE_ID_BY_LABEL.update(dict((label, eid) for label, eid, _clean in choices))
        eng_combo["values"] = [label for label, _eid, _clean in choices]
        eid = engine_id_of(cfg)
        shown = None
        clean = engine_label_of(cfg)
        for label, cid, cclean in choices:
            if cid == eid:
                shown = label
                break
        eng_combo.set(shown or (choices[0][0] if choices else ""))
        cfg["engine_id"] = eid
        cfg["engine"] = clean

    add_form_label(ctrl_panel, "识别模型", 1, 0)
    model_combo = ttk.Combobox(ctrl_panel, width=34, state="readonly")
    model_combo.grid(row=1, column=1, sticky="w", pady=4)
    refresh_model_combo()

    def on_model_change(_evt=None):
        size = MODEL_VALUE_BY_LABEL.get(model_combo.get(), cfg.get("model_size") or "base")
        cfg["model_size"] = size
        save_config(cfg)
        if size == CLOUD_ASR_ID:
            conf = cloud_asr_conf(cfg)
            if conf["key"]:
                log("已选云端识别：%s（接口 %s）。语音会发送到该服务商，"
                    "只出整句、没有边说边出字。" % (conf["model"], conf["base"]))
            else:
                log("已选云端识别，但还没填 API Key。请在「设置… → 云端接口」里点"
                    "「填写识别接口…」；共用云端 Key 是百炼的 Key 时也可以留空直接用它。")
            if state.get("pipe"):
                log("请先「停止监听」再「开始监听」让新模型生效。")
            refresh_model_combo()
            return
        if not asr_ready(size):
            if size in removed_model_ids():
                log("「%s」已在「模型管理」里卸载，在「设置… → 工具」里点「模型管理…」重新安装后才能用。"
                    % asr_label(size))
            elif asr_kind(size) == "qwen":
                log("已选 %s，首次使用需下载模型（0.6B 约 1.5GB / 1.7B 约 4GB），正在后台下载。"
                    % asr_label(size))
                threading.Thread(target=lambda: ensure_qwen_asr(size, log), daemon=True).start()
            else:
                log("已选 %s（还没下载，开始监听时会自动下载）。" % asr_label(size))
        else:
            log("已选识别模型 %s。" % asr_label(size))
        if state.get("pipe"):
            log("请先「停止监听」再「开始监听」让新模型生效。")
        refresh_model_combo()

    model_combo.bind("<<ComboboxSelected>>", on_model_change)

    add_form_label(ctrl_panel, "语音翻译", 1, 2)
    eng_combo = ttk.Combobox(ctrl_panel, width=26, state="readonly")
    eng_combo.grid(row=1, column=3, sticky="w", pady=4)
    refresh_engine_combo()

    # 语种设置行：显示名跟随界面语言，值仍然是稳定的语种代码（en / ja / …）
    auto_label = tr_text("自动检测（推荐）")
    LANG_CODE_BY_LABEL = {auto_label: "auto"}
    LANG_LABEL_BY_CODE = {"auto": auto_label}
    for code in LANG_TABLE:
        label = "%s (%s)" % (lang_display(code), code)
        LANG_CODE_BY_LABEL[label] = code
        LANG_LABEL_BY_CODE.setdefault(code, label)
    src_labels = [auto_label] + [
        LANG_LABEL_BY_CODE[c] for c in
        ["en", "ja", "ko", "ru", "fr", "de", "es", "pt", "it", "ar", "hi", "tr",
         "vi", "th", "id", "ms", "nl", "pl", "uk", "yue"] if c in LANG_LABEL_BY_CODE]
    tgt_labels = [LANG_LABEL_BY_CODE[c] for c in
                  ["zh", "en", "ja", "ko", "ru", "fr", "de", "es", "pt", "it",
                   "ar", "vi", "th", "id"] if c in LANG_LABEL_BY_CODE]

    add_form_label(ctrl_panel, "原文语种", 2, 0)
    src_combo = ttk.Combobox(ctrl_panel, width=22, state="readonly", values=src_labels)
    src_combo.grid(row=2, column=1, sticky="w", pady=4)
    src_combo.set(LANG_LABEL_BY_CODE.get(cfg.get("src_lang", "auto"), src_labels[0]))

    add_form_label(ctrl_panel, "译成", 2, 2)
    tgt_combo = ttk.Combobox(ctrl_panel, width=22, state="readonly", values=tgt_labels)
    tgt_combo.grid(row=2, column=3, sticky="w", pady=4)
    tgt_combo.set(LANG_LABEL_BY_CODE.get(cfg.get("target_lang", "zh"), tgt_labels[0]))

    def on_lang_change(_evt=None):
        cfg["src_lang"] = LANG_CODE_BY_LABEL.get(src_combo.get(), "auto")
        cfg["target_lang"] = LANG_CODE_BY_LABEL.get(tgt_combo.get(), "zh")
        save_config(cfg)
        if state.get("engine"):
            state["engine"].cfg = cfg
        s = "AI 自动检测" if cfg["src_lang"] == "auto" else lang_display(cfg["src_lang"])
        log("语种设置：%s → %s（立即生效）" % (s, lang_display(cfg["target_lang"])))
        if cfg["src_lang"] == "auto" and asr_is_english_only(cfg.get("model_size")):
            log("注意：当前是纯英语模型，自动检测无效。请把识别模型换成多语种模型。")

    src_combo.bind("<<ComboboxSelected>>", on_lang_change)
    tgt_combo.bind("<<ComboboxSelected>>", on_lang_change)

    # ---- 算力（CPU / 显卡）快选 + 实时状态
    # 想细调（显存上限、预占用、线程数、分阶段指定设备）走「设置… → 工具 → 算力分配…」。
    add_form_label(ctrl_panel, "运算方式", 3, 0)
    mode_combo = ttk.Combobox(ctrl_panel, width=20, state="readonly",
                              values=[compute_mode_label(m) for m in COMPUTE_MODES])
    mode_combo.grid(row=3, column=1, sticky="w", pady=4)
    cur_mode = compute_cfg(cfg)["mode"]
    mode_combo.set(compute_mode_label(cur_mode))
    comp_lbl = tk.Label(ctrl_panel, text="", fg="#666", anchor="w",
                        font=("Microsoft YaHei UI", 8))
    comp_lbl.grid(row=3, column=2, columnspan=4, sticky="w", pady=(0, 2))

    def refresh_compute_label():
        try:
            comp_lbl.configure(text=state["compute"].summary_text(short=True))
        except Exception:
            pass

    def on_mode_change(_evt=None):
        mode = compute_mode_from_label(mode_combo.get())
        cfg.setdefault("compute", {})["mode"] = mode
        save_config(cfg)
        state["compute"].bind(cfg, log)
        state["compute"].invalidate()
        refresh_compute_label()
        if state["pipe"] is not None:
            log("运算方式已改成「%s」。点「停止监听」再「开始监听」（或在「设置… → 工具 →"
                "算力分配…」里点「应用并重载」）让它生效。" % compute_mode_label(mode))
        else:
            log("运算方式已改成「%s」，下次开始监听生效。" % compute_mode_label(mode))

    mode_combo.bind("<<ComboboxSelected>>", on_mode_change)

    def tick_compute():
        """定时刷新「运算方式」旁边的实时状态（显存/内存/线程）。"""
        refresh_compute_label()
        try:
            root.after(3000, tick_compute)
        except Exception:
            pass

    state["compute"].start_monitor()
    root.after(1500, tick_compute)

    def on_engine_change(_evt=None):
        """切换语音字幕的翻译方式，立即生效，不用重新点开始监听。"""
        val = eng_combo.get()
        eid = ENGINE_ID_BY_LABEL.get(val, ENGINE_LOCAL)
        cfg["engine_id"] = eid
        cfg["engine"] = engine_label_of(cfg)
        save_config(cfg)
        ocr_eid = engine_id_for(cfg, "ocr")
        keeps_local = (eid in (ENGINE_HYMT3, ENGINE_LOCAL)
                       or eid.startswith(GGUF_ENGINE_PREFIX)
                       or ocr_eid in (ENGINE_HYMT3, ENGINE_LOCAL)
                       or ocr_eid.startswith(GGUF_ENGINE_PREFIX))
        if state.get("engine") is not None and not keeps_local:
            # 切走时释放本地大模型占用的内存（取词还在用本地模型就先留着）
            eng = state["engine"]
            if getattr(eng, "hy", None) is not None or getattr(eng, "gguf", None) is not None:
                eng.shutdown()
                log("已卸载本地翻译模型，释放内存。")
        if state.get("engine"):
            state["engine"].cfg = cfg
        if eid == ENGINE_HYMT3:
            log("语音字幕翻译已切换到混元MT3 1.8B（本地，102 语种，不联网）。")
            if hymt3_ready():
                log("模型已就绪，点「开始监听」后首句前加载（约 2 秒）。")
            elif "hymt3" in removed_model_ids():
                log("混元MT3 已被卸载，请在「设置… → 工具」里点「模型管理…」重新安装，否则会退回离线翻译。")
            else:
                log("首次使用需下载约 1.35GB 模型，正在后台下载，可同时做别的；")
                log("下载完成后点「开始监听」即可使用。")
                threading.Thread(target=lambda: _ensure_hymt3_bg(), daemon=True).start()
            if state.get("engine"):
                threading.Thread(target=state["engine"].warmup, daemon=True).start()
        elif eid.startswith(GGUF_ENGINE_PREFIX):
            mid = eid[len(GGUF_ENGINE_PREFIX):]
            ent = find_custom_model(mid, "mt", cfg)
            name = (ent or {}).get("name") or mid
            log("语音字幕翻译已切换到自定义 GGUF：%s（本地推理，不联网）。" % name)
            if not (ent and os.path.isfile(ent.get("path") or "")):
                log("模型文件不在了，请在「设置… → 工具」里点「模型管理…」重新定位或重新添加。")
            elif state.get("engine"):
                threading.Thread(target=state["engine"].warmup, daemon=True).start()
        elif eid == ENGINE_CLOUD:
            conf = cloud_conf(cfg, "voice")
            if conf["key"]:
                log("语音字幕翻译已切换到云端（模型 %s，接口 %s），立即生效。"
                    % (conf["model"], conf["base"]))
            else:
                log("已选云端翻译，但语音字幕这条线还没填 API Key。"
                    "请在「设置… → 云端接口分配…」里填写，否则会退回本地翻译。")
        elif eid == ENGINE_LOCAL:
            log("语音字幕翻译已切换到离线翻译，立即生效。")
            if not (argos_ready() or nllb_ready()):
                log("提示：离线翻译用的语言包/模型都没装，请在「设置… → 工具 → 模型管理…」里装上 NLLB 才能翻译非英语。")
            if state.get("engine"):
                threading.Thread(target=state["engine"].warmup, daemon=True).start()
        else:
            log("语音字幕翻译已切换到只显示原文，立即生效。")
        refresh_engine_combo()
        try:
            refresh_ocr_engine_combo()
        except Exception:
            pass

    def _ensure_hymt3_bg():
        try:
            ensure_hymt3(log)
        except Exception as e:
            log("混元MT3 模型下载失败：%s" % e)
        else:
            log("混元MT3 模型已下载好，点「开始监听」即可使用。")

    eng_combo.bind("<<ComboboxSelected>>", on_engine_change)

    actions = tk.Frame(root)
    actions.pack(fill="x", padx=12, pady=(0, 6))
    start_btn = ttk.Button(actions, text="开始监听", width=12)
    start_btn.pack(side="left")
    ov_btn = ttk.Button(actions, text="显示/隐藏字幕", width=14)
    ov_btn.pack(side="left", padx=(8, 0))

    ui_btn = ttk.Button(actions, text="字幕界面：完整" if state["locked"] else "字幕界面：纯净")

    def toggle_ui_mode():
        toggle_lock()
        try:
            ui_btn.configure(text="字幕界面：完整" if state["locked"] else "字幕界面：纯净")
        except Exception:
            pass

    ui_btn.configure(command=toggle_ui_mode)
    ui_btn.pack(side="left", padx=(8, 0))
    ttk.Button(actions, text="设置…", width=10,
               command=lambda: open_settings()).pack(side="right")

    # ---- 屏幕取词：翻译方式 + 取词窗开关 + 两个取词动作
    ocr_panel = tk.LabelFrame(root, text=" 屏幕取词 ", padx=12, pady=8,
                              font=("Microsoft YaHei UI", 9, "bold"), fg="#333")
    ocr_panel.pack(fill="x", padx=12, pady=(0, 6))

    add_form_label(ocr_panel, "取词翻译", 0, 0)
    OCR_ENGINE_ID_BY_LABEL = {}
    ocr_eng_combo = ttk.Combobox(ocr_panel, width=30, state="readonly")
    ocr_eng_combo.grid(row=0, column=1, sticky="w", pady=4)
    ttk.Button(ocr_panel, text="按取词窗取词",
               command=lambda: ocr_capture_window()).grid(
        row=0, column=2, sticky="w", padx=(12, 6), pady=4)
    ttk.Button(ocr_panel, text="框选屏幕取词",
               command=lambda: ocr_pick_region()).grid(
        row=0, column=3, sticky="w", pady=4)

    add_form_label(ocr_panel, "取词窗", 1, 0)
    ocr_show_btn = ttk.Button(ocr_panel, text="取词窗：显示",
                              command=lambda: toggle_ocr_window())
    ocr_show_btn.grid(row=1, column=1, sticky="w", pady=4)
    ocr_lock_btn = ttk.Button(ocr_panel, text="取词窗：锁定",
                              command=lambda: toggle_ocr_lock())
    ocr_lock_btn.grid(row=1, column=2, sticky="w", padx=(12, 6), pady=4)
    ocr_hint_lbl = tk.Label(ocr_panel, text="", fg="#666", anchor="w",
                            font=("Microsoft YaHei UI", 9))
    ocr_hint_lbl.grid(row=1, column=3, sticky="w", pady=4)

    # 日志框最后 pack：吃掉剩余高度，控件区固定在窗口上方
    log_box.pack(fill="both", expand=True, padx=12, pady=(0, 10))

    def align_form_labels(panel, columns=(0, 2, 4), base=7):
        """按译文实际像素宽重设「表单左侧名称」的字符宽。

        tk.Label(width=N) 是字符数，中文 4 个字配 7 刚好，换成德文/俄文这种长词
        就会被切掉半截。这里按该列最长的一条文字算需要多少字符宽，统一对齐。
        """
        import tkinter.font as tkfont
        try:
            unit = max(1.0, float(tkfont.Font(font=FONT_FORM).measure("0")))
        except Exception:
            unit = 8.0
        for col in columns:
            labels = []
            for w in panel.grid_slaves(column=col):
                if w.winfo_class() not in ("Label", "TLabel"):
                    continue
                try:
                    if int(w.grid_info().get("columnspan", 1)) > 1:
                        continue      # 跨列的长说明文字不参与对齐
                except Exception:
                    pass
                labels.append(w)
            if not labels:
                continue
            width = base
            for w in labels:
                try:
                    width = max(width, int(tkfont.Font(
                        font=(w.cget("font") or FONT_FORM)).measure(
                            str(w.cget("text"))) / unit) + 3)
                except Exception:
                    continue
            for w in labels:
                try:
                    w.configure(width=width)
                except Exception:
                    pass

    align_form_labels(ctrl_panel, (0, 2, 4))
    align_form_labels(ocr_panel, (0,))

    def refresh_ocr_engine_combo():
        choices = engine_choices(cfg, "ocr")
        follow_label = tr_text("跟随语音翻译（%s）") % tr_text(engine_label_of(cfg))
        pairs = {follow_label: ""}
        for label, eid, _clean in choices:
            pairs[label] = eid
        OCR_ENGINE_ID_BY_LABEL.clear()
        OCR_ENGINE_ID_BY_LABEL.update(pairs)
        ocr_eng_combo["values"] = list(pairs)
        cur = str(cfg.get("ocr_mt_engine_id") or "").strip()
        shown = None
        for label, eid in pairs.items():
            if eid == cur:
                shown = label
                break
        if shown is None:
            # 选中的自定义模型已被删掉：退回「跟随语音」
            cfg["ocr_mt_engine_id"] = ""
            shown = follow_label
        ocr_eng_combo.set(shown)

    def on_ocr_engine_change(_evt=None):
        val = ocr_eng_combo.get()
        eid = OCR_ENGINE_ID_BY_LABEL.get(val, "")
        cfg["ocr_mt_engine_id"] = eid
        save_config(cfg)
        if eid == ENGINE_CLOUD or (not eid and engine_id_of(cfg) == ENGINE_CLOUD):
            conf = cloud_conf(cfg, "ocr")
            if conf["key"]:
                log("屏幕取词翻译方式：云端（模型 %s，接口 %s）。"
                    % (conf["model"], conf["base"]))
            else:
                log("屏幕取词选了云端翻译，但取词这条线还没填密钥；"
                    "请在「设置… → 云端接口」里填，否则会退回本地翻译。")
        else:
            log("屏幕取词翻译方式：%s" % engine_label_for(cfg, "ocr"))
        refresh_ocr_engine_combo()

    ocr_eng_combo.bind("<<ComboboxSelected>>", on_ocr_engine_change)
    refresh_ocr_engine_combo()

    def do_test_cloud(btn=None):
        """用一句测试英文验证「语音字幕」这条线的云端翻译是否可用。

        btn 是「设置… → 工具」页里触发测试的按钮，检测期间临时置灰；
        窗口先关掉也不会报错（按钮没了就跳过置灰）。
        """
        def set_btn_state(state):
            if btn is None:
                return
            try:
                btn.configure(state=state)
            except Exception:
                pass

        conf = cloud_conf(cfg, "voice")
        if not conf["key"]:
            log("语音字幕还没填云端密钥。请在「设置… → 云端接口」里填。")
            messagebox.showinfo("未填密钥",
                                "请先在「设置… → 云端接口」里填写语音字幕的 API Key。")
            return
        set_btn_state("disabled")
        log("正在测试语音字幕云端翻译（模型 %s，接口 %s）…"
            % (conf["model"], conf["base"]))

        def work():
            e = Engine(cfg, log)
            t0 = time.time()
            zh = e._translate_cloud("Enemy on the left flank, watch out!",
                                    "en", cfg.get("target_lang") or "zh",
                                    scope="voice")
            dt = time.time() - t0

            def report():
                if zh:
                    log("语音字幕云端翻译可用：%.2fs  译文「%s」" % (dt, zh))
                    messagebox.showinfo("云端翻译可用",
                                        "调用成功，用时 %.2f 秒。\n\n测试译文：%s\n\n"
                                        "把「语音翻译」切成「云端翻译」即可启用。" % (dt, zh))
                else:
                    log("语音字幕云端翻译不可用，详见上方错误信息。")
                    messagebox.showerror("云端翻译失败",
                                         "调用未成功。请看主窗口日志里的错误原因。\n\n"
                                         "常见原因：密钥无效或额度不足、模型名写错、接口地址不对。")
                set_btn_state("normal")
            root.after(0, report)

        threading.Thread(target=work, daemon=True).start()

    def do_probe(btn=None):
        """逐个通道试听音量；btn 是「设置… → 工具」页里的按钮。"""
        def set_btn_state(state):
            if btn is None:
                return
            try:
                btn.configure(state=state)
            except Exception:
                pass

        if not sources:
            log("没有可用音频设备")
            return
        set_btn_state("disabled")
        log("正在检测各通道与麦克风音量（约 2 秒）。想测麦克风就对着它说话，想测游戏声音就让它出声…")
        ids = [d for n, d in sources]
        names = dict((d, n) for n, d in sources)

        def work():
            levels = probe_channel_levels(ids, seconds=2.0)
            lines = []
            for d, v in sorted(levels.items(), key=lambda kv: -kv[1]):
                if v < 0:
                    lines.append("  %-50s 无法打开" % names[d][:50])
                else:
                    lines.append("  %-50s %.4f %s" % (names[d][:50], v, "有声音" if v > 0.001 else "静音"))
            best = max(levels, key=levels.get) if levels else None

            def report():
                log("通道检测结果：")
                for ln in lines:
                    log(ln)
                if best and levels[best] > 0.001:
                    log("建议选：%s" % names[best])
                    # 自动切到有声音的设备，免得用户还要手动找
                    for i, (n, d) in enumerate(sources):
                        if d == best:
                            dev_combo.current(i)
                            cfg["device_id"], cfg["device_name"] = d, n
                            save_config(cfg)
                            if state.get("pipe"):
                                log("已切换声音来源。请点「停止监听」再「开启监听」让它生效。")
                            else:
                                log("已自动选为声音来源，点「开启监听」即可。")
                            break
                else:
                    log("所有通道和麦克风当前都是静音。对着麦克风说句话或让游戏出声，再点一次检测。")
                set_btn_state("normal")
            root.after(0, report)

        threading.Thread(target=work, daemon=True).start()

    def show(en, zh, preview, lang=None, prob=0.0):
        if preview:
            if en:
                state["got_text"] = True
                set_preview(en)
            return
        # 终稿：清掉预览行，把这一句永久追加到历史
        clear_preview()
        if en:
            state["got_text"] = True
            append_final(en, zh, lang, prob)
            state["last_lang"] = lang
            log("[%s] %s  →  %s" % (lang_display(lang), en, zh or "（仅原文）"))
            refresh_level()

    def install_asr_quiet(key):
        """后台把识别模型补下载好（点在「开始监听」时没装的情况）。"""
        try:
            if find_custom_model(key, "asr") is None:
                set_model_removed(key, False)     # 清掉「已卸载」，允许这次下载
            if asr_kind(key) == "qwen":
                ensure_qwen_asr(key, log)
            else:
                ensure_model(key, log)
            log("「%s」已下载好，点「开始监听」即可使用。" % asr_label(key))
        except Exception as e:
            log("「%s」下载失败：%s" % (asr_label(key), e))
        try:
            root.after(0, refresh_model_combo)
        except Exception:
            pass

    def start():
        if state["pipe"] is not None:
            return
        size = MODEL_VALUE_BY_LABEL.get(model_combo.get(), cfg.get("model_size") or "base")
        cfg["model_size"] = size
        cfg["engine_id"] = ENGINE_ID_BY_LABEL.get(eng_combo.get(), engine_id_of(cfg))
        cfg["engine"] = engine_label_of(cfg)
        cfg["src_lang"] = LANG_CODE_BY_LABEL.get(src_combo.get(), "auto")
        cfg["target_lang"] = LANG_CODE_BY_LABEL.get(tgt_combo.get(), "zh")
        if sources:
            i = dev_combo.current()
            if i >= 0:
                cfg["device_id"], cfg["device_name"] = sources[i][1], sources[i][0]
        save_config(cfg)
        start_btn.configure(state="disabled")
        if size == CLOUD_ASR_ID and not cloud_asr_ready(cfg):
            log("已选云端识别，但还没填云端识别 API Key。")
            messagebox.showinfo(
                "未填识别密钥",
                "云端识别需要 API Key。\n\n请到「设置… → 云端接口」里点「填写识别接口…」；"
                "如果共用云端 Key 就是百炼的 Key，也可以留空直接用它。")
            start_btn.configure(state="normal")
            return
        if not asr_ready(size):
            if size in removed_model_ids():
                # 用户在「模型管理」里明确卸载过，不替他偷偷下回来
                log("「%s」已在「模型管理」里卸载，请先重新安装（或换一个识别模型）。"
                    % asr_label(size))
                messagebox.showinfo("模型已卸载",
                                    "「%s」已被卸载。\n\n请在「设置… → 工具」里点「模型管理…」重新安装，"
                                    "或在「识别模型」里换一个。" % asr_label(size))
            else:
                # 没装过：后台下载，别把界面卡住
                log("「%s」还没下载，正在后台下载；下载完成后点「开始监听」。"
                    % asr_label(size))
                threading.Thread(target=lambda: install_asr_quiet(size),
                                 daemon=True).start()
            start_btn.configure(state="normal")
            return
        # 取词用的临时翻译引擎先释放，稍后统一复用监听引擎，避免两份模型抢内存
        _oe = state.get("ocr_mt_engine")
        if _oe is not None:
            try:
                _oe.shutdown()
            except Exception:
                pass
            state["ocr_mt_engine"] = None
        try:
            engine = Engine(cfg, log)
            # 按算力配置预占用显存/内存，并把「哪个阶段用 CPU / 显卡」写进日志
            state["compute"].begin_session(log)
            if asr_kind(size) == "qwen":
                log("正在加载 %s（%s，首次约 5–10 秒，请稍候）…"
                    % (asr_label(size), state["compute"].qwen_plan(size)["label"]))
                try:
                    root.update_idletasks()
                except Exception:
                    pass
            engine.load_asr(size)
        except Exception as e:
            log("模型加载失败：%s" % e)
            try:
                state["compute"].end_session()      # 别把预占用的显存/内存留在那儿
            except Exception:
                pass
            messagebox.showerror("启动失败", "模型加载失败：\n%s" % e)
            start_btn.configure(state="normal")
            return
        state["engine"] = engine
        # 自动检测语种时，语种识别模型放后台准备（首次要下 83MB），不挡第一句识别
        # Qwen3-ASR 自己会报语种、纯英语模型用不上，这两种情况不加载
        if (cfg.get("lid", True) and cfg.get("src_lang") == "auto"
                and asr_kind(size) not in ("qwen", "cloud")
                and not asr_is_english_only(size)):
            if langid_ready():
                engine.load_lid()
            elif "langid" in removed_model_ids():
                log("语种识别模型已被卸载，自动检测会退回 Whisper 自己的猜测。")
            else:
                log("语种识别模型还没下载，正在后台准备（约 83MB，只下一次）…")
                threading.Thread(target=engine.load_lid, daemon=True).start()
        if engine_id_of(cfg) in (ENGINE_LOCAL, ENGINE_HYMT3) \
                or engine_id_of(cfg).startswith(GGUF_ENGINE_PREFIX):
            threading.Thread(target=engine.warmup, daemon=True).start()
        pipe = Pipeline(cfg, engine,
                        lambda en, zh, pv, lg, pb: root.after(0, show, en, zh, pv, lg, pb), log)
        state["pipe"] = pipe
        state["got_text"] = False
        pipe.start()
        start_btn.configure(text="停止监听", state="normal",
                            command=stop)
        refresh_grip()

        def watch():
            if state["pipe"] is None or state["got_text"]:
                return
            cap = state["pipe"].capture
            log("提示：15 秒内没有识别到语音。")
            if cap.last_rms < 0.0005:
                if "麦克风" in (cfg.get("device_name") or ""):
                    log("  当前麦克风几乎全静音。若选的是 Sonar 虚拟麦克风，它需要把物理麦克风路由进去才有声音；")
                    log("  建议改选「麦克风阵列 (Realtek)」这类真实麦克风，或到「设置… → 工具」里点「检测声音通道…」自动挑选。")
                else:
                    log("  当前通道几乎没有声音。到「设置… → 工具」里点「检测声音通道…」看哪个通道有声音，或改选其他通道。")
            else:
                log("  有声音但没识别出语音。可能说的是非目标语言、或灵敏度偏高，可在「设置…」调低。")
        state["watch"] = root.after(15000, watch)

    def stop():
        pipe = state["pipe"]
        if pipe:
            pipe.stop()
            state["pipe"] = None
        eng = state.get("engine")
        if eng is not None:
            # 停下监听就顺手卸载 1.8B 模型，避免占着内存/重复起服务
            try:
                eng.shutdown()
            except Exception:
                pass
            state["engine"] = None
        try:
            # 没走到引擎里也要把预占用的显存/内存还回去
            state["compute"].end_session()
        except Exception:
            pass
        if state.get("watch"):
            try:
                root.after_cancel(state["watch"])
            except Exception:
                pass
            state["watch"] = None
        start_btn.configure(text="开始监听", state="normal", command=start)
        refresh_grip()
        log("已停止监听")

    start_btn.configure(command=start)

    def restart_listening():
        """按新的算力设置重新加载模型（正在监听时用）。"""
        if state["pipe"] is None:
            state["compute"].bind(cfg, log)
            state["compute"].invalidate()
            return
        stop()
        root.after(600, start)

    def toggle_listen():
        if state["pipe"] is not None:
            stop()
        else:
            start()

    def _set_through(widget, enabled):
        """把穿透/恢复应用到 Tk 窗口及其所有原生子窗口。

        Tk 会为按钮等控件建原生子窗口（类名 Button/TkChild 等），只设顶层的话，
        锁定时点按钮仍会被子窗口接住；解锁时子窗口残留穿透则会导致点不动。
        """
        try:
            wid = widget.winfo_id()
            top = user32.GetAncestor(wid, 2) or wid
            targets = []

            @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            def _cb(h, _l):
                targets.append(h)
                return True

            for base in (wid, top):
                targets.append(base)
                try:
                    user32.EnumChildWindows(base, _cb, 0)
                except Exception:
                    pass
            for h in dict.fromkeys(targets):
                set_click_through(h, enabled)
        except Exception:
            pass

    ui_state = {"clean": None}

    def _show_chrome(show):
        """完整模式显示顶栏/底栏/滚动条/右下角，纯净模式全部收起来。

        顶栏/底栏在 chrome 层（实色，不随透明度变淡），滚动条在文字层里
        但背景已被抠掉，只留滑块；文字层要给顶栏/底栏让出同样的高度。
        """
        try:
            if show:
                if grip.winfo_manager() != "pack":
                    grip.pack(fill="x", side="top")
                if footer.winfo_manager() != "pack":
                    footer.pack(fill="x", side="bottom")
                if scrollbar.winfo_manager() != "pack":
                    scrollbar.pack(side="right", fill="y", before=subs)
                if sizer.winfo_manager() != "place":
                    sizer.place(relx=1.0, rely=1.0, anchor="se")
                body.pack_configure(pady=(CHROME_H, CHROME_H))
            else:
                if grip.winfo_manager() == "pack":
                    grip.pack_forget()
                if footer.winfo_manager() == "pack":
                    footer.pack_forget()
                if scrollbar.winfo_manager() == "pack":
                    scrollbar.pack_forget()
                if sizer.winfo_manager() == "place":
                    sizer.place_forget()
                body.pack_configure(pady=(0, 0))
            ov.update_idletasks()
        except Exception:
            pass
        try:
            refresh_backdrop_soon(0)
        except Exception:
            pass

    def apply_lock():
        """切换两种模式：

        锁定：关 = 纯净字幕：只显示译文/原文，隐藏所有按钮和边框，鼠标穿透，
                   不能拖动、缩放、点按钮；
        锁定：开 = 完整字幕窗：顶栏、按钮、滚动条、右下角都显示，正常可点可拖。
        """
        clean = not state["locked"]
        try:
            if ui_state["clean"] != clean:
                ui_state["clean"] = clean
                _show_chrome(not clean)
            ov.update_idletasks()
            sizer.configure(fg="#2a2a33" if state["locked"] else "#4a4a55")
            subs.configure(cursor="arrow")
            refresh_grip()
            # 纯净模式整窗穿透（不能点、不能拖），完整模式正常接收鼠标；
            # 三层窗口都要设置，否则透明文字层的原生子窗口还会接住鼠标。
            _set_through(chrome, clean)
            # 文字层只给顶层窗口加穿透，不能连子窗口一起加：父、子窗口同时带
            # WS_EX_TRANSPARENT 时 Windows 会连子窗口的绘制一起跳过，纯净模式
            # 下白字整层消失、只剩黑边层的黑影。顶层加了之后命中测试同样会
            # 跳过它和它的子窗口（实测 WindowFromPoint 落到桌面上）。
            try:
                set_click_through(_top_hwnd(ov), clean)
            except Exception:
                pass
            if panel.winfo_ismapped():
                _set_through(panel, clean)
            apply_text_alpha()
            apply_panel_alpha()
            stack_overlay()
        except Exception as e:
            log("切换字幕窗模式失败：%s" % e)

    def toggle_lock():
        state["locked"] = not state["locked"]
        cfg["overlay_locked"] = state["locked"]
        save_config(cfg)
        apply_lock()
        if state["locked"]:
            log("已切换到完整字幕窗：顶栏/按钮/滚动条显示，可拖动、缩放、点按钮。")
        else:
            log("已切换到纯净字幕：只显示译文和原文，鼠标穿透，不能拖动/缩放/点按钮。用 %s 切回。"
                % hk_text("lock"))

    def toggle_overlay():
        if ov.state() == "withdrawn":
            cfg["overlay_visible"] = True
            for w in (panel, ov, chrome):
                w.deiconify()
                w.attributes("-topmost", True)
            apply_lock()
            ov.update_idletasks()
            try:
                outline.show()
            except Exception:
                pass
            refresh_backdrop_now()
            stack_overlay()
            log("字幕窗已显示")
        else:
            ov.withdraw()
            panel.withdraw()
            chrome.withdraw()
            try:
                outline.hide()
            except Exception:
                pass
            cfg["overlay_visible"] = False
            log("字幕窗已隐藏（按 %s 可恢复）" % hk_text("hide"))
        refresh_grip()
        save_config(cfg)

    ov_btn.configure(command=toggle_overlay)

    # ---- 屏幕取词窗
    #
    # 取词窗是一个“空心取景框”：窗口内部用色键抠成全透明，能直接看到下面的
    # 游戏画面，只有 2px 边框、四个角的小方块（缩放）和左上角的小标题（拖动）
    # 是实色。把框对准游戏里的对话/任务/UI 文字，按快捷键就把框住的区域截下来
    # 交给 Windows OCR，翻译后以【屏幕】标记追加到字幕历史。
    #
    # 锁定后整窗鼠标穿透，边框不会再挡住游戏里的点击；需要调整位置时点主界面的
    # 「取词窗：调整」或按锁定快捷键即可。框内的透明区域本身就是点击穿透的，
    # 所以不锁定时也只有边框和小方块会接住鼠标。
    OCR_KEY = "#010204"          # 色键（深到几乎不会和游戏画面撞色）
    OCR_BORDER = "#ffb300"
    ocr_win = tk.Toplevel(root)
    ocr_win.withdraw()
    ocr_win.title("屏幕取词")
    ocr_win.overrideredirect(True)
    ocr_win.attributes("-topmost", True)
    ocr_win.configure(bg=OCR_KEY)
    _ow = max(160, int(cfg.get("ocr_w", 720)))
    _oh = max(60, int(cfg.get("ocr_h", 180)))
    _ox = int(cfg.get("ocr_x", 120))
    _oy = int(cfg.get("ocr_y", 180))
    ocr_win.geometry("%dx%d+%d+%d" % (_ow, _oh, _ox, _oy))
    try:
        # 窗口里这个颜色的像素完全透明（Windows 专用）；不支持时退化成深色块，
        # 取词功能不受影响，只是看不到框后面的游戏。
        ocr_win.attributes("-transparentcolor", OCR_KEY)
    except Exception:
        pass

    ocr_canvas = tk.Canvas(ocr_win, bg=OCR_KEY, highlightthickness=0, bd=0,
                           cursor="fleur")
    ocr_canvas.pack(fill="both", expand=True)
    ocr_border = ocr_canvas.create_rectangle(1, 1, _ow - 2, _oh - 2,
                                             outline=OCR_BORDER, width=2)
    ocr_tab_bg = ocr_canvas.create_rectangle(1, 1, 88, 21, fill="#1b1b22",
                                             outline=OCR_BORDER, width=1,
                                             state="hidden")
    ocr_tab_txt = ocr_canvas.create_text(8, 11, text="屏幕取词", anchor="w",
                                         fill="#ffb300",
                                         font=("Microsoft YaHei UI", 8, "bold"),
                                         state="hidden")
    ocr_status_txt = ocr_canvas.create_text(_ow - 8, 11, text="", anchor="e",
                                            fill="#8b919c",
                                            font=("Microsoft YaHei UI", 8),
                                            state="hidden")
    ocr_handles = {}
    for _name in ("nw", "ne", "sw", "se"):
        ocr_handles[_name] = ocr_canvas.create_rectangle(
            0, 0, 0, 0, fill=OCR_BORDER, outline="", state="hidden")

    def draw_ocr_frame():
        try:
            w = max(2, ocr_win.winfo_width())
            h = max(2, ocr_win.winfo_height())
            ocr_canvas.coords(ocr_border, 1, 1, w - 2, h - 2)
            hs = 9
            corners = {"nw": (1, 1), "ne": (w - 1 - hs, 1),
                       "sw": (1, h - 1 - hs), "se": (w - 1 - hs, h - 1 - hs)}
            for name, (x, y) in corners.items():
                ocr_canvas.coords(ocr_handles[name], x, y, x + hs, y + hs)
            ocr_canvas.coords(ocr_tab_bg, 1, 1, 88, 21)
            ocr_canvas.coords(ocr_tab_txt, 8, 11)
            ocr_canvas.coords(ocr_status_txt, w - 8, 11)
        except Exception:
            pass

    ocr_drag = {"d": None}

    def ocr_start_move(e):
        if state.get("ocr_locked"):
            return
        ocr_drag["d"] = ["move", e.x_root, e.y_root,
                         ocr_win.winfo_x(), ocr_win.winfo_y(),
                         ocr_win.winfo_width(), ocr_win.winfo_height(), ""]

    def ocr_start_resize(name):
        def start(e):
            if state.get("ocr_locked"):
                return
            ocr_drag["d"] = ["resize", e.x_root, e.y_root,
                             ocr_win.winfo_x(), ocr_win.winfo_y(),
                             ocr_win.winfo_width(), ocr_win.winfo_height(),
                             name]
        return start

    def ocr_motion(e):
        d = ocr_drag["d"]
        if not d:
            return
        dx, dy = e.x_root - d[1], e.y_root - d[2]
        if d[0] == "move":
            ocr_win.geometry("+%d+%d" % (d[3] + dx, d[4] + dy))
        else:
            x, y, w, h, name = d[3], d[4], d[5], d[6], d[7]
            minw, minh = 140, 58
            if "e" in name:
                w = max(minw, d[5] + dx)
            if "s" in name:
                h = max(minh, d[6] + dy)
            if "w" in name:
                w = max(minw, d[5] - dx)
                x = d[3] + (d[5] - w)
            if "n" in name:
                h = max(minh, d[6] - dy)
                y = d[4] + (d[6] - h)
            ocr_win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        draw_ocr_frame()

    def save_ocr_geometry(*_):
        try:
            cfg["ocr_x"], cfg["ocr_y"] = ocr_win.winfo_x(), ocr_win.winfo_y()
            cfg["ocr_w"], cfg["ocr_h"] = ocr_win.winfo_width(), ocr_win.winfo_height()
            save_config(cfg)
        except Exception:
            pass

    def ocr_drag_end(e):
        if ocr_drag["d"]:
            ocr_drag["d"] = None
            save_ocr_geometry()

    ocr_canvas.tag_bind(ocr_border, "<Button-1>", ocr_start_move)
    ocr_canvas.tag_bind(ocr_border, "<B1-Motion>", ocr_motion)
    ocr_canvas.tag_bind(ocr_border, "<ButtonRelease-1>", ocr_drag_end)
    for _tag in (ocr_tab_bg, ocr_tab_txt):
        ocr_canvas.tag_bind(_tag, "<Button-1>", ocr_start_move)
        ocr_canvas.tag_bind(_tag, "<B1-Motion>", ocr_motion)
        ocr_canvas.tag_bind(_tag, "<ButtonRelease-1>", ocr_drag_end)
    _ocr_cursors = {"nw": "size_nw_se", "se": "size_nw_se",
                    "ne": "size_ne_sw", "sw": "size_ne_sw"}
    for _name, _item in ocr_handles.items():
        ocr_canvas.tag_bind(_item, "<Button-1>", ocr_start_resize(_name))
        ocr_canvas.tag_bind(_item, "<B1-Motion>", ocr_motion)
        ocr_canvas.tag_bind(_item, "<ButtonRelease-1>", ocr_drag_end)
        ocr_canvas.tag_bind(
            _item, "<Enter>",
            lambda e, c=_ocr_cursors[_name]: ocr_canvas.configure(cursor=c))
        ocr_canvas.tag_bind(_item, "<Leave>",
                            lambda e: ocr_canvas.configure(cursor="fleur"))
    ocr_win.bind("<Configure>", lambda e: draw_ocr_frame())

    def refresh_ocr_buttons():
        try:
            shown = ocr_win.state() != "withdrawn"
            ocr_show_btn.configure(text="取词窗：隐藏" if shown else "取词窗：显示")
            ocr_lock_btn.configure(
                text="取词窗：调整" if state.get("ocr_locked") else "取词窗：锁定")
            ocr_hint_lbl.configure(
                text="屏幕文字：%s 取词 · %s 框选" % (hk_text("ocr"),
                                                    hk_text("ocr_pick")))
        except Exception:
            pass

    ocr_top_hold = {"n": 0}

    def set_ocr_topmost(on):
        """打开设置/算力/云端接口这些对话框时把取词框压到下面，免得挡住表单。

        用计数支持嵌套窗口：设置→云端接口，关掉云端接口后取词框仍应留在设置后面。
        """
        try:
            if on:
                ocr_top_hold["n"] = max(0, ocr_top_hold["n"] - 1)
                if ocr_top_hold["n"] > 0:
                    return
                ocr_win.attributes("-topmost", True)
            else:
                ocr_top_hold["n"] += 1
                ocr_win.attributes("-topmost", False)
                ocr_win.lower()
        except Exception:
            pass

    def apply_ocr_mode():
        locked = bool(state.get("ocr_locked"))
        for it in [ocr_tab_bg, ocr_tab_txt, ocr_status_txt] + list(ocr_handles.values()):
            try:
                ocr_canvas.itemconfigure(it, state="hidden" if locked else "normal")
            except Exception:
                pass
        try:
            ocr_canvas.itemconfigure(ocr_border,
                                     outline="#a87500" if locked else OCR_BORDER)
            ocr_canvas.configure(cursor="arrow" if locked else "fleur")
        except Exception:
            pass
        try:
            _set_through(ocr_win, locked)      # 锁定时整窗鼠标穿透
        except Exception:
            pass
        draw_ocr_frame()
        refresh_ocr_buttons()

    def set_ocr_status(text, color="#8b919c"):
        try:
            if state.get("ocr_locked"):
                return
            ocr_canvas.itemconfigure(ocr_status_txt, text=text, fill=color,
                                     state="normal")
            draw_ocr_frame()
        except Exception:
            pass

    def flash_ocr(color, ms=650):
        try:
            ocr_canvas.itemconfigure(ocr_border, outline=color)
        except Exception:
            return

        def back():
            try:
                apply_ocr_mode()
            except Exception:
                pass
        try:
            root.after(ms, back)
        except Exception:
            pass

    def show_ocr_window(silent=False):
        try:
            ocr_win.deiconify()
            ocr_win.attributes("-topmost", True)
            ocr_win.update_idletasks()
            # 配置可能来自另一台/另一个分辨率的电脑，别让取词框停在屏幕外
            sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
            w, h = ocr_win.winfo_width(), ocr_win.winfo_height()
            x, y = ocr_win.winfo_x(), ocr_win.winfo_y()
            nx = min(max(x, -w + 80), max(0, sw - 80))
            ny = min(max(y, 0), max(0, sh - 40))
            if (nx, ny) != (x, y):
                ocr_win.geometry("+%d+%d" % (nx, ny))
                save_ocr_geometry()
            draw_ocr_frame()
            apply_ocr_mode()
            cfg["ocr_visible"] = True
            save_config(cfg)
            if not silent:
                log("屏幕取词窗已显示：拖边框移动、拖四角改大小；框住游戏文字后按 %s 取词。"
                    % hk_text("ocr"))
        except Exception as e:
            log("显示取词窗失败：%s" % e)

    def hide_ocr_window(silent=False):
        try:
            ocr_win.withdraw()
            cfg["ocr_visible"] = False
            save_config(cfg)
            refresh_ocr_buttons()
            if not silent:
                log("屏幕取词窗已隐藏（取词快捷键仍然有效，按原来的框位置取词）。")
        except Exception as e:
            log("隐藏取词窗失败：%s" % e)

    def toggle_ocr_window():
        if ocr_win.state() == "withdrawn":
            show_ocr_window()
        else:
            hide_ocr_window()

    def toggle_ocr_lock():
        state["ocr_locked"] = not bool(state.get("ocr_locked"))
        cfg["ocr_locked"] = state["ocr_locked"]
        save_config(cfg)
        apply_ocr_mode()
        if state["ocr_locked"]:
            log("取词窗已锁定：整窗鼠标穿透，不再影响游戏点击。点「取词窗：调整」可解锁。")
        else:
            log("取词窗已解锁：可以拖边框移动、拖四角改大小。")

    def _ocr_rect():
        try:
            if ocr_win.state() != "withdrawn":
                return (ocr_win.winfo_rootx(), ocr_win.winfo_rooty(),
                        ocr_win.winfo_width(), ocr_win.winfo_height())
        except Exception:
            pass
        return (int(cfg.get("ocr_x", 120)), int(cfg.get("ocr_y", 180)),
                int(cfg.get("ocr_w", 720)), int(cfg.get("ocr_h", 180)))

    def _hide_ocr_for_shot():
        try:
            was = ocr_win.state() != "withdrawn"
            if was:
                ocr_win.withdraw()
                ocr_win.update_idletasks()
            return was
        except Exception:
            return False

    def _restore_ocr_after_shot(was):
        if not was:
            return
        try:
            ocr_win.deiconify()
            ocr_win.attributes("-topmost", True)
            apply_ocr_mode()
        except Exception:
            pass

    def _ui(fn):
        """从后台线程回到界面线程（窗口已关就安静地忽略）。"""
        try:
            root.after(0, fn)
        except Exception:
            pass

    # 取词翻译用的引擎在停止监听后是独立的一份；5 分钟不用就释放，
    # 免得混元MT3 的 llama-server 一直占着 1GB+ 内存。
    ocr_idle = {"id": None}

    def release_ocr_engine():
        ocr_idle["id"] = None
        if state.get("pipe") is not None or state.get("ocr_busy"):
            return
        oe = state.get("ocr_mt_engine")
        if oe is None:
            return
        state["ocr_mt_engine"] = None
        try:
            oe.shutdown()
        except Exception:
            pass
        log("屏幕取词翻译模型已释放（5 分钟未使用）。")

    def schedule_ocr_release():
        if state.get("pipe") is not None or state.get("ocr_mt_engine") is None:
            return
        old = ocr_idle["id"]
        if old is not None:
            try:
                root.after_cancel(old)
            except Exception:
                pass
        try:
            ocr_idle["id"] = root.after(300000, release_ocr_engine)
        except Exception:
            ocr_idle["id"] = None

    def start_ocr_job(image, origin="取词窗"):
        """后台 OCR + 翻译，完成后把结果追加到字幕（带【屏幕】标记）。"""
        if state.get("ocr_busy"):
            log("上一次屏幕取词还在识别，稍等一下…")
            return
        state["ocr_busy"] = True
        set_ocr_status("识别中…", "#ffd479")
        flash_ocr("#4da3ff", 350)

        def work():
            t0 = time.time()

            def safe_log(msg):
                _ui(lambda m=msg: log(m))

            try:
                text, lang, lines, err = perform_ocr(
                    image, cfg.get("ocr_lang", "auto"), cfg.get("src_lang", "auto"),
                    engine=cfg.get("ocr_engine", "ppocr"), log=safe_log)
            except Exception as e:
                text, lang, lines, err = "", None, [], "OCR 出错：%s" % e
            if err:
                def fail():
                    state["ocr_busy"] = False
                    set_ocr_status("识别失败", "#e8836f")
                    flash_ocr("#e8836f")
                    log("屏幕取词失败（%s）：%s" % (origin, err))
                _ui(fail)
                return
            zh = ""
            try:
                eng = state.get("engine")
                if eng is None:
                    eng = state.get("ocr_mt_engine")
                    if eng is None:
                        eng = Engine(cfg, log)
                        state["ocr_mt_engine"] = eng
                    eng.cfg = cfg
                zh = translate_ocr_lines(eng, text, lang, lines)
            except Exception as e:
                _ui(lambda m="屏幕取词翻译失败：%s" % e: log(m))

            def done():
                state["ocr_busy"] = False
                try:
                    append_ocr(text, zh, lang)
                except Exception as e:
                    log("显示屏幕字幕失败：%s" % e)
                set_ocr_status("已发送", "#7fd18a")
                flash_ocr("#7fd18a")
                shown = (zh or text).replace("\n", " / ")
                if len(shown) > 120:
                    shown = shown[:120] + "…"
                log("[屏幕·%s] %s%s（%.1fs）"
                    % (lang_display(lang), shown, "（仅原文）" if not zh else "",
                       time.time() - t0))
                schedule_ocr_release()
            _ui(done)
        threading.Thread(target=work, daemon=True).start()

    def ocr_capture_window():
        """截取词窗框住的区域 → OCR → 翻译 → 字幕。"""
        if not ocr_backend_ready(cfg.get("ocr_engine")):
            log("屏幕取词不可用：PP-OCR 需要 onnxruntime + Pillow；"
                "Windows OCR 需要 Windows PowerShell 5.1。")
            return
        if state.get("ocr_busy"):
            log("上一次屏幕取词还在识别，稍等一下…")
            return
        x, y, w, h = _ocr_rect()
        was = _hide_ocr_for_shot()
        set_ocr_status("截图中…", "#ffd479")

        def shot():
            img = grab_region(x, y, w, h)
            _restore_ocr_after_shot(was)
            if img is None:
                set_ocr_status("截图失败", "#e8836f")
                flash_ocr("#e8836f")
                log("屏幕截图失败：可能是权限、显卡叠加层或远程桌面限制。")
                return
            start_ocr_job(img)
        root.after(90, shot)

    def ocr_pick_region():
        """全屏拉框取词：先截整屏做底图，再让用户在图上拖一个框。"""
        if not ocr_backend_ready(cfg.get("ocr_engine")):
            log("屏幕取词不可用：PP-OCR 需要 onnxruntime + Pillow；"
                "Windows OCR 需要 Windows PowerShell 5.1。")
            return
        if state.get("ocr_busy"):
            log("上一次屏幕取词还在识别，稍等一下…")
            return
        if state.get("ocr_pick_win") is not None:
            return
        # 取词窗先藏起来：框选底图里不能有它，框选期间也不能浮在遮罩上面
        was = _hide_ocr_for_shot()

        def shot():
            img = grab_primary()
            if img is None:
                _restore_ocr_after_shot(was)
                log("全屏截图失败，无法框选取词。")
                return
            try:
                open_region_selector(img, lambda: _restore_ocr_after_shot(was))
            except Exception as e:
                _restore_ocr_after_shot(was)
                log("打开框选窗口失败：%s" % e)
        root.after(90, shot)

    def open_region_selector(img, on_close=None):
        from PIL import Image, ImageTk
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        disp = img
        if img.size != (sw, sh):
            try:
                disp = img.resize((sw, sh), Image.LANCZOS)
            except Exception:
                disp = img
        sel = tk.Toplevel(root)
        state["ocr_pick_win"] = sel
        sel.withdraw()
        sel.overrideredirect(True)
        sel.attributes("-topmost", True)
        sel.geometry("%dx%d+0+0" % (sw, sh))
        cv = tk.Canvas(sel, width=sw, height=sh, highlightthickness=0, bd=0,
                       cursor="crosshair")
        cv.pack(fill="both", expand=True)
        try:
            photo = ImageTk.PhotoImage(disp)
            sel._photo = photo
            cv.create_image(0, 0, anchor="nw", image=photo)
        except Exception:
            cv.configure(bg="#101014")

        # 先铺遮罩，再画提示条/选框；否则提示文字会被遮罩盖成灰的
        shade = "#0b0b0f"
        r_top = cv.create_rectangle(0, 0, sw, 0, fill=shade, stipple="gray50",
                                    outline="")
        r_bottom = cv.create_rectangle(0, 0, sw, sh, fill=shade, stipple="gray50",
                                       outline="")
        r_left = cv.create_rectangle(0, 0, 0, 0, fill=shade, stipple="gray50",
                                     outline="")
        r_right = cv.create_rectangle(0, 0, 0, 0, fill=shade, stipple="gray50",
                                      outline="")
        cv.create_rectangle(0, 0, sw, 34, fill="#0b0b0f", outline="")
        cv.create_text(sw // 2, 17, text="拖动框选屏幕文字 · Esc / 右键取消",
                       fill="#ffffff", font=("Microsoft YaHei UI", 11, "bold"))
        r_border = cv.create_rectangle(0, 0, 0, 0, outline=OCR_BORDER, width=2)
        r_size = cv.create_text(0, 0, text="", fill="#ffd479", anchor="nw",
                                font=("Consolas", 10, "bold"), state="hidden")
        st = {"x0": 0, "y0": 0, "x1": 0, "y1": 0, "down": False, "done": False}

        def redraw():
            x0, x1 = sorted((st["x0"], st["x1"]))
            y0, y1 = sorted((st["y0"], st["y1"]))
            cv.coords(r_top, 0, 0, sw, y0)
            cv.coords(r_bottom, 0, y1, sw, sh)
            cv.coords(r_left, 0, y0, x0, y1)
            cv.coords(r_right, x1, y0, sw, y1)
            cv.coords(r_border, x0, y0, x1, y1)
            if x1 - x0 > 8 and y1 - y0 > 8:
                cv.itemconfigure(r_size, text="%d × %d" % (x1 - x0, y1 - y0),
                                 state="normal")
                cv.coords(r_size, x0 + 6, max(y0 + 6, 40))
            else:
                cv.itemconfigure(r_size, state="hidden")

        def close():
            if state.get("ocr_pick_win") is sel:
                state["ocr_pick_win"] = None
            try:
                sel.grab_release()
            except Exception:
                pass
            try:
                sel.destroy()
            except Exception:
                pass
            if on_close is not None:
                try:
                    on_close()
                except Exception:
                    pass

        def cancel(*_):
            if st["done"]:
                return
            st["done"] = True
            close()
            log("已取消框选取词")

        def start(e):
            if st["done"]:
                return
            st.update(x0=e.x, y0=e.y, x1=e.x, y1=e.y, down=True)
            redraw()

        def move(e):
            if not st["down"] or st["done"]:
                return
            st["x1"], st["y1"] = e.x, e.y
            redraw()

        def finish(e):
            if not st["down"] or st["done"]:
                return
            st["down"] = False
            st["x1"], st["y1"] = e.x, e.y
            x0, x1 = sorted((st["x0"], st["x1"]))
            y0, y1 = sorted((st["y0"], st["y1"]))
            if x1 - x0 < 10 or y1 - y0 < 8:
                st.update(x0=0, y0=0, x1=0, y1=0)
                redraw()
                return
            st["done"] = True
            close()
            x0 = max(0, min(sw, x0))
            x1 = max(0, min(sw, x1))
            y0 = max(0, min(sh, y0))
            y1 = max(0, min(sh, y1))
            iw, ih = img.size
            sx = iw / float(max(1, sw))
            sy = ih / float(max(1, sh))
            box = (int(x0 * sx), int(y0 * sy), int(x1 * sx), int(y1 * sy))
            try:
                crop = img.crop(box)
            except Exception as e:
                log("裁剪框选区域失败：%s" % e)
                return
            root.after(60, lambda: start_ocr_job(crop, origin="框选"))

        cv.bind("<Button-1>", start)
        cv.bind("<B1-Motion>", move)
        cv.bind("<ButtonRelease-1>", finish)
        cv.bind("<Button-3>", cancel)
        sel.bind("<Escape>", cancel)
        sel.protocol("WM_DELETE_WINDOW", cancel)
        sel.deiconify()
        sel.lift()
        try:
            sel.update()
            sel.grab_set()
        except Exception:
            pass
        try:
            sel.focus_force()
        except Exception:
            pass

    def init_ocr_ui():
        refresh_ocr_buttons()
        if cfg.get("ocr_visible", True):
            show_ocr_window(silent=True)

    # ---- 全局快捷键
    def register_hotkeys():
        ghk = state.get("hotkeys")
        if ghk is None:
            ghk = GlobalHotkeys(log)
            ghk.start()
            state["hotkeys"] = ghk
        ghk.unbind_all()
        acts = {"listen": toggle_listen, "hide": toggle_overlay, "lock": toggle_lock,
                "ocr": ocr_capture_window, "ocr_pick": ocr_pick_region}
        labels = {"listen": "开启/停止监听", "hide": "显示/隐藏字幕",
                  "lock": "锁定/解锁", "ocr": "屏幕取词（取词窗）",
                  "ocr_pick": "屏幕取词（全屏框选）"}
        hks = cfg.get("hotkeys", {}) or {}
        for key in ("listen", "hide", "lock", "ocr", "ocr_pick"):
            # 老配置没有取词快捷键，缺失时用默认值；明确清空成 "" 的尊重用户选择
            text = hks[key] if key in hks else DEFAULT_CONFIG["hotkeys"].get(key, "")
            if not text:
                continue
            ok, info = ghk.bind(text, lambda f=acts[key]: root.after(0, f))
            if ok:
                log("快捷键 %s → %s" % (info, labels[key]))
            else:
                log("快捷键 %s 注册失败：%s（可在「设置…」里改）" % (text, info))
        refresh_grip()
        refresh_ocr_buttons()

    def open_models():
        """打开模型管理：装/卸识别模型和翻译模型、添加自定义模型。"""
        def before_uninstall():
            # 卸载前先停止监听并释放内存，否则 Windows 上文件被占用删不掉
            if state["pipe"] is not None:
                stop()
                log("已停止监听，便于卸载模型。")
            eng = state.get("engine")
            if eng is not None:
                try:
                    eng.shutdown()
                except Exception:
                    pass
                state["engine"] = None
            try:
                unload_ppocr()      # PP-OCR 的 ONNX 会话会占着模型文件
            except Exception:
                pass

        def changed():
            refresh_model_combo()
            refresh_engine_combo()

        open_model_manager(root, cfg, log, on_change=changed,
                           before_uninstall=before_uninstall,
                           is_running=lambda: state["pipe"] is not None)

    def open_compute():
        """算力窗口：选 CPU / 显卡 / 两者同时，并分配显存、内存、线程。"""
        old = state.get("compute_win")
        if old is not None:
            try:
                if old.winfo_exists():
                    old.deiconify()
                    old.lift()
                    return
            except Exception:
                pass
        c = state["compute"]
        cur = compute_cfg(cfg)
        probes = probe_gpus(refresh=True)
        gpus = probes["gpus"] or []
        gpu = c.gpu(refresh=True) or {}
        total_mb = int(gpu.get("total_mb") or 8192)
        cores = os.cpu_count() or 8

        win = tk.Toplevel(root)
        state["compute_win"] = win
        win.title("算力：CPU / 显卡与资源分配")
        win.geometry("800x880")
        win.minsize(740, 640)
        win.transient(root)
        set_ocr_topmost(False)

        def close():
            state["compute_win"] = None
            set_ocr_topmost(True)
            win.destroy()

        # ---- 当前状态（后台线程去读，别卡界面）
        sf = tk.LabelFrame(win, text="当前状态", padx=8, pady=6)
        sf.pack(fill="x", padx=12, pady=(10, 6))
        status = tk.Label(sf, text="正在读取…", justify="left", anchor="nw",
                          font=("Consolas", 9), fg="#333")
        status.pack(fill="x")

        def refresh_status(force=False):
            def work():
                try:
                    txt = c.describe(refresh=force)
                except Exception as e:
                    txt = "读取算力状态失败：%s" % e

                def show():
                    try:
                        if win.winfo_exists():
                            status.configure(text=txt)
                    except Exception:
                        pass
                try:
                    root.after(0, show)
                except Exception:
                    pass
            threading.Thread(target=work, daemon=True).start()

        # ---- 运算方式
        mf = tk.LabelFrame(win, text="运算方式", padx=8, pady=6)
        mf.pack(fill="x", padx=12, pady=6)
        mode_var = tk.StringVar(value=cur["mode"])
        for i, m in enumerate(COMPUTE_MODES):
            tk.Radiobutton(mf, text=COMPUTE_MODE_LABELS[m], variable=mode_var,
                           value=m, anchor="w").grid(row=i // 2, column=i % 2,
                                                     sticky="w", padx=4, pady=1)
        tk.Label(mf, justify="left", fg="#666", anchor="w", wraplength=700,
                 text="自动：有可用显卡就用，没有就 CPU。\n"
                      "仅 CPU：完全不占显存，适合一边玩大型游戏。\n"
                      "仅显卡：识别、翻译都放显卡，速度最快、显存占用也最大。\n"
                      "同时：识别在显卡、翻译在 CPU 并行；GGUF 翻译改成显卡+CPU 分层推理。"
                 ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))

        # ---- 分阶段指定设备
        stf = tk.LabelFrame(win, text="分阶段指定（默认跟随运算方式）", padx=8, pady=6)
        stf.pack(fill="x", padx=12, pady=6)
        stage_vars = {}
        for r, (key, label) in enumerate(COMPUTE_STAGES):
            tk.Label(stf, text=label).grid(row=r, column=0, sticky="w", padx=4, pady=2)
            v = tk.StringVar(
                value=device_label(cur.get("%s_device" % key, "auto")))
            ttk.Combobox(stf, width=18, state="readonly", textvariable=v,
                         values=[device_label(k) for k in ("auto", "cpu", "gpu")]
                         ).grid(row=r, column=1, sticky="w", padx=6, pady=2)
            stage_vars[key] = v
        tk.Label(stf, justify="left", fg="#666", anchor="w", wraplength=700,
                 text="例：识别选「显卡」、翻译选「CPU」，就是让两边同时干活；\n"
                      "自动检测语种时「语种识别」那点计算很小，放 CPU 更划算。"
                 ).grid(row=len(COMPUTE_STAGES), column=0, columnspan=2,
                        sticky="w", pady=(6, 0))

        # ---- 显卡
        gf = tk.LabelFrame(win, text="显卡", padx=8, pady=6)
        gf.pack(fill="x", padx=12, pady=6)
        gpu_values = ["%d：%s（%d MB）" % (g["index"], g["name"], g["total_mb"])
                      for g in gpus]
        if not gpu_values:
            gpu_values = ["未检测到 NVIDIA 显卡"]
        gpu_cb = ttk.Combobox(gf, width=62, state="readonly", values=gpu_values)
        gpu_cb.grid(row=0, column=0, sticky="w", padx=4, pady=2)
        sel = 0
        for i, g in enumerate(gpus):
            if g["index"] == cur["gpu_index"]:
                sel = i
        gpu_cb.current(sel if gpus else 0)
        BE_LABELS = {"auto": "自动", "cuda": "CUDA", "vulkan": "Vulkan", "cpu": "CPU"}
        BE_BY_LABEL = dict((v, k) for k, v in BE_LABELS.items())

        def be_label(code):
            return tr_text(BE_LABELS.get(code, code))

        def be_from_label(label):
            for code in BE_LABELS:
                if tr_text(BE_LABELS[code]) == label:
                    return code
            return BE_BY_LABEL.get(label, "auto")

        tk.Label(gf, text="GGUF 翻译后端").grid(row=1, column=0, sticky="w",
                                                padx=4, pady=(6, 2))
        be_var = tk.StringVar(value=be_label(cur.get("llama_backend", "auto")))
        ttk.Combobox(gf, width=18, state="readonly", textvariable=be_var,
                     values=[be_label(k) for k in ("auto", "cuda", "vulkan", "cpu")]
                     ).grid(row=1, column=1, sticky="w", padx=6, pady=(6, 2))
        tk.Label(gf, justify="left", fg="#666", anchor="w", wraplength=700,
                 text="显存加速目前走 NVIDIA CUDA；其它显卡可用 Vulkan 跑 GGUF 翻译"
                      "（识别/离线翻译仍用 CPU）。"
                 ).grid(row=2, column=0, columnspan=2, sticky="w", padx=4, pady=(4, 0))

        # ---- 资源分配
        rf = tk.LabelFrame(win, text="资源分配（改完点「应用」）", padx=8, pady=6)
        rf.pack(fill="x", padx=12, pady=6)
        res = {}

        def mb_fmt(v):
            v = int(float(v))
            return tr_text("自动") if v <= 0 else "%d MB" % v

        def thread_fmt(v):
            v = int(float(v))
            return tr_text("自动") if v <= 0 else (tr_text("%d 线程") % v)

        def add_slider(row, label, key, frm, to, step, fmt):
            tk.Label(rf, text=label).grid(row=row, column=0, sticky="w", padx=4, pady=1)
            var = tk.IntVar(value=int(cur.get(key) or 0))
            val = tk.StringVar()
            tk.Scale(rf, from_=frm, to=to, resolution=step, orient="horizontal",
                     variable=var, length=380, showvalue=False,
                     command=lambda v, s=val, f=fmt: s.set(f(v))).grid(
                row=row, column=1, sticky="w", padx=6, pady=1)
            tk.Label(rf, textvariable=val, width=16, anchor="w").grid(
                row=row, column=2, sticky="w")
            val.set(fmt(var.get()))
            res[key] = var
            return var

        add_slider(0, "显存上限", "gpu_mem_limit_mb", 0, total_mb, 256, mb_fmt)
        add_slider(1, "给其它程序留显存", "gpu_keep_free_mb", 0, total_mb, 128, mb_fmt)
        add_slider(2, "预占用显存", "gpu_reserve_mb", 0, total_mb, 128, mb_fmt)
        add_slider(3, "CPU 线程数", "cpu_threads", 0, cores, 1, thread_fmt)
        add_slider(4, "内存上限（超出会提醒）", "ram_limit_mb", 0, 65536, 512, mb_fmt)
        add_slider(5, "预占用内存", "ram_reserve_mb", 0, 16384, 256, mb_fmt)
        parallel_var = tk.BooleanVar(value=bool(cur.get("mt_parallel", True)))
        tk.Checkbutton(rf, text="翻译和识别并行（CPU+显卡 同时用时更快；卡顿时可关掉）",
                       variable=parallel_var, anchor="w").grid(
            row=6, column=0, columnspan=3, sticky="w", padx=4, pady=(4, 0))
        tk.Label(rf, justify="left", fg="#666", anchor="w", wraplength=700,
                 text="显存上限「自动」= 空闲显存 − 给其它程序留的部分；设小可保证游戏不卡。\n"
                      "预占用 = 先占住这段显存/内存，模型加载时会临时让出来，避免被别的程序抢走。\n"
                      "内存上限是软上限：超过只在日志里提醒，不会强行结束进程。"
                 ).grid(row=7, column=0, columnspan=3, sticky="w", padx=4, pady=(6, 0))

        # ---- 按钮
        bt = tk.Frame(win)
        bt.pack(fill="x", padx=12, pady=(2, 4))

        def collect():
            new = dict(cur)
            new["mode"] = mode_var.get()
            for key, _label in COMPUTE_STAGES:
                new["%s_device" % key] = device_from_label(
                    stage_vars[key].get())
            for key, var in res.items():
                new[key] = int(var.get())
            new["mt_parallel"] = bool(parallel_var.get())
            new["llama_backend"] = be_from_label(be_var.get())
            idx = gpu_cb.current()
            new["gpu_index"] = gpus[idx]["index"] if 0 <= idx < len(gpus) else 0
            return new

        def apply(reload_now=True, close_after=False):
            cfg["compute"] = collect()
            save_config(cfg)
            c.bind(cfg, log)
            c.invalidate()
            mode_combo.set(compute_mode_label(cfg["compute"]["mode"]))
            refresh_compute_label()
            log("算力设置已保存：%s" % compute_mode_label(cfg["compute"]["mode"]))
            if reload_now and state["pipe"] is not None:
                log("正在按新的算力设置重新加载模型（字幕会短暂中断）…")
                restart_listening()
            refresh_status(True)
            if close_after:
                close()

        def restore_defaults():
            cfg["compute"] = dict(COMPUTE_DEFAULTS)
            save_config(cfg)
            c.bind(cfg, log)
            c.invalidate()
            mode_combo.set(compute_mode_label("auto"))
            refresh_compute_label()
            log("算力设置已恢复默认（自动 / 不预占用）。")
            close()
            open_compute()

        def download_runtime():
            dl_btn.configure(state="disabled", text="下载中…（进度看主窗口日志）")
            log("开始下载显卡运行库（CUDA 版 llama.cpp + cuBLAS/cuDART，约 715MB，"
                "只需下一次）…")

            def work():
                try:
                    ensure_llama_backend("cuda", log)
                    c.invalidate()
                    log("显卡运行库已就绪：识别（Whisper）、离线翻译（NLLB/Argos）"
                        "和混元MT3 现在都能用显卡。")
                except Exception as e:
                    log("显卡运行库下载失败：%s" % e)
                finally:
                    def back():
                        try:
                            dl_btn.configure(state="normal",
                                             text="下载显卡运行库（约 715MB）")
                        except Exception:
                            pass
                        refresh_status(True)
                    try:
                        root.after(0, back)
                    except Exception:
                        pass
            threading.Thread(target=work, daemon=True).start()

        def test_reserve():
            mb = int(res["gpu_reserve_mb"].get())
            if mb <= 0:
                messagebox.showinfo(
                    "预占用显存", "先把「预占用显存」调到大于 0（例如 512 MB），再点这个按钮。",
                    parent=win)
                return
            ok, msg = c.reserve_vram_now(mb)
            log(("显存预占用成功：" if ok else "显存预占用失败：") + msg)
            refresh_status(True)

        def release_reserve():
            ok, msg = c.release_vram_now()
            log(msg)
            refresh_status(True)

        ttk.Button(bt, text="应用并重载", command=lambda: apply(True)).pack(side="left")
        ttk.Button(bt, text="仅保存", command=lambda: apply(False)).pack(side="left", padx=6)
        ttk.Button(bt, text="恢复默认", command=restore_defaults).pack(side="left")
        ttk.Button(bt, text="关闭", command=close).pack(side="right")
        dl_btn = ttk.Button(bt, text="下载显卡运行库（约 715MB）", command=download_runtime)
        dl_btn.pack(side="right", padx=6)
        ttk.Button(bt, text="释放预占用", command=release_reserve).pack(side="right", padx=6)
        ttk.Button(bt, text="测试预占用", command=test_reserve).pack(side="right", padx=6)

        tk.Label(win, justify="left", fg="#888", wraplength=760,
                 text="提示：改完「应用并重载」后，识别/翻译模型会按新设置重新加载"
                      "（正在监听时会中断一两秒）。显存不够时程序会自动退回 CPU 并在日志里说明原因。"
                 ).pack(fill="x", padx=16, pady=(0, 10))

        # 译文比中文长：按内容自适应窗口大小，别把按钮和说明挤出窗口
        try:
            win.update_idletasks()
            sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
            w = min(max(win.winfo_reqwidth(), 820), sw - 80)
            h = min(max(win.winfo_reqheight(), 640), sh - 110)
            win.geometry("%dx%d" % (w, h))
            win.minsize(min(820, w), 620)
        except Exception:
            pass

        def tick():
            try:
                if not win.winfo_exists():
                    return
            except Exception:
                return
            refresh_status(False)
            win.after(2500, tick)

        refresh_status(True)
        win.after(2500, tick)
        win.protocol("WM_DELETE_WINDOW", close)

    def open_cloud_asr():
        """云端语音识别接口（百炼 Qwen3-ASR-Flash，OpenAI 兼容）。"""
        win = tk.Toplevel(root)
        win.title("云端识别接口（Qwen3-ASR-Flash）")
        win.geometry("1000x340")
        win.minsize(900, 320)
        win.transient(root)
        set_ocr_topmost(False)
        tk.Label(win, text="在「识别模型」里选「云端识别 Qwen3-ASR-Flash」后，声音会发到下面的接口做识别。\n"
                            "地址/模型留空用百炼默认，Key 留空会依次用「语音字幕云端 Key」「共用云端 Key」。",
                 fg="#666", justify="left", wraplength=940).grid(
            row=0, column=0, columnspan=2, sticky="w", padx=12, pady=(10, 8))
        vars_ = {}
        rows = (
            ("cloud_asr_base_url", "接口地址",
             "留空 = https://dashscope.aliyuncs.com/compatible-mode/v1"),
            ("cloud_asr_model", "模型名", "留空 = qwen3-asr-flash"),
            ("cloud_asr_api_key", "API Key", "留空 = 用语音/共用云端 Key"),
        )
        for r, (key, label, hint) in enumerate(rows, start=1):
            tk.Label(win, text=label).grid(row=r, column=0, sticky="w",
                                          padx=12, pady=5)
            frm = tk.Frame(win)
            frm.grid(row=r, column=1, sticky="w", pady=5)
            v = tk.StringVar(value=str(cfg.get(key, "")))
            vars_[key] = v
            e = tk.Entry(frm, textvariable=v, width=50,
                         show="*" if key.endswith("api_key") else None)
            e.pack(side="left")
            tk.Label(frm, text=hint, fg="#999",
                     font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(6, 0))
        tk.Label(win, text="说明：走 OpenAI 兼容的 /chat/completions，音频以 base64 WAV 提交；"
                            "Qwen3-ASR-Flash 单次最长 5 分钟 / base64 后 10MB。\n"
                            "云端识别只出整句，没有「边说边出字」；语音会上传到该服务商，离线需求请选本地模型。",
                 fg="#888", justify="left", wraplength=940).grid(
            row=4, column=0, columnspan=2, sticky="w", padx=12, pady=(8, 4))

        def close():
            try:
                set_ocr_topmost(True)
            except Exception:
                pass
            win.destroy()

        def save():
            for key, v in vars_.items():
                cfg[key] = v.get().strip()
            save_config(cfg)
            try:
                refresh_model_combo()
            except Exception:
                pass
            conf = cloud_asr_conf(cfg)
            if conf["key"]:
                log("云端识别接口已保存：%s（%s）。" % (conf["model"], conf["base"]))
            else:
                log("云端识别接口已保存，但还没填 API Key；云端识别暂时不可用。")
            close()

        bt = tk.Frame(win)
        bt.grid(row=5, column=0, columnspan=2, sticky="e", padx=12, pady=(8, 8))
        ttk.Button(bt, text="取消", command=close).pack(side="right")
        ttk.Button(bt, text="保存", command=save).pack(side="right", padx=8)
        win.protocol("WM_DELETE_WINDOW", close)

    def open_cloud_interfaces():
        """云端接口分配：共用默认 + 语音字幕 / 屏幕取词各自覆盖。"""
        win = tk.Toplevel(root)
        win.title("云端翻译接口（共用 / 语音 / 取词）")
        win.geometry("1000x380")
        win.minsize(900, 340)
        win.transient(root)
        set_ocr_topmost(False)
        tk.Label(win, text="留空 = 沿用「共用」设置。语音字幕和屏幕取词可以各用各的服务商 / 模型 / 密钥；"
                            "只要选的是「云端翻译」就按对应这一列生效。",
                 fg="#666", justify="left", anchor="w", wraplength=940).grid(
            row=0, column=0, columnspan=4, sticky="w", padx=12, pady=(10, 6))
        heads = ("项目", "共用（默认）", "语音字幕", "屏幕取词")
        for c, text in enumerate(heads):
            tk.Label(win, text=text, fg="#333",
                     font=("Microsoft YaHei UI", 9, "bold")).grid(
                row=1, column=c, sticky="w", padx=(12 if c == 0 else 6), pady=(0, 4))
        vars_ = {}
        for r, (key, label, show) in enumerate(
                (("cloud_base_url", "接口地址", None),
                 ("cloud_model", "模型名", None),
                 ("cloud_api_key", "API Key", "*")), start=2):
            tk.Label(win, text=label).grid(row=r, column=0, sticky="w",
                                          padx=12, pady=4)
            for c, prefix in ((1, ""), (2, "voice_"), (3, "ocr_")):
                v = tk.StringVar(value=str(cfg.get(prefix + key, "")))
                e = tk.Entry(win, textvariable=v, width=30 if c == 1 else 26,
                             show=show)
                e.grid(row=r, column=c, sticky="w", padx=6, pady=4)
                vars_[(prefix or "shared", key)] = v
        tk.Label(win, text="例：语音用百炼 qwen-mt-plus，取词用另一个 Key / 另一个兼容接口；"
                            "或者一边云端、一边本地，互不影响。\n"
                            "取词翻译选「跟随语音」时翻译方式跟随语音；取词列填了的云端字段仍然优先，"
                            "清空后才完全沿用语音/共用。",
                 fg="#888", justify="left", anchor="w", wraplength=940).grid(
            row=5, column=0, columnspan=4, sticky="w", padx=12, pady=(6, 4))

        def close():
            try:
                set_ocr_topmost(True)
            except Exception:
                pass
            win.destroy()

        def save():
            for key in ("cloud_base_url", "cloud_model", "cloud_api_key"):
                cfg[key] = vars_[("shared", key)].get().strip()
                cfg["voice_" + key] = vars_[("voice_", key)].get().strip()
                cfg["ocr_" + key] = vars_[("ocr_", key)].get().strip()
            save_config(cfg)
            try:
                refresh_engine_combo()
            except Exception:
                pass
            try:
                refresh_ocr_engine_combo()
            except Exception:
                pass
            try:
                save_config(cfg)
            except Exception:
                pass
            log("云端接口已保存（语音：%s；取词：%s）。"
                % ("专用" if cfg.get("voice_cloud_api_key") else "跟共用",
                   "专用" if cfg.get("ocr_cloud_api_key") else "跟共用"))
            close()

        bt = tk.Frame(win)
        bt.grid(row=6, column=0, columnspan=4, sticky="e", padx=12, pady=(10, 8))
        ttk.Button(bt, text="取消", command=close).pack(side="right")
        ttk.Button(bt, text="保存", command=save).pack(side="right", padx=8)

        # 译文比中文长：按内容自适应宽度，字段和说明别挤出窗口
        try:
            win.update_idletasks()
            sw = win.winfo_screenwidth()
            w = min(max(win.winfo_reqwidth(), 900), sw - 80)
            h = min(max(win.winfo_reqheight(), 340), win.winfo_screenheight() - 110)
            win.geometry("%dx%d" % (w, h))
            win.minsize(min(900, w), 320)
        except Exception:
            pass
        win.protocol("WM_DELETE_WINDOW", close)

    def open_settings():
        """设置窗口：按功能分页，一页一类，左侧名称 / 中间控件 / 最右实时数值。

        旧版把十几个控件和一大段说明排在同一个长列里，找一项要来回扫；现在拆成
        「字幕显示 / 语音识别 / 屏幕取词 / 快捷键 / 云端接口」五页，每页只留
        本类的选项，说明压成每页底部的一两行灰字。字幕外观三项拖动滑杆就
        即时预览，点「取消」会整体还原。
        """
        old_win = state.get("settings_win")
        if old_win is not None:
            try:
                if old_win.winfo_exists():
                    old_win.deiconify()
                    old_win.lift()
                    old_win.focus_force()
                    return
            except Exception:
                pass

        win = tk.Toplevel(root)
        state["settings_win"] = win
        win.title("设置")
        win.transient(root)
        set_ocr_topmost(False)

        FONT = ("Microsoft YaHei UI", 9)
        FONT_B = ("Microsoft YaHei UI", 9, "bold")
        FONT_S = ("Microsoft YaHei UI", 8)
        bg = ttk.Style(win).lookup("TFrame", "background") or "#f0f0f0"

        # 预览项：滑杆一拖就先改 cfg 再应用，取消时按这里存的原值还原
        preview_keys = ("font_size", "overlay_h", "overlay_alpha", "text_alpha")
        orig = dict((k, cfg.get(k)) for k in preview_keys)

        def apply_display():
            """把字幕外观（字号 / 高度 / 两个透明度）按当前 cfg 立即应用。"""
            try:
                apply_sub_fonts()
                apply_text_alpha()
                w_now = ov.winfo_width()
                if w_now > 20:          # 字幕窗被收起时宽度是 1，别把窗口压扁
                    size_layers(w_now, int(cfg.get("overlay_h", 260)))
                apply_panel_alpha()
                refresh_backdrop_now(force=True)
            except Exception:
                pass

        def restore_orig():
            for k, v in orig.items():
                cfg[k] = v
            apply_display()

        # ---- 顶部一句总说明（不再每项后面挂一长串）
        tk.Label(win, text="字幕外观拖动时即时预览；所有改动点「保存」才写入，"
                           "点「取消」或 Esc 全部还原。",
                 font=FONT_S, fg="#6b7280", bg=bg, anchor="w").pack(
            fill="x", padx=18, pady=(12, 6))

        # ---- 底部按钮条（先 pack，保证窗口再小也不会被内容挤没）
        bottom = tk.Frame(win, bg=bg)
        bottom.pack(side="bottom", fill="x", padx=18, pady=(8, 12))
        ttk.Separator(win, orient="horizontal").pack(side="bottom", fill="x",
                                                    padx=14, pady=(0, 2))

        nb = ttk.Notebook(win)
        nb.pack(fill="both", expand=True, padx=14, pady=(0, 2))

        def new_tab(title):
            frm = tk.Frame(nb, bg=bg, padx=20, pady=16)
            nb.add(frm, text=title)
            frm.columnconfigure(1, weight=1)
            return frm

        def add_section(parent, row, text, span=3):
            """分组小标题 + 细分隔线，代替一层层的 LabelFrame 边框。"""
            bar = tk.Frame(parent, bg=bg)
            bar.grid(row=row, column=0, columnspan=span, sticky="ew",
                     pady=(2 if row == 0 else 14, 2))
            bar.columnconfigure(1, weight=1)
            tk.Label(bar, text=text, font=FONT_B, fg="#4a4f57", bg=bg).grid(
                row=0, column=0, sticky="w")
            ttk.Separator(bar, orient="horizontal").grid(
                row=0, column=1, sticky="ew", padx=(10, 0))
            return row + 1

        def add_hint(parent, row, text, span=3):
            tk.Label(parent, text=text, font=FONT_S, fg="#6b7280", bg=bg,
                     justify="left", anchor="w", wraplength=560).grid(
                row=row, column=0, columnspan=span, sticky="w", pady=(5, 2))
            return row + 1

        def add_label(parent, row, text, width=12):
            tk.Label(parent, text=text, font=FONT, fg="#2b2f36", bg=bg,
                     anchor="w", width=width).grid(row=row, column=0,
                                                   sticky="w", pady=5)
            return row

        slider_refreshers = []

        def snap(var, lo, hi, step):
            """把滑杆的连续值按步长取整：步长 >=1 返回 int，透明度保留两位小数。

            ttk.Scale 没有 -resolution，只能自己按步长归整；好处是外观是系统原生
            的细轨道 + 蓝色滑块，比 tk.Scale 那个灰方块清楚得多。
            """
            v = max(lo, min(hi, float(var.get())))
            v = lo + round((v - lo) / step) * step
            if step >= 1:
                return int(round(v))
            return round(v, 2)

        def add_slider(parent, row, label, var, lo, hi, step, fmt, on_change=None,
                       note=None):
            """一行滑杆：名称 | 滑杆 | 实时数值。数值单独一列，免得靠猜。

            note 是跟在数值右边的红字提醒（太长会自动折行），标「这个值别乱调」。
            """
            add_label(parent, row, label)
            value = tk.Label(parent, text=fmt(snap(var, lo, hi, step)), font=FONT,
                             fg="#1a73e8", bg=bg, width=9, anchor="w")
            value.grid(row=row, column=2, sticky="w", padx=(2, 0))

            def refresh():
                value.configure(text=fmt(snap(var, lo, hi, step)))

            def changed(_v=None):
                refresh()
                if on_change is not None:
                    on_change()

            slider_refreshers.append(refresh)
            ttk.Scale(parent, from_=lo, to=hi, orient="horizontal", variable=var,
                      length=360, command=changed).grid(
                row=row, column=1, sticky="w", padx=(8, 8), pady=6)
            if note:
                # 提醒单独占一列（不跟数值挤在一起）：窗口拉宽时它跟着数值走，
                # 不会被滑杆顶到别处
                tk.Label(parent, text=note, font=FONT_S, fg="#c5221f", bg=bg,
                         anchor="w", justify="left", wraplength=170).grid(
                    row=row, column=3, sticky="w", padx=(10, 0))
            return row + 1

        # ================================================== 界面语言
        tab_ui = new_tab("界面")
        row = 0
        row = add_section(tab_ui, row, "界面语言")
        ui_choices = ui_language_choices()
        UI_CODE_BY_LABEL = dict((label, code) for code, label in ui_choices)
        UI_LABEL_BY_CODE = dict((code, label) for code, label in ui_choices)
        cur_ui = str(cfg.get("ui_lang") or UI_LANG_AUTO)
        ui_lang_var = tk.StringVar(
            value=UI_LABEL_BY_CODE.get(normalize_lang_code(cur_ui) or cur_ui,
                                       ui_choices[0][1]))
        add_label(tab_ui, row, "语言")
        ui_combo = ttk.Combobox(tab_ui, width=34, state="readonly",
                                textvariable=ui_lang_var,
                                values=[label for _code, label in ui_choices])
        ui_combo.grid(row=row, column=1, columnspan=2, sticky="w",
                      padx=(8, 0), pady=4)
        row += 1
        ui_info_lbl = tk.Label(tab_ui, text="", font=FONT_S, fg="#6b7280",
                               bg=bg, anchor="w", justify="left", wraplength=560)
        ui_info_lbl.grid(row=row, column=0, columnspan=3, sticky="w", pady=(2, 0))
        row += 1

        def refresh_ui_info(*_a):
            code = UI_CODE_BY_LABEL.get(ui_lang_var.get(), UI_LANG_AUTO)
            ui_info_lbl.configure(text=i18n_locale_hint(code))
        ui_combo.bind("<<ComboboxSelected>>", refresh_ui_info)
        refresh_ui_info()

        row = add_hint(tab_ui, row,
                       "「跟随系统」按 Windows 的显示语言自动选；这里只改本程序的界面，"
                       "不影响识别、翻译用的语种。\n"
                       "保存后界面会用新语言重建一次（正在监听会先停止）。语言包在 "
                       "locales 目录里，没翻到的条目自动回退英文。")
        ui_dir_row = tk.Frame(tab_ui, bg=bg)
        ui_dir_row.grid(row=row, column=0, columnspan=3, sticky="w", pady=(6, 0))
        ttk.Button(ui_dir_row, text="打开语言包目录",
                   command=lambda: open_locale_dir()).pack(side="left")
        row += 1

        # ================================================== 字幕显示
        tab_sub = new_tab("字幕显示")
        font_var = tk.DoubleVar(value=float(cfg.get("font_size", 20)))
        oh_var = tk.DoubleVar(value=float(cfg.get("overlay_h", 260)))
        oa_var = tk.DoubleVar(value=float(cfg.get("overlay_alpha", 0.92)))
        ta_var = tk.DoubleVar(value=float(cfg.get("text_alpha", 1.0)))
        hl_var = tk.DoubleVar(value=float(cfg.get("history_limit", 500)))

        def preview_font():
            cfg["font_size"] = snap(font_var, 12, 40, 1)
            try:
                apply_sub_fonts()
            except Exception:
                pass

        def preview_size():
            cfg["overlay_h"] = snap(oh_var, 100, 800, 10)
            try:
                w_now = ov.winfo_width()
                if w_now > 20:      # 收起状态宽度是 1，等重新显示时再按新高度排
                    size_layers(w_now, int(cfg["overlay_h"]))
                    refresh_backdrop_now(force=True)
            except Exception:
                pass

        def preview_panel():
            cfg["overlay_alpha"] = snap(oa_var, 0.0, 1.0, 0.01)
            try:
                apply_panel_alpha()
            except Exception:
                pass

        def preview_text():
            cfg["text_alpha"] = snap(ta_var, 0.2, 1.0, 0.01)
            try:
                apply_text_alpha()
            except Exception:
                pass

        row = 0
        row = add_section(tab_sub, row, "文字")
        row = add_slider(tab_sub, row, "字幕字号", font_var, 12, 40, 1,
                         lambda v: "%d px" % v, preview_font)
        row = add_hint(tab_sub, row,
                       "只影响字幕窗：译文、原文和黑边一起缩放，主界面不受影响。")
        row = add_section(tab_sub, row, "字幕窗外观")
        row = add_slider(tab_sub, row, "窗口高度", oh_var, 100, 800, 10,
                         lambda v: "%d px" % v, preview_size)
        row = add_slider(tab_sub, row, "底板透明度", oa_var, 0.0, 1.0, 0.01,
                         lambda v: "%.2f" % v, preview_panel,
                         note="不建议为0，否则会有\n滚轮无法上下滑动的bug")
        row = add_slider(tab_sub, row, "文字透明度", ta_var, 0.2, 1.0, 0.01,
                         lambda v: "%.2f" % v, preview_text)
        row = add_hint(tab_sub, row,
                       "两个透明度互不影响：底板越接近 0 越透明，想要几乎全透明用 0.01"
                       "（别用 0.00）；"
                       "文字拖到 1.00 时底板再透明，字也是实心的。\n"
                       "字幕窗的宽度和位置直接在屏幕上拖（右下角 ◢ 改大小），程序会自动记住。")
        row = add_section(tab_sub, row, "历史记录")
        row = add_slider(tab_sub, row, "保留条数", hl_var, 50, 3000, 50,
                         lambda v: "%d 条" % v)
        row = add_hint(tab_sub, row,
                       "超出后自动丢掉最老的；往上滚回看历史时不会自动跳到最新。")

        # ================================================== 语音识别
        tab_audio = new_tab("语音识别")
        lid_var = tk.BooleanVar(value=bool(cfg.get("lid", True)))
        sens_var = tk.DoubleVar(value=float(cfg.get("sensitivity", 2.5)))
        row = 0
        row = add_section(tab_audio, row, "人声判定")
        row = add_slider(tab_audio, row, "灵敏度", sens_var, 1.2, 6.0, 0.1,
                         lambda v: "%.1f" % v)
        row = add_hint(tab_audio, row,
                       "数字越大越不容易把背景音乐、枪声当成人声；听不清台词就往小调。\n"
                       "字幕窗右下角有实时电平：显示「说话中」却没字幕，多半是灵敏度调得太高。")
        row = add_section(tab_audio, row, "语种检测")
        tk.Checkbutton(tab_audio, text="自动检测语种时使用 VoxLingua107（更准）",
                       variable=lid_var, font=FONT, fg="#2b2f36", bg=bg,
                       activebackground=bg, anchor="w", bd=0,
                       highlightthickness=0).grid(
            row=row, column=0, columnspan=3, sticky="w", pady=(4, 0))
        row += 1
        row = add_hint(tab_audio, row,
                       "首次启用要下载约 83MB；关掉后改用轻量判定，省下载，但相近语种偶尔会认错。\n"
                       "识别模型、原文语种、译文语言在主界面顶部选择，不在这里重复放。")
        row = add_section(tab_audio, row, "出字方式")
        preview_var = tk.BooleanVar(value=bool(cfg.get("preview", True)))
        tk.Checkbutton(tab_audio, text="边说边出字（说话过程中先显示预览行）",
                       variable=preview_var, font=FONT, fg="#2b2f36", bg=bg,
                       activebackground=bg, anchor="w", bd=0,
                       highlightthickness=0).grid(
            row=row, column=0, columnspan=3, sticky="w", pady=(4, 0))
        row += 1
        row = add_hint(tab_audio, row,
                       "更跟手，但更占 CPU；云端识别只出整句，勾了也要等整句回来才出字。")

        # ================================================== 屏幕取词
        tab_ocr = new_tab("屏幕取词")
        ocr_engine_var = tk.StringVar(
            value=ocr_backend_label(cfg.get("ocr_engine", "ppocr")))
        ocr_lang_var = tk.StringVar(
            value=ocr_lang_label(cfg.get("ocr_lang", "auto")))
        row = 0
        row = add_section(tab_ocr, row, "取词引擎")
        add_label(tab_ocr, row, "引擎")
        ttk.Combobox(tab_ocr, width=34, state="readonly",
                     textvariable=ocr_engine_var,
                     values=[tr_text(label) for _code, label in OCR_BACKEND_OPTIONS]).grid(
            row=row, column=1, columnspan=2, sticky="w", padx=(8, 0), pady=4)
        row += 1
        row = add_hint(tab_ocr, row,
                       "PP-OCRv5：本地模型（约 22MB，只下一次），中英日共用一个，"
                       "对游戏字体、小字号更准。\n"
                       "Windows 自带：免下载但准确率低一些，PP-OCR 出问题时拿来应急。")
        row = add_section(tab_ocr, row, "识别语种")
        add_label(tab_ocr, row, "语种")
        ttk.Combobox(tab_ocr, width=26, state="readonly",
                     textvariable=ocr_lang_var,
                     values=[tr_text(label) for _code, label in OCR_LANG_OPTIONS]).grid(
            row=row, column=1, columnspan=2, sticky="w", padx=(8, 0), pady=4)
        row += 1
        row = add_hint(tab_ocr, row,
                       "只对 Windows 自带 OCR 生效；PP-OCRv5 会自己分辨中 / 日 / 英。")
        row = add_section(tab_ocr, row, "取词翻译")
        ocr_mt_lbl = tk.Label(tab_ocr, text="", font=FONT, fg="#2b2f36", bg=bg,
                              anchor="w", justify="left")
        ocr_mt_lbl.grid(row=row, column=0, columnspan=3, sticky="w", pady=(4, 0))
        row += 1
        row = add_hint(tab_ocr, row,
                       "取词走哪条翻译链路，在主界面「取词翻译」里选（可以跟随语音）；"
                       "云端地址和密钥到「云端接口」页填。")

        def refresh_ocr_mt_label():
            try:
                ocr_mt_lbl.configure(text="当前取词翻译：%s" % engine_label_for(cfg, "ocr"))
            except Exception:
                pass

        # ================================================== 快捷键
        tab_hk = new_tab("快捷键")
        tab_hk.columnconfigure(1, weight=0)     # 这一页不要弹簧列，按钮紧跟状态
        hk_labels = {"listen": "开启/停止监听", "hide": "显示/隐藏字幕",
                     "lock": "锁定/解锁", "ocr": "屏幕取词（取词窗）",
                     "ocr_pick": "屏幕取词（全屏框选）"}
        hk_order = ("listen", "hide", "lock", "ocr", "ocr_pick")
        cur_hks = cfg.get("hotkeys", {}) or {}
        hk_vars = {}
        hk_status = {}
        checks = {}
        recording = {"key": None}
        recorder = {"obj": None}

        row = 0
        row = add_section(tab_hk, row, "全局快捷键（游戏里也能按）", span=5)
        row = add_hint(tab_hk, row,
                       "点「录制」后直接按下组合键；需含 Ctrl / Alt / Shift / Win 之一。"
                       "留空表示该功能不设快捷键，各功能不能重复。", span=5)
        for col, text in ((0, "功能"), (1, "按键"), (2, "状态")):
            tk.Label(tab_hk, text=text, font=FONT_S, fg="#9aa0a8", bg=bg,
                     anchor="w").grid(row=row, column=col, sticky="w",
                                      padx=(10 if col == 1 else 0, 0),
                                      pady=(8, 2))
        row += 1

        def finish_record(text, key):
            hk_vars[key].set(text)
            recording["key"] = None
            checks[key]()
            try:
                win.focus_set()
            except Exception:
                pass

        def got_combo(mods, vk):
            """钩子线程回调：切回界面线程更新。"""
            key = recording["key"]
            if not key:
                return

            def apply():
                if mods == 0:
                    hk_status[key].configure(text="需搭配 Ctrl/Alt/Shift/Win",
                                             fg="#c5221f")
                    recording["key"] = None
                    return
                finish_record(format_hotkey(mods, vk), key)
            root.after(0, apply)

        def ensure_recorder():
            if recorder["obj"] is None:
                rec = KeyRecorder(got_combo, log)
                if rec.start():
                    recorder["obj"] = rec
                else:
                    return None
            return recorder["obj"]

        def on_record_key(ev):
            """兜底：钩子不可用时用界面事件。"""
            key = recording["key"]
            if not key or recorder["obj"] is not None:
                return None
            vk = vk_from_event(ev)
            if vk is None:
                return "break"
            mods = modifiers_from_event(ev)
            if mods == 0:
                hk_status[key].configure(text="需搭配 Ctrl/Alt/Shift/Win",
                                         fg="#c5221f")
                return "break"
            finish_record(format_hotkey(mods, vk), key)
            return "break"

        win.bind("<KeyPress>", on_record_key)

        for key in hk_order:
            tk.Label(tab_hk, text=hk_labels[key], font=FONT, fg="#2b2f36", bg=bg,
                     anchor="w").grid(row=row, column=0, sticky="w", pady=3)
            # 老配置缺取词快捷键时显示默认值，保存后写进 config
            default_hk = cur_hks[key] if key in cur_hks else DEFAULT_CONFIG["hotkeys"].get(key, "")
            v = tk.StringVar(value=default_hk)
            hk_vars[key] = v
            ent = ttk.Entry(tab_hk, textvariable=v, width=18, font=FONT)
            ent.grid(row=row, column=1, sticky="w", padx=(10, 12), pady=3)
            st = tk.Label(tab_hk, text="", font=FONT_S, fg="#6b7280", bg=bg,
                          width=6, anchor="w")
            st.grid(row=row, column=2, sticky="w", pady=3)
            hk_status[key] = st

            def make_record(k=key):
                def record():
                    recording["key"] = k
                    hk_status[k].configure(text="请按下组合键…", fg="#1a73e8")
                    rec = ensure_recorder()
                    if rec is not None:
                        rec.begin()
                    else:
                        win.focus_set()
                return record

            def make_check(k=key, var=v, label=st):
                def check(_evt=None):
                    t = var.get().strip()
                    if not t:
                        label.configure(text="未设置（该功能无快捷键）", fg="#6b7280")
                        return
                    dup = [kk for kk in hk_vars
                           if kk != k and hk_vars[kk].get().strip().upper() == t.upper()]
                    if dup:
                        label.configure(text="与「%s」重复" % hk_labels[dup[0]],
                                        fg="#c5221f")
                        return
                    # 自己已注册的键要先让开，否则会误报"被占用"
                    ghk = state.get("hotkeys")
                    if ghk:
                        ghk.unbind_all()
                    ok_, msg = hotkey_available(t)
                    if ok_:
                        label.configure(text="可用", fg="#137333")
                    else:
                        label.configure(text=msg, fg="#c5221f")
                return check

            check = make_check()
            checks[key] = check
            ent.bind("<FocusOut>", check)
            ent.bind("<Return>", check)
            ttk.Button(tab_hk, text="录制", width=5, command=make_record()).grid(
                row=row, column=3, sticky="w", padx=(4, 0), pady=3)
            ttk.Button(tab_hk, text="清除", width=5,
                       command=lambda var=v, c=check: (var.set(""), c())).grid(
                row=row, column=4, sticky="w", padx=(4, 0), pady=3)
            row += 1

        # 所有行都建好后再统一校验，避免相互引用未就绪
        for key in hk_order:
            checks[key]()

        def reset_hotkeys():
            for k in hk_order:
                hk_vars[k].set(DEFAULT_CONFIG["hotkeys"].get(k, ""))
            for k in hk_order:
                checks[k]()

        ttk.Button(tab_hk, text="快捷键恢复默认", command=reset_hotkeys).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(12, 0))

        # ================================================== 云端接口
        tab_cloud = new_tab("云端接口")
        row = 0
        row = add_section(tab_cloud, row, "云端翻译接口（共用 / 语音 / 取词）")
        tr_row = tk.Frame(tab_cloud, bg=bg)
        tr_row.grid(row=row, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Button(tr_row, text="云端接口分配…",
                   command=lambda: open_cloud_interfaces()).pack(side="left")
        tr_lbl = tk.Label(tr_row, text="", font=FONT_S, fg="#6b7280", bg=bg,
                          anchor="w")
        tr_lbl.pack(side="left", padx=(12, 0))
        row += 1
        row = add_hint(tab_cloud, row,
                       "留空 = 沿用「共用」。语音字幕和屏幕取词可以各用各的服务商、模型和密钥，"
                       "两边互不影响。\n"
                       "只有翻译方式选「云端」时才用到这里；离线翻译不需要密钥。")
        row = add_section(tab_cloud, row, "云端语音识别（Qwen3-ASR-Flash）")
        asr_row = tk.Frame(tab_cloud, bg=bg)
        asr_row.grid(row=row, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Button(asr_row, text="填写识别接口…",
                   command=lambda: open_cloud_asr()).pack(side="left")
        asr_lbl = tk.Label(asr_row, text="", font=FONT_S, fg="#6b7280", bg=bg,
                           anchor="w")
        asr_lbl.pack(side="left", padx=(12, 0))
        row += 1
        row = add_hint(tab_cloud, row,
                       "识别模型选「云端识别 Qwen3-ASR-Flash」后才用这里；地址 / 模型留空用百炼默认。\n"
                       "云端识别只出整句，没有边说边出字；语音会上传到该服务商，"
                       "需要全离线请用本地识别模型。")

        # ================================================== 工具
        tab_tools = new_tab("工具")
        row = 0
        row = add_section(tab_tools, row, "模型")
        models_row = tk.Frame(tab_tools, bg=bg)
        models_row.grid(row=row, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Button(models_row, text="模型管理…",
                   command=lambda: open_models()).pack(side="left")
        row += 1
        row = add_hint(tab_tools, row,
                       "装 / 卸识别模型、翻译模型和辅助模型，也能添加自己的 GGUF。\n"
                       "主界面「识别模型」只列已装好的；卸载是真删文件，想再用要在这里重新安装。")
        row = add_section(tab_tools, row, "算力")
        compute_row = tk.Frame(tab_tools, bg=bg)
        compute_row.grid(row=row, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Button(compute_row, text="算力分配…",
                   command=lambda: open_compute()).pack(side="left")
        row += 1
        row = add_hint(tab_tools, row,
                       "细调 CPU / 显卡分工、显存与内存上限、预占用、线程数，以及下载显卡运行库。\n"
                       "主界面「运算方式」只是这几档的快捷切换。")
        row = add_section(tab_tools, row, "诊断")
        diag_row = tk.Frame(tab_tools, bg=bg)
        diag_row.grid(row=row, column=0, columnspan=3, sticky="w", pady=(4, 0))
        probe_tool = ttk.Button(diag_row, text="检测声音通道…")
        probe_tool.configure(command=lambda: do_probe(probe_tool))
        probe_tool.pack(side="left")
        cloud_tool = ttk.Button(diag_row, text="测试云端翻译…")
        cloud_tool.configure(command=lambda: do_test_cloud(cloud_tool))
        cloud_tool.pack(side="left", padx=(8, 0))
        row += 1
        row = add_hint(tab_tools, row,
                       "「检测声音通道」逐个试听约 2 秒，并自动切到有声音的那个；\n"
                       "「测试云端翻译」用一句测试英文验证语音字幕的云端接口是否可用。")

        def key_state(prefix):
            return "专用" if str(cfg.get(prefix + "cloud_api_key") or "").strip() else "跟共用"

        def refresh_cloud_labels():
            try:
                asr = cloud_asr_conf(cfg)
                tr_lbl.configure(text="共用 Key %s ｜ 语音 %s ｜ 取词 %s" % (
                    "已填" if str(cfg.get("cloud_api_key") or "").strip() else "未填",
                    key_state("voice_"), key_state("ocr_")))
                asr_lbl.configure(text="%s ｜ Key %s" % (
                    asr["model"],
                    tr_text("已填") if asr["key"] else tr_text("未填")))
            except Exception:
                pass

        def refresh_status():
            refresh_ocr_mt_label()
            refresh_cloud_labels()

        refresh_status()

        # 译文比中文长：按每列最长的名称重设标签宽度，长词不会被切掉
        for _tab in (tab_ui, tab_sub, tab_audio, tab_ocr, tab_hk,
                     tab_cloud, tab_tools):
            align_form_labels(_tab, (0,), base=12)

        # ================================================== 保存 / 取消
        def stop_recorder():
            recording["key"] = None
            rec = recorder["obj"]
            if rec is not None:
                try:
                    rec.stop()
                except Exception:
                    pass
                recorder["obj"] = None

        def finish_close():
            state["settings_win"] = None
            try:
                set_ocr_topmost(True)
            except Exception:
                pass
            win.destroy()

        def reset_all():
            if not messagebox.askyesno(
                    "恢复默认值",
                    "把字幕、识别、取词和快捷键恢复成出厂默认？\n"
                    "云端接口里的地址和密钥不会动；点「保存」才写入。",
                    parent=win):
                return
            font_var.set(DEFAULT_CONFIG["font_size"])
            oh_var.set(DEFAULT_CONFIG["overlay_h"])
            oa_var.set(DEFAULT_CONFIG["overlay_alpha"])
            ta_var.set(DEFAULT_CONFIG["text_alpha"])
            hl_var.set(DEFAULT_CONFIG["history_limit"])
            sens_var.set(DEFAULT_CONFIG["sensitivity"])
            lid_var.set(bool(DEFAULT_CONFIG["lid"]))
            preview_var.set(bool(DEFAULT_CONFIG["preview"]))
            ocr_engine_var.set(ocr_backend_label(DEFAULT_CONFIG["ocr_engine"]))
            ocr_lang_var.set(ocr_lang_label(DEFAULT_CONFIG["ocr_lang"]))
            reset_hotkeys()
            preview_font()
            preview_size()
            preview_panel()
            preview_text()
            for refresh in slider_refreshers:
                refresh()

        def cancel():
            # 校验过程可能临时注销了快捷键，取消时必须恢复；预览也要还原
            stop_recorder()
            restore_orig()
            register_hotkeys()
            finish_close()

        def ok():
            new_hks = {}
            for k, v in hk_vars.items():
                t = v.get().strip()
                if t:
                    try:
                        m, key_code = parse_hotkey(t)
                        new_hks[k] = format_hotkey(m, key_code)
                    except ValueError as e:
                        messagebox.showerror("快捷键无效", "%s：%s" % (hk_labels[k], e),
                                             parent=win)
                        return
                else:
                    new_hks[k] = ""      # 明确清空：存成空串，下次启动不会补回默认值
            vals = [x.upper() for x in new_hks.values() if x]
            if len(vals) != len(set(vals)):
                messagebox.showerror("快捷键重复", "各功能不能使用相同的快捷键。",
                                     parent=win)
                return
            cfg["lid"] = bool(lid_var.get())
            cfg["preview"] = bool(preview_var.get())
            cfg["sensitivity"] = round(float(snap(sens_var, 1.2, 6.0, 0.1)), 1)
            cfg["font_size"] = snap(font_var, 12, 40, 1)
            cfg["overlay_h"] = snap(oh_var, 100, 800, 10)
            cfg["overlay_alpha"] = snap(oa_var, 0.0, 1.0, 0.01)
            cfg["text_alpha"] = snap(ta_var, 0.2, 1.0, 0.01)
            cfg["history_limit"] = snap(hl_var, 50, 3000, 50)
            cfg["ocr_lang"] = ocr_lang_from_label(ocr_lang_var.get())
            cfg["ocr_engine"] = ocr_backend_from_label(ocr_engine_var.get())
            cfg["hotkeys"] = new_hks
            new_ui_lang = UI_CODE_BY_LABEL.get(ui_lang_var.get(), UI_LANG_AUTO)
            ui_lang_changed = new_ui_lang != (cfg.get("ui_lang") or UI_LANG_AUTO)
            cfg["ui_lang"] = new_ui_lang
            apply_sub_fonts()
            apply_text_alpha()
            w_now = ov.winfo_width()
            if w_now > 20:          # 字幕窗收起时宽度是 1，别把窗口压扁
                size_layers(w_now, int(cfg["overlay_h"]))
            apply_panel_alpha()
            refresh_backdrop_now(force=True)
            save_config(cfg)
            if state["engine"]:
                state["engine"].cfg = cfg
            # 刚切到 PP-OCR 就顺手后台下载模型，免得第一次取词干等
            if cfg["ocr_engine"] in ("ppocr", "auto") and not ppocr_ready():
                log("正在后台下载 PP-OCRv5 取词模型（约 22MB）…")

                def _warm():
                    try:
                        ensure_ppocr(log)
                    except Exception as e:
                        log("PP-OCRv5 模型下载失败：%s" % e)
                threading.Thread(target=_warm, daemon=True).start()
            elif cfg["ocr_engine"] == "windows":
                unload_ppocr()      # 切回 Windows OCR 就把本地模型会话让出来
            stop_recorder()
            register_hotkeys()
            refresh_hints()         # 快捷键改了，字幕下方那行速查也要跟着变
            refresh_ocr_buttons()
            finish_close()
            log("设置已保存")
            if ui_lang_changed:
                # 换界面语言要重建整套控件；正在监听会先停下（配置已经存好了）
                log("界面语言已切换，正在用新语言重建界面…")
                restart_ui()

        def on_escape(_evt=None):
            # 正在录制时第一下 Esc 只取消录制，再按一下才关窗口
            if recording["key"] is not None:
                k = recording["key"]
                stop_recorder()
                try:
                    hk_status[k].configure(text="已取消录制", fg="#6b7280")
                except Exception:
                    pass
                return "break"
            cancel()
            return "break"

        def on_save(_evt=None):
            ok()
            return "break"

        # 切页时取消半途的录制，避免在别的页按组合键被录进去
        def on_tab_change(_evt=None):
            if recording["key"]:
                k = recording["key"]
                recording["key"] = None
                try:
                    hk_status[k].configure(text="已取消录制", fg="#6b7280")
                except Exception:
                    pass
            refresh_status()

        nb.bind("<<NotebookTabChanged>>", on_tab_change)
        win.bind("<Escape>", on_escape)
        win.bind("<Control-s>", on_save)
        # 从云端接口子窗口回来时刷新一下状态文字
        win.bind("<FocusIn>", lambda _e: refresh_cloud_labels())

        ttk.Button(bottom, text="恢复默认值", command=reset_all).pack(side="left")
        save_btn = ttk.Button(bottom, text="保存", width=10, command=ok)
        save_btn.pack(side="right")
        ttk.Button(bottom, text="取消", width=10, command=cancel).pack(
            side="right", padx=(0, 8))
        win.protocol("WM_DELETE_WINDOW", cancel)

        # 按实际内容算大小并居中到主窗口，内容不足一屏时也不会顶出屏幕
        try:
            win.update_idletasks()
            req_w = max(win.winfo_reqwidth(), 600)
            req_h = win.winfo_reqheight()
            sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
            w = min(req_w, sw - 80)
            h = min(req_h, sh - 120)
            try:
                root.update_idletasks()
                rx, ry = root.winfo_rootx(), root.winfo_rooty()
                rw, rh = root.winfo_width(), root.winfo_height()
            except Exception:
                rx = ry = rw = rh = 0
            x = rx + (rw - w) // 2 if rw else (sw - w) // 2
            y = ry + (rh - h) // 2 if rh else (sh - h) // 3
            x = max(0, min(x, sw - w))
            y = max(0, min(y, sh - h))
            # 字幕窗是 Win32 置顶层，默认又贴在屏幕下方：会盖住设置窗口就往上让一格，
            # 免得底部的保存 / 取消按钮被字幕挡住。
            try:
                ox, oy = ov.winfo_rootx(), ov.winfo_rooty()
                ow, oh = ov.winfo_width(), ov.winfo_height()
                if (x < ox + ow and x + w > ox and y < oy + oh and y + h > oy):
                    ny = oy - h - 16
                    if ny >= 0:
                        y = ny
            except Exception:
                pass
            win.geometry("%dx%d+%d+%d" % (w, h, x, y))
            win.minsize(min(req_w, sw - 80), min(req_h, sh - 120))
        except Exception:
            win.geometry("700x560")
        try:
            win.lift()
            save_btn.focus_set()
        except Exception:
            pass

    def on_close():
        state["closing"] = True
        try:
            if state["pipe"]:
                state["pipe"].stop()
        except Exception:
            pass
        try:
            if state.get("engine"):
                state["engine"].shutdown()
        except Exception:
            pass
        try:
            oe = state.get("ocr_mt_engine")
            if oe is not None and oe is not state.get("engine"):
                oe.shutdown()
        except Exception:
            pass
        try:
            if state.get("ocr_pick_win") is not None:
                state["ocr_pick_win"].destroy()
        except Exception:
            pass
        try:
            if state.get("hotkeys"):
                state["hotkeys"].stop()
        except Exception:
            pass
        try:
            outline.destroy()
        except Exception:
            pass
        try:
            state["compute"].stop_monitor()     # 重建界面时别把旧监控线程留下来
        except Exception:
            pass
        save_overlay_pos()
        save_ocr_geometry()
        root.destroy()

    def restart_ui():
        """按新配置重建整个界面（切界面语言用）。

        走正常退出流程收尾（停监听、关引擎、注销快捷键、存窗口位置），
        然后让外层循环再调一次 run_gui()——比在运行中逐控件改文案稳。
        """
        state["ui_restart"] = True
        try:
            on_close()
        except Exception:
            try:
                root.destroy()
            except Exception:
                pass

    root.protocol("WM_DELETE_WINDOW", on_close)

    log("准备就绪。选择声音来源后点“开始监听”。")
    log("「设置… → 工具」里可以安装/卸载识别模型和翻译模型，也能添加自己的模型。")
    log("通道建议：本机实测只有“耳机 (Realtek)”回环有声音；不确定时到「设置… → 工具」里点「检测声音通道…」。")
    log("字幕窗：译文会保留成历史，滚轮可往上回看；往上滚时暂停自动跟随，点「最新」回到实时。")
    log("字幕窗透明度现在是真透明：底板调低能直接看到游戏；文字透明度是独立一层，"
        "调到 1.0 时底板再透明文字也是实心白字。")
    log("锁定后字幕窗鼠标穿透，不再干扰游戏操作；此时只能用快捷键解锁。")
    log("屏幕取词：把黄色取词框对准游戏文字，按 %s 取词；按 %s 可在全屏拉框。"
        "结果以黄色【屏幕】标记进字幕，和语音字幕分开。"
        % (hk_text("ocr"), hk_text("ocr_pick")))
    _ocr_eng = str(cfg.get("ocr_engine") or "ppocr").lower()
    log("屏幕取词引擎：%s" % tr_text(OCR_BACKEND_LABELS.get(
        _ocr_eng, OCR_BACKEND_LABELS["auto"])))
    if not ocr_backend_ready(_ocr_eng):
        log("注意：当前取词引擎不可用（PP-OCR 需要 onnxruntime/Pillow；"
            "Windows OCR 需要 Windows PowerShell 5.1）。")
    elif _ocr_eng in ("ppocr", "auto") and not ppocr_ready():
        log("PP-OCRv5 取词模型还没下载，正在后台下载（约 22MB，只下一次）…")

        def _warm_ppocr():
            try:
                ensure_ppocr(log)
            except Exception as e:
                log("PP-OCRv5 模型下载失败：%s（可在「设置…」改用 Windows OCR）" % e)
        threading.Thread(target=_warm_ppocr, daemon=True).start()
    if not cfg.get("cloud_api_key"):
        log("当前使用离线翻译，无需密钥；如需更自然的中文可在“设置…”里填云端密钥。")

    refresh_grip()
    refresh_hints()

    # 先放一条占位提示，确保正文区域有内容可绘制
    subs.configure(state="normal")
    insert_mixed(tr_text("等待语音…  点上方「开启监听」开始"), "en", "en_cjk")
    subs.insert("end", "\n", "en")
    subs.configure(state="disabled")

    def show_overlay():
        """布局与首帧绘制完成后，再显示窗口并按当前模式布置界面。"""
        if cfg.get("overlay_visible", True):
            for w in (panel, ov, chrome):
                w.deiconify()
                w.attributes("-topmost", True)
            try:
                outline.show()
            except Exception:
                pass
        ov.update_idletasks()
        ov.update()
        apply_text_alpha()
        apply_lock()
        refresh_backdrop_now()
        stack_overlay()

    ov.update_idletasks()
    register_hotkeys()
    refresh_level()
    root.after(120, show_overlay)
    root.after(260, init_ocr_ui)
    root.after(700, backdrop_watchdog)

    root.mainloop()
    return bool(state.get("ui_restart"))


# ---------------------------------------------------------------- 自检

def selftest():
    print("== 多语种翻译自检 ==")
    cfg = load_config()
    cfg["engine_id"] = ENGINE_LOCAL
    cfg["engine"] = ENGINE_LABELS[ENGINE_LOCAL]
    eng = Engine(cfg, print)
    cases = [
        ("Enemy on the left flank, watch out!", "en"),
        ("左に敵がいる、気をつけろ！", "ja"),
        ("Враг слева, осторожно!", "ru"),
        ("적 왼쪽에 있다, 조심해!", "ko"),
        ("Ennemi sur le flanc gauche, attention!", "fr"),
    ]
    for text, src in cases:
        t0 = time.time()
        out = eng.translate(text, src)
        print("  [%s] %-40s -> %s (%.2fs)"
              % (lang_name(src), text[:40], out or "(空)", time.time() - t0))

    print("\n== 语音识别模型自检 ==")
    size = cfg.get("model_size") or "base"
    eng.load_asr(size)
    print("  已加载 %s（%s）"
          % (size, "多语种" if eng.asr_multilingual else "仅英语"))

    print("\n== 音频通道自检（抓 2 秒）==")
    import soundcard as sc
    spk = sc.default_speaker()
    print("默认输出设备:", spk.name)
    mic = sc.get_microphone(id=str(spk.id), include_loopback=True)
    with mic.recorder(samplerate=SAMPLE_RATE, channels=1, blocksize=BLOCK) as rec:
        frames = []
        t0 = time.time()
        while time.time() - t0 < 2:
            d = rec.record(numframes=BLOCK)
            frames.append(np.asarray(d, dtype=np.float32))
        a = np.concatenate(frames)[:, 0]
    print("采样点数: %d  时长: %.2fs  峰值: %.4f  均方根: %.4f"
          % (a.size, a.size / SAMPLE_RATE, float(np.max(np.abs(a))), float(np.sqrt(np.mean(a ** 2)))))
    print("（若峰值接近 0，说明此刻该设备没有声音，播放点音乐再测）")
    print("\n自检完成。")


def selftest_hymt3():
    """混元 Hy-MT3-1.8B 本地翻译自检（会加载 1.35GB 模型，约 2 秒）。"""
    print("== 混元 Hy-MT3-1.8B 本地翻译自检 ==")
    client = HyMT3Client(print)
    cases = [
        ("Enemy on the left flank, watch out!", "zh"),
        ("They are pushing mid, need backup.", "zh"),
        ("He is one shot, finish him.", "zh"),
        ("Враг слева, осторожно!", "zh"),
        ("左に敵がいる、気をつけろ！", "zh"),
        ("GG, well played.", "zh"),
    ]
    try:
        for text, tgt in cases:
            t0 = time.time()
            out = client.translate(text, lang_name(tgt))
            print("  [%.2fs] %s" % (time.time() - t0, text))
            print("      -> %s" % out)
    finally:
        client.stop()
    print("\n自检完成。")


def selftest_gpu():
    """显卡 / 算力自检：探测显卡、检查运行库、实测识别与翻译在 CPU / 显卡上的速度。"""
    print("== 算力自检（CPU / 显卡 / 显存）==")
    cfg = load_config()

    def plog(s):
        print("  " + str(s))

    prepare_gpu_env("cuda")
    c = get_compute(cfg, plog)
    for line in c.describe(refresh=True).splitlines():
        print("  " + line)

    print("\n-- 显存预占用（占 256MB 再释放）--")
    ok, msg = c.reserve_vram_now(256)
    print("  " + ("成功：" if ok else "失败：") + msg)
    print("  " + c.release_vram_now()[1])

    size = cfg.get("model_size") or "base"
    print("\n-- 语音识别（%s）--" % asr_label(size))
    if not asr_ready(size):
        print("  跳过：模型还没下载")
    else:
        audio = (np.random.default_rng(0).standard_normal(SAMPLE_RATE * 3)
                 * 0.03).astype(np.float32)
        for mode in ("cpu", "gpu"):
            cfg["compute"]["mode"] = mode
            c.bind(cfg, plog)
            eng = Engine(cfg, plog)
            try:
                t0 = time.time()
                eng.load_asr(size)
                load = time.time() - t0
                eng.transcribe(audio)          # 第一次含预热，不计时
                t0 = time.time()
                eng.transcribe(audio)
                dt = time.time() - t0
                print("  %-3s 实际设备=%-4s 加载 %5.2fs  识别 %4.0f ms"
                      % (mode.upper(), eng.asr_device, load, dt * 1000))
            except Exception as e:
                print("  %-3s 失败：%s" % (mode.upper(), e))
            finally:
                try:
                    eng.shutdown()
                except Exception:
                    pass

    print("\n-- 翻译（NLLB-200，非英语）--")
    cfg["engine_id"] = ENGINE_LOCAL
    if not nllb_ready():
        print("  跳过：NLLB 还没下载")
    else:
        for mode in ("cpu", "gpu"):
            cfg["compute"]["mode"] = mode
            c.bind(cfg, plog)
            eng = Engine(cfg, plog)
            try:
                t0 = time.time()
                out = eng.translate("Враг слева, осторожно!", "ru")   # 预热（含加载模型）
                load = time.time() - t0
                eng.translate("Enemy on the left flank, watch out!", "en")  # 预热 Argos
                t0 = time.time()
                out = eng.translate("Враг слева, осторожно!", "ru")
                dt_ru = time.time() - t0
                t0 = time.time()
                out_en = eng.translate("Enemy on the left flank, watch out!", "en")
                dt_en = time.time() - t0
                print("  %-3s 加载 %5.2fs | NLLB %4.0f ms -> %s | Argos %4.0f ms -> %s"
                      % (mode.upper(), load, dt_ru * 1000, out or "（空）",
                         dt_en * 1000, out_en or "（空）"))
            except Exception as e:
                print("  %-3s 失败：%s" % (mode.upper(), e))
            finally:
                try:
                    eng.shutdown()
                except Exception:
                    pass

    print("\n-- GGUF 翻译（混元MT3，llama.cpp 显卡/CPU）--")
    if not hymt3_ready():
        print("  跳过：混元MT3 还没下载")
    else:
        for mode in ("cpu", "gpu", "hybrid"):
            cfg["compute"]["mode"] = mode
            c.bind(cfg, plog)
            client = HyMT3Client(plog)
            try:
                client.translate("Hello, watch out.", lang_name("zh"), "英语")
                t0 = time.time()
                out = client.translate("They are pushing mid, need backup.",
                                       lang_name("zh"), "英语")
                print("  %-6s 后端=%-6s 层=%-4s %5.2fs  -> %s"
                      % (mode.upper(), client.backend, client.ngl,
                         time.time() - t0, out or "（空）"))
            except Exception as e:
                print("  %-6s 失败：%s" % (mode.upper(), e))
            finally:
                try:
                    client.stop()
                except Exception:
                    pass
    print("\n自检完成。")


def _read_wav_16k(path):
    """读 wav（8k/12k/16k/22.05k/44.1k/48k，单/双声道）→ 16k 单声道 float32。"""
    import wave

    with wave.open(path, "rb") as w:
        sr, ch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if sw == 1:
        x = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sw == 2:
        x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sw == 4:
        x = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        raise ValueError("不支持的采样位宽：%d" % sw)
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    if sr != SAMPLE_RATE:
        n = int(round(len(x) * SAMPLE_RATE / float(sr)))
        x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype(np.float32)
    return x


def selftest_lid(wavs=None):
    """语种识别自检：加载模型、测速，并对给定的 wav 抽查。

    用法：python SC-GameTranslator.pyw --selftest-lid [a.wav b.wav ...]
    """
    print("== 语种识别自检（VoxLingua107 ECAPA-TDNN）==")
    eng = Engine(load_config(), print)
    t0 = time.time()
    if not eng.load_lid():
        print("  模型不可用：%s" % langid_dir())
        return
    print("  加载耗时 %.2fs" % (time.time() - t0))

    cases = []
    for p in (wavs or []):
        try:
            cases.append((os.path.basename(p), _read_wav_16k(p)))
        except Exception as e:
            print("  跳过 %s：%s" % (p, e))
    if not cases:
        rng = np.random.default_rng(0)
        cases = [("随机噪声（只测速度）",
                  (rng.standard_normal(SAMPLE_RATE * 2) * 0.05).astype(np.float32))]

    for name, audio in cases:
        for sec in (1.0, 2.0, 3.0):
            n = min(audio.size, int(SAMPLE_RATE * sec))
            if n < SAMPLE_RATE * LID_MIN_SECONDS:
                continue
            seg = audio[:n]
            t0 = time.time()
            lang, conf, top = eng.lid.predict(seg)
            dt = time.time() - t0
            print("  %-26s %4.1fs → %-6s %3.0f%%  [%s]  %.0fms"
                  % (name[:26], n / float(SAMPLE_RATE),
                     lang_name(lang) if lang else "?",
                     conf * 100,
                     ", ".join("%s %.0f%%" % (lang_name(k), v * 100) for k, v in top[:2]),
                     dt * 1000))
    print("\n自检完成。")


def selftest_models():
    """打印模型清单（不加载模型、不联网、不改文件），用来检查增删模型是否正常。"""
    cfg = load_config()
    print("== 模型目录自检 ==")
    print("程序目录：%s" % BASE)
    print("模型目录：%s" % MODELS_DIR)
    removed = removed_model_ids()
    print("已卸载标记：%s" % ("、".join(sorted(removed)) if removed else "（无）"))
    print("自定义模型：%d 个" % len(custom_models(cfg)))
    print("当前识别模型：%s" % asr_label(cfg.get("model_size")))
    print("当前翻译方式：%s（%s）" % (engine_id_of(cfg), engine_label_of(cfg)))

    def dump(kind, title):
        print("\n-- %s --" % title)
        print("  %-26s %-9s %-10s %s" % ("id", "状态", "占用", "显示名"))
        for ent in model_entries(cfg, kind):
            used = sum(_path_size(p) for p in (ent.get("paths") or [])
                       if p and os.path.exists(p))
            if ent["ready"]():
                state = "可用"
            elif ent.get("custom"):
                state = "文件缺失"
            elif ent["id"] in removed:
                state = "已卸载"
            else:
                state = "未安装"
            print("  %-26s %-9s %-10s %s"
                  % (ent["id"], state, format_size(used), ent["label"]))

    dump("asr", "语音识别模型")
    dump("aux", "辅助模型")
    dump("mt", "翻译方式 / 翻译模型")

    print("\n-- 翻译方式下拉框 --")
    for label, eid, _clean in engine_choices(cfg):
        print("  %-42s -> %s" % (label, eid))
    print("\n合计占用：%s" % format_size(model_disk_usage(model_entries(cfg))))
    print("\n自检完成（没有改动任何文件）。")


def selftest_i18n():
    """界面多语言自检：系统语言识别、各语言包完整性、占位符、覆盖率。

    不需要联网和模型，改完语言包随手跑一遍。
    """
    print("== 界面多语言自检 ==")
    sys_code = system_ui_language()
    print("  系统界面语言：%s（%s）" % (ui_language_name(sys_code), sys_code))
    print("  语言包目录：%s" % LOCALES_DIR)

    ref_keys = set()
    keys_file = os.path.join(LOCALES_DIR, "_keys.json")
    if os.path.isfile(keys_file):
        try:
            with open(keys_file, "r", encoding="utf-8") as f:
                ref_keys = set((json.load(f).get("strings") or {}).keys())
        except Exception:
            ref_keys = set()
    if not ref_keys:
        try:
            ref = _read_locale("en")
            ref_keys = set(ref[0].keys()) if ref else set()
        except Exception:
            pass
    print("  源文案（待翻译条目）：%d 条" % len(ref_keys))

    print("\n  %-8s %-16s %6s %6s %6s  %s"
          % ("代码", "语言", "条数", "覆盖率", "占位符", "状态"))
    total_missing = 0
    for code, name in UI_LANGUAGES:
        if code == "zh-CN":
            print("  %-8s %-16s %6s %6s %6s  %s"
                  % (code, name, "-", "-", "-", "源语言"))
            continue
        path = os.path.join(LOCALES_DIR, code + ".json")
        if not os.path.isfile(path):
            print("  %-8s %-16s %6d %6s %6s  %s"
                  % (code, name, 0, "0%", "-", "缺少语言包"))
            total_missing += 1
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            strings = raw.get("strings") or {}
        except Exception as e:
            print("  %-8s %-16s %6s %6s %6s  解析失败：%s"
                  % (code, name, "-", "-", "-", e))
            total_missing += 1
            continue
        bad = 0
        empty = 0
        have = 0
        for key, val in strings.items():
            if not isinstance(val, str) or not val.strip():
                empty += 1
                continue
            if _format_count(key) != _format_count(val):
                bad += 1
                continue
            if key in ref_keys:
                have += 1
        cover = (100.0 * have / len(ref_keys)) if ref_keys else 0.0
        note = []
        if cover < 99.9:
            note.append("缺 %d 条" % (len(ref_keys) - have))
        if bad:
            note.append("占位符异常 %d 条（会被丢弃）" % bad)
        if empty:
            note.append("空值 %d 条" % empty)
        status = "、".join(note) if note else "完整"
        print("  %-8s %-16s %6d %5.1f%% %6d  %s"
              % (code, name, len(strings), cover, bad, status))

    print("\n  抽样翻译：")
    for code in ("en", "zh-TW", "ja", "de", "ru", "ar"):
        set_ui_language(code)
        print("    %-6s %-28s | %s"
              % (code, tr_text("开始监听"), tr_text("模型管理")))
    set_ui_language(sys_code)

    if total_missing:
        print("\n  有 %d 个语言缺少语言包；运行时会回退英文。" % total_missing)
    print("\n自检完成。提示：`python tools/i18n/gui_audit.py de --shots` 可以"
          "用某个语言真把界面建出来，扫一遍没翻到的中文并截图。")


def selftest_gui():
    import tkinter as tk
    r = tk.Tk()
    r.title("界面自检")
    tk.Label(r, text="界面可用，中文字体正常。", font=("Microsoft YaHei UI", 14)).pack(padx=30, pady=30)
    r.after(1500, r.destroy)
    r.mainloop()
    print("GUI OK")


def selftest_cloud_asr(path=None):
    """云端识别自检：用一段 wav 验证 Qwen3-ASR-Flash 接口。

    用法：python SC-GameTranslator.pyw --selftest-cloud-asr 1.wav
    """
    print("== 云端语音识别自检（Qwen3-ASR-Flash）==")
    cfg = load_config()
    conf = cloud_asr_conf(cfg)
    print("  接口：%s" % conf["base"])
    print("  模型：%s" % conf["model"])
    print("  密钥：%s" % ("已填" if conf["key"] else "未填"))
    if not conf["key"]:
        print("  未填密钥：请在「设置… → 云端接口」里填写，或先在 config.json 里填 cloud_asr_api_key。")
        return
    if not path:
        print("  请给一个 wav 文件：--selftest-cloud-asr 1.wav")
        return
    if not os.path.isfile(path):
        print("  文件不存在：%s" % path)
        return
    try:
        audio = _read_wav_16k(path)
    except Exception as e:
        print("  读取 wav 失败：%s" % e)
        return
    print("  音频：%.2f 秒" % (audio.size / float(SAMPLE_RATE)))
    eng = Engine(cfg, print)
    try:
        eng.load_asr(CLOUD_ASR_ID)
    except Exception as e:
        print("  加载云端识别失败：%s" % e)
        return
    t0 = time.time()
    text = eng.transcribe(audio)
    dt = time.time() - t0
    print("  耗时：%.2fs" % dt)
    print("  语种：%s" % lang_name(eng.last_lang))
    print("  文本：%s" % (text or "（空）"))
    print("\n自检完成。")


def selftest_ocr(path=None):
    """屏幕取词自检：当前取词引擎 + 多语种行合并。

    用法：python SC-GameTranslator.pyw --selftest-ocr [图片]
    不给图片时现场画一张英/中/日混排的图来测。
    """
    cfg = load_config()
    engine = str(cfg.get("ocr_engine") or "ppocr").lower()
    print("== 屏幕取词 OCR 自检（%s）=="
          % OCR_BACKEND_LABELS.get(engine, OCR_BACKEND_LABELS["auto"]))
    if not ocr_backend_ready(engine):
        print("  当前取词引擎不可用：")
        print("    PP-OCR 需要 onnxruntime + Pillow（libs/ 里已带）；")
        print("    Windows OCR 需要 Windows PowerShell 5.1。")
        return
    if engine in ("ppocr", "auto") and not ppocr_ready():
        try:
            ensure_ppocr(print)
        except Exception as e:
            print("  PP-OCRv5 模型下载失败：%s" % e)
            if engine == "ppocr":
                return
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception as e:
        print("  导入 Pillow 失败：%s" % e)
        return

    if path:
        if not os.path.isfile(path):
            print("  图片不存在：%s" % path)
            return
        try:
            img = Image.open(path).convert("RGB")
        except Exception as e:
            print("  读取图片失败：%s" % e)
            return
        print("  测试图片：%s" % path)
    else:
        img = Image.new("RGB", (920, 260), (16, 16, 20))
        draw = ImageDraw.Draw(img)
        try:
            f_en = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 30)
        except Exception:
            f_en = ImageFont.load_default()
        draw.text((20, 18), "Enemy on the left flank, watch out!",
                  font=f_en, fill=(255, 255, 255))
        draw.text((20, 68), "The payload is almost at the checkpoint.",
                  font=f_en, fill=(255, 255, 255))
        for fn, size, text, y in (
                ("msyh.ttc", 30, "推车快要到达检查点了，注意防守。", 140),
                ("meiryo.ttc", 30, "敵が左側から来ます。気をつけて！", 195)):
            try:
                f = ImageFont.truetype("C:/Windows/Fonts/" + fn, size)
                draw.text((20, y), text, font=f, fill=(255, 255, 255))
            except Exception:
                pass
        print("  测试图片：程序现场生成（英/中/日混排）")

    print("  图片尺寸：%dx%d" % img.size)
    if ppocr_ready():
        print("  PP-OCRv5 模型：%s（%s）"
              % (ppocr_dir(), format_size(_path_size(ppocr_dir()))))
    t0 = time.time()
    text, lang, lines, err = perform_ocr(img, engine=engine, log=print)
    dt = time.time() - t0
    print("  用时：%.2fs" % dt)
    if err:
        print("  识别失败：%s" % err)
        return
    print("  判定语种：%s，合并后 %d 行" % (lang_name(lang), len(lines)))
    for ln in lines:
        print("    [%-9s] %s" % (ln.get("lang"), ln.get("text")))
    print("\n  合并文本：\n%s" % text)
    print("\n自检完成。")


if __name__ == "__main__":
    if "--version" in sys.argv:
        print("%s %s" % (APP_NAME, APP_VERSION))
    elif "--selftest" in sys.argv:
        selftest()
    elif "--selftest-hymt3" in sys.argv:
        selftest_hymt3()
    elif "--selftest-models" in sys.argv:
        selftest_models()
    elif "--selftest-gpu" in sys.argv:
        selftest_gpu()
    elif "--install-gpu-runtime" in sys.argv:
        prepare_gpu_env("cuda")
        print("正在准备 llama.cpp 显卡运行库（CUDA，约 715MB）…")
        print(ensure_llama_backend("cuda", print))
        cuda_ok, msg = cuda_runtime_status(refresh=True)
        print("CUDA 运行库：%s" % msg)
        print("显卡运算可用。" if cuda_ok else "显卡运算仍不可用，请检查上面的错误。")
    elif "--selftest-gui" in sys.argv:
        selftest_gui()
    elif "--selftest-i18n" in sys.argv:
        selftest_i18n()
    elif "--selftest-lid" in sys.argv:
        selftest_lid([a for a in sys.argv[1:] if not a.startswith("--")])
    elif "--selftest-ocr" in sys.argv:
        selftest_ocr(next((a for a in sys.argv[1:] if not a.startswith("--")), None))
    elif "--selftest-cloud-asr" in sys.argv:
        selftest_cloud_asr(next((a for a in sys.argv[1:] if not a.startswith("--")), None))
    else:
        # 换界面语言时 run_gui() 返回 True：清干净后原地重建界面，不用退出程序
        while run_gui():
            pass