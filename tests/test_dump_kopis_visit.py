"""scripts/dump_kopis_visit.py — DB 없음(가짜 세션). 읽기 전용 · 화이트리스트 열 · check_kopis_targets 와 호환."""
import asyncio
import csv
import io

from scripts import check_kopis_targets
from datetime import date

import pytest

from scripts.dump_kopis_visit import COLUMNS, dump, main, select_rows, to_row, write_csv

LEAKY = {
    "mt20id": "PF1", "title": "rd title", "cast": "요네즈 켄시", "visit": "Y", "genre_name": "대중음악",
    "start_date": "2027.01.14", "end_date": "2027.01.17",
    "poster_url": "http://www.kopis.or.kr/upload/x.gif",
    "booking_sites": [{"name": "예매처", "url": "https://tickets.example/booking?service=FAKEKEY"}],
    "url": "http://internal.local:8080/x", "note": "service=FAKEKEY",
}


class FakeSession:
    def __init__(self, rows):
        self.rows, self.statements, self.commits, self.rollbacks = rows, [], 0, 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, stmt):
        self.statements.append(str(stmt))
        rows = self.rows
        return type("R", (), {"all": lambda _self: rows})()

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def _dump(rows, **kw):
    session = FakeSession(rows)
    out = io.StringIO()
    n = asyncio.run(dump(lambda: session, out, visit=kw.get("visit", "Y"), limit=kw.get("limit"), bom=kw.get("bom", False)))
    return session, out.getvalue(), n


# ---------- 실패 케이스 먼저: 쓰기 · 누출 ----------
def test_read_only_transaction_and_no_writes():
    session, _, _ = _dump([("PF1", "t", {"visit": "Y"})])
    assert session.statements[0] == "SET TRANSACTION READ ONLY"
    assert session.statements[1].lstrip().upper().startswith("SELECT")
    assert len(session.statements) == 2
    assert not any(w in s.upper() for s in session.statements for w in ("INSERT", "UPDATE", "DELETE"))
    assert session.commits == 0 and session.rollbacks == 1


def test_select_only_whitelisted_columns_and_kopis_source():
    session, _, _ = _dump([])
    sql = session.statements[1]
    assert "raw_item.external_id" in sql and "raw_item.title" in sql and "raw_item.raw_data" in sql
    assert "raw_item.url" not in sql and "raw_item.content" not in sql and "raw_item.images" not in sql
    assert "scrape_source.name" in sql


def test_no_url_or_key_leaks_into_csv():
    _, out, n = _dump([("PF1", None, LEAKY)])
    assert n == 1
    assert "http" not in out and "service=" not in out and "FAKEKEY" not in out and "internal" not in out
    header, row = list(csv.reader(io.StringIO(out)))
    assert tuple(header) == COLUMNS
    assert row == ["PF1", "rd title", "요네즈 켄시", "Y", "대중음악", "2027.01.14", "2027.01.17"]


def test_missing_values_are_empty():
    assert to_row("PF9", None, None) == {c: ("PF9" if c == "mt20id" else "") for c in COLUMNS}
    assert to_row("PF9", "raw title", {"title": "rd title"})["title"] == "raw title"   # raw_item.title 우선


def test_tricky_text_round_trips():
    title = 'A, "B"\nC — 米津玄師'
    _, out, _ = _dump([("PF1", title, {"visit": "Y", "cast": "x, y"})])
    rows = list(csv.DictReader(io.StringIO(out)))
    assert rows[0]["title"] == title and rows[0]["cast"] == "x, y"


# ---------- 필터 · 정렬 · 옵션 ----------
def test_visit_filter_limit_and_sort():
    recs = [("PF3", "c", {"visit": "Y", "start_date": "2027.03.01"}),
            ("PF1", "a", {"visit": "N", "start_date": "2027.01.01"}),
            ("PF2", "b", {"visit": "Y", "start_date": "2027.02.01"}),
            ("PF4", "d", {"visit": "Y"})]                                   # 시작일 없음 → 맨 뒤
    assert [r["mt20id"] for r in select_rows(recs, visit="Y", limit=None)] == ["PF2", "PF3", "PF4"]
    assert [r["mt20id"] for r in select_rows(recs, visit=None, limit=2)] == ["PF1", "PF2"]


def test_bom_option():
    out = io.StringIO()
    write_csv([], out, bom=True)
    assert out.getvalue().startswith("﻿mt20id,")


def test_output_feeds_check_kopis_targets(tmp_path, capsys):
    _, out, _ = _dump([("PF304185", "요네즈 켄시 내한공연", {"visit": "Y", "cast": "요네즈 켄시"}),
                       ("PF302829", "NANAOAKARI, ALL EYES in Seoul", {"visit": "Y", "cast": ""})])
    path = tmp_path / "kopis_visit.csv"
    path.write_text(out, encoding="utf-8")
    assert check_kopis_targets.main([str(path)]) == 0
    printed = capsys.readouterr().out
    assert "PF304185 | target_auto | 米津玄師" in printed and "PF302829" not in printed   # 일치 행만


# ---------- 종료일 열 · --as-of (진행중·진행예정만) ----------
AS_OF = date(2026, 12, 2)
DATED = [("PF_Y", "어제 종료", {"visit": "Y", "end_date": "2026.12.01"}),
         ("PF_T", "오늘 종료", {"visit": "Y", "end_date": "2026.12.02"}),
         ("PF_F", "내일 시작", {"visit": "Y", "start_date": "2026.12.03", "end_date": "2026.12.03"}),
         ("PF_L", "장기 공연", {"visit": "Y", "start_date": "2026.10.01", "end_date": "2027.03.31"}),
         ("PF_N", "종료일 없음", {"visit": "Y"}),
         ("PF_B", "형식 이상", {"visit": "Y", "end_date": "2026-12-05"})]


def test_as_of_drops_only_ended_rows():
    ids = {r["mt20id"] for r in select_rows(DATED, visit="Y", limit=None, as_of=AS_OF)}
    assert ids == {"PF_T", "PF_F", "PF_L", "PF_N", "PF_B"}          # 어제 종료만 빠짐, 불명은 남김


def test_no_as_of_keeps_everything():
    assert len(select_rows(DATED, visit="Y", limit=None)) == len(DATED)


def test_end_date_column_written():
    _, out, _ = _dump([("PF1", "t", {"visit": "Y", "end_date": "2027.01.17"})])
    assert list(csv.DictReader(io.StringIO(out)))[0]["end_date"] == "2027.01.17"


@pytest.mark.parametrize("bad", ["2026-12-02", "20261340", "x"])
def test_as_of_argument_must_be_yyyymmdd(bad):
    with pytest.raises(SystemExit):
        main(["--as-of", bad])
