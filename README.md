# SC-GameTranslator（游戏语音实时翻译）

把游戏里的英文语音，实时变成中文字幕，浮在桌面上。

> A translator specifically for PvP/FPS games.

![主界面](docs/settings-ui/main-after.png)

默认**完全离线、免费、不需要任何密钥**。有 NVIDIA 显卡的话可以开显卡加速；愿意配 API Key 的话，也能换成云端识别/云端翻译。

> 完整手册在 [使用说明.md](使用说明.md)（快捷键、每个设置项、显卡调优、模型管理都在里面）。本 README 只讲怎么装起来、怎么参与。

## 特性

- **实时字幕**：抓游戏/语音聊天的声音通道 → 英文语音识别 → 中文译文，悬浮窗贴在游戏画面上，鼠标穿透、不挡操作。
- **离线优先**：faster-whisper 本地识别 + 本地翻译（NLLB / Argos / 混元 MT3 GGUF），断网可用，不上传音频。
- **屏幕取词**：把黄色取景框拖到游戏文字上，`Ctrl+F12` 取词，本地 PP-OCRv5 识别，译文并进同一条字幕流。
- **显卡加速**：「运算方式」可选 自动 / 仅 CPU / 仅显卡 / CPU+显卡 同时；「算力分配…」能按阶段指定设备、限制显存、给游戏留显存。
- **模型自管理**：内置模型管理窗口，可装卸识别/翻译模型，也能接入自己下载的模型。
- **云端可选**：可换 Qwen3-ASR-Flash 识别、Qwen-MT 翻译；识别和翻译两条链路可自由组合。

## 系统要求

| 项 | 要求 |
|---|---|
| 系统 | Windows 10 / 11（x64） |
| Python | 3.10 及以上（开发验证于 3.13） |
| 内存 | 8GB 起；`small` 模型运行时约 1GB |
| 磁盘 | 依赖约 1GB + 模型 0.1~1GB / 个 |
| 显卡（可选） | NVIDIA；需另下 CUDA 运行库（约 715MB） |

只支持 Windows：程序依赖 WASAPI 抓声、Win32 窗口样式和无边框透明悬浮窗，没有做跨平台适配。

## 快速开始

### 方式一：下载发布包（推荐给使用者）

1. 到 **Releases** 下载 `SC-GameTranslator-<版本>.zip` 和 `SHA256SUMS.txt`
2. 校验完整性（建议做，尤其你不是从本仓库下载时）：
   ```powershell
   Get-FileHash .\SC-GameTranslator-0.1.0.zip -Algorithm SHA256
   # 输出与 SHA256SUMS.txt 里对应那行逐位比对
   ```
3. 解压到**不含中文和空格**的路径，例如 `D:\Tools\SC-GameTranslator`
4. 双击 **`启动.bat`** —— 首次运行会**自动安装依赖**（下载约 400MB，解压后约 1.2GB，装进 `libs\`，不动系统 Python 环境），**默认走清华/阿里云镜像**，装完直接启动；模型也会在首次使用时自动下载

> 只有一个启动入口，没有第二步。
> - 装不动或想指定源：`启动.bat --mirror=你的源`（也支持 `--mirror URL` 写法）
> - 强制重装依赖：`启动.bat --reinstall`
> - torch 是可选组件（下载约 105MB / 解压约 500MB）：装不上不影响 whisper 识别与本地/GGUF 翻译，只影响 Qwen3-ASR 本地模型
> - **模型下载可以中途取消**：「设置… → 工具 → 模型管理…」右上角有「取消下载」，取消即清掉 `.part` 半截文件；点「卸载」也会先自动取消再删。日志里带速度与剩余时间，30 秒无数据自动换源。

### 方式二：从源码（推荐给开发者）

```bat
git clone https://github.com/riwa0721-coder/Translator.git
cd Translator
启动.bat
```

想自己掌控依赖（例如用 CUDA 版 torch）就先手动装，`启动.bat` 检测到 `libs\` 齐全后不会重复安装：

```bat
python -m pip install -r requirements.txt --target libs -i https://pypi.tuna.tsinghua.edu.cn/simple
python -m pip install torch --index-url https://download.pytorch.org/whl/cu132 --target libs
启动.bat
```

`libs\`、`models\`、`appdata\`、`config.json` 都已写进 `.gitignore`，不会进仓库。

## 显卡加速

CPU 版 torch 就能跑通，只是 `small` 以上模型在 CPU 上会跟不上实时。要开显卡：

1. 装 CUDA 版 torch（替换掉 CPU 版）：
   ```bat
   python -m pip install torch --index-url https://download.pytorch.org/whl/cu132 --target libs --upgrade
   ```
2. 下载显卡运行库（约 715MB，装到 `tools\llama.cpp-cuda\`）：
   ```bat
   python SC-GameTranslator.pyw --install-gpu-runtime
   ```
   > 这个包在 GitHub Releases 上，国内可能很慢或连不上。连不上就先只用 CPU：识别与翻译都能跑，只是延迟高；或者挂代理后再执行上面这条命令。
3. 主界面「运算方式」选「自动」或「仅显卡」；要细调去「设置… → 工具 → 算力分配…」

没有 CUDA 运行库时程序会自动退回 CPU，并在日志里写明原因，不会崩。

## 用起来

| 快捷键 | 作用 |
|---|---|
| `Alt+T` | 开始 / 停止监听 |
| `Alt+H` | 隐藏 / 显示悬浮窗 |
| `Alt+L` | 锁定 / 解锁悬浮窗位置 |
| `Ctrl+F12` | 对取词框内文字取词 |
| `Ctrl+Shift+F12` | 全屏拉框取词 |

快捷键都能在「设置… → 快捷键」里改。更多细节（声音来源怎么选、每个选项什么意思、模型怎么换）见 [使用说明.md](使用说明.md)。

## 配置

- 不用手写配置：界面里改完会自动存到 `config.json`。
- 想从头配一份：把 `config.example.json` 复制成 `config.json` 再改。
- **`config.json` 里可能有你的云端 API Key**，它已被 `.gitignore` 排除，别提交、别贴到 issue 里。
- 模型下载默认走 `hf-mirror.com`；想换源可设环境变量 `HF_ENDPOINT`。

## 目录结构

```
SC-GameTranslator/
├─ SC-GameTranslator.pyw   主程序（单文件，约 1 万行）
├─ 启动.bat                    启动器（找 Python、首次自动装依赖、启动）
├─ config.example.json         配置样例
├─ requirements.txt            依赖清单（torch 单独装，见上）
├─ 使用说明.md                 完整手册
├─ libs\                       第三方依赖（脚本生成，不入库）
├─ models\                     识别/翻译模型（首次运行下载，不入库）
├─ appdata\                    运行时数据与日志（不入库）
├─ tools\
│  ├─ llama.cpp\               GGUF 翻译后端
│  ├─ llama.cpp-cuda\          CUDA 运行库（按需下载）
│  └─ release\                 发布打包与开发者签名脚本
└─ docs\
   ├─ settings-ui\             界面截图
   └─ 发布与签名.md            发布流程、代码签名说明
```

## 自检

改完代码或怀疑环境有问题时，按需跑：

```bat
python SC-GameTranslator.pyw --selftest          :: 引擎与音频通道
python SC-GameTranslator.pyw --selftest-models   :: 模型清单 / 占用 / 翻译方式
python SC-GameTranslator.pyw --selftest-gui      :: 界面
python SC-GameTranslator.pyw --selftest-gpu      :: 显卡算力实测
python SC-GameTranslator.pyw --selftest-ocr [图片]
python SC-GameTranslator.pyw --selftest-lid 1.wav 2.wav
python SC-GameTranslator.pyw --selftest-cloud-asr 1.wav
```

## 隐私

默认全程离线，不联网、不需要密钥。联网只发生在你主动启用云端功能，或首次下载模型时。数据处理细节见 [SECURITY.md](SECURITY.md)。

## 发布与签名

维护者用 `tools\release\` 下的脚本打发布包并做开发者签名：

```powershell
cd tools\release
.\New-Release.ps1 -Version 0.1.0 -Pfx .\out\certs\dev-signing.pfx -PfxPassword '<密码>'
```

关于「为什么 Windows 会提示未知发布者」「自签名证书能做到什么、做不到什么」「用户怎么验签」，见 [docs/发布与签名.md](docs/发布与签名.md)。

## 参与贡献

欢迎 PR：先看 [CONTRIBUTING.md](CONTRIBUTING.md)（单文件约束、不加依赖的约定、自检清单）。安全问题请走私密渠道，见 [SECURITY.md](SECURITY.md)。

## 许可

[GPL-3.0](LICENSE)。用到的第三方库、模型各有自己的许可证，商用前请自行确认（尤其 faster-whisper 模型、NLLB、混元 MT3、PP-OCR 的授权条款）。

> 说明：GPL-3.0 要求分发修改版时同样开源。如果你更想用宽松许可（MIT/Apache-2.0），换掉 `LICENSE` 并同步改这一节即可，但要确认所有贡献者同意。
