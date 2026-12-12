# 文献通互助（WenXianTong）

给文献通一个 DOI 或一份参考文献清单，它会先找本机已核验的 PDF，再查开放获取（OA）全文。仍有缺件时，按你的授权向科研通求助。你可以在命令行运行 `kytdl`，也可以让 Codex 跟进到交付。

[让 Codex 帮你下载](#让-codex-帮你下载) · [命令行下载](#命令行下载) · [积分与求助](#积分与求助) · [AI 操作指南](AI_GUIDE.md) · [更新记录](CHANGELOG.md)

## 安装与更新

Windows 10/11 需要 Python 3.10 或更高版本，以及 Edge 或 Chrome。打开命令提示符（CMD），运行下面的命令。没有 Git 也可以[下载主分支 ZIP](https://github.com/icymars0815/WenXianTong/archive/refs/heads/main.zip)，解压后进入项目目录，从 `install.cmd` 开始。

```bat
git clone https://github.com/icymars0815/WenXianTong.git
cd WenXianTong
install.cmd
kytdl start
```

`install.cmd` 会安装基础依赖并自检。本文命令都在项目目录执行。使用 PowerShell 时，将 `install.cmd` 和 `kytdl` 分别写成 `.\install.cmd` 和 `.\kytdl.cmd`。

已有安装请等当前任务结束，执行 `kytdl stop`。使用 Git 的用户可在 `main` 分支运行 `git pull --ff-only`。更新代码后，重新执行 `install.cmd` 和 `kytdl start`。保留原来的 `data/` 目录。

## 让 Codex 帮你下载

在项目目录安装一次[文献通技能](ablesci/cli/skills/wenxiantong/SKILL.md)，再检查状态。

```bat
kytdl addons install codex
kytdl addons list codex --json
```

看到 `addons.codex.status` 为 `installed` 后，新开一个 Codex 会话即可用日常语言提要求。也可以用 `$wenxiantong` 明确指定技能。

> $wenxiantong 帮我下载这份清单里的论文。只查免费全文，把已拿到的 PDF 路径和缺件列给我。

> 帮我下载这份清单，先找免费全文。缺的按已有授权求助，这批最多 50 分，每篇最多 10 分，不用付费高速下载。

> 继续上次的文献任务，告诉我还缺哪些、实际扣了多少分。

**安装技能不会开启积分权限。** 技能调用本机的 `kytdl.cmd`，普通下载无需安装 OCR 或 ASReview。其他能运行命令的 AI 助手可直接使用 [AI 操作指南](AI_GUIDE.md#日常下载)。

技能安装时会记下项目的绝对路径。如果移动了项目或更新了技能模板，运行 `kytdl addons list codex --json` 复查。若显示 `different`，安装器会保留现有文件。按[技能更新说明](AI_GUIDE.md#安装和更新文献通技能)检查路径和自定义内容。

## 命令行下载

将引号中的内容替换为 DOI，或准备一份每行一个 DOI 的 `清单.txt`。也可使用完整引用或带 `doi,title,authors,year` 表头的 CSV。没有 DOI 时会按完整题名和作者匹配，提供年份时也会核对年份。

```bat
kytdl get "一篇论文的 DOI" --mode free
kytdl get 清单.txt --brief --no-wait --json
```

第一条只找本地和免费全文。第二条按默认顺序创建一个可续查的任务，立即返回 `task_id`、论文状态和 `next_actions`。已完成的 PDF 可直接按路径取用，整批命中本地库时无需科研通登录、积分或 Zotero。

| 你希望查到哪一步 | 给 `kytdl get` 添加的参数 |
| --- | --- |
| 只查本机已核验的 PDF | `--mode local` |
| 继续查免费全文，禁止新发求助 | `--mode free` |
| 免费渠道未找到时，按已有授权处理求助 | `--mode auto`（默认） |

跟进时把 `任务编号` 换成返回的 `task_id`。如果忘记编号，先运行 `kytdl task list --json`。

```bat
kytdl task status 任务编号 --brief --json
kytdl task watch 任务编号 --brief --timeout 60 --json
kytdl inbox
```

`watch` 超时后后台会继续处理。免费全文查询和发布前书目核验遇到临时网络故障时，后台会先等 1 分钟重试，再失败则等 2 分钟做第二次重试。用 `task status` 查看 `retry.next_at`，无需重复提交清单或确认积分。

沿用 `kytdl get 清单.txt --no-wait --json` 时，只有新排队的论文有 `batch_id`，用 `kytdl watch 批次号 --json` 跟进。需要保留整份清单和交付目录时，加上 `--brief` 或用下方的 `task create`。

## 积分与求助

1. 需要科研通时，运行 `kytdl login`，本人在浏览器中完成登录和验证码。
2. 运行 `kytdl ai on` 阅读接管规则。决定授权后再运行 `kytdl ai on --confirmed`。默认每篇最多自动确认 10 分，每日上限 200 分，保留 50 分。希望逐篇决定可设置 `--auto-max 0`。
3. 可给 `get` 或 `task create` 加 `--budget 50 --max-reward 10 --no-paid-download`，将本任务总额限制为 50 分、单篇悬赏限制为 10 分，并禁用付费高速下载。**这些参数只限制支出，不授予消费权限。** 复用其他任务的条目时沿用原任务的授权和预算。

发布前会通过 Crossref 或 PubMed 核对原始 DOI、标题和已提供的作者。查询故障导致免费来源或书目无法核实，会暂停自动求助。网站要求加价超出授权或达到额度时，先查看 `kytdl status` 或收件箱再决定。下载后会核对 PDF 身份，驳回应助文件由你决定。详见 [AI 操作指南](AI_GUIDE.md)。

## 按课题交付一份清单

想把一次检索的文献、缺件和积分记录留在同一处，可以创建任务。下面的例子只查本地库和免费来源。

```bat
kytdl task create 清单.csv --name "综述第一批" --mode free --output "D:\文献\综述第一批" --json
kytdl task list --json
kytdl task status 任务编号 --json
kytdl task review 任务编号 --json
kytdl task export 任务编号 --json
```

即使整批命中本地库也会返回 `task_id`。按输入顺序查看 `文献清单.xlsx`，未取得的记录另列在 `尚未获取的文献.xlsx`。同一份 PDF 在任务的 `文献PDF` 目录只复制一次。交付目录还包括下载报告、BibTeX、RIS 和机器可读清单。后续取得文件时后台会更新交付目录，已手动修改的文件会保留并提示冲突。请指定新目录或空目录，省略 `--output` 时使用 `data/deliveries/<任务编号>/`。

## 查自己的文献库

```bat
kytdl library find "题名中的关键词"
kytdl library find --doi "一篇论文的 DOI" --json
```

核对通过的免费全文和科研通应助 PDF 会自动复制到项目的 `data/literature/`。PDF 按发表年份分目录，年份未知的放在 `unknown/`。根目录的 **`list.csv`** 可直接用 Excel 打开，每条记录包含题名、DOI、已有的作者与期刊信息、相对路径、来源、归档时间和文件哈希。备份或迁移文献库时，把整个 `literature` 文件夹一起复制到目标安装的 `data/` 下。

查询结果中的 `pdf_absolute_path` 是文件的完整路径。交付前检查 `file_status` 的值。`available` 表示文件与核对时一致，`missing` 表示文件已移走，`changed` 表示内容发生变化。关键词查询可以列出多篇候选，适合只记得部分题名时挑选。

### 把以前下载的 PDF 补进库

```bat
kytdl library backfill
kytdl library backfill --apply
```

第一条预览历史任务中哪些 PDF 有可用的核对记录。第二条复制符合条件的文件并更新清单，原下载文件保留。重复运行会跳过已归档文件。丢失的副本可以从核对一致的原件恢复。同一 DOI 出现不同文件时，报告会列出冲突，方便你检查。

### 单独使用 Zotero

文献通本地库默认启用，所有 PDF 和清单只存本机。若还希望查询 Zotero 个人库或另存附件，请打开 Zotero，运行 `kytdl zotero status` 查看连接。运行 `kytdl zotero on` 预览设置，同意后执行 `kytdl zotero on --confirmed`。关闭 Zotero 后仍可正常归档和查询文献通本地库。

## 可选研究功能

可以用 `kytdl search "关键词"` 搜索 OpenAlex，或加 `--source pubmed` 搜索 PubMed。检索结果会标出本地库存。

运行 `kytdl addons list` 查看安装情况。需要扫描件和复杂表格时运行 `kytdl addons install ocr`，需要主动学习排序时运行 `kytdl addons install asreview`。这两个命令会用 Python 3.12 准备独立环境并检查依赖。普通下载不需要安装它们。

### 从检索到原文笔记

已有 PDF 时，可以直接按任务或整个本地库建立全文索引。完成后按关键词查原文，每个命中都带文件摘要、物理页码和回看原图的命令。

```bat
kytdl research index --library --json
kytdl research find "fermentation" --limit 5 --json
kytdl research docs --json
```

准备新综述时，用 `kytdl research search "检索词" --json` 同时查 OpenAlex 和 PubMed，或用 `kytdl research import 清单.csv --json` 离线导入。筛选清单保留题录来源、筛选理由和修改历史。标记纳入后，`research collect` 可创建只查本地或免费全文的任务。检索、排序和笔记都不会批准积分消费。

默认使用本地全文检索和 PyMuPDF。可选的 ASReview 按已有纳排判断排序，表格提取结果和扫描页仍需回看原图。详见 [筛选、全文和笔记操作](AI_GUIDE.md#研究清单与全文证据) 与 [同类项目评估](docs/RESEARCH_PROJECT_COMPARISON.md)。

### 扫描件、跨页表格与检索更新

本机可选识别环境使用 RapidOCR 和 img2table。第一次部署见[安装与使用](AI_GUIDE.md#扫描件与复杂表格)。以下命令可直接查看本地 PDF，不会把未核验的文件加入知识库。

```bat
kytdl research ocr --file "扫描件.pdf" --save --json
kytdl research tables --file "扫描件.pdf" --pages 3-4 --header-rows 2 --join --save --json
```

已核验的文献可用 `kytdl research index --library --ocr --json` 补识别，检索结果中的 `origin=rapidocr` 需要对照原图。对已有筛选清单，用 `kytdl research chase <review_id>` 追踪已纳入论文的参考文献及后续引用，用 `kytdl research update <review_id>` 追加检索结果。原有判断保留，新记录先进入待定。详见[引文追踪与增量检索](AI_GUIDE.md#引文追踪与增量检索)。

## 数据、许可与开发

后台只监听本机回环地址。本地索引和补录可以离线使用。在线检索会向所选服务提交查询，获取缺失文献时会访问书目、全文或科研通服务。运行数据在 `data/`，其中还包含队列、登录信息和日志，已排除在 Git 版本管理之外。

`kytdl.cmd` 是使用入口。代码按职责放在 `ablesci/` 下。`cli/` 负责命令行，`server/` 负责本机服务，`flow/` 负责队列和流程，`papers/` 负责文献检索、核对和归档，`website/` 负责网站操作，`system/` 负责运行环境。修改后请在项目目录运行本地测试。

```bat
.venv\Scripts\python.exe -m unittest discover -s tests
```

文献通是独立的第三方开源项目，与科研通官方无隶属或授权关系。请遵守著作权法、出版商许可和网站规则。项目采用 GNU AGPL-3.0。[使用声明](DISCLAIMER.md) · [许可证](LICENSE) · [第三方组件](THIRD_PARTY_NOTICES.md) · [开发规则](AGENTS.md)
