# 修复报告：预览与生成时图形被空列表覆盖

日期：2026-12-06
版本：0.6.1

## 1. 用户看到的现象

1. 上传单张物理题图片后，草稿顶部显示「图 1 张」，正文里也有 `[[图]]` 标记。
2. 展开「触觉图形」面板却是「0 张 / 还没有图形」，图形 JSON 输入框是空的。
3. 预览的三页全是盲文点阵，没有任何图形；生成结果同样只有文字。

## 2. 根因

### 2.1 草稿里没有可回传的图形列表

`_analyze_document` 只把 `document_figures`（排版后的摘要：页号、图注、高度、图块数）写进 `fields`，没有写原始 `figures`。前端 `documentFigureJson(fields)` 只认 `fields.figures`，因此图形 JSON 输入框永远为空。

### 2.2 空的输入框把图形清空了

`readDocumentFigures` 对空输入返回空数组；`documentPreviewInputs` 与 `collectOverrides` 都会把它当作 `figures: []` 发给后端。后端 `_document_spec` 收到空列表后，`[[图]]` 标记没有对应图形，被跳过并给出「该标记已跳过」的提示，最终预览和 STL 都只剩文字。

`document_stats.figures` 是分析时的统计，所以顶部仍显示「图 1 张」，与面板的 0 张互相矛盾，掩盖了问题。

## 3. 尝试与排查

### 尝试 1：怀疑视觉模型没有识别出图形

检查 `_understand_pages`：图形已通过 `_figure_is_typesettable` 校验并写入 `payload["figures"]`，分析结果的 `document_figures` 也确实有 1 条。排除。

### 尝试 2：怀疑预览接口丢图

对照 `/api/document-preview` 入参与 `_document_spec`：只要请求带 `figures` 就能排版出图。问题在前端发出的请求，不在后端排版。

### 尝试 3：只修后端字段

第一次只加 `fields.figures`，新草稿恢复；但已经创建、保存在服务端的旧草稿仍然缺这个字段。于是补一条前端兜底：当 `fields.figures` 为空时，从 `fields.document.blocks` 里已确认的 `figure` 块重建可编辑列表。

## 4. 最终方案

### 4.1 后端暴露原始图形列表（`agent.py`）

`_analyze_document` 的 `fields.update` 增加：

```python
"figures": _document_figures(payload),
```

它和 `document_figures` 摘要并列：前者用于前端编辑与回传，后者用于展示排版结果。

### 4.2 前端从已确认的图形块兜底（`app.js`）

新增 `figuresFromDocument(fields)`：读取 `fields.document.blocks` 中带 `scene` 的 `figure` 块，重建 `{scene, text, height_mm}`；`documentFigureJson` 优先使用 `fields.figures`，为空时才回退。这样旧草稿刷新页面后也能看到并保留图形。

### 4.3 回归测试（`tests/test_agent_pipeline.py`）

在单图整页转写测试中补断言：

- `fields["figures"]` 恰好 1 条，图注为「图1 双棱镜光路」，且含 `scene`；
- 用 `fields` 里的正文与图形调用 `preview_document`，排版统计的图形数仍为 1。

## 5. 验证

```text
python -m pytest tests/test_agent_pipeline.py -q -k "standalone_problem_image or only_figure"
2 passed, 24 deselected in 0.72s

python -m pytest tests/test_agent_documents.py tests/test_agent_server.py -q
34 passed, 5 skipped in 6.41s

node --check src/touchlearn/agent/static/app.js
通过
```

## 6. 检查清单

- [x] 对照 `/api/document-preview`、`/api/build` 的入参路径，确认 `figures` 由前端回传
- [x] 检查 `_document_spec`、`_inject_figures`、`_bind_figure` 的标记与图形绑定逻辑
- [x] 检查旧草稿兼容：`document.blocks` 中的 `figure` 块可直接回填
- [x] 性能影响：只在渲染草稿卡时遍历一次 blocks，无额外请求

## 7. 经验教训

- 展示用的统计和可编辑的输入必须来自同一个数据源；只给摘要、不给原始列表，前端就只能发空值。
- 前端「留空表示不插图」的语义本身没错，错在初始值不是用户清空的结果。默认值必须由后端提供。
- 新旧草稿都要考虑：修数据结构时要给已落盘的草稿留一条只读兜底路径。
