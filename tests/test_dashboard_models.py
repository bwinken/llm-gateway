"""
Dashboard model-list rendering: a card per model, a section per backend, gated
by the user's cloud-access flags. A user without can_use_azure /
can_use_bedrock must not see those sections at all.
"""

from __future__ import annotations

from app.models.schema import User
from tests.conftest import web_auth_header


def _get_dashboard(client, username):
    return client.get(
        "/dashboard",
        headers=web_auth_header(sub=username, scopes=["read"]),
    )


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
        assert 'id="modelsBase">http://testserver/v1</code>' in panel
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
