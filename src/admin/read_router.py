"""/status/api 읽기 — 대시보드·소스·대상 목록/상세.

모든 라우트가 ReaderDep: 로그인 → Admin* 스키마, 비로그인(PUBLIC_READ=true, GET) → Public* 스키마.
응답은 아래 to_* 함수가 필드를 하나씩 골라 만든다 → 모델에 컬럼이 늘어도 자동으로 새어 나가지 않음.
"""
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, status

from src.admin.deps import LoggedInDep, ReaderDep, StoreDep
from src.admin.paths import API_PREFIX
from src.admin.schemas import (
    AdminDashboardOut, AdminSourceCard, AdminSourceOut, AdminSourcesDashboard, AdminTargetList, AdminTargetOut,
    AdminXAccount, AdminXDashboard, ErrorTypeCount, Page, PreviewItem, PublicDashboardOut, PublicJobOut,
    PublicSourceCard, PublicSourceOut, PublicSourcesDashboard, PublicTargetList, PublicTargetOut, PublicXAccount,
    PublicXDashboard, SourceCount,
)
from src.api.deps import PageDep
from src.collectors.api.x import DEFAULT_READ_CAP
from src.config.settings import settings
from src.services import x_budget

router = APIRouter(prefix=API_PREFIX, tags=["admin:read"])

PROCESS_STARTED_AT = datetime.now(UTC)   # 잡이 하나도 없을 때 '가동 시작 시각' 대신 씀


def _budget(cfg: dict | None) -> float | None:
    v = (cfg or {}).get("monthly_budget_usd")
    return float(v) if isinstance(v, int | float) else None


def to_public_source(s, last_status) -> PublicSourceOut:
    return PublicSourceOut(name=s.name, type=s.type, enabled=s.enabled, last_job_status=last_status)


def to_admin_source(s, last_status) -> AdminSourceOut:
    return AdminSourceOut(name=s.name, type=s.type, enabled=s.enabled, last_job_status=last_status,
                          id=s.id, auto_publish=s.auto_publish, description=s.description,
                          monthly_budget_usd=_budget(s.config))


def to_public_target(t, source_name) -> PublicTargetOut:
    # X 계정만 핸들 공개. sitemap·board 등은 value 가 URL 이라 비로그인에겐 안 보냄
    handle = t.value if t.target_type == "x_account" else None
    return PublicTargetOut(id=t.id, source_name=source_name, target_type=t.target_type,
                           handle=handle, status=t.status)


def to_admin_target(t, source_name) -> AdminTargetOut:
    return AdminTargetOut(
        id=t.id, source_id=t.source_id, source_name=source_name, target_type=t.target_type, value=t.value,
        status=t.status, is_verified=t.is_verified, crawl_interval_sec=t.crawl_interval_sec,
        last_crawled_at=t.last_crawled_at, admin_note=t.admin_note, verified_by=t.verified_by,
        verified_at=t.verified_at, created_at=t.created_at,
    )


def to_public_job(j, source_name) -> PublicJobOut:
    # error_message·target(URL) 은 넣지 않음
    return PublicJobOut(id=j.id, source_name=source_name, status=j.status, total_count=j.total_count,
                        collected_count=j.collected_count, duplicate_count=j.duplicate_count,
                        error_count=j.error_count, started_at=j.started_at, finished_at=j.finished_at)


@router.get("/dashboard", response_model=None)
async def dashboard(viewer: ReaderDep, store: StoreDep) -> PublicDashboardOut | AdminDashboardOut:
    common = dict(
        started_at=await store.first_job_at() or PROCESS_STARTED_AT,
        source_counts=[SourceCount(source_name=n, collected=c) for n, c in await store.collected_counts()],
        recent_jobs=[to_public_job(j, n) for j, n in await store.recent_jobs(10)],
    )
    if viewer is None:
        return PublicDashboardOut(**common)
    errors = [ErrorTypeCount(type=t, count=c) for t, c in await store.error_type_counts()]
    return AdminDashboardOut(**common, error_counts=errors)


@router.get("/sources", response_model=None)
async def sources(viewer: ReaderDep, store: StoreDep) -> list[PublicSourceOut] | list[AdminSourceOut]:
    rows = await store.sources_with_last_status()
    conv = to_public_source if viewer is None else to_admin_source
    return [conv(s, st) for s, st in rows]


@router.get("/targets", response_model=None)
async def targets(
    viewer: ReaderDep, store: StoreDep, page: PageDep, source_id: int | None = Query(None, alias="sourceId"),
    target_type: Literal["x_account", "keyword"] | None = Query(None, alias="type"),
) -> PublicTargetList | AdminTargetList:
    """type 필터는 읽기 전용. keyword 의 내용(value)은 비로그인에게 기존 규칙대로 안 나감 (handle=None)."""
    rows, total = await store.targets(page, source_id, target_type)
    meta = Page(page=page.page, limit=page.limit, total=total)
    if viewer is None:
        return PublicTargetList(data=[to_public_target(t, n) for t, n in rows], meta=meta)
    return AdminTargetList(data=[to_admin_target(t, n) for t, n in rows], meta=meta)


@router.get("/targets/{target_id}", response_model=None)
async def target_detail(target_id: int, viewer: ReaderDep, store: StoreDep) -> PublicTargetOut | AdminTargetOut:
    found = await store.target(target_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "target not found")
    return to_public_target(*found) if viewer is None else to_admin_target(*found)


# ---------------------------------------------------------------- 2단계: X 대시보드 · 소스 카드 · 미리보기
SOURCE_CARD_NAMES = ("kopis", "anissia", "tmdb")   # 화면의 소스 카드 순서
BUDGET_WARN_PCT = 80.0
X_PREVIEW_CHARS = 80                               # X 원문은 앞 80자만
WORST_CASE_RUNS_PER_MONTH = 30                     # 최악 추정 가정: 계정마다 하루 1회 × 30일


def read_cap(cfg: dict | None) -> int:
    """1회 실행 읽기 상한 — 컬렉터와 같은 값(config.per_run_read_cap, 없으면 DEFAULT_READ_CAP).
    숫자가 아니거나 0 이하면 기본값으로 (화면 추정용. 컬렉터는 그런 값이면 실행 때 실패함)."""
    v = (cfg or {}).get("per_run_read_cap", DEFAULT_READ_CAP)
    try:
        n = int(v) if not isinstance(v, bool) else 0
    except (TypeError, ValueError):
        n = 0
    return n if n > 0 else DEFAULT_READ_CAP


def worst_case(cfg: dict | None, accounts: list) -> dict:
    """월 최악 추정 = (active + 검증된 x_account 수) × per_run_read_cap × $0.005 × 30.
    가정: 계정마다 하루 1번 실행, 매번 상한까지 읽음. 실제 스케줄 간격(scrape_schedule)은 반영 안 함 →
    하루 여러 번 돌면 이보다 커질 수 있음. 실패한 잡·조회 비용(users/by)도 빠짐. 계정 추가 확인창의 '예산 대비 최악 추정' 용."""
    cap = read_cap(cfg)
    running = sum(1 for t in accounts if t.status == "active" and t.is_verified)
    per_account = x_budget.spent_usd(cap * WORST_CASE_RUNS_PER_MONTH)
    return {"worst_case_month_usd": round(running * per_account, 4),
            "worst_case_per_account_usd": round(per_account, 4)}


def budget_summary(budget: float | None, month_reads: int) -> dict:
    """이번 달 추정 사용액 vs 예산. 추정액 = x_budget.spent_usd (컬렉터 차단과 같은 계산).
    over 기준도 컬렉터 check() 와 같음: 추정액 ≥ 예산 → 수집 차단 중."""
    spent = x_budget.spent_usd(month_reads)
    if budget is None:
        return {"est_spent_usd": round(spent, 4), "budget_used_pct": None, "budget_state": "unset"}
    pct = round(spent / budget * 100, 1)
    state = "over" if spent >= budget else "warn" if pct >= BUDGET_WARN_PCT else "ok"
    return {"est_spent_usd": round(spent, 4), "budget_used_pct": pct, "budget_state": state}   # 반올림은 표시용만


def account_state(status_: str, is_verified: bool, last_run_status: str | None) -> str:
    """화면 상태 칩. 사람이 멈춘 것(paused)이 먼저 → 그다음 오류(broken·마지막 잡 실패) → 검증 대기 → 수집 중."""
    if status_ == "paused":
        return "paused"
    if status_ == "broken" or last_run_status == "failed":
        return "error"
    if not is_verified:
        return "pending"
    return "collecting"


def _job_time(job) -> datetime | None:
    return job.finished_at or job.started_at or job.created_at


def to_x_account(t, stats, job, error, *, admin: bool) -> PublicXAccount | AdminXAccount:
    reads, collected = stats or (0, 0)
    last_status = job.status if job else None
    common = dict(
        id=t.id, handle=t.value, state=account_state(t.status, t.is_verified, last_status), status=t.status,
        is_verified=t.is_verified, last_crawled_at=t.last_crawled_at,
        last_run_at=_job_time(job) if job else None, last_run_status=last_status,
        month_reads=reads, month_collected=collected, est_cost_usd=round(x_budget.spent_usd(reads), 4),
    )
    if not admin:
        return PublicXAccount(**common)
    err_type, err_at = error or (None, None)
    return AdminXAccount(**common, last_error_type=err_type, last_error_at=err_at)


@router.get("/dashboard/x", response_model=None)
async def dashboard_x(viewer: ReaderDep, store: StoreDep) -> dict:
    """X 현황: 이번 달 추정 사용액·예산 + 계정별 건수. 계정 추가 조회 비용(lookup)은 추정액에 안 들어감."""
    admin = viewer is not None
    source = await store.source_by_name("x")
    accounts, reads, budget, targets = [], 0, None, []
    if source is not None:
        budget = x_budget.parse_budget((source.config or {}).get("monthly_budget_usd"))
        reads = await store.x_month_reads(source.id)
        stats = await store.x_target_month_stats(source.id)
        jobs = await store.last_job_by_target(source.id)
        errors = await store.last_error_by_target(source.id) if admin else {}
        targets = await store.x_accounts(source.id)
        accounts = [to_x_account(t, stats.get(t.id), jobs.get(t.id), errors.get(t.id), admin=admin) for t in targets]
    common = dict(
        month=x_budget.month_start().strftime("%Y-%m"), month_reads=reads, monthly_budget_usd=budget,
        cost_per_read_usd=x_budget.COST_PER_READ_USD, lookup_cost_usd=x_budget.LOOKUP_COST_USD,
        lookup_cost_included=False, max_active_accounts=settings.X_MAX_ACTIVE_ACCOUNTS,
        **budget_summary(budget, reads),
        **worst_case(source.config if source is not None else None, targets),
    )
    out = AdminXDashboard(**common, accounts=accounts) if admin else PublicXDashboard(**common, accounts=accounts)
    return {"data": out}


@router.get("/dashboard/sources", response_model=None)
async def dashboard_sources(viewer: ReaderDep, store: StoreDep) -> dict:
    started = await store.first_job_at() or PROCESS_STARTED_AT
    rows = {r[0].name: r for r in await store.source_summaries(SOURCE_CARD_NAMES)}
    cards = []
    for name in SOURCE_CARD_NAMES:
        if name not in rows:
            continue
        src, last, success, count, errors = rows[name]
        common = dict(name=src.name, enabled=src.enabled, last_job_status=last.status if last else None,
                      last_run_at=_job_time(last) if last else None, last_success_at=success, collected_count=count)
        cards.append(PublicSourceCard(**common) if viewer is None
                     else AdminSourceCard(**common, unresolved_scrape_errors=errors))
    out = (PublicSourcesDashboard(started_at=started, sources=cards) if viewer is None
           else AdminSourcesDashboard(started_at=started, sources=cards))
    return {"data": out}


def _clip(text: str | None, n: int) -> str | None:
    if text is None:
        return None
    return text if len(text) <= n else text[:n] + "…"


def to_preview(raw, processed, source_name: str) -> PreviewItem:
    """X 는 원문 앞 80자만 (가공 제목도 원문 첫 줄이라 쓰지 않음), 원문에서 뽑은 일정·장소도 안 보냄."""
    ev = (processed.event_data or {}) if processed is not None else {}
    if source_name == "x":
        title, start_at, venue = _clip(raw.content or raw.title, X_PREVIEW_CHARS), None, None
    else:
        title = _clip((processed.title if processed is not None else None) or raw.title, 200)
        start_at, venue = ev.get("start_at"), ev.get("venue")
    return PreviewItem(
        raw_item_id=raw.id, title=title, category=processed.category if processed is not None else None,
        start_at=start_at if isinstance(start_at, str) else None, venue=venue if isinstance(venue, str) else None,
        status=processed.status if processed is not None else None, collected_at=raw.collected_at,
    )


@router.get("/sources/{id}/preview", response_model=None)
async def source_preview(
    id: int, _: LoggedInDep, store: StoreDep,  # noqa: A002 — 문서 경로 변수 {id}
    limit: int = Query(5, ge=1, le=10),
) -> dict:
    """로그인 전용 수집 미리보기: 최근 raw_item + 가공 결과 일부 필드."""
    source = await store.source(id)
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "source not found")
    return {"data": [to_preview(raw, proc, source.name) for raw, proc in await store.preview(id, limit)]}
