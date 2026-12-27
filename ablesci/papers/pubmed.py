"""Shared PubMed transport for citation checks and optional search."""
import threading
import time
from urllib.parse import urlencode

from ablesci.papers.metadata import get_json, metadata_bytes


EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
_pubmed_lock = threading.Lock()
_last_pubmed = 0.0


def pubmed_get(endpoint, params):
    """NCBI allows 3 requests/s without a key: keep calls >= 0.4 s apart."""
    global _last_pubmed
    with _pubmed_lock:
        delay = 0.4 - (time.monotonic() - _last_pubmed)
        if delay > 0:
            time.sleep(delay)
        _last_pubmed = time.monotonic()
        if endpoint == "efetch.fcgi":
            url = EUTILS + endpoint + "?" + urlencode(dict(params, tool="KYTDL", retmode="xml"))
            return metadata_bytes(url, "application/xml", 8_000_000)
        return get_json(EUTILS + endpoint + "?" + urlencode(dict(params, tool="KYTDL", retmode="json")))
