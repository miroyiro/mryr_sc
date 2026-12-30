"""소스별 동기화 — api문서 '수집/API', '수집/스크래핑' 행.

  POST /internal/anissia/sync            {weeks?}                 (준현 컬렉터)
  POST /internal/kopis/sync              {afterdate?, shcate?, period_from?, period_to?, full?}  (준현 컬렉터)
                                         afterdate: KOPIS 수정일 이후 갱신분 증분(기간 필터 아님), 생략 시 7일. full=true: afterdate 미전송(전체 1회)
                                         period_*: YYYYMMDD — 조회 기간을 좁혀 백필을 나눠 돌림 (실패해도 그 구간만 손실)
  POST /internal/aniplus/news/sync                                (명주, sitemap)
  POST /internal/aniplus/simulcast/sync  {season?, season_year?}  (명주, Playwright)
  POST /internal/tmdb/sync               {limit?(≤50), region?}   (입력 = 최근 14일 애니시아 작품, services/tmdb_input)
  X 는 sync 라우트 없음 — 즉시 실행은 POST /internal/pipeline/jobs {source_id, target_id}
  (AniList 는 리졸버라 api/resolve.py 의 /internal/anilist/sync)

공통 규칙 'sync 는 202' → 잡만 큐에 넣고 job id 반환. 결과는 GET /internal/pipeline/jobs/{id}.
"""
from fastapi import APIRouter, BackgroundTasks, status

from src.api.deps import SessionDep, not_found
from src.models.enums import TargetType
from src.schemas.common import DataResponse
from src.schemas.sync import (
    AnissiaSyncRequest, KopisSyncRequest, SeasonSyncRequest, SyncQueuedOut, TmdbSyncRequest,
)
from src.services.collect_service import run_scrape_job
from src.services.sync_service import SourceNotFound, enqueue_source

router = APIRouter(prefix="/internal", tags=["sync"])


async def _enqueue(session, bg: BackgroundTasks, source: str, *, target_type=None, params=None) -> SyncQueuedOut:
    try:
        job_ids = await enqueue_source(session, source, target_type=target_type, params=params)
    except SourceNotFound as exc:
        raise not_found(f"source '{source}'") from exc
    await session.commit()
    for job_id in job_ids:
        bg.add_task(run_scrape_job, job_id)
    return SyncQueuedOut(source=source, job_ids=job_ids)


@router.post("/anissia/sync", response_model=DataResponse[SyncQueuedOut], status_code=status.HTTP_202_ACCEPTED)
async def anissia_sync(session: SessionDep, bg: BackgroundTasks, body: AnissiaSyncRequest | None = None):
    params = body.model_dump() if body else None
    return DataResponse(data=await _enqueue(session, bg, "anissia", params=params))


@router.post("/kopis/sync", response_model=DataResponse[SyncQueuedOut], status_code=status.HTTP_202_ACCEPTED)
async def kopis_sync(session: SessionDep, bg: BackgroundTasks, body: KopisSyncRequest | None = None):
    params = body.model_dump() if body else None
    return DataResponse(data=await _enqueue(session, bg, "kopis", params=params))


@router.post("/aniplus/news/sync", response_model=DataResponse[SyncQueuedOut],
             status_code=status.HTTP_202_ACCEPTED)
async def aniplus_news_sync(session: SessionDep, bg: BackgroundTasks):
    return DataResponse(data=await _enqueue(session, bg, "aniplus", target_type=TargetType.SITEMAP))


@router.post("/aniplus/simulcast/sync", response_model=DataResponse[SyncQueuedOut],
             status_code=status.HTTP_202_ACCEPTED)
async def aniplus_simulcast_sync(session: SessionDep, bg: BackgroundTasks, body: SeasonSyncRequest | None = None):
    params = body.model_dump() if body else None
    return DataResponse(data=await _enqueue(session, bg, "aniplus", target_type=TargetType.SPA_PAGE, params=params))


@router.post("/tmdb/sync", response_model=DataResponse[SyncQueuedOut], status_code=status.HTTP_202_ACCEPTED)
async def tmdb_sync(session: SessionDep, bg: BackgroundTasks, body: TmdbSyncRequest | None = None):
    params = body.model_dump() if body else None
    return DataResponse(data=await _enqueue(session, bg, "tmdb", params=params))
