"""TMDB 컬렉터 입력(items) 만들기 + 조회 결과 캐시 (collect_service 가 tmdb 잡 실행 직전·직후에 호출).

왜 API body 로 안 받나: items 는 scrape_job.target(VARCHAR 500)에 실어 보내기엔 길다 → 실행 시점에 DB 에서 만든다.

입력 = 최근 14일 애니시아 raw_item 의 작품 (anissia_no 기준 중복 제거, 최신 행 우선)
  - api_cache(source=tmdb, key=anissia:{no}) 가 살아 있으면 건너뜀 (찾음 7일 / 못 찾음 30일)
  - year 는 넣지 않음 (애니시아 start_date 는 '이번 분기 방영 시작'이라 TMDB first_air_date 와 다를 수 있음)
  - 한국어 제목이 없으면 원제를 제목으로. 한국어로 못 찾으면 원제 재검색은 컬렉터가 함
items 가 비면 컬렉터는 외부 요청 없이 0건.
"""
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.collectors.types import CollectedItem
from src.models import RawItem, ScrapeSource
from src.repositories import cache_repository
from src.utils.time import now_kst

CACHE_SOURCE = "tmdb"
LOOKBACK = timedelta(days=14)
FOUND_TTL = timedelta(days=7)
MISS_TTL = timedelta(days=30)
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
MISS_REASONS = {"no_match", "not_found"}   # 이 경우만 '못 찾음' 캐시 (401·5xx 는 잡 실패라 캐시 안 함)


def cache_key(anissia_no: Any) -> str:
    return f"anissia:{anissia_no}"


async def recent_anissia_raw_data(session: AsyncSession, since: datetime) -> list[dict[str, Any]]:
    """since 이후 수집된 애니시아 raw_item.raw_data, 최신 먼저. (DB 없이 검증 못 한 쿼리)"""
    stmt = (
        select(RawItem.raw_data)
        .join(ScrapeSource, ScrapeSource.id == RawItem.source_id)
        .where(ScrapeSource.name == "anissia", RawItem.collected_at >= since)
        .order_by(RawItem.collected_at.desc(), RawItem.id.desc())
    )
    return [d for d in (await session.scalars(stmt)).all() if d]


def pick_inputs(rows: Iterable[dict[str, Any]], cached: set[str], limit: int) -> list[dict[str, Any]]:
    """raw_data 목록 → 컬렉터 items. 먼저 나온 행이 이김 (호출자가 최신순으로 줌)."""
    out: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for d in rows:
        no = d.get("anissia_no")
        if no is None or no in seen:
            continue
        seen.add(no)
        title = d.get("title_ko") or d.get("original_title")
        if not title or cache_key(no) in cached:
            continue
        out.append({"anissia_no": no, "title": title, "original_title": d.get("original_title")})
        if len(out) >= limit:
            break
    return out


def _limit(source: Any, params: dict[str, Any]) -> int:
    raw = params.get("limit") or source.cfg("batch_size", DEFAULT_LIMIT)
    return max(1, min(int(raw), MAX_LIMIT))


async def build_params(session: AsyncSession, source: Any, params: dict[str, Any]) -> dict[str, Any]:
    """잡 params({limit?, region?}) → 컬렉터 params({items, region, batch_size})."""
    rows = await recent_anissia_raw_data(session, now_kst() - LOOKBACK)
    keys = sorted({cache_key(d["anissia_no"]) for d in rows if d.get("anissia_no") is not None})
    cached = set(await cache_repository.get_many_fresh(session, CACHE_SOURCE, keys))
    limit = _limit(source, params)
    items = pick_inputs(rows, cached, limit)
    out: dict[str, Any] = {"items": items, "batch_size": limit}
    if params.get("region"):
        out["region"] = params["region"]
    return out


async def remember(session: AsyncSession, items: list[CollectedItem], misses: list[dict[str, Any]]) -> None:
    """이번에 조회한 작품을 캐시 → 다음 실행에서 건너뜀."""
    for item in items:
        no = (item.raw_data or {}).get("anissia_no")
        if no is not None:
            await cache_repository.put(session, CACHE_SOURCE, cache_key(no),
                                       {"found": True, "tmdb_id": item.raw_data.get("tmdb_id")}, FOUND_TTL)
    for miss in misses:
        no = miss.get("anissia_no")
        if no is not None and miss.get("reason") in MISS_REASONS:
            await cache_repository.put(session, CACHE_SOURCE, cache_key(no),
                                       {"found": False, "reason": miss["reason"]}, MISS_TTL)
