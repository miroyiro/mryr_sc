"""수집 실행: scrape_job 1개 → 컬렉터 → raw_item. (명주)

흐름
  1) queued → running 을 조건부 UPDATE 로 '선점' (중복 실행 방지)
  2) 컬렉터 실행 (registry 로 소스별 클래스 선택)
     - tmdb(대상 없음): items 를 여기서 만든다 (services/tmdb_input). 끝나면 조회한 작품을 api_cache 에
     - x: 이번 달 읽은 수를 컬렉터에 넣어 예산 판정 (services/x_budget)
  3) raw_item upsert (UNIQUE + hash) → collected / duplicate 카운트
  4) target.last_seen_external_id 갱신 (증분 기준)
  5) 성공 시 process_job 생성 → process_service 실행
  실패는 scrape_error 에 기록, job.status = failed
"""
import logging

from src.collectors.base_api_collector import TooManySkipped
from src.collectors.registry import CollectorNotImplemented, build_collector
from src.collectors.scraping.base_scraper import FeedGone, LayoutChanged, RobotsDisallowed
from src.collectors.types import CollectedItem
from src.config.database import SessionLocal
from src.models import ScrapeJob
from src.models.enums import ErrorJobType, ScrapeJobStatus
from src.repositories import error_repository, job_repository, raw_item_repository, source_repository, target_repository
from src.services import tmdb_input, x_budget
from src.services.sync_service import decode_params
from src.utils.hashing import sha256_hex
from src.utils.time import now_kst

log = logging.getLogger(__name__)


def item_hash(item: CollectedItem) -> str:
    """raw_item.hash. fingerprint 가 None 이면 예전과 똑같은 입력 → 기존 소스 해시 불변 (재가공 폭주 방지)."""
    parts = [item.url, item.title, item.content, item.published_at]
    if item.fingerprint is not None:
        parts.append(item.fingerprint)
    return sha256_hex(*parts)


async def run_scrape_job(job_id: int) -> None:
    """BackgroundTasks / 스케줄러에서 호출. 자기 세션을 직접 연다 (요청 세션은 이미 닫혔을 수 있음)."""
    async with SessionLocal() as session:
        if not await job_repository.claim_scrape_job(session, job_id):
            log.info("scrape_job %s already taken or not queued", job_id)
            return
        await session.commit()

        job: ScrapeJob = await job_repository.get_scrape_job(session, job_id)
        source = await source_repository.get(session, job.source_id)
        target = await target_repository.get(session, job.target_id) if job.target_id else None

        collector = None
        collected = 0
        try:
            if target is not None and not target.is_verified:
                raise PermissionError("unverified target — is_verified 대상만 수집")
            params = decode_params(job.target)
            tmdb_catalog = source.name == "tmdb" and target is None
            if tmdb_catalog:
                params = await tmdb_input.build_params(session, source, params)
            collector = build_collector(source, target)
            if source.name == "x":
                collector.month_reads = await x_budget.month_reads(session, source.id)
            result = await collector.collect(target, params=params)

            duplicate = 0
            for item in result.items:
                h = item_hash(item)
                r = await raw_item_repository.upsert(
                    session, source_id=source.id, scrape_job_id=job.id, external_id=item.external_id,
                    hash_=h, url=item.url, title=item.title, content=item.content, author=item.author,
                    images=item.images, published_at=item.published_at, raw_data=item.raw_data,
                )
                if r.inserted or r.changed:
                    collected += 1
                else:
                    duplicate += 1
            if tmdb_catalog:
                await tmdb_input.remember(session, result.items, getattr(collector, "misses", []))
            # 항목 단위로 건너뛴 것(KOPIS 상세 4xx 등) → 한 줄씩. 잡은 completed, 나머지 항목은 저장·가공
            skipped = getattr(collector, "skipped", [])
            for skip in skipped:
                ref = skip["id"] if "id" in skip else skip["mt20id"]   # laftel: id, kopis: mt20id
                await error_repository.record(
                    session, job_type=ErrorJobType.SCRAPE, job_id=job.id,
                    error_type=f"item_http_{skip['status']}", message=f"{ref}: {skip['message']}",
                )

            job.total_count = len(result.items)
            job.collected_count = collected
            job.duplicate_count = duplicate
            job.error_count += len(skipped)
            if target is not None:
                await target_repository.mark_crawled(
                    session, target, at=now_kst(), last_seen_external_id=result.last_seen_external_id
                )
            await job_repository.finish_scrape_job(session, job.id, status=ScrapeJobStatus.COMPLETED)
            await session.commit()
        except Exception as exc:  # noqa: BLE001 — 잡 단위로 잡아서 기록
            await session.rollback()
            job = await job_repository.get_scrape_job(session, job_id)
            job.error_count += 1
            await error_repository.record(
                session, job_type=ErrorJobType.SCRAPE, job_id=job_id, error_type=_error_type(exc), exc=exc,
            )
            if isinstance(exc, LayoutChanged) and job.target_id:
                # 사이트 개편 의심 → 대상 정지. 관리자가 selectors 고친 뒤 status=active 로 되돌림
                broken = await target_repository.get(session, job.target_id)
                if broken is not None:
                    await target_repository.mark_broken(session, broken)
            await job_repository.finish_scrape_job(session, job_id, status=ScrapeJobStatus.FAILED,
                                                   error_message=str(exc)[:1000])
            await session.commit()
            log.exception("scrape_job %s failed", job_id)
            return
        finally:
            if collector is not None:
                await collector.aclose()

    if collected:
        from src.services.process_service import run_process_for_scrape_job  # 순환 import 방지
        await run_process_for_scrape_job(job_id)


def _error_type(exc: Exception) -> str:
    if isinstance(exc, CollectorNotImplemented):
        return "collector_not_implemented"
    if isinstance(exc, RobotsDisallowed):
        return "robots_disallow"
    if isinstance(exc, FeedGone):          # LayoutChanged 하위 → 먼저 검사 (broken 처리는 똑같이 됨)
        return "feed_not_found"
    if isinstance(exc, LayoutChanged):
        return "layout_changed"
    if isinstance(exc, PermissionError):
        return "unverified_target"
    if isinstance(exc, x_budget.XBudgetNotSet):
        return "x_budget_not_set"
    if isinstance(exc, x_budget.XBudgetExceeded):
        return "x_budget_exceeded"
    if isinstance(exc, TooManySkipped):
        return "too_many_skipped"
    name = type(exc).__name__
    status = getattr(getattr(exc, "response", None), "status_code", None) or getattr(exc, "status", None)  # ApiError.status
    return f"http_{status}" if status else name.lower()
