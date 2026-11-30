"""API 컬렉터 규약 (kopis·anissia). 네트워크 없음: httpx.MockTransport 로 응답을 흉내낸다."""
import asyncio
import traceback
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from src.collectors import base_api_collector
from src.collectors.api.anissia import AnissiaCollector
from src.collectors.api.kopis import KopisCollector
from src.collectors.base_api_collector import ApiError
from src.collectors.registry import build_collector
from src.config.settings import settings

SECRET = "TEST-KOPIS-KEY-123"


def _source(name: str):
    # 게이트가 소스 이름별로 공유되므로 테스트마다 다른 이름 + 간격 0
    return SimpleNamespace(name=name, base_url=None, cfg=lambda k, d=None: {"delay_ms": 0}.get(k, d))


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def _no_sleep(_):
        return None
    monkeypatch.setattr(base_api_collector, "_sleep", _no_sleep)


@pytest.fixture
def kopis_key(monkeypatch):
    monkeypatch.setattr(settings, "KOPIS_API_KEY", SecretStr(SECRET))


def _run(collector_cls, name, handler, call):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await call(collector_cls(_source(name), client=client))
    return asyncio.run(run())


@pytest.mark.parametrize("name, cls", [("kopis", KopisCollector), ("anissia", AnissiaCollector)])
def test_registry_contract(name, cls):
    """registry 가 cls(source) 로 만들 수 있고, aclose 가 있다."""
    collector = build_collector(_source(name), None)
    assert isinstance(collector, cls)
    asyncio.run(collector.aclose())


def test_retry_5xx_then_ok():
    calls = []

    def handler(req):
        calls.append(req.url.path)
        return httpx.Response(503) if len(calls) == 1 else httpx.Response(200, json={"code": "ok", "data": []})

    items = _run(AnissiaCollector, "anissia-t1", handler, lambda c: c.fetch_week(1))
    assert items == []
    assert len(calls) == 2


def test_4xx_no_retry():
    calls = []

    def handler(req):
        calls.append(req.url.path)
        return httpx.Response(404)

    with pytest.raises(ApiError) as ei:
        _run(AnissiaCollector, "anissia-t2", handler, lambda c: c.fetch_week(1))
    assert ei.value.status == 404
    assert len(calls) == 1


@pytest.mark.parametrize("status", [404, 500])
def test_kopis_key_not_in_error(kopis_key, status):
    """scrape_error 에는 repr(exc) + traceback 이 저장됨 → 둘 다에 키가 없어야 함."""
    seen = []

    def handler(req):
        seen.append(str(req.url))
        return httpx.Response(status)

    with pytest.raises(ApiError) as ei:
        _run(KopisCollector, f"kopis-t{status}", handler, lambda c: c.fetch_detail("PF000001"))
    assert SECRET in seen[0]                       # 실제 요청에는 키가 들어감
    stored = repr(ei.value) + "".join(traceback.format_exception(ei.value))
    assert SECRET not in stored
    assert "/pblprfr/PF000001" in str(ei.value)    # 어디서 실패했는지는 남김


def test_kopis_missing_key(monkeypatch):
    monkeypatch.setattr(settings, "KOPIS_API_KEY", None)
    with pytest.raises(ApiError, match="KOPIS_API_KEY not set"):
        _run(KopisCollector, "kopis-t-nokey", lambda req: httpx.Response(200), lambda c: c.fetch_detail("PF1"))


# ---------- 실패 메시지에 KOPIS returncode·errmsg / 목록 요청 파라미터 (키는 절대 X) ----------
def _err_xml(code, msg):
    return f"<dbs><db><returncode>{code}</returncode><errmsg>{msg}</errmsg></db></dbs>"


def _stored(exc):
    """scrape_error 에 저장되는 것 = repr(exc) + traceback (연결된 원래 예외 포함)."""
    return repr(exc) + "".join(traceback.format_exception(exc))


def test_kopis_400_message_has_returncode_errmsg(kopis_key):
    with pytest.raises(ApiError) as ei:
        _run(KopisCollector, "kopis-rc1", lambda req: httpx.Response(400, text=_err_xml("02", "INVALID PARAM")),
             lambda c: c.fetch_detail("PF000001"))
    msg = str(ei.value)
    assert "→ 400" in msg and "returncode=02" in msg and "errmsg=INVALID PARAM" in msg
    assert ei.value.status == 400


def test_kopis_error_detail_never_contains_key(kopis_key):
    body = _err_xml("99", f"SERVICE KEY {SECRET} IS NOT REGISTERED" + "x" * 500)   # 응답에 키가 섞여 와도
    with pytest.raises(ApiError) as ei:
        _run(KopisCollector, "kopis-rc2", lambda req: httpx.Response(400, text=body),
             lambda c: c.fetch_detail("PF000001"))
    assert SECRET not in _stored(ei.value)
    assert "returncode=99" in str(ei.value) and "***" in str(ei.value)
    assert len(ei.value.detail) <= 200


@pytest.mark.parametrize("body", ["<html><body>Bad Request</body></html>", "", "not xml at all"])
def test_kopis_400_non_xml_body(kopis_key, body):
    with pytest.raises(ApiError) as ei:
        _run(KopisCollector, f"kopis-rc3-{len(body)}", lambda req: httpx.Response(400, text=body),
             lambda c: c.fetch_detail("PF000001"))
    assert str(ei.value) == "kopis-rc3-%d GET /openApi/restful/pblprfr/PF000001 → 400" % len(body)


def test_kopis_list_4xx_message_has_request_params_without_key(kopis_key):
    seen = []

    def handler(req):
        seen.append(str(req.url))
        return httpx.Response(400, text=_err_xml("02", "BAD"))

    with pytest.raises(ApiError) as ei:
        _run(KopisCollector, "kopis-rc4", handler,
             lambda c: c.fetch_list(stdate="20261031", eddate="20261130", afterdate="20261123", shcate="CCCD"))
    assert SECRET in seen[0]                                   # 실제 요청엔 키가 들어감
    msg = str(ei.value)
    for part in ("stdate=20261031", "eddate=20261130", "afterdate=20261123", "shcate=CCCD", "cpage=1", "rows=100"):
        assert part in msg, msg
    assert "returncode=02" in msg and ei.value.status == 400
    stored = _stored(ei.value)
    assert SECRET not in stored and "service" not in stored
