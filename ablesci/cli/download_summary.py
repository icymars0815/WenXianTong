"""Small, structured next steps for agents following a persistent download."""
import re


def _id(value):
    # Only application identifiers may become arguments. Never copy a note, title or URL.
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", value)


def brief(report):
    if "papers" not in report:
        return report
    result = {k: v for k, v in report.items() if k not in ("papers", "budget", "created", "name")}
    result["budget"] = {k: v for k, v in report["budget"].items() if k != "entries"}
    tid = report["task_id"]
    papers, actions, previews = [], [], {}
    for row in report["papers"]:
        status, iid = row["status"], row.get("id")
        keys = ("number", "id", "doi", "status", "via", "archive_source", "version", "path", "sha256",
                "duplicate_of", "reason", "reward", "retry", "owner_task", "batch_id", "retracted", "blockers", "source_line")
        paper = {k: row[k] for k in keys if row.get(k)}
        if not row.get("doi"):
            paper["title"] = row.get("title", "")
        papers.append(paper)
        if row.get("duplicate_of") or status in ("done", "screening", "waiting_answer", "requesting", "downloading", "adopting"):
            continue
        owned = _id(tid) and _id(iid) and row.get("owner_task") == row.get("batch_id") == tid
        step = dict(action="inspect", number=row["number"])
        if status == "paused":
            step.update(action="paused", reason=row["reason"], next=row.get("next", "kytdl status --json"))
        elif status == "needs_points":
            if owned and report["mode"] == "auto" and row.get("oa_status") in ("not_oa", "skipped"):
                previews[iid] = row["reward"]
                continue
            step["action"] = "check_original"
        elif status == "needs_check":
            step["action"] = "inspect" if row.get("retracted") else "review_pdf"
            if row.get("via") == "oa":
                step["evidence"] = "oa"
        elif status in ("reference_mismatch", "needs_reference"):
            step["action"] = "check_reference"
        elif status in ("local_miss", "free_miss"):
            step["action"] = "no_match"
        elif status in ("needs_human", "task_budget"):
            step["action"] = "needs_user"
        elif status == "attention" and row.get("oa_status") == "failed":
            step["action"] = "oa_failed"
        if _id(iid) and step["action"] in ("review_pdf", "inspect", "check_original", "needs_user"):
            step["args"] = ["result", iid, "--json"]
        actions.append(step)

    if report.get("export_error"):
        actions.insert(0, dict(action="export", reason=report["export_error"], args=["task", "export", tid, "--json"]))
    if previews:
        budget = result["budget"]
        total = sum(previews.values())
        committed = sum(budget["confirmed_unpublished"].values())
        if budget["remaining"] is not None and total + committed > budget["remaining"]:
            actions.append(dict(action="needs_user", reason="task_budget", ids=list(previews), estimated_points=total))
        else:
            actions.append(dict(action="preview_points", args=["confirm", tid, "--ids", ",".join(previews), "--json"]))
    if report["running"] and _id(tid):
        actions.append(dict(action="watch", args=["task", "watch", tid, "--brief", "--timeout", "60", "--json"]))
    return dict(result, papers=papers, next_actions=actions)


def present(report, command, compact=False, *, no_wait=False):
    """Render one server verdict. Legacy names only add fields, never start more work."""
    if "papers" not in report:
        return report
    small = brief(report)
    if compact:
        return small
    result = dict(report, next_actions=small["next_actions"])
    if command == "task":
        return result
    papers = report["papers"]
    result["count"] = sum(r.get("origin") == "new" and not r.get("duplicate_of") for r in papers)
    result["skipped_duplicates"] = sum(bool(r.get("duplicate_of")) or r.get("origin") == "existing" for r in papers)
    tid = report["task_id"]
    follow = "kytdl task watch " + tid if report["running"] else "kytdl task status " + tid
    hints = [follow] if report["running"] or report.get("needs_action") else []
    if any(r["status"] == "needs_reference" for r in papers):
        result["local_lookup_hint"] = "没有 DOI 时可用 kytdl library find --title 查找候选，核对书目后重试。"
        hints.append(result["local_lookup_hint"])
    if not result.get("next"):
        result["next"] = follow if no_wait or command in ("import", "oa") else hints
    if command == "import":
        for key, status in (("local_hits", "done"), ("reference_conflicts", "reference_mismatch"),
                            ("reference_reviews", "needs_reference")):
            rows = [r for r in papers if r["status"] == status]
            if rows:
                result[key] = rows
    if command == "oa" and papers:
        row = papers[0]
        result.update(started=bool(result["count"] and report["running"]), id=row.get("id"))
        result.update({k: row[k] for k in ("status", "via", "path", "version", "reason") if row.get(k)})
    return result


def _show_status(data):
    auth = data.get("authority") or {}
    state = "忙碌" if data["busy"] else "运行中"
    points = data.get("points") if data.get("points") is not None else "未同步"
    print(f"文献通 {data.get('version') or ''}  {state}  账户 {data.get('active_account_id') or '未知'}  "
          f"队列 {data['papers']} 篇  余额 {points}")
    if auth:
        site = "已开启" if auth["site"] else "已关闭"
        auto = f"每篇最多 {auth['auto_max']} 分" if auth["automatic"] and auth["auto_max"] else "关闭"
        takeover = "开启" if auth["automatic"] else "关闭"
        print(f"网站操作 {site}  接管 {takeover}  免逐篇确认 {auto}  续办 {auth['continuing']}  暂停 {auth['paused']}")
        print(f"今日已扣 {auth['spent_today']}  待核实 {auth['pending_today']}  日限额 {auth['daily_cap'] or '未启用'}")
    if (data.get("publish_gate") or {}).get("blocked"):
        print("暂停新求助  " + (data["publish_gate"].get("reason") or "请先查看已有应助"))
    for row in data.get("needs_user", []) + data.get("pending_ai_review", []):
        print("  ", row.get("id") or "", row.get("reason") or row.get("hint") or "", row.get("next") or "")
    phases = dict(screening="筛查免费全文", awaiting_confirmation="待核对或确认", requesting="求助阶段",
                  monitoring="跟进应助", done="批次已结束，交付请查任务")
    for batch in data.get("batches", []):
        print(f"  批次 {batch['id']}  共 {batch['total']} 篇  {phases.get(batch['phase'], batch['phase'])}")


def _show_confirmation(data):
    if data.get("code") != "preview":
        print(f"已确认 {data.get('confirmed')} 篇，预计 {data.get('estimated_points')} 积分，实际支出请查任务。")
        print(data.get("next", ""))
        return
    print(f"仅预览  批次 {data['batch_id']}  共 {len(data['papers'])} 篇  合计 {data['estimated_points']} 积分")
    print(f"预览编号 {data['preview_id']}  有效期 {data['expires_in']} 秒  "
          f"当前余额 {data['points_now'] if data['points_now'] is not None else '未同步'}")
    for row in data["papers"]:
        prev = row.get("previous_reward")
        price = f"{prev} → {row['reward']}" if prev is not None else str(row["reward"])
        print(f"  {row['id']}  {price} 积分  {row['title']}")
        if row.get("doi") and row["doi"] != row["title"]:
            print("    ", row["doi"])
        if row.get("retracted"):
            print("     有撤稿标记，须本人核实")
        if row.get("version"):
            print("     版本", row["version"])
        budget = row.get("budget") or {}
        if budget.get("id"):
            total, per_paper = budget.get("budget"), budget.get("max_reward")
            print("     任务上限", total if total is not None else "未单设", " 单篇上限",
                  per_paper if per_paper is not None else "未单设", " 禁用付费高速" if budget.get("no_paid_download") else "")
    if data.get("permission") is False or data.get("session") is False:
        print("仍需处理  " + data["next"])
    else:
        print("本人同意范围和金额后，用原参数加 --preview-id", data["preview_id"], "--confirmed")


def display(report, command):
    """Human output for the five primary commands. Never clip a file path, amount or inbox message."""
    if command == "status":
        return _show_status(report)
    if command == "confirm":
        return _show_confirmation(report)
    if command == "inbox":
        for row in report["results"]:
            print(f"  [{row['seq']}] {row['time']}  {row.get('id') or ''}  {row['message']}")
        print(f"未读 {report['unread']}  本次标记已读 {report['acknowledged']}")
        if report.get("next_before"):
            print("更早的消息  kytdl inbox --before", report["next_before"])
        return
    from ablesci.papers.delivery import LABELS

    def summary(task):
        print(f"任务 {task['task_id']}  已取得 {task['done']}/{task['total']} 篇  "
              f"尚未取得 {task['missing']}  其中处理中 {task['running']}  待处理 {task['needs_action']}")
        if task.get("export_error"):
            print("交付未完成  " + task["export_error"])
        if task.get("update_pending"):
            print("待刷新  kytdl task export " + task["task_id"])

    if "tasks" in report:
        if not report["tasks"]:
            print("当前账户还没有文献任务。")
        for task in report["tasks"]:
            if "total" in task:
                summary(task)
            else:
                print("任务", task["task_id"], task.get("export_error", "未取得进度"))
            print("  ", task["name"], task["output"])
        return
    summary(report)
    budget = report["budget"]
    committed = sum(budget["confirmed_unpublished"].values())
    print(f"本任务积分  已扣 {budget['spent']}  待核实 {budget['pending']}  已确认未发布 {committed}")
    print("交付目录  " + report["output"])
    for row in report["papers"]:
        name = row.get("doi") or row.get("title") or "待补书目"
        detail = row["path"] if row["status"] == "done" else row.get("reason", "")
        print(f"  {row['number']}. {LABELS[row['status']]}  {name}  {detail}".rstrip())
        if row.get("retracted"):
            print("     有撤稿标记，请本人核实")
        if row.get("version"):
            print("     文件版本", row["version"])
        if row.get("owner_task") and row["owner_task"] != report["task_id"]:
            print("     由原任务处理并记账", row["owner_task"])
    for step in report.get("next_actions", ()):
        if step.get("args"):
            print("  kytdl " + " ".join(a for a in step["args"] if a != "--json"))
    if report.get("local_lookup_hint"):
        print(report["local_lookup_hint"])
