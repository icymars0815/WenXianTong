"""Literature search and OpenAlex key routes (POST /api/...).
Each route(c, h, body, path, origin): c holds the server objects, h is the request handler; a route that does not
respond itself gets {"ok": true} (see api_routes.dispatch)."""
import os
import re

from ablesci.papers import local_library
from ablesci.server.api_library import public_row


def openalex_key(c):
    vault = c.openalex_vault
    return vault.load() if vault.exists() else os.environ.get("OPENALEX_API_KEY", "")


def literature_page(c, body, *, abstracts=False):
    query = (body.get("query"), body.get("cursor", "*"), body.get("year_from"), body.get("year_to"),
             body.get("open_access", False), body.get("page_size", 50))
    if body.get("source") == "pubmed":
        from ablesci.papers.literature_search import search_pubmed, pubmed_abstracts
        reply = search_pubmed(*query)
        if abstracts:
            try:
                pubmed_abstracts(reply["records"])
            except Exception:
                reply["abstract_warning"] = "PubMed 摘要不可用，保留题录待核对"
    else:
        from ablesci.papers.literature_search import search_works
        options = {"abstracts": True} if abstracts else {}
        if body.get("publication_since") and abstracts:
            options["publication_since"] = body["publication_since"]
            options["publication_until"] = body.get("publication_until")
        reply = search_works(*query, body.get("mode", "keyword"), openalex_key(c), **options)
    return reply


def route_literature_search(c, h, body, path, origin):
    reply = literature_page(c, body)
    root = c.store.root
    records = reply["records"]
    try:
        matches = [dict(public_row(root, match), file_status="available") if match is not None else None
                   for match in local_library.match_many(root, records)]
        reply["local_status"] = "ready"
    except (OSError, ValueError):
        matches = [None] * len(records)
        reply.update(local_status="unavailable", local_notice="本地文献索引暂不可用，未能核对本地库存。")
    for record, match in zip(records, matches):
        record["in_local_library"] = bool(match) if reply["local_status"] == "ready" else None
        record["local_hit"] = match
    return h.respond(200, reply)


def route_openalex_key(c, h, body, path, origin):
    openalex_vault = c.openalex_vault
    key = body.get("key")
    if not isinstance(key, str) or len(key) > 256 or not key.strip() or re.search(r"\s", key):
        raise ValueError("请输入有效的 OpenAlex API Key")
    openalex_vault.save(key)
    return h.respond(200, {"ok": True, "saved": True})


def route_openalex_key_clear(c, h, body, path, origin):
    openalex_vault = c.openalex_vault
    openalex_vault.forget()
    return h.respond(200, {"ok": True, "saved": False})


ROUTES = {
    "/api/literature-search": route_literature_search,
    "/api/openalex-key": route_openalex_key,
    "/api/openalex-key-clear": route_openalex_key_clear,
}
PREFIX_ROUTES = {
}
