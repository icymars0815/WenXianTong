"""Private pipe to the optional ASReview environment. Never pass records on the command line."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def rank(features, labeled, y, unknown):
    env_root = Path(__file__).resolve().parents[2] / ".venv-asreview"
    python = env_root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        python = sys.executable
    # The synergy_dataset import used by ASReview creates a SQLite cache in its working directory.
    try:
        with tempfile.TemporaryDirectory(prefix="kytdl-review-") as tmp:
            result = subprocess.run(
                [str(python), "-X", "utf8", str(Path(__file__).resolve())],
                input=json.dumps([features, labeled, y, unknown], ensure_ascii=False), encoding="utf-8",
                cwd=tmp, env=dict(os.environ, ASREVIEW_PATH=tmp), capture_output=True, timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        raise ValueError("ASReview 排序进程不可用或超时，请检查可选环境") from None
    if result.returncode == 3:
        raise ValueError("未安装兼容的 ASReview，可用 requirements-asreview.txt 安装，或省略 --asreview")
    if not result.returncode:
        try:
            order = json.loads(result.stdout)
            if (isinstance(order, list) and all(type(n) is int for n in order)
                    and sorted(order) == list(range(len(unknown)))):
                return order
        except ValueError:
            pass
    raise ValueError("ASReview 无法完成排序，请检查题名、摘要和软件版本")


def _worker():
    import contextlib
    features, labeled, y, unknown = json.load(sys.stdin)
    with contextlib.redirect_stdout(sys.stderr):
        try:
            import pandas as pd
            from asreview.models.classifiers import NaiveBayes
            from asreview.models.feature_extractors import Tfidf
            from asreview.models.queriers import Max
        except ImportError:
            return 3
        matrix = Tfidf(token_pattern=r"(?u)\b\w+\b").fit_transform(pd.DataFrame(features))
        model = NaiveBayes().fit(matrix[labeled], y)
        order = Max().query(model.predict_proba(matrix[unknown])[:, 1])
    json.dump([int(n) for n in order], sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(_worker())
