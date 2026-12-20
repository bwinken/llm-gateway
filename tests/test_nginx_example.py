"""Which location of the nginx example a path lands on.

``location /`` is the Web UI: nginx asks oauth2-proxy first and sends a request
without a login to the browser sign-in page. A client with an API key must
never land there, so every path such a client calls needs a location of its
own. The gateway serves each model API route without the ``/v1`` prefix too
(``docs/client-guide.md`` tells clients so), and the example passed none of
them: a base URL without ``/v1`` got the sign-in page instead of an answer.

The ``:80`` server serves the model API too, for the clients whose base URL is
still ``http://`` (a 308 to https loses the ``Authorization`` header or the
``POST`` in some of them), and redirects everything else: what carries a
sign-in's token is never answered in the clear.

The matching below is nginx's own order: an exact location, then the longest
prefix (final if it is ``^~``), then the first regex in file order, then that
longest prefix.
"""
import re
from pathlib import Path

NGINX = Path(__file__).resolve().parent.parent / "deploy" / "llm-gateway-example.nginx.conf"

_LOCATION = re.compile(r"^\s*location\s+(?:(=|~\*?|\^~)\s+)?(\S+)\s*\{", re.M)


def _locations(port: int) -> list[tuple[str, str]]:
    """(modifier, pattern) of every location of that port's server that is not commented out."""
    text = NGINX.read_text(encoding="utf-8")
    server = text[text.index("listen 443"):] if port == 443 else text[text.index("listen 80"):text.index("listen 443")]
    active = "\n".join(line for line in server.splitlines() if not line.lstrip().startswith("#"))
    return [(modifier or "", pattern) for modifier, pattern in _LOCATION.findall(active)]


def _location_of(path: str, port: int = 443) -> str:
    locations = _locations(port)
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


def _api_key_paths() -> list[str]:
    """Every route of the model API and the account endpoints, under each prefix and under none."""
    from fastapi.routing import iter_route_contexts

    from tests.conftest import _build_test_app

    paths = {context.path for context in iter_route_contexts(_build_test_app().routes) if context.methods}
    prefixed = {path for path in paths if path.startswith(("/v1/", "/azure/", "/aws/"))}
    return sorted(re.sub(r"\{[^}]*\}", "x", path) for path in prefixed | set(_unprefixed_api_paths()))


class TestPlainHttp:
    def test_the_model_api_is_served_there_too(self):
        """A client whose base URL is still ``http://`` is answered, whatever
        it calls: embeddings and rerank as much as chat."""
        paths = _api_key_paths()
        for path in ("/v1/embeddings", "/embeddings", "/v1/rerank", "/rerank", "/v1/score", "/score",
                     "/v1/tokenize", "/tokenize", "/v1/chat/completions", "/messages", "/azure/v1/responses",
                     "/aws/v1/messages", "/me"):
            assert path in paths, path                 # the walk must see them
        redirected = [path for path in paths if _location_of(path, 80) == "/"]
        assert redirected == [], "add them to the :80 server's API location"

    def test_it_is_what_https_passes_without_a_login(self):
        """One list in two places: a route passed on one port and not on the
        other is a client that works until it changes its base URL."""
        for path in _api_key_paths():
            assert _location_of(path, 443) != "/", path

    def test_what_carries_a_sign_in_is_never_answered_in_the_clear(self):
        """``/auth/api-key`` takes an SSO token and answers an API key; the
        pages and ``/oauth2/`` carry the login cookie; ``/mcp`` a Keycloak
        token. On :80 they are redirected, never passed."""
        for path in ("/", "/dashboard", "/dashboard/v1/me", "/admin", "/admin/users", "/oauth2/callback",
                     "/oauth2/sign_in", "/auth/api-key", "/mcp", "/docs", "/openapi.json", "/metrics", "/setup",
                     "/static/css/tailwind.css", "/modelsabc", "/v1", "/v1x/models"):
            assert _location_of(path, 80) == "/", path

    def test_the_health_checks_answer_on_both(self):
        for port in (80, 443):
            assert _location_of("/healthz", port) == _location_of("/readyz", port) != "/"

    def test_it_has_its_own_body_limit(self):
        """``client_max_body_size`` of the :443 server does not reach this one:
        without its own line a request with an image is refused at nginx's
        default of 1m (413)."""
        text = NGINX.read_text(encoding="utf-8")
        http = text[text.index("listen 80"):text.index("listen 443")]
        active = "\n".join(line for line in http.splitlines() if not line.lstrip().startswith("#"))
        [https_limit] = re.findall(r"^\s*client_max_body_size\s+(\S+);", text[text.index("listen 443"):], re.M)
        assert re.findall(r"^\s*client_max_body_size\s+(\S+);", active, re.M) == [https_limit]
