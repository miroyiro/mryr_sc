"""sc DB 에 이미 저장된 KOPIS 공연(raw_item)을 정답셋 확인용 CSV 로 출력 (KOPIS API 호출 없음).

  (미니PC, 이미지 재빌드 후)  docker compose exec -T sc python -m scripts.dump_kopis_visit > kopis_visit.csv
  (재빌드 전 임시)            docker compose exec -T sc python - < scripts/dump_kopis_visit.py > kopis_visit.csv
  (로컬 개발 DB)              python -m scripts.dump_kopis_visit --all --limit 50
  -T = TTY 끄기 → 줄바꿈이 CRLF 로 바뀌거나 색상 코드가 섞이지 않음.

출력: stdout, UTF-8 CSV, 헤더 고정 mt20id,title,cast,visit,genre_name,start_date,end_date (없는 값은 빈 칸). 진행 메시지는 stderr.
  --as-of YYYYMMDD: 종료일 ≥ 그날인 공연만 (진행중·진행예정). 종료일이 없거나 형식이 이상한 행은 남김(end_date 칸으로 구분)
  - 열은 화이트리스트만: url·poster_url·booking_sites(예매처 URL)·그 밖의 raw_data 필드는 절대 안 나감
  - 결과는 그대로 python -m scripts.check_kopis_targets kopis_visit.csv 에 넣을 수 있음
DB 쓰기 없음: 트랜잭션을 READ ONLY 로 연 뒤 SELECT 만 하고 rollback (commit 안 함).
"""
import argparse
import asyncio
import csv
import sys
from collections.abc import Iterable
from datetime import date, datetime
from typing import Any, TextIO

from sqlalchemy import select, text

from src.models import RawItem, ScrapeSource
from src.parsers.kopis_parser import parse_kopis_date

COLUMNS = ("mt20id", "title", "cast", "visit", "genre_name", "start_date", "end_date")
RAW_KEYS = ("cast", "visit", "genre_name", "start_date", "end_date")   # raw_data 에서 꺼내는 키 (kopis.parse_detail 결과)
SOURCE_NAME = "kopis"


def _cell(value: Any) -> str:
    return "" if value is None else str(value)


def to_row(external_id: str | None, title: str | None, raw_data: dict | None) -> dict[str, str]:
    """화이트리스트 열만. title 은 raw_item.title 이 없으면 raw_data.title."""
    rd = raw_data or {}
    row = {"mt20id": _cell(external_id or rd.get("mt20id")), "title": _cell(title or rd.get("title"))}
    row.update({k: _cell(rd.get(k)) for k in RAW_KEYS})
    return row


def select_rows(records: Iterable[tuple], *, visit: str | None, limit: int | None,
                as_of: date | None = None) -> list[dict[str, str]]:
    rows = [to_row(ext, title, rd) for ext, title, rd in records]
    if visit is not None:
        rows = [r for r in rows if r["visit"] == visit]
    if as_of is not None:   # 종료일 불명 행은 남김 (수집 규칙과 같음: 불명은 수집, 자동 게시만 막힘)
        rows = [r for r in rows if (end := parse_kopis_date(r["end_date"])) is None or end >= as_of]
    rows.sort(key=lambda r: (r["start_date"] or "9999", r["mt20id"]))   # '2027.01.14' 형식은 문자열 정렬 = 날짜 정렬
    return rows[:limit] if limit else rows


def write_csv(rows: list[dict[str, str]], out: TextIO, *, bom: bool = False) -> None:
    if bom:
        out.write("﻿")   # 엑셀에서 열 때 한글·일본어 깨짐 방지
    w = csv.DictWriter(out, fieldnames=COLUMNS, lineterminator="\n")
    w.writeheader()
    w.writerows(rows)


async def fetch_records(session) -> list[tuple]:
    """READ ONLY 트랜잭션에서 kopis raw_item 의 (external_id, title, raw_data) 만 SELECT."""
    await session.execute(text("SET TRANSACTION READ ONLY"))
    stmt = (
        select(RawItem.external_id, RawItem.title, RawItem.raw_data)
        .join(ScrapeSource, ScrapeSource.id == RawItem.source_id)
        .where(ScrapeSource.name == SOURCE_NAME)
        .order_by(RawItem.id)
    )
    return [tuple(r) for r in (await session.execute(stmt)).all()]


async def dump(session_factory, out: TextIO, *, visit: str | None, limit: int | None, bom: bool,
               as_of: date | None = None) -> int:
    async with session_factory() as session:
        try:
            records = await fetch_records(session)
        finally:
            await session.rollback()   # 쓰기 없음 — 열린 읽기 트랜잭션만 닫음
    rows = select_rows(records, visit=visit, limit=limit, as_of=as_of)
    write_csv(rows, out, bom=bom)
    print(f"kopis raw {len(records)}건 중 {len(rows)}건 출력", file=sys.stderr)
    return len(rows)


def _as_of(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"YYYYMMDD 형식이 아님: {value}") from exc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--visit", default="Y", help="visit 값 필터 (기본 Y). --all 이면 무시")
    ap.add_argument("--all", action="store_true", help="visit 필터 없이 전부")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--bom", action="store_true", help="UTF-8 BOM 추가 (엑셀용)")
    ap.add_argument("--as-of", type=_as_of, default=None, help="YYYYMMDD — 종료일 ≥ 이 날짜만 (종료일 불명은 포함)")
    args = ap.parse_args(argv)

    from src.config.database import SessionLocal, engine   # DB 연결은 실제 실행할 때만

    async def run():
        try:
            return await dump(SessionLocal, sys.stdout, visit=None if args.all else args.visit,
                              limit=args.limit, bom=args.bom, as_of=args.as_of)
        finally:
            await engine.dispose()

    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
