import asyncio
import itertools
from types import SimpleNamespace

import httpx
import pytest

from src.collectors.base_api_collector import TooManySkipped
from src.collectors.scraping import base_scraper, laftel
from src.collectors.scraping.base_scraper import LayoutChanged
from src.collectors.scraping.laftel import (
    LaftelSitemapCollector, max_skip, parse_item_page, parse_items_sitemap, split_version,
)


def test_items_sitemap(fixture_bytes):
    assert parse_items_sitemap(fixture_bytes("laftel_items_sitemap.xml")) == [48046, 48045, 11876, 164]


def test_items_sitemap_layout_changed():
    with pytest.raises(LayoutChanged):
        parse_items_sitemap(b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"></urlset>')


def test_item_page(fixture_text):
    item = parse_item_page(fixture_text("laftel_item_48046.html"), laftel_id=48046,
                           url="https://laftel.net/item/48046")
    assert item.title == "(더빙) 슈가슈가룬"
    assert item.external_id == "item:48046"
    assert item.url == "https://laftel.net/item/48046"
    assert item.raw_data == {"laftel_id": "48046", "base_title": "슈가슈가룬", "version": "dub",
                             "platform": "laftel"}


def test_item_page_missing():
    assert parse_item_page("<html><head></head></html>", laftel_id=1, url="u") is None


def test_split_version_suffix():
    assert split_version("슈가슈가룬 (자막)") == ("슈가슈가룬", "sub")


# =====================================================================
# 작품 1건 404/410(/404 리다이렉트 포함)은 그 작품만 건너뜀 / 401·403·429 는 잡 실패 / 상한 초과 시 실패
# =====================================================================
_seq = itertools.count()


def _run(fixture_text, ids, behave, *, cursor=None, batch_size=None):
    """ids = 사이트맵 id 목록, behave(id) → None(정상) | 상태코드 | 'redirect'(→ /404) | 'soft'(200 으로 /404).
    → (result 또는 예외, collector, item 요청 id 목록)"""
    sitemap = ("<urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\">"
               + "".join(f"<url><loc>https://laftel.net/item/{i}</loc></url>" for i in ids) + "</urlset>")
    calls: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/robots.txt":
            return httpx.Response(404)
        if path == "/sitemaps/items.xml":
            return httpx.Response(200, content=sitemap.encode())
        if path == "/404":
            return httpx.Response(404 if "soft" not in req.url.query.decode() else 200, text="not found")
        item_id = int(path.rsplit("/", 1)[-1])
        calls.append(item_id)
        how = behave(item_id)
        if how is None:
            return httpx.Response(200, text=fixture_text("laftel_item_48046.html"))
        if how == "redirect":
            return httpx.Response(302, headers={"Location": "/404"})
        if how == "soft":
            return httpx.Response(302, headers={"Location": "/404?soft=1"})
        return httpx.Response(how)

    source = SimpleNamespace(name=f"laftel-t{next(_seq)}", base_url="https://laftel.net",
                             cfg=lambda k, d=None: {"delay_ms": 0}.get(k, d))
    target = SimpleNamespace(value="https://laftel.net/sitemaps/items.xml", last_seen_external_id=cursor)
    params = {"batch_size": batch_size} if batch_size else None

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
            c = LaftelSitemapCollector(source, client=client)
            try:
                return await c.collect(target, params=params), c
            except Exception as exc:  # noqa: BLE001
                return exc, c
    out, collector = asyncio.run(go())
    return out, collector, calls


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def _no_sleep(_):
        return None
    monkeypatch.setattr(base_scraper.asyncio, "sleep", _no_sleep)


def test_max_skip_formula():
    assert [max_skip(t) for t in (0, 1, 100, 200, 201, 210, 211, 500, 1000)] == [20, 20, 20, 20, 21, 21, 22, 50, 100]
    assert max_skip(300) == 30      # 300*0.1 = 30.000000000000004 → ceil 로 31 이 되면 안 됨


def test_404_skips_only_that_item(fixture_text):
    out, c, calls = _run(fixture_text, [1, 2, 3, 4], lambda i: 404 if i == 2 else None)
    assert [i.external_id for i in out.items] == ["item:1", "item:3", "item:4"]
    assert calls == [1, 2, 3, 4]
    [skip] = c.skipped
    assert skip == {"id": 2, "status": 404, "message": "/item/2 → 최종 경로 /item/2"}
    assert out.last_seen_external_id == "4"


def test_410_is_skipped_too(fixture_text):
    out, c, _ = _run(fixture_text, [1, 2], lambda i: 410 if i == 1 else None)
    assert [i.external_id for i in out.items] == ["item:2"] and c.skipped[0]["status"] == 410


def test_redirect_to_404_is_skipped_with_original_id_and_final_path(fixture_text):
    out, c, _ = _run(fixture_text, [10, 11, 12], lambda i: "redirect" if i == 11 else None)
    assert [i.external_id for i in out.items] == ["item:10", "item:12"]
    [skip] = c.skipped
    assert skip["id"] == 11 and skip["status"] == 404
    assert skip["message"] == "/item/11 → 최종 경로 /404"          # 원래 item id + 최종 경로만 (쿠키·헤더·키 X)


def test_soft_redirect_200_to_404_page_is_skipped(fixture_text):
    out, c, _ = _run(fixture_text, [10, 11], lambda i: "soft" if i == 11 else None)
    assert [i.external_id for i in out.items] == ["item:10"]
    assert c.skipped[0]["id"] == 11 and "응답 200" in c.skipped[0]["message"]


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_auth_ratelimit_server_errors_still_fail_job(fixture_text, status):
    out, c, calls = _run(fixture_text, [1, 2, 3], lambda i: status if i == 2 else None)
    assert isinstance(out, httpx.HTTPStatusError) and out.response.status_code == status
    assert c.skipped == [] and 3 not in calls                      # 건너뛰지 않고 즉시 중단


def test_cursor_moves_past_skipped_last_item(fixture_text):
    out, c, _ = _run(fixture_text, [5, 6, 7], lambda i: 404 if i == 7 else None, cursor="4")
    assert out.last_seen_external_id == "7"                         # 건너뛴 작품(마지막)도 지나감
    assert [i.external_id for i in out.items] == ["item:5", "item:6"]


def test_cursor_skips_already_done_ids(fixture_text):
    out, _, calls = _run(fixture_text, [1, 2, 3, 4], lambda i: None, cursor="2")
    assert calls == [3, 4] and out.last_seen_external_id == "4"


def _ids(n):
    return list(range(1, n + 1))


def test_skip_at_limit_passes_min_20(fixture_text):
    out, c, _ = _run(fixture_text, _ids(100), lambda i: 404 if i <= 20 else None, batch_size=100)   # 상한 max(20, 10)
    assert len(c.skipped) == 20 and len(out.items) == 80 and out.last_seen_external_id == "100"


def test_skip_over_limit_fails_and_stops_early(fixture_text):
    out, c, calls = _run(fixture_text, _ids(100), lambda i: 404 if i <= 21 else None, batch_size=100)
    assert isinstance(out, TooManySkipped) and "21/100" in str(out)
    assert calls == _ids(21)                                        # 21번째에서 중단 — 이후 요청 없음


def test_skip_500_batch_limit_is_50(fixture_text):
    out, c, _ = _run(fixture_text, _ids(500), lambda i: 404 if i <= 50 else None, batch_size=500)   # ceil(50)=50
    assert len(c.skipped) == 50 and len(out.items) == 450
    out, c, calls = _run(fixture_text, _ids(500), lambda i: 404 if i <= 51 else None, batch_size=500)
    assert isinstance(out, TooManySkipped) and "51/500" in str(out) and calls == _ids(51)


def test_skip_limit_scales_with_batch_over_min(fixture_text):
    out, c, _ = _run(fixture_text, _ids(210), lambda i: 404 if i <= 21 else None, batch_size=210)   # 상한 ceil(21)=21
    assert len(c.skipped) == 21 and len(out.items) == 189
    out, c, calls = _run(fixture_text, _ids(210), lambda i: 404 if i <= 22 else None, batch_size=210)
    assert isinstance(out, TooManySkipped) and len(calls) == 22


def test_limit_uses_batch_size_not_sitemap_size(fixture_text):
    # 사이트맵 500 이어도 이번 배치가 100 이면 상한은 max(20, 10) = 20
    out, c, _ = _run(fixture_text, _ids(500), lambda i: 404 if i <= 21 else None, batch_size=100)
    assert isinstance(out, TooManySkipped) and "21/100" in str(out)


def test_no_skip_status_constants():
    assert laftel.SKIP_STATUS == {404, 410}
