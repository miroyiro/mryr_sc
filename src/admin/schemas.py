"""관리 GUI 응답 스키마 — 필드를 '허용 목록'으로 직접 적는다 (모델 통째 직렬화 금지).

Public*  : 비로그인(PUBLIC_READ=true) 응답. 여기 없는 필드는 절대 안 나감.
           금지: raw_data·content·config·base_url·URL·IP·키·error message·stack·x_user_id·메모
Admin*   : 로그인 사용자 응답. 그래도 raw_data·content·stack·config 통째는 안 내보냄.
"""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict


# --- 비로그인 (화이트리스트) ---
class PublicSourceOut(BaseModel):
    name: str
    type: str
    enabled: bool
    last_job_status: str | None


class PublicTargetOut(BaseModel):
    id: int
    source_name: str
    target_type: str
    handle: str | None        # x_account 일 때만 공개 X 핸들. 다른 타입(URL 등)은 None
    status: str


class PublicJobOut(BaseModel):
    id: int
    source_name: str
    status: str
    total_count: int
    collected_count: int
    duplicate_count: int
    error_count: int
    started_at: datetime | None
    finished_at: datetime | None


class SourceCount(BaseModel):
    source_name: str
    collected: int


class PublicDashboardOut(BaseModel):
    started_at: datetime            # 가동 시작 시각 (첫 잡 생성 시각, 없으면 프로세스 시작)
    source_counts: list[SourceCount]
    recent_jobs: list[PublicJobOut]


# --- 로그인 사용자 ---
class AdminSourceOut(PublicSourceOut):
    id: int
    auto_publish: bool
    description: str | None
    monthly_budget_usd: float | None   # config 중 이 값만 (config 통째 X — 다른 키가 섞일 수 있음)


class AdminTargetOut(BaseModel):
    id: int
    source_id: int
    source_name: str
    target_type: str
    value: str
    status: str
    is_verified: bool
    crawl_interval_sec: int
    last_crawled_at: datetime | None
    admin_note: str | None
    verified_by: int | None
    verified_at: datetime | None
    created_at: datetime


class ErrorTypeCount(BaseModel):
    type: str        # parse_error, http_429 … (유형만. message·stack 원문 X)
    count: int


class AdminDashboardOut(PublicDashboardOut):
    error_counts: list[ErrorTypeCount]


class Page(BaseModel):
    page: int
    limit: int
    total: int


class PublicTargetList(BaseModel):
    data: list[PublicTargetOut]
    meta: Page


class AdminTargetList(BaseModel):
    data: list[AdminTargetOut]
    meta: Page


# --- 2단계: X 대시보드 · 소스 카드 · 미리보기. 라우터가 {"data": <이 객체>} 로 감싸 응답 ---
# Public/Admin 은 클래스를 나눔: pydantic 은 선언된 타입으로 직렬화 → 합집합 필드면 Admin 필드가 빠질 수 있음
class PublicXAccount(BaseModel):
    """비로그인 공개: 핸들·상태·건수·추정 비용. x_user_id·메모·verify 기록·오류 내용은 없음."""
    id: int
    handle: str
    state: str                          # collecting | paused | pending | error (account_state)
    status: str                         # scrape_target.status 그대로 (active | paused | broken)
    is_verified: bool
    last_crawled_at: datetime | None    # 마지막 '성공' 수집 (scrape_target.last_crawled_at)
    last_run_at: datetime | None        # 마지막 실행 (이 계정의 최신 scrape_job, 성공·실패 무관)
    last_run_status: str | None         # 그 잡의 status
    month_reads: int                    # 이번 달(KST) 읽은 글 수 (scrape_job.total_count 합)
    month_collected: int                # 이번 달 새로 저장한 글 수 (collected_count 합)
    est_cost_usd: float                 # month_reads × 0.005 (추정)


class AdminXAccount(PublicXAccount):
    last_error_type: str | None         # 미해결 수집 오류 유형만 (message·stack 원문 X)
    last_error_at: datetime | None


class PublicXDashboard(BaseModel):
    month: str                          # 'YYYY-MM' (KST)
    month_reads: int                    # X 소스 전체 = x_budget.month_reads
    est_spent_usd: float                # = x_budget.spent_usd(month_reads). '추정'
    monthly_budget_usd: float | None    # 이 엔드포인트만 공개 허용 (비용 공개 결정). 미설정이면 None
    budget_used_pct: float | None
    budget_state: str                   # unset | ok | warn(≥80%) | over(≥100%, 수집 차단)
    cost_per_read_usd: float
    lookup_cost_usd: float              # 계정 추가 때 users/by 조회 1명당 비용
    lookup_cost_included: bool          # False: 위 조회 비용은 est_spent_usd 에 안 들어감
    worst_case_month_usd: float         # (active+검증 계정 수) × per_run_read_cap × 0.005 × 30 (하루 1회 가정)
    worst_case_per_account_usd: float   # 계정 1개가 늘 때 더해지는 최악 추정 (추가 확인창용)
    max_active_accounts: int            # 활성 X 계정 상한 = settings.X_MAX_ACTIVE_ACCOUNTS (화면 'N/30' 의 30. 5단계 공개 결정)
    accounts: list[PublicXAccount]


class AdminXDashboard(PublicXDashboard):
    accounts: list[AdminXAccount]


class PublicSourceCard(BaseModel):
    name: str
    enabled: bool
    last_job_status: str | None
    last_run_at: datetime | None        # 최신 scrape_job 시각 (성공·실패 무관)
    last_success_at: datetime | None    # completed 잡의 최신 finished_at
    collected_count: int                # raw_item 건수


class AdminSourceCard(PublicSourceCard):
    unresolved_scrape_errors: int       # 미해결 수집(scrape) 오류 건수만 (가공 오류 X)


class PublicSourcesDashboard(BaseModel):
    started_at: datetime                # 가동 시작 (첫 scrape_job.created_at, 없으면 프로세스 시작)
    sources: list[PublicSourceCard]


class AdminSourcesDashboard(PublicSourcesDashboard):
    sources: list[AdminSourceCard]


class PreviewItem(BaseModel):
    """로그인 전용. 원문 content·url·raw_data·event_data 통째는 없음. X 는 title = 원문 앞 80자."""
    raw_item_id: int
    title: str | None
    category: str | None
    start_at: str | None
    venue: str | None
    status: str | None
    collected_at: datetime | None


# --- 5-d KOPIS 검수 (로그인 전용, 화이트리스트) ---
# raw_data 는 아래 문자열 몇 개만 골라 냄. 예매처(booking_sites)·포스터·가격·URL 은 절대 안 나감.
class RuleVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")
    verdict: Literal["target_auto", "signal", "none"]   # can_auto_publish 결과를 화면용으로 묶은 값 (DB 저장 X)
    reasons: list[str]                  # auto_publish 사유 코드 (visit_not_y · artist_unmatched · vocaloid …)
    hard_excluded: bool                 # 보컬로이드 — 경고만, 승인은 막지 않음
    jpop_hint: bool


class ReviewItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int
    title: str
    cast: str | None                    # raw_data.cast 원문 텍스트
    cast_names: list[str]               # processed_item.keywords (출연진 분리)
    start_at: str | None                # event_data.start_at (ISO, KST)
    end_at: str | None
    ended: bool                         # 종료일(없으면 시작일)이 오늘(KST) 이전 → 승인 불가
    missing_dates: bool                 # event_data·start_at 없음 → 승인 불가 (편집은 범위 밖)
    venue: str | None
    area: str | None
    genre: str | None
    visit: str | None                   # 'Y' = 내한
    performance_status: str | None
    kopis_id: str | None                # raw_item.external_id (원본은 이 id 로 찾음. URL 은 내보내지 않음)
    artist_matched: bool
    confidence: float | None
    rule: RuleVerdict
    llm_suggestion: None = None         # 나중에 LLM 추천이 붙을 자리 (지금은 항상 null)
    created_at: datetime


class ReviewList(BaseModel):
    data: list[ReviewItem]
    meta: Page


class ReviewResult(BaseModel):
    id: int
    status: Literal["published", "rejected"]
