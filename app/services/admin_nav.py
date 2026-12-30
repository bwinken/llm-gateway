"""Where everything is in the admin panel: one list of its sections.

The panel has grown to six tabs and two pages, and an admin had to remember
which tab a setting lives on. This list is what the two ways around that are
built from, so they cannot disagree:

- the **side navigation** of ``/admin`` (the sections of the tab that is
  open, listed under it, each a jump, each card foldable), and
- the **quick search** (Ctrl+K on ``/admin``, ``/admin/models``,
  ``/admin/guide``, ``/admin/ad-detector`` and ``/admin/mcp``): every section, every entry of the
  Guide, every model, and the accounts (``GET /admin/api/account-search``).

The admin has two panels: the LLM gateway's (``/admin``, its tabs) and the
MCP gateway's (``/admin/mcp``, a page of its own). ``MCP_SECTIONS`` are the
parts of the second, under the tab name ``mcp``, which no tab of ``/admin``
has: what is listed there is on that page, never on ``/admin``.
``AD_SECTIONS`` are the parts of the AD detector page
(``/admin/ad-detector``), a page of its own in the LLM gateway's panel as
Models and the Guide are, under the tab name ``ad-detector``.

Pure data and look-ups: no database, no request. A card added to
``admin.html`` gets an entry here with the ``id`` its element carries, in the
same change (``tests/test_admin_nav.py`` fails when a section names an
element that is not on its tab, or a card marked ``data-section`` is missing
from the list). ``keywords`` are the words an admin might type that are not
in the title; they are matched, never shown.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.core import config
from app.services import admin_guide


TABS: tuple[tuple[str, str], ...] = (
    ("overview", "Overview"),
    ("status", "Status"),
    ("users", "Users"),
    ("clients", "Clients"),
    ("security", "Security"),
    ("limits", "Limits"),
    ("settings", "Settings"),
)

# The MCP gateway's panel: one page, /admin/mcp, not a tab of /admin.
MCP_TAB = ("mcp", "MCP gateway")


@dataclass(frozen=True)
class NavSection:
    tab: str            # the admin tab (data-panel) the element is on
    id: str             # the element's id in admin.html
    title: str
    keywords: str = ""
    fold: bool = True   # the card can be folded to one line


SECTIONS: tuple[NavSection, ...] = (
    # Overview: figures, nothing to fold away.
    NavSection("overview", "ov-numbers", "Key numbers", "today spend requests active users month 今日 花費 請求", fold=False),
    NavSection("overview", "ov-trends", "Spend and active users", "chart 30 days estimated spend daily active users dau 趨勢 圖表", fold=False),
    NavSection("overview", "ov-leaderboards", "Leaderboards", "top users service accounts ranking 排行", fold=False),
    NavSection("overview", "ov-departments", "Department usage", "org code department bu 部門", fold=False),
    NavSection("overview", "ov-cache", "Prompt cache by model", "cache hit rate read write prefix cache kv 快取 命中率", fold=False),
    NavSection("overview", "ov-export", "Export usage report", "xlsx csv download backend costs billing 匯出 報表", fold=False),
    # Status: what the gateway depends on, read-only (app/services/system_status.py)
    NavSection("status", "status-summary", "Status at a glance", "health what is wrong broken down disconnected 狀態 健康 斷線 異常", fold=False),
    NavSection("status", "status-servers", "On-prem servers", "vllm gpu server up down health check queue waiting 地端 伺服器"),
    NavSection("status", "status-cloud", "Cloud backends", "azure openai aws bedrock last request failed 雲端 後端"),
    NavSection("status", "status-database", "Database", "postgresql pool connections migration alembic schema 資料庫"),
    NavSection("status", "status-jobs", "Background jobs", "scheduled job rollup anomaly scan retention mail weekly reports last run failed 排程 背景工作"),
    NavSection("status", "status-services", "Outside services and files", "langfuse mail exchange guardrails judge ad detector directory events on-behalf lookup config.toml client_settings prometheus metrics 外部服務"),
    NavSection("status", "keycloak-status", "Keycloak connections", "sso sign-in jwks signing keys realm directory client leaver check api tokens 連線 登入"),
    # Users
    NavSection("users", "special-access", "Special access", "azure aws waiver overflow disabled permissions access review report download department 特殊權限 存取審查 權限審查 部門", fold=False),
    NavSection("users", "user-management", "Accounts", "users service accounts api key daily limit search bulk 帳號 使用者 額度", fold=False),
    NavSection("users", "create-app", "Create service account", "new app account owner program 新增 服務帳號"),
    # Clients
    NavSection("clients", "client-rules", "Client rules", "checks CC001 violations notices patch mail claude code versions mail log 規則 違規 通知 寄信"),
    NavSection("clients", "model-changes", "Model changes", "announcement retire replace rename model 模型汰換 公告"),
    NavSection("clients", "client-setup", "Client setup", "settings.json env variables /v1/settings defaults 設定"),
    NavSection("clients", "client-installs", "Client installs", "events installed tools machines os versions /v1/events 安裝"),
    # Security
    NavSection("security", "ip-allowlist", "IP allowlist", "address cidr rule monitor enforce 白名單"),
    NavSection("security", "guardrails", "Guardrails", "guardrail dlp conduct behaviour behavior acceptable use jailbreak data loss prevention leak judge llm vlm policy cloud on-prem input output tool call fail open closed 資料外洩 防護 機密 個資 使用者行為 行為"),
    NavSection("security", "tool-review", "Auto mode review", "claude code auto mode permission hook pretooluse classifier safety check allow ask deny bash command 自動模式 審查 權限 放行"),
    NavSection("security", "auditLogCard", "Audit log", "trail changes who csv 稽核"),
    # Limits
    NavSection("limits", "limits-summary", "In force now", "current limits summary 目前生效", fold=False),
    NavSection("limits", "concurrency-limit", "Concurrency limit", "in flight parallel off-peak hours local cloud 並行 離峰"),
    NavSection("limits", "default-daily-limit", "Default daily limit", "budget usd floor new users 每日額度"),
    NavSection("limits", "cloud-daily-limit", "Cloud daily limit", "azure aws bedrock cap 雲端額度"),
    NavSection("limits", "cloud-budget-fallback", "Cloud budget fallback", "429 on-prem instead 雲端 回退"),
    NavSection("limits", "cloud-overflow", "Cloud overflow", "peak congested queue waiting budget thresholds 尖峰 溢流"),
    # Settings
    NavSection("settings", "weekly-reports", "Weekly reports", "mail usage guardrails guardrail schedule recipients langfuse 週報"),
    NavSection("settings", "site-links", "Site links", "support bot install guide url 連結"),
)

# The parts of the MCP gateway panel (/admin/mcp), in the order of the page.
MCP_SECTIONS: tuple[NavSection, ...] = (
    NavSection("mcp", "mcp-status", "Status at a glance", "mcp gateway health lights working 狀態", fold=False),
    NavSection("mcp", "mcp-sign-in", "MCP gateway", "served sign-in keycloak token exchange llm_gateway_tools 登入 換 token"),
    NavSection("mcp", "status-mcp", "MCP data sources", "mcp servers downstream registry mcp_servers.toml tools catalogue answers 下游 資料來源 登記"),
    NavSection("mcp", "mcp-check", "Sign-in check", "troubleshoot preflight keycloak evaluate token aud azp role 403 401 登入 檢查 除錯"),
    NavSection("mcp", "mcp-servers", "MCP servers", "add edit register switch remove test connection contract audience roles keywords 新增 編輯 測試連線 規範 下游"),
)


# The AD detector page (/admin/ad-detector): a page of its own in the LLM
# gateway's panel, in the order of the page.
AD_TAB = ("ad-detector", "AD detector")
AD_SECTIONS: tuple[NavSection, ...] = (
    NavSection("ad-detector", "ad-status", "Webhook and mode", "ad detector directory webhook served monitor enforce mode status refused 目錄 異動 偵測 模式 狀態", fold=False),
    NavSection("ad-detector", "ad-resync", "Resync", "resync ask for everybody again gap missed events seen whole 重送 全部 對齊", fold=False),
    NavSection("ad-detector", "ad-left", "Accounts of people who left", "leavers disabled deleted marked offboarding 離職 停用 刪除", fold=False),
    NavSection("ad-detector", "ad-changes", "Changes in the directory", "events people department renamed disabled enabled who changed 人員異動 事件 換部門 改名", fold=False),
)


def _models() -> list[dict[str, Any]]:
    """Every configured model, as a jump into the Models page (its URL hash
    is the selection: ``#<backend>/<alias>``). A broken config lists none."""
    found: list[dict[str, Any]] = []
    try:
        backends = (
            ("vllm", "On-prem", config.get_model_routing_snapshot()),
            ("azure", "Azure", config.get_azure_models_snapshot()),
            ("bedrock", "AWS", config.get_bedrock_models_snapshot()),
        )
        for kind, label, models in backends:
            for alias in sorted(models):
                found.append({"kind": kind, "alias": str(alias), "backend": label})
    except Exception:  # the search must open even when the config does not load
        return []
    return found


def index() -> dict[str, Any]:
    """What the quick search looks through, as data for the page: the
    sections (also the side navigation's), the pages, the Guide's entries and
    the models. Accounts are not in it: they are searched on the server."""
    tab_label = dict((*TABS, MCP_TAB, AD_TAB))
    return {
        "sections": [
            {
                "tab": s.tab, "tabLabel": tab_label[s.tab], "id": s.id, "title": s.title,
                "keywords": s.keywords, "fold": s.fold,
            }
            for s in (*SECTIONS, *MCP_SECTIONS, *AD_SECTIONS)
        ],
        "pages": [
            {"title": "Models", "hint": "routing, pricing, fallbacks, display order", "href": "/admin/models",
             "keywords": "model config toml alias price base url 模型 設定 價格"},
            {"title": "AD detector", "hint": "changes in the directory: webhook, mode, resync, who changed",
             "href": "/admin/ad-detector", "keywords": "ad detector directory leavers resync webhook 人員異動 目錄 離職"},
            {"title": "MCP gateway", "hint": "its status and the MCP servers behind it", "href": "/admin/mcp",
             "keywords": "mcp servers data sources downstream 資料來源 下游"},
            {"title": "Guide", "hint": "what every setting does and why", "href": "/admin/guide",
             "keywords": "why help documentation trade-offs 說明"},
            {"title": "Dashboard", "hint": "your own account page", "href": "/dashboard", "keywords": "home 首頁"},
        ],
        "guide": [
            {"id": entry.id, "title": entry.name, "section": section.title, "keywords": " ".join(entry.keys)}
            for section in admin_guide.SECTIONS for entry in section.entries
        ],
        "models": _models(),
    }
