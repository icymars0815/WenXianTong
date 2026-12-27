"""Searchable local copies of acquired PDFs whose identity has been verified."""
import csv
import hashlib
import os
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath

from ablesci.flow.core import DOI_RE, doi_value, normalize, now, review_blockers, site_url, item_retracted
from ablesci.website.download_lines import safe_filename
from ablesci.website.reference_check import author_matches, title_agrees


FIELDS = ("doi", "title", "authors", "journal", "year", "pdf_path", "sha256", "source",
          "item_id", "verification", "version", "archived_at")
TRACKED_FIELDS = frozenset({"source", "status", "done_via", "owned", "assist_url", "pdf", "doi", "expected_doi",
                           "verification", "ai_verification", "adopt_action", "reject_action"})
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_YEAR = re.compile(r"[12][0-9]{3}\Z")
_DOI_PREFIX = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.I)
_CSV_SPECIAL_PREFIXES = ("'", "=", "+", "-", "@", "＝", "＋", "－", "＠")


class ArchiveConflict(ValueError):
    """An existing indexed copy or path needs a human decision."""


def _root(data_root):
    data = Path(data_root).resolve()
    root = data / "literature"
    if root.resolve() != root:
        raise ValueError("本地文献库目录不能是重定向目录")
    return root


def _relative_file(root, value):
    if not isinstance(value, str) or not value:
        return None
    posix, windows = PurePosixPath(value.replace("\\", "/")), PureWindowsPath(value)
    if posix.is_absolute() or windows.drive or ":" in value or ".." in posix.parts:
        return None
    path = root.joinpath(*posix.parts)
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return path if resolved == path and path != root else None


def resolve_pdf(data_root, row):
    """Resolve a library-relative PDF path. A safely resolved path may be missing."""
    path = _relative_file(_root(data_root), row.get("pdf_path"))
    return path if path and path.suffix.lower() == ".pdf" else None


def _pdf_digest(path, output=None):
    digest = hashlib.sha256()
    with path.open("rb") as file:
        chunk = file.read(1024)
        if b"%PDF-" not in chunk:
            return ""
        while chunk:
            digest.update(chunk)
            if output is not None:
                output.write(chunk)
            chunk = file.read(1024 * 1024)
    return digest.hexdigest()


def file_status(data_root, row):
    path = resolve_pdf(data_root, row)
    if not path:
        return "invalid_path"
    try:
        if not path.is_file():
            return "missing"
        expected = row.get("sha256")
        if not isinstance(expected, str) or not _SHA.fullmatch(expected):
            return "changed"
        return "available" if _pdf_digest(path) == expected else "changed"
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"


def _encode_cell(value):
    # Excel treats a quoted CSV field with a leading formula character as a formula.
    return "'" + value if value.startswith(_CSV_SPECIAL_PREFIXES) else value


def _decode_cell(value):
    if value.startswith("'") and value[1:].startswith(_CSV_SPECIAL_PREFIXES):
        return value[1:]
    return value


def _index(root):
    path = _relative_file(root, "list.csv")
    if path is None:
        raise ValueError("本地文献索引路径无效")
    return path


def _rows(root):
    try:
        with _index(root).open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle, strict=True)
            if tuple(reader.fieldnames or ()) != FIELDS:
                raise ValueError("本地文献索引表头无效")
            entries = []
            for row in reader:
                if None in row or any(value is None for value in row.values()):
                    raise ValueError("本地文献索引行格式无效")
                entries.append({key: _decode_cell(value) for key, value in row.items()})
            return entries
    except FileNotFoundError:
        return []
    except (csv.Error, UnicodeError):
        raise ValueError("本地文献索引不是有效的 UTF-8 CSV") from None


def rows(data_root):
    return _rows(_root(data_root))


def find(data_root, query="", doi="", title="", year=None, limit=50):
    """List matching entries, including entries with missing or changed files."""
    if limit <= 0:
        return []
    doi_filter = doi_value(doi)
    if doi and not doi_filter:
        raise ValueError("DOI 无效")
    candidate = _DOI_PREFIX.sub("", query.strip())
    query_doi = doi_value(candidate) if DOI_RE.fullmatch(candidate) else ""
    if query_doi and doi_filter and query_doi != doi_filter:
        return []
    doi_filter = doi_filter or query_doi
    keywords = [] if query_doi else normalize(query).split()
    title_filter = normalize(title)
    results = []
    for row in rows(data_root):
        if (doi_filter and row["doi"] != doi_filter or title_filter and title_filter not in normalize(row["title"])
                or year is not None and row["year"] != str(year)):
            continue
        haystack = normalize(" ".join(row[key] for key in ("doi", "title", "authors", "journal", "year", "source")))
        if not all(word in haystack for word in keywords):
            continue
        results.append(dict(row, file_status=file_status(data_root, row)))
        if len(results) >= limit:
            break
    return results


def _title_matches(ref, title_index):
    title = ref.get("title") or ""
    authors = ref.get("authors") or []
    year = ref.get("year")
    if not title or not isinstance(authors, (list, tuple)) or not any(authors):
        return []
    hits = []
    for row in title_index.get(normalize(title), []):
        if year not in ("", None) and row["year"] != str(year):
            continue
        known = row["authors"].split(";")
        if (title_agrees(title, row["title"]) and
                all(any(author_matches(cited, name) for name in known) for cited in authors if cited)):
            hits.append(row)
    return hits


def match_many(data_root, refs):
    """Return verified file matches in reference order, reading the CSV once."""
    refs = list(refs)
    if not refs:
        return []
    doi_index, title_index = {}, {}
    for row in rows(data_root):
        doi_index.setdefault(row["doi"], []).append(row)
        title_index.setdefault(normalize(row["title"]), []).append(row)
    results = []
    available = {}
    for ref in refs:
        if ref.get("doi"):
            hits = doi_index.get(doi_value(ref["doi"]), [])
        else:
            hits = _title_matches(ref, title_index)
        row = None
        if len(hits) == 1:
            hit = hits[0]
            title = ref.get("title")
            if not ref.get("doi") or not title or title_agrees(title, hit["title"]):
                doi = hit["doi"]
                if doi not in available:
                    available[doi] = file_status(data_root, hit) == "available"
                if available[doi]:
                    row = hit
        results.append(row)
    return results


def lookup(data_root, doi):
    """Return the first usable exact-DOI match. A title alone cannot confirm identity."""
    return match_many(data_root, [{"doi": doi}])[0] if doi_value(doi) else None


def _source(item):
    if item.get("source") == "import" and item.get("done_via") == "oa" and item.get("status") == "checked":
        return "oa"
    if (item.get("source") == "website" and item.get("owned")
            and item.get("status") in ("downloaded", "checked", "adopted", "published")
            and (item.get("reject_action") or {}).get("status") not in ("attempted", "uncertain", "confirmed")):
        try:
            if site_url(item.get("assist_url") or "", "/assist/detail"):
                return "website"
        except ValueError:
            pass
    return None


def _verification_kind(item, source):
    verification = item.get("verification") or {}
    if (verification.get("bibliography") or {}).get("status") == "mismatch":
        return None
    if verification.get("status") == "identity_match" and not review_blockers(verification):
        return "identity_match"
    if verification.get("status") not in ("review", "conflict"):
        return None
    # Reuse the existing acceptance evidence checks, independent of website action phase.
    from ablesci.flow.pipeline import ai_adopt_ok, local_match_ok, oa_auto_keep_ok
    if source == "website":
        evidence = dict(item, adopt_action=None)
        if ai_adopt_ok(evidence):
            return "ai_verified"
        if (item.get("adopt_action") or {}).get("status") == "confirmed" and local_match_ok(evidence):
            return "local_match"
    if source == "oa":
        if (item.get("ai_verification") or {}).get("source") == "oa_review" and ai_adopt_ok(item):
            return "ai_verified"
        if oa_auto_keep_ok(dict(item, done_via=None, status="oa_review")):
            return "local_match"
    return None


def tracking_key(item):
    """Cheap archive eligibility for queue updates. File checks happen in the worker."""
    source = _source(item)
    pdf = item.get("pdf")
    verification = item.get("verification") or {}
    digest = verification.get("sha256")
    if item_retracted(item) or not source or not isinstance(pdf, str) or not pdf or not isinstance(digest, str) or not _SHA.fullmatch(digest):
        return None
    doi = doi_value(item.get("doi") or "")
    expected = doi_value(item.get("expected_doi") or "")
    if not doi or (expected and doi != expected):
        return None
    observed = {doi_value(value) for value in verification.get("primary_dois") or []} - {""}
    if observed and doi not in observed and (item.get("ai_verification") or {}).get("doi") != doi:
        return None
    kind = _verification_kind(item, source)
    return (pdf, digest, doi, source, kind) if kind else None


def _text(value):
    return " ".join(str(value or "").split())


def _candidate(data_root, item):
    key = tracking_key(item)
    if not key:
        return None
    pdf, digest, doi, source, verification = key
    data = Path(data_root).resolve()
    src = _relative_file(data, pdf)
    expected_folder = "oa" if source == "oa" else "downloads"
    if (not src or src.suffix.lower() != ".pdf"
            or src.relative_to(data).parts[0] != expected_folder or not src.is_file()):
        return None
    metadata = item.get("metadata") or {}
    metadata_ref = item.get("metadata_ref") or {}
    bibliography = (item.get("verification") or {}).get("bibliography") or {}
    reference = item.get("submitted_reference") or {}
    year = next((str(value) for value in (bibliography.get("reference_year"), metadata_ref.get("year"),
                                         metadata.get("year"), item.get("year"), reference.get("year"))
                 if _YEAR.fullmatch(str(value))), "")
    title = _text(bibliography.get("reference_title") or item.get("expected_title") or item.get("title") or doi)
    author_names = (bibliography.get("reference_authors") or metadata_ref.get("authors")
                    or metadata.get("authors") or item.get("authors"))
    authors = "; ".join(_text(name) for name in author_names if name) if isinstance(author_names, (list, tuple)) else _text(author_names)
    journal = _text(bibliography.get("reference_journal") or item.get("journal") or metadata.get("journal") or metadata_ref.get("journal"))
    label = safe_filename(re.sub(r"[\\/]", "_", title)[:75], limit=75) or "paper"
    doi_key = hashlib.sha256(doi.encode("utf-8")).hexdigest()[:12]
    rel = f"{year or 'unknown'}/{label}-{doi_key}-{digest[:16]}.pdf"
    row = dict(doi=doi, title=title, authors=authors, journal=journal, year=year, pdf_path=rel,
               sha256=digest, source=source, item_id=_text(item.get("id")), verification=verification,
               version=_text((item.get("ai_verification") or {}).get("document_version") or
                             (item.get("oa_check") or {}).get("version")), archived_at="")
    return src, row


def archive_row(data_root, item):
    """Return the proposed row only when source path and hash are verified."""
    candidate = _candidate(data_root, item)
    if candidate:
        src, row = candidate
        try:
            if _pdf_digest(src) == row["sha256"]:
                return row
        except FileNotFoundError:
            pass
    return None


def eligible(data_root, item):
    return archive_row(data_root, item) is not None


@contextmanager
def _write_lock(root):
    """Serialize replacement of the shared CSV even across service processes."""
    path = _relative_file(root, ".archive.lock")
    if path is None:
        raise ValueError("本地文献库锁路径无效")
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + 5
            while True:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        # The lock is released automatically by closing the file, including on errors.
        yield


def _write_index(root, entries):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="", dir=root,
                                     prefix=".list-", suffix=".tmp", delete=False) as handle:
        temp = Path(handle.name)
        try:
            writer = csv.DictWriter(handle, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows({key: _encode_cell(row[key]) for key in FIELDS} for row in entries)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            index = _index(root)
            deadline = time.monotonic() + 0.5
            while True:
                try:
                    temp.replace(index)
                    break
                except PermissionError:
                    # Windows readers can briefly prevent replacing the file.
                    if os.name != "nt" or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.02)
        finally:
            handle.close()
            temp.unlink(missing_ok=True)


def _copy_pdf(src, dest, digest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".pdf-", suffix=".tmp", delete=False) as handle:
        temp = Path(handle.name)
        try:
            if _pdf_digest(src, output=handle) != digest:
                return False
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            # Publish only complete bytes and never replace a file someone else put here.
            if os.name == "nt":
                temp.rename(dest)
            else:
                os.link(temp, dest)
            return True
        finally:
            handle.close()
            temp.unlink(missing_ok=True)


def archive(data_root, item):
    """Copy a verified PDF and persist its row. Repeated calls preserve both the source and existing copies."""
    candidate = _candidate(data_root, item)
    if not candidate:
        return None
    src, row = candidate
    try:
        if _pdf_digest(src) != row["sha256"]:
            return None
    except FileNotFoundError:
        return None
    root = _root(data_root)
    root.mkdir(parents=True, exist_ok=True)
    with _write_lock(root):
        entries = _rows(root)
        same_doi = [entry for entry in entries if entry["doi"] == row["doi"]]
        if len(same_doi) > 1:
            raise ArchiveConflict("本地文献索引中该 DOI 出现多次，请核对清单")
        prior = same_doi[0] if same_doi else None
        if prior is not None and prior["sha256"] != row["sha256"]:
            raise ArchiveConflict("此 DOI 已归档另一份 PDF，保留现有文件和书目")
        dest = resolve_pdf(data_root, prior or row)
        if dest is None:
            raise ValueError("本地文献库 PDF 路径无效")
        if dest.exists():
            if _pdf_digest(dest) != row["sha256"]:
                raise ArchiveConflict("本地文献库中同路径文件已变化")
        elif not _copy_pdf(src, dest, row["sha256"]):
            return None
        if prior is not None:
            return prior
        row["archived_at"] = now()
        _write_index(root, entries + [row])
        return row
