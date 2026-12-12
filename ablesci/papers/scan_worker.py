"""Private CPU-only worker. Receives rendered pages in an isolated temporary directory."""
import contextlib
import json
import sys
from pathlib import Path


def _box(box):
    return [int(v) for v in (box.x1, box.y1, box.x2, box.y2)]


def _table(table):
    from img2table.tables.objects.extraction import CellPosition, create_all_rectangles
    boxes, rows, regions = [], [], {}
    for i, cells in enumerate(table.content.values()):
        boxes.append([_box(c.bbox) for c in cells])
        rows.append([c.value or "" for c in cells])
        for j, cell in enumerate(cells):
            regions.setdefault(tuple(boxes[i][j]), []).append(CellPosition(cell=cell, row=i, col=j))
    spans = []
    for box, positions in regions.items():
        if len(positions) > 1:
            for span in create_all_rectangles(positions):
                spans.append(dict(row=span.top_row + 1, column=span.col_left + 1, rowspan=span.rowspan,
                                  colspan=span.colspan, value=span.value, bbox=box))
    return dict(bbox=_box(table.bbox), rows=rows, cell_boxes=boxes, merged_cells=spans, external_header=False,
                header=rows[0] if rows else [], needs_verification=True)


def process(batch):
    import cv2
    from img2table.document import Image
    from img2table.ocr.easyocr import EasyOCR

    # RapidOCR and img2table's EasyOCR adapter use the same (polygon, text, confidence) format.
    class SuppliedWords(EasyOCR):
        def __init__(self, words):
            self.words = words

        def content(self, document):
            return [self.words]

    cv2.setNumThreads(2)
    engine, results = None, []
    for index, words in enumerate(batch):
        report = dict(tables=[])
        picture = Path(f"{index}.png").read_bytes()
        if words is None:
            from rapidocr_onnxruntime import RapidOCR
            if engine is None:
                engine = RapidOCR(intra_op_num_threads=3, inter_op_num_threads=1)
            try:
                words = engine(picture)[0] or []
            except Exception:
                results.append(dict(error="OCR 识别失败，请检查页面图"))
                continue
            report["lines"] = [dict(text=str(text), confidence=round(float(score), 5),
                                    polygon=[[round(float(x)), round(float(y))] for x, y in points])
                               for points, text, score in words]
        if words:
            try:
                # Inferring implicit columns splits actual spanning headers. Respect visible grid cells.
                found = Image(src=picture).extract_tables(ocr=SuppliedWords(words), implicit_rows=False,
                                                          implicit_columns=False, borderless_tables=True, min_confidence=30)
                report["tables"] = [_table(table) for table in found or [] if table.content]
            except Exception:
                report["table_error"] = "表格识别失败，请检查原图"
        results.append(report)
    return results


if __name__ == "__main__":
    with contextlib.redirect_stdout(sys.stderr):
        result = process(json.load(sys.stdin))
    json.dump(result, sys.stdout, ensure_ascii=False, allow_nan=False)
