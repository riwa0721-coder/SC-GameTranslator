# 界面语言包（locales/）

程序界面的多语言文案都在这里。**纯数据文件，不是代码**：删掉某个语言不影响程序运行，界面会回退英文、再回退中文；加一种语言也不用改程序逻辑（见下文「加一种新语言」）。

## 文件格式

```json
{
  "_meta": {"code": "de", "name": "Deutsch", "source": "zh-CN", "count": 935},
  "strings": {
    "开始监听": "Zuhören starten",
    "已安装 · %s": "Installiert · %s"
  }
}
```

- **键 = 主程序里的中文原文**，值 = 该语言的译文。
- 带格式化占位符的条目（`%s` / `%d` / `%.1f` / `%%`），**译文里的占位符数量必须和原文一致**；顺序可以变（运行时按译文顺序回填）。数量不一致的条目会在加载时被丢弃，界面回退到上一级语言。
- 多行文案用 JSON 的 `\n`；`\u` 转义可留可不用（文件统一 UTF-8，不要带 BOM）。
- 空值会被忽略。
- `_meta` 只是备注，程序不依赖它。

回退链：`当前语言` → `en.json`（英文）→ 中文原文。所以任何语言包都可以只交一部分，缺的条目不会显示空白。

## 改现有语言

直接编辑 `<语言代码>.json`：

1. 找到要改的键（中文原文）；
2. 改值；
3. 跑一遍校验：
   ```bat
   python SC-GameTranslator.pyw --selftest-i18n
   ```
   会列出每个语言的条目数、覆盖率、占位符异常数。
4. 想确认界面里没有漏翻的中文，用走查工具（会真的把界面建出来并截图）：
   ```bat
   python tools/i18n/gui_audit.py de --shots
   ```
   截图和报告在 `appdata/i18n-audit/`（不进仓库）。

## 加一种新语言

1. 以 `en.json` 为底稿复制成 `<代码>.json`（代码用 BCP-47：`it`、`pt-BR`、`zh-TW`…），把值换成目标语言；
2. 在 `SC-GameTranslator.pyw` 的 `UI_LANGUAGES` 里加一行 `("<代码>", "<该语言的自称>")`；
3. 如果 Windows 语言 ID 还没映射，在 `_WIN_PRIMARY_LANG` / `_LCID_SPECIAL` 里补一条（这样「跟随系统」能自动选中它）；
4. `python SC-GameTranslator.pyw --selftest-i18n` 确认覆盖率，提交 PR。

> 只加语言包、不动 `UI_LANGUAGES` 也能用：设置里临时用环境变量 `SC_UI_LANG=<代码>` 启动即可预览。

## 维护者用的工具（tools/i18n/）

| 脚本 | 作用 |
|---|---|
| `build_catalog.py` | 扫主程序里所有中文文案，生成 `locales/_keys.json`（待翻译清单，**生成物，不进仓库**） |
| `mt_translate.py` | 调机器翻译批量生成某个语言（默认中文→英文，`--source en` 作为二次转译） |
| `apply_en.py` | 机翻英文 + 人工校订（`en_overrides_ui.json`）合并成最终 `en.json` |
| `apply_locale_overrides.py` | 把 `locale_overrides/<语言>.json` 的人工校订合并进语言包（可补齐机翻漏掉的条目） |
| `make_all.py` | 一次生成所有目标语言（英文→各语言；繁体中文直接由简体转） |
| `gui_audit.py` | 用指定语言真建一遍界面，扫未翻译中文 + 截图 |
| `check_locales.py` | 覆盖率 / 缺条目 / 占位符异常 / 与英文相同的条目统计 |
| `find_untranslated.py` | 非拉丁文字的语言里，找「其实还是英文」的长句 |
| `repair_locales.py` | 补缺条目、重翻仍是英文的长句（增量，可重复跑） |
| `build_release.py` | 打发布包 `dist/SC-GameTranslator-<版本>.zip` 并更新 `SHA256SUMS.txt` |
| `make_docs_shot.py` | 把几种语言的界面截图拼成 `docs/i18n/languages.png`（README 用） |
| `test_core.py` | i18n 内核单测（查表、模板回填、Tk 挂载、回退） |
| `test_switch.py` | 切换语言的端到端测试（打开设置→换语言→保存→重建界面），会临时改并恢复 `config.json` |

人工校订放 `tools/i18n/locale_overrides/<语言>.json`（格式同上，键=中文原文），改完跑 `apply_locale_overrides.py` 合并；这样重新机翻也不会丢掉人工修改。

标准流程（改完中文文案后）：

```bat
python tools/i18n/build_catalog.py          :: 1. 抽新文案
python tools/i18n/mt_translate.py en --source zh-CN   :: 2. 补英文机翻（增量）
python tools/i18n/apply_en.py               :: 3. 合并人工校订
python tools/i18n/make_all.py               :: 4. 其余语言增量补翻
python SC-GameTranslator.pyw --selftest-i18n
```

## 已知边界

- 界面文案以中文原文作键，所以**改中文原文等于换键**：改完要重新跑上面的流程，旧译文会失效并回退英文。
- 语言包都是机翻打底 + 人工校订高频条目（`locale_overrides/`），长段技术说明可能读起来略生硬，欢迎按语言提 PR 润色。
- 阿拉伯语 / 希伯来语 / 波斯语等从右往左的文字能正常显示、控件内文字右对齐，但 Tk 的网格布局本身不镜像（控件仍从左往右排）。
- 部分深层诊断（算力规划的内部原因）由运行时拼字符串生成，属于技术信息，可能保留中文。
