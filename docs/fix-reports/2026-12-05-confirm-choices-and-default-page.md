# 修复报告：确认项改为可选方案，单图默认转写整页

日期：2026-12-05
版本：0.6.1

## 1. 用户看到的现象

1. 草稿卡里的黄色「需要你确认」只有文字问题，没有选项。用户必须把问题重新输入到输入框再回答，容易造成上下文偏差。
2. 在「触觉教材」生成类型下，只上传一张物理题图片、输入框留空时，系统仍把图片当成场景，只生成图形和标签盲文，题目正文没有进入盲文文档。
3. 黄色确认框里还混入了已经决定或不应阻塞生成的信息（如盲文点径、行距、换纸建议）。

## 2. 根因

### 2.1 确认项只有展示，没有交互

`app.js` 的 `renderQuestions` 只把 `draft.questions` 渲染成 `<li>` 文本；`buildDraft` 只读取表单字段和 `collectOverrides`，从未读取确认项。用户只能回到输入框重新描述，确认项与实际生成参数之间没有数据通路。

### 2.2 单图没有默认进入整页转写

`analyze()` 里只有「显式打印 / 上传了文档 / 文本里出现打印类关键词」才会把图片放进 `page_images`。输入框为空时，图片留在 `images`，路由到 `scene`，视觉模型只返回图形结构，正文从未进入文档引擎。

### 2.3 场景覆盖条件过宽

旧逻辑对 `scene/unsupported` 直接覆盖为 `document`，没有确认页面是否真的读出了正文。反过来，纯图形页也可能被误判成文档。需要一条「正文是否像整页」的判据，并保留显式「简化 / 示意图 / 电路图」的图形请求。

## 3. 本轮修改

### 3.1 确认项改为可点选方案（`static/app.js`、`static/styles.css`）

- 每个确认问题渲染为一个 `fieldset`，问题后提供圆角单选 chip；第一项默认勾选为推荐方案。
- 选项分为三类：
  - `confirm`：按当前草稿生成；
  - `patch`：把选项直接写入 `fields`（如纸张 A4/A3）或 `output_mode`（浮雕 / 三维）；
  - `reanalyze`：带着原文件和新指令重新理解，并在新草稿就绪后自动生成。
- 绿色按钮在存在确认项时显示「确认应用并生成」，点击后先收集选项，再提交构建。
- 若用户选择「重新识读」，按钮在草稿未就绪时也可用；重新理解完成后通过 `autoBuild` 自动构建。
- `auto` 构建会跳过再次触发「重新识读」，避免推荐项为重新识读时出现循环。

### 3.2 单图默认按整页转写（`agent.py`）

- 触觉教材模式下，未显式要求图形、未选择 3D/照片重建、未提供场景 JSON/模板时，`subject` 为 `auto` 的单张图片默认进入 `page_images`，调用 `interpret_page` 逐页转写正文和图形。
- 新增 `_page_has_body`：页面至少有 12 个汉字，或 8 个汉字且带句末标点，才视为有正文；避免把只有标签的纯图形页误判成文档。
- `scene/unsupported` 只有在 `_page_has_body` 为真时才覆盖为 `document`；显式「简化 / 示意图 / 电路图 / 场景 / 只打印图」仍走图形路径。

### 3.3 确认项降噪（`agent.py`）

`_QA_INFORMATIONAL_RE` 增加「盲文点径和行距」「换 A3-A5」「拆分文件」等已决定信息的识别，把这些内容移入「智能体的依据与限制」，不再占用确认框。

### 3.4 「只打印图形」必须真的去掉文字（`static/app.js`、`agent.py`）

第一版把「只打印图形」做成 `confirm`，点击后只是按当前整页草稿重新生成，文字并没有被去掉。本轮改为：

- 前端该选项改为 `reanalyze`，指令为「只保留图形和图中标注，不要排版题干文字。」；
- 后端新增 `_ONLY_FIGURE_WORDS` / `_looks_only_figure`，识别「只打印图 / 只保留图 / 只要图 / 不要文字 / 不要题干 / 去掉文字」；
- 命中只保留图形时：图片不再进入 `page_images`，`page_override` 被阻止，并强制 `subject = "scene"`，即使句子里同时出现「打印」「排版」「文字」等文档词；
- 「题干文字和图形都保留（推荐）」在草稿已经是 `document` 且已有正文时用 `confirm`，避免每次点击都重复识读；只有草稿仍是场景时才用 `reanalyze` 补读文字。

## 4. 验证

新增回归测试：

- `test_standalone_problem_image_defaults_to_page_transcription`：输入为空、只上传一张图片、分类器返回 `scene`；mock `interpret_page` 返回题干正文 + `[[图]]` + 可排版图形；断言最终 `subject == "document"`，正文和图形块同时存在。
- `test_only_figure_instruction_skips_page_transcription`：分类器仍返回 `document`，但指令是「只保留图形和图中标注，不要排版题干文字。」；断言 `interpret_page` 未被调用、最终 `subject == "scene"`，确认该选项不会又生成整页。

运行结果：

```text
python -m pytest tests/test_agent_pipeline.py -q --disable-warnings
26 passed, 5 subtests passed in 185.97s

python -m pytest tests/test_agent_router.py tests/test_agent_documents.py tests/test_agent_server.py -q --disable-warnings
50 passed in 8.19s

node --check src/touchlearn/agent/static/app.js
通过

node <临时脚本，从 app.js 直接抽取 questionChoices 执行>
[scene] 需要转成触觉板的是图中的光路和装置示意图，还是同时需要把题干文字排版成盲文？
  => reanalyze:题干文字和图形都保留（推荐） | reanalyze:只打印图形
[document] 同一问题
  => confirm:题干文字和图形都保留（推荐） | reanalyze:只打印图形
HARNESS_OK
```

本轮未改版本号、未提交、未部署。前端交互为脚本语法与选项生成验证，未做真实浏览器点击回归；后端路由、文档排版和 API 行为已由自动化测试覆盖。

## 5. 经验教训

- 确认项必须和生成参数共用一条数据通路，否则「展示已确认」只是假象。
- 选项的文案必须和真实行为一致：「只打印图形」如果只是 `confirm`，用户点完拿到的仍是整页，等于选项说谎。
- 只保留图形的指令会同时包含「打印 / 排版 / 文字」等文档词，显式意图必须优先于关键词打分。
- 单图默认行为要区分「整页转写」和「图形重绘」，判据应落在提取出的正文上，而不是用户是否恰好输入了某个关键词。
- 自动重试/自动生成必须有循环保护：推荐项本身触发重新理解时，第二次构建要明确跳过重新理解。
