"""UMJ(Universal Music Japan) RSS 컬렉터. 네트워크 없음 — 합성 XML + httpx.MockTransport.

robots.txt 캐시·요청 간격 게이트가 클래스 단위(호스트·소스 이름별)라 테스트마다 다른 호스트·소스 이름을 쓴다.
아래쪽 실응답 테스트는 tests/fixtures/umj_*.xml 이 있을 때만 돈다 (사용자가 나중에 넣음).
"""
import asyncio
import importlib.util
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from src.collectors.feed.umj_rss import UmjRssCollector
from src.collectors.scraping.base_scraper import FeedGone, LayoutChanged, RobotsDisallowed
from src.repositories import (
    error_repository, job_repository, raw_item_repository, source_repository, target_repository,
)
from src.repositories.raw_item_repository import UpsertResult
from src.services import collect_service, process_service
from tests.conftest import FIXTURES

_seq = iter(range(10**6))


# ---------------------------------------------------------------- 합성 피드
def rss(*items: str) -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/"><channel><title>UMJ</title>'
            + "".join(items) + "</channel></rss>")


def rss_item(n, *, title="NEWS {n}", link="https://www.example-umj.test/artist/news/{n}/",
             guid="https://www.example-umj.test/?p={n}", date="Mon, 30 Nov 2026 12:00:00 +0900", extra=""):
    parts = []
    if title is not None:
        parts.append(f"<title><![CDATA[{title.format(n=n)}]]></title>")
    if link is not None:
        parts.append(f"<link>{link.format(n=n)}</link>")
    if guid is not None:
        parts.append(f'<guid isPermaLink="false">{guid.format(n=n)}</guid>')
    if date is not None:
        parts.append(f"<pubDate>{date}</pubDate>")
    return "<item>" + "".join(parts) + extra + "</item>"


def atom(*entries: str) -> str:
    return ('<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom">'
            "<title>UMJ</title>" + "".join(entries) + "</feed>")


def atom_entry(n, *, published="2026-11-30T12:00:00+09:00", updated=None):
    out = (f"<entry><title>ATOM {n}</title>"
           f'<link rel="self" href="https://www.example-umj.test/feed/entry/{n}"/>'
           f'<link rel="alternate" type="text/html" href="https://www.example-umj.test/artist/news/{n}/"/>'
           f"<id>tag:example-umj.test,2026:{n}</id>")
    if published:
        out += f"<published>{published}</published>"
    if updated:
        out += f"<updated>{updated}</updated>"
    return out + "<summary>본문 요약</summary><content type=\"html\">&lt;p&gt;본문&lt;/p&gt;</content></entry>"


# ---------------------------------------------------------------- 실행 도우미
def _source(name=None, delay_ms=0):
    cfg = {"delay_ms": delay_ms}
    return SimpleNamespace(id=1, name=name or f"umj-t{next(_seq)}", base_url=None, auto_publish=False,
                           config=cfg, cfg=lambda k, d=None: cfg.get(k, d))


def _target(host, **kw):
    base = dict(id=7, target_type="rss_feed", value=f"https://{host}/artist/feed/", is_verified=True,
                last_seen_external_id=None, artist_id=None, anime_id=None, status="active")
    return SimpleNamespace(**{**base, **kw})


def _host():
    return f"h{next(_seq)}.example-umj.test"


def _handler(feed_body=None, *, feed_status=200, robots="User-agent: *\nAllow: /\n", log=None):
    def handler(req):
        if log is not None:
            log.append((time.monotonic(), req.url.path))
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text=robots) if robots is not None else httpx.Response(404)
        return httpx.Response(feed_status, text=feed_body or "")
    return handler


def collect(handler, target, source=None):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            c = UmjRssCollector(source or _source(), client=client)
            return await c.collect(target)
    return asyncio.run(run())


def collect_body(body, **kw):
    return collect(_handler(body, **kw), _target(_host()))


# ================================================================ 1) RSS 2.0
def test_rss2_items_title_url_date_only():
    out = collect_body(rss(rss_item(1), rss_item(2), rss_item(3)))
    assert [i.title for i in out.items] == ["NEWS 1", "NEWS 2", "NEWS 3"]
    first = out.items[0]
    assert first.url == "https://www.example-umj.test/artist/news/1/"
    assert first.external_id == "https://www.example-umj.test/?p=1"           # guid 우선
    assert first.published_at.isoformat() == "2026-11-30T12:00:00+09:00"
    assert first.published_at.utcoffset().total_seconds() == 9 * 3600
    assert all(i.content is None and i.images is None and i.author is None for i in out.items)
    assert out.last_seen_external_id is None


# ================================================================ 2) Atom
def test_atom_entries_alternate_link_and_dates():
    out = collect_body(atom(atom_entry(1), atom_entry(2, published=None, updated="2026-11-29T03:00:00Z")))
    assert [i.title for i in out.items] == ["ATOM 1", "ATOM 2"]
    assert out.items[0].url == "https://www.example-umj.test/artist/news/1/"   # rel=self 가 아니라 alternate
    assert out.items[0].external_id == "tag:example-umj.test,2026:1"
    assert out.items[1].published_at.isoformat() == "2026-11-29T12:00:00+09:00"  # published 없으면 updated
    assert all(i.content is None for i in out.items)


def test_rss1_rdf_with_dc_date():
    body = ('<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/"><channel><title>UMJ</title></channel>'
            '<item rdf:about="https://www.example-umj.test/a/1"><title>RDF 1</title>'
            "<link>https://www.example-umj.test/a/1</link><dc:date>2026-11-30T12:00:00+09:00</dc:date></item>"
            "</rdf:RDF>")
    [item] = collect_body(body).items
    assert item.title == "RDF 1" and item.url == "https://www.example-umj.test/a/1"


# ================================================================ 3) item 0개 = 정상 + 경고
def test_zero_items_is_ok_with_warning(caplog):
    caplog.set_level(logging.WARNING)
    out = collect_body(rss())
    assert out.items == []
    assert "0건" in caplog.text


# ================================================================ 4) 404 → FeedGone → 대상 broken
@pytest.mark.parametrize("status", [404, 410])
def test_feed_404_raises_feed_gone(status):
    with pytest.raises(FeedGone):
        collect_body("", feed_status=status)


def test_feed_403_is_not_feed_gone():
    with pytest.raises(httpx.HTTPStatusError) as ei:
        collect_body("", feed_status=403)
    assert not isinstance(ei.value, FeedGone)


# ================================================================ 5) 필수값 누락 항목만 건너뜀
@pytest.mark.parametrize("broken", [
    {"title": None}, {"title": "   "}, {"link": None}, {"date": None}, {"date": "어제 쯤"},
])
def test_missing_required_skips_only_that_item(broken, caplog):
    caplog.set_level(logging.WARNING)
    out = collect_body(rss(rss_item(1), rss_item(2, **broken), rss_item(3)))
    assert [i.title for i in out.items] == ["NEWS 1", "NEWS 3"]
    assert "건너뜀" in caplog.text


# ================================================================ 6) content 항상 NULL
def test_content_always_null_even_with_description():
    extra = ("<description>요약문</description><content:encoded><![CDATA[<p>본문</p>"
             '<img src="https://img.example-umj.test/a.jpg"/>]]></content:encoded>'
             '<enclosure url="https://img.example-umj.test/a.jpg" type="image/jpeg"/>')
    [item] = collect_body(rss(rss_item(1, extra=extra))).items
    assert item.content is None and item.images is None
    assert "요약문" not in json.dumps(item.raw_data, ensure_ascii=False)


# ================================================================ 7) 재수집 중복 없음
def test_recollect_same_ids_and_hash():
    body = rss(rss_item(1), rss_item(2))
    a, b = collect_body(body).items, collect_body(body).items
    assert [i.external_id for i in a] == [i.external_id for i in b]
    assert [collect_service.item_hash(i) for i in a] == [collect_service.item_hash(i) for i in b]


def test_title_edit_keeps_external_id():
    """제목만 고쳐져 다시 오면 같은 글 (external_id 같음 → upsert 가 changed 로 갱신, 새 행 X)."""
    a = collect_body(rss(rss_item(1, title="오타 {n}"))).items[0]
    b = collect_body(rss(rss_item(1, title="수정 {n}"))).items[0]
    assert a.external_id == b.external_id
    assert collect_service.item_hash(a) != collect_service.item_hash(b)


def test_same_title_different_guid_are_two_items():
    out = collect_body(rss(rss_item(1, title="같은 제목"), rss_item(2, title="같은 제목")))
    assert len({i.external_id for i in out.items}) == 2


# ================================================================ 8) external_id 대체·길이
def test_external_id_falls_back_to_normalized_link():
    [item] = collect_body(rss(rss_item(
        1, guid=None, link="https://www.example-umj.test/artist/news/{n}/?utm_source=rss&amp;x=1#top"))).items
    assert item.external_id == "https://www.example-umj.test/artist/news/1/?x=1"


def test_external_id_long_is_hashed_to_100():
    long_guid = "https://www.example-umj.test/" + "%E3%83%8B" * 40 + "/{n}"
    a = collect_body(rss(rss_item(1, guid=long_guid))).items[0]
    b = collect_body(rss(rss_item(1, guid=long_guid))).items[0]
    assert len(a.external_id) <= 100 and a.external_id.startswith("sha256:")
    assert a.external_id == b.external_id                    # 같은 입력 → 같은 값 (중복 방지 유지)


# ================================================================ 9) 요청 간격
def test_requests_respect_source_delay():
    log: list = []
    handler = _handler(rss(rss_item(1)), log=log)
    source = _source(delay_ms=300)
    host = _host()

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            c = UmjRssCollector(source, client=client)
            await c.collect(_target(host, value=f"https://{host}/a/feed/"))
            await c.collect(_target(host, value=f"https://{host}/b/feed/"))
    asyncio.run(run())
    feeds = [t for t, path in log if path.endswith("/feed/")]
    assert len(feeds) == 2
    assert feeds[1] - feeds[0] >= 0.29                       # 300ms (monotonic 오차 여유 10ms)


# ================================================================ 10) robots.txt
def test_robots_disallow_blocks_feed_request():
    log: list = []
    with pytest.raises(RobotsDisallowed):
        collect(_handler(rss(rss_item(1)), robots="User-agent: *\nDisallow: /artist/\n", log=log),
                _target(_host()))
    assert [p for _, p in log] == ["/robots.txt"]            # 피드는 요청 안 함


@pytest.mark.parametrize("status", [403, 500, 503])
def test_robots_403_or_5xx_blocks_without_feed_request(status):
    """UMJ 는 Incapsula 봇 차단으로 robots.txt 가 403 (우리 UA) → '허용'으로 해석하지 않고 수집 안 함. 우회 X."""
    log: list = []

    def handler(req):
        log.append(req.url.path)
        return httpx.Response(status) if req.url.path == "/robots.txt" else httpx.Response(200, text=rss(rss_item(1)))

    host = _host()
    for _ in range(2):                                       # 차단 결과를 '허용'으로 캐시하지 않음 → 매번 다시 확인
        with pytest.raises(RobotsDisallowed):
            collect(handler, _target(host))
    assert log == ["/robots.txt", "/robots.txt"]             # 피드는 한 번도 요청 안 함


# ================================================================ 11) 잘못된 XML → LayoutChanged
@pytest.mark.parametrize("body", [
    "<rss><channel><item><title>깨짐</channel>",
    "<!doctype html><html><body>メンテナンス中</body></html>",
    '<?xml version="1.0"?><urlset><url><loc>x</loc></url></urlset>',
    "",
])
def test_invalid_xml_or_not_a_feed_is_layout_changed(body):
    with pytest.raises(LayoutChanged) as ei:
        collect_body(body)
    assert not isinstance(ei.value, FeedGone)


def test_target_must_be_rss_feed_url():
    with pytest.raises(ValueError):
        collect(_handler(rss()), None)
    with pytest.raises(ValueError):
        collect(_handler(rss()), _target(_host(), target_type="sitemap"))
    with pytest.raises(ValueError):
        collect(_handler(rss()), _target(_host(), value="ado"))      # slug 만 → URL 아님


# ================================================================ 파이프라인 (run_scrape_job, 가짜 세션)
class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def commit(self):
        pass

    async def rollback(self):
        pass


@pytest.fixture
def pipeline(monkeypatch):
    st = {"rows": {}, "errors": [], "finished": [], "broken": [], "crawled": [], "processed": []}
    job = SimpleNamespace(id=10, source_id=1, target_id=7, target=None, total_count=0, collected_count=0,
                          duplicate_count=0, error_count=0)
    st["job"] = job
    st["source"] = _source(name=f"umj-p{next(_seq)}")
    st["target"] = _target(_host())

    async def ok(*a, **kw):
        return True

    async def get_job(session, job_id):
        return job

    async def get_source(session, sid):
        return st["source"]

    async def get_target(session, tid):
        return st["target"]

    async def upsert(session, *, source_id, external_id, hash_, **kw):
        """(source_id, external_id) UNIQUE + hash 비교 — raw_item_repository.upsert 와 같은 판정."""
        old = st["rows"].get((source_id, external_id))
        st["rows"][(source_id, external_id)] = hash_
        return UpsertResult(len(st["rows"]), inserted=old is None, changed=old is not None and old != hash_)

    async def finish(session, job_id, *, status, error_message=None):
        st["finished"].append((status, error_message))

    async def record(session, **kw):
        st["errors"].append(kw)

    async def mark_broken(session, target):
        st["broken"].append(target.id)

    async def mark_crawled(session, target, *, at, last_seen_external_id):
        st["crawled"].append(last_seen_external_id)

    async def process(job_id):
        st["processed"].append(job_id)

    monkeypatch.setattr(collect_service, "SessionLocal", lambda: FakeSession())
    monkeypatch.setattr(job_repository, "claim_scrape_job", ok)
    monkeypatch.setattr(job_repository, "get_scrape_job", get_job)
    monkeypatch.setattr(job_repository, "finish_scrape_job", finish)
    monkeypatch.setattr(source_repository, "get", get_source)
    monkeypatch.setattr(target_repository, "get", get_target)
    monkeypatch.setattr(target_repository, "mark_broken", mark_broken)
    monkeypatch.setattr(target_repository, "mark_crawled", mark_crawled)
    monkeypatch.setattr(raw_item_repository, "upsert", upsert)
    monkeypatch.setattr(error_repository, "record", record)
    monkeypatch.setattr(process_service, "run_process_for_scrape_job", process)
    return st


def _run_job(monkeypatch, st, handler):
    def build(source, target):
        return UmjRssCollector(source, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(collect_service, "build_collector", build)
    asyncio.run(collect_service.run_scrape_job(10))


def test_pipeline_404_marks_target_broken(monkeypatch, pipeline):
    st = pipeline
    _run_job(monkeypatch, st, _handler("", feed_status=404))
    assert st["finished"][0][0] == "failed"
    assert st["errors"][0]["error_type"] == "feed_not_found"
    assert st["broken"] == [7]


def test_pipeline_robots_403_skips_without_broken(monkeypatch, pipeline):
    """robots 차단 = 이번 수집만 건너뜀: 대상은 broken 이 아니라 그대로 active, 피드 요청·저장 없음.
    (잡 상태값에 'skipped' 가 없어 잡은 failed + error_type=robots_disallow 로 남는다)"""
    st = pipeline
    log: list = []

    def handler(req):
        log.append(req.url.path)
        return httpx.Response(403) if req.url.path == "/robots.txt" else httpx.Response(200, text=rss(rss_item(1)))
    _run_job(monkeypatch, st, handler)
    assert st["broken"] == [] and st["target"].status == "active"
    assert st["errors"][0]["error_type"] == "robots_disallow"
    assert st["finished"][0][0] == "failed"
    assert st["rows"] == {} and st["crawled"] == [] and st["processed"] == []
    assert log == ["/robots.txt"]


def test_pipeline_recollect_counts_duplicates(monkeypatch, pipeline):
    st = pipeline
    body = rss(rss_item(1), rss_item(2), rss_item(3))
    _run_job(monkeypatch, st, _handler(body))
    assert (st["job"].collected_count, st["job"].duplicate_count) == (3, 0)
    _run_job(monkeypatch, st, _handler(body))
    assert (st["job"].collected_count, st["job"].duplicate_count) == (0, 3)
    assert len(st["rows"]) == 3 and st["broken"] == [] and st["processed"] == [10]


def test_pipeline_zero_items_completes(monkeypatch, pipeline):
    st = pipeline
    _run_job(monkeypatch, st, _handler(rss()))
    assert st["finished"] == [("completed", None)] and st["broken"] == [] and st["errors"] == []


# ================================================================ 시드 JSON · 0007 migration
SEED = Path(__file__).parent.parent / "src" / "config" / "umj_artists.json"


def test_seed_json_structure_and_no_guessed_urls():
    data = json.loads(SEED.read_text(encoding="utf-8"))
    assert data["source"] == "umj" and isinstance(data["artists"], list) and data["artists"]
    keys = {"name_ja", "name_ko", "artist_id", "feed_url", "verified_at", "priority", "memo"}
    for a in data["artists"]:
        assert set(a) == keys, a
        # 확인 전에는 비워 둔다. 채울 때는 실응답으로 확인한 https URL 만
        assert a["feed_url"] is None or a["feed_url"].startswith("https://")


def _load_0007():
    [path] = list((Path(__file__).parent.parent / "migrations" / "versions").glob("*_0007_*.py"))
    spec = importlib.util.spec_from_file_location("m0007", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_0007_umj_delay_only_from_seed_value():
    m = _load_0007()
    assert m.revision == "0007" and m.down_revision == "0006"
    [up] = m.upgrade_sql()
    [down] = m.downgrade_sql()
    assert "name = 'umj'" in up and "'5000'" in up and "config->>'delay_ms' = '2000'" in up   # 관리자 값 덮어쓰기 X
    assert "name = 'umj'" in down and "'2000'" in down and "config->>'delay_ms' = '5000'" in down
    for sql in (up, down):
        assert "enabled" not in sql and "scrape_target" not in sql


# ================================================================ 12) 실응답 픽스처 (있을 때만)
# *_raw.xml = 브라우저로 받은 원본 (본문·개인정보 포함, git exclude) → 테스트에 쓰지 않음. 정제본만.
REAL = sorted(p for p in FIXTURES.glob("umj_*.xml") if not p.stem.endswith("_raw"))


@pytest.mark.skipif(not REAL, reason="tests/fixtures/umj_*.xml 없음 (실응답은 나중에 추가)")
@pytest.mark.parametrize("path", REAL, ids=[p.name for p in REAL])
def test_real_feed_fixture(path):
    out = collect_body(path.read_text(encoding="utf-8"))
    assert out.items, f"{path.name}: 항목 0건 — 파서가 구조를 못 읽음"
    for i in out.items:
        assert i.title and i.url.startswith("http") and i.published_at is not None
        assert i.published_at.tzinfo is not None
        assert i.content is None and i.images is None
        assert 0 < len(i.external_id) <= 100
    assert len({i.external_id for i in out.items}) == len(out.items)
