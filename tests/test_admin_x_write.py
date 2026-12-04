"""3단계 쓰기 — POST /status/api/targets (x_account 만) · PATCH /status/api/targets/{id} {status}.

실제 X 호출 없음: get_x_lookup 의존성을 'XCollector.lookup_user + httpx.MockTransport' 로 바꿔 끼움.
users/by 가짜 응답은 tests/fixtures/x_users_by.json (11/29 실응답에서 id·username 만 옮김, 다른 필드·errors 형태는 확인 안 됨).
"""
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from src.admin import write_router
from src.admin.deps import get_store
from src.admin.security import login_limiter, lookup_limiter
from src.collectors.api.x import XCollector
from src.config.settings import settings
from src.main import app
from src.services import x_budget
from tests.admin_fake import LEAK, PASSWORD, FakeWriteStore

TARGETS = "/status/api/targets"
FAKE_TOKEN = "fake-x-bearer-write-0000"
USERS_BY = {u["username"]: u["id"] for u in json.loads(
    (Path(__file__).parent / "fixtures" / "x_users_by.json").read_text(encoding="utf-8"))["data"]}


def users_by_ok(req: httpx.Request) -> httpx.Response:
    want = req.url.params["usernames"].lower()
    data = [{"id": i, "username": u} for u, i in USERS_BY.items() if u.lower() == want]
    return httpx.Response(200, json={"data": data} if data else {})


class FakeX:
    """가짜 transport. handler 를 바꿔 끼우고, 실제로 나간 요청 수(=과금 횟수)를 셈."""

    def __init__(self):
        self.handler = users_by_ok
        self.requests: list[httpx.Request] = []
        self._seq = 0

    async def lookup(self, source, handle):
        def wrapped(req):
            self.requests.append(req)
            return self.handler(req)
        self._seq += 1
        src = SimpleNamespace(name=f"x-write-t{self._seq}", cfg=lambda k, d=None: 0 if k == "delay_ms" else d)
        async with httpx.AsyncClient(transport=httpx.MockTransport(wrapped)) as client:
            return await XCollector(src, client=client).lookup_user(handle)


@pytest.fixture
def store():
    s = FakeWriteStore()
    s.add_user("ed", "editor")
    s.add_user("boss", "admin")
    return s


@pytest.fixture
def fake_x():
    return FakeX()


@pytest.fixture
def client(store, fake_x, monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_READ", True)        # 공개 읽기가 켜져 있어도 쓰기는 막혀야 함
    monkeypatch.setattr(settings, "X_BEARER_TOKEN", SecretStr(FAKE_TOKEN))
    monkeypatch.setattr(settings, "X_MAX_ACTIVE_ACCOUNTS", 30)
    monkeypatch.setattr(settings, "X_LOOKUP_DAILY_LIMIT", 10)
    login_limiter.reset()
    lookup_limiter.reset()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[write_router.get_x_lookup] = lambda: fake_x.lookup
    yield TestClient(app)
    app.dependency_overrides.clear()


def as_user(client, username) -> dict:
    r = client.post("/status/api/login", json={"username": username, "password": PASSWORD})
    return {"X-CSRF-Token": r.json()["csrf_token"]}


def add(client, headers, value="Laftel_net", target_type="x_account"):
    return client.post(TARGETS, json={"target_type": target_type, "value": value}, headers=headers)


def code(r):
    return r.json()["detail"]["code"]


def nothing_happened(store, fake_x):
    assert store.created == [] and fake_x.requests == []
    assert lookup_limiter._count == 0                         # 한도도 소비하지 않음


# ================================================================ 권한 (세션 → CSRF → 역할)
@pytest.mark.parametrize("public_read", [True, False])
def test_anonymous_writes_are_401(client, store, fake_x, monkeypatch, public_read):
    monkeypatch.setattr(settings, "PUBLIC_READ", public_read)
    assert add(client, {}).status_code == 401
    assert client.patch(f"{TARGETS}/14", json={"status": "paused"}).status_code == 401
    nothing_happened(store, fake_x)


@pytest.mark.parametrize("headers", [{}, {"X-CSRF-Token": "wrong"}])
def test_admin_without_valid_csrf_is_403(client, store, fake_x, headers):
    as_user(client, "boss")
    assert add(client, headers).status_code == 403
    assert client.patch(f"{TARGETS}/14", json={"status": "paused"}, headers=headers).status_code == 403
    nothing_happened(store, fake_x)
    assert store.target_rows[3][0].status == "active"


def test_editor_is_403(client, store, fake_x):
    h = as_user(client, "ed")
    assert add(client, h).status_code == 403
    assert client.patch(f"{TARGETS}/14", json={"status": "paused"}, headers=h).status_code == 403
    nothing_happened(store, fake_x)


# ================================================================ POST: 형식
@pytest.mark.parametrize("target_type", ["keyword", "board", "rss_feed", ""])
def test_only_x_account_can_be_added(client, store, fake_x, target_type):
    r = add(client, as_user(client, "boss"), value="팝업", target_type=target_type)
    assert r.status_code == 400 and code(r) == "unsupported_target_type"
    nothing_happened(store, fake_x)


@pytest.mark.parametrize("value", ["", "@", "   ", "a" * 16, "a-b", "한글", "abc\n", "abc def", "a.b", "@@abc",
                                   "abc​"])
def test_invalid_handle_is_400(client, store, fake_x, value):
    r = add(client, as_user(client, "boss"), value=value)
    assert r.status_code == 400 and code(r) == "invalid_handle"
    nothing_happened(store, fake_x)


@pytest.mark.parametrize("value,stored", [
    ("Laftel_net", "Laftel_net"), ("@Laftel_net", "Laftel_net"), ("  mcastle_kr  ", "mcastle_kr"),
])
def test_handle_normalized(client, store, value, stored):
    r = add(client, as_user(client, "boss"), value=value)
    assert r.status_code == 201 and r.json()["data"]["value"] == stored


def test_fifteen_chars_is_valid_format(client, store, fake_x):
    """형식은 통과 → users/by 까지 감 (가짜 응답엔 없어서 404). 16자는 위에서 400."""
    r = add(client, as_user(client, "boss"), value="a" * 15)
    assert r.status_code == 404 and code(r) == "x_user_not_found" and len(fake_x.requests) == 1


# ================================================================ POST: 소스 · 예산
def test_missing_x_source_is_404(client, fake_x, monkeypatch):
    s = FakeWriteStore(with_x=False)
    s.add_user("boss", "admin")
    app.dependency_overrides[get_store] = lambda: s
    r = add(client, as_user(client, "boss"))
    assert r.status_code == 404 and code(r) == "source_not_found"
    assert fake_x.requests == [] and lookup_limiter._count == 0


@pytest.mark.parametrize("budget", [None, 0, -1, "5", True])
def test_budget_not_set_is_409(client, store, fake_x, budget):
    store.source_by_id[1].config["monthly_budget_usd"] = budget
    r = add(client, as_user(client, "boss"))
    assert r.status_code == 409 and code(r) == "x_budget_not_set"
    nothing_happened(store, fake_x)


def test_budget_exceeded_is_409(client, store, fake_x):
    store.month_reads_total = 1000                            # 1000 × 0.005 = $5 ≥ 예산 $5 → 컬렉터도 막는 상태
    r = add(client, as_user(client, "boss"))
    assert r.status_code == 409 and code(r) == "x_budget_exceeded"
    nothing_happened(store, fake_x)


# ================================================================ POST: 중복 · 상한
@pytest.mark.parametrize("value", ["ANIPLUSTV", "aniplustv", "@AniplusTV", "  aniPLUStv ", "PAUSED_ACC"])
def test_duplicate_case_insensitive_is_409(client, store, fake_x, value):
    r = add(client, as_user(client, "boss"), value=value)
    assert r.status_code == 409 and code(r) == "duplicate_target"
    nothing_happened(store, fake_x)


def test_db_unique_violation_is_409(client, store, fake_x):
    """앱 검사 통과 뒤 DB uq_target 에 걸림(경합) → 500 이 아니라 409. 조회 비용은 이미 나감."""
    store.force_db_duplicate = True
    r = add(client, as_user(client, "boss"))
    assert r.status_code == 409 and code(r) == "duplicate_target"
    assert len(fake_x.requests) == 1 and store.created == []


def test_active_account_limit(client, store, fake_x):
    """기본 30. 지금 active 3개(11·13·14) + 26 = 29 → 30번째 추가는 201, 31번째는 409."""
    store.add_x_accounts(26)
    h = as_user(client, "boss")
    assert add(client, h, value="Laftel_net").status_code == 201
    r = add(client, h, value="mcastle_kr")
    assert r.status_code == 409 and code(r) == "account_limit_reached"
    assert len(fake_x.requests) == 1                          # 막힌 요청은 X 를 부르지 않음


def test_paused_and_broken_do_not_count_toward_limit(client, store):
    store.add_x_accounts(30, status="paused", prefix="p")
    store.add_x_accounts(30, status="broken", prefix="b")
    r = add(client, as_user(client, "boss"))
    assert r.status_code == 201


def test_limit_follows_setting(client, store, monkeypatch):
    monkeypatch.setattr(settings, "X_MAX_ACTIVE_ACCOUNTS", 3)  # active 3개 → 꽉 참
    r = add(client, as_user(client, "boss"))
    assert r.status_code == 409 and code(r) == "account_limit_reached"


# ================================================================ POST: 일일 한도 · users/by
def test_daily_lookup_limit_is_429_without_calling_x(client, store, fake_x, monkeypatch):
    monkeypatch.setattr(settings, "X_LOOKUP_DAILY_LIMIT", 2)
    h = as_user(client, "boss")
    assert add(client, h, value="Laftel_net").status_code == 201
    assert add(client, h, value="mcastle_kr").status_code == 201
    r = add(client, h, value="daewonmedia_tv")
    assert r.status_code == 429 and code(r) == "lookup_daily_limit"
    assert len(fake_x.requests) == 2


def test_failed_lookup_still_consumes_daily_limit(client, store, fake_x, monkeypatch):
    """조회 실패·타임아웃도 과금됐을 수 있음 → 호출 직전에 센다."""
    monkeypatch.setattr(settings, "X_LOOKUP_DAILY_LIMIT", 1)
    fake_x.handler = lambda req: httpx.Response(500)
    h = as_user(client, "boss")
    assert add(client, h).status_code == 502
    fake_x.handler = users_by_ok
    r = add(client, h)
    assert r.status_code == 429 and len(fake_x.requests) == 1


def test_user_not_found_is_404_and_not_created(client, store, fake_x):
    r = add(client, as_user(client, "boss"), value="nobody_here_x")
    assert r.status_code == 404 and code(r) == "x_user_not_found"
    assert store.created == [] and len(fake_x.requests) == 1


@pytest.mark.parametrize("handler", [
    lambda req: httpx.Response(500), lambda req: httpx.Response(503), lambda req: httpx.Response(429),
    lambda req: httpx.Response(401), lambda req: httpx.Response(200, text="not json"),
])
def test_x_api_error_is_502(client, store, fake_x, handler):
    fake_x.handler = handler
    r = add(client, as_user(client, "boss"))
    assert r.status_code == 502 and code(r) == "x_api_error"
    assert store.created == [] and len(fake_x.requests) == 1   # 재시도 없음
    assert FAKE_TOKEN not in r.text


def test_x_timeout_is_502(client, store, fake_x):
    def boom(req):
        raise httpx.ReadTimeout("timed out", request=req)
    fake_x.handler = boom
    r = add(client, as_user(client, "boss"))
    assert r.status_code == 502 and code(r) == "x_api_error" and store.created == []


def test_missing_token_is_503_without_consuming_limit(client, store, fake_x, monkeypatch):
    monkeypatch.setattr(settings, "X_BEARER_TOKEN", None)
    r = add(client, as_user(client, "boss"))
    assert r.status_code == 503 and code(r) == "x_token_not_set"
    nothing_happened(store, fake_x)


# ================================================================ POST: 성공
def test_create_success(client, store, fake_x):
    h = as_user(client, "boss")
    r = add(client, h, value="@Laftel_net")
    assert r.status_code == 201
    body = r.json()
    assert body["meta"] == {"lookup_cost_usd": x_budget.LOOKUP_COST_USD}
    d = body["data"]
    assert (d["value"], d["target_type"], d["status"], d["is_verified"], d["source_name"]) == \
        ("Laftel_net", "x_account", "active", False, "x")
    # x_user_id 는 저장만 하고 응답에는 안 나감
    assert store.created[0].x_user_id == USERS_BY["Laftel_net"]
    assert "x_user_id" not in d and USERS_BY["Laftel_net"] not in r.text
    # 요청은 1번, 토큰은 헤더로만
    (req,) = fake_x.requests
    assert req.url.params["usernames"] == "Laftel_net" and FAKE_TOKEN not in str(req.url)
    # 기존 verify 흐름으로 이어짐 (예산 $5 설정됨)
    v = client.post(f"{TARGETS}/{d['id']}/verify", headers=h)
    assert v.status_code == 200 and v.json()["is_verified"] is True


def test_create_response_has_no_forbidden_fields(client, store):
    r = add(client, as_user(client, "boss"))
    for key in ("x_user_id", "last_seen_external_id", "raw_data", "content", "config", "api_key", "token"):
        assert key not in r.json()["data"]
    assert LEAK not in r.text and FAKE_TOKEN not in r.text


# ================================================================ 감사 로그
def test_audit_log_on_create(client, store, caplog):
    caplog.set_level(logging.INFO, logger="miroyiro-scrap.admin")
    h = as_user(client, "boss")
    add(client, h, value="Laftel_net")
    lines = [r.getMessage() for r in caplog.records if r.name == "miroyiro-scrap.admin"]
    assert any("action=create" in m and "by=boss" in m and "Laftel_net" in m and "result=ok" in m for m in lines)
    text = "\n".join(lines)
    assert USERS_BY["Laftel_net"] not in text and FAKE_TOKEN not in text and h["X-CSRF-Token"] not in text


def test_audit_log_on_reject_escapes_input(client, store, caplog):
    caplog.set_level(logging.INFO, logger="miroyiro-scrap.admin")
    add(client, as_user(client, "boss"), value="evil\nresult=ok")
    lines = [r.getMessage() for r in caplog.records if r.name == "miroyiro-scrap.admin"]
    rejected = [m for m in lines if "result=rejected" in m]
    assert len(rejected) == 1 and "code=invalid_handle" in rejected[0] and "by=boss" in rejected[0]
    assert "\n" not in rejected[0]                                    # 입력의 줄바꿈으로 가짜 로그 줄을 못 만듦


# ================================================================ PATCH
def patch(client, headers, target_id, status_):
    return client.patch(f"{TARGETS}/{target_id}", json={"status": status_}, headers=headers)


def test_pause_and_resume(client, store, caplog):
    caplog.set_level(logging.INFO, logger="miroyiro-scrap.admin")
    h = as_user(client, "boss")
    r = patch(client, h, 14, "paused")
    assert r.status_code == 200 and r.json()["data"]["status"] == "paused"
    assert store.target_rows[3][0].status == "paused"
    r = patch(client, h, 14, "active")
    assert r.status_code == 200 and r.json()["data"]["status"] == "active"
    lines = [x.getMessage() for x in caplog.records if x.name == "miroyiro-scrap.admin"]
    assert any("action=pause" in m and "by=boss" in m and "ANIPLUSTV" in m for m in lines)
    assert any("action=resume" in m and "by=boss" in m for m in lines)
    assert "x_user_id" not in r.json()["data"]


def test_same_status_is_idempotent(client, store):
    r = patch(client, as_user(client, "boss"), 14, "active")
    assert r.status_code == 200 and r.json()["data"]["status"] == "active"


@pytest.mark.parametrize("value", ["broken", "deleted", "", "PAUSED", "Active", None, 1])
def test_patch_invalid_status_is_400(client, store, value):
    r = patch(client, as_user(client, "boss"), 14, value)
    assert r.status_code == 400 and code(r) == "invalid_status"
    assert store.target_rows[3][0].status == "active"


def test_patch_unknown_target_404(client):
    assert patch(client, as_user(client, "boss"), 999, "paused").status_code == 404


@pytest.mark.parametrize("target_id", [2, 15])        # board(animate) · keyword(x)
def test_patch_non_x_account_is_400(client, store, target_id):
    r = patch(client, as_user(client, "boss"), target_id, "paused")
    assert r.status_code == 400 and code(r) == "unsupported_target_type"


def test_resume_over_limit_is_409(client, store, monkeypatch):
    monkeypatch.setattr(settings, "X_MAX_ACTIVE_ACCOUNTS", 3)  # active 3개로 꽉 참
    r = patch(client, as_user(client, "boss"), 12, "active")   # paused_acc 재개
    assert r.status_code == 409 and code(r) == "account_limit_reached"
    assert store.target_rows[1][0].status == "paused"


def test_resume_broken_counts_limit_too(client, store, monkeypatch):
    store.target_rows[2][0].status = "broken"                   # active 2개
    monkeypatch.setattr(settings, "X_MAX_ACTIVE_ACCOUNTS", 3)
    assert patch(client, as_user(client, "boss"), 13, "active").status_code == 200
    r = patch(client, as_user(client, "boss"), 12, "active")
    assert r.status_code == 409


def test_pausing_never_blocked_by_limit(client, store, monkeypatch):
    monkeypatch.setattr(settings, "X_MAX_ACTIVE_ACCOUNTS", 0)
    assert patch(client, as_user(client, "boss"), 14, "paused").status_code == 200


# ================================================================ /dashboard/x worst_case_month_usd
def test_worst_case_default_cap(client):
    """active+검증 계정 2개(13·14) × 기본 1회 상한 100 × $0.005 × 30회 = $30."""
    d = client.get("/status/api/dashboard/x").json()["data"]
    assert d["worst_case_month_usd"] == pytest.approx(30.0)
    assert d["worst_case_per_account_usd"] == pytest.approx(15.0)


def test_worst_case_uses_per_run_read_cap(client, store):
    store.source_by_id[1].config["per_run_read_cap"] = 20
    d = client.get("/status/api/dashboard/x").json()["data"]
    assert d["worst_case_month_usd"] == pytest.approx(2 * 20 * 0.005 * 30)
    assert d["worst_case_per_account_usd"] == pytest.approx(20 * 0.005 * 30)


def test_worst_case_excludes_paused_unverified_broken(client, store):
    store.target_rows[2][0].status = "broken"
    d = client.get("/status/api/dashboard/x").json()["data"]
    assert d["worst_case_month_usd"] == pytest.approx(15.0)    # 14 하나만


# ================================================================ 범위 밖 (삭제 없음)
def test_delete_does_not_exist(client):
    assert client.delete(f"{TARGETS}/14", headers=as_user(client, "boss")).status_code == 405
