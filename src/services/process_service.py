"""가공 실행: raw_item → processed_item (명주).

- 소스별 파서 선택 → ParsedItem
- name_matcher 로 artist/anime 후보 + confidence
- processed_item upsert (uq_processed_raw: 재처리 = UPDATE, 검수 끝난 건 보존)
- scrape_source.auto_publish = TRUE (kopis, anissia) 면 바로 publish
  kopis 만 예외: 타겟 명단 정확 일치(kopis_rules: target_auto) AND 카탈로그로 artist_id 확정일 때만.
  퍼지 후보는 artist_id·confidence 를 채우는 데까지만 (자동 게시 X). 보컬로이드·제외 명단도 pending + 로그 (rejected X)
- 카탈로그 보강 소스(laftel, aniplus 동시방영)는 processed_item 을 거치지 않음 → catalog_service
- tmdb 는 카탈로그 '기록 전용': raw_item 만 남기고 parse_error·backend 호출 없음
  (TMDB 결과에 main anime_id 가 없고, backend 스트리밍 반영 방식은 아직 미정)
"""
import logging
import time
from datetime import date

from src.clients.backend_client import get_backend
from src.config.database import SessionLocal
from src.models.enums import ErrorJobType, ProcessJobStatus, TargetType
from src.parsers.animate_parser import AnimateEventParser
from src.parsers.anissia_parser import AnissiaParser
from src.parsers.base_parser import BaseParser
from src.parsers.event_parser import EventParser
from src.parsers.kopis_parser import KopisParser
from src.parsers.news_parser import NewsParser
from src.parsers.name_matcher import CatalogName, NameMatcher
from src.repositories import (
    error_repository, job_repository, processed_item_repository, raw_item_repository, source_repository,
    target_repository,
)
from src.services import kopis_rules
from src.services.auto_publish import PublishCandidate, can_auto_publish
from src.utils.time import now_kst

log = logging.getLogger(__name__)

# 소스 → 파서. 준현 소스(kopis/anissia/x/umj)용 파서는 같이 정해서 추가
PARSERS: dict[str, BaseParser] = {
    "animate": AnimateEventParser(),   # raw_data(라벨·기간·장소) 구조화된 전용 파서
    "aniplus": NewsParser(),
    "anissia": AnissiaParser(),        # 방영 (작품 × 방영일)
    "kopis": KopisParser(),            # 내한 공연
    "umj": NewsParser(),
    "x": EventParser(main_category="anime"),   # TODO: 아티스트 계정이면 jpop — target.artist_id 로 구분
}
CATALOG_ONLY_SOURCES = {"laftel"}           # + aniplus spa_page target
RECORD_ONLY_SOURCES = {"tmdb"}              # 가공 잡은 남기되 파서·매처·backend 를 안 탐

_matcher: NameMatcher | None = None
_matcher_loaded_at = 0.0
MATCHER_TTL_SEC = 600


async def get_matcher() -> NameMatcher:
    """backend 에서 이름 목록을 받아 10분 캐시. backend 가 안 되면 빈 매처 (매칭 없이 검수로)."""
    global _matcher, _matcher_loaded_at
    if _matcher is None or time.monotonic() - _matcher_loaded_at > MATCHER_TTL_SEC:
        try:
            rows = await get_backend().get_catalog_names()
            _matcher = NameMatcher([CatalogName(r["kind"], r["id"], r["name"]) for r in rows])
        except Exception:  # noqa: BLE001
            log.warning("catalog names load failed — empty matcher", exc_info=True)
            _matcher = _matcher or NameMatcher([])
        _matcher_loaded_at = time.monotonic()
    return _matcher


async def run_process_for_scrape_job(scrape_job_id: int) -> int:
    async with SessionLocal() as session:
        pjob = await job_repository.create_process_job(session, scrape_job_id=scrape_job_id)
        pjob.status = ProcessJobStatus.RUNNING
        pjob.started_at = now_kst()
        await session.commit()

        sjob = await job_repository.get_scrape_job(session, scrape_job_id)
        source = await source_repository.get(session, sjob.source_id)
        target = await target_repository.get(session, sjob.target_id) if sjob.target_id else None

        if source.name in RECORD_ONLY_SOURCES:
            raws = await raw_item_repository.list_for_job(session, scrape_job_id)
            pjob.total_count = len(raws)
            pjob.error_message = f"record only: raw {len(raws)}건 저장, backend 반영 없음"
            pjob.status = ProcessJobStatus.COMPLETED
            pjob.finished_at = now_kst()
            await session.commit()
            return pjob.id

        if source.name in CATALOG_ONLY_SOURCES or (target and target.target_type == TargetType.SPA_PAGE):
            from src.services.catalog_service import link_streaming
            raws = await raw_item_repository.list_for_job(session, scrape_job_id)
            result = await link_streaming(raws, await get_matcher())
            pjob.total_count = len(raws)
            pjob.processed_count = result.linked
            pjob.failed_count = result.failed
            pjob.error_message = result.message()   # 매칭 못 한 작품 목록 → 관리자가 별칭 추가
            pjob.status = ProcessJobStatus.COMPLETED
            pjob.finished_at = now_kst()
            await session.commit()
            return pjob.id

        parser = PARSERS.get(source.name)
        matcher = await get_matcher()
        rules, catalog = _kopis_context(matcher) if source.name == "kopis" else (None, {})
        kopis_today = _kopis_today() if source.name == "kopis" else None
        raws = await raw_item_repository.list_for_job(session, scrape_job_id)
        pjob.total_count = len(raws)
        to_publish: list[int] = []

        for raw in raws:
            try:
                if parser is None:
                    raise NotImplementedError(f"no parser for {source.name}")
                parsed = parser.parse(raw, source_name=source.name)
                if parsed is None:
                    continue
                if target and (target.artist_id or target.anime_id):
                    # 대상 자체가 특정 아티스트/작품 계정이면 그게 정답
                    parsed.artist_id, parsed.anime_id = target.artist_id, target.anime_id
                else:
                    cand = matcher.best(parsed.keywords + [parsed.title])
                    if cand:
                        setattr(parsed, f"{cand.kind}_id", cand.id)
                        parsed.confidence = round(cand.score, 2)
                kopis_ok = (_kopis_gate(parsed, raw, source, rules, catalog, kopis_today)
                            if source.name == "kopis" else False)
                # SAVEPOINT: 한 건이 DB 제약(CHECK 등)에 걸려도 트랜잭션 전체가 aborted 되지 않게
                # (PostgreSQL 은 에러 난 트랜잭션에서 ROLLBACK 전까지 다음 쿼리를 전부 거부함)
                async with session.begin_nested():
                    item_id = await processed_item_repository.upsert_for_raw(
                        session, raw_item_id=raw.id, process_job_id=pjob.id, values=parsed.to_values()
                    )
                pjob.processed_count += 1
                # 자동 게시는 작품/아티스트가 매칭된 것만. 매칭 없으면 pending 으로 남겨 검수
                # (안 그러면 main 에 작품 없는 방영·공연 이벤트가 대량으로 생김)
                if source.name == "kopis":
                    if kopis_ok:
                        to_publish.append(item_id)
                elif source.auto_publish and (parsed.artist_id or parsed.anime_id):
                    to_publish.append(item_id)
            except Exception as exc:  # noqa: BLE001 — 한 건 실패가 전체를 막지 않게
                pjob.failed_count += 1
                await error_repository.record(session, job_type=ErrorJobType.PROCESS, job_id=pjob.id,
                                              error_type="parse_error", exc=exc, raw_item_id=raw.id)

        pjob.status = ProcessJobStatus.COMPLETED
        pjob.finished_at = now_kst()
        await session.commit()

    if to_publish:
        from src.services.publish_service import publish  # 순환 import 방지
        for item_id in to_publish:
            try:
                await publish(item_id, reviewed_by=None)
            except Exception:  # noqa: BLE001
                log.exception("auto publish failed for processed_item %s", item_id)
    return pjob.id


def _kopis_today() -> date:
    """게시 직전 종료일 검사의 기준일 (KST 오늘). 테스트에서 바꿔 끼워 고정."""
    return now_kst().date()


def _kopis_context(matcher: NameMatcher) -> tuple[kopis_rules.KopisRules | None, dict[str, set[int]]]:
    """명단 로드 + 카탈로그 이름 색인. 명단이 잘못되면(충돌 등) None → 이번 가공에서 kopis 자동 게시 0건."""
    try:
        rules = kopis_rules.load_rules()
    except Exception:  # noqa: BLE001 — 명단 오류가 가공 전체를 막지 않게 (fail-closed: 자동 게시만 끔)
        log.exception("kopis 타겟 명단 로드 실패 → 자동 게시 없이 전부 pending")
        rules = None
    return rules, kopis_rules.catalog_index(matcher.names)


def _kopis_gate(parsed, raw, source, rules: kopis_rules.KopisRules | None, catalog: dict[str, set[int]],
                today: date) -> bool:
    """kopis 1건 자동 게시 여부. target_auto + 종료일 ≥ 오늘 + artist_id 확정 + can_auto_publish 통과일 때만 True.
    종료일 없음·형식 이상(end_date_invalid)·지남(ended) 이면 pending 유지 + 사유 로그.
    확정되면 parsed.artist_id 를 카탈로그 id 로 바꾸고 confidence=1.0. 그 밖엔 상태를 건드리지 않음 (pending)."""
    rd = raw.raw_data or {}
    if rules is None:
        log.info("kopis raw %s: rules_error → pending", raw.id)
        return False
    d = kopis_rules.decide(parsed.title, rd.get("cast"), rules=rules,
                           fuzzy_candidate=bool(parsed.artist_id or parsed.anime_id))
    reasons = list(d.reasons)
    ok = False
    end_why = kopis_rules.end_date_reason(rd, today)
    if d.kind == "target_auto" and end_why:
        reasons.append(end_why)
    elif d.kind == "target_auto":
        artist_id, why = kopis_rules.resolve_artist_id(d.target, catalog)
        if artist_id is None:
            reasons.append(why)
        else:
            parsed.artist_id, parsed.confidence = artist_id, 1.0
            decision = can_auto_publish(PublishCandidate(
                source_name=source.name, source_auto_publish=bool(source.auto_publish), title=parsed.title,
                event_data=parsed.event_data, artist_id=artist_id, raw_data=rd,
            ))
            reasons.extend(decision.reasons)
            ok = decision.ok
    log.info("kopis raw %s: %s%s → %s%s", raw.id, d.kind,
             f" [{', '.join(t.label for t in d.targets)}]" if d.targets else "",
             "auto_publish" if ok else "pending", f" ({', '.join(reasons)})" if reasons else "")
    return ok
