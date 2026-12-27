"""Local project exports. Only replace files whose last generated digest still matches."""
import hashlib
import io
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

from ablesci.website.download_lines import safe_filename


def destination(data_root, value, tid):
    data = Path(data_root).resolve()
    if value is None:
        path = data / "deliveries" / tid
    else:
        if not isinstance(value, str) or not Path(value).is_absolute() or value.startswith(("\\\\", "//")):
            raise ValueError("交付目录须为本机绝对路径")
        path = Path(value)
        if path.resolve().is_relative_to(data):
            raise ValueError("请指定数据目录以外的交付目录")
    if any(parent.is_symlink() or (hasattr(parent, "is_junction") and parent.is_junction())
           for parent in (path, *path.parents)) or (path.exists() and (not path.is_dir() or any(path.iterdir()))):
        raise ValueError("请指定空目录或新目录，不能使用重定向目录")
    return path.resolve()


def _sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write(root, name, files, content=None, *, source=None, sha=None):
    path = root / name
    if path.resolve() != path or not path.is_relative_to(root):
        raise ValueError("交付路径包含重定向，已停止写入")
    path.parent.mkdir(exist_ok=True, parents=True)
    digest = sha or hashlib.sha256(content).hexdigest()
    if path.exists():
        current = _sha(path)
        if current == digest:
            files[name] = digest
            return
        if files.get(name) != current or source:
            raise ValueError("交付文件已被修改，保留原文件，请移开后再次导出 " + name)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            tmp = Path(handle.name)
            if source:
                with Path(source).open("rb") as src:
                    for chunk in iter(lambda: src.read(1024 * 1024), b""):
                        handle.write(chunk)
            else:
                handle.write(content)
        if _sha(tmp) != digest:
            raise ValueError("复制期间文件发生变化，请重新核对 " + name)
        if path.resolve() != path or (path.exists() and _sha(path) != files.get(name)):
            raise ValueError("交付文件已变化，停止写入 " + name)
        os.replace(tmp, path)
        files[name] = digest
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


LABELS = {"done": "已取得", "local_miss": "本地未命中", "free_miss": "未找到免费全文", "screening": "正在筛查",
          "requesting": "等待发布", "waiting_answer": "等待应助", "downloading": "正在下载", "adopting": "正在核对并保存", "needs_human": "需本人验证",
          "needs_points": "待确认悬赏", "needs_check": "待核对文件", "reference_mismatch": "引用与书目不符",
          "needs_reference": "待补充引用", "task_budget": "任务额度受限", "download_failed": "下载中断",
          "file_unavailable": "文件不可用", "attention": "需处理", "paused": "已暂停"}


COLUMNS = [
    ("number", "序号", 8), ("title", "标题", 52), ("doi", "DOI", 32), ("authors", "作者", 30),
    ("year", "年份", 9), ("journal", "期刊", 25), ("label", "状态", 20), ("reason", "说明", 40),
    ("next", "下一步", 34), ("via", "来源", 17), ("version", "版本", 18),
    ("verification", "身份核对", 19), ("quality", "文件检查", 22), ("pages", "页数", 9),
    ("retraction", "撤稿提示", 14), ("pdf", "交付文件", 56), ("sha256", "SHA-256", 68),
    ("origin", "导入结果", 18), ("duplicate_of", "重复自序号", 13), ("id", "条目编号", 18),
    ("spent", "已消费", 10), ("pending", "待核实积分", 13), ("original", "原始引用", 60), ("source_line", "原始行号", 10)
]


def _xlsx(rows):
    """One filterable, frozen-header worksheet with inline text, including values beginning with '='."""
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    pkg = "http://schemas.openxmlformats.org/package/2006/relationships"
    mime = "application/vnd.openxmlformats-officedocument.spreadsheetml."
    def cell(n, j, value):
        address = chr(65 + j) + str(n)
        if type(value) is int:
            return f'<c r="{address}"><v>{value}</v></c>'
        value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "", str(value or ""))[:16000]
        return f'<c r="{address}" t="inlineStr"><is><t xml:space="preserve">{escape(value)}</t></is></c>'
    columns = "".join(f'<col min="{n}" max="{n}" width="{w}" customWidth="1"/>' for n, (_, _, w) in enumerate(COLUMNS, 1))
    head = {k: title for k, title, _ in COLUMNS}
    lines = []
    for n, row in enumerate([head] + rows, 1):
        cells = "".join(cell(n, j, row.get(k)) for j, (k, _, _) in enumerate(COLUMNS))
        lines.append(f'<row r="{n}">{cells}</row>')
    sheet = (f'<worksheet xmlns="{ns}"><sheetViews><sheetView workbookViewId="0">'
             '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
             f'<cols>{columns}</cols><sheetData>{"".join(lines)}</sheetData>'
             f'<autoFilter ref="A1:{chr(64 + len(COLUMNS))}{len(lines)}"/></worksheet>')
    parts = {
        "[Content_Types].xml": '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        f'<Override PartName="/xl/workbook.xml" ContentType="{mime}sheet.main+xml"/>'
        f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{mime}worksheet+xml"/></Types>',
        "_rels/.rels": f'<Relationships xmlns="{pkg}"><Relationship Id="rId1" Type="{rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<workbook xmlns="{ns}" xmlns:r="{rel}"><sheets><sheet name="文献清单" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{pkg}"><Relationship Id="rId1" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml": sheet,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, xml in parts.items():
            z.writestr(zipfile.ZipInfo(name), xml.encode(), compress_type=zipfile.ZIP_DEFLATED)
    return buf.getvalue()


def _plain(value):
    return " ".join(str(value or "").split())


def _bib(value):
    return re.sub(r"([&#%_$])", r"\\\1", re.sub(r"[{}\\]", " ", _plain(value)))


def _citations(rows):
    bib, ris, seen = [], [], set()
    for row in rows:
        key = row.get("doi") or (row["title"], row["authors"], row["year"])
        if not (row["title"] or row["doi"]) or key in seen or row["status"] == "reference_mismatch":
            continue
        seen.add(key)
        authors = [_plain(s) for s in row["authors"].split(";") if s.strip()]
        values = [("title", "TI", row["title"]), ("doi", "DO", row["doi"]),
                  ("journal", "JO", row["journal"]), ("year", "PY", row["year"])]
        fields = [name + " = {" + _bib(v) + "}" for name, _, v in values if v]
        if authors:
            fields.append("author = {" + _bib(" and ".join(authors)) + "}")
        bib.append("@article{kytdl%03d,\n  " % row["number"] + ",\n  ".join(fields) + "\n}\n")
        ris.append("\n".join(["TY  - JOUR"] + [tag + "  - " + _plain(v) for _, tag, v in values if v]
                             + ["AU  - " + a for a in authors] + ["ER  -", ""]))
    return "\n".join(bib).encode(), "\n".join(ris).encode()


def filename(row):
    author = row["authors"].split(";")[0].strip() or "佚名"
    author = author.split(",")[0].split()[-1] if author.split(",")[0].strip() else "佚名"
    label = "%03d - %s - %s - %s" % (row["number"], author[:22], row["year"] or "年份未知", row["title"] or row["doi"])
    return "文献PDF/" + safe_filename(re.sub(r"[\\/]", "_", label)[:105]) + ".pdf"


def export(report, files):
    root = Path(report["output"])
    if root.resolve() != root:
        raise ValueError("交付目录已重定向，请核对目录")
    pdf_folder = root / "文献PDF"
    if pdf_folder.resolve() != pdf_folder:
        raise ValueError("PDF 目录已重定向，请核对目录")
    pdf_folder.mkdir(parents=True, exist_ok=True)
    copies = {}
    for row in report["papers"]:
        check = row["completeness"]
        row.update(quality={"no_issue_detected": "未发现异常", "review": "需复核"}.get(check.get("status"), "尚未检查"),
                   pages=check.get("pages"), retraction="有标记，请复核" if row["retracted"] else "未见标记")
        if row["status"] == "done":
            digest = row["sha256"]
            if digest not in copies:
                name = row["pdf"]
                _write(root, name, files, source=row["path"], sha=digest)
                copies[digest] = name
            row["pdf"] = copies[digest]
    rows = report["papers"]
    missing = [r for r in rows if r["status"] != "done"]
    bib, ris = _citations(rows)
    budget = report["budget"]
    md = [f"# {_plain(report['name'])}", "", f"任务 {report['task_id']}，共 {len(rows)} 条，取得 {report['done']} 条，"
          f"交付 {len(copies)} 份不同 PDF，尚未取得 {len(missing)} 条。", "",
          f"已消费 {budget['spent']} 积分，待核实 {budget['pending']} 积分。"
          + (f"任务上限 {budget['limit']} 积分。" if budget["limit"] is not None else "沿用账户额度。"),
          "", "身份核对和全文可读性分列。逐页渲染及首尾检查通过仍可能存在缺页。未见撤稿标记仅代表已有记录。",
          "", "## 尚未取得", ""]
    md.extend(f"- {r['number']:03d} {_plain(r['title'] or r['doi'] or r['original'])}　{r['label']}　"
              f"{_plain(r['reason'])}　{_plain(r['next'])}" for r in missing)
    if not missing:
        md.append("已全部取得。")
    md.extend(["", "## 已交付文件", ""])
    md.extend(f"- {_plain(r['pdf'])}　{r['doi']}　{r['version'] or '版本未知'}　{r['via']}"
              for r in rows if r["status"] == "done" and not r["duplicate_of"])
    if not copies:
        md.append("尚未取得可交付的 PDF。")
    if budget["entries"]:
        md.extend(["", "## 积分明细", ""])
        for e in budget["entries"]:
            kind = "悬赏" if e["operation"] == "publish" else "高速下载"
            md.append(f"- {e['day']}　{e['id']}　{kind} {e['point']} 分　{'待核实' if e['pending'] else '已消费'}")
    report["pdf_count"] = len(copies)
    for name, content in [
        ("文献清单.xlsx", _xlsx(rows)), ("尚未获取的文献.xlsx", _xlsx(missing)),
        ("references.bib", bib), ("references.ris", ris), ("下载报告.md", ("\n".join(md) + "\n").encode()),
        ("manifest.json", json.dumps(report, ensure_ascii=False, indent=2).encode())
    ]:
        _write(root, name, files, content)
