# -*- coding: utf-8 -*-
"""打发布包：dist/SC-GameTranslator-<版本>.zip + SHA256SUMS.txt。

不带 libs / models / appdata / config.json / tools（运行时数据与依赖），
带 locales（界面语言包）与 docs 里的截图。

用法：python tools/i18n/build_release.py
"""
import hashlib
import io
import json
import os
import re
import shutil
import zipfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DIST = os.path.join(BASE, "dist")
STAGE = os.path.join(DIST, "stage")

FILES = ["SC-GameTranslator.pyw", "启动.bat", "requirements.txt",
         "config.example.json", "README.md", "使用说明.md",
         "CONTRIBUTING.md", "SECURITY.md", "LICENSE"]
LOCALE_SKIP = {"_keys.json"}


def app_version():
    src = io.open(os.path.join(BASE, "SC-GameTranslator.pyw"), encoding="utf-8").read()
    m = re.search(r'APP_VERSION\s*=\s*"([^"]+)"', src)
    return m.group(1) if m else "0.0.0"


def main():
    version = app_version()
    name = "SC-GameTranslator-%s" % version
    stage = os.path.join(STAGE, name)
    if os.path.isdir(STAGE):
        shutil.rmtree(STAGE)
    os.makedirs(os.path.join(stage, "locales"))
    os.makedirs(os.path.join(stage, "docs", "settings-ui"))
    os.makedirs(os.path.join(stage, "docs", "i18n"))
    for fn in FILES:
        src = os.path.join(BASE, fn)
        if os.path.isfile(src):
            shutil.copy2(src, stage)
    loc_src = os.path.join(BASE, "locales")
    for fn in sorted(os.listdir(loc_src)):
        if fn.endswith(".json") and fn not in LOCALE_SKIP:
            shutil.copy2(os.path.join(loc_src, fn), os.path.join(stage, "locales"))
    if os.path.isfile(os.path.join(loc_src, "README.md")):
        shutil.copy2(os.path.join(loc_src, "README.md"), os.path.join(stage, "locales"))
    ui_src = os.path.join(BASE, "docs", "settings-ui")
    if os.path.isdir(ui_src):
        for fn in os.listdir(ui_src):
            if fn.lower().endswith((".png", ".jpg")):
                shutil.copy2(os.path.join(ui_src, fn), os.path.join(stage, "docs", "settings-ui"))
    shot = os.path.join(BASE, "docs", "i18n", "languages.png")
    if os.path.isfile(shot):
        shutil.copy2(shot, os.path.join(stage, "docs", "i18n"))

    zip_path = os.path.join(DIST, name + ".zip")
    if os.path.isfile(zip_path):
        os.remove(zip_path)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, files in os.walk(stage):
            dirs.sort()
            for fn in sorted(files):
                full = os.path.join(root, fn)
                arc = os.path.relpath(full, stage).replace(os.sep, "/")
                z.write(full, arc)
    shutil.rmtree(STAGE)

    h = hashlib.sha256()
    with open(zip_path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    digest = h.hexdigest()
    sums = os.path.join(DIST, "SHA256SUMS.txt")
    lines = []
    if os.path.isfile(sums):
        lines = [ln for ln in io.open(sums, encoding="utf-8").read().splitlines()
                 if ln.strip() and name not in ln]
    lines.append("%s  %s.zip" % (digest, name))
    with io.open(sums, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    size = os.path.getsize(zip_path)
    print("打包完成：%s（%.1f MB，%d 个语言包）"
          % (zip_path, size / 1048576.0,
             len([n for n in os.listdir(loc_src) if n.endswith(".json")])))
    print("SHA256 %s" % digest)


if __name__ == "__main__":
    main()
