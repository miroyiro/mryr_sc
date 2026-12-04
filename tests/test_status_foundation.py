"""1단계 기반: 설정 기본값 · users/by 조회 비용 상수 · 일일 조회 한도(DailyLimiter) · 스케줄러 가드.

DB·네트워크 없음. run_schedule 은 SessionLocal·저장소 함수를 monkeypatch 해서 '잡을 만드는지'만 본다.
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from src.admin.security import DailyLimiter
from src.config.settings import Settings
from src.repositories import target_repository
from src.scheduler import jobs
from src.services import x_budget
from src.utils.time import KST


# --- 설정 · 상수 ---
def test_settings_defaults():
    s = Settings(_env_file=None)
    assert s.X_MAX_ACTIVE_ACCOUNTS == 30
    assert s.X_LOOKUP_DAILY_LIMIT == 10


def test_lookup_cost_constant():
    assert x_budget.LOOKUP_COST_USD == 0.01


# --- DailyLimiter (KST 날짜별) ---
class Clock:
    def __init__(self, at: datetime):
        self.at = at

    def __call__(self) -> datetime:
        return self.at


def test_daily_limiter_allows_up_to_limit_then_blocks():
    lim = DailyLimiter(lambda: 10, clock=Clock(datetime(2026, 12, 1, 9, 0, tzinfo=KST)))
    assert [lim.try_take() for _ in range(10)] == [True] * 10
    assert lim.try_take() is False
    assert lim.try_take() is False          # 막힌 시도는 카운트를 더 올리지 않아도 계속 막힘


def test_daily_limiter_resets_at_kst_midnight():
    clock = Clock(datetime(2026, 12, 1, 23, 59, tzinfo=KST))
    lim = DailyLimiter(lambda: 2, clock=clock)
    assert lim.try_take() and lim.try_take() and not lim.try_take()
    clock.at = datetime(2026, 12, 2, 0, 0, tzinfo=KST)
    assert lim.try_take() is True


def test_daily_limiter_uses_kst_not_utc():
    """UTC 15:00 = KST 다음날 00:00 → 새 날로 본다."""
    from datetime import UTC
    clock = Clock(datetime(2026, 12, 1, 14, 59, tzinfo=UTC))   # KST 12/1 23:59
    lim = DailyLimiter(lambda: 1, clock=clock)
    assert lim.try_take() and not lim.try_take()
    clock.at = clock.at + timedelta(minutes=1)                  # KST 12/2 00:00
    assert lim.try_take() is True


def test_daily_limiter_reads_limit_each_time():
    limit = {"n": 1}
    lim = DailyLimiter(lambda: limit["n"], clock=Clock(datetime(2026, 12, 1, tzinfo=KST)))
    assert lim.try_take() and not lim.try_take()
    limit["n"] = 2                                              # 설정을 바꾸면 바로 반영
    assert lim.try_take() and not lim.try_take()


def test_daily_limiter_zero_blocks_everything():
    lim = DailyLimiter(lambda: 0, clock=Clock(datetime(2026, 12, 1, tzinfo=KST)))
    assert lim.try_take() is False


# --- 스케줄러 가드 ---
@pytest.mark.parametrize("verified,status,expected", [
    (True, "active", True), (True, "paused", False), (True, "broken", False), (False, "active", False),
])
def test_is_collectable(verified, status, expected):
    t = SimpleNamespace(is_verified=verified, status=status)
    assert target_repository.is_collectable(t) is expected


def test_is_collectable_none():
    assert target_repository.is_collectable(None) is False


@pytest.fixture
def sched(monkeypatch):
    """run_schedule 의 DB 접근을 전부 가짜로. created = 만들어진 잡, ran = 실행된 잡 id."""
    state = SimpleNamespace(created=[], ran=[], marked=0, target=None, collectable=[])
    schedule = SimpleNamespace(id=7, enabled=True, source_id=1, target_id=None)
    source = SimpleNamespace(id=1, enabled=True)
    state.schedule = schedule

    @asynccontextmanager
    async def fake_session():
        async def commit():
            return None
        yield SimpleNamespace(commit=commit)

    async def get_schedule(session, sid):
        return schedule

    async def get_source(session, sid):
        return source

    async def get_target(session, tid):
        return state.target

    async def list_collectable(session, source_id):
        return state.collectable

    async def create_job(session, **kw):
        state.created.append(kw)
        return SimpleNamespace(id=100 + len(state.created))

    async def mark_run(session, s, **kw):
        state.marked += 1

    async def run_job(job_id):
        state.ran.append(job_id)

    monkeypatch.setattr(jobs, "SessionLocal", fake_session)
    monkeypatch.setattr(jobs.schedule_repository, "get", get_schedule)
    monkeypatch.setattr(jobs.source_repository, "get", get_source)
    monkeypatch.setattr(jobs.target_repository, "get", get_target)
    monkeypatch.setattr(jobs.target_repository, "list_collectable", list_collectable)
    monkeypatch.setattr(jobs.job_repository, "create_scrape_job", create_job)
    monkeypatch.setattr(jobs.schedule_repository, "mark_run", mark_run)
    monkeypatch.setattr(jobs, "run_scrape_job", run_job)
    return state


def _target(**kw):
    return SimpleNamespace(**{"id": 5, "value": "aniplustv", "is_verified": True, "status": "active", **kw})


@pytest.mark.parametrize("target", [
    _target(status="paused"), _target(status="broken"), _target(is_verified=False), None,
])
def test_dedicated_schedule_skips_non_collectable_target(sched, target):
    """대상 지정 스케줄이라도 일시정지·오류·미검증·삭제된 대상이면 잡을 만들지 않는다."""
    sched.schedule.target_id = 5
    sched.target = target
    asyncio.run(jobs.run_schedule(7))
    assert sched.created == [] and sched.ran == []
    assert sched.marked == 1                     # 실행 기록은 남김 (다음 주기에 다시 판단)


def test_dedicated_schedule_runs_collectable_target(sched):
    sched.schedule.target_id = 5
    sched.target = _target()
    asyncio.run(jobs.run_schedule(7))
    assert [c["target_id"] for c in sched.created] == [5] and sched.ran == [101]


def test_source_wide_schedule_unchanged(sched):
    """target_id 없는 스케줄: 기존대로 list_collectable 결과 전부 (없으면 대상 없이 1번)."""
    sched.collectable = [_target(id=1), _target(id=2)]
    asyncio.run(jobs.run_schedule(7))
    assert [c["target_id"] for c in sched.created] == [1, 2]

    sched.created.clear()
    sched.collectable = []
    asyncio.run(jobs.run_schedule(7))
    assert [c["target_id"] for c in sched.created] == [None]
