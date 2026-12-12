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
                "duplicate_of", "reason", "reward", "retry")
        paper = {k: row[k] for k in keys if row.get(k)}
        if not row.get("doi"):
            paper["title"] = row.get("title", "")
        papers.append(paper)
        if row.get("duplicate_of") or status in ("done", "screening", "waiting_answer", "requesting", "downloading"):
            continue
        owned = _id(tid) and _id(iid) and row.get("owner_task") == row.get("batch_id") == tid
        step = dict(action="inspect", number=row["number"])
        if status == "needs_points":
            if owned and report["mode"] == "auto" and row.get("oa_status") in ("not_oa", "skipped"):
                previews[iid] = row["reward"]
                continue
            step["action"] = "check_original"
        elif status == "needs_check":
            step["action"] = "review_pdf"
            if row.get("via") == "oa":
                step["evidence"] = "oa"
        elif status in ("reference_mismatch", "needs_reference"):
            step["action"] = "check_reference"
        elif status in ("local_miss", "free_miss"):
            step["action"] = "no_match"
        elif status in ("needs_human", "task_budget"):
            step["action"] = "needs_user"
        elif status == "attention" and owned and row.get("oa_status") == "failed":
            step["action"] = "oa_failed"
        if _id(iid) and step["action"] in ("review_pdf", "inspect", "check_original", "needs_user"):
            step["args"] = ["result", iid, "--json"]
        actions.append(step)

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
