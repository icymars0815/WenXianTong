"""POST route table (refactor stage 1). app.do_POST validates the request, then calls dispatch()."""
from importlib import import_module

from ablesci.server import api_intake
from ablesci.server import api_items
from ablesci.server import api_library
from ablesci.server import api_settings
from ablesci.server import api_system

def optional(module):
    def route(c, h, body, path, origin):
        try:
            endpoint = import_module("ablesci.server." + module).ROUTES[path]
            return endpoint(c, h, body, path, origin)
        except ImportError:
            return h.respond(400, dict(error="该检索或研究扩展未安装或依赖不完整，文献互助仍可用。",
                                       reason="extension_unavailable"))
    return route


MODULES = (api_library, api_intake, api_settings, api_items, api_system)
ROUTES = {
    "/api/research": optional("api_research"),
    "/api/literature-search": optional("api_search"),
    "/api/openalex-key": optional("api_search"),
    "/api/openalex-key-clear": optional("api_search"),
}
for _module in MODULES:
    for _path, _route in _module.ROUTES.items():
        assert _path not in ROUTES, _path
        ROUTES[_path] = _route
PREFIX_ROUTES = [(p, r) for m in MODULES for p, r in m.PREFIX_ROUTES.items()]


def find(path):
    route = ROUTES.get(path)
    if route is None:
        route = next((r for p, r in PREFIX_ROUTES if path.startswith(p)), None)
    return route


def dispatch(c, h, path, body, origin):
    """Run the route for path. Returns False when there is none (the caller answers 404).
    A route that did not send a response itself gets the default {"ok": true}, as the old if/elif chain did."""
    route = find(path)
    if route is None:
        return False
    h.responded = False
    route(c, h, body, path, origin)
    if not h.responded:
        h.respond(200, {"ok": True})
    return True
