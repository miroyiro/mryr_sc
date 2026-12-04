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
    return (f"<dbs><db><mt20id>{mt20id}</mt20id><prfnm>t{mt20id}</prfnm><visit>Y</visit>"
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


def test_all_but_one_skipped_small_batch_passes(monkeypatch):
    c, out, _ = _threshold(monkeypatch, 9, 8)                              # 9건 중 8건 — 1건은 받았으니 통과
    assert not isinstance(out, Exception), out
    assert len(c.skipped) == 8 and len(out.items) == 1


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


def test_detail_400_not_retried(monkeypatch):
    from src.collectors.base_api_collector import ApiError
    out, calls, sleeps = _list_run(monkeypatch, [400, 400, 400], call=lambda c: c.fetch_detail("PF1"))
    assert isinstance(out, ApiError) and out.status == 400
    assert calls == 1 and sleeps == []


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
