"""KOPIS 내한 J-pop 타겟 명단 규칙 (kopis_rules) + process_service kopis 자동 게시 조건.

실패 케이스 먼저: 타겟 아님·무신호·일반어·부분 문자열·명단 오류·카탈로그 없음 → 자동 게시 0건, rejected 0건.
DB·네트워크 없음 (repository·publish 를 가짜로 바꿔 끼움).
"""
import asyncio
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.parsers.name_matcher import CatalogName, NameMatcher
from src.repositories import (
    error_repository, job_repository, processed_item_repository, raw_item_repository, source_repository,
)
from src.services import kopis_rules, process_service, publish_service
from src.services.auto_publish import RULES_PATH
from src.services.kopis_rules import build_rules, decide, load_rules, normalize_target

FIXTURES = Path(__file__).parent / "fixtures"
RULES = load_rules()


def _rules(*targets, exclude=()):
    return build_rules({"kopis_targets": list(targets), "kopis_exclude_names": list(exclude)})


def _t(ja, romaji, ko, auto=True):
    return {"ja": ja, "romaji": romaji, "ko": ko, "auto_publish": auto, "memo": ""}


# =====================================================================
# 1) 실패 케이스 — 순수 판정
# =====================================================================
@pytest.mark.parametrize("title, cast", [
    ("쏜애플 콘서트: 디오라마 [고양]", "윤성현, 홍동균, 방요셉"),          # 실제 픽스처 PF307349 (타겟 아님)
    ("Adore 크리스마스 콘서트", ""),                                      # 'Ado' 부분 문자열
    ("嵐山 紅葉コンサート", ""),                                           # '嵐' 부분 문자열
    ("Evening Jazz Night", "Evelyn"),                                     # 'Eve' 부분 문자열
    ("Official髭男dismトリビュートバンド", ""),                           # 공백 없이 붙음 → 단어 경계 아님
])
def test_not_exact_is_never_target(title, cast):
    d = decide(title, cast, rules=RULES)
    assert d.kind not in ("target_auto", "target_review"), d


def test_no_signal_is_none_not_rejected():
    d = decide("뮤즈세종 쇼케이스", "정화, 강한성", rules=RULES)
    assert d.kind == "none" and d.reasons == ("no_signal",)


@pytest.mark.parametrize("name", ["Ado", "Eve", "yama", "imase", "Aimer", "Perfume", "Spitz", "嵐", "B'z", "tuki.",
                                  "優里", "LiSA", "NiziU", "ZARD", "SMAP", "King Gnu", "JO1"])
def test_generic_or_unconfirmed_names_are_review_only(name):
    d = decide(f"{name} LIVE in Seoul", name, rules=RULES)
    assert d.kind == "target_review" and d.reasons == ("target_ambiguous",), d


def test_two_targets_is_review():
    d = decide("YOASOBI × ヨルシカ 합동 공연", "", rules=RULES)
    assert d.kind == "target_review" and d.reasons == ("multiple_targets",)
    assert {t.ja for t in d.targets} == {"YOASOBI", "ヨルシカ"}


@pytest.mark.parametrize("title", ["初音ミク マジカルミライ 2027 in Seoul", "VOCALOID × YOASOBI 스페셜"])
def test_vocaloid_is_hard_exclude_even_with_target(title):
    d = decide(title, "", rules=RULES)
    assert d.kind == "hard_exclude" and "vocaloid" in d.reasons


def test_exclude_name_is_hard_exclude():
    r = _rules(_t("YOASOBI", "YOASOBI", "요아소비"), exclude=["Tribute Band X"])
    d = decide("Tribute Band X 내한", "Tribute Band X", rules=r)
    assert d.kind == "hard_exclude" and d.reasons == ("excluded_name",)


# =====================================================================
# 2) 실패 케이스 — 명단 오류는 로드 실패 (fail-closed)
# =====================================================================
@pytest.mark.parametrize("data, msg", [
    ({"kopis_targets": [_t("B'z", "B'z", "비즈 공식", auto=False), _t("Bz", "BZ band", "비즈밴드", auto=False)]}, "충돌"),
    ({"kopis_targets": [_t("L'Arc〜en〜Ciel", "L'Arc-en-Ciel", "라르크"), _t("LArc en Ciel", "Larc Tribute", "라르크 트리뷰트")]}, "충돌"),
    ({"kopis_targets": [_t("Mr.Children", "Mr.Children", "미스터 칠드런"), _t("MR CHILDREN", "Mister Kids", "미스터 키즈")]}, "충돌"),
    ({"kopis_targets": [_t("YOASOBI", "", "요아소비")]}, "빈 값"),
    ({"kopis_targets": [_t("...", "!!!", "。")]}, "빈 별칭"),
    ({"kopis_targets": [_t("Ado", "Ado", "아도", auto=True)]}, "짧은 별칭"),
    ({"kopis_targets": [_t("YOASOBI", "YOASOBI", "요아소비")], "kopis_exclude_names": ["yoasobi"]}, "겹침"),
    ({"kopis_targets": [{"ja": "YOASOBI", "romaji": "YOASOBI", "ko": "요아소비", "auto_publish": "true"}]}, "true/false"),
])
def test_bad_rules_raise(data, msg):
    with pytest.raises(kopis_rules.RulesError, match=msg):
        build_rules(data)


# =====================================================================
# 3) 성공 케이스 — 3종 별칭 · 정규화 변형 · 출연진/제목
# =====================================================================
@pytest.mark.parametrize("cast", ["米津玄師", "Kenshi Yonezu", "요네즈 켄시"])
def test_three_aliases_each_match_same_target(cast):
    d = decide("내한공연", cast, rules=RULES)
    assert d.kind == "target_auto" and d.target.ja == "米津玄師"


@pytest.mark.parametrize("variant, expected", [
    ("ＹＯＡＳＯＢＩ", "YOASOBI"),                       # 전각
    ("yoasobi", "YOASOBI"),                              # 소문자
    ("Mr. Children", "Mr.Children"),
    ("MR.CHILDREN", "Mr.Children"),
    ("L'Arc-en-Ciel", "L'Arc〜en〜Ciel"),
    ("L’Arc〜en〜Ciel", "L'Arc〜en〜Ciel"),              # 둥근 따옴표
    ("BE FIRST", "BE:FIRST"),
    ("ずっと真夜中でいいのに", "ずっと真夜中でいいのに。"),
    ("ATARASHII GAKKO", "新しい学校のリーダーズ"),
    ("Back Number", "back number"),
    ("백 넘버", "back number"),
])
def test_normalization_variants(variant, expected):
    d = decide("", variant, rules=RULES)
    assert d.targets and d.targets[0].ja == expected, d


@pytest.mark.parametrize("variant", ["B'z", "Bz", "B’z", "Ｂ'ｚ"])
def test_bz_variants_match_but_review(variant):
    d = decide("", variant, rules=RULES)
    assert d.kind == "target_review" and d.target.ja == "B'z"


def test_wo_o_unified():
    assert normalize_target("ヲタク") == normalize_target("オタク")
    r = _rules(_t("ヲルシカ", "Worushika", "워루시카"))
    assert decide("", "オルシカ", rules=r).kind == "target_auto"


def test_title_word_boundary_match_when_cast_empty():
    # 실제 픽스처 PF302829 처럼 출연진이 비고 아티스트명이 제목에만 있는 경우
    d = decide("YOASOBI ASIA TOUR 2027 in Seoul", "", rules=RULES)
    assert d.kind == "target_auto" and d.target.ja == "YOASOBI"
    d = decide("2027 back number LIVE, Seoul", None, rules=RULES)
    assert d.kind == "target_auto" and d.target.ja == "back number"


@pytest.mark.parametrize("cast", ["YOASOBI(요아소비)", "요아소비 (YOASOBI)", "YOASOBI 등", "게스트, YOASOBI / 기타"])
def test_cast_parens_and_lists(cast):
    d = decide("내한", cast, rules=RULES)
    assert d.kind == "target_auto" and d.target.ja == "YOASOBI"


def test_signals_stay_signal():
    assert decide("ライブ", "", rules=RULES).reasons == ("kana",)
    assert "target_substring" in decide("YOASOBIトリビュート", "", rules=RULES).reasons
    assert decide("어떤 공연", "", rules=RULES, fuzzy_candidate=True).reasons == ("fuzzy_candidate",)


def test_real_fixture_yonezu():
    import xml.etree.ElementTree as ET
    db = ET.parse(FIXTURES / "kopis_detail_PF304185.xml").getroot().find(".//db")
    d = decide(db.findtext("prfnm"), db.findtext("prfcast"), rules=RULES)
    assert d.kind == "target_auto" and d.target.ja == "米津玄師"


# =====================================================================
# 4) 명단 파일 자체
# =====================================================================
def test_rules_file_has_57_targets_and_flags():
    data = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    rows = data["kopis_targets"]
    assert len(rows) == 57 and data["kopis_exclude_names"] == []
    assert all(r["ja"] and r["romaji"] and r["ko"] for r in rows)
    review = {r["ja"] for r in rows if not r["auto_publish"]}
    assert review == {"Ado", "Eve", "yama", "imase", "Aimer", "Perfume", "スピッツ", "嵐", "B'z", "tuki.",
                      "優里", "LiSA", "NiziU", "ZARD", "SMAP", "King Gnu", "JO1"}
    memo = {r["ja"]: r["memo"] for r in rows}
    for ja in ("優里", "LiSA", "NiziU", "ZARD", "SMAP", "King Gnu", "JO1"):
        assert memo[ja] == "기획팀 확인 필요"
    assert "미확인" in memo["yama"]
    assert len(RULES.targets) == 57      # 로드 성공 = 키 충돌·빈 키·짧은 키 auto 없음
    assert data["vocaloid_phrases"]       # 기존 키 유지


def test_every_short_key_is_review():
    for t in RULES.targets:
        if any(kopis_rules.is_short_key(k) for k in t.keys):
            assert t.auto_publish is False, t.ja


# =====================================================================
# 5) process_service: kopis 자동 게시 = target_auto AND artist_id 확정
# =====================================================================
class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def commit(self):
        pass

    def begin_nested(self):
        return FakeSession()


GATE_TODAY = date(2026, 12, 2)
_KEEP = object()


def _raw(i, title, cast, *, visit="Y", start="2027.01.14", end=_KEEP):
    rd = {"title": title, "cast": cast, "visit": visit, "start_date": start, "venue": "KSPO DOME",
          "end_date": "2027.01.15" if end is _KEEP else end}
    if rd["end_date"] is None:
        del rd["end_date"]
    return SimpleNamespace(id=i, title=title, external_id=f"PF{i:06d}", url=f"https://kopis.or.kr/x/{i}", raw_data=rd)


@pytest.fixture
def pipeline(monkeypatch):
    state = SimpleNamespace(published=[], values={}, errors=[], catalog=[], source=None, raws=[])

    async def create(session, *, scrape_job_id):
        state.pjob = SimpleNamespace(id=5, status=None, started_at=None, finished_at=None, total_count=0,
                                     processed_count=0, failed_count=0, error_message=None)
        return state.pjob

    async def get_job(session, job_id):
        return SimpleNamespace(id=job_id, source_id=1, target_id=None)

    async def get_source(session, sid):
        return state.source

    async def list_for_job(session, job_id, **kw):
        return state.raws

    async def get_matcher():
        return NameMatcher(state.catalog)

    async def upsert(session, *, raw_item_id, process_job_id, values):
        state.values[raw_item_id] = values
        return 1000 + raw_item_id

    async def record(session, **kw):
        state.errors.append(kw)

    async def publish(item_id, *, reviewed_by):
        state.published.append(item_id)

    def no_reject(*a, **kw):
        raise AssertionError("rejected 로 바꾸면 안 됨")

    monkeypatch.setattr(process_service, "SessionLocal", lambda: FakeSession())
    monkeypatch.setattr(process_service, "get_matcher", get_matcher)
    monkeypatch.setattr(process_service, "_kopis_today", lambda: GATE_TODAY)   # 게시 직전 종료일 기준일 고정
    monkeypatch.setattr(job_repository, "create_process_job", create)
    monkeypatch.setattr(job_repository, "get_scrape_job", get_job)
    monkeypatch.setattr(source_repository, "get", get_source)
    monkeypatch.setattr(raw_item_repository, "list_for_job", list_for_job)
    monkeypatch.setattr(processed_item_repository, "upsert_for_raw", upsert)
    monkeypatch.setattr(processed_item_repository, "mark_rejected", no_reject)
    monkeypatch.setattr(publish_service, "reject", no_reject)
    monkeypatch.setattr(publish_service, "publish", publish)
    monkeypatch.setattr(error_repository, "record", record)

    def run(raws, *, catalog=(), source="kopis", auto=True):
        state.raws, state.catalog = raws, list(catalog)
        state.source = SimpleNamespace(id=1, name=source, auto_publish=auto)
        asyncio.run(process_service.run_process_for_scrape_job(10))
        assert state.errors == [], state.errors
        return state
    return run


YONEZU = [CatalogName("artist", 7, "요네즈 켄시"), CatalogName("artist", 7, "米津玄師")]


def test_non_target_exact_catalog_name_is_not_auto_published(pipeline):
    # 예전 동작: 퍼지/카탈로그 후보만 있어도 자동 게시 → 이제 타겟 명단에 없으면 후보까지만
    s = pipeline([_raw(1, "쏜애플 콘서트", "쏜애플")], catalog=[CatalogName("artist", 99, "쏜애플")])
    assert s.published == []
    assert s.values[1]["artist_id"] == 99          # 후보로는 남김 (검수 화면에서 확인)


def test_no_signal_stays_pending(pipeline):
    s = pipeline([_raw(1, "뮤즈세종 쇼케이스", "정화, 강한성")], catalog=YONEZU)
    assert s.published == [] and 1 in s.values


def test_empty_catalog_means_zero_auto_publish(pipeline, caplog):
    caplog.set_level("INFO")
    s = pipeline([_raw(1, "요네즈 켄시 내한공연", "요네즈 켄시")], catalog=[])
    assert s.published == []
    assert "target_not_in_catalog" in caplog.text


def test_ambiguous_target_not_auto_even_in_catalog(pipeline):
    s = pipeline([_raw(1, "Ado WORLD TOUR in Seoul", "Ado")], catalog=[CatalogName("artist", 3, "Ado")])
    assert s.published == []


def test_vocaloid_target_stays_pending(pipeline, caplog):
    caplog.set_level("INFO")
    s = pipeline([_raw(1, "初音ミク × 요네즈 켄시", "요네즈 켄시")], catalog=YONEZU)
    assert s.published == [] and "hard_exclude" in caplog.text


def test_visit_not_y_target_not_published(pipeline):
    s = pipeline([_raw(1, "요네즈 켄시 공연", "요네즈 켄시", visit="N")], catalog=YONEZU)
    assert s.published == []


def test_source_auto_publish_off_blocks(pipeline):
    s = pipeline([_raw(1, "요네즈 켄시 내한공연", "요네즈 켄시")], catalog=YONEZU, auto=False)
    assert s.published == []


def test_catalog_two_ids_is_ambiguous(pipeline, caplog):
    caplog.set_level("INFO")
    cat = [CatalogName("artist", 7, "요네즈 켄시"), CatalogName("artist", 8, "Kenshi Yonezu")]
    s = pipeline([_raw(1, "요네즈 켄시 내한공연", "요네즈 켄시")], catalog=cat)
    assert s.published == [] and "target_catalog_ambiguous" in caplog.text


def test_broken_rules_means_zero_auto_publish(pipeline, monkeypatch):
    def broken():
        raise kopis_rules.RulesError("정규화 키 충돌")
    monkeypatch.setattr(kopis_rules, "load_rules", broken)
    s = pipeline([_raw(1, "요네즈 켄시 내한공연", "요네즈 켄시")], catalog=YONEZU)
    assert s.published == [] and 1 in s.values


def test_target_auto_with_catalog_is_published_with_confirmed_id(pipeline):
    s = pipeline([_raw(1, "요네즈 켄시 내한공연", "요네즈 켄시"),
                  _raw(2, "YOASOBI ASIA TOUR in Seoul", "")],       # 출연진 비고 제목만 (카탈로그에 없음)
                 catalog=YONEZU)
    assert s.published == [1001]
    assert s.values[1]["artist_id"] == 7 and s.values[1]["confidence"] == 1.0
    assert s.values[2]["artist_id"] is None


# =====================================================================
# 6) 다른 소스 동작 불변
# =====================================================================
def test_anissia_still_auto_publishes_on_anime_match(pipeline):
    raw = SimpleNamespace(id=1, title="장송의 프리렌", external_id="a1", url="https://anissia/1",
                          raw_data={"title_ko": "장송의 프리렌", "broadcast_date": "2026-10-03", "broadcast_time": "23:00"})
    s = pipeline([raw], catalog=[CatalogName("anime", 42, "장송의 프리렌")], source="anissia")
    assert s.values[1]["anime_id"] == 42
    assert s.published == [1001]


def test_non_kopis_never_calls_kopis_rules(pipeline, monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("kopis 외 소스에서 kopis 규칙을 부르면 안 됨")
    monkeypatch.setattr(kopis_rules, "load_rules", boom)
    monkeypatch.setattr(kopis_rules, "decide", boom)
    raw = SimpleNamespace(id=1, title="장송의 프리렌", external_id="a1", url="https://anissia/1",
                          raw_data={"title_ko": "장송의 프리렌", "broadcast_date": "2026-10-03", "broadcast_time": "23:00"})
    pipeline([raw], catalog=[CatalogName("anime", 42, "장송의 프리렌")], source="anissia")


# =====================================================================
# 7) 트리뷰트·커버·오마주 — 원 아티스트 이름이 있어도 자동 게시 X
# =====================================================================
COVER_TITLES = [
    "YOASOBI 트리뷰트 콘서트", "YOASOBI Tribute Night", "Tribute to YOASOBI",
    "YOASOBI 커버 밴드 라이브", "YOASOBI カバーライブ", "YOASOBI オマージュ",
    "요네즈 켄시 오마주 콘서트", "米津玄師・YOASOBIトリビュート", "YOASOBI COVER LIVE",
    "YOASOBI Hommage", "YOASOBI Homage Night", "요네즈 켄시 헌정 공연",
]


@pytest.mark.parametrize("title", COVER_TITLES)
def test_title_only_cover_is_review(title):
    d = decide(title, "", rules=RULES)
    assert d.kind == "target_review" and "tribute_or_cover" in d.reasons, d


def test_cast_match_with_cover_title_is_review():
    d = decide("요네즈 켄시 트리뷰트 콘서트", "요네즈 켄시", rules=RULES)
    assert d.kind == "target_review" and d.reasons == ("tribute_or_cover",)


def test_cover_word_inside_other_word_is_review_on_purpose():
    # 부분 포함이라 Discover 도 걸림 → pending 쪽으로만 틀림(안전). 의도된 동작으로 고정
    d = decide("Discover YOASOBI", "", rules=RULES)
    assert d.kind == "target_review" and d.reasons == ("tribute_or_cover",)


def test_cover_keeps_other_review_reasons():
    assert decide("Ado 커버 공연", "Ado", rules=RULES).reasons == ("target_ambiguous", "tribute_or_cover")
    assert decide("YOASOBI × ヨルシカ 트리뷰트", "", rules=RULES).reasons == ("multiple_targets", "tribute_or_cover")


def test_cover_without_target_is_not_target():
    assert decide("Jazz Cover Night", "", rules=RULES).kind in ("none", "signal")


def test_plain_title_only_still_auto():
    assert decide("YOASOBI ASIA TOUR in Seoul", "", rules=RULES).kind == "target_auto"


def test_cover_title_not_published_even_in_catalog(pipeline):
    s = pipeline([_raw(1, "요네즈 켄시 트리뷰트 콘서트", ""), _raw(2, "Tribute to 米津玄師", "")], catalog=YONEZU)
    assert s.published == []


@pytest.mark.parametrize("phrase", ["", "   ", "　"])
def test_empty_cover_phrase_raises(phrase):
    with pytest.raises(kopis_rules.RulesError, match="빈 구문"):
        build_rules({"kopis_targets": [], "kopis_cover_phrases": [phrase]})


def test_rules_file_cover_phrases():
    data = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    for p in ("트리뷰트", "Tribute", "トリビュート", "커버", "Cover", "カバー", "오마주", "Homage", "オマージュ", "헌정"):
        assert p in data["kopis_cover_phrases"]


# =====================================================================
# 8) 일본어 단어 경계 · PF302829 (제목에만 이름) 회귀 방지
# =====================================================================
@pytest.mark.parametrize("title", ["米津玄師ライブ2027", "ヨルシカの音楽会"])
def test_japanese_glued_title_is_signal_not_exact(title):
    d = decide(title, "", rules=RULES)
    assert d.kind == "signal" and "target_substring" in d.reasons


def test_japanese_bracket_or_dot_separates():
    assert decide("米津玄師「LOST CORNER」ツアー", "", rules=RULES).target.ja == "米津玄師"


def test_pf302829_none_because_not_in_list_but_title_boundary_works():
    import xml.etree.ElementTree as ET
    db = ET.parse(FIXTURES / "kopis_detail_PF302829.xml").getroot().find(".//db")
    title, cast = db.findtext("prfnm"), db.findtext("prfcast")
    assert (cast or "").strip() == ""
    assert decide(title, cast, rules=RULES).kind == "none"            # 명단에 없음 (버그 아님)
    hyp = _rules(_t("ナナヲアカリ", "NANAOAKARI", "나나오아카리"))
    assert decide(title, cast, rules=hyp).kind == "target_auto"      # 명단에 있으면 제목 경계로 일치



# =====================================================================
# ② 게시 직전 종료일 검사 (기준일 2026-12-02) — 실패 케이스 먼저
# =====================================================================
@pytest.mark.parametrize("start, end, reason", [
    ("2026.11.30", "2026.12.01", "ended"),            # 어제 종료
    ("2027.01.14", None, "end_date_invalid"),         # 종료일 없음
    ("2027.01.14", "2027-01-15", "end_date_invalid"), # 형식 이상
    ("2027.01.14", "미정", "end_date_invalid"),
])
def test_target_auto_not_published_when_ended_or_unknown(pipeline, caplog, start, end, reason):
    caplog.set_level("INFO")
    s = pipeline([_raw(1, "요네즈 켄시 내한공연", "요네즈 켄시", start=start, end=end)], catalog=YONEZU)
    assert s.published == [] and 1 in s.values          # pending 유지 (상태 변경 없음)
    assert reason in caplog.text and "pending" in caplog.text


@pytest.mark.parametrize("start, end", [
    ("2026.12.02", "2026.12.02"),     # 오늘 종료 → 게시
    ("2026.12.03", "2026.12.03"),     # 내일
    ("2026.10.01", "2027.03.31"),     # 진행중 장기
])
def test_target_auto_published_when_ongoing_or_upcoming(pipeline, start, end):
    s = pipeline([_raw(1, "요네즈 켄시 내한공연", "요네즈 켄시", start=start, end=end)], catalog=YONEZU)
    assert s.published == [1001]


def test_end_date_reason_pure():
    from src.services.kopis_rules import end_date_reason
    d = GATE_TODAY
    assert end_date_reason({"end_date": "2026.12.01"}, d) == "ended"
    assert end_date_reason({"end_date": "2026.12.02"}, d) is None
    assert end_date_reason({}, d) == "end_date_invalid"
    assert end_date_reason(None, d) == "end_date_invalid"


# =====================================================================
# 저장 필터 matched_targets (수집기가 저장 직전에 부름) — 명단 57명 이름 정확 일치만 저장
# =====================================================================
from src.services.kopis_rules import matched_targets  # noqa: E402


@pytest.mark.parametrize("title, cast, label", [
    ("요네즈 켄시 내한공연", "", "米津玄師"),                 # 제목 한국어
    ("2027 LIVE", "Kenshi Yonezu", "米津玄師"),              # 출연진 로마자
    ("콘서트", "게스트, 米津玄師 / 밴드", "米津玄師"),           # 출연진 일본어 나열
    ("YOASOBI(요아소비) ASIA TOUR", "", "YOASOBI"),
])
def test_save_filter_matches_target_names(title, cast, label):
    assert [t.label for t in matched_targets(title, cast, rules=RULES)] == [label]


@pytest.mark.parametrize("title, cast", [
    ("쏜애플 콘서트: 디오라마 [고양]", "윤성현, 홍동균, 방요셉"),   # 명단 밖
    ("Adore 크리스마스 콘서트", ""),                            # 'Ado' 부분 문자열
    ("米津玄師ライブ2027", ""),                                 # 일본어 붙은 제목 = 정확 일치 아님 → 저장 안 함
    ("", None),
    (None, None),
])
def test_save_filter_drops_non_target(title, cast):
    assert matched_targets(title, cast, rules=RULES) == ()


def test_save_filter_keeps_tribute_and_review_marks_reason():
    """트리뷰트·보컬로이드는 저장 필터가 아님: 저장되고, 가공 단계에서 검수 사유로 표시."""
    title = "요네즈 켄시 트리뷰트 콘서트"
    assert matched_targets(title, "", rules=RULES)
    d = decide(title, "", rules=RULES)
    assert d.kind == "target_review" and "tribute_or_cover" in d.reasons


def test_save_filter_keeps_vocaloid_with_target_and_marks_hard_exclude():
    title = "VOCALOID × YOASOBI 스페셜"
    assert matched_targets(title, "", rules=RULES)
    assert decide(title, "", rules=RULES).kind == "hard_exclude"


def test_save_filter_keeps_excluded_name_with_target():
    rules = _rules(_t("米津玄師", "Kenshi Yonezu", "요네즈 켄시"), exclude=["홍길동"])
    assert matched_targets("요네즈 켄시 콘서트", "홍길동", rules=rules)
    d = decide("요네즈 켄시 콘서트", "홍길동", rules=rules)
    assert d.kind == "hard_exclude" and "excluded_name" in d.reasons


def test_short_name_false_positive_lisa_ono_reproduced():
    """오탐 재현: 제목 '리사 오노'(小野リサ)의 단어 '리사' 가 LiSA 한국어 별칭과 정확 일치 → 저장된다.
    LiSA 는 auto_publish=false 라 target_review(target_ambiguous) → 자동 게시 없음, 사람이 승인 단계에서 거름."""
    title = "리사 오노 내한공연 Bossa Nova Night"
    assert [t.label for t in matched_targets(title, "", rules=RULES)] == ["LiSA"]
    d = decide(title, "", rules=RULES)
    assert d.kind == "target_review" and "target_ambiguous" in d.reasons


def test_short_name_in_cast_as_full_name_is_not_matched():
    """출연진은 이름 하나 전체로 비교 → '리사 오노' 는 '리사' 와 다름 (오탐은 제목 단어 구간에서만 생김)."""
    assert matched_targets("Bossa Nova Night", "리사 오노", rules=RULES) == ()


def test_lisa_ono_not_auto_published_even_in_catalog(pipeline):
    cat = [CatalogName("artist", 9, "LiSA")]
    s = pipeline([_raw(1, "리사 오노 내한공연", "")], catalog=cat)
    assert s.published == [] and 1 in s.values
