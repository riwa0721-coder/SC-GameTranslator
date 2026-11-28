# 参与贡献

感谢愿意帮忙。这个项目是单文件 Python 程序（`SC-GameTranslator.pyw`），改起来门槛不高，但有几点先说清楚。

## 环境准备

1. Windows 10/11 x64 + Python 3.12 – 3.14（开发用 3.13 验证；3.15 上 onnxruntime 还没有轮子，装不上）
2. 双击 `启动.bat`，首次会自动装依赖（默认走国内镜像）；想自己掌控（比如 CUDA 版 torch）就手动：
   ```bat
   python -m pip install -r requirements.txt --target libs -i https://pypi.tuna.tsinghua.edu.cn/simple
   python -m pip install torch --index-url https://download.pytorch.org/whl/cu132 --target libs
   ```
3. `python SC-GameTranslator.pyw` 直接跑（`.pyw` 后缀用 `pythonw` 启动就没有控制台窗口）

`libs/`、`models/`、`appdata/`、`config.json` 都不进仓库，见 `.gitignore`。

## 改代码前

- **先跑一遍自检**，确认基线是绿的：
  ```bat
  python SC-GameTranslator.pyw --selftest
  python SC-GameTranslator.pyw --selftest-models
  python SC-GameTranslator.pyw --selftest-gui
  python SC-GameTranslator.pyw --selftest-i18n
  ```
  更多自检项（显卡、OCR、语种识别、云端识别）见 `使用说明.md` 或文件头注释。
- 全程序保持**单文件**，不要拆包成多个模块——用户是解压即用的，多文件会让发布变复杂。
  `locales\` 下的语言包是**数据文件**，不属于代码拆分；程序缺了它也能跑（界面回退中文/英文）。
- 注释写中文，和现有风格一致；界面文案也用中文写在代码里。
- 界面文案不用逐处包裹：控件创建 / `configure(text=...)`、日志、`messagebox`、文件对话框都会自动查表翻译。
  只有**运行时拼出来的句子**（`"..." %`、`+` 拼接）才需要显式包一层 `tr_text(...)` / `Tf(...)`，否则整句匹配不到语言包。
- **尽量不加新依赖**。必须加时，在 PR 里说明：体积、许可证、能不能用标准库或现有依赖替代。新增依赖要同步更新 `requirements.txt`。

## 界面文案与语言包

- 加了/改了中文界面文案后，按顺序跑一遍（增量、可重复）：
  ```bat
  python tools/i18n/build_catalog.py                     :: 抽出新文案
  python tools/i18n/mt_translate.py en --source zh-CN     :: 补英文机翻
  python tools/i18n/apply_en.py                           :: 合并人工校订的英文
  python tools/i18n/make_all.py                           :: 其余语言增量补翻
  python SC-GameTranslator.pyw --selftest-i18n
  ```
- 英文是其它语言的转译底稿：改英文时优先改 `tools/i18n/en_overrides_ui.json`（人工校订），再跑 `apply_en.py`。
- 用中文原文当键，所以**改中文原文等于换键**：旧译文会失效并回退英文，属于预期行为。
- 提交前用 `python tools/i18n/gui_audit.py <语言> --shots` 看一眼有没有漏翻的中文（截图在 `appdata/i18n-audit/`，不进仓库）。
- 只补/加语言不用改代码逻辑；新增语言要同时在 `UI_LANGUAGES` 里登记（详见 `locales/README.md`）。

## 提交

- 提交信息用中文或英文都行，说清楚"改了什么、为什么"。
- 一个 PR 只做一件事；顺手重构请单独开 PR。
- 涉及界面的改动，附一张改前/改后截图（放 `docs/` 下，参考 `docs/settings-ui/`）。

## PR 检查清单

- [ ] `--selftest`、`--selftest-models`、`--selftest-gui` 通过
- [ ] `--selftest-i18n` 通过；改了界面文案的话，语言包已按上面流程更新
- [ ] 没有把 `config.json`、模型、`libs/`、日志提交进来
- [ ] 新增依赖已写进 `requirements.txt` 并在 PR 里说明原因
- [ ] 界面改动附带截图
- [ ] 改了版本号（`APP_VERSION`），或在 PR 里说明留给维护者统一升版

## 发布

维护者发布：更新 `APP_VERSION`，确认自检通过，打一个不含 `libs/`、`models/`、`appdata/`、`config.json` 的源码包，生成 SHA-256 清单后上传 GitHub Releases。
