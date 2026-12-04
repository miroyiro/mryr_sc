"""tmdb·x 소스 config 에 배포 기본값 병합 (기존 키는 그대로)

- tmdb : batch_size 20
- x    : per_run_read_cap 20 · max_results 10 · max_pages 1 · store_media false
- 병합 = '기본값 || 기존 config' → 같은 키는 기존 값이 이김 (관리자가 이미 바꾼 값을 덮어쓰지 않음)
- enabled · auto_publish 는 건드리지 않음. monthly_budget_usd 는 여기 넣지 않음 (배포 때 DB 에서 직접 병합)
- downgrade: 이 migration 이 넣은 값과 '지금도 같은' 키만 뺀다 (그 뒤 관리자가 바꾼 값은 남김).
  한계: upgrade 전에 이미 같은 값으로 있던 키도 빠짐 (구분할 기록이 없음)

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-29
"""
import json

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

SCHEMA = "miroyiro_scrap"

DEFAULTS: dict[str, dict] = {
    "tmdb": {"batch_size": 20},
    "x": {"per_run_read_cap": 20, "max_results": 10, "max_pages": 1, "store_media": False},
}


def _lit(value) -> str:
    return "'" + json.dumps(value, ensure_ascii=False).replace("'", "''") + "'::jsonb"


def upgrade_sql() -> list[str]:
    # asyncpg 는 한 번에 SQL 1문장만 → 소스마다 1문장
    return [
        f"UPDATE {SCHEMA}.scrape_source SET config = {_lit(cfg)} || COALESCE(config, '{{}}'::jsonb) "
        f"WHERE name = '{name}'"
        for name, cfg in DEFAULTS.items()
    ]


def downgrade_sql() -> list[str]:
    return [
        f"UPDATE {SCHEMA}.scrape_source SET config = config - '{key}' "
        f"WHERE name = '{name}' AND config->'{key}' = {_lit(value)}"
        for name, cfg in DEFAULTS.items()
        for key, value in cfg.items()
    ]


def upgrade() -> None:
    for stmt in upgrade_sql():
        op.execute(stmt)


def downgrade() -> None:
    for stmt in downgrade_sql():
        op.execute(stmt)
