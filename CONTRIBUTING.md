# 参与贡献

感谢愿意帮忙。这个项目是单文件 Python 程序（`SC-GameTranslator.pyw`），改起来门槛不高，但有几点先说清楚。

## 环境准备

1. Windows 10/11 x64 + Python 3.10 以上（开发用 3.13 验证）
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
  ```
  更多自检项（显卡、OCR、语种识别、云端识别）见 `使用说明.md` 或文件头注释。
- 全程序保持**单文件**，不要拆包成多个模块——用户是解压即用的，多文件会让发布变复杂。
- 注释写中文，和现有风格一致；界面文案也用中文。
- **尽量不加新依赖**。必须加时，在 PR 里说明：体积、许可证、能不能用标准库或现有依赖替代。新增依赖要同步更新 `requirements.txt`。

## 提交

- 提交信息用中文或英文都行，说清楚"改了什么、为什么"。
- 一个 PR 只做一件事；顺手重构请单独开 PR。
- 涉及界面的改动，附一张改前/改后截图（放 `docs/` 下，参考 `docs/settings-ui/`）。

## PR 检查清单

- [ ] `--selftest`、`--selftest-models`、`--selftest-gui` 通过
- [ ] 没有把 `config.json`、模型、`libs/`、日志提交进来
- [ ] 新增依赖已写进 `requirements.txt` 并在 PR 里说明原因
- [ ] 界面改动附带截图
- [ ] 改了版本号（`APP_VERSION`），或在 PR 里说明留给维护者统一升版

## 发布

维护者发布流程见 [docs/发布与签名.md](docs/发布与签名.md)：打干净源码包 → 生成 SHA-256 → 用开发者证书签名 → 上传 Release。
