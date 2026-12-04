"""소스별 동기화 요청 body (api문서 수집/API·수집/스크래핑 행).
공통 규칙 'sync 는 202' 를 따라 바로 결과를 주지 않고 scrape_job 을 큐에 넣는다.
body 값은 scrape_job.target 에 JSON 문자열로 실려 컬렉터의 params 로 전달된다."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

Season = Literal["winter", "spring", "summer", "fall"]


class AnissiaSyncRequest(BaseModel):
    weeks: list[int] | None = Field(None, description="생략 시 0~8 전체")


class KopisSyncRequest(BaseModel):
    afterdate: str | None = Field(
        None, pattern=r"^\d{8}$",
        description="YYYYMMDD. KOPIS '수정일(updatedate) 이후 갱신분' 증분 필터 — 공연 기간 필터가 아님(기간은 period_from/period_to). "
                    "생략하면 스케줄·수동 모두 기준일−7일. 전체를 한 번 훑으려면 full=true")
    shcate: str | None = None
    # 조회 기간을 좁혀 백필을 나눠 돌릴 때 (실패해도 그 구간만 손실). 생략 시 기준일−30 ~ +365
    period_from: str | None = Field(None, pattern=r"^\d{8}$", description="YYYYMMDD")
    period_to: str | None = Field(None, pattern=r"^\d{8}$", description="YYYYMMDD")
    full: bool = Field(False, description="true 면 afterdate 를 보내지 않음(수정일 무관 전체 1회 조회). "
                                          "period_from/period_to 와 조합해 구간별로 돌림. afterdate 와 같이 줄 수 없음")

    @model_validator(mode="after")
    def _full_excludes_afterdate(self):
        if self.full and self.afterdate:
            raise ValueError("full=true 와 afterdate 는 같이 쓸 수 없음")
        return self

    @model_validator(mode="after")
    def _period_order(self):
        if self.period_from and self.period_to and self.period_from > self.period_to:
            raise ValueError("period_from 이 period_to 보다 늦음")
        for name in ("period_from", "period_to"):
            value = getattr(self, name)
            if value:
                try:
                    datetime.strptime(value, "%Y%m%d")
                except ValueError as exc:
                    raise ValueError(f"{name} 날짜가 아님: {value}") from exc
        return self


class SeasonSyncRequest(BaseModel):
    season: Season | None = None
    season_year: int | None = Field(None, ge=1990, le=2100)


class TmdbSyncRequest(BaseModel):
    """items 는 받지 않는다 (scrape_job.target 500자 제한) → 실행 시점에 최근 애니시아 작품으로 만듦."""
    limit: int | None = Field(None, ge=1, le=50, description="이번에 조회할 작품 수. 생략 시 config.batch_size")
    region: str | None = Field(None, pattern=r"^[A-Z]{2}$", description="watch/providers 지역. 생략 시 KR")


class SyncQueuedOut(BaseModel):
    source: str
    job_ids: list[int]
    status: str = "queued"
