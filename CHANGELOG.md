# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 与语义化版本。

## [0.3.5] - 2026-12-30

### Fixed
- **判断题采题存成 `"A"` / `"B"` 导致 OCS 判断词库匹配失败**：0.3.2 采题映射特意跳过了判断题，导致页面答案为 `B` 时原样入库为 `B`（如用户反馈 qkey `bcff7b44…`）。现判断题在**采题脚本与后端 `/api/ingest`** 均按当前页选项位置映射后统一输出 **`对` 或 `错`**（兼容 OCS 内置 `CORRECT_WORDS`/`INCORRECT_WORDS` 精确匹配），绝不存字母。
- **判断题题型误识别与答案归一**：
  - 采题脚本 `detectType`：≥3 个普通文本选项不再判为判断题（防止 `B. 候选区域生成` 这种非判断答案混入）；脚本与后端都会自动纠偏误判题型。
  - `answerer.normalize_judgement_answer` 统一把 `true/√/1/正确/是`、`false/×/0/错误/否/不正确`、布尔与数字归一为 `对`/`错`（先判否定防 `不正确` 误判为对）。
  - 返回 OCS 出口强制 `str` 类型并对判断题最后兜底（绝不返回 `A`/`B` 或非字符串触发 OCS `trim()` 报错）。
- **存量数据清洗**：清理了库中 22 条 `B`、13 条 `A` 判断题答案为 `对`/`错` 及 1 条误入判断题的脏答案（备份 `data/backup_before_0.3.5.db`）。

## [0.3.4] - 2026-12-30

### Added
- **大模型并发上限**：默认上限 **2**（`LLM_MAX_CONCURRENCY` / 网页「设置 → 答题设置 → 大模型并发上限」实时可调，`0` 表示不限）。文本答题、识图、多模型核验的子请求共享同一并发槽位，避免 OCS 批量刷题瞬间打爆模型接口触发限流/401/超时。
- **同题并发合并（single-flight）**：同一道题同时到达多个请求时，首个请求调用模型，后续同题请求在锁上等待后直接走题库命中，避免重复扣费与重复占用并发槽。
- Dashboard 新增「模型并发（当前/上限）」卡片（`request_logs`/dashboard 附带 `llm_active_requests`、`llm_max_concurrency`）。

## [0.3.3] - 2026-12-30

### Fixed
- **选项带不带 `A.` 标号导致题库频繁不命中**：此前 `normalize` 未剥离选项字母标号，`"A. 深度学习"` 归一化为 `'a深度学习'`，与 `"深度学习"` 的 `'深度学习'` 不同，导致 `qkey` 不同、相似检索的选项集合比对也失败。现在 `compute_qkey` 先剥明确的选项标号（`A.`、`A、`、`（A）`，**不误剥** `A股`、`B超`、`K-均值`、`U-Net` 等术语）再归一化；并提供 `find_stored_answer` 统一检索（新 qkey → 兼容旧 qkey → 相似检索）。
- **大模型答案为纯字母（如 `C`）或带前缀文本（`D. xxx`）导致缓存命中后乱序错选/匹配失败**：入库前统一用 `to_option_text_answer` 按本次选项列表转为**选项原文**；读取老库字母答案时按**该题记录自身的选项顺序**翻译（不受本次乱序影响）。

### Added
- `scripts/migrate_text_answers.py`：一次性把题库中历史遗留的字母/带前缀答案按各自选项顺序清洗为选项文本（默认预览，`--apply` 执行）。已对当前 `data/ocs_qa.db` 执行并更新了 282 条（执行前已备份为 `data/backup_before_0.3.3.db`）。
- 401 鉴权错误提示精简为友好短句（避免超长 JSON 错误刷屏 OCS 提示框）；其它错误消息截断至 120 字符。

## [0.3.2] - 2026-12-30

### Fixed / Improved
- **抗选项乱序：采题入库将字母答案翻译为选项文本**：
  - 问题背景：OCS 命中题库或自身缓存后按答案文本匹配选项；若答案存的是字母（如 `B#D`），一旦选项顺序打乱，字母会映射到别的选项导致错选。
  - 采题脚本（`0.3.2`）：去冗余流程中自动把单选字母（`B`）、多选字母组合（`BD`、`B#D`）按当前页选项顺序映射为选项原文（`#` 连接）；判断题与已是文本的答案保持不变；越界或非标准格式保持原样。
  - 后端 `/api/ingest` 同步兜底：入库前清理选项前缀（`A. ` 等）并执行字母→文本映射，即使其它客户端直接调用接口也保证存的是文本答案。

## [0.3.1] - 2026-12-29

### Added
- **采题脚本去冗余功能**（`userscript/ocs-harvester.user.js`）：
  - **内置清理规则**（按字段区分）：
    - 题目：去包裹题型标签（`【单选题】`、`（多选）`）、题号（`12.`、`(1)`、`第3题`）、前缀标签（`题干：`）、尾部元信息（`（分值：2分）`/`难度`/`得分`/`（2分）`）。
    - 选项：去字母序号前缀（`A.`、`（B）`、`C、`）、去选中标记（`✔/☑` 等）与尾部标记（`（正确答案）`）；避免误删小数（如 `3.14`）。
    - 答案：去字段前缀（`正确答案：`、`标准答案：` 等嵌套前缀）、去括号附注（`（你的答案：…）`、`（全对）`）、去「解析：…」尾巴；按题型规范多选/多空分隔符为 `#`（保留 `TCP/IP` 不被误拆）。
  - **自定义正则规则**：面板「⚙ 自定义去冗余规则」按题目/选项/答案分别配置（格式 `正则 => 替换内容`），自动保存在本地记忆。
  - **操作与保护**：面板「🧹 全部去冗余」「↶ 撤销」（最多 20 步历史）与单题「去冗余」按钮；「提交前自动去冗余」复选框（默认开启）；预提取/LLM 提取后也自动去冗余。

## [0.3.0] - 2026-12-29

### Added
- **题库保留原始提交**：新增 `answer_submissions` 提交历史表（迁移 `user_version=3`）。每次答案写入（大模型/多模型核验/人工/网页采题）都会记录原始提交（来源档案/模型、答案原文、request_id、note、时间）；主答案表去重保持清爽。题库详情页新增「提交历史」展示。
- **多模型核验同一题**：
  - 设置页「多模型核验」面板：勾选参与核验的「提供商档案」 + 「未命中时自动多模型核验」开关（默认关）。
  - 手动核验：题库详情页「多模型核验本题」按钮（`POST /api/admin/verify`），展示各模型答案、耗时与投票汇总。
  - 投票规则：全部一致或严格多数一致（≥2 票且多于次高）→ 共识答案自动设为 **trusted 可信**；分歧 → 全部保留为 **conflict（待复核冲突）** 供人工确认，不自动覆盖。
- **配套油猴采题脚本**（`userscript/ocs-harvester.user.js`）：在作业/考试交卷后的答案页一键采题。
  - 浮窗「📥 采题入库」面板：「智能预提取」自动识别页内题目/选项/正确答案并预览（可编辑），或「LLM 辅助提取」（后端 `/api/ingest/extract` 用当前大模型解析页面文本）。
  - 提交到 `POST /api/ingest`：采入**直接设为可信（trusted）**，且自动成为该题唯一可信答案（其它旧 trusted 降为候选）；来源标记 `web-scrape` 并记提交历史。支持单条/批量入库。

### Changed
- `upsert_answer` 新增可选参数 `model/provider/request_id/note/record_submission`，在写主表同时记录原始提交。

## [0.2.1] - 2026-11-05

### Added
- **网页生成 OCS 配置**：设置页「获取 OCS 题库配置」面板，可选 v1/v2、填 host/port，一键生成并复制 JSON（后端 `GET /api/admin/ocs-config`）。
- **题库命中详情**：日志详情显示命中的题库答案（ID/内容/状态/来源/历史命中次数）——后端 `/logs/{id}` 新增 `hit_answer`。
- **视觉模型列表**：`/api/admin/llm/models` 返回 `vision_models`（按模型名规则过滤），网页/托盘可分别选用文本模型与视觉模型。

### Fixed
- **托盘「打开配置」报 `main thread is not in main loop`**：托盘为纯 Win32 消息循环、无 tkinter loop，配置界面改为**独立进程**启动；并修复配置窗口 `var_vision` 变量被 BooleanVar 覆盖导致的崩溃。
- **日志页无顶部栏、无日志**：`logs.html` 内联脚本存在多余 `}` 导致整页 JS 语法错误，已修复。
- **题库管理操作列错位**：操作按钮统一尺寸 + 禁止换行。
- **趋势图无时间轴**：请求趋势图增加时间轴基线与首/中/末时间刻度（viewBox 固定坐标，文字不变形）。
- **数据库启动偶发 `database is locked`**：连接加 `busy_timeout`；迁移用 `PRAGMA user_version` 标记版本，达标后跳过（减少启动写锁）。

## [0.2.0] - 2026-11-05

### Added
- **数据结构化（扩展性）**：
  - 新增 `question_types` 题型注册表（内置 single/multiple/judgement/completion/unknown，可扩展）。
  - `answers` 新增 `answer_json` 结构化答案（option_ids / bool / blanks / text）。
  - 新增 `options` 选项独立表（替代裸 options_json，保留快照兼容）。
  - 启动幂等迁移：自动回填 options 表、answer_json，旧数据无损。
- **提供商配置档案**：`llm_profiles` 表 + `/api/admin/llm/profiles` CRUD + activate；一套档案含全部 LLM 参数，可命名/编辑/删除/切换。生效优先级：激活档案 > 单项设置 > .env。
- **测试连接**：`POST /api/admin/llm/test`（发极简 chat 验证连通）。
- **获取模型列表**：`GET /api/admin/llm/models`（OpenAI 兼容 /models，失败可手填）。
- **导出数据**：`GET /api/admin/export`（csv/json/xlsx，可按题型/时间筛选、含候选）。
- **题库详情页**：`ocs-admin-ui/question.html?id=`，展示完整题干/选项/答案候选/相关日志，可在页内管理；列表截断统一补 `[…]`。
- **日志增强**：`/api/admin/logs` 支持按题目/仅错误/来源筛选；`/api/admin/logs/export`（csv/json）。
- **OCS 识图导出**：`export_ocs_config.py` 支持 v1/v2，**默认 v2**（post + ${images}/suggestion_*），解决「当前配置不支持识图」。

### Changed
- 网页 Dashboard 启停按钮整合为**单一两态按钮**（运行时红「停止」/停止时绿「启动」，重启降为次要）。
- 托盘配置界面改为 **Grid 对齐布局**（修复输入框错位），并集成提供商档案下拉、获取模型、测试连接。
- 设置页重构为「提供商配置档案」面板 + 答题设置。

### Fixed
- 托盘配置输入框错位。
- 网页设置保存的 LLM 配置不生效（`effective_llm` 统一合并，并支持激活档案）。

## [0.1.0] - 2026-11-03

首个公开版本。

### Added
- **后端（FastAPI + SQLite）**
  - OCS 题库适配接口 `GET/POST /search`，按 `AnswererWrapper` 契约返回。
  - 题库存储：`qkey = hash(归一化题干 + 归一化选项排序 + 题型)`，同题干不同选项独立作答。
  - 大模型答题（文本）与识图（多模态），OpenAI 兼容协议，本地/云端可切换。
  - 答案信任策略：`trusted_only / prefer_trusted / allow_candidate`，三级覆盖。
  - 候选答案机制：大模型答案入为 candidate，可转正/降级/标记冲突。
  - 两层记录：请求级 `request_logs` + 步骤级 `request_steps`（可按 request_id 回放）。
  - 管理 API `/api/admin/*`（题库、答案、日志、设置、dashboard）。
  - `effective_llm()`：运行期配置（保存的）优先于 `.env`。
- **Web 管理台**（零构建原生 HTML/JS）：Dashboard、题库管理、日志回放、设置（含 API Key）。
- **Windows 系统托盘**（纯标准库 tkinter+ctypes）：
  - 托盘图标 + 原生右键菜单（启动/停止/重启/配置/打开管理台/查看日志/退出）。
  - 配置界面；单实例；Win32 消息循环（已修复 ctypes 原型崩溃）。
- **supervisor**：后端进程的唯一管理者（启停/重启/状态，`/ping`、`/shutdown`）。
- **脚本**：`seed` 灌示例题库；`export_ocs_config` 导出 OCS 配置；`verify_answers` 候选转正；`serve_admin` 静态托管；`supervisor`；`run_all`；`e2e_http_check`。
- **测试**：零依赖 `tests/run_tests.py`（26 项）+ pytest 版。
- **文档**：README、ARCHITECTURE、OCS_INTEGRATION、KNOWN_ISSUES、DEVELOPMENT_LOG、CHAT_TRANSCRIPT。

### Known Issues（详见 docs/KNOWN_ISSUES.md，计划 0.2.0）
- 托盘配置输入框错位；无测试连接；无提供商配置档案；无获取模型列表。
- 网页无测试连接/提供商档案/获取模型；启停按钮需整合为两态；题库截断需 `[…]` + 详情页。
- 日志不够详细；数据类型需结构化扩展；无导出数据功能；OCS 识图配置(v2)未支持。
