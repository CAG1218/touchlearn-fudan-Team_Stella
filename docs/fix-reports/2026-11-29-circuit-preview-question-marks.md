# 修复报告：电路编辑器预览里的中文显示成问号

## Bug 描述

STEP 02 图形编辑器打开“串联电路”模板时，顶部标题（英文 `ELECTRIC CIRCUIT`）下方出现一排 `?????`，左下角也是两行 `????? ?????`，再下面是 `TOUCHLEARN`。元件名（电池、开关、电阻、灯泡）显示正常，只有标题、副标题和页脚是问号。

用户看到的直觉是“中文盲文编码坏了”，但打印出来的触觉板本身是正常的。

## 问题根因

两个独立问题叠在一起：

1. **渲染器走错了字形通道**：`agent/scene_svg.py` 的 `_text()` 用 3×5 描边字库（`font.text_strokes`）画标题、副标题和页脚，而该字库只收录 ASCII；`font._glyph()` 对任何不认识的字符一律回退到 `STROKES["?"]`，所以每个汉字都变成一个问号。这是一条“缺字即问号”的静默降级，不会报错。
2. **编辑器与打印稿不一致**：`build_scene_layout()` 的标题区用的是 `title_zh`（“串联电路”）的中文盲文，从不打印英文 `ELECTRIC CIRCUIT`；页脚品牌也不是 `TOUCHLEARN` 而是盲文“触摸学习”。编辑器却画英文描边字，等于承诺了打印稿上不存在的内容。

验证结论：真实构建的 `preview.svg` 里盲文圆点 191 个、`<text>` 节点 0 个，汉字 `?` 为 0；`scene_to_svg` 的 CJK `<text>` 节点为 0（全部走描边折线）。所以问题只在编辑器预览，不在盲文编码，也不在打印链路。

## 尝试记录

### 尝试 1：只把汉字换成浏览器字体 `<text>`

- 结果：能去掉问号，但不彻底
- 原因：汉字变成可读的系统字体文本，但打印稿上是盲文点阵。编辑器显示的文字几何与打印不一致，违背 `scene_svg.py` 文档里“编辑器必须显示与打印相同的几何”的约定；而且英文标题仍会被画出来。

### 尝试 2：直接复用打印稿的盲文数据（最终采用）

- 结果：成功
- 原因：标题、副标题、页脚、二维码区都按 `build_scene_layout` / `parametric._footer` 的同一条规则计算字符串、位置和取舍，编辑器画出的圆点与打印稿落在同一坐标，用户看到的就是“规范的中文盲文”。

## 最终方案

### `phase 1`：CJK 兜底

`_text()` 增加非 ASCII 分支：一旦传进来含汉字的字符串，改用 SVG `<text>`（`system-ui, sans-serif`）绘制，而不是回退成问号。这是防御性兜底，避免同类问题再次以问号形式出现。

### `phase 2`：标题与页脚改为盲文

- 新增 `_plate_field()`：直接调用 `scene._plate_text()`，保证编辑器与打印稿用同一套字符过滤（保留汉字、数字和数学符号，丢弃拉丁字母）。
- 新增 `_braille_text()`：按 `tactile_braille.safe_text()` 去掉拼音表未收录的字，并按可用宽度截断（标题/副标题）或整行丢弃（页脚，`truncate=False`），与 `parametric._footer` 的“放不下就跳过、不硬挤点距”一致。
- 新增 `_braille_svg()`：用 `tactile_braille.dot_centers()` 画圆点，半径取 `dot_diameter()/2`，与盲文图元同源。
- 标题改用 `title_zh`，位置 `(148 - 盲文宽度)/2, margin + 2.0`；副标题位置 `margin + 11.5`；页脚品牌“触摸学习”在 `margin + 0.5, H - margin - 7.0`，说明行按 `height("中") + 1.8` 的行距向上堆叠。
- `SHEET_MARGIN` 从 10 mm 改为 6 mm，与 `canvas_for()` 的默认边距一致，使标题带、页脚带和二维码角与打印稿对齐。
- 移除英文标题描边和 `TOUCHLEARN` 描边字。

## 检查清单

- [x] 一致性验证：用 `build_scene_layout` 构建 A5 电路板，打印稿锚点 title `(37.4, 8.0)`、subtitle `(47.75, 17.5)`、footer `(6.5, 188.5)` 与 `(6.5, 197.0)`、QR `(112.5, 174.5, 29, 29)`；编辑器输出与之逐项一致
- [x] 输出验证：`scene_to_svg` 除 XML 声明外无 `?`，无 `TOUCHLEARN`，盲文圆点数 185（0.8 mm 半径），汉字只出现在可点击的元件徽标 `<text>` 中
- [x] 视觉验证：headless Edge 渲染 `temporary/editor-check.png`，标题、副标题、品牌和页脚均显示为盲文点阵
- [x] 回归测试：新增 `test_chinese_header_is_braille_not_stroke_font_question_marks`，断言无问号、无 `TOUCHLEARN`、标题/品牌首个圆点坐标正确
- [x] 单模块：`tests.test_agent_circuit_editor` 43 passed
- [x] 全量回归：464 tests passed
- [x] 打印链路未改动：`scene.py`、`parametric.py`、`tactile_braille.py` 均未修改

## 经验教训

- “缺字回退到 `?`”是描边字库最危险的默认行为：它不报错，却把“不支持”伪装成“已渲染”。只收 ASCII 的字库必须拒绝画非 ASCII，而不是画问号。
- 编辑器预览是打印稿的承诺。凡是编辑器上出现、打印稿上没有的文字（英文标题、`TOUCHLEARN` 品牌），都会让用户误判最终产物；预览应当复用打印的排版规则，而不是另写一套。
- 发现“显示异常”时，先分清是编码层、渲染层还是数据层：本例先验证 `preview.svg` 的圆点数与 `<text>` 节点数，才没有误改盲文表。
