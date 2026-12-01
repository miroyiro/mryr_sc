"""2단계 읽기 API — /status/api/dashboard/x · /dashboard/sources · /sources/{id}/preview · /targets?type=.

실제 앱 + FakeDashboardStore (DB 없음). 금지 필드에는 LEAK 표식이 심어져 있음 → 응답 어디든 보이면 실패.
store.py 의 SQL(이번 달 경계·최신 잡 고르기 등)은 실제 Postgres 에서만 검증 가능 (여기서는 라우터의 필드 선택·계산만).
"""
import pytest
from fastapi.testclient import TestClient

from src.admin import read_router
from src.admin.deps import get_store
from src.admin.security import login_limiter
from src.config.settings import settings
from src.main import app
from src.services import x_budget
from tests.admin_fake import LEAK, PASSWORD, X_LONG, FakeDashboardStore
from tests.test_admin_read import ALWAYS_FORBIDDEN_KEYS, PUBLIC_FORBIDDEN_KEYS, PUBLIC_FORBIDDEN_VALUES, leaks

X = "/status/api/dashboard/x"
SOURCES = "/status/api/dashboard/sources"


def preview_path(source_id, limit=None):
    return f"/status/api/sources/{source_id}/preview" + (f"?limit={limit}" if limit is not None else "")


# 비로그인 금지 키 = 기존 공통 목록 + 이번에 생긴 로그인 전용 필드.
# monthly_budget_usd 는 /dashboard/x 에서만 공개 허용 (명주 결정: 비용 공개).
NEW_LOGIN_ONLY = {"verified_at", "last_error_type", "last_error_at", "unresolved_scrape_errors", "keywords"}
PUBLIC_FORBIDDEN = {
    X: (PUBLIC_FORBIDDEN_KEYS | NEW_LOGIN_ONLY) - {"monthly_budget_usd"},
    SOURCES: PUBLIC_FORBIDDEN_KEYS | NEW_LOGIN_ONLY,
    "/status/api/targets?type=x_account": PUBLIC_FORBIDDEN_KEYS | NEW_LOGIN_ONLY,
    "/status/api/targets?type=keyword": PUBLIC_FORBIDDEN_KEYS | NEW_LOGIN_ONLY,
}

PUBLIC_X_KEYS = {"month", "month_reads", "est_spent_usd", "monthly_budget_usd", "budget_used_pct", "budget_state",
                 "cost_per_read_usd", "lookup_cost_usd", "lookup_cost_included", "worst_case_month_usd",
                 "worst_case_per_account_usd", "max_active_accounts", "accounts"}
PUBLIC_ACCOUNT_KEYS = {"id", "handle", "state", "status", "is_verified", "last_crawled_at", "last_run_at",
                       "last_run_status", "month_reads", "month_collected", "est_cost_usd"}
ADMIN_ACCOUNT_KEYS = PUBLIC_ACCOUNT_KEYS | {"last_error_type", "last_error_at"}
PUBLIC_SOURCE_KEYS = {"name", "enabled", "last_job_status", "last_run_at", "last_success_at", "collected_count"}
ADMIN_SOURCE_KEYS = PUBLIC_SOURCE_KEYS | {"unresolved_scrape_errors"}
PREVIEW_KEYS = {"raw_item_id", "title", "category", "start_at", "venue", "status", "collected_at"}


@pytest.fixture
def store():
    s = FakeDashboardStore()
    s.add_user("ed", "editor")
    return s


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_READ", True)
    login_limiter.reset()
    app.dependency_overrides[get_store] = lambda: store
    yield TestClient(app)
    app.dependency_overrides.clear()


def login(client):
    assert client.post("/status/api/login", json={"username": "ed", "password": PASSWORD}).status_code == 200


def accounts_by_handle(body):
    return {a["handle"]: a for a in body["data"]["accounts"]}


# ---------------------------------------------------------------- 누출 (엔드포인트별)
@pytest.mark.parametrize("path", list(PUBLIC_FORBIDDEN))
def test_public_new_endpoints_have_no_forbidden_fields(client, path):
    r = client.get(path)
    assert r.status_code == 200
    assert leaks(r.json(), PUBLIC_FORBIDDEN[path], PUBLIC_FORBIDDEN_VALUES) == []
    assert LEAK not in r.text


@pytest.mark.parametrize("path", [X, SOURCES, preview_path(1), preview_path(3), preview_path(5)])
def test_logged_in_new_endpoints_still_hide_raw_and_stack(client, path):
    login(client)
    r = client.get(path)
    assert r.status_code == 200
    forbidden = ALWAYS_FORBIDDEN_KEYS | {"url", "images", "event_data", "keywords", "admin_note", "verified_by",
                                         "verified_at", "x_user_id", "author", "summary", "reject_reason"}
    assert leaks(r.json(), forbidden, PUBLIC_FORBIDDEN_VALUES) == []
    assert LEAK not in r.text


# ---------------------------------------------------------------- /dashboard/x
def test_public_x_dashboard_exact_fields(client):
    body = client.get(X).json()
    assert set(body) == {"data"}
    assert set(body["data"]) == PUBLIC_X_KEYS
    for acc in body["data"]["accounts"]:
        assert set(acc) == PUBLIC_ACCOUNT_KEYS


def test_x_dashboard_max_active_accounts_follows_settings(client, monkeypatch):
    """화면 'N/30' 의 30. 설정값을 그대로 공개 (5단계 결정). 설정을 바꾸면 응답도 따라간다."""
    assert client.get(X).json()["data"]["max_active_accounts"] == settings.X_MAX_ACTIVE_ACCOUNTS
    monkeypatch.setattr(settings, "X_MAX_ACTIVE_ACCOUNTS", 12)
    assert client.get(X).json()["data"]["max_active_accounts"] == 12


def test_x_dashboard_budget_math_reuses_x_budget(client):
    d = client.get(X).json()["data"]
    assert d["month"] == x_budget.month_start().strftime("%Y-%m")
    assert d["month_reads"] == 340                                  # 소스 전체 = x_budget.month_reads 결과
    assert d["est_spent_usd"] == pytest.approx(x_budget.spent_usd(340))
    assert d["monthly_budget_usd"] == 5.0
    assert d["budget_used_pct"] == pytest.approx(34.0)
    assert d["budget_state"] == "ok"
    assert d["cost_per_read_usd"] == x_budget.COST_PER_READ_USD
    # 계정 추가 조회(users/by) 비용은 추정액에 안 들어감 → 화면이 구분해서 표시할 수 있게
    assert d["lookup_cost_usd"] == x_budget.LOOKUP_COST_USD and d["lookup_cost_included"] is False


def test_x_dashboard_only_x_accounts(client):
    accounts = client.get(X).json()["data"]["accounts"]
    assert [a["id"] for a in accounts] == [11, 12, 13, 14]          # keyword(15)·board(2) 제외


def test_x_dashboard_account_state_and_counts(client):
    acc = accounts_by_handle(client.get(X).json())
    assert acc["pending_acc"]["state"] == "pending" and acc["pending_acc"]["month_reads"] == 0
    assert acc["pending_acc"]["last_run_at"] is None and acc["pending_acc"]["last_run_status"] is None
    assert acc["paused_acc"]["state"] == "paused"                   # 마지막 잡 실패여도 사람이 멈춘 게 우선
    assert acc["broken_acc"]["state"] == "error" and acc["broken_acc"]["last_run_status"] == "failed"
    a = acc["ANIPLUSTV"]
    assert a["state"] == "collecting" and a["last_run_status"] == "completed"
    assert (a["month_reads"], a["month_collected"]) == (200, 30)
    assert a["est_cost_usd"] == pytest.approx(x_budget.spent_usd(200))


def test_logged_in_x_dashboard_adds_last_error_only(client):
    login(client)
    acc = accounts_by_handle(client.get(X).json())
    for a in acc.values():
        assert set(a) == ADMIN_ACCOUNT_KEYS
    assert acc["broken_acc"]["last_error_type"] == "http_429"
    assert acc["ANIPLUSTV"]["last_error_type"] is None


@pytest.mark.parametrize("budget", [None, 0, -1, "5", True])
def test_x_dashboard_budget_unset(store, client, budget):
    store.source_by_id[1].config["monthly_budget_usd"] = budget
    d = client.get(X).json()["data"]
    assert d["budget_state"] == "unset" and d["monthly_budget_usd"] is None and d["budget_used_pct"] is None
    assert d["est_spent_usd"] == pytest.approx(1.7)                 # 예산이 없어도 추정액은 보여줌


def test_x_dashboard_without_x_source(monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_READ", True)
    app.dependency_overrides[get_store] = lambda: FakeDashboardStore(with_x=False)
    try:
        d = TestClient(app).get(X).json()["data"]
    finally:
        app.dependency_overrides.clear()
    assert d["accounts"] == [] and d["budget_state"] == "unset" and d["month_reads"] == 0


@pytest.mark.parametrize("budget,reads,state,pct", [
    (None, 100, "unset", None),
    (1.0, 0, "ok", 0.0),
    (1.0, 159, "ok", 79.5),
    (1.0, 160, "warn", 80.0),
    (1.0, 199, "warn", 99.5),
    (1.0, 200, "over", 100.0),       # 컬렉터 check() 와 같은 기준: 추정액 ≥ 예산이면 막힘
    (1.0, 400, "over", 200.0),
])
def test_budget_summary_boundaries(budget, reads, state, pct):
    s = read_router.budget_summary(budget, reads)
    assert s["budget_state"] == state
    assert s["budget_used_pct"] == (pytest.approx(pct) if pct is not None else None)


@pytest.mark.parametrize("status,verified,last,expected", [
    ("paused", True, "failed", "paused"),
    ("paused", False, None, "paused"),
    ("broken", True, "completed", "error"),
    ("active", True, "failed", "error"),
    ("active", False, None, "pending"),
    ("active", True, "completed", "collecting"),
    ("active", True, None, "collecting"),
    ("active", True, "running", "collecting"),
])
def test_account_state_rules(status, verified, last, expected):
    assert read_router.account_state(status, verified, last) == expected


# ---------------------------------------------------------------- /dashboard/sources
def test_public_sources_dashboard(client):
    body = client.get(SOURCES).json()
    assert set(body) == {"data"} and set(body["data"]) == {"started_at", "sources"}
    sources = body["data"]["sources"]
    assert [s["name"] for s in sources] == ["kopis", "anissia", "tmdb"]     # x·animate 는 카드 대상 아님
    for s in sources:
        assert set(s) == PUBLIC_SOURCE_KEYS
    kopis, anissia, tmdb = sources
    assert kopis["collected_count"] == 120 and kopis["last_job_status"] == "completed"
    assert anissia["last_job_status"] == "failed" and anissia["last_success_at"].startswith("2026-11-20")
    assert tmdb["last_job_status"] is None and tmdb["last_run_at"] is None and tmdb["last_success_at"] is None


def test_logged_in_sources_dashboard_adds_error_count(client):
    login(client)
    sources = client.get(SOURCES).json()["data"]["sources"]
    for s in sources:
        assert set(s) == ADMIN_SOURCE_KEYS
    assert [s["unresolved_scrape_errors"] for s in sources] == [0, 2, 0]


# ---------------------------------------------------------------- /sources/{id}/preview
@pytest.mark.parametrize("public_read", [True, False])
def test_preview_requires_login(client, monkeypatch, public_read):
    monkeypatch.setattr(settings, "PUBLIC_READ", public_read)
    assert client.get(preview_path(3)).status_code == 401


def test_preview_x_title_is_first_80_chars(client):
    login(client)
    items = client.get(preview_path(1)).json()["data"]
    long_, short = items
    assert long_["title"] == X_LONG[:80] + "…" and len(long_["title"]) == 81
    assert short["title"] == "짧은 글"                                       # 80자 이하는 그대로
    for it in items:
        assert set(it) == PREVIEW_KEYS
        assert it["venue"] is None and it["start_at"] is None            # X 는 원문에서 뽑은 일정·장소도 안 보임


def test_preview_processed_fields_and_default_limit(client):
    login(client)
    items = client.get(preview_path(3)).json()["data"]
    assert len(items) == 5                                                   # 기본 5건
    it = items[0]
    assert set(it) == PREVIEW_KEYS
    assert (it["title"], it["category"], it["venue"], it["status"]) == ("내한 공연", "concert", "KSPO DOME", "pending")
    assert it["start_at"].startswith("2026-12-01")


def test_preview_raw_only_source(client):
    """TMDB 는 가공 결과가 없음 (기록 전용) → raw 제목만, 나머지 None."""
    login(client)
    it = client.get(preview_path(5)).json()["data"][0]
    assert it["title"] == "장송의 프리렌" and it["category"] is None and it["status"] is None


@pytest.mark.parametrize("limit,code", [(1, 200), (10, 200), (0, 422), (11, 422)])
def test_preview_limit_range(client, limit, code):
    login(client)
    r = client.get(preview_path(3, limit))
    assert r.status_code == code
    if code == 200:
        assert len(r.json()["data"]) == min(limit, 7)


def test_preview_unknown_source_404(client):
    login(client)
    assert client.get(preview_path(999)).status_code == 404


# ---------------------------------------------------------------- /targets?type=
def test_targets_type_filter(client):
    data = client.get("/status/api/targets?type=x_account").json()["data"]
    assert {t["target_type"] for t in data} == {"x_account"} and len(data) == 4
    kw = client.get("/status/api/targets?type=keyword").json()["data"]
    assert [t["target_type"] for t in kw] == ["keyword"] and kw[0]["handle"] is None   # 키워드 내용 비공개


def test_targets_type_invalid_is_422(client):
    assert client.get("/status/api/targets?type=board").status_code == 422
    assert client.get("/status/api/targets?type=bad").status_code == 422


# ---------------------------------------------------------------- PUBLIC_READ=false
@pytest.mark.parametrize("path", [X, SOURCES, "/status/api/targets?type=x_account"])
def test_public_read_false_anonymous_is_401(client, monkeypatch, path):
    monkeypatch.setattr(settings, "PUBLIC_READ", False)
    assert client.get(path).status_code == 401
