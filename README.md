# 文献通互助（WenXianTong）

给文献通一个 DOI 或一份参考文献清单，它会先找本机已核验的 PDF，再查开放获取（OA）全文。仍有缺件时，按你的授权向科研通求助。你可以在命令行运行 `kytdl`，也可以让 Codex 跟进到交付。

[命令行下载](#命令行下载) · [积分与求助](#积分与求助) · [AI 操作指南](AI_GUIDE.md) · [更新记录](CHANGELOG.md)

| 日常命令 | 用途 |
| --- | --- |
| `kytdl get 清单.txt --no-wait` | 交一份清单，取回任务号 |
| `kytdl task status 任务编号` | 看已取得的 PDF、待处理项和积分 |
| `kytdl confirm 批次号` | 只预览可求助的条目和悬赏 |
| `kytdl inbox` | 看新结果和需要处理的事项 |
| `kytdl status` | 看登录、授权、当日支出和暂停原因 |

`kytdl --help` 显示常用命令。`kytdl --help-all` 列出全部命令，包括旧批次的跟踪方式、登录、维护和扩展。

## 安装与更新

Windows 10/11 需要 Python 3.12 或更高版本，以及 Edge 或 Chrome。从 [GitHub 正式版](https://github.com/icymars0815/WenXianTong/releases/latest) 下载文件名以 `-Windows.zip` 结尾的源码包，解压后打开命令提示符（CMD），进入项目目录，从 `install.cmd` 开始。首次安装需要联网下载依赖。

使用 Git 跟随主分支更新时，运行以下命令。

```bat
git clone https://github.com/icymars0815/WenXianTong.git
cd WenXianTong
install.cmd
kytdl start
```

`install.cmd` 会安装基础依赖并自检。本文命令都在项目目录执行。使用 PowerShell 时，将 `install.cmd` 和 `kytdl` 分别写成 `.\install.cmd` 和 `.\kytdl.cmd`。

已有安装请等当前任务结束，执行 `kytdl stop`。使用 Git 的用户可在 `main` 分支运行 `git pull --ff-only`。更新代码后，重新执行 `install.cmd` 和 `kytdl start`。保留原来的 `data/` 目录。新 CLI 检测到不支持预览保护的旧后台会返回 `service_update_required`。等在途操作结束后再重启后台，切勿通过删除队列或登录资料解决版本差异。

## 命令行下载

将引号中的内容替换为 DOI，或准备一份每行一个 DOI 的 `清单.txt`。也可使用完整引用或带 `doi,title,authors,year` 表头的 CSV。没有 DOI 时会按完整题名和作者匹配，提供年份时也会核对年份。

```bat
kytdl get "一篇论文的 DOI" --mode free
kytdl get 清单.txt --brief --no-wait --json
```

第一条只查本地和免费全文。第二条按已有授权处理互助并立即返回。两条命令都会创建可续查的任务，整批命中本地库也有 `task_id`。`--brief` 只精简输出。`--json` 供脚本和 AI 使用。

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

`task_id` 覆盖原清单的每一行，`batch_id` 只覆盖这次新排队的条目。复用在途求助时，`owner_task` 指向原任务。新任务的免费模式和预算不会改变其他任务的授权。旧版的 `import` 和 `oa --download` 固定只查免费来源，`oa` 不加 `--download` 时只查线索。

## 积分与求助

1. 需要科研通时，运行 `kytdl login`。本人完成登录和验证码后运行 `kytdl sync`。软件不读取已保存的旧密码来代填。
2. 用 `kytdl ai on --auto-max 0` 查看逐篇确认规则。只有本人同意后，才用相同参数加 `--confirmed`。首次不指定参数时，程序提议每篇最多自动确认 10 分，每日上限 200 分，保留 50 分。已有设置以 `kytdl ai status` 为准。
3. 用 `kytdl confirm 批次号` 预览推荐条目。也可以加 `--ids 文献编号` 指定范围。核对每篇、合计和预算后，本人同意才用相同参数加 `--preview-id 预览编号 --confirmed`。预览有效期为 5 分钟，只能用一次。单篇改价用 `kytdl confirm 文献编号 --reward 新金额` 重新预览。
4. `get` 可加 `--budget 50 --max-reward 10 --no-paid-download`。任务总额最多 50 分，单篇悬赏最多 10 分，禁用付费高速，保留普通下载。**这些参数只限制支出，不授予消费权限。**

`kytdl ai off` 暂停网站操作。重新开启时，原先未发布的暂停项仍须本人核对。待核实的金额继续占用额度。网站加价超出已同意金额时会暂停，驳回应助由本人决定。

收到应助后优先取件。软件核对书目、PDF 身份和文件摘要。网站已完结、下载到文件、文件可交付分别判断。只按任务中 `done` 且有 `path` 的条目交付。撤稿提示、错件、书目冲突、查询故障和缺失文件会列出待办或原因。

### 恢复提示

若 `kytdl status` 报告从备份恢复，网站操作保持暂停。运行 `kytdl sync`，等待完整同步列表和余额，再运行 `kytdl recover` 查看待核实项。本人逐项核对网站记录和积分后才可用 `kytdl recover --confirmed` 解除该账户的恢复暂停。此操作保留未决记录，旧授权仍需重新确认。

## 按课题交付一份清单

`task create` 与 `get --no-wait` 使用同一套流程。每个任务最多 200 条，以下示例仅查本地和免费来源。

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

## 让 Codex 帮你下载

可以直接按 [AI 操作指南](AI_GUIDE.md#日常下载) 调用本机命令。也可用 `kytdl addons install codex` 安装项目自带的技能，用 `kytdl addons list codex --json` 检查。显示 `installed` 后，在新会话中说明要下载的清单、是否允许互助和预算。显示 `different` 时会保留已有文件，详见[技能更新说明](AI_GUIDE.md#安装和更新文献通技能)。技能安装不授予积分权限。

[可选工具](docs/OPTIONAL_TOOLS.md) 单独说明检索、筛选、Zotero、OCR 和表格提取。日常互助只需要基础安装。

## 数据、许可与开发

后台只监听本机回环地址。本地索引和补录可以离线使用。在线检索会向所选服务提交查询，获取缺失文献时会访问书目、全文或科研通服务。运行数据在 `data/`，其中还包含队列、登录信息和日志，已排除在 Git 版本管理之外。

`kytdl.cmd` 是使用入口。代码按职责放在 `ablesci/` 下。`cli/` 负责命令行，`server/` 负责本机服务，`flow/` 负责队列和流程，`papers/` 负责文献检索、核对和归档，`website/` 负责网站操作，`system/` 负责运行环境。修改后请在项目目录运行本地测试。

```bat
.venv\Scripts\python.exe -m unittest discover -s tests
```

文献通是独立的第三方开源项目，与科研通官方无隶属或授权关系。请遵守著作权法、出版商许可和网站规则。项目采用 GNU AGPL-3.0。[使用声明](DISCLAIMER.md) · [许可证](LICENSE) · [第三方组件](THIRD_PARTY_NOTICES.md) · [开发规则](AGENTS.md)
