"""5-d KOPIS 검수 (O/X) — /status/api/review/kopis. 실제 앱 + FakeReviewStore (DB·backend 없음).

실패 케이스 먼저: 인증·CSRF·범위·멱등(409)·종료·사유·게시 실패(502, pending 유지)·누출·500 고정 본문 → 마지막에 성공.
"""
import asyncio
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from src.admin.deps import get_store
from src.admin.review_router import REASON_MAX
from src.admin.security import login_limiter
from src.admin.web import ADMIN_500
from src.clients.backend_client import BackendError
from src.config.settings import settings
from src.main import app
from tests.admin_fake import LEAK, PASSWORD, FakeReviewStore
from tests.test_admin_read import leaks

BASE = "/status/api/review/kopis"
WHITELIST = {"id", "title", "cast", "cast_names", "start_at", "end_at", "ended", "missing_dates", "venue", "area",
             "genre", "visit", "performance_status", "kopis_id", "artist_matched", "confidence", "rule",
             "llm_suggestion", "created_at"}
FORBIDDEN_KEYS = {"raw_data", "booking_sites", "poster_url", "ticket_price", "schedule", "venue_id", "url",
                  "source_url", "summary", "artist_id", "reviewed_by", "reject_reason", "event_data"}


@pytest.fixture
def store():
    s = FakeReviewStore()
    s.add_user("ed", "editor")
    s.add_user("boss", "admin")
    s.add_user("odd", "viewer")          # ROLE_RANK 에 없는 역할
    return s


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_READ", True)        # 공개 읽기가 켜져 있어도 검수는 로그인 필요
    login_limiter.reset()
    app.dependency_overrides[get_store] = lambda: store
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def login(client, user="ed") -> dict:
    r = client.post("/status/api/login", json={"username": user, "password": PASSWORD})
    assert r.status_code == 200
    return {"X-CSRF-Token": r.json()["csrf_token"]}


def approve(client, item_id, headers):
    return client.post(f"{BASE}/{item_id}/approve", headers=headers)


def reject(client, item_id, headers, reason="중복 공연"):
    return client.post(f"{BASE}/{item_id}/reject", headers=headers, json={"reason": reason})


def code(r):
    return r.json()["detail"]["code"]


# ---------------------------------------------------------------- 인증·권한
def test_anonymous_cannot_list_or_write_even_with_public_read(client, store):
    assert client.get(BASE).status_code == 401
    assert client.post(f"{BASE}/101/approve").status_code == 401
    assert client.post(f"{BASE}/101/reject", json={"reason": "x"}).status_code == 401
    assert store.items[101].status == "pending" and store.publish_calls == 0


@pytest.mark.parametrize("headers", [{}, {"X-CSRF-Token": "wrong"}])
def test_missing_or_wrong_csrf_is_403_and_nothing_changes(client, store, headers):
    login(client)
    assert approve(client, 101, headers).status_code == 403
    assert reject(client, 102, headers).status_code == 403
    assert store.items[101].status == store.items[102].status == "pending" and store.publish_calls == 0


def test_unknown_role_is_403(client, store):
    h = login(client, "odd")
    assert approve(client, 101, h).status_code == 403
    assert reject(client, 102, h).status_code == 403
    assert store.items[101].status == "pending"


# ---------------------------------------------------------------- 범위
@pytest.mark.parametrize("item_id", [999, 201, 301])     # 없음 · anissia · tmdb
def test_out_of_scope_or_unknown_is_404(client, store, item_id):
    h = login(client)
    for r in (approve(client, item_id, h), reject(client, item_id, h)):
        assert r.status_code == 404 and code(r) == "review_item_not_found"
    if item_id in store.items:
        assert store.items[item_id].status == "pending"


def test_list_is_kopis_pending_only(client):
    login(client)
    body = client.get(BASE).json()
    ids = [i["id"] for i in body["data"]]
    assert set(ids) == {101, 102, 103, 104, 105, 106, 109, 110}
    assert body["meta"]["total"] == 8


# ---------------------------------------------------------------- 멱등·충돌
def test_already_reviewed_is_409(client, store):
    h = login(client)
    r = approve(client, 107, h)
    assert r.status_code == 409 and code(r) == "already_published"
    r = reject(client, 108, h)
    assert r.status_code == 409 and code(r) == "already_rejected"
    r = approve(client, 108, h)
    assert r.status_code == 409 and code(r) == "already_rejected"
    assert store.publish_calls == 0


def test_repeat_approve_and_reject_after_approve_are_409(client, store):
    h = login(client)
    assert approve(client, 101, h).status_code == 200
    r = approve(client, 101, h)
    assert r.status_code == 409 and code(r) == "already_published"
    r = reject(client, 101, h)
    assert r.status_code == 409 and code(r) == "already_published"
    assert store.items[101].status == "published" and store.publish_calls == 1


def test_concurrent_approve_only_one_wins(store, monkeypatch):
    """두 요청이 사전 검사를 같이 통과해도 publish 안 잠금(FOR UPDATE 흉내)에서 하나만 성공."""
    monkeypatch.setattr(settings, "PUBLIC_READ", True)
    login_limiter.reset()
    app.dependency_overrides[get_store] = lambda: store

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
            r = await c.post("/status/api/login", json={"username": "ed", "password": PASSWORD})
            h = {"X-CSRF-Token": r.json()["csrf_token"]}
            return await asyncio.gather(c.post(f"{BASE}/101/approve", headers=h),
                                        c.post(f"{BASE}/101/approve", headers=h))
    try:
        results = asyncio.run(run())
    finally:
        app.dependency_overrides.clear()
    assert sorted(r.status_code for r in results) == [200, 409]
    assert store.publish_calls == 1 and store.items[101].status == "published"


# ---------------------------------------------------------------- 검사 실패
def test_ended_event_cannot_be_approved_but_can_be_rejected(client, store):
    h = login(client)
    r = approve(client, 104, h)
    assert r.status_code == 409 and code(r) == "event_ended"
    assert store.items[104].status == "pending" and store.publish_calls == 0
    assert reject(client, 104, h, "종료된 공연").status_code == 200


def test_ended_uses_start_when_no_end_and_today_end_is_still_ok(client, store):
    h = login(client)
    r = approve(client, 109, h)                       # 종료일 없음 + 시작일이 지남
    assert r.status_code == 409 and code(r) == "event_ended"
    assert approve(client, 110, h).status_code == 200  # 오늘 끝나는 공연 = 승인 가능 (경계)


def test_missing_event_data_is_400_and_stays_pending(client, store):
    h = login(client)
    r = approve(client, 105, h)
    assert r.status_code == 400 and code(r) == "publish_invalid"
    assert store.items[105].status == "pending"


@pytest.mark.parametrize("body,expected", [
    ({"reason": ""}, "reason_required"), ({"reason": "   \n\t"}, "reason_required"), ({}, "reason_required"),
    ({"reason": None}, "reason_required"), ({"reason": 123}, "reason_required"),
    ({"reason": "가" * (REASON_MAX + 1)}, "reason_too_long"),
])
def test_reject_reason_is_required_and_bounded(client, store, body, expected):
    h = login(client)
    r = client.post(f"{BASE}/102/reject", headers=h, json=body)
    assert r.status_code == 400 and code(r) == expected
    assert store.items[102].status == "pending"


def test_reject_reason_at_limit_is_ok(client, store):
    h = login(client)
    assert reject(client, 102, h, "  " + "가" * REASON_MAX + "  ").status_code == 200
    assert store.items[102].reject_reason == "가" * REASON_MAX


# ---------------------------------------------------------------- 게시 실패 → 502, pending 유지, 재시도
@pytest.mark.parametrize("exc", [BackendError(503, "backend down"), httpx.ConnectError("connection refused")])
def test_backend_failure_is_502_item_stays_pending_and_retry_works(client, store, exc, caplog):
    h = login(client)
    store.publish_errors = [exc]
    with caplog.at_level(logging.INFO, logger="miroyiro-scrap.admin"):
        r = approve(client, 101, h)
    assert r.status_code == 502 and code(r) == "publish_failed"
    assert store.items[101].status == "pending"
    assert any("action=approve by=ed item=101 result=failed code=publish_failed" in m for m in caplog.messages)
    assert "backend down" not in r.text and "refused" not in r.text
    r = approve(client, 101, h)                       # 같은 버튼 = 재시도
    assert r.status_code == 200 and store.items[101].status == "published"


def test_unexpected_error_is_fixed_500_body(client, store):
    h = login(client)
    store.fail = True
    for r in (client.get(BASE), approve(client, 101, h), reject(client, 102, h)):
        assert r.status_code == 500 and r.json() == ADMIN_500
        for bad in (LEAK, "/srv/", "hunter2", "Traceback", "RuntimeError"):
            assert bad not in r.text


# ---------------------------------------------------------------- 누출 (화이트리스트)
def test_list_fields_are_whitelisted_and_nothing_leaks(client):
    login(client)
    body = client.get(BASE).json()
    for item in body["data"]:
        assert set(item) == WHITELIST
        assert set(item["rule"]) == {"verdict", "reasons", "hard_excluded", "jpop_hint"}
        assert item["llm_suggestion"] is None
    import re
    assert leaks(body, FORBIDDEN_KEYS, [re.compile(LEAK), re.compile(r"https?://")]) == []
    text = client.get(BASE).text
    for bad in (LEAK, "http", "booking", "poster", "99,000", "18:00", "예매처"):
        assert bad not in text, bad


def test_venue_is_cleaned_and_dates_are_kst(client):
    login(client)
    item = {i["id"]: i for i in client.get(BASE).json()["data"]}[101]
    assert item["venue"] == "KSPO DOME (올림픽홀)"
    assert item["start_at"].endswith("+09:00") and item["kopis_id"] == "PF1"


# ---------------------------------------------------------------- 규칙 판정 매핑
def test_rule_verdict_mapping(client):
    login(client)
    by_id = {i["id"]: i for i in client.get(BASE).json()["data"]}
    assert by_id[101]["rule"]["verdict"] == "target_auto" and by_id[101]["rule"]["reasons"] == []
    assert by_id[102]["rule"]["verdict"] == "signal" and by_id[102]["rule"]["jpop_hint"] is True
    assert by_id[103]["rule"]["verdict"] == "none"
    assert {"visit_not_y", "artist_unmatched"} <= set(by_id[103]["rule"]["reasons"])
    assert by_id[106]["rule"]["hard_excluded"] is True and "vocaloid" in by_id[106]["rule"]["reasons"]
    assert by_id[104]["ended"] is True and by_id[105]["missing_dates"] is True
    assert by_id[101]["artist_matched"] is True and by_id[102]["artist_matched"] is False


# ---------------------------------------------------------------- 감사 로그
def test_audit_log_lines(client, store, caplog):
    h = login(client)
    with caplog.at_level(logging.INFO, logger="miroyiro-scrap.admin"):
        approve(client, 101, h)
        approve(client, 107, h)
        reject(client, 102, h, "가짜\n review action=approve by=boss item=1 result=ok")
    lines = [m for m in caplog.messages if m.startswith("review ")]
    assert "review action=approve by=ed item=101 result=ok" in lines
    assert "review action=approve by=ed item=107 result=rejected code=already_published" in lines
    rej = [m for m in lines if "action=reject" in m]
    assert len(rej) == 1 and "\n" not in rej[0] and "result=ok" in rej[0] and "\\n" in rej[0]


# ---------------------------------------------------------------- 성공
def test_editor_approves(client, store):
    h = login(client, "ed")
    r = approve(client, 101, h)
    assert r.status_code == 200 and r.json() == {"data": {"id": 101, "status": "published"}}
    assert store.items[101].status == "published" and store.items[101].reviewed_by is None


def test_admin_rejects_with_trimmed_reason(client, store):
    h = login(client, "boss")
    r = reject(client, 103, h, "  내한 공연 아님  ")
    assert r.status_code == 200 and r.json() == {"data": {"id": 103, "status": "rejected"}}
    assert store.items[103].reject_reason == "내한 공연 아님" and store.items[103].reviewed_by is None
    assert 103 not in [i["id"] for i in client.get(BASE).json()["data"]]
