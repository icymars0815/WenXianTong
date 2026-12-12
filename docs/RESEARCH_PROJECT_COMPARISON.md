# 文献通 1.8 同类项目评估

评估日期为 2026-12-12。这里关注一条具体流程。用户交给 AI 一个主题或一批参考文献，期望拿到已核对的文件，能解释为什么选中了这些文章，也能回到原文核对每个摘录。

**建议先补全文缺口，再扩大检索面。** 现有下载流程已能跟踪免费来源、积分权限、文件身份与版本。对做综述的人来说，最可能影响判断的缺口是扫描页、表格错列、检索词以外的相关论文，以及从旧检索更新时重复筛选。当前版本先让这些风险可见。

## 已采用与可借鉴的项目

| 项目与一手资料 | 对本项目有用的能力 | 本次处理与权衡 |
|---|---|---|
| [paperscraper](https://github.com/jannisborn/paperscraper) | 支持 PubMed、预印本平台的题录收集，提供按 DOI 获取 PDF 或 XML 的接口 | 沿用文献通已有的 [免费来源发现与下载](../ablesci/papers/oa_fetch.py) 和 [任务交付](../ablesci/flow/tasks.py)。两套下载器同时运行会重复请求，且需要再接入版本核验和积分记录。可单独对比预印本及开放 XML 的增量覆盖。 |
| [Zotero 去重](https://www.zotero.org/support/duplicate_detection) · [PDF 阅读与笔记](https://www.zotero.org/support/pdf_reader) · [已有 PDF 的题录识别](https://www.zotero.org/support/retrieve_pdf_metadata) | 结合书目标识和题名等信息识别重复项，笔记可回到 PDF。已有 PDF 的自动题录识别会向其服务发送起始页文字 | 保留现有 Zotero 联动。清单内同 DOI 且题名相容时合并，冲突保留分列，标题相同只提示疑似重复。笔记保存文件摘要、页码和字符位置，回看原图不需要将正文发送给外部服务。 |
| [ASReview](https://github.com/asreview/asreview) · [数据格式](https://asreview.readthedocs.io/en/stable/lab/data_format.html) · [Python 示例](https://asreview.readthedocs.io/en/stable/lab/simulation_api_example.html) | 已有的纳排决定可以训练本地模型，优先显示值得阅读的待定项目 | **直接复用** CSV 交换约定和 ASReview 3.1 的 TF-IDF、NaiveBayes、Max。已有正反例时显式启用，更新阅读顺序。保留原始编号、理由和决定历史。模型输出没有纳排权限。 |
| [citationchaser](https://github.com/nealhaddaway/citationchaser) | 从一组种子论文查参考文献和后续引用文章 | 对补充关键词检索很有价值。后续应保留每条发现路径、方向与种子论文，沿用现有去重和筛选清单。当前未接入引文追踪。 |
| [Docling](https://github.com/docling-project/docling) | 版面理解、表格结构和扫描件 OCR | 当前复用 [PyMuPDF 的页面与表格接口](https://pymupdf.readthedocs.io/en/latest/page.html)，扫描页提示回看原图。后续仅对文字稀少、表头错位或跨页表格试用 Docling，评估本机速度和识别可靠性后再决定是否安装成可选组件。 |
| [LangExtract](https://github.com/google/langextract) | 模型按字段提取结构化内容，并定位到来源文本 | 借鉴原文定位方式，当前用字段词组和表头匹配得到候选，保存原句、页内位置、完整表格行和列名。未接入生成模型。若将来增加模型，仍要区分原文、推断和缺失值。 |
| [PaperQA2](https://github.com/Future-House/paper-qa) | 面向论文库的检索与带引文问答 | 先用 [SQLite FTS5](https://sqlite.org/fts5.html) 实现本地检索与 BM25 排序，将带出处片段交给现有 AI。减少重复索引和额外模型配置。跨论文自动综合、答案与引用对应性仍需单独验证。 |

## 本次验证及局限

- 在 Windows 独立环境使用 ASReview 3.1 的 CSV 读取器读回排序前后两份文件。虚构数据包含一条纳入、一条排除和两条待定，逐个 DOI 的标签与原始输入一致。在同一组记录上实际运行本地模型，相关的待定项排在前面。这个小样本只验证接口和数据流，没有衡量模型对真实课题的召回率。
- 用临时服务和虚构 PDF 走通 `kytdl.cmd`。测试覆盖相同 DOI 的跨来源合并、相互冲突的题名和标签、部分来源失败、免费任务、全文索引、中文检索、表头匹配、逐字引文、扫描页警告、索引篡改与原文件变化。检索和获取接口使用模拟响应，未验证联网下载成功率。
- 对比资料来自各项目公开文档及源码说明。除 ASReview、SQLite FTS5 和 PyMuPDF 外，表中其他工具没有在本轮进行安装实测或效果排名。项目不默认调用云端模型，不会把扫描页无文本直接解释为研究缺失某个结果。

## 启用可选排序

默认安装可完成检索、初筛、纳排、导出和全文证据流程。需要使用 ASReview 时，在项目根目录执行下列 Windows 命令。本轮验证使用独立 Python 3.12 环境。

```bat
py -3.12 -m venv .venv-asreview
.venv-asreview\Scripts\python.exe -m pip install -r requirements-asreview.txt
.venv-asreview\Scripts\python.exe -m pip check
```

清单中至少各有一条已纳入、已排除和待定记录。将示例编号换成 `kytdl research list --json` 返回的清单编号。

```text
kytdl research screen <review_id> --asreview --json
kytdl research export <review_id> --asreview --json
```

独立进程通过标准输入接收分词后的题名、摘要和标注信息，临时工作目录容纳依赖创建的缓存。排序失败时保留原有判断，去掉 `--asreview` 即可继续筛选。普通筛选和阅读均无需此环境。专项测试可用 `.venv\Scripts\python.exe -m unittest tests.test_research`，缺少可选环境时真实模型用例会跳过。

## 后续优先级与验收方式

1. **先补扫描页和复杂表格。** 对相同的虚构中英文扫描件、双栏正文、跨页表格和带脚注的数值表，比较现有提取结果与 Docling。逐项核对组别、数值、单位和页码，记录漏读、错列、耗时及模型占用。让图像识别内容单独标记，保留原图以便复核。
2. **让已有清单能增量更新并追踪引文。** 用已纳入论文向前、向后各扩展一层，以固定上限防止请求膨胀。重跑时显示新增、重复、撤稿状态变化和题名冲突，保留原有决定。同一条文献从多个种子发现时保留全部路径。任何新结果先留在待定列表。
3. **用同一批复核标签评估排序。** 分别运行关键词、BM25 和 ASReview。固定种子记录与阅读预算，比较读到相同数量时找回多少已知纳入项，另查中文、缺摘要和低排名记录。先做对照再讨论是否自动选择排序方法。
4. **最后评估生成式问答。** 用有明确答案、来源相互冲突、仅有摘要和全文无答案的问题测试 PaperQA2 或 LangExtract。每条回答必须回到正确论文、版本、页码和段落。单独记录编造、错引、拒答和费用，再确定适合本地运行或需用户同意的数据外发范围。

返回 [AI 操作指南](../AI_GUIDE.md#研究清单与全文证据) 或 [README](../README.md)。
