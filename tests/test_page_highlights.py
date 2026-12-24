"""What the dashboard and admin panel lead with: the budget meter, the
on-prem status rollup, and the admin "Needs attention" panel."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest

from app.models.schema import User, UsageLog
from app.services.stats import get_budget_pressure, get_today_totals, summarize_server_status
from tests.conftest import earlier_today, web_auth_header


def _spend(session, user: User, usd: float, *, minutes_ago: int | None = None) -> None:
    """Record spending. With no ``minutes_ago`` it is spent today (never a plain
    "5 minutes ago", which is yesterday just after local midnight); an explicit
    ``minutes_ago`` places it on an earlier day."""
    when = earlier_today() if minutes_ago is None else datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    session.add(UsageLog(
        user_id=user.id, model="test-llm", model_type="llm", input_tokens=1000,
        output_tokens=100, cost_usd=Decimal(str(usd)), endpoint="/v1/messages",
        created_at=when,
    ))
    session.commit()


# app.routers.* are imported inside the tests, never at module level:
# conftest's _build_test_app imports the routers under its config patches, and
# a collection-time import would bind them to the real (unpatched) config.
class TestBudgetState:
    @pytest.mark.parametrize("limit, spent, state", [
        (0, 0, "over"),  # $0 budget: refused from the start
        (0, 50, "over"),
        (10, 0, "ok"),
        (10, 6.99, "ok"),
        (10, 7, "warn"),
        (10, 8.99, "warn"),
        (10, 9, "crit"),
        (10, 9.99, "crit"),
        (10, 10, "over"),
        (10, 25, "over"),
    ])
    def test_bands(self, limit, spent, state):
        from app.services.dashboard_view import budget_state
        assert budget_state(limit, spent) == state

    @pytest.mark.parametrize("seconds, text", [
        (0, "0m"), (59, "0m"), (60, "1m"), (3599, "59m"), (3600, "1h 00m"), (4 * 3600 + 7 * 60 + 30, "4h 07m"),
    ])
    def test_format_duration(self, seconds, text):
        from app.services.dashboard_view import format_duration
        assert format_duration(seconds) == text


class TestServerStatus:
    def test_rollup(self):
        status = summarize_server_status([
            {"name": "a", "alive": True, "waiting": 0},
            {"name": "b", "alive": True, "waiting": 3},
            {"name": "c", "alive": True, "waiting": 12},
            {"name": "d", "alive": False, "waiting": None},
            {"name": "e", "alive": True, "waiting": None},  # /metrics unavailable
        ])
        assert status["total"] == 5
        assert status["online"] == 4
        assert status["down"] == ["d"]
        assert [q["name"] for q in status["queueing"]] == ["c", "b"]  # busiest first
        assert [q["name"] for q in status["overloaded"]] == ["c"]

    def test_empty(self):
        assert summarize_server_status([]) == {
            "total": 0, "online": 0, "down": [], "queueing": [], "overloaded": [],
        }


class TestTodayAggregates:
    def test_today_totals_count_people_not_apps(self, db_session, test_user):
        app = User(username="report-bot", api_key="sk-app", is_service_account=True)
        db_session.add(app)
        db_session.commit()
        _spend(db_session, test_user, 1.5)
        _spend(db_session, test_user, 0.5)
        _spend(db_session, app, 2.0)
        _spend(db_session, test_user, 9.0, minutes_ago=60 * 30)  # yesterday-ish: excluded
        totals = get_today_totals(db_session)
        assert totals["requests"] == 3
        assert totals["cost"] == pytest.approx(4.0)
        assert totals["active_users"] == 1

    def test_budget_pressure(self, db_session, test_user):
        near = User(username="near", api_key="sk-near", daily_limit_usd=10)
        over = User(username="over", api_key="sk-over", daily_limit_usd=10)
        fine = User(username="fine", api_key="sk-fine", daily_limit_usd=10)
        zero = User(username="zero", api_key="sk-zero", daily_limit_usd=0)  # blocked on purpose
        disabled = User(username="dis", api_key="sk-dis", daily_limit_usd=10, is_disabled=True)
        db_session.add_all([near, over, fine, zero, disabled])
        db_session.commit()
        for u, usd in [(near, 9.2), (over, 12), (fine, 5), (zero, 500), (disabled, 50)]:
            _spend(db_session, u, usd)
        rows = get_budget_pressure(db_session)
        assert [r["username"] for r in rows] == ["over", "near"]
        assert rows[0]["percent"] == 120.0


class TestPages:
    def test_dashboard_leads_with_budget(self, client, db_session, test_user):
        test_user.daily_limit_usd = 10
        db_session.add(test_user)
        db_session.commit()
        _spend(db_session, test_user, 9.5)
        resp = client.get("/dashboard", headers=web_auth_header(sub=test_user.username))
        assert resp.status_code == 200
        body = resp.text
        assert "Spent today" in body
        assert "Remaining" in body
        remaining = body[body.index("Remaining"):]
        assert "$0.50" in remaining[:remaining.index("resets in")]  # 10 - 9.5
        assert "Almost used up" in body
        # The budget comes before the model tables.
        assert body.index("Spent today") < body.index("On-Prem Models")

    def test_dashboard_zero_limit(self, client, db_session, test_user):
        test_user.daily_limit_usd = 0
        db_session.add(test_user)
        db_session.commit()
        body = client.get("/dashboard", headers=web_auth_header(sub=test_user.username)).text
        assert "No daily budget on this account" in body
        assert "Unlimited" not in body
        assert "100% used" in body

    def test_dashboard_status_chips(self, client, test_user):
        metrics = {"http://mock-llm:8000/v1": {"running": 4, "waiting": 12}}
        with (
            patch("app.services.dashboard_view.is_alive", side_effect=lambda url: url != "http://mock-vlm:8001/v1"),
            patch("app.services.dashboard_view.get_metrics", side_effect=lambda url: metrics.get(url)),
        ):
            body = client.get("/dashboard", headers=web_auth_header(sub=test_user.username)).text
        assert "1 queueing" in body
        assert "1 down" in body
        assert "12 queued · busy" in body

    def test_admin_all_clear(self, client, admin_user):
        with patch("app.routers.admin.page.is_alive", return_value=True), patch("app.routers.admin.page.get_metrics", return_value=None):
            body = client.get("/admin", headers=web_auth_header(sub=admin_user.username, scopes=["admin"])).text
        assert "All clear" in body
        assert "Needs attention" not in body

    def test_admin_needs_attention(self, client, db_session, admin_user, test_user):
        test_user.daily_limit_usd = 10
        db_session.add(test_user)
        db_session.commit()
        _spend(db_session, test_user, 10.5)
        with (
            patch("app.routers.admin.page.is_alive", side_effect=lambda url: url != "http://mock-embed:8080/v1"),
            patch("app.routers.admin.page.get_metrics", return_value=None),
        ):
            body = client.get("/admin", headers=web_auth_header(sub=admin_user.username, scopes=["admin"])).text
        assert "Needs attention" in body
        assert "test-embedding" in body
        assert "105% · blocked" in body
        assert "Spend today" in body
        # Attention first, settings last.
        assert body.index("Needs attention") < body.index("Spend today") < body.index("User Management") < body.index("Concurrency Limit")


def _attention_strip(body: str) -> str:
    """The admin page from the attention strip's own tag up to the first section."""
    at = body.index('id="adminAttention"')
    return body[body.rindex("<", 0, at):body.index('data-panel="overview"')]


class TestTabs:
    """Both pages split their lower half into sections, chosen in a side
    navigation. On /dashboard the budget stays above them; on /admin the
    attention strip does (folded to one line outside Overview), so the
    section is on screen when the page opens."""

    def test_admin_tabs_and_badges(self, client, db_session, admin_user, test_user):
        test_user.daily_limit_usd = 10
        db_session.add(test_user)
        db_session.commit()
        _spend(db_session, test_user, 11)
        with (
            patch("app.routers.admin.page.is_alive", return_value=True),
            patch("app.routers.admin.page.get_metrics", return_value=None),
            patch("app.routers.admin.page.get_concurrency_settings", return_value=("monitor", 8)),
        ):
            body = client.get("/admin", headers=web_auth_header(sub=admin_user.username, scopes=["admin"])).text
        for name in ("overview", "users", "clients", "security", "limits", "settings"):
            assert f'data-tab="{name}"' in body
            assert body.count(f'data-panel="{name}"') == 1
        assert "1 blocked" in body
        assert "limit: monitor" in body
        assert "gwSideNav('adminTabs', 'adminTab', 'adminPanels'" in body
        # The side navigation comes first; the attention strip sits above the
        # sections on every tab; the key numbers are Overview's first block.
        assert body.index('id="adminTabs"') < body.index("Needs attention") < body.index('data-panel="overview"') < body.index("Spend today")
        assert body.index('data-panel="overview"') < body.index("Spend today") < body.index('data-panel="users"')
        # It is one line that opens, with what is wrong counted in that line.
        strip = _attention_strip(body)
        assert strip.startswith("<details") and "data-attention-chips" in strip
        assert "1 at daily limit" in strip
        # Near-limit entries deep-link into the Users tab, filtered.
        assert "?q=testuser#users" in body

    def test_each_admin_card_is_on_the_tab_it_belongs_to(self, client, admin_user):
        body = client.get("/admin", headers=web_auth_header(sub=admin_user.username, scopes=["admin"])).text
        starts = {name: body.index(f'data-panel="{name}"') for name in ("overview", "status", "users", "clients", "security", "limits", "settings")}
        order = sorted(starts, key=starts.get)
        end = body.index("gwSideNav('adminTabs', 'adminTab'")

        def panel_of(marker: str) -> str:
            at = body.index(marker)
            assert at < end, marker
            return [name for name in order if starts[name] < at][-1]

        assert panel_of("User Management") == "users" and panel_of('id="create-app"') == "users"
        for card in (
            'id="status-summary"', 'id="status-servers"', 'id="status-cloud"', 'id="status-database"', 'id="status-jobs"',
            'id="status-services"', 'id="keycloak-status"',
        ):
            assert panel_of(card) == "status", card
        # The MCP gateway has a panel of its own (/admin/mcp): none of its cards is on /admin.
        for card in ('id="status-mcp"', 'id="mcp-sign-in"', 'id="mcp-servers"'):
            assert card not in body, card
        for card in ('id="client-rules"', 'id="model-changes"', 'id="client-setup"', 'id="client-installs"'):
            assert panel_of(card) == "clients", card
        for card in ('id="ip-allowlist"', 'id="guardrails"', ">Audit Log</h2>"):
            assert panel_of(card) == "security", card
        for card in (
            ">Concurrency Limit</h2>", ">Off-peak hours", ">Default Daily Limit</h2>", ">Cloud Daily Limit</h2>",
            ">Cloud Budget Fallback</h2>", 'id="cloud-overflow"',
        ):
            assert panel_of(card) == "limits", card
        for card in ('id="weekly-reports"', ">Site Links</h2>"):
            assert panel_of(card) == "settings", card

    def test_all_clear_strip_has_nothing_to_open(self, client, admin_user):
        with (
            patch("app.routers.admin.page.is_alive", return_value=True),
            patch("app.routers.admin.page.get_metrics", return_value=None),
        ):
            body = client.get("/admin", headers=web_auth_header(sub=admin_user.username, scopes=["admin"])).text
        strip = _attention_strip(body)
        assert strip.startswith("<div") and "All clear" in strip
        assert "<details" not in strip and "<summary" not in strip

    def test_dashboard_tabs(self, client, test_user):
        with patch("app.services.dashboard_view.is_alive", side_effect=lambda url: url != "http://mock-vlm:8001/v1"):
            body = client.get("/dashboard", headers=web_auth_header(sub=test_user.username)).text
        for tab in ("models", "usage", "guide"):
            assert f'data-tab="{tab}"' in body and body.count(f'data-panel="{tab}"') == 1, tab
        assert 'data-tab="service"' not in body  # owners only
        assert "1 down" in body
        # The side navigation comes first, then the hero, then the sections in its order.
        assert body.index('id="dashTabs"') < body.index("Spent today") < body.index("On-Prem Models")
        assert (body.index('data-panel="models"') < body.index('data-panel="usage"')
                < body.index('data-panel="guide"'))

    def test_each_part_in_the_side_navigation_is_on_the_page(self, client, test_user):
        """A data-jump names an element of the page that the scroll spy watches."""
        import re

        body = client.get("/dashboard", headers=web_auth_header(sub=test_user.username)).text
        jumps = re.findall(r'data-jump="([^"]+)"', body)
        assert {"models-onprem", "usage-trend", "usageFlow", "usage-models", "usage-daily",
                "guide-connect", "guide-protocols", "guide-endpoints", "guide-examples", "guide-limits"} <= set(jumps)
        for target in jumps:
            assert re.search(rf'id="{re.escape(target)}"[^>]*data-spy', body), target

    def test_the_guide_names_the_accounts_own_models_and_never_its_key(self, client, test_user):
        body = client.get("/dashboard", headers=web_auth_header(sub=test_user.username)).text
        guide = body[body.index('data-panel="guide"'):body.index('id="apiKeyModal"')]
        assert '"test-llm"' in guide and '"test-embedding"' in guide and '"test-reranker"' in guide
        assert "GATEWAY_API_KEY" in guide
        assert test_user.api_key not in guide
        # One base URL for every client: the root, which every model route answers on.
        assert 'id="guideBase">http://testserver</code>' in guide
        assert 'base_url="http://testserver"' in guide and 'ANTHROPIC_BASE_URL": "http://testserver"' in guide
        assert "http://testserver/v1" not in guide
        # One address for every model: the Azure and AWS routes are not offered.
        assert "/azure/v1" not in guide and "/aws/v1" not in guide

    def test_the_side_navigation_folds_to_its_icons(self, client, test_user):
        """The shared side navigation (base.html's gwSideNav): a toggle folds it to
        its icons, every item has a label to name it by when folded, and the
        choice is kept per browser and applied before the page is drawn."""
        import re
        from pathlib import Path

        body = client.get("/dashboard", headers=web_auth_header(sub=test_user.username)).text
        shell = body[body.index('<div class="gw-shell">'):]
        assert shell.index("localStorage.getItem('gw-side')") < shell.index('<aside class="gw-side"')
        assert 'data-side-toggle' in shell and 'aria-expanded="true"' in shell
        aside = shell[:shell.index("</aside>")]
        for item in re.findall(r'<(?:button|a)[^>]*class="gw-side-(?:tab|link)"[^>]*>.*?</(?:button|a)>', aside, re.S):
            assert 'class="gw-side-label"' in item, item[:80]
        assert "gwSideNav('dashTabs', 'dashTab', 'dashPanels')" in body
        base = Path("app/templates/base.html").read_text()
        assert "window.gwSideNav" in base and ".gw-shell-rail" in base

    def test_the_front_door_is_the_dashboard(self, client, test_user):
        resp = client.get("/", headers=web_auth_header(sub=test_user.username), follow_redirects=False)
        assert resp.status_code == 302 and resp.headers["location"] == "/dashboard"


class TestDailyTrends:
    def test_quiet_days_are_zero_not_missing(self, db_session, test_user):
        """The trend chart spaces points evenly, so a day without usage must
        be a 0 row: skipping it drew the line across quiet weekends."""
        from app.core.timeutil import LOCAL_TZ
        from app.services.stats import get_daily_trends

        _spend(db_session, test_user, 1.0)                           # today
        _spend(db_session, test_user, 2.0, minutes_ago=3 * 24 * 60)  # 3 days ago
        rows = get_daily_trends(db_session, test_user.id)
        assert len(rows) == 30
        dates = [r["date"] for r in rows]
        assert dates == sorted(dates) and len(set(dates)) == 30
        assert dates[-1] == datetime.now(LOCAL_TZ).date().isoformat()
        assert rows[-1]["reqs"] == 1
        assert sum(r["reqs"] for r in rows) == 2
        assert [r["reqs"] for r in rows].count(0) == 28
        assert rows[-2] == {"date": dates[-2], "reqs": 0, "cost": 0.0, "input_tokens": 0, "output_tokens": 0}

    def test_the_chart_splits_each_day_by_backend(self, db_session, test_user):
        """The dashboard's chart stacks a day by the backend that served it: a split of
        the day's own figures, every backend present, adding up to the row."""
        from app.services.stats import get_daily_trends

        _spend(db_session, test_user, 1.0)
        db_session.add(UsageLog(
            user_id=test_user.id, model="azure-gpt-4", model_type="llm", backend="azure",
            input_tokens=10, output_tokens=1, cost_usd=Decimal("2.5"), endpoint="/v1/messages",
            created_at=earlier_today(),
        ))
        db_session.commit()
        today = get_daily_trends(db_session, test_user.id, by_backend=True)[-1]
        assert today["reqs"] == 2 and today["cost"] == 3.5
        assert today["backends"] == {"vllm": {"cost": 1.0, "reqs": 1}, "azure": {"cost": 2.5, "reqs": 1},
                                     "bedrock": {"cost": 0.0, "reqs": 0}}
        # A quiet day has every backend at zero; without the flag there is no split.
        rows = get_daily_trends(db_session, test_user.id, by_backend=True)
        assert rows[0]["backends"]["bedrock"] == {"cost": 0.0, "reqs": 0}
        assert "backends" not in get_daily_trends(db_session, test_user.id)[-1]

    def test_daily_table_lists_only_active_days(self, client, db_session, test_user):
        _spend(db_session, test_user, 1.0)
        body = client.get("/dashboard", headers=web_auth_header(sub=test_user.username)).text
        table = body[body.index("Daily Breakdown"):]
        assert "No usage data yet." not in table
        assert table.count('text-right text-sm tabular-nums text-t2">1</td>') == 1  # just today's row

    def test_daily_table_empty_state(self, client, test_user):
        body = client.get("/dashboard", headers=web_auth_header(sub=test_user.username)).text
        assert "No usage data yet." in body


class TestModelsTab:
    """Model Config stays its own page but is reached from the admin panel's
    side navigation, the same one rendered on both pages."""

    def test_admin_bar_links_to_model_config(self, client, admin_user):
        body = client.get("/admin", headers=web_auth_header(sub=admin_user.username, scopes=["admin"])).text
        bar = body[body.index('id="adminTabs"'):]
        bar = bar[:bar.index("</nav>")]
        assert 'data-tab="overview"' in bar and 'href="/admin/models"' in bar

    def test_model_config_page_shows_same_tabs(self, client, admin_user):
        body = client.get("/admin/models", headers=web_auth_header(sub=admin_user.username, scopes=["admin"])).text
        bar_start = body.index('id="adminTabs"')
        bar = body[bar_start:]
        bar = bar[:bar.index("</nav>")]
        for name in ("overview", "users", "clients", "security", "limits", "settings"):
            assert f'href="/admin#{name}"' in bar
        assert 'class="gw-side-tab gw-tab-on" href="/admin/models"' in bar
        # No in-page tab controller on this page (its hash is the model selection):
        # the links are plain links, and the navigation only folds.
        assert 'data-tab=' not in bar
        assert "gwSideNav('adminTabs', null, null)" in body


class TestOneWayToWriteMoney:
    """Every page writes an amount the same way: two decimals, four only
    under a cent. The templates' ``money`` macro and ``gwMoney`` (what a
    script draws) are the same rule."""

    def _money(self, value: float) -> str:
        from jinja2 import Environment, FileSystemLoader

        env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
        return str(env.get_template("_admin_macros.html").module.money(value))

    def test_two_decimals_and_four_under_a_cent(self):
        assert [self._money(v) for v in (0, 0.0042, 0.01, 0.8997, 1, 28.6283)] == [
            "$0.00", "$0.0042", "$0.01", "$0.90", "$1.00", "$28.63",
        ]

    def test_the_dashboard_and_the_scripts_use_the_same_rule(self):
        from pathlib import Path

        templates = Path("app/templates")
        macro = [line for line in (templates / "_admin_macros.html").read_text().splitlines() if "macro money" in line]
        assert macro and macro[0] in (templates / "dashboard.html").read_text()
        assert "n > 0 && n < 0.01 ? 4 : 2" in (templates / "base.html").read_text()
        # No page formats a cost by hand any more.
        for name in ("dashboard.html", "admin.html", "_admin_user_table.html", "_admin_user_detail.html"):
            text = (templates / name).read_text().replace(macro[0], "")  # the macro is the one place
            assert '"%.4f"|format' not in text and "toFixed(4)" not in text, name
        scripts = list(Path("app/static/js").rglob("*.js"))
        assert scripts and not [p.name for p in scripts if "toFixed(4)" in p.read_text(encoding="utf-8")]


class TestReadableHints:
    def test_the_dim_text_colours_keep_a_readable_contrast(self):
        """Explanations and labels are set in t3 / t4: they must stay
        readable on a card (n2), in the light theme and in the dark one.
        t4 was 2.3:1 and hard to read."""
        import re
        from pathlib import Path

        css = Path("frontend/tailwind.input.css").read_text()

        def palette(selector: str) -> dict[str, tuple[int, int, int]]:
            start = css.index(selector)
            block = css[css.index("{", start):css.index("}", start)]
            return {name: tuple(int(c) for c in rgb) for name, *rgb in
                    re.findall(r"--gw-([nt]\d):\s*(\d+)\s+(\d+)\s+(\d+);", block)}

        def luminance(rgb: tuple[int, int, int]) -> float:
            r, g, b = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in (v / 255 for v in rgb)]
            return 0.2126 * r + 0.7152 * g + 0.0722 * b

        def contrast(a, b) -> float:
            hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
            return (hi + 0.05) / (lo + 0.05)

        for selector in ('[data-theme="light"]', '[data-theme="dark"]'):
            colour = palette(selector)
            assert {"n2", "t3", "t4"} <= colour.keys(), selector
            assert contrast(colour["t4"], colour["n2"]) >= 4.5, selector
            assert contrast(colour["t3"], colour["n2"]) > contrast(colour["t4"], colour["n2"]), selector

    def test_the_colours_are_the_themes_variables(self):
        """tailwind.config.js names the variables; the values are in
        tailwind.input.css, once per theme. A hex value in the config
        would be the same in both themes."""
        import re
        from pathlib import Path

        config = Path("frontend/tailwind.config.js").read_text()
        assert not re.search(r"'#[0-9a-fA-F]{3,8}'", config)
        assert "rgb(var(--gw-" in config

    def test_an_example_in_an_empty_field_does_not_look_like_a_value(self):
        from pathlib import Path

        base = Path("app/templates/base.html").read_text()
        rule = base[base.index("input::placeholder"):]
        assert "font-style: italic" in rule[:rule.index("}")]
