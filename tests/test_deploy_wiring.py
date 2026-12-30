"""미니PC 배포 연결: TMDB 입력 생성 · fingerprint 해시 · tmdb 가공 경로 · /internal/tmdb/sync · 0006 migration ·
X 월 예산 · JobCreate 'params:' 거부. DB·네트워크 없음 (repository 는 가짜로 바꿔 끼움, httpx 는 MockTransport).
"""
import asyncio
import importlib.util
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from src.collectors import base_api_collector
from src.collectors.api.tmdb import TmdbCollector
from src.collectors.api.x import XCollector
from src.collectors.types import CollectedItem, CollectResult
from src.config.database import get_db
from src.config.settings import settings
from src.repositories import (
    cache_repository, error_repository, job_repository, raw_item_repository, source_repository, target_repository,
)
from src.repositories.raw_item_repository import UpsertResult
from src.schemas.job import JobCreate
from src.services import collect_service, process_service, sync_service, tmdb_input, x_budget
from src.utils.hashing import sha256_hex

_seq = iter(range(10**6))
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def _no_sleep(_):
        return None
    monkeypatch.setattr(base_api_collector, "_sleep", _no_sleep)


@pytest.fixture(autouse=True)
def fake_keys(monkeypatch):
    monkeypatch.setattr(settings, "TMDB_API_KEY", SecretStr("fake-tmdb-v3-key-0000"))
    monkeypatch.setattr(settings, "X_BEARER_TOKEN", SecretStr("fake-x-bearer-0000"))


def _cfg_source(name, **cfg):
    conf = {"delay_ms": 0, **cfg}
    return SimpleNamespace(id=1, name=name, config=conf, auto_publish=False, cfg=lambda k, d=None: conf.get(k, d))


# =====================================================================
# 2) fingerprint → 해시. None 이면 기존 소스 해시 그대로
# =====================================================================
def test_item_hash_without_fingerprint_is_unchanged():
    when = datetime(2026, 11, 20, 3, 0)
    item = CollectedItem(external_id="1", url="https://a/1", title="t", content="c", published_at=when)
    assert item.fingerprint is None
    assert collect_service.item_hash(item) == sha256_hex("https://a/1", "t", "c", when)


def test_item_hash_with_fingerprint_changes_when_fingerprint_changes():
    a = CollectedItem(external_id="tv:1", url="u", title="t", fingerprint={"streaming": ["netflix"]})
    b = CollectedItem(external_id="tv:1", url="u", title="t", fingerprint={"streaming": ["netflix", "tving"]})
    plain = CollectedItem(external_id="tv:1", url="u", title="t")
    assert collect_service.item_hash(a) != collect_service.item_hash(b)
    assert collect_service.item_hash(a) != collect_service.item_hash(plain)


# =====================================================================
# 1) TMDB 입력: 최근 14일 애니시아 raw → anissia_no 중복 제거 → 캐시 건너뜀
# =====================================================================
def _anissia(no, title="제목", orig="原題", **kw):
    return {"anissia_no": no, "title_ko": title, "original_title": orig, "start_date": "2026-10-01", **kw}


def test_pick_inputs_dedupes_skips_cached_limits_and_has_no_year():
    rows = [_anissia(1, "가"), _anissia(1, "가(중복)"), _anissia(2, "나"), _anissia(3, "다"), _anissia(4, "라"),
            {"title_ko": "번호 없음"}]
    items = tmdb_input.pick_inputs(rows, cached={tmdb_input.cache_key(2)}, limit=2)
    assert [i["anissia_no"] for i in items] == [1, 3]
    assert items[0] == {"anissia_no": 1, "title": "가", "original_title": "原題"}   # 먼저 나온(최신) 행
    assert all("year" not in i for i in items)


def test_pick_inputs_falls_back_to_original_title_when_korean_missing():
    [item] = tmdb_input.pick_inputs([_anissia(5, title=None, orig="葬送のフリーレン")], cached=set(), limit=10)
    assert item["title"] == "葬送のフリーレン"


def test_build_params_limit_from_request_capped_and_cache_keys(monkeypatch):
    seen = {}

    async def recent(session, since):
        seen["since"] = since
        return [_anissia(n) for n in range(1, 80)]

    async def fresh(session, source, keys):
        seen["source"], seen["keys"] = source, keys
        return {tmdb_input.cache_key(1): {"found": True}}

    monkeypatch.setattr(tmdb_input, "recent_anissia_raw_data", recent)
    monkeypatch.setattr(cache_repository, "get_many_fresh", fresh)
    src = _cfg_source("tmdb", batch_size=20)

    p = asyncio.run(tmdb_input.build_params(None, src, {}))
    assert len(p["items"]) == 20 and p["items"][0]["anissia_no"] == 2 and p["batch_size"] == 20
    assert seen["source"] == "tmdb" and "anissia:1" in seen["keys"]
    assert (datetime.now(seen["since"].tzinfo) - seen["since"]).days == 14

    p = asyncio.run(tmdb_input.build_params(None, src, {"limit": 999, "region": "JP"}))
    assert len(p["items"]) == tmdb_input.MAX_LIMIT and p["region"] == "JP"


def _tmdb_run(handler, params):
    seen: list[httpx.Request] = []

    def wrapped(req):
        seen.append(req)
        return handler(req)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wrapped)) as client:
            c = TmdbCollector(_cfg_source(f"tmdb-w{next(_seq)}"), client=client)
            return await c.collect(None, params), c
    out, c = asyncio.run(run())
    return out, c, seen


def _json(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_tmdb_empty_items_makes_no_request_even_without_key(monkeypatch):
    monkeypatch.setattr(settings, "TMDB_API_KEY", None)
    out, _, seen = _tmdb_run(lambda req: httpx.Response(500), {"items": []})
    assert out.items == [] and seen == []


def test_tmdb_retries_with_original_title_once():
    detail = _json("tmdb_tv_900001.json")
    found = _json("tmdb_search_tv.json")

    def handler(req):
        if req.url.path.endswith("/search/tv"):
            if req.url.params["query"] == "葬送のフリーレン":
                return httpx.Response(200, json=found)
            return httpx.Response(200, json={"results": []})
        return httpx.Response(200, json=detail)

    items = [{"anissia_no": 77, "title": "한국어 제목 다름", "original_title": "葬送のフリーレン"}]
    out, c, seen = _tmdb_run(handler, {"items": items})
    assert [r.url.params.get("query") for r in seen if r.url.path.endswith("/search/tv")] == \
        ["한국어 제목 다름", "葬送のフリーレン"]
    assert all("first_air_date_year" not in r.url.params for r in seen)
    [item] = out.items
    assert item.raw_data["anissia_no"] == 77
    assert item.fingerprint is not None and "netflix" in json.dumps(item.fingerprint)
    assert c.misses == []


def test_tmdb_no_match_twice_is_one_miss_with_anissia_no():
    def handler(req):
        return httpx.Response(200, json={"results": []})
    out, c, seen = _tmdb_run(handler, {"items": [{"anissia_no": 9, "title": "가", "original_title": "あ"}]})
    assert out.items == [] and len(seen) == 2
    assert c.misses == [{"anime_id": None, "anissia_no": 9, "title": "가", "tmdb_id": None, "reason": "no_match"}]


def test_tmdb_same_title_and_original_searches_once():
    out, c, seen = _tmdb_run(lambda req: httpx.Response(200, json={"results": []}),
                             {"items": [{"anissia_no": 9, "title": "같음", "original_title": "같음"}]})
    assert len(seen) == 1


# =====================================================================
# run_scrape_job 을 가짜 세션·repository 로 (tmdb 입력 생성 · 캐시 기록 · X 예산)
# =====================================================================
class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def commit(self):
        pass

    async def rollback(self):
        pass

    def begin_nested(self):
        return FakeSession()


@pytest.fixture
def fake_pipeline(monkeypatch):
    """→ state dict. job/source/target 를 바꿔 넣고 run_scrape_job 실행."""
    st = {"upserts": [], "cache": [], "errors": [], "finished": [], "processed": [], "collector_calls": 0}
    job = SimpleNamespace(id=10, source_id=1, target_id=None, target=None, total_count=0, collected_count=0,
                          duplicate_count=0, error_count=0)
    st["job"] = job

    async def claim(session, job_id):
        return True

    async def get_job(session, job_id):
        return job

    async def get_source(session, sid):
        return st["source"]

    async def get_target(session, tid):
        return st.get("target")

    async def upsert(session, **kw):
        st["upserts"].append(kw)
        return UpsertResult(len(st["upserts"]), inserted=True, changed=False)

    async def finish(session, job_id, *, status, error_message=None):
        st["finished"].append((status, error_message))
        return True

    async def record(session, **kw):
        st["errors"].append(kw)

    async def put(session, source, key, data, ttl):
        st["cache"].append((source, key, data, ttl.days))

    async def process(job_id):
        st["processed"].append(job_id)

    monkeypatch.setattr(collect_service, "SessionLocal", lambda: FakeSession())
    monkeypatch.setattr(job_repository, "claim_scrape_job", claim)
    monkeypatch.setattr(job_repository, "get_scrape_job", get_job)
    monkeypatch.setattr(job_repository, "finish_scrape_job", finish)
    monkeypatch.setattr(source_repository, "get", get_source)
    monkeypatch.setattr(target_repository, "get", get_target)
    monkeypatch.setattr(raw_item_repository, "upsert", upsert)
    monkeypatch.setattr(error_repository, "record", record)
    monkeypatch.setattr(cache_repository, "put", put)
    monkeypatch.setattr(process_service, "run_process_for_scrape_job", process)
    return st


def _use_mock_collector(monkeypatch, st, cls, handler):
    seen: list[httpx.Request] = []

    def wrapped(req):
        seen.append(req)
        return handler(req)

    def build(source, target):
        st["collector_calls"] += 1
        return cls(source, client=httpx.AsyncClient(transport=httpx.MockTransport(wrapped)))
    monkeypatch.setattr(collect_service, "build_collector", build)
    return seen


def test_run_tmdb_with_no_inputs_is_zero_and_no_external_request(monkeypatch, fake_pipeline):
    st = fake_pipeline
    st["source"] = _cfg_source(f"tmdb-r{next(_seq)}", batch_size=20)
    st["source"].name = "tmdb"

    async def recent(session, since):
        return []

    async def fresh(session, source, keys):
        return {}
    monkeypatch.setattr(tmdb_input, "recent_anissia_raw_data", recent)
    monkeypatch.setattr(cache_repository, "get_many_fresh", fresh)
    seen = _use_mock_collector(monkeypatch, st, TmdbCollector, lambda req: httpx.Response(500))

    asyncio.run(collect_service.run_scrape_job(10))
    assert seen == [] and st["errors"] == [] and st["upserts"] == [] and st["cache"] == []
    assert st["finished"] == [("completed", None)] and st["job"].total_count == 0
    assert st["processed"] == []


def test_run_tmdb_builds_items_stores_fingerprint_hash_and_caches(monkeypatch, fake_pipeline):
    st = fake_pipeline
    st["source"] = _cfg_source("tmdb", batch_size=20)
    st["job"].target = sync_service.encode_params({"limit": 5, "region": "KR"})
    rows = [_anissia(1, "장송의 프리렌"), _anissia(1, "장송의 프리렌"), _anissia(2, "없는 작품", "ない")]

    async def recent(session, since):
        return rows

    async def fresh(session, source, keys):
        return {}
    monkeypatch.setattr(tmdb_input, "recent_anissia_raw_data", recent)
    monkeypatch.setattr(cache_repository, "get_many_fresh", fresh)
    search, detail = _json("tmdb_search_tv.json"), _json("tmdb_tv_900001.json")

    def handler(req):
        if req.url.path.endswith("/search/tv"):
            return httpx.Response(200, json=search if req.url.params["query"] == "장송의 프리렌" else {"results": []})
        return httpx.Response(200, json=detail)
    _use_mock_collector(monkeypatch, st, TmdbCollector, handler)

    asyncio.run(collect_service.run_scrape_job(10))
    assert st["errors"] == [] and st["finished"] == [("completed", None)]
    [up] = st["upserts"]
    assert up["external_id"] == "tv:900001" and up["raw_data"]["anissia_no"] == 1
    assert up["hash_"] != sha256_hex(up["url"], up["title"], up["content"], up["published_at"])
    assert sorted((k, d["found"], days) for _, k, d, days in st["cache"]) == \
        [("anissia:1", True, 7), ("anissia:2", False, 30)]
    assert {s for s, *_ in st["cache"]} == {"tmdb"}
    assert st["processed"] == [10]


def _x_target(**kw):
    base = dict(id=5, target_type="x_account", value="acc", x_user_id="111", is_verified=True,
                last_seen_external_id=None, anime_id=None, artist_id=None)
    return SimpleNamespace(**{**base, **kw})


@pytest.mark.parametrize("reads, blocked", [(5000, True), (5001, True), (4999, False)])
def test_run_x_budget_blocks_before_request(monkeypatch, fake_pipeline, reads, blocked):
    st = fake_pipeline
    st["source"] = _cfg_source("x", monthly_budget_usd=25)
    st["target"] = _x_target()
    st["job"].target_id = 5

    async def month_reads(session, source_id, now=None):
        return reads
    monkeypatch.setattr(x_budget, "month_reads", month_reads)
    monkeypatch.setattr(target_repository, "mark_crawled", _noop_async)
    tweets = _json("x_user_tweets.json")
    seen = _use_mock_collector(monkeypatch, st, XCollector, lambda req: httpx.Response(200, json=tweets))

    asyncio.run(collect_service.run_scrape_job(10))
    if blocked:      # 5000 × $0.005 = $25 ≥ 25 → 차단
        assert seen == [] and st["finished"][0][0] == "failed"
        assert st["errors"][0]["error_type"] == "x_budget_exceeded"
    else:
        assert len(seen) == 1 and st["finished"] == [("completed", None)]


async def _noop_async(*a, **kw):
    return None


# =====================================================================
# 5) x_budget 규칙 한 곳 — 컬렉터와 admin verify 가 같이 씀
# =====================================================================
@pytest.mark.parametrize("v, ok", [(25, True), (0.5, True), (0, False), (-1, False), (None, False),
                                   ("25", False), (True, False), (float("nan"), False), (float("inf"), False)])
def test_budget_value_rule(v, ok):
    assert x_budget.budget_is_set({"monthly_budget_usd": v}) is ok


def test_admin_write_uses_x_budget_rule():
    from src.admin import write_router
    assert write_router.budget_is_set is x_budget.budget_is_set


def test_check_order_and_boundary():
    with pytest.raises(x_budget.XBudgetNotSet):
        x_budget.check(None, 0)
    with pytest.raises(x_budget.XBudgetNotSet):
        x_budget.check(0, 0)
    with pytest.raises(x_budget.XBudgetExceeded):
        x_budget.check(25, None)              # 이번 달 사용량을 모르면 막음
    with pytest.raises(x_budget.XBudgetExceeded):
        x_budget.check(25, 5000)              # $25.000 ≥ $25
    x_budget.check(25, 4999)


def test_x_collector_zero_budget_blocks_before_request():
    seen = []

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: seen.append(r))) as client:
            c = XCollector(_cfg_source(f"x-w{next(_seq)}", monthly_budget_usd=0), client=client)
            c.month_reads = 0
            with pytest.raises(x_budget.XBudgetNotSet):
                await c.collect(_x_target())
    asyncio.run(run())
    assert seen == []


def test_x_collector_without_month_reads_blocks():
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
            c = XCollector(_cfg_source(f"x-w{next(_seq)}", monthly_budget_usd=25), client=client)
            with pytest.raises(x_budget.XBudgetExceeded):
                await c.collect(_x_target())
    asyncio.run(run())


# =====================================================================
# 2) tmdb 가공: 카탈로그 전용, parse_error · backend 호출 없음
# =====================================================================
def test_process_tmdb_is_record_only(monkeypatch):
    pjob = SimpleNamespace(id=3, status=None, started_at=None, finished_at=None, total_count=0,
                           processed_count=0, failed_count=0, error_message=None)
    raws = [SimpleNamespace(id=i, raw_data={}, title="t") for i in range(3)]

    async def create(session, *, scrape_job_id):
        return pjob

    async def get_job(session, job_id):
        return SimpleNamespace(id=job_id, source_id=1, target_id=None)

    async def get_source(session, sid):
        return SimpleNamespace(id=1, name="tmdb", auto_publish=False)

    async def list_for_job(session, job_id, **kw):
        return raws

    def boom(*a, **kw):
        raise AssertionError("tmdb 가공에서 호출되면 안 됨")

    monkeypatch.setattr(process_service, "SessionLocal", lambda: FakeSession())
    monkeypatch.setattr(job_repository, "create_process_job", create)
    monkeypatch.setattr(job_repository, "get_scrape_job", get_job)
    monkeypatch.setattr(source_repository, "get", get_source)
    monkeypatch.setattr(raw_item_repository, "list_for_job", list_for_job)
    monkeypatch.setattr(process_service, "get_backend", boom)
    monkeypatch.setattr(process_service, "get_matcher", boom)
    monkeypatch.setattr(error_repository, "record", boom)

    assert asyncio.run(process_service.run_process_for_scrape_job(10)) == 3
    assert pjob.status == "completed" and pjob.total_count == 3 and pjob.failed_count == 0
    assert pjob.finished_at is not None


# =====================================================================
# 3) /internal/tmdb/sync (202) · /internal/x/sync 없음
# 6) 'params:' — 수동 실행 API 에서만 거부, sync_service 내부는 그대로
# =====================================================================
@pytest.fixture
def api(monkeypatch):
    from src.api import sync as sync_api
    from src.main import app
    st = {"enqueued": [], "ran": []}

    async def fake_db():
        yield FakeSession()

    async def enqueue(session, source, *, target_type=None, params=None):
        st["enqueued"].append((source, target_type, params))
        return [42]

    async def run(job_id):
        st["ran"].append(job_id)

    monkeypatch.setattr(sync_api, "enqueue_source", enqueue)
    monkeypatch.setattr(sync_api, "run_scrape_job", run)
    app.dependency_overrides[get_db] = fake_db
    client = TestClient(app, headers={"X-Internal-Key": settings.INTERNAL_KEY.get_secret_value()})
    yield client, st
    app.dependency_overrides.clear()


def test_tmdb_sync_202_and_params(api):
    client, st = api
    r = client.post("/internal/tmdb/sync", json={"limit": 50, "region": "KR"})
    assert r.status_code == 202 and r.json()["data"] == {"source": "tmdb", "job_ids": [42], "status": "queued"}
    assert st["enqueued"] == [("tmdb", None, {"limit": 50, "region": "KR"})] and st["ran"] == [42]
    assert client.post("/internal/tmdb/sync").status_code == 202      # body 없음 = 기본값


@pytest.mark.parametrize("body", [{"limit": 51}, {"limit": 0}, {"region": "kr"}, {"region": "KOR"}])
def test_tmdb_sync_rejects_bad_body(api, body):
    client, st = api
    assert client.post("/internal/tmdb/sync", json=body).status_code == 422 and st["enqueued"] == []


def test_x_sync_route_does_not_exist(api):
    client, _ = api
    assert client.post("/internal/x/sync", json={}).status_code in (404, 405)


@pytest.mark.parametrize("target", ["params:{}", 'params:{"items":[1]}'])
def test_job_create_rejects_params_prefix(target):
    with pytest.raises(ValidationError):
        JobCreate(source_id=1, target=target)


def test_manual_job_api_rejects_params_prefix(api):
    client, _ = api
    r = client.post("/internal/pipeline/jobs", json={"source_id": 1, "target": 'params:{"limit":50}'})
    assert r.status_code == 422


def test_job_create_allows_display_target():
    assert JobCreate(source_id=1, target="@Aimer_and_staff").target == "@Aimer_and_staff"
    assert JobCreate(source_id=1, target=None).target is None


def test_sync_service_still_writes_params_prefix(monkeypatch):
    created = []

    async def by_name(session, name):
        return SimpleNamespace(id=7, name=name)

    async def collectable(session, source_id):
        return []

    async def create(session, **kw):
        created.append(kw)
        return SimpleNamespace(id=len(created))

    monkeypatch.setattr(source_repository, "get_by_name", by_name)
    monkeypatch.setattr(target_repository, "list_collectable", collectable)
    monkeypatch.setattr(job_repository, "create_scrape_job", create)
    ids = asyncio.run(sync_service.enqueue_source(None, "tmdb", params={"limit": 20, "region": None}))
    assert ids == [1]
    assert created[0]["target"].startswith("params:")
    assert sync_service.decode_params(created[0]["target"]) == {"limit": 20}
    assert len(created[0]["target"]) <= 500


# =====================================================================
# 4) 0006 migration: 병합만 (덮어쓰기·enabled·예산 X), downgrade 있음
# =====================================================================
def _load_0006():
    [path] = list((Path(__file__).parent.parent / "migrations" / "versions").glob("*_0006_*.py"))
    spec = importlib.util.spec_from_file_location("m0006", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_0006_defaults_and_revision():
    m = _load_0006()
    assert m.revision == "0006" and m.down_revision == "0005"
    assert m.DEFAULTS == {
        "tmdb": {"batch_size": 20},
        "x": {"per_run_read_cap": 20, "max_results": 10, "max_pages": 1, "store_media": False},
    }


def test_0006_sql_merges_without_overwrite_and_keeps_enabled():
    m = _load_0006()
    up, down = m.upgrade_sql(), m.downgrade_sql()
    assert up and down
    for sql in up + down:
        assert "enabled" not in sql.lower() and "monthly_budget_usd" not in sql
        assert "auto_publish" not in sql.lower()
    for sql in up:
        # 기본값 || 기존값 → 같은 키는 기존값이 이김 (덮어쓰기 X), config NULL 도 처리
        assert "|| COALESCE(config, '{}'::jsonb)" in sql
        assert sql.index("::jsonb ||") < sql.index("COALESCE(config")
    # downgrade 는 migration 이 넣은 값과 같은 키만 뺀다 (관리자가 바꾼 값은 남김)
    assert any("config - 'batch_size'" in s and "config->'batch_size' = '20'::jsonb" in s for s in down)
    assert any("config - 'store_media'" in s and "'false'::jsonb" in s for s in down)


# =====================================================================
# 7) KOPIS 상세 4xx: 건너뛴 항목은 scrape_error 에 한 줄씩, 잡은 completed / 임계치 넘으면 failed
# =====================================================================
def _kopis_pipeline(monkeypatch, st, ids, bad):
    from src.collectors.api.kopis import KopisCollector
    monkeypatch.setattr(settings, "KOPIS_API_KEY", SecretStr("fake-kopis-key-0000"))
    st["source"] = _cfg_source(f"kopis-r{next(_seq)}")
    rows = "".join(f"<db><mt20id>{i}</mt20id></db>" for i in ids)

    def handler(req):
        if req.url.path.endswith("/pblprfr"):
            return httpx.Response(200, text=f"<dbs>{rows if req.url.params['cpage'] == '1' else ''}</dbs>")
        mt20id = req.url.path.rsplit("/", 1)[-1]
        if mt20id in bad:
            return httpx.Response(404)
        # 타겟 출연(명단 필터 통과) — 이 테스트는 건너뜀 기록 배선만 봄
        return httpx.Response(200, text=f"<dbs><db><mt20id>{mt20id}</mt20id><prfcast>LiSA</prfcast>"
                                        f"<visit>Y</visit></db></dbs>")
    _use_mock_collector(monkeypatch, st, KopisCollector, handler)
    asyncio.run(collect_service.run_scrape_job(10))


def test_run_kopis_records_skipped_detail(monkeypatch, fake_pipeline):
    st = fake_pipeline
    ids = [f"PF{i}" for i in range(6)]
    _kopis_pipeline(monkeypatch, st, ids, bad={"PF2"})                    # 1/6 ≈ 17% → 임계치 안
    assert st["finished"] == [("completed", None)]
    assert sorted(u["external_id"] for u in st["upserts"]) == ["PF0", "PF1", "PF3", "PF4", "PF5"]
    [err] = st["errors"]
    assert err["error_type"] == "item_http_404" and "PF2" in err["message"]
    assert "fake-kopis-key-0000" not in err["message"]
    assert st["job"].error_count == 1 and st["processed"] == [10]


def test_run_kopis_too_many_skipped_fails_job(monkeypatch, fake_pipeline):
    st = fake_pipeline
    ids = [f"PF{i}" for i in range(10)]
    _kopis_pipeline(monkeypatch, st, ids, bad={"PF0", "PF1", "PF2"})       # 3/10 = 30%, 10건 이상 → 실패
    assert st["finished"][0][0] == "failed"
    [err] = st["errors"]
    assert err["error_type"] == "too_many_skipped"
    assert st["upserts"] == [] and st["processed"] == []


# =====================================================================
# 8) 라프텔 작품 404 / /404 리다이렉트: 건너뛴 작품은 scrape_error(원래 id + 최종 경로), 잡 completed, 커서는 지나감
# =====================================================================
def _laftel_pipeline(monkeypatch, st, ids, bad, batch_size):
    from src.collectors.scraping.laftel import LaftelSitemapCollector
    st["source"] = _cfg_source(f"laftel-r{next(_seq)}", batch_size=batch_size)
    st["job"].target_id = 7
    st["target"] = SimpleNamespace(id=7, is_verified=True, last_seen_external_id=None, last_crawled_at=None,
                                   value="https://laftel.net/sitemaps/items.xml")
    sitemap = ("<urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\">"
               + "".join(f"<url><loc>https://laftel.net/item/{i}</loc></url>" for i in ids) + "</urlset>")
    page = (FIXTURES / "laftel_item_48046.html").read_text(encoding="utf-8")

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/sitemaps/items.xml":
            return httpx.Response(200, content=sitemap.encode())
        if req.url.path == "/404":
            return httpx.Response(404)
        if int(req.url.path.rsplit("/", 1)[-1]) in bad:
            return httpx.Response(302, headers={"Location": "/404"})
        return httpx.Response(200, text=page)

    def build(source, target):
        return LaftelSitemapCollector(
            source, client=httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True))
    monkeypatch.setattr(collect_service, "build_collector", build)
    asyncio.run(collect_service.run_scrape_job(10))


def test_run_laftel_records_skipped_and_cursor_passes(monkeypatch, fake_pipeline):
    st = fake_pipeline
    _laftel_pipeline(monkeypatch, st, [1, 2, 3], bad={3}, batch_size=100)    # 마지막 작품이 /404
    assert st["finished"] == [("completed", None)]
    [err] = st["errors"]
    assert err["error_type"] == "item_http_404" and err["message"] == "3: /item/3 → 최종 경로 /404"
    assert st["job"].error_count == 1
    assert st["target"].last_seen_external_id == "3"                          # 건너뛴 작품을 지나감


def test_run_laftel_too_many_skipped_fails_job_and_keeps_cursor(monkeypatch, fake_pipeline):
    st = fake_pipeline
    _laftel_pipeline(monkeypatch, st, list(range(1, 101)), bad=set(range(1, 22)), batch_size=100)   # 21 > max(20, 10)
    assert st["finished"][0][0] == "failed"
    [err] = st["errors"]
    assert err["error_type"] == "too_many_skipped"
    assert st["target"].last_seen_external_id is None and st["upserts"] == []
