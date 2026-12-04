from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from src.models.enums import ScrapeJobStatus
from src.schemas.common import ORMModel

PARAMS_PREFIX = "params:"   # scrape_job.target 이 이걸로 시작하면 컬렉터 params(JSON). sync_service 도 이 값을 씀


class JobOut(ORMModel):
    id: int
    source_id: int
    target_id: int | None
    schedule_id: int | None
    retry_of: int | None
    target: str | None
    status: ScrapeJobStatus
    total_count: int
    collected_count: int
    duplicate_count: int
    error_count: int
    error_message: str | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime


class JobCreate(BaseModel):
    """POST /internal/pipeline/jobs — 수동 실행 (schedule_id = NULL).
    target_id 없으면 소스 전체. target 은 표시용 문자열(예: '@Aimer_and_staff')."""
    source_id: int
    target_id: int | None = None
    target: str | None = Field(None, max_length=500)

    @field_validator("target")
    @classmethod
    def _no_params_prefix(cls, v: str | None) -> str | None:
        """'params:' 로 시작하면 collect_service 가 컬렉터 params 로 해석함 → 수동 실행으로 임의 params 주입 금지.
        (sync_service 는 이 스키마를 거치지 않고 job_repository 로 직접 만들므로 영향 없음)"""
        if v is not None and v.startswith(PARAMS_PREFIX):
            raise ValueError(f"target 은 '{PARAMS_PREFIX}' 로 시작할 수 없음 (소스별 /internal/*/sync 를 쓸 것)")
        return v


class StatsToday(BaseModel):
    scraped: int
    new: int
    duplicate: int
    processed: int
    failed: int


class StatsOut(BaseModel):
    today: StatsToday
