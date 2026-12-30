"""KOPIS 타겟 명단 규칙을 오프라인으로 돌려 보는 검증 도구.
DB·네트워크 접속 안 함. .env 값을 쓰거나 출력하지 않음 (import 체인에서 설정 객체가 만들어질 뿐 — pytest 와 같음).

  python -m scripts.check_kopis_targets --names                 # 명단 57명 정규화 키 · 짧은 키 · 충돌 리포트
  python -m scripts.check_kopis_targets --fixtures              # tests/fixtures/kopis_detail_*.xml 샘플에 규칙 적용
  python -m scripts.check_kopis_targets kopis_visit.csv         # CSV 에 규칙 적용 (일치 행만 출력)
  python -m scripts.check_kopis_targets kopis_visit.csv --all   # 신호·무신호 행까지 전부

CSV 형식 (UTF-8, 헤더 필수): mt20id, title, cast  — 그 밖의 열(visit, genre_name, start_date …)은 무시.
출력 = 'mt20id | kind | 일치 타겟 | 사유'. 자동 게시 여부의 마지막 조건(카탈로그 artist_id 확정)은 DB 가 필요해서 여기선 안 봄.
"""
import argparse
import csv
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

from src.services import kopis_rules

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
MATCH_KINDS = ("hard_exclude", "target_auto", "target_review")


def rows_from_csv(path: Path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = {"mt20id", "title", "cast"} - set(reader.fieldnames or [])
        if missing:
            sys.exit(f"CSV 헤더에 {sorted(missing)} 가 없음 (필요: mt20id,title,cast)")
        for r in reader:
            yield r["mt20id"], r["title"], r["cast"]


def rows_from_fixtures():
    for p in sorted(FIXTURES.glob("kopis_detail_*.xml")):
        db = ET.parse(p).getroot().find(".//db")
        if db is not None:
            yield db.findtext("mt20id"), db.findtext("prfnm"), db.findtext("prfcast")


def report_names(rules: kopis_rules.KopisRules) -> None:
    print(f"targets={len(rules.targets)} keys={len(rules.key_index)} "
          f"auto={sum(t.auto_publish for t in rules.targets)} review={sum(not t.auto_publish for t in rules.targets)} "
          f"exclude={len(rules.exclude_keys)} collisions=0 (있으면 로드 단계에서 에러)")
    for t in rules.targets:
        short = [k for k in t.keys if kopis_rules.is_short_key(k)]
        flag = "auto  " if t.auto_publish else "review"
        print(f"{flag} | {t.ja} | {' · '.join(t.keys)}"
              + (f" | 짧은 키: {', '.join(short)}" if short else "") + (f" | {t.memo}" if t.memo else ""))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("csv", nargs="?", type=Path)
    ap.add_argument("--fixtures", action="store_true", help="tests/fixtures 의 KOPIS 상세 샘플 사용")
    ap.add_argument("--names", action="store_true", help="명단 키 리포트만")
    ap.add_argument("--all", action="store_true", help="일치 안 한 행도 출력")
    args = ap.parse_args(argv)

    rules = kopis_rules.load_rules()
    if args.names:
        report_names(rules)
        return 0
    if args.csv:
        rows = rows_from_csv(args.csv)
    elif args.fixtures:
        rows = rows_from_fixtures()
    else:
        ap.error("CSV 경로, --fixtures, --names 중 하나가 필요함")

    kinds: Counter = Counter()
    for mt20id, title, cast in rows:
        d = kopis_rules.decide(title, cast, rules=rules)
        kinds[d.kind] += 1
        if args.all or d.kind in MATCH_KINDS:
            print(f"{mt20id} | {d.kind} | {', '.join(t.ja for t in d.targets) or '-'} | {', '.join(d.reasons) or '-'}")
    print("합계: " + ", ".join(f"{k}={n}" for k, n in sorted(kinds.items())) if kinds else "합계: 0행")
    return 0


if __name__ == "__main__":
    sys.exit(main())
