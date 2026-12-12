"""Bring OCR and complex table candidates into the local index without replacing PDF text."""
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

import pymupdf

from ablesci.flow.core import normalize
from ablesci.papers.research_store import save_files, tokens


ENV = Path(__file__).resolve().parents[2] / ".venv-ocr"
PYTHON = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _render(page, destination, recognize):
    scale = min(2.5, 2200 / max(page.rect.width, page.rect.height, 1))
    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB, alpha=False)
    pix.save(destination)
    words = None
    if not recognize:
        words = []
        for word in page.get_text("words", sort=True):
            rect = pymupdf.Rect(word[:4]) * page.rotation_matrix * pymupdf.Matrix(scale, scale)
            words.append(([(rect.x0, rect.y0), (rect.x1, rect.y0), (rect.x1, rect.y1), (rect.x0, rect.y1)], word[4], 1))
    return words, dict(pixel_width=pix.width, pixel_height=pix.height, scale=scale, coordinates="pixels_top_left")


def _worker(folder, batch):
    if not PYTHON.is_file():
        raise ValueError("缺少本地识别环境，请按 AI_GUIDE.md 用 requirements-ocr.txt 安装到 .venv-ocr")
    try:
        result = subprocess.run([str(PYTHON), "-X", "utf8", str(Path(__file__).with_name("scan_worker.py").resolve())],
                                input=json.dumps(batch), capture_output=True, encoding="utf-8", cwd=folder,
                                env=dict(os.environ, NUMBA_NUM_THREADS="3", POLARS_MAX_THREADS="3", OMP_NUM_THREADS="3"),
                                timeout=240, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        data = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        data = None
    if not isinstance(data, list) or len(data) != len(batch) or not all(isinstance(v, dict) for v in data):
        raise ValueError("本地识别进程失败或超时，请检查独立环境或用 --pages 分批处理")
    return data


def cached(db, digest, page, checksum=None):
    row = db.execute("SELECT * FROM page_analysis WHERE digest=? AND page=?", (digest, page)).fetchone()
    if not row:
        return None
    if _sha(row["result"]) != row["checksum"] or (checksum and checksum != row["source_checksum"]):
        raise ValueError("识别缓存与页文本不一致，请加 --rebuild 重新识别")
    return json.loads(row["result"])


def _save(db, digest, page, checksum, result):
    raw = json.dumps(result, ensure_ascii=False)
    with db:
        db.execute("INSERT OR REPLACE INTO page_analysis VALUES(?,?,?,?,?)", (digest, page, checksum, raw, _sha(raw)))
        db.execute("DELETE FROM ocr_passages WHERE digest=? AND page=?", (digest, page))
        text = result.get("text")
        if text:
            db.execute("INSERT INTO ocr_passages VALUES(?,?,?,?,?)", (digest, page, text, _sha(text), tokens(text)))


def analyze(db, doc, pdf, native, body):
    """Pass only page images (or native word boxes). A completed page is reusable on retry."""
    requested = body.get("pages")
    if requested is not None and (not isinstance(requested, list) or not requested
                                   or any(type(i) is not int or i not in native for i in requested)):
        raise ValueError("识别页码无效或超出文献范围")
    digest = doc["digest"]
    table_mode = body["action"] == "tables"
    jobs, pages = [], {}
    for i in sorted(set(requested or native)):
        text = native[i]
        weak = len("".join(text.split())) < 50
        if not table_mode and not (weak or requested or body.get("all_pages")):
            continue
        prior = None if db is None or body.get("rebuild") else cached(db, digest, i, _sha(text))
        if prior and (table_mode or "lines" in prior):
            pages[i] = dict(prior, reused=True)
        else:
            already_ocr = db is not None and db.execute("SELECT 1 FROM ocr_passages WHERE digest=? AND page=?",
                                                        (digest, i)).fetchone()
            jobs.append((i, not table_mode or weak or bool(already_ocr)))
    for start in range(0, len(jobs), 12):
        chunk = jobs[start:start + 12]
        with tempfile.TemporaryDirectory(prefix="kytdl-pages-") as folder:
            rendered = [_render(pdf[i - 1], Path(folder) / f"{n}.png", recognize)
                        for n, (i, recognize) in enumerate(chunk)]
            output = _worker(folder, [words for words, _ in rendered])
        for (i, recognize), (_, geometry), result in zip(chunk, rendered, output):
            if result.get("error"):
                pages[i] = result
                continue
            source = "rapidocr" if recognize else "pdf"
            result.update(geometry, origin=source, engine="img2table", needs_verification=True)
            if recognize:
                result["text"] = "\n".join(line["text"] for line in result["lines"])
                if not result["text"].strip():
                    result["warning"] = "未识别出文字，请回看原图"
            for table in result["tables"]:
                table.update(geometry, origin=source, engine="img2table")
            if db is not None and not result.get("table_error"):
                _save(db, digest, i, _sha(native[i]), result)
            pages[i] = dict(result, reused=False)
    return [dict(pages[i], page=i, sha256=digest, doi=doc["doi"],
                 read=f"kytdl research read {digest} --pages {i} --image --json" if db is not None else "")
            for i in sorted(pages)]


def headers(table, depth):
    if type(depth) is not int or not 1 <= depth <= 6:
        raise ValueError("表头行数须为 1 至 6")
    skip = depth - int(table.get("external_header", False))
    raw = table["rows"][:skip]
    if table.get("external_header"):
        raw = [table["header"]] + raw
    width = max((len(row) for row in raw), default=0)
    names = []
    for column in range(width):
        cells = [" ".join(str(row[column]).split()) for row in raw if column < len(row) and row[column]]
        names.append(" / ".join(dict.fromkeys(cells)))
    return names, skip


def summarize(pages, depth, join):
    """Group only consecutive, unambiguous repetitions. Always retain original per-page rows."""
    streams, last = [], {}
    for page in pages:
        number = page["page"]
        current = {}
        for index, table in enumerate(page.get("tables", []), 1):
            names, skip = headers(table, depth)
            key = tuple(normalize(n) for n in names)
            unique = sum(tuple(normalize(n) for n in headers(t, depth)[0]) == key
                         for t in page["tables"]) == 1
            eligible = len(key) >= 2 and all(key) and unique
            group = last.get(key) if join and eligible else None
            if not group or group["pages"][-1] != number - 1:
                group = dict(header=names, pages=[], rows=[], continuation_candidate=False, needs_verification=True)
                streams.append(group)
            group["pages"].append(number)
            group["continuation_candidate"] = len(group["pages"]) > 1
            if eligible:
                current[key] = group
            for n, cells in enumerate(table["rows"][skip:], skip + 1):
                group["rows"].append(dict(page=number, table=index, row=n, cells=cells, origin=page["origin"],
                                          read=page["read"], bbox=table["bbox"], cell_boxes=table["cell_boxes"][n - 1]))
        last = current
    return streams


def export(folder, response):
    if "tables" not in response:
        columns = ("sha256", "doi", "page", "text", "confidence", "polygon", "scale", "origin", "read", "needs_verification")
        lines = [dict({key: page.get(key) for key in columns}, **line)
                 for page in response["pages"] for line in page.get("lines", [])]
        return save_files(folder, "ocr", response, columns, lines)
    columns = ("sha256", "doi", "group", "page", "table", "row", "column", "header", "value", "origin",
               "cell_bbox", "read", "needs_verification")
    rows = []
    for index, group in enumerate(response["tables"], 1):
        for row in group["rows"]:
            for col, value in enumerate(row["cells"]):
                rows.append(dict(row, sha256=response["sha256"], doi=response["doi"], group=index, column=col + 1,
                                 header=group["header"][col] if col < len(group["header"]) else "",
                                 value=value, cell_bbox=row["cell_boxes"][col], needs_verification=True))
    return save_files(folder, "tables", response, columns, rows)
