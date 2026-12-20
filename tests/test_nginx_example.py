"""Which location of the nginx example a path lands on.

``location /`` is the Web UI: nginx asks oauth2-proxy first and sends a request
without a login to the browser sign-in page. A client with an API key must
never land there, so every path such a client calls needs a location of its
own. The gateway serves each model API route without the ``/v1`` prefix too
(``docs/client-guide.md`` tells clients so), and the example passed none of
them: a base URL without ``/v1`` got the sign-in page instead of an answer.

The matching below is nginx's own order: an exact location, then the longest
prefix (final if it is ``^~``), then the first regex in file order, then that
longest prefix.
"""
import re
from pathlib import Path

NGINX = Path(__file__).resolve().parent.parent / "deploy" / "llm-gateway-example.nginx.conf"

_LOCATION = re.compile(r"^\s*location\s+(?:(=|~\*?|\^~)\s+)?(\S+)\s*\{", re.M)


def _https_locations() -> list[tuple[str, str]]:
    """(modifier, pattern) of every location of the ``:443`` server that is not commented out."""
    text = NGINX.read_text(encoding="utf-8")
    server = text[text.index("listen 443"):]
    active = "\n".join(line for line in server.splitlines() if not line.lstrip().startswith("#"))
    return [(modifier or "", pattern) for modifier, pattern in _LOCATION.findall(active)]


def _location_of(path: str) -> str:
    locations = _https_locations()
    for modifier, pattern in locations:
        if modifier == "=" and pattern == path:
            return f"= {pattern}"
    prefixes = [(m, p) for m, p in locations if m in ("", "^~") and path.startswith(p)]
    modifier, longest = max(prefixes, key=lambda found: len(found[1]))
    if modifier == "^~":
        return f"^~ {longest}"
    for modifier, pattern in locations:
        if modifier.startswith("~") and re.search(pattern, path, re.I if modifier == "~*" else 0):
            return f"~ {pattern}"
    return longest


def _unprefixed_api_paths() -> list[str]:
    """The routes that also exist without ``/v1``: ``/chat/completions`` beside ``/v1/chat/completions``."""
    from fastapi.routing import iter_route_contexts

    from tests.conftest import _build_test_app

    paths = {context.path for context in iter_route_contexts(_build_test_app().routes) if context.methods}
    return sorted(path for path in paths if not path.startswith("/v1/") and f"/v1{path}" in paths)


class TestWhatAnApiKeyClientCalls:
    def test_no_route_without_the_prefix_lands_on_the_web_sign_in(self):
        paths = _unprefixed_api_paths()
        # The walk must see them, or the check below proves nothing.
        assert {"/models", "/chat/completions", "/messages", "/messages/count_tokens", "/me"} <= set(paths)
        assert len(paths) >= 12
        on_the_web_ui = [path for path in paths if _location_of(re.sub(r"\{[^}]*\}", "x", path)) == "/"]
        assert on_the_web_ui == [], "add them to the example's location of the routes without /v1"

    def test_the_prefixed_api_is_passed_as_before(self):
        assert _location_of("/v1/chat/completions") == "/v1/"
        assert _location_of("/azure/v1/messages") == "/azure/"
        assert _location_of("/aws/v1/messages") == "/aws/"
        assert _location_of("/auth/api-key") == "/auth/"
        assert _location_of("/me") == "= /me"

    def test_a_page_is_still_behind_the_sign_in(self):
        """The regex is anchored at both ends: a page whose name only starts
        like a route (``/modelsabc``) is not opened by it."""
        for path in ("/", "/dashboard", "/admin", "/admin/users", "/setup", "/modelsabc", "/messages-of-mine", "/scores"):
            assert _location_of(path) == "/", path

    def test_metrics_is_not_served(self):
        """``/me`` is passed without a login; ``/metrics`` must not ride along."""
        assert _location_of("/metrics") == "= /metrics"


class TestTheDocsPage:
    def test_the_page_and_its_schema_go_the_same_way(self):
        """``/docs`` fetches ``/openapi.json`` itself: passing one and sending
        the other to the sign-in page gives an empty page."""
        assert _location_of("/docs") == _location_of("/openapi.json")

    def test_nothing_else_is_opened_with_it(self):
        for path in ("/docs/oauth2-redirect", "/docsabc", "/openapi.json.bak"):
            assert _location_of(path) == "/", path


class TestTheTransitionalHttpBlock:
    def test_it_passes_the_same_routes_as_https(self):
        """The commented ``:80`` block is uncommented by a site whose clients
        still call ``http://``: a route missing there is a 308 those clients
        may not follow with their key."""
        text = NGINX.read_text(encoding="utf-8")
        http = text[text.index("listen 80"):text.index("listen 443")]
        [pattern] = re.findall(r"^\s*#\s*location\s+~\s+(\S+)\s*\{", http, re.M)
        missing = [
            path for path in _unprefixed_api_paths() + ["/v1/models", "/azure/v1/models", "/aws/v1/models"]
            if not re.search(pattern, path)
        ]
        assert missing == []
        assert not re.search(pattern, "/admin") and not re.search(pattern, "/metrics")
        # Its own body limit: the :443 server's does not reach this server (the default is 1m).
        block = http[http.index(pattern):]
        assert re.search(r"^\s*#\s*client_max_body_size\s+50m;", block, re.M)
