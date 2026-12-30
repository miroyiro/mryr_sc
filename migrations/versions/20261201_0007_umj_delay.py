"""umj 소스 요청 간격 delay_ms 2000 → 5000 (데이터만, 스키마 변경 없음)

- 아티스트당 하루 1요청이라 간격을 늘려도 손해가 거의 없음 → 같은 호스트 연속 요청을 보수적으로.
  robots.txt Crawl-delay 가 더 크면 BaseScraper 가 그 값을 씀.
- 0003 시드 값(2000) 그대로일 때만 바꾼다 → 관리자가 이미 바꾼 값은 덮어쓰지 않음.
- downgrade: 이 migration 값(5000) 그대로일 때만 2000 으로 되돌림.
- enabled · 대상(scrape_target) · 스케줄은 건드리지 않음 (대상·스케줄은 API 로 등록).

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-01
"""
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

SCHEMA = "miroyiro_scrap"


def _set_delay(new: int, only_if: int) -> str:
    return (f"UPDATE {SCHEMA}.scrape_source SET config = jsonb_set(config, '{{delay_ms}}', '{new}'::jsonb) "
            f"WHERE name = 'umj' AND config->>'delay_ms' = '{only_if}'")


def upgrade_sql() -> list[str]:
    return [_set_delay(5000, only_if=2000)]


def downgrade_sql() -> list[str]:
    return [_set_delay(2000, only_if=5000)]


def upgrade() -> None:
    for stmt in upgrade_sql():
        op.execute(stmt)


def downgrade() -> None:
    for stmt in downgrade_sql():
        op.execute(stmt)
