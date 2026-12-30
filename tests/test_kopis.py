"""KOPIS: 상세 → CollectedItem → 공연 이벤트.

위쪽 테스트는 픽스처 없이 돈다. 아래쪽(실제 응답)은 tests/fixtures/kopis_*.xml 이 있을 때만 (키가 필요해서 명주가 저장).
"""
import asyncio
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from src.collectors import base_api_collector
from src.collectors.api.kopis import KopisCollector
from src.config.settings import settings
from src.models.enums import ProcessedCategory
from src.parsers.kopis_parser import KopisParser, cast_names, parse_kopis_date
from tests.conftest import FIXTURES


def _source():
    return SimpleNamespace(name="kopis-test", base_url=None, cfg=lambda k, d=None: {"delay_ms": 0}.get(k, d))


def _collector():
    return KopisCollector(_source(), client=httpx.AsyncClient())


def _raw(item):
    return SimpleNamespace(title=item.title, content=None, raw_data=item.raw_data,
                           external_id=item.external_id, url=item.url)


DETAIL = {
    "mt20id": "PF999999", "title": "Ado WORLD TOUR in Seoul", "venue": "KSPO DOME",
    "start_date": "2026.12.20", "end_date": "2026.12.21", "cast": "Ado 등", "visit": "Y",
    "updated_at": "2026-11-20 10:00:00", "poster_url": "http://www.kopis.or.kr/upload/x.gif",
}


def test_cast_names():
    assert cast_names("Ado, 요루시카 등") == ["Ado", "요루시카"]
    assert cast_names("YOASOBI") == ["YOASOBI"]
    assert cast_names(None) == []


def test_parse_kopis_date():
    assert parse_kopis_date("2026.12.20").isoformat() == "2026-12-20"
    assert parse_kopis_date("2026-12-20") is None


def test_to_item():
    item = _collector().to_item(DETAIL)
    assert item.external_id == "PF999999"
    assert item.url == "https://kopis.or.kr/por/db/pblprfr/pblprfrView.do?mt20Id=PF999999"
    assert item.published_at.isoformat() == "2026-11-20T10:00:00+09:00"
    assert item.content is None and item.images is None     # 포스터는 raw_data 에만
    assert item.raw_data["poster_url"].endswith("x.gif")


def test_parser_concert_event():
    parsed = KopisParser().parse(_raw(_collector().to_item(DETAIL)), source_name="kopis")
    assert parsed.category == ProcessedCategory.CONCERT
    assert parsed.keywords == ["Ado"]
    ev = parsed.event_data
    assert ev["type"] == "concert" and ev["category"] == "jpop" and ev["source"] == "kopis"
    assert ev["start_at"] == "2026-12-20T00:00:00+09:00"
    assert ev["end_at"] == "2026-12-21T23:59:00+09:00"
    assert ev["venue"] == "KSPO DOME" and ev["is_all_day"] is True
    assert ev["source_id"] == "PF999999"


def test_parser_bad_date_leaves_event_empty():
    parsed = KopisParser().parse(_raw(_collector().to_item({**DETAIL, "start_date": "미정"})), source_name="kopis")
    assert parsed.event_data is None          # → 검수에서 관리자가 날짜 입력 (자동 게시 안 됨)


# ---------------------------------------------------------------- 실제 응답 픽스처
def _need(*names):
    missing = [n for n in names if not (FIXTURES / n).exists()]
    if missing:
        pytest.skip(f"픽스처 없음: {missing} (save_kopis_fixture.py 로 저장)")


def test_real_list(fixture_text):
    _need("kopis_list.xml")
    rows = _collector().parse_list(fixture_text("kopis_list.xml"))
    assert 1 <= len(rows) <= 5
    assert all(r["mt20id"] and r["title"] for r in rows)


def test_real_detail_format(fixture_text):
    """실제 상세 응답: 날짜 '2026.12.12', updatedate 소수 초, 출연진 '… 등'."""
    _need("kopis_detail_visit_n.xml")
    detail = _collector().parse_detail(fixture_text("kopis_detail_visit_n.xml"))
    assert detail["mt20id"] == "PF307351" and detail["visit"] == "N"
    item = _collector().to_item(detail)
    assert item.published_at.isoformat() == "2026-11-24T15:00:03.042720+09:00"
    assert detail["booking_sites"][0]["name"] == "네이버N예약"
    parsed = KopisParser().parse(_raw(item), source_name="kopis")
    assert parsed.keywords[:2] == ["정화", "강한성"] and "등" not in parsed.keywords[-1]
    assert parsed.event_data["start_at"] == "2026-12-12T00:00:00+09:00"
    assert parsed.event_data["end_at"] == "2026-12-12T23:59:00+09:00"


def test_real_visit_y_detail(fixture_text):
    """실제 내한 공연 응답 (PF304185 요네즈 켄시): 공연장 공백·탭은 파서에서만 정리, raw_data 는 원문."""
    detail = _collector().parse_detail(fixture_text("kopis_detail_PF304185.xml"))
    assert detail["visit"] == "Y" and detail["cast"] == "요네즈 켄시"
    assert "\t" in detail["venue"]                                   # 원문 유지
    parsed = KopisParser().parse(_raw(_collector().to_item(detail)), source_name="kopis")
    assert parsed.keywords == ["요네즈 켄시"]
    ev = parsed.event_data
    assert ev["venue"] == "네이버 아레나 앳 인스파이어(구. 인스파이어 엔터테인먼트 리조트) (아레나)"
    assert ev["start_at"] == "2027-01-14T00:00:00+09:00" and ev["end_at"] == "2027-01-17T23:59:00+09:00"
    assert ev["source_url"] == "https://kopis.or.kr/por/db/pblprfr/pblprfrView.do?mt20Id=PF304185"
    assert "ticket_url" not in ev          # be 요청 형식 확인 전까지 raw_data(booking_sites)에만
    assert detail["booking_sites"][0]["url"].startswith("http://ticket.interpark.com/")


def test_real_blank_cast(fixture_text):
    """PF302829: prfcast 가 공백 한 칸 → keywords 비어 있음 (매칭은 제목에만 의존)."""
    detail = _collector().parse_detail(fixture_text("kopis_detail_PF302829.xml"))
    assert detail["visit"] == "Y"
    parsed = KopisParser().parse(_raw(_collector().to_item(detail)), source_name="kopis")
    assert parsed.keywords == []
    assert parsed.title == "NANAOAKARI, ALL EYES in Seoul"


def test_collect_keeps_only_visit_y(fixture_text, monkeypatch):
    """목록 → 상세 → visit=Y 만 남는지 (전 기간 구간을 돌므로 같은 공연은 한 번만). 상세는 실제 응답 그대로."""
    _need("kopis_list.xml", "kopis_detail_visit_n.xml")
    monkeypatch.setattr(settings, "KOPIS_API_KEY", SecretStr("k"))

    async def _no_sleep(_):
        return None
    monkeypatch.setattr(base_api_collector, "_sleep", _no_sleep)
    # 픽스처 목록 종료일(2026-12-04~12)이 '지난 공연'으로 빠지지 않게 오늘을 고정 (실제 날짜에 따라 깨지던 테스트)
    from datetime import date as _date
    monkeypatch.setattr(KopisCollector, "today", lambda self: _date(2026, 12, 4))

    list_xml = fixture_text("kopis_list.xml")
    y, n = fixture_text("kopis_detail_PF304185.xml"), fixture_text("kopis_detail_visit_n.xml")
    first_id = _collector().parse_list(list_xml)[0]["mt20id"]

    def handler(req):
        if req.url.path.endswith("/pblprfr"):
            return httpx.Response(200, text=list_xml)
        return httpx.Response(200, text=y if req.url.path.endswith(first_id) else n)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await KopisCollector(_source(), client=client).collect(None, {"afterdate": "20261101"})

    result = asyncio.run(run())
    assert [i.external_id for i in result.items] == ["PF304185"]


# ---------- 상세 4xx: 그 항목만 건너뜀 / 401·403·429 · 임계치 초과는 잡 실패 ----------
SKIP_KEY = "TEST-KOPIS-SKIP-KEY"
_skip_seq = iter(range(10**6))


def _list_xml(ids):
    return "<dbs>" + "".join(f"<db><mt20id>{i}</mt20id><prfnm>t{i}</prfnm></db>" for i in ids) + "</dbs>"


def _detail_xml(mt20id):
    """visit=Y + 타겟(요네즈 켄시) 출연 → 명단 필터를 통과하는 상세. 건너뜀·재시도 테스트는 저장 필터와 무관하게 유지."""
    return (f"<dbs><db><mt20id>{mt20id}</mt20id><prfnm>t{mt20id}</prfnm><prfcast>요네즈 켄시</prfcast><visit>Y</visit>"
            f"<updatedate>2026-11-20 10:00:00</updatedate></db></dbs>")


def _collect_with(monkeypatch, ids, status_for):
    """목록 = ids (cpage 별 100건씩), 상세는 status_for(mt20id) 가 None 이면 visit=Y, 아니면 그 상태 코드.
    → (collector, 결과 또는 예외, 상세 요청한 mt20id 목록)"""
    monkeypatch.setattr(settings, "KOPIS_API_KEY", SecretStr(SKIP_KEY))

    async def _no_sleep(_):
        return None
    monkeypatch.setattr(base_api_collector, "_sleep", _no_sleep)
    detail_calls: list[str] = []

    def handler(req):
        if req.url.path.endswith("/pblprfr"):
            page = int(req.url.params["cpage"])
            return httpx.Response(200, text=_list_xml(ids[(page - 1) * 100: page * 100]))
        mt20id = req.url.path.rsplit("/", 1)[-1]
        detail_calls.append(mt20id)
        status = status_for(mt20id)
        return httpx.Response(status) if status else httpx.Response(200, text=_detail_xml(mt20id))

    source = SimpleNamespace(name=f"kopis-skip{next(_skip_seq)}", base_url=None,
                             cfg=lambda k, d=None: {"delay_ms": 0}.get(k, d))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            c = KopisCollector(source, client=client)
            try:
                return c, await c.collect(None, {"afterdate": "20261101"})
            except Exception as exc:   # noqa: BLE001
                return c, exc

    c, out = asyncio.run(run())
    return c, out, sorted(set(detail_calls), key=detail_calls.index)


def _ids(n):
    return [f"PF{i:06d}" for i in range(n)]


def test_detail_4xx_skips_item_and_continues(monkeypatch):
    ids = ["PF1", "PF2", "PF3", "PF4", "PF5", "PF6"]                       # 1/6 ≈ 17% → 임계치 안
    c, out, _ = _collect_with(monkeypatch, ids, lambda m: 404 if m == "PF1" else None)
    assert not isinstance(out, Exception), out
    assert [i.external_id for i in out.items] == ids[1:]
    [skip] = c.skipped
    assert skip["mt20id"] == "PF1" and skip["status"] == 404
    assert SKIP_KEY not in repr(c.skipped) and "/pblprfr/PF1" in skip["message"]


@pytest.mark.parametrize("status", [401, 403, 429])
def test_detail_auth_or_rate_limit_fails(monkeypatch, status):
    from src.collectors.base_api_collector import ApiError
    _, out, _ = _collect_with(monkeypatch, ["PF1", "PF2"], lambda m: status if m == "PF1" else None)
    assert isinstance(out, ApiError) and out.status == status


def _threshold(monkeypatch, n, k):
    bad = set(_ids(n)[:k])
    return _collect_with(monkeypatch, _ids(n), lambda m: 404 if m in bad else None)


def test_skip_count_at_limit_passes(monkeypatch):
    from src.collectors.api import kopis
    c, out, _ = _threshold(monkeypatch, 200, kopis.MAX_SKIP_COUNT)        # 20건 = 10% → 통과
    assert not isinstance(out, Exception), out
    assert len(c.skipped) == 20 and len(out.items) == 180


def test_skip_count_over_limit_fails_early(monkeypatch):
    from src.collectors.api import kopis
    _, out, calls = _threshold(monkeypatch, 200, kopis.MAX_SKIP_COUNT + 1)  # 21건 → 21번째에서 바로 중단
    assert isinstance(out, kopis.TooManySkipped), out
    assert len(calls) == 21
    assert SKIP_KEY not in str(out)


def test_skip_ratio_at_limit_passes(monkeypatch):
    c, out, _ = _threshold(monkeypatch, 10, 2)                             # 2/10 = 20% → 통과
    assert not isinstance(out, Exception), out
    assert len(c.skipped) == 2 and len(out.items) == 8


def test_skip_ratio_over_limit_fails(monkeypatch):
    from src.collectors.api import kopis
    _, out, calls = _threshold(monkeypatch, 10, 3)                         # 3/10 = 30% → 실패
    assert isinstance(out, kopis.TooManySkipped), out
    assert len(calls) == 10                                                # 비율은 다 돈 뒤 판정


# ---------- 비율 판정은 상세 조회 10건 이상일 때만 (소량에서 1~2건으로 잡이 실패하는 것 방지) ----------
def test_skip_ratio_not_applied_below_min_sample(monkeypatch):
    c, out, _ = _threshold(monkeypatch, 9, 3)                              # 9건 중 3건 = 33% 지만 9 < 10 → 통과
    assert not isinstance(out, Exception), out
    assert len(c.skipped) == 3 and len(out.items) == 6


def test_skip_ratio_applied_at_min_sample(monkeypatch):
    from src.collectors.api import kopis
    _, out, _ = _threshold(monkeypatch, 10, 3)                             # 10건 중 3건 = 30%, 10 ≥ 10 → 실패
    assert isinstance(out, kopis.TooManySkipped), out


# ---------- 전부 건너뛰면 실패 (소량이라 개수·비율에 안 걸려도 '0건 완료'로 덮지 않음) ----------
@pytest.mark.parametrize("n", [1, 9])
def test_all_skipped_fails_even_small_batch(monkeypatch, n):
    from src.collectors.api import kopis
    _, out, calls = _threshold(monkeypatch, n, n)                          # n건 전부 404
    assert isinstance(out, kopis.TooManySkipped), out
    assert len(calls) == n


def test_majority_skipped_small_batch_fails(monkeypatch):
    # (a) 변경: 10건 미만에선 비율 대신 '과반 건너뜀'이면 실패 (예전엔 9건 중 8건도 통과)
    from src.collectors.api import kopis
    _, out, _ = _threshold(monkeypatch, 9, 8)
    assert isinstance(out, kopis.TooManySkipped), out


@pytest.mark.parametrize("n, k, fails", [(8, 4, False), (8, 5, True), (9, 4, False), (9, 5, True), (3, 2, True),
                                         (3, 1, False)])
def test_small_batch_majority_rule(monkeypatch, n, k, fails):
    from src.collectors.api import kopis
    _, out, _ = _threshold(monkeypatch, n, k)
    assert isinstance(out, kopis.TooManySkipped) is fails, out


def test_no_details_is_not_all_skipped(monkeypatch):
    c, out, calls = _collect_with(monkeypatch, [], lambda m: None)         # 목록 0건 = 건너뛴 것 없음 → 정상 완료
    assert not isinstance(out, Exception), out
    assert out.items == [] and c.skipped == [] and calls == []


# ---------- 목록(fetch_list) 재시도: 400·5xx·타임아웃만, 총 3회, 2s→5s, 대기 합 상한 ----------
LIST_KEY = "TEST-KOPIS-LIST-KEY"


def _list_run(monkeypatch, plan, *, call=None):
    """목록 호출마다 plan 에서 하나씩 꺼내 응답 (int = 상태 코드, "timeout" = ReadTimeout, 200 = 1건 목록).
    plan 이 바닥나면 200. → (결과 또는 예외, 목록 호출 수, 기록된 대기 목록)"""
    monkeypatch.setattr(settings, "KOPIS_API_KEY", SecretStr(LIST_KEY))
    monkeypatch.setattr(settings, "HTTP_MAX_RETRIES", 3)
    sleeps: list[float] = []

    async def _rec_sleep(sec):
        sleeps.append(sec)
    monkeypatch.setattr(base_api_collector, "_sleep", _rec_sleep)
    plan = list(plan)
    calls = []

    def handler(req):
        calls.append(req.url.path)
        step = plan.pop(0) if plan else 200
        if step == "timeout":
            raise httpx.ReadTimeout("timed out", request=req)
        if step == 200:
            return httpx.Response(200, text=_list_xml(["PF1"]))
        return httpx.Response(step, text="<dbs><returncode>99</returncode><errmsg>bad</errmsg></dbs>")

    source = SimpleNamespace(name=f"kopis-list{next(_skip_seq)}", base_url=None,
                             cfg=lambda k, d=None: {"delay_ms": 0}.get(k, d))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            c = KopisCollector(source, client=client)
            try:
                if call:
                    return await call(c)
                return await c.fetch_list("20261101", "20261130", afterdate="20261124", shcate="CCCD")
            except Exception as exc:   # noqa: BLE001
                return exc

    return asyncio.run(run()), len(calls), sleeps


def test_list_400_then_success(monkeypatch):
    out, calls, sleeps = _list_run(monkeypatch, [400])
    assert not isinstance(out, Exception), out
    assert [r["mt20id"] for r in out] == ["PF1"]
    assert calls == 2 and sleeps == [2]


def test_list_400_twice_then_success_backoff(monkeypatch):
    out, calls, sleeps = _list_run(monkeypatch, [400, 400])
    assert not isinstance(out, Exception), out
    assert calls == 3 and sleeps == [2, 5]


def test_list_400_three_times_fails_without_key(monkeypatch):
    from src.collectors.base_api_collector import ApiError
    from src.services.collect_service import _error_type
    out, calls, sleeps = _list_run(monkeypatch, [400, 400, 400])
    assert isinstance(out, ApiError) and out.status == 400
    assert calls == 3 and sleeps == [2, 5]          # 마지막 시도 뒤엔 대기 없음
    assert "[params:" in str(out) and "stdate=20261101" in str(out)
    assert LIST_KEY not in str(out) and "service" not in str(out)
    assert _error_type(out) == "http_400"


@pytest.mark.parametrize("step", [503, "timeout"])
def test_list_5xx_or_timeout_not_multiplied(monkeypatch, step):
    from src.collectors.base_api_collector import ApiError
    out, calls, sleeps = _list_run(monkeypatch, [step] * 10)
    assert isinstance(out, ApiError)
    assert calls == 3 and sleeps == [2, 5]          # 3×3=9 회로 겹치지 않음


@pytest.mark.parametrize("status", [401, 403, 404])
def test_list_other_4xx_not_retried(monkeypatch, status):
    from src.collectors.base_api_collector import ApiError
    out, calls, sleeps = _list_run(monkeypatch, [status] * 3)
    assert isinstance(out, ApiError) and out.status == status
    assert calls == 1 and sleeps == []


def test_list_retry_stops_at_wait_budget(monkeypatch):
    from src.collectors.api import kopis
    from src.collectors.base_api_collector import ApiError
    monkeypatch.setattr(kopis, "LIST_MAX_TOTAL_WAIT", 3)   # 2 는 되고 2+5=7 > 3 → 두 번째 대기 없이 실패
    out, calls, sleeps = _list_run(monkeypatch, [400, 400, 400])
    assert isinstance(out, ApiError) and out.status == 400
    assert calls == 2 and sleeps == [2]


def test_detail_400_retried_twice(monkeypatch):
    # (c) 변경: 상세 400 도 재시도 (총 3회, 2s→5s)
    from src.collectors.base_api_collector import ApiError
    out, calls, sleeps = _list_run(monkeypatch, [400, 400, 400], call=lambda c: c.fetch_detail("PF1"))
    assert isinstance(out, ApiError) and out.status == 400
    assert calls == 3 and sleeps == [2, 5]


def test_list_retry_log_has_no_key(monkeypatch, caplog):
    caplog.set_level("WARNING")
    _list_run(monkeypatch, [400, 400, 400])
    assert "attempt 1/3 failed, retry in 2s" in caplog.text
    assert "attempt 2/3 failed, retry in 5s" in caplog.text
    assert LIST_KEY not in caplog.text and "service=" not in caplog.text


def test_collect_chunk_failure_is_all_or_nothing(monkeypatch):
    """두 번째 31일 구간이 3회 모두 400 → collect() 예외, 상세 호출 0회 (앞 구간 결과도 돌려주지 않음)."""
    from src.collectors.base_api_collector import ApiError
    monkeypatch.setattr(settings, "KOPIS_API_KEY", SecretStr(LIST_KEY))
    monkeypatch.setattr(settings, "HTTP_MAX_RETRIES", 3)

    async def _no_sleep(_):
        return None
    monkeypatch.setattr(base_api_collector, "_sleep", _no_sleep)
    stdates: list[str] = []
    detail_calls: list[str] = []

    def handler(req):
        if req.url.path.endswith("/pblprfr"):
            sd = req.url.params["stdate"]
            if sd not in stdates:
                stdates.append(sd)
            if stdates.index(sd) == 1:
                return httpx.Response(400)
            return httpx.Response(200, text=_list_xml([f"PF{sd}"]))
        detail_calls.append(req.url.path)
        return httpx.Response(200, text=_detail_xml("PFX"))

    source = SimpleNamespace(name=f"kopis-chunk{next(_skip_seq)}", base_url=None,
                             cfg=lambda k, d=None: {"delay_ms": 0}.get(k, d))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            c = KopisCollector(source, client=client)
            try:
                return await c.collect(None, {"afterdate": "20261101"})
            except Exception as exc:   # noqa: BLE001
                return exc

    out = asyncio.run(run())
    assert isinstance(out, ApiError) and out.status == 400
    assert len(stdates) == 2 and detail_calls == []


# =====================================================================
# ② 진행중·진행예정만 (기준일 2026-12-02 고정) — 실패 케이스 먼저
# =====================================================================
from datetime import date  # noqa: E402

TODAY = date(2026, 12, 2)


@pytest.mark.parametrize("end, state, expected", [
    ("2026.12.01", "공연완료", "ended"),        # 어제 종료
    ("2026.12.01", "공연중", "ended"),          # 어제 종료 (상태가 틀려도 종료일 우선)
    ("2026.12.02", "공연중", "keep"),           # 오늘 종료 → 포함
    ("2026.12.03", "공연예정", "keep"),         # 내일 시작·종료
    ("2027.03.31", "공연중", "keep"),           # 진행중 장기공연
    (None, "공연예정", "keep_unknown"),         # 종료일 없음 → 수집
    ("", "", "keep_unknown"),
    ("2026-12-05", "공연예정", "keep_unknown"), # 형식 이상 → 수집
    ("미정", None, "keep_unknown"),
    (None, "공연완료", "ended"),                # 종료일 없음 + 공연완료 → 상태 보조로 제외
    ("2026.12.10", "공연완료", "keep"),         # 종료일 ≥ 오늘 + 공연완료 → 종료일 우선(경고)
])
def test_classify_period(end, state, expected):
    from src.collectors.api.kopis import classify_period
    item = {"mt20id": "PF1", "end_date": end, "performance_status": state}
    assert classify_period(item, TODAY) == expected


def test_conflicting_state_logs_warning(caplog):
    from src.collectors.api.kopis import classify_period
    caplog.set_level("WARNING")
    classify_period({"mt20id": "PF9", "end_date": "2026.12.10", "performance_status": "공연완료"}, TODAY)
    assert "PF9" in caplog.text and "종료일 따름" in caplog.text


def _dated_list_xml(rows):
    def db(r):
        end = f"<prfpdto>{r['end']}</prfpdto>" if r.get("end") is not None else ""
        state = f"<prfstate>{r['state']}</prfstate>" if r.get("state") else ""
        return f"<db><mt20id>{r['id']}</mt20id><prfnm>t{r['id']}</prfnm>{end}{state}</db>"
    return "<dbs>" + "".join(db(r) for r in rows) + "</dbs>"


def _collect_dated(monkeypatch, rows, *, as_of=TODAY, params=None, detail_status=None):
    """목록 = rows (첫 구간 요청에만 응답, 나머지 구간은 빈 목록) → (collector, 결과, 상세 호출 id, 목록 요청 stdate 들)."""
    monkeypatch.setattr(settings, "KOPIS_API_KEY", SecretStr(SKIP_KEY))
    monkeypatch.setattr(settings, "HTTP_MAX_RETRIES", 3)

    async def _no_sleep(_):
        return None
    monkeypatch.setattr(base_api_collector, "_sleep", _no_sleep)
    stdates, detail_calls, list_queries = [], [], []

    def handler(req):
        if req.url.path.endswith("/pblprfr"):
            sd = req.url.params["stdate"]
            stdates.append((sd, req.url.params["eddate"]))
            list_queries.append(dict(req.url.params))
            return httpx.Response(200, text=_dated_list_xml(rows) if len(stdates) == 1 else "<dbs></dbs>")
        mt20id = req.url.path.rsplit("/", 1)[-1]
        detail_calls.append(mt20id)
        status = detail_status(mt20id, detail_calls.count(mt20id)) if detail_status else None
        return httpx.Response(status) if status else httpx.Response(200, text=_detail_xml(mt20id))

    source = SimpleNamespace(name=f"kopis-dated{next(_skip_seq)}", base_url=None,
                             cfg=lambda k, d=None: {"delay_ms": 0}.get(k, d))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            c = KopisCollector(source, client=client)
            c.as_of = as_of
            c.list_queries = list_queries   # 목록 요청 쿼리 (afterdate 전송 여부 검증용)
            try:
                return c, await c.collect(None, {"afterdate": "20261101", **(params or {})})
            except Exception as exc:   # noqa: BLE001
                return c, exc

    c, out = asyncio.run(run())
    return c, out, detail_calls, stdates


DATED_ROWS = [
    {"id": "YESTERDAY", "end": "2026.12.01", "state": "공연완료"},
    {"id": "TODAYEND", "end": "2026.12.02", "state": "공연중"},
    {"id": "TOMORROW", "end": "2026.12.03", "state": "공연예정"},
    {"id": "LONGRUN", "end": "2027.03.31", "state": "공연중"},
    {"id": "NOEND", "end": None, "state": "공연예정"},
    {"id": "BADEND", "end": "2026-12-05", "state": "공연예정"},
    {"id": "DONENOEND", "end": None, "state": "공연완료"},
]


def test_ended_performances_get_no_detail_call(monkeypatch):
    c, out, calls, _ = _collect_dated(monkeypatch, DATED_ROWS)
    assert not isinstance(out, Exception), out
    assert set(calls) == {"TODAYEND", "TOMORROW", "LONGRUN", "NOEND", "BADEND"}
    assert "YESTERDAY" not in calls and "DONENOEND" not in calls
    assert c.period_stats == {"listed": 7, "ended": 2, "unknown": 2, "detail": 5}


def test_as_of_changes_result(monkeypatch):
    _, _, calls, _ = _collect_dated(monkeypatch, DATED_ROWS, as_of=date(2026, 12, 3))
    assert "TODAYEND" not in calls and "TOMORROW" in calls          # 기준일 하루 뒤 → 어제 종료가 됨


def test_filter_log_line(monkeypatch, caplog):
    caplog.set_level("INFO")
    _collect_dated(monkeypatch, DATED_ROWS)
    assert "목록 7건 → 종료 제외 2, 종료일 불명 2, 상세 5" in caplog.text


def test_skip_ratio_denominator_is_after_filter(monkeypatch):
    # 상세 대상 5건 중 3건 4xx → 과반(소량 규칙) → 실패. 목록 7건 기준이면 3/7 로 통과했을 것
    from src.collectors.api import kopis
    bad = {"TODAYEND", "TOMORROW", "LONGRUN"}
    _, out, _, _ = _collect_dated(monkeypatch, DATED_ROWS, detail_status=lambda m, n: 404 if m in bad else None)
    assert isinstance(out, kopis.TooManySkipped), out
    assert "3/5" in str(out)


def test_get_search_periods_uses_injected_today():
    from src.collectors.api.kopis import get_search_periods
    periods = get_search_periods(TODAY)
    assert len(periods) == 13
    assert periods[0]["stdate"] == "20261102" and periods[-1]["eddate"] == "20271202"


def test_period_window_option(monkeypatch):
    _, out, _, stdates = _collect_dated(monkeypatch, DATED_ROWS,
                                        params={"period_from": "20261201", "period_to": "20270215"})
    assert not isinstance(out, Exception), out
    assert stdates == [("20261201", "20261231"), ("20270101", "20270131"), ("20270201", "20270215")]


@pytest.mark.parametrize("kw", [{"period_from": "20270301", "period_to": "20270201"},
                                {"period_from": "2027-03-01"}])
def test_period_window_invalid_fails_before_requests(kw):
    from src.collectors.api.kopis import get_search_periods
    with pytest.raises(ValueError):
        get_search_periods(TODAY, **kw)


@pytest.mark.parametrize("body", [{"period_from": "20270301", "period_to": "20270201"},
                                  {"period_from": "20271340"}, {"period_to": "2027-02-01"}])
def test_sync_schema_rejects_bad_period(body):
    from pydantic import ValidationError
    from src.schemas.sync import KopisSyncRequest
    with pytest.raises(ValidationError):
        KopisSyncRequest(**body)


def test_sync_schema_accepts_period():
    from src.schemas.sync import KopisSyncRequest
    b = KopisSyncRequest(afterdate="20200101", period_from="20261201", period_to="20270131")
    assert b.period_from == "20261201"


# ---------- afterdate 의미 · full(구간별 1회 백필) ----------
def test_full_sends_no_afterdate(monkeypatch):
    c, out, _, stdates = _collect_dated(monkeypatch, DATED_ROWS, params={
        "full": True, "afterdate": None, "period_from": "20261201", "period_to": "20270131"})
    assert not isinstance(out, Exception), out
    assert len(stdates) == 2 and all("afterdate" not in q for q in c.list_queries)


def test_default_keeps_seven_day_afterdate(monkeypatch):
    c, out, _, _ = _collect_dated(monkeypatch, DATED_ROWS, params={"afterdate": None})   # as_of = 2026-12-02
    assert not isinstance(out, Exception), out
    assert c.list_queries and all(q["afterdate"] == "20261125" for q in c.list_queries)


def test_explicit_afterdate_passes_through_when_not_full(monkeypatch):
    c, out, _, _ = _collect_dated(monkeypatch, DATED_ROWS, params={"full": False})   # 기본 헬퍼 afterdate=20261101
    assert not isinstance(out, Exception), out
    assert all(q["afterdate"] == "20261101" for q in c.list_queries)


def test_full_with_afterdate_rejected_by_collector_before_requests(monkeypatch):
    c, out, _, stdates = _collect_dated(monkeypatch, DATED_ROWS, params={"full": True})   # 헬퍼 기본 afterdate 가 같이 감
    assert isinstance(out, ValueError) and stdates == []


def test_sync_schema_full_default_false_and_combos():
    from pydantic import ValidationError
    from src.schemas.sync import KopisSyncRequest
    assert KopisSyncRequest().full is False and KopisSyncRequest().model_dump()["full"] is False
    assert KopisSyncRequest(full=True, period_from="20261201", period_to="20261231").full is True
    assert KopisSyncRequest(afterdate="20261101").full is False
    with pytest.raises(ValidationError):
        KopisSyncRequest(full=True, afterdate="20261101")


def test_detail_retry_log_has_no_key(monkeypatch, caplog):
    caplog.set_level("WARNING")
    c, out, calls, _ = _collect_dated(
        monkeypatch, [{"id": "PFA", "end": "2027.01.01"}, {"id": "PFB", "end": "2027.01.01"}],
        detail_status=lambda m, n: 400 if (m == "PFA" and n <= 2) else None)
    assert not isinstance(out, Exception), out
    assert calls.count("PFA") == 3
    assert "attempt 1/3 failed, retry in 2s" in caplog.text and "attempt 2/3 failed, retry in 5s" in caplog.text
    assert SKIP_KEY not in caplog.text and "service=" not in caplog.text


# ---------- (c) 상세 400 재시도 · 잡 예산 ----------
def test_detail_400_then_success_is_not_skipped(monkeypatch):
    c, out, calls, _ = _collect_dated(
        monkeypatch, [{"id": "PFA", "end": "2027.01.01"}, {"id": "PFB", "end": "2027.01.01"}],
        detail_status=lambda m, n: 400 if (m == "PFA" and n == 1) else None)
    assert not isinstance(out, Exception), out
    assert c.skipped == [] and calls.count("PFA") == 2
    assert {i.external_id for i in out.items} == {"PFA", "PFB"}


def test_detail_retry_budget_then_no_more_waits(monkeypatch):
    from src.collectors.api import kopis
    monkeypatch.setattr(kopis, "DETAIL_RETRY_BUDGET_SEC", 7)          # 한 건(2+5)만 재시도할 예산
    rows = [{"id": f"PF{i}", "end": "2027.01.01"} for i in range(12)]
    bad = {"PF0", "PF1"}
    c, out, calls, _ = _collect_dated(monkeypatch, rows, detail_status=lambda m, n: 400 if m in bad else None)
    assert not isinstance(out, Exception), out
    assert calls.count("PF0") == 3 and calls.count("PF1") == 1         # 예산 소진 뒤엔 재시도 없이 바로 건너뜀
    assert c.detail_retry_waited == 7 and len(c.skipped) == 2


def test_detail_404_still_not_retried(monkeypatch):
    c, out, calls, _ = _collect_dated(
        monkeypatch, [{"id": f"PF{i}", "end": "2027.01.01"} for i in range(12)],
        detail_status=lambda m, n: 404 if m == "PF0" else None)
    assert calls.count("PF0") == 1 and len(c.skipped) == 1


# ---------- (b) 절대 상한은 상세 건수에 비례 ----------
@pytest.mark.parametrize("total, limit", [(0, 20), (100, 20), (1000, 20), (1001, 21), (2000, 40)])
def test_skip_limit_scales(total, limit):
    from src.collectors.api.kopis import skip_limit
    assert skip_limit(total) == limit


# ---------- 저장 직전 명단 대조: 타겟 57명 이름 정확 일치하는 내한 공연만 ----------
_MIXED = {
    "PFA": ("요네즈 켄시 내한공연", "", "Y"),             # 타겟 → 저장
    "PFB": ("쏜애플 콘서트", "윤성현, 홍동균", "Y"),        # 명단 밖 → 저장 안 함
    "PFC": ("LIVE 2027", "YOASOBI", "N"),               # 타겟이지만 visit=N → 저장 안 함
    "PFD": ("요네즈 켄시 트리뷰트 콘서트", "", "Y"),         # 트리뷰트도 저장 (검수 사유는 가공 단계)
}


def _collect_mixed(monkeypatch, rules=None):
    monkeypatch.setattr(settings, "KOPIS_API_KEY", SecretStr("k"))

    async def _no_sleep(_):
        return None
    monkeypatch.setattr(base_api_collector, "_sleep", _no_sleep)
    calls: list[str] = []

    def handler(req):
        calls.append(req.url.path)
        if req.url.path.endswith("/pblprfr"):
            return httpx.Response(200, text=_list_xml(list(_MIXED)) if req.url.params["cpage"] == "1" else "<dbs></dbs>")
        mt20id = req.url.path.rsplit("/", 1)[-1]
        title, cast, visit = _MIXED[mt20id]
        return httpx.Response(200, text=f"<dbs><db><mt20id>{mt20id}</mt20id><prfnm>{title}</prfnm>"
                                        f"<prfcast>{cast}</prfcast><visit>{visit}</visit></db></dbs>")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            c = KopisCollector(_source(), client=client)
            c.rules = rules
            c.as_of = date(2026, 12, 1)
            try:
                return c, await c.collect(None, {"afterdate": "20261101", "period_from": "20261201",
                                                 "period_to": "20261231"}), calls
            except Exception as exc:  # noqa: BLE001
                return c, exc, calls
    return asyncio.run(run())


def test_collect_saves_only_target_name_matches(monkeypatch):
    c, result, calls = _collect_mixed(monkeypatch)
    assert sorted(i.external_id for i in result.items) == ["PFA", "PFD"]
    assert c.match_stats == {"visit_y": 3, "target": 2, "not_target": 1}
    # 목록·상세 조회는 그대로 (명단 밖 PFB 도 상세는 부름 — 대조는 저장 직전)
    assert sum(p.endswith("/PFB") for p in calls) == 1


def test_collect_broken_rules_fails_before_any_request(monkeypatch):
    from src.services import kopis_rules

    def broken():
        raise kopis_rules.RulesError("정규화 키 충돌")
    monkeypatch.setattr(kopis_rules, "load_rules", broken)
    _, result, calls = _collect_mixed(monkeypatch)
    assert isinstance(result, kopis_rules.RulesError) and calls == []


def test_collect_uses_injected_rules(monkeypatch):
    from src.services.kopis_rules import build_rules
    only_yoasobi = build_rules({"kopis_targets": [
        {"ja": "YOASOBI", "romaji": "YOASOBI", "ko": "요아소비", "auto_publish": True, "memo": ""}]})
    _, result, _ = _collect_mixed(monkeypatch, rules=only_yoasobi)
    assert result.items == []          # PFC(YOASOBI)는 visit=N, 나머지는 이 명단 밖
