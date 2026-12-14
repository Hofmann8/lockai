# 长文档：论文、报告、策划书、作业

适用：要拿去交、打印或发出去的成篇文字（大约 800 字以上）。短文、邮件、朋友圈文案直接在回答里写，不开沙箱。

## 流程
1. **先查证**：文中要用的事实、数据、政策原文、人物观点、参考文献，先用 `web_search` 查（在沙箱外，一轮可以并发几条）。参考文献只列查到的真实文献（作者、题名、出处、年份都对得上），查不到就不列，绝不编造。
2. **再写**：先定结构（题目、摘要、各级标题、每节要点），再写正文。字数按要求来，没要求就按用途（课程论文 3000 字左右，报告看内容）。
3. **排版**：默认写 Markdown，用 `todocx` 出 Word，再转一份同名 PDF。用户点名要 LaTeX、或者给了 .tex 模板时走下面的 LaTeX 路线。
4. **检查**：`checkdoc` 查一次，只修硬伤（见下面「检查」）。
5. **交付**：回复里给题目、结构提纲、查证了哪些内容，不要把全文再贴一遍。

## 默认路线：Markdown → Word，附 PDF
```bash
cd /home/user/work && cat > report.md <<'EOF'
---
title: 题目
author: 作者
date: 2026 年 9 月
abstract: |
  摘要正文……

  **关键词：**关键词一；关键词二
---

# 一、引言
正文……[1]

# 参考文献
[1] 作者. 题名[J]. 刊名, 2024, 12(3): 45-52.
EOF
todocx report.md -o "/home/user/outputs/题目.docx"
soffice --headless --convert-to pdf --outdir /home/user/outputs "/home/user/outputs/题目.docx" >/dev/null 2>&1
```
- `todocx` 套好了中文论文样式：宋体小四、1.5 倍行距、首行缩进两字、黑体标题、三线表、页码。不用再手调样式。
- 表格用 Markdown 管道表格，会自动变成三线表；图片 `![图 1　标题](chart.png)`。
- 公式 `$...$` / `$$...$$` 会变成 Word 原生公式。
- 参考文献按 GB/T 7714—2015 手写：`作者. 题名[J]. 刊名, 年, 卷(期): 页码.`、`作者. 书名[M]. 出版地: 出版社, 年.`、网页 `[EB/OL]` 要写访问日期。
- 用户给了 Word 模板：`todocx report.md --reference-doc 模板.docx`，样式跟着模板走。
- 需要精细控制（批量生成、改用户已有的 Word）看 docx.md。
- 长文分几次写：每节追加进 report.md（`cat >> report.md`），写完第一节就可以先出一版 Word 放进 outputs，之后每次重新生成覆盖它。

## LaTeX 路线（用户要 LaTeX 时）
```bash
mkdir -p /home/user/work/paper && cd /home/user/work/paper
cp /opt/lockai/templates/paper.tex main.tex      # 中文论文模板：思源宋体 / 黑体、小四、1.5 倍行距、三线表
# ……改 main.tex（heredoc 写入）……
latexmk -xelatex -interaction=nonstopmode -halt-on-error main.tex > build.log 2>&1 || grep -n -A3 '^!' main.log | head -30
cp main.pdf "/home/user/outputs/题目.pdf"
todocx main.tex -o "/home/user/outputs/题目.docx"   # 用户也要 Word 时从源文件转，样式同 PDF
```
- 模板里的写法（`\section` / `\subsection`、`\cite` + `thebibliography`、`table` + `booktabs`、`figure` + `\includegraphics`、`equation`、`\footnote`）都能干净转成 Word；别引入模板以外的花哨宏包和自定义命令，Word 版会丢。
- 高的表格（超过半页）用 `longtable` 或者拆成两张，不要放进浮动的 `table` 环境，否则会被挤到下一页、留下大片空白。
- 编译报错、公式、简历等细节看 latex.md。

## 检查
```bash
checkdoc "/home/user/outputs/题目.pdf"
```
同一次调用里 `show: ["/tmp/checkdoc/sheet-1.png"]`（页数多时加上 sheet-2、sheet-3）。`checkdoc` 会列出空白页、超出页面的文字、缺字、残留的占位符和 `??` 引用；LaTeX 的还会读 main.log。
只修它报的和缩略图里一眼能看出的问题，改完用 `checkdoc 文件 --pages 改过的页` 复查一次，然后交付。

## 交付
- Word 和 PDF 同名（`题目.docx` + `题目.pdf`），界面会把它们合成一份文档、两种格式。
- 中间文件（.md 源文件、.aux、.log、图片源文件）留在 work，不要放进 outputs。
