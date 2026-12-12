"""Argument parsing and local input files for the kytdl research subcommands."""
import base64
import sys
from pathlib import Path


def commands(sub, common, run):
    group = sub.add_parser("research", help="search, screen, read, extract evidence and search the local knowledge base")
    actions = group.add_subparsers(dest="action", required=True)

    def command(action, help_text):
        parser = actions.add_parser(action, parents=[common], help=help_text)
        parser.set_defaults(run=run)
        return parser

    def rules(parser):
        parser.add_argument("--rank", help="order title and abstract hits by local BM25 relevance")
        parser.add_argument("--include", action="append", help="required phrase group, use OR for alternatives")
        parser.add_argument("--exclude", action="append", help="flag a phrase group for exclusion review")
        parser.add_argument("--reset", action="store_true", help="clear previous screening rules")

    s = command("search", "collect a snapshot of OpenAlex and/or PubMed results without requesting papers")
    s.add_argument("query")
    s.add_argument("--source", choices=("both", "pubmed", "openalex"), default="both")
    s.add_argument("--pages", type=int, default=1)
    s.add_argument("--page-size", type=int, default=25)
    s.add_argument("--year-from", type=int)
    s.add_argument("--year-to", type=int)
    s.add_argument("--open-access", action="store_true")
    s.add_argument("--name")
    rules(s)
    s = command("import", "screen a local UTF-8 CSV or an ASReview dataset")
    s.add_argument("file")
    s.add_argument("--name")
    s.add_argument("--use-labels", action="store_true", help="retain explicitly provided 0/1 screening decisions")
    rules(s)
    command("list", "list saved search and screening sets for this account")
    s = command("update", "add discoveries to an existing review, preserving record numbers and decisions")
    s.add_argument("target", metavar="REVIEW")
    mode = s.add_mutually_exclusive_group()
    mode.add_argument("--since", metavar="YYYY-MM-DD", help="use a specific start date")
    mode.add_argument("--full", action="store_true", help="replay the original search without a date cutoff")
    mode.add_argument("--file", help="merge a local CSV without importing labels or making requests")
    s.add_argument("--pages", type=int, help="fetch up to this many pages per source, 1 to 5")
    s = command("chase", "add one level of references and/or citing papers from OpenAlex")
    s.add_argument("target", metavar="REVIEW")
    s.add_argument("--ids", help="seed record numbers, defaults to included records")
    s.add_argument("--direction", choices=("both", "backward", "forward"), default="both")
    s.add_argument("--limit", type=int, default=20, help="per seed and direction, 1 to 50")
    s = command("history", "list search updates, changes and citation paths")
    s.add_argument("target", metavar="REVIEW")
    s = command("screen", "resume or refine a review using its saved records")
    s.add_argument("target", metavar="REVIEW")
    s.add_argument("--asreview", action="store_true", help="prioritize undecided records with optional local ASReview")
    rules(s)
    s = command("decide", "record a decision and its reason for one or more stable record numbers")
    s.add_argument("target", metavar="REVIEW")
    s.add_argument("label", choices=("include", "exclude", "undecided"))
    s.add_argument("--ids", required=True)
    s.add_argument("--reason", required=True)
    s = command("export", "write an ASReview-compatible CSV and screening history JSON")
    s.add_argument("target", metavar="REVIEW")
    s.add_argument("--asreview", action="store_true", help="also include ASReview ranks")
    s = command("collect", "start a local or free literature task for included records")
    s.add_argument("target", metavar="REVIEW")
    s.add_argument("--ids", help="subset of included record numbers")
    s.add_argument("--mode", choices=("local", "free"), default="free")
    s.add_argument("--output")
    s.add_argument("--name")
    s = command("index", "index verified full texts locally, incrementally")
    scope = s.add_mutually_exclusive_group(required=True)
    scope.add_argument("--task")
    scope.add_argument("--doi")
    scope.add_argument("--library", action="store_true")
    s.add_argument("--rebuild", action="store_true")
    s.add_argument("--ocr", action="store_true", help="also recognize text-poor pages with local RapidOCR")
    s = command("ocr", "recognize scanned pages locally, keeping native text and OCR evidence separate")
    s.add_argument("target", nargs="?", metavar="DOI_OR_HASH")
    s.add_argument("--task")
    s.add_argument("--file", help="preview a local PDF without indexing it")
    s.add_argument("--save", action="store_true", help="export OCR lines, positions and confidence")
    choice = s.add_mutually_exclusive_group()
    choice.add_argument("--pages", help="force OCR on selected physical PDF pages")
    choice.add_argument("--all-pages", action="store_true")
    s.add_argument("--rebuild", action="store_true")
    s = command("tables", "extract complex tables, preserving merged cells and physical page positions")
    s.add_argument("target", nargs="?", metavar="DOI_OR_HASH")
    s.add_argument("--file", help="preview a local PDF without indexing it")
    s.add_argument("--pages")
    s.add_argument("--header-rows", type=int, default=1)
    s.add_argument("--join", action="store_true", help="also group matching headers on adjacent pages as candidates")
    s.add_argument("--save", action="store_true")
    s.add_argument("--rebuild", action="store_true")
    s = command("docs", "list indexed documents and check source availability")
    s.add_argument("--task")
    s = command("find", "retrieve original passages with page numbers and source hashes")
    s.add_argument("query")
    s.add_argument("--task")
    s.add_argument("--limit", type=int, default=10)
    mode = s.add_mutually_exclusive_group()
    mode.add_argument("--exact", action="store_true")
    mode.add_argument("--any", action="store_true")
    s = command("read", "read all pages or specific physical PDF pages")
    s.add_argument("target", metavar="DOI_OR_HASH")
    s.add_argument("--pages", help="comma-separated pages and ranges, e.g. 1,4-6")
    s.add_argument("--image", action="store_true")
    s.add_argument("--tables", action="store_true", help="extract candidate table cells and page coordinates")
    s.add_argument("--save", action="store_true", help="also save a page-marked Markdown file")
    s = command("extract", "locate field evidence in one document or an indexed task")
    s.add_argument("target", nargs="?", metavar="DOI_OR_HASH")
    s.add_argument("--task")
    s.add_argument("--field", action="append", required=True, help='repeat --field "name=phrase OR alias"')
    s.add_argument("--tables", action="store_true", help="also capture cells under matching table headers")
    s.add_argument("--header-rows", type=int, default=1)
    s.add_argument("--limit", type=int, default=3, help="per field and paper")
    s.add_argument("--save", action="store_true", help="also save JSON and CSV")
    s = command("note", "save an exact quote with an optional interpretation and tag")
    s.add_argument("target", metavar="DOI_OR_HASH")
    s.add_argument("--page", required=True, type=int)
    quote = s.add_mutually_exclusive_group(required=True)
    quote.add_argument("--quote")
    quote.add_argument("--quote-file")
    s.add_argument("--start", type=int, help="zero-based character position within the page")
    s.add_argument("--ocr", action="store_true", help="anchor to OCR output and flag for image verification")
    s.add_argument("--note")
    s.add_argument("--tag")
    s = command("notes", "search saved quotations and notes, rechecking their sources")
    scope = s.add_mutually_exclusive_group()
    scope.add_argument("--target", metavar="DOI_OR_HASH")
    scope.add_argument("--task")
    s.add_argument("--tag")
    s.add_argument("--query")
    s.add_argument("--save", action="store_true")


def numbers(value):
    result = []
    for part in value.split(","):
        lo, hyphen, hi = part.strip().partition("-")
        start, end = int(lo), int(hi) if hyphen else int(lo)
        if not 1 <= start <= end:
            raise ValueError("请用逗号分隔正整数或升序范围")
        if end - start + 1 + len(result) > 2000:
            raise ValueError("所选序号过多")
        result.extend(range(start, end + 1))
    return list(dict.fromkeys(result))


def request(args):
    data = {k: v for k, v in vars(args).items() if v is not None and k not in ("command", "run", "json")}
    if "file" in data and args.action in ("ocr", "tables"):
        path = Path(data.pop("file"))
        if path.suffix.lower() != ".pdf" or path.stat().st_size > 26_000_000:
            raise ValueError("本地预览请选择不超过 26 MB 的 PDF 文件")
        data.update(pdf_base64=base64.b64encode(path.read_bytes()).decode("ascii"), filename=path.name)
    elif "file" in data:
        file = data.pop("file")
        data["text"] = sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8-sig")
        data["filename"] = Path(file).name
    if "quote_file" in data:
        file = data.pop("quote_file")
        data["quote"] = (sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8-sig")).rstrip("\r\n")
    if "ids" in data:
        data["ids"] = numbers(data["ids"])
    if args.action in ("read", "ocr", "tables") and "pages" in data:
        data["pages"] = numbers(data["pages"])
    if "output" in data:
        data["output"] = str(Path(data["output"]).absolute())
    if "field" in data:
        fields = {}
        for field in data.pop("field"):
            key, sep, terms = field.partition("=")
            key = key.strip()
            if not sep or key in fields:
                raise ValueError("请使用互不重复的 --field 字段名=关键词")
            fields[key] = terms.strip()
        data["fields"] = fields
    return data
