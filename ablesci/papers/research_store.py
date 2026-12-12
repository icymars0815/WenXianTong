"""Account-local workspace for screening, source text and page-bound notes."""
import csv
import hashlib
import json
import re
import sqlite3
import uuid
from contextlib import contextmanager

from ablesci.flow.core import normalize, now


SCHEMA = """
CREATE TABLE IF NOT EXISTS reviews(
  id TEXT PRIMARY KEY, created TEXT NOT NULL, name TEXT NOT NULL, metadata TEXT NOT NULL, records TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS decisions(
  review TEXT NOT NULL, number INTEGER NOT NULL, label TEXT NOT NULL, reason TEXT NOT NULL, updated TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS history ON decisions(review, number);
CREATE TABLE IF NOT EXISTS discoveries(review TEXT NOT NULL, detail TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS discovery_review ON discoveries(review);
CREATE TABLE IF NOT EXISTS documents(
  digest TEXT PRIMARY KEY, doi TEXT NOT NULL, title TEXT NOT NULL, source TEXT NOT NULL,
  pages INTEGER NOT NULL, warnings TEXT NOT NULL, version TEXT NOT NULL, indexed TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS by_doi ON documents(doi);
CREATE TABLE IF NOT EXISTS collections(
  name TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(name,digest));
CREATE VIRTUAL TABLE IF NOT EXISTS passages USING fts5(
  digest UNINDEXED, page UNINDEXED, original UNINDEXED, checksum UNINDEXED, body, tokenize='unicode61');
CREATE TABLE IF NOT EXISTS notes(
  id TEXT PRIMARY KEY, digest TEXT NOT NULL, page INTEGER NOT NULL, begin INTEGER NOT NULL,
  quote TEXT NOT NULL, note TEXT NOT NULL, tag TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS page_analysis(
  digest TEXT NOT NULL, page INTEGER NOT NULL, source_checksum TEXT NOT NULL,
  result TEXT NOT NULL, checksum TEXT NOT NULL, PRIMARY KEY(digest,page));
CREATE VIRTUAL TABLE IF NOT EXISTS ocr_passages USING fts5(
  digest UNINDEXED, page UNINDEXED, original UNINDEXED, checksum UNINDEXED, body, tokenize='unicode61');
CREATE TABLE IF NOT EXISTS ocr_notes(id TEXT PRIMARY KEY, page_checksum TEXT NOT NULL);
"""


def home(store, active):
    root = store.root.resolve()
    folder = root / "research" / hashlib.sha256(active.encode()).hexdigest()[:24]
    if folder.resolve() != folder:
        raise ValueError("研究目录不能重定向")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


@contextmanager
def workspace(store, active):
    file = home(store, active) / "research.sqlite3"
    if file.resolve() != file:
        raise ValueError("知识库路径不可重定向")
    db = sqlite3.connect(file, timeout=15)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute("PRAGMA temp_store=MEMORY")
            db.executescript(SCHEMA)
            yield db
    except sqlite3.Error as exc:
        if "fts5" in str(exc).lower():
            raise ValueError("当前 Python 的 SQLite 缺少 FTS5，请使用支持 FTS5 的 Python") from None
        raise ValueError("无法读写研究库，请检查磁盘空间及文件占用") from None
    finally:
        db.close()


def tokens(text):
    """Keep the original evidence intact, break unspaced CJK strings for SQLite's unicode tokenizer."""
    return " ".join(re.sub(r"([\u3400-\u9fff])", r" \1 ", normalize(text)).split())


def alternatives(text):
    """Use OR on Windows to avoid requiring a shell-escaped pipe."""
    return [part.strip() for part in re.split(r"\s+OR\s+|\|", text)]


def expression(query, *, exact=False, any_term=False):
    if not isinstance(query, str) or not query.strip() or len(query) > 1000:
        raise ValueError("请输入 1 至 1000 字检索词")
    parts = [query] if exact else re.findall(r"[^\W_]+", query)
    terms = list(dict.fromkeys(tokens(p) for p in parts if tokens(p)))
    if not terms or len(terms) > 64:
        raise ValueError("检索词须含有效文字且不超过 64 项")
    return (" OR " if any_term else " AND ").join('"' + p + '"' for p in terms)


def save_files(folder, name, payload, fields, rows):
    """Use fresh paths for human editing. Do not let imported text become a spreadsheet formula."""
    out = folder / (name + "-" + uuid.uuid4().hex[:12])
    out.mkdir()
    js, table = out / (name + ".json"), out / (name + ".csv")
    js.write_text(json.dumps(dict(payload, exported=now()), ensure_ascii=False, indent=2), encoding="utf-8")

    def cell(value):
        value = "" if value is None else str(value)
        return "'" + value if value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")) else value

    with table.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(fields)
        for row in rows:
            writer.writerow([cell(row.get(field)) for field in fields])
    return dict(json_path=str(js), csv_path=str(table))
