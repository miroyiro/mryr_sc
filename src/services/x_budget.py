"""X(유료 API) 월 예산 판정 — 이 파일 한 곳. 컬렉터(x.py)와 관리 화면 verify(admin/write_router.py)가 같이 쓴다.

- 예산 값: scrape_source(x).config.monthly_budget_usd. 0 초과의 유한한 숫자만 '설정됨' (없음·null·0·음수·문자열·bool 은 미설정)
- 사용량: 이번 달(KST 1일 0시~) X 잡의 total_count 합 = 읽은 트윗 수 (collect_service 가 len(items) 로 기록)
  × COST_PER_READ_USD ≥ 예산 이면 실행 전에 차단 (요청 0건)
- 알려진 한계: 실패한 잡은 total_count 가 0 으로 남아 그 잡이 읽은 건 합에 안 들어감 / 동시에 도는 X 잡끼리는 서로의 사용량을 못 봄
  (스케줄은 순서대로 실행 → 1회 상한 per_run_read_cap 만큼만 넘칠 수 있음)
"""
import math
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import ScrapeJob
from src.utils.time import KST, now_kst

COST_PER_READ_USD = 0.005     # 읽기 1건당 (X pay-per-use)
# users/by 핸들→id 조회 1명당 (관리 화면 X 계정 추가). 알려진 한계: 이 비용은 scrape_job.total_count 에
# 안 잡혀 month_reads·월 예산 합계에서 빠진다 → 하루 조회 횟수 상한(X_LOOKUP_DAILY_LIMIT)으로만 묶음
LOOKUP_COST_USD = 0.01


class XBudgetNotSet(Exception):
    """monthly_budget_usd 미설정(또는 0 이하·숫자 아님) — 과금 호출을 막는다."""


class XBudgetExceeded(Exception):
    """이번 달 예상 비용이 예산 이상(또는 사용량을 모름) — 과금 호출을 막는다."""


def parse_budget(value: Any) -> float | None:
    """0 초과 유한 숫자만 float 로, 나머지는 None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return float(value)


def budget_is_set(cfg: dict | None) -> bool:
    """관리 화면 verify 용: 소스 config 에 유효한 월 예산이 있나."""
    return parse_budget((cfg or {}).get("monthly_budget_usd")) is not None


def spent_usd(month_reads: int) -> float:
    return month_reads * COST_PER_READ_USD


def check(budget_value: Any, month_reads: int | None) -> None:
    """실행 전 판정. 통과하면 None, 막아야 하면 예외."""
    budget = parse_budget(budget_value)
    if budget is None:
        raise XBudgetNotSet("scrape_source.config.monthly_budget_usd 가 없거나 0 이하라 X 호출을 막음")
    if month_reads is None:
        raise XBudgetExceeded("이번 달 X 사용량을 불러오지 못해 X 호출을 막음")
    spent = spent_usd(month_reads)
    if spent >= budget:
        raise XBudgetExceeded(f"이번 달 X 예상 비용 ${spent:.3f} ≥ 예산 ${budget:.2f} ({month_reads}건 읽음)")


def month_start(now: datetime | None = None) -> datetime:
    now = (now or now_kst()).astimezone(KST)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def month_reads(session: AsyncSession, source_id: int, now: datetime | None = None) -> int:
    """이번 달(KST) 이 소스 잡의 total_count 합. (DB 없이 검증 못 한 쿼리)"""
    stmt = select(func.coalesce(func.sum(ScrapeJob.total_count), 0)).where(
        ScrapeJob.source_id == source_id, ScrapeJob.created_at >= month_start(now),
    )
    return int(await session.scalar(stmt) or 0)
