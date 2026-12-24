"""The light and dark themes, and the top bar's account menu (base.html).

A page is drawn for both themes only once its colours are all the theme's
variables; it says so with ``{% set page_themes = "light dark" %}``. Every
other page stays dark whatever the person chose, and offers no switch that
would do nothing there.
"""

from pathlib import Path

from tests.conftest import web_auth_header

TEMPLATES = Path("app/templates")


def _page(client, path, **claims):
    resp = client.get(path, headers=web_auth_header(**claims))
    assert resp.status_code == 200, path
    return resp.text


class TestWhichPagesOfferBothThemes:
    def test_a_page_not_converted_yet_stays_dark_and_offers_no_switch(self):
        """Every page is converted today; a new one that does not say
        page_themes is drawn dark and offers no switch that would do nothing."""
        html = self._render('{% extends "base.html" %}')
        assert '<html lang="en" data-theme="dark" data-themes="dark">' in html
        assert 'data-theme-choice="' not in html

    def test_the_setup_page_is_drawn_for_both(self, client):
        html = _page(client, "/setup", sub="testuser", scopes=["read"])
        assert 'data-themes="light dark"' in html
        assert 'data-theme-choice="system"' in html

    @staticmethod
    def _render(source: str) -> str:
        from jinja2 import Environment, FileSystemLoader

        env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=True)
        env.globals.update(static_url=lambda p: "/static/" + p, get_site_links=lambda: {},
                           setup_page_enabled=lambda: True)

        class Who:
            username, is_admin, org_code = "wchen", False, "SA2"

        return env.from_string(source).render(user=Who(), display_name="Wei Chen")

    def test_the_dashboard_is_drawn_for_both_and_offers_the_switch(self, client):
        html = _page(client, "/dashboard", sub="testuser", scopes=["read"])
        assert 'data-themes="light dark"' in html
        for choice in ("light", "dark", "system"):
            assert f'data-theme-choice="{choice}"' in html

    def test_the_admin_pages_are_drawn_for_both(self, client, admin_user):
        for path in ("/admin", "/admin/models", "/admin/guide", "/admin/ad-detector"):
            html = _page(client, path, sub="admin", scopes=["read", "admin"])
            assert 'data-themes="light dark"' in html, path
            assert 'data-theme-choice="system"' in html, path

    def test_the_converted_pages_have_no_fixed_colour(self):
        """Every colour on a page drawn for both themes is a theme variable: no
        hex value and no rgba() literal in the page or its partials (its charts
        read theirs with gwColor)."""
        import re
        for name in ("dashboard.html", "_client_notices.html", "_model_changes.html",
                     "admin.html", "admin_models.html", "admin_guide.html", "admin_ad_detector.html", "_admin_tabs.html",
                     "_admin_user_table.html", "_admin_user_detail.html", "_admin_macros.html", "setup.html",
                     *sorted((TEMPLATES.resolve().parent / "static" / "js").rglob("*.js"))):
            text = (TEMPLATES / name).read_text()
            assert not re.search(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b(?![\w-])", re.sub(r"\{#.*?#\}", "", text, flags=re.S).replace("href=\"#", "")), name
            assert "rgba(" not in text.replace("'rgba(' +", ""), name

    def test_the_disabled_page_is_drawn_for_both(self, client, db_session, test_user):
        test_user.is_disabled = True
        db_session.add(test_user)
        db_session.commit()
        resp = client.post(
            "/v1/chat/completions",
            json={"model": "test-llm", "messages": []},
            headers={"Authorization": "Bearer sk-testkey123", "Accept": "text/html"},
        )
        assert resp.status_code == 403
        assert 'data-themes="light dark"' in resp.text

    def test_a_page_that_says_both_offers_the_three_choices(self):
        """The switch follows page_themes: rendered with it, the menu offers
        light, dark and system."""
        from jinja2 import Environment, FileSystemLoader

        env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=True)
        env.globals.update(static_url=lambda p: "/static/" + p, get_site_links=lambda: {},
                           setup_page_enabled=lambda: True)

        class Who:
            username, is_admin, org_code = "wchen", False, "SA2"

        page = env.from_string('{% extends "base.html" %}{% set page_themes = "light dark" %}')
        html = page.render(user=Who(), display_name="Wei Chen")
        assert 'data-themes="light dark"' in html
        for choice in ("light", "dark", "system"):
            assert f'data-theme-choice="{choice}"' in html

    def test_the_converted_pages_are_the_ones_that_say_so(self):
        """The pages drawn for both themes today. A page joins this list in
        the change that turns its last colour into a variable."""
        both = sorted(p.name for p in TEMPLATES.glob("*.html")
                      if p.name != "base.html" and '{% set page_themes = "light dark" %}' in p.read_text())
        assert both == ["admin.html", "admin_ad_detector.html", "admin_guide.html", "admin_mcp.html", "admin_models.html",
                        "dashboard.html", "disabled.html", "setup.html"]


class TestTheThemeIsSetBeforeAnythingIsDrawn:
    def test_the_script_comes_before_the_stylesheets(self):
        base = (TEMPLATES / "base.html").read_text()
        head = base[:base.index("</head>")]
        assert head.index("window.gwTheme") < head.index('rel="stylesheet"')

    def test_the_choice_is_light_dark_or_system(self):
        base = (TEMPLATES / "base.html").read_text()
        assert "localStorage.getItem('gw-theme')" in base
        assert "prefers-color-scheme: dark" in base
        assert "'gw:theme'" in base  # a chart reads its colours again


class TestTheAccountMenu:
    def test_it_names_the_person_and_signs_out(self, client):
        html = _page(client, "/dashboard", sub="testuser", scopes=["read"],
                     display_name="Wei Chen", org_code="SA2")
        assert 'id="gwAccountBtn"' in html and 'aria-controls="gwAccountMenu"' in html
        menu = html[html.index('id="gwAccountMenu"'):]
        menu = menu[:menu.index("</nav>")] if "</nav>" in menu else menu
        assert "Wei Chen" in menu and "SA2" in menu
        assert 'href="/oauth2/sign_out"' in menu
        assert ">WC<" in html.replace(" ", "").replace("\n", "")

    def test_admin_is_linked_for_an_admin_only(self, client, admin_user):
        person = _page(client, "/dashboard", sub="testuser", scopes=["read"])
        admin = _page(client, "/dashboard", sub="admin", scopes=["read", "admin"])
        assert 'href="/admin"' not in person
        assert 'href="/admin"' in admin
