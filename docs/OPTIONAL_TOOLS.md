# 文献通可选工具

日常下载和科研通互助见 [快速上手](../README.md#命令行下载) 和 [AI 操作指南](../AI_GUIDE.md#日常下载)。下列扩展仅在需要时调用。检索、筛选和本地笔记不会授予求助或积分权限。把研究条目转成下载任务后，仍按任务状态、书目核验和现有授权处理。

## 查找文献

`kytdl search "关键词" --json` 用 OpenAlex，`--source pubmed` 改用 PubMed。可加 `--year-from`、`--year-to` 或 `--open-access`。`in_local_library=true` 表示已有核对通过的副本，路径在 `local_hit.pdf_absolute_path`。`local_status=unavailable` 表示本地索引未能核对。可把返回的 `next_cursor` 传给 `--cursor`，OpenAlex 游标翻页需配置 API Key。等用户选定文献后再用 `get`。

## Zotero

本地库独立运行。需要联动时，用 `kytdl zotero status` 或 `find <DOI>` 查看个人库。`unavailable` 表示库存未查清，`has_pdf` 只表示附件记录存在。经用户同意后，用 `kytdl zotero on --confirmed` 同时开启下载前查询和核对后存入 Zotero，可加 `--collection <分类>`。读接口和连接器写入分别核实。

用 `kytdl zotero off --confirmed` 可关闭联动。连接器关闭时，日常互助直接使用文献通本地库。尚未核对库存时，不要把它报告成库中没有这篇。

## 可选研究功能

运行 `kytdl addons list` 查看安装情况。需要扫描件和复杂表格时运行 `kytdl addons install ocr`，需要主动学习排序时运行 `kytdl addons install asreview`。这两个命令会用 Python 3.12 准备独立环境并检查依赖。普通下载不需要安装它们。

### 从检索到原文笔记

已有 PDF 时，可以直接按任务或整个本地库建立全文索引。完成后按关键词查原文，每个命中都带文件摘要、物理页码和回看原图的命令。

```bat
kytdl research index --library --json
kytdl research find "fermentation" --limit 5 --json
kytdl research docs --json
```

准备新综述时，用 `kytdl research search "检索词" --json` 同时查 OpenAlex 和 PubMed，或用 `kytdl research import 清单.csv --json` 离线导入。筛选清单保留题录来源、筛选理由和修改历史。标记纳入后，`research collect` 可创建只查本地或免费全文的任务。检索、排序和笔记都不会批准积分消费。

默认使用本地全文检索和 PyMuPDF。可选的 ASReview 按已有纳排判断排序，表格提取结果和扫描页仍需回看原图。详见 [筛选、全文和笔记操作](#研究清单与全文证据) 与 [同类项目评估](RESEARCH_PROJECT_COMPARISON.md)。

### 扫描件、跨页表格与检索更新

本机可选识别环境使用 RapidOCR 和 img2table。第一次部署见[安装与使用](#扫描件与复杂表格)。以下命令可直接查看本地 PDF，不会把未核验的文件加入知识库。

```bat
kytdl research ocr --file "扫描件.pdf" --save --json
kytdl research tables --file "扫描件.pdf" --pages 3-4 --header-rows 2 --join --save --json
```

已核验的文献可用 `kytdl research index --library --ocr --json` 补识别，检索结果中的 `origin=rapidocr` 需要对照原图。对已有筛选清单，用 `kytdl research chase <review_id>` 追踪已纳入论文的参考文献及后续引用，用 `kytdl research update <review_id>` 追加检索结果。原有判断保留，新记录先进入待定。详见[引文追踪与增量检索](#引文追踪与增量检索)。

## 研究清单与全文证据

用户要按主题检索、做纳排或定位原文时进入这个流程。只需要下载原有清单时沿用 `get` 或 `task`。以下示例里的编号和引文需要换成上一条命令返回的实际值。

### 发现与筛选

```text
kytdl research search "fermentation" --source both --pages 2 --page-size 25 --year-from 2020 --name "初筛" --json
kytdl research import 题录.csv --name "离线初筛" --json
kytdl research list --json
kytdl research screen <review_id> --include "fermentation OR fermented" --include "diet" --exclude "editorial" --rank "diet fermentation" --json
kytdl research decide <review_id> include --ids 1,3-4 --reason "题名和摘要符合本轮范围" --json
kytdl research decide <review_id> exclude --ids 2 --reason "文章类型不符合标准" --json
kytdl research screen <review_id> --json
kytdl research export <review_id> --json
```

- **来源与范围**　`search` 默认分别取 OpenAlex 和 PubMed 的第一页，每页 25 条。每个来源可取 1 至 5 页，每页 1 至 50 条，支持 `--year-to`、`--open-access` 和单独选择 `--source openalex` 或 `--source pubmed`。使用 PubMed 字段语法时选后者。OpenAlex 游标翻页可能需要密钥。检查 `search.history`、`more`、`warnings`、`raw_count` 和 `unique_count`，检索受限或还有后续页时要向用户说明。每次检索或导入都会生成独立的 `review_id`。重开已有清单用 `screen`。
- **离线导入**　`import` 支持 UTF-8 CSV 和标准输入 `-`，每次最多 2000 行。可提供 `title,abstract,authors,year,journal,doi,included`。只有用户希望沿用已有判断时才加 `--use-labels`，读取纳入 1、排除 0、待定空白。相同 DOI 且题名相容时合并来源，标签冲突保留待定。导入、检索与筛选均不创建下载任务。
- **初筛与纳排**　多组 `--include` 同时满足，组内用大写 ` OR ` 分隔同义短语。`--exclude` 标出排除候选，`--rank` 按题名与摘要的 BM25 相关度排序。新规则按参数类型替换，`--reset` 清除旧规则。缺摘要、疑似重复、撤稿提示或冲突看 `flags`。建议 `priority/review/exclude_candidate` 和实际判断 `label` 分开。依据用户的纳排标准逐条核对，使用稳定的 `number`，不要用当前显示顺序推算。理由必填，改回 `undecided` 可撤回判断。导出 CSV 用于 ASReview，JSON 留存检索信息、筛选规则和判断历史。
- **可选排序**　已有纳入、排除和待定各至少一条时，可给 `screen` 或 `export` 加 `--asreview`。本地模型只接收分词后的题名、摘要及标签位置，返回待定记录的 `asreview_rank`。每轮标注后重新运行即可更新顺序。排序不能代替纳排或作为停止筛选的依据。独立环境安装见[同类项目评估](RESEARCH_PROJECT_COMPARISON.md)。

### 获取和查阅全文

```text
kytdl research collect <review_id> --mode free --ids 1,3-4 --json
kytdl task status <task_id> --json
kytdl research index --task <task_id> --json
kytdl research docs --task <task_id> --json
kytdl research find "dietary recovery" --exact --task <task_id> --json
kytdl research read <DOI或文件摘要> --pages 3,5-6 --image --tables --save --json
kytdl research extract --task <task_id> --field "剂量=dose OR mg/kg" --field "时间=duration OR weeks" --tables --limit 3 --save --json
kytdl research note <DOI或文件摘要> --page 3 --quote "逐字原文" --note "备注或解读" --tag "剂量" --json
kytdl research notes --task <task_id> --tag "剂量" --query "关键词" --save --json
```

- **获取**　`collect` 默认对全部已纳入记录创建免费任务。可选 `--mode local`、`--ids`、`--name`、`--output`，每批最多 200 条。撤稿提示、DOI 冲突、缺乏检索信息会中止本次创建。新任务预算为零，已存在任务的授权不变。先查 `list` 或 `screen` 返回的 `task_ids`，避免重复建任务。用 `task status`、`task watch` 和 `inbox` 跟进。
- **索引**　仅处理已核验文件。可用 `index --library` 或 `index --doi <DOI>`。新论文到达后再运行一次 `index --task <task_id>`，未变的文件会复用索引。用 `--rebuild` 重建页文本。检查 `not_indexed` 中未就绪的任务行和 `skipped` 中的异常文件。`find` 和 `extract` 的 `coverage` 给出已索引篇数、物理页数和文字不足提示，页数包含扫描页。筛选清单、索引、笔记和导出件位于本机 `data/research/` 对应账户目录。保留这些文件及原 PDF，禁止提交或擅自上传。
- **原文**　`docs` 返回 DOI、SHA-256、可用性及提示，同 DOI 多版本用至少 12 位的唯一文件摘要。页码从 PDF 第一页开始计 1。`read` 默认全部页，`--save` 留存带页码的 Markdown，`--image` 每次最多 10 页，`--tables` 提供表格和坐标。`find` 默认同页含全部词，`--any` 匹配任一词，`--exact` 按分词后短语匹配，用 `--limit` 控制结果数。
- **信息提取**　`extract` 可改为单篇 DOI 或文件摘要。每个字段支持多个候选词，`--limit` 分别限制每篇每字段的正文片段数和表格单元格数。`candidate` 给出原文、页内字符位置和回看命令。`table_candidate` 同时给出列名、整行、表格坐标和页码。`no_match` 只表示没有命中。遇到扫描页、单位、脚注、跨页表格、统计量或组别，必须回看原图及上下文再使用。扫描页可按下文先做本地 OCR，保留原图核对。
- **笔记与复核**　`note` 只保存能在指定页逐字定位的引文。可用 `--quote-file 文件名` 或 `--quote-file -`，同页重复时加从 0 开始的 `--start`，区间右端 `end` 不含在内。解读放入 `--note`。查阅 `notes` 可用 `--target` 或 `--task` 限制范围。`extract` 与 `notes` 加 `--save` 写入新 JSON 和 CSV。若出现 `stale`、`skipped`、表格解析错误或来源警告，先处理提示并核对原件，不能把未读到的内容当作阴性结果。

### 扫描件与复杂表格

识别使用单独的本地 CPU 环境。已存在 `.venv-ocr\Scripts\python.exe` 且依赖可用时直接使用。新安装在项目根目录用 Windows 命令准备一次，完成后无需联网识别。

```bat
kytdl addons install ocr
```

```text
kytdl research ocr --file "一份扫描件.pdf" --pages 2-4 --save --json
kytdl research tables --file "一份扫描件.pdf" --pages 3-4 --header-rows 2 --join --save --json
kytdl research index --task <task_id> --ocr --json
kytdl research ocr --task <task_id> --json
kytdl research ocr <DOI或文件摘要> --pages 2,5-6 --save --json
kytdl research tables <DOI或文件摘要> --pages 3-4 --header-rows 2 --join --save --json
kytdl research extract <DOI或文件摘要> --tables --header-rows 2 --field "终点=Measurements / Final" --save --json
kytdl research note <DOI或文件摘要> --page 2 --quote "识别到的原句" --ocr --note "已对照原图" --json
```

- **先看本地文件。** 无 DOI 或尚未核对身份的 PDF 可以直接用 `ocr --file` 或 `tables --file` 预览。上限为 26 MB、1000 页。通过本机服务处理，`preview_only=true`、`identity_verified=false`。原文件保持原样，结果不会写入全文索引、文献库、笔记或下载队列。需要留存结果时加 `--save`。书目身份仍须单独核实。
- **已核验论文。** `index --ocr` 可在建库时补识别。建库后也可单独用 `ocr`，默认处理去空白后文字少于 50 字符的页。含扫描图和长页眉的混合页可能漏选，给单篇指定 `--pages` 强制识别这些页，或用 `--all-pages` 识别全部页。结果按文件 SHA-256 和页码缓存，重跑会复用，`--rebuild` 可重新识别。长文档宜按页分批。缺少识别环境时普通检索和原有 PDF 阅读仍可用。
- **识别出处。** `find`、`read`、`extract` 和 `notes` 用 `origin=rapidocr` 标记识别内容，`origin=pdf` 表示来自 PDF 文字层。原来的页文本和笔记位置保留。OCR 文字另存，`read` 可同时返回 `ocr_text`、`ocr_lines`、置信度和坐标。识别内容只可作为候选，逐个对照 `read --pages ... --image` 的原图，尤其要核对小数点、负号、单位和上下标。`note --ocr` 核对的是识别文字，不能证明识别正确。识别文字变化后相关旧笔记会提示复核。
- **复杂表格。** 先运行 `tables`，再用 `read --tables` 或 `extract --tables` 读取缓存中的表格。无高级识别缓存时，后两条命令沿用 PyMuPDF。表头默认 1 行，`--header-rows` 支持 1 至 6 行。多行表头用 ` / ` 拼接，`merged_cells` 记录跨行跨列。表格和单元格的坐标对应识别时的页面像素，按返回的 `scale` 换算到 PDF 页。注意原图导出时的缩放可能不同。
- **跨页与导出。** `--join` 只将相邻物理页上列名完整、规范化后相同且在各自页内唯一的表头分组。检查 `continuation_candidate`、表题、脚注、原页及每行的 `page` 和 `table`。同表头也可能来自不同实验，缺重复表头时需手工核对。JSON 留存逐页结构，CSV 按单元格导出。表头选错、识别空白或未发现表格都不能作为阴性证据。

### 引文追踪与增量检索

```text
kytdl research chase <review_id> --ids 1,3 --direction both --limit 20 --json
kytdl research update <review_id> --json
kytdl research update <review_id> --since 2026-11-01 --pages 3 --json
kytdl research update <review_id> --full --pages 5 --json
kytdl research update <review_id> --file 新题录.csv --json
kytdl research history <review_id> --json
kytdl research export <review_id> --json
```

- **引文追踪。** 默认使用已纳入论文，或用 `--ids` 指定 1 至 10 个种子。每次扩展一层，`backward` 查参考文献，`forward` 查引用该文的后续论文，默认 `both`。每篇每方向取 1 至 50 条，默认 20 条。向 OpenAlex 查询种子标识和关联题录，核对题名和标识后再扩展。查看 `changes.runs` 的 `total`、`fetched` 和 `more`，留意接口覆盖和数量限制。重复发现合并记录，保留各个种子和方向。可在 `history.paths` 或导出的 `citation_paths` 核对路径。
- **增量。** `update` 沿用原关键词、年份、开放获取条件和每页条数。按来源分别记录进度，已完成的来源默认回看 7 天，减少边界漏项。PubMed 使用记录创建日期，OpenAlex 使用发表日期，后者会漏掉较早发表但最近才被收录的条目。按需用 `--since` 拉长区间，或 `--full` 按原式重查以补漏和核对撤稿变化。只对这次实际取回的记录检查变化，未返回的旧记录保留。
- **中断与补查。** 各来源每次最多 5 页。遇到 `changes.pending_sources` 时检查 `warnings` 和 `runs`，处理好接口错误后直接再运行 `update <review_id>` 续查。不要重复附加 `--since` 或 `--full`，它们会另开查询窗口。OpenAlex 翻页可能需要服务端配置密钥。若上次初始检索的 `search.history` 仍显示 `more`，先用 `--full` 再续查以补齐历史结果。没有检索式的导入清单可用 `--file` 离线追加，每次最多 2000 行。
- **判断与历史。** 查看 `changes.added`、`duplicates`、`existing`、`retracted` 和 `conflicts`。新记录全部待定，旧序号、理由和决定保留，追加 CSV 即使含有标签也不覆盖。撤稿和标识冲突需要复核。追踪和更新都不会自动纳入、创建下载任务或授权积分。核对后再用 `decide` 与 `collect --ids` 处理需要的条目。`history` 可查看历次更新，`export` 的 JSON 包含操作历史。


## 开发验证

离线 PDF 批量核验、计时和虚构案例检查分别使用 `validate-md`、`benchmark-md`、`challenge-md`。先运行 `kytdl 命令 --help` 检查参数。请使用独立的测试文件和空输出目录。
