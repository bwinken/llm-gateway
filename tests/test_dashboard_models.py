"""
Dashboard model-list rendering: a card per model, a section per backend, gated
by the user's cloud-access flags. A user without can_use_azure /
can_use_bedrock must not see those sections at all.
"""

from __future__ import annotations

import re
from unittest.mock import patch

from app.models.schema import User
from tests.conftest import TEST_MODEL_ROUTING, web_auth_header


def _get_dashboard(client, username):
    return client.get(
        "/dashboard",
        headers=web_auth_header(sub=username, scopes=["read"]),
    )


def _card(body: str, alias: str) -> str:
    """One model's card, cut out of the page."""
    card = body[body.index(f'data-model="{alias}"'):]
    return card[:card.index('data-model=', 20)] if 'data-model=' in card[20:] else card


class TestDashboardModelSections:

    def test_plain_user_sees_only_onprem(self, client, db_session):
        db_session.add(User(username="plainuser"))
        db_session.commit()

        resp = _get_dashboard(client, "plainuser")
        assert resp.status_code == 200
        body = resp.text
        assert "On-Prem Models" in body
        assert 'class="gw-mcard' in body  # a card per model
        assert "Azure OpenAI Models" not in body
        assert "AWS Bedrock Models" not in body

    def test_azure_user_sees_azure_section_only(self, client, db_session):
        db_session.add(User(username="azuser", can_use_azure=True))
        db_session.commit()

        resp = _get_dashboard(client, "azuser")
        assert resp.status_code == 200
        body = resp.text
        assert "Azure OpenAI Models" in body
        assert "AWS Bedrock Models" not in body
        # One base URL for every model: the name decides the backend.
        assert "/azure/v1" not in body

    def test_bedrock_user_sees_bedrock_section_only(self, client, db_session):
        db_session.add(User(username="bruser", can_use_bedrock=True))
        db_session.commit()

        resp = _get_dashboard(client, "bruser")
        assert resp.status_code == 200
        body = resp.text
        assert "AWS Bedrock Models" in body
        assert "Azure OpenAI Models" not in body
        assert "/aws/v1" not in body

    def test_admin_sees_all_sections(self, client, db_session, admin_user):
        # Admin status is synced from JWT scopes on every request
        # (auth.py get_web_user), so the token must carry the admin scope —
        # a read-only token would demote the DB flag and hide the sections.
        resp = client.get(
            "/dashboard",
            headers=web_auth_header(sub=admin_user.username, scopes=["read", "admin"]),
        )
        assert resp.status_code == 200
        body = resp.text
        assert "On-Prem Models" in body
        assert "Azure OpenAI Models" in body
        assert "AWS Bedrock Models" in body

    def test_onprem_table_lists_models_with_status(self, client, db_session):
        db_session.add(User(username="tableuser"))
        db_session.commit()

        resp = _get_dashboard(client, "tableuser")
        assert resp.status_code == 200
        body = resp.text
        # Aliases from TEST_MODEL_ROUTING rendered as table rows
        assert "test-llm" in body
        assert "test-embedding" in body
        # Health column present (mocked is_alive returns True in tests)
        assert 'aria-label="Online"' in body or 'aria-label="Down"' in body

    def test_type_subsections_rendered(self, client, db_session):
        """Every model type in TEST_MODEL_ROUTING gets its own subsection
        header — including rerankers, the vision_* types and systemone."""
        db_session.add(User(username="subsectuser"))
        db_session.commit()

        resp = _get_dashboard(client, "subsectuser")
        body = resp.text
        for label in ("LLM (Chat)", "VLM (Vision)", "Embedding",
                      "Vision Embedding", "Reranker", "Vision Reranker",
                      "System One (Decisions)"):
            assert label in body, f"missing subsection: {label}"

    def test_price_columns_rendered(self, client, db_session):
        db_session.add(User(username="priceuser"))
        db_session.commit()

        resp = _get_dashboard(client, "priceuser")
        body = resp.text
        assert "USD per 1M tokens" in body
        assert "by price, then name" in body

    def test_one_base_url_for_every_model(self, client, db_session):
        """Every model answers on the one base URL, so the list shows it once,
        with a copy button, and each card copies its model's name."""
        db_session.add(User(username="baseuser", can_use_azure=True, can_use_bedrock=True))
        db_session.commit()

        body = _get_dashboard(client, "baseuser").text
        panel = body[body.index('data-panel="models"'):body.index('data-panel="usage"')]
        assert panel.count("Base URL for every model") == 1
        assert 'id="modelsBase">http://testserver</code>' in panel
        assert "/azure/v1" not in panel and "/aws/v1" not in panel
        assert 'data-copy-text="test-llm"' in panel
        assert 'data-copy-text="azure-gpt-4"' in panel and 'data-copy-text="bedrock-claude"' in panel


class TestCostSplitAccessGating:
    """The Today's Cost backend-split rows must not surface a cloud backend
    to users without access: neither a stale sub-limit nor spend from before
    access was revoked shows it."""

    def test_stale_limit_without_access_hides_row(self, client, db_session):
        # Sub-limit left behind after access was revoked — no AWS row.
        db_session.add(User(username="stalelimit", can_use_bedrock=False,
                            bedrock_daily_limit_usd=5.0))
        db_session.commit()

        body = _get_dashboard(client, "stalelimit").text
        assert 'data-tip="AWS Bedrock portion' not in body

    def test_limit_with_access_shows_row(self, client, db_session):
        db_session.add(User(username="withaccess", can_use_bedrock=True,
                            bedrock_daily_limit_usd=5.0))
        db_session.commit()

        body = _get_dashboard(client, "withaccess").text
        assert 'data-tip="AWS Bedrock portion' in body

    def test_todays_spend_hidden_after_revoke(self, client, db_session):
        from datetime import datetime, timezone
        from app.models.schema import UsageLog

        db_session.add(User(username="revoked", can_use_bedrock=False))
        db_session.commit()
        u = db_session.exec(
            __import__("sqlmodel").select(User).where(User.username == "revoked")
        ).first()
        db_session.add(UsageLog(
            user_id=u.id, model="bedrock-claude", model_type="llm",
            input_tokens=100, output_tokens=10, cost_usd=0.5,
            endpoint="/aws/v1/messages", backend="bedrock",
            created_at=datetime.now(timezone.utc),
        ))
        db_session.commit()

        body = _get_dashboard(client, "revoked").text
        # Spend happened today, but without access the row stays hidden.
        assert 'data-tip="AWS Bedrock portion' not in body


class TestCachePricesAndEffort:
    """The cards show what /v1/status gives (``model_catalog.model_extras``)."""

    def test_a_card_shows_the_cache_prices_and_the_effort_levels(self, client, db_session):
        db_session.add(User(username="extrasuser"))
        db_session.commit()
        routing = {
            **TEST_MODEL_ROUTING,
            "test-llm": {
                **TEST_MODEL_ROUTING["test-llm"], "input_price_per_1m": 3.0, "output_price_per_1m": 15.0,
                "cached_input_price_per_1m": 0.3, "cache_write_input_price_per_1m": 3.75,
                "supports_prompt_caching": True, "is_reasoning": True,
                "reasoning_efforts": ["low", "medium", "xhigh"], "reasoning_effort_map": {"high": "xhigh"},
            },
        }
        with patch("app.services.dashboard_view.get_model_routing_snapshot", return_value=routing):
            resp = _get_dashboard(client, "extrasuser")
        assert resp.status_code == 200
        body = resp.text
        card = _card(body, "test-llm")
        assert "data-model-extras" in card
        # The cache prices, each beside what it is against another price, which is named:
        # read against the input price ($3.00), write against the output price ($15.00).
        assert '<span class="gw-mx-kind">read</span><span class="gw-mx-value">$0.30</span>' in card
        assert '<span class="gw-mx-delta gw-mx-less">−90% <span class="gw-mx-vs">vs in</span></span>' in card
        assert '<span class="gw-mx-kind">write</span><span class="gw-mx-value">$3.75</span>' in card
        assert '<span class="gw-mx-delta gw-mx-less">−75% <span class="gw-mx-vs">vs out</span></span>' in card
        assert "+25%" not in card   # not against the input price any more (the owner's decision)
        assert "the write price with the output price ($15.00)" in card
        assert "Both are billed on input tokens" in card
        # The effort levels as one scale, weakest first, and the level sent as another.
        steps = re.findall(r'class="gw-effort-step"[^>]*>([^<]+)<', card)
        assert steps == ["low", "medium", "xhigh"]
        assert "high → <b>xhigh</b>" in card
        assert "high is sent as xhigh" in card
        assert "any other level is removed from the request" in card
        assert "billed at $0.30 per 1M" in card  # the C badge names the price

    def test_a_cache_price_equal_to_what_it_is_compared_with_has_no_difference_to_show(self, client, db_session):
        db_session.add(User(username="sameprice"))
        db_session.commit()
        routing = {
            **TEST_MODEL_ROUTING,
            "test-llm": {
                **TEST_MODEL_ROUTING["test-llm"], "input_price_per_1m": 2.0, "output_price_per_1m": 8.0,
                "cached_input_price_per_1m": 2.0, "cache_write_input_price_per_1m": 8.0,
            },
        }
        with patch("app.services.dashboard_view.get_model_routing_snapshot", return_value=routing):
            card = _card(_get_dashboard(client, "sameprice").text, "test-llm")
        assert '<span class="gw-mx-kind">read</span><span class="gw-mx-value">$2.00</span>' in card
        assert '<span class="gw-mx-kind">write</span><span class="gw-mx-value">$8.00</span>' in card
        assert "gw-mx-delta" not in card
        assert "data-model-effort" not in card          # declares no levels: no effort row

    def test_a_write_price_above_the_output_price_says_more(self, client, db_session):
        db_session.add(User(username="dearwrite"))
        db_session.commit()
        routing = {
            **TEST_MODEL_ROUTING,
            "test-llm": {
                **TEST_MODEL_ROUTING["test-llm"], "input_price_per_1m": 2.0, "output_price_per_1m": 2.0,
                "cache_write_input_price_per_1m": 2.5,
            },
        }
        with patch("app.services.dashboard_view.get_model_routing_snapshot", return_value=routing):
            card = _card(_get_dashboard(client, "dearwrite").text, "test-llm")
        assert '<span class="gw-mx-delta gw-mx-more">+25% <span class="gw-mx-vs">vs out</span></span>' in card

    def test_a_write_price_with_no_output_price_has_nothing_to_compare_with(self, client, db_session):
        db_session.add(User(username="nooutput"))
        db_session.commit()
        routing = {
            **TEST_MODEL_ROUTING,
            "test-llm": {
                **TEST_MODEL_ROUTING["test-llm"], "input_price_per_1m": 2.0, "output_price_per_1m": 0.0,
                "cache_write_input_price_per_1m": 2.5,
            },
        }
        with patch("app.services.dashboard_view.get_model_routing_snapshot", return_value=routing):
            card = _card(_get_dashboard(client, "nooutput").text, "test-llm")
        assert '<span class="gw-mx-kind">write</span><span class="gw-mx-value">$2.50</span>' in card
        assert "gw-mx-delta" not in card and "the write price with" not in card

    def test_a_model_that_takes_no_effort_level_says_so(self, client, db_session):
        db_session.add(User(username="noeffort"))
        db_session.commit()
        routing = {
            **TEST_MODEL_ROUTING,
            "test-llm": {**TEST_MODEL_ROUTING["test-llm"], "is_reasoning": True, "reasoning_efforts": []},
        }
        with patch("app.services.dashboard_view.get_model_routing_snapshot", return_value=routing):
            card = _card(_get_dashboard(client, "noeffort").text, "test-llm")
        assert "takes none" in card and "gw-effort-step" not in card
        assert "it is removed from every request" in card
        assert "data-model-cache" not in card           # no cache price of its own: no cache row

    def test_nothing_declared_adds_no_line(self, client, db_session):
        db_session.add(User(username="plainextras"))
        db_session.commit()
        body = _get_dashboard(client, "plainextras").text
        assert "data-model-extras" not in body


class TestCostByModelLayout:
    """The chart sits beside the table only when the table fits there whole."""

    def test_the_row_wraps_instead_of_scrolling_the_share_column_away(self, client, db_session):
        db_session.add(User(username="layoutuser"))
        db_session.commit()
        body = _get_dashboard(client, "layoutuser").text
        card = body[body.index('id="usage-models"'):body.index('id="mbData"')]
        assert 'class="gw-mb-layout"' in card and 'class="gw-mb-table"' in card
        # The table's box is as wide as the table wants (flex-basis auto), so a
        # table that does not fit beside the chart goes under it; a fixed
        # side-by-side row hid the Share column behind a scrollbar at every width.
        layout = re.search(r"\.gw-mb-layout \{([^}]*)\}", body).group(1)
        table = re.search(r"\.gw-mb-table \{([^}]*)\}", body).group(1)
        assert "flex-wrap: wrap" in layout
        assert "flex: 1 1 auto" in table and "overflow-x: auto" in table
