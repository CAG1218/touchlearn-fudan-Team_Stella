# AI 协作开发记录

日期：2026-11-24　范围：代码编写、调试、发布与材料整理

本文件记录 AI 编程工具在本仓库承担的实际工作，只写可复核的内容（提交、文件、命令、测试结果）。
工具会话截图见企业赛道材料证据包 `03_AI工具/screenshots/`（S01–S07，不入本仓库）。

## 一、工具分工

| 工具 | 承担环节 | 可复核留痕 |
|---|---|---|
| TRAE（SOLO） | 仓库盘点与架构索引；本地模型兜底实现、测试与演练脚本；发布包与部署问题修复 | 提交 `50762bf`、`825dad3`；`docs/fix-reports/2026-11-24-llm-local-fallback.md`；`tests/test_agent_llm_fallback.py`；`scripts/degrade_drill.py` |
| WorkBuddy 5.11.3 | 后端路由不可用与容器启动失败定位；前端联调 | 证据包 S03 截图与 `docs/fix-reports/` 对应记录 |
| 天禧 AI（YOGA Pro 16 IAH10） | 需求拆解、方案评审、Agent 实跑与交付材料 | 证据包 S04/S05 截图 |

## 二、TRAE 会话记录（2026-11-24）

| # | 任务 | 涉及文件 | 验证方式 |
|---|---|---|---|
| 1 | 扫描仓库本地/云端模块与 AI 工具痕迹 | 只读 | 输出模块盘点清单（S01） |
| 2 | 逐条核对文档中的架构表述 | `README.md`、`docs/architecture.md`、`docs/providers.md` | 输出架构索引（S02） |
| 3 | 实现云端失败自动回落本地模型 | `src/touchlearn/agent/llm.py`、`.env.example` | 新增 4 项单测；全量 47 项通过 |
| 4 | 编写三场景降级演练脚本 | `scripts/degrade_drill.py` | 不可达 / 超时 / HTTP 500 三场景均回落通过 |
| 5 | 修复发布包目录层级导致线上未生效 | 发布包改为平铺结构、`release/touchlearn-0.4.0.tar.gz` 与 sha256 | 服务器容器内代码核对 + `/api/health` |

## 三、说明

- 会话截图只覆盖调研与实跑环节；代码编写与调试以提交、修复报告、测试用例与演练 JSON 作为留痕，不补拍、不伪造。
- 证据包路径：`CAG想记住的+初赛正式+企业赛道材料/企业赛道材料/证据包/`（含降级演练 JSON 与工具截图，不入本仓库）。
- 大模型只承担理解任务，几何、盲文、可打印性与合规结论始终由本地确定性代码生成。

## 四、天禧 AI 会话记录（2026-11-29，v0.6.0）

| # | 任务 | 涉及文件 | 验证方式 |
|---|---|---|---|
| 1 | 定位并复现整页场景板 `block_axes` 越界 | `src/touchlearn/agent/scene.py`（只读排查） | `fit_scene_page` + 逐图元 bbox，确认越界的是“横轴”盲文标签（5 方≈31.8 mm） |
| 2 | 统一修复点锚定标签越界 | `src/touchlearn/agent/scene.py` | 9 个模板编译 0 溢出；嵌入矩形标签不越界；超宽标签给警告 |
| 3 | 文档引擎支持图形块与按毫米分页 | `src/touchlearn/agent/document.py` | `[[图]]` 绑定、图形原子、图文同页、成组不跨页均有单测 |
| 4 | Agent / API / 前端支持图文混排 | `src/touchlearn/agent/agent.py`、`server.py`、`static/app.js` | HTTP 预览用例返回 `figures` 与 `stats.figures` |
| 5 | 补测试、文档与版本号 | `tests/test_document.py`、`tests/test_agent_scene.py`、`tests/test_agent_server.py`、`docs/document_spec.md`、`docs/roadmap.md`、`docs/architecture.md`、`README.md`、`pyproject.toml`、`deploy/*` | 全量 `python -m unittest discover -t . -s tests` |

说明：本会话未修改 `.env.example`（无新增环境变量）；修复与功能记录见 `docs/fix-reports/2026-11-29-document-figure-plate.md`。

## 五、天禧 AI 会话记录（2026-12-05，v0.6.1）

| # | 任务 | 涉及文件 | 验证方式 |
|---|---|---|---|
| 1 | 全格式正文与内嵌图片提取 | `src/touchlearn/agent/documents.py` | DOCX/PPTX/XLSX/带矢量图 PDF 单测均保留正文与 `[[图]]` |
| 2 | 分类上下文与排版正文分离，页面覆盖路由 | `src/touchlearn/agent/agent.py` | 上传文档打印正文而非提示词；整页练习走文档引擎 |
| 3 | 视觉模型图形先校验、失败降级 | `src/touchlearn/agent/agent.py` | 畸形图形保留文字并给出「无法排版」提示 |
| 4 | 扩展上传白名单与前端提示 | `src/touchlearn/agent/agent.py`、`static/index.html`、`static/app.js`、`src/touchlearn/agent/router.py` | 接受列表覆盖 PDF/DOCX/PPTX/XLSX/ODT/TXT/MD/CSV/HTML/RTF/PNG/JPG/TIFF/STL/OBJ |
| 5 | 补测试与文档 | `tests/test_document.py`、`tests/test_agent_documents.py`、`tests/test_agent_pipeline.py`、`README.md`、`docs/architecture.md`、`docs/document_spec.md` | `69 passed, 7 subtests`（文档相关）；`147 passed, 15 subtests`（路由/服务相关） |

说明：本会话未新增环境变量，未改版本号、未提交、未部署；现象、根因与修改记录见 `docs/fix-reports/2026-12-05-universal-document-extraction.md`。

## 六、天禧 AI 会话记录（2026-12-05，v0.6.1）

| # | 任务 | 涉及文件 | 验证方式 |
|---|---|---|---|
| 1 | 黄色确认框每项改为单选方案，支持 confirm / patch / reanalyze | `src/touchlearn/agent/static/app.js`、`static/styles.css` | `node --check` 通过；选项写入 fields/output_mode，reanalyze 自动构建并带循环保护 |
| 2 | 触觉教材模式下单图默认整页转写 | `src/touchlearn/agent/agent.py` | 新增单图无提示回归：mock 视觉转写后 `subject` 变为 `document`，正文与图形块同时保留 |
| 3 | 页面覆盖增加正文判据，保留显式图形请求 | `src/touchlearn/agent/agent.py` | 新增 `_page_has_body`；显式场景/电路请求仍走场景路径 |
| 4 | 确认项降噪 | `src/touchlearn/agent/agent.py` | 点径、行距、换纸、拆分文件移入 notes |
| 5 | 「只打印图形」改为真正去掉文字，新增只保留图形判据 | `src/touchlearn/agent/static/app.js`、`src/touchlearn/agent/agent.py` | 新增回归：分类器判 document 时，只保留图形指令仍走 scene 且不调用 `interpret_page` |
| 6 | 补测试与修复报告 | `tests/test_agent_pipeline.py`、`docs/fix-reports/2026-12-05-confirm-choices-and-default-page.md` | `26 passed, 5 subtests`；相关模块 `50 passed`；`node --check` 通过 |

说明：本会话未新增环境变量，未改版本号、未提交、未部署；前端交互未做真实浏览器点击回归，脚本语法与后端路由/文档/API 测试已通过。

## 七、天禧 AI 会话记录（2026-12-06，v0.6.1）

| # | 任务 | 涉及文件 | 验证方式 |
|---|---|---|---|
| 1 | 草稿返回可编辑的 `figures` 列表，不再只给 `document_figures` 摘要 | `src/touchlearn/agent/agent.py` | 单图整页转写测试断言 `fields.figures` 有 1 条且含 `scene` |
| 2 | 旧草稿从 `document.blocks` 的图形块回填，避免空列表覆盖 | `src/touchlearn/agent/static/app.js` | `node --check` 通过；预览入参带图后排版统计为 1 张 |
| 3 | 补回归测试与修复报告 | `tests/test_agent_pipeline.py`、`docs/fix-reports/2026-12-06-figures-dropped-by-empty-list.md` | `2 passed`（定向）；`34 passed, 5 skipped`（文档/服务） |
| 4 | 自定义纸张放不下图形时自动缩放图形高度，不再让整份文档失败 | `src/touchlearn/agent/document.py` | 真实 PDF 复现：`自定义150×160` 由失败变为 1 页，80 mm 图缩到 63.6 mm 并给出排版提示 |
| 5 | 草稿记录 `document_error`，前端显示真实失败原因 | `src/touchlearn/agent/agent.py`、`static/app.js` | `node --check` 通过；无正文与放不下两种状态分开提示 |
| 6 | 补回归测试与修复报告 | `tests/test_document.py`、`tests/test_agent_pipeline.py`、`docs/fix-reports/2026-12-06-custom-paper-figure-fit.md` | `79 passed, 5 skipped, 7 subtests`（文档/纸张/服务/管线）；agent 级 `27 passed, 5 subtests` |

说明：本会话未新增环境变量，未改版本号；修复后重新打包、提交并部署 0.6.1。
