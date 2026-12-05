# 修复报告：触觉教材模式下的全格式正文与图片提取

日期：2026-12-05
版本：0.6.1

## 1. 用户看到的现象

在「触觉教材」生成类型下，用户上传同一道物理题的两种形态，都得不到完整结果：

1. 上传题目截图后，只输出了图形，题目文字没有印出来；
2. 把同一张图转成 PDF 再上传，仍然只印图形、不印文字；
3. 用户直接把题目提示词贴在输入框里，结果系统把**提示词本身**当成了题目正文去排版。

用户的诉求是：**在这个类型下，不论上传什么格式的文件，都应自动提取里面的文字和图，完整排进盲文板并输出可打印 STL。**

## 2. 根因

### 2.1 提取层只覆盖少数格式

`documents.py` 早期只读 PDF 文字层、DOCX 的 `word/document.xml` 和纯文本。PPTX、XLSX、ODT、CSV、HTML、RTF 没有读取分支；PDF 与 DOCX 里的**内嵌图片/矢量图**也没有被抽出来，因此「有文字有图」的页面只能留下其中一半。

### 2.2 路由把上传内容当成指令

为避免「把提示词当成题目」，上一次修复不再把提取出的正文拼进 `payload["text"]`。副作用是分类器只看得到用户输入框里的文字：上传 PDF/截图时，`classify_request` 缺少正文上下文，容易被判成单图场景，跳过文档引擎。需要一条**只给分类器使用**的正文副本，而不污染真正要排版的正文。

### 2.3 视觉模型返回的图形可能不可排版

扫描页/照片交给视觉模型后返回的 `figure` 结构没有经过校验。一旦结构缺字段（如 `{"blocks": []}`），文档引擎抛异常，整页构建失败，连已经识别出的文字也一起丢掉。

## 3. 本轮修改

### 3.1 全格式提取（`src/touchlearn/agent/documents.py`）

`read_document` 现在按扩展名分流：

| 格式 | 提取内容 |
|---|---|
| PDF | `pypdf` 文字层；PyMuPDF 抽取内嵌图片与矢量页图形；无文字层时按扫描页渲染，交视觉模型 |
| DOCX | `word/document.xml` 正文 + 关系表图片，图片处插入 `[[图]]` |
| PPTX | `python-pptx` 逐页文字与图片；缺库时回退 zip XML |
| XLSX | `openpyxl` 单元格与图片；缺库时回退 zip XML |
| ODT | zip 内正文与图片 |
| HTML | 正文 + `<img>`（含 base64） |
| TXT / MD / CSV / RTF | 文本解码（UTF-8/GB18030/UTF-16） |

`DocumentText` 新增 `figure_images`、`figure_pages`、`extracted_format`，图形与正文来自同一次读取，避免各读一份。

### 3.2 分类上下文与正文分离（`src/touchlearn/agent/agent.py`）

- 新增 `routing_text`：只在 `classify_request` 时拼接 `payload["document_text"]`，真正排版的正文仍只来自文件本身，提示词不会混进题目。
- `_analyze_function` 增加对 `document_text` 的回退，保证「上传纯解析式文本」仍能生成函数草稿。
- 新增 `_looks_scene_request` / `_looks_document_request` / `_document_is_pagelike`，并在满足「未显式指定类型 + 文档意图 + 正文像整页（多行、题号/选项、多个句号）」时，把 `scene/unsupported` 以及 `function/robot` 的页面覆盖为 `document`。

### 3.3 图形先校验再排版

新增 `_figure_is_typesettable`，用 `normalize_document("[[图]]", ...)` 试排一次。页面视觉与内嵌图片两条路径都先校验：

- 通过：追加图形块；
- 不通过：保留文字，跳过该图，并在 `notes` 里写明「第 N 页的图形无法排版（原因），文字仍会保留」。

### 3.4 上传白名单与前端提示

`ALLOWED_UPLOADS` 扩展为 PDF/DOCX/PPTX/XLSX/ODT/TXT/MD/CSV/HTML/RTF/PNG/JPG/TIFF/STL/OBJ；单文件 30 MB、总量 80 MB 限制保持不变。前端 `accept` 与帮助文案同步更新。

## 4. 验证

新增/更新测试：

- `tests/test_document.py`：希腊字母与撇号读音、选项/题号顿号化后仍可读。
- `tests/test_agent_documents.py`：DOCX 正文+图片同文档、PPTX 文字+图片、XLSX 单元格+图片、带矢量图的文字 PDF 同时保留 `[[图]]` 与 `figure_pages == [1]`。
- `tests/test_agent_pipeline.py`：
  - 上传文档打印正文而非提示词；
  - 含解析式的整页练习按文档排版；
  - 拍照页转写为文档并保留一个图形块；
  - 畸形图形不丢文字（保留正文 + `无法排版` 提示）。

运行结果：

```text
python -m pytest tests/test_document.py tests/test_agent_documents.py tests/test_agent_pipeline.py -q
69 passed, 7 subtests passed

python -m pytest tests/test_agent_router.py tests/test_agent_followup.py tests/test_agent_circuit_editor.py \
  tests/test_agent_server.py tests/test_agent_function_window.py tests/test_agent_scene.py -q
147 passed, 15 subtests passed
```

此前全量回归：`534 passed, 59 subtests passed`。本轮未改版本号、未提交、未部署。

## 5. 经验教训

- 把「给分类器看的上下文」和「给排版用的正文」拆成两个变量，是同时避开「提示词当题目」和「上传内容看不见」的关键。
- 模型输出永远当作不可信输入：图形结构先试排、失败降级，比让整页构建抛异常更符合「不确定就拒绝」的边界。
- 图文混排的完整性取决于提取层，不能只修排版层；格式分支和图片抽取要在同一次读取里完成。
