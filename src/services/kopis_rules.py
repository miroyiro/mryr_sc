"""KOPIS 내한 J-pop 타겟 명단 규칙 (순수 함수 — DB·네트워크 안 씀). process_service 가 kopis 항목마다 부른다.

명단 원본: src/config/auto_publish_rules.json 의 kopis_targets (기획팀이 편집, 단일 원본). 바꾸면 서버 재시작 후 반영.

판정 (위에서부터 먼저 걸리는 것):
  hard_exclude  보컬로이드 구문 / 제외 명단 정확 일치 → pending + 사유 (rejected 로 바꾸지 않음, 표시·로그만)
  target_auto   타겟 정확 일치 + auto_publish=true → 자동 게시 후보 (artist_id 가 카탈로그에서 확정될 때만 실제 게시)
  target_review 타겟 정확 일치지만 auto_publish=false(일반어·짧은 이름·확인 필요) 또는 타겟 2명 이상
                또는 트리뷰트·커버·오마주 구문(kopis_cover_phrases, 부분 포함) → pending
  signal        가나·타겟 이름 부분 포함·퍼지 후보 → pending (퍼지는 후보까지만)
  none          신호 없음 → pending (rejected 아님)

정확 일치 = 이름 하나 전체가 키와 같을 때만:
  - 출연진: cast_names() 로 나눈 각 이름, 괄호 안팎은 따로 ('YOASOBI(요아소비)' → 2개)
  - 제목: 구분자·공백으로 나눈 토큰의 '연속 구간' (단어 경계). 'Adore'·'嵐山' 같은 부분 문자열은 일치 아님
    형태소 분석은 안 함 → 공백 없이 붙은 일본어('米津玄師ライブ')는 토큰 하나라 정확 일치가 아님(부분 포함 신호 → pending)
정규화(normalize_target): NFKC → casefold → ヲ→オ → 글자·숫자(유니코드 L·N)만 남김
  B'z→bz · Mr.Children→mrchildren · L'Arc〜en〜Ciel = L'Arc-en-Ciel → larcenciel
"""
import json
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from src.parsers.kopis_parser import cast_names, parse_kopis_date
from src.services.auto_publish import KANA_RE, RULES_PATH, is_vocaloid

Kind = Literal["hard_exclude", "target_auto", "target_review", "signal", "none"]

# 짧은 키 = 정확 일치여도 다른 말과 겹치기 쉬움 → 이런 별칭이 있는 타겟은 auto_publish=false 여야 함 (로드 시 검사)
SHORT_ASCII_MAX = 3      # ado · eve · bz · jo1
SHORT_OTHER_MAX = 2      # 嵐 · 優里 · 리사 · 이브
SUBSTRING_MIN = 4        # 제목·출연진 '부분 포함' 신호는 이 길이 이상 키만 (짧은 키는 잡음)
TITLE_SPAN_MAX = 6       # 제목 토큰 연속 구간 최대 길이 (가장 긴 별칭 'BUMP OF CHICKEN' 등 여유)

# 제목·출연진을 나누는 경계: 공백 + 흔한 나열·구분 기호 + 괄호
_SPLIT_RE = re.compile(r"[\s,，、/／|｜:：;；×&＆+＋・·\-–—~〜～「」『』【】\[\]()（）<>《》\"'“”‘’!！?？]+")
_PAREN_RE = re.compile(r"[()（）\[\]【】]")


class RulesError(ValueError):
    """명단이 잘못됨(충돌·빈 키·짧은 키 auto 등) → 자동 게시 0건 (fail-closed)."""


def normalize_target(text: str) -> str:
    t = unicodedata.normalize("NFKC", text).casefold().replace("ヲ", "オ")
    return "".join(c for c in t if unicodedata.category(c)[0] in "LN")


def _phrase_norm(text: str) -> str:
    """구문(트리뷰트·커버) 부분 포함 비교용: NFKC + casefold + 앞뒤 공백 정리 (기호는 남김, 보컬로이드와 같은 방식)."""
    return unicodedata.normalize("NFKC", text).casefold().strip()


def is_short_key(key: str) -> bool:
    return len(key) <= (SHORT_ASCII_MAX if key.isascii() else SHORT_OTHER_MAX)


@dataclass(frozen=True)
class Target:
    ja: str
    romaji: str
    ko: str
    auto_publish: bool
    memo: str
    keys: tuple[str, ...]          # 정규화한 별칭 (중복 제거)

    @property
    def label(self) -> str:
        return self.ja


@dataclass(frozen=True)
class KopisRules:
    targets: tuple[Target, ...]
    key_index: dict[str, Target]   # 정규화 키 → 타겟
    exclude_keys: frozenset[str]
    cover_phrases: tuple[str, ...] = ()   # NFKC·casefold 한 트리뷰트·커버 구문 (부분 포함)


@dataclass(frozen=True)
class KopisDecision:
    kind: Kind
    reasons: tuple[str, ...] = ()
    targets: tuple[Target, ...] = ()   # 정확 일치한 타겟 (target_* 일 때)

    @property
    def target(self) -> Target | None:
        return self.targets[0] if len(self.targets) == 1 else None


# ---------------------------------------------------------------- 로드·검사
def build_rules(data: dict[str, Any]) -> KopisRules:
    targets: list[Target] = []
    key_index: dict[str, Target] = {}
    for i, row in enumerate(data.get("kopis_targets") or []):
        names = [str(row.get(f) or "").strip() for f in ("ja", "romaji", "ko")]
        if not all(names):
            raise RulesError(f"kopis_targets[{i}]: ja·romaji·ko 중 빈 값")
        if not isinstance(row.get("auto_publish"), bool):
            raise RulesError(f"kopis_targets[{i}] {names[0]}: auto_publish 는 true/false")
        keys = tuple(dict.fromkeys(normalize_target(n) for n in names))
        if not all(keys):
            raise RulesError(f"kopis_targets[{i}] {names[0]}: 정규화하면 빈 별칭")
        t = Target(*names, auto_publish=row["auto_publish"], memo=str(row.get("memo") or ""), keys=keys)
        if t.auto_publish and any(is_short_key(k) for k in keys):
            raise RulesError(f"{t.label}: 짧은 별칭이 있어 auto_publish=false 여야 함")
        for k in keys:
            other = key_index.get(k)
            if other is not None and other is not t:
                raise RulesError(f"정규화 키 충돌 '{k}': {other.label} ↔ {t.label}")
            key_index[k] = t
        targets.append(t)

    exclude: set[str] = set()
    for name in data.get("kopis_exclude_names") or []:
        k = normalize_target(str(name))
        if not k:
            raise RulesError(f"kopis_exclude_names: 정규화하면 빈 이름 {name!r}")
        if k in key_index:
            raise RulesError(f"제외 명단 '{name}' 이 타겟 {key_index[k].label} 과 겹침")
        exclude.add(k)
    cover: list[str] = []
    for phrase in data.get("kopis_cover_phrases") or []:
        p = _phrase_norm(str(phrase))
        if not p:
            raise RulesError(f"kopis_cover_phrases: 빈 구문 {phrase!r}")
        cover.append(p)
    return KopisRules(targets=tuple(targets), key_index=key_index, exclude_keys=frozenset(exclude),
                      cover_phrases=tuple(dict.fromkeys(cover)))


@lru_cache(maxsize=1)
def load_rules(path: Path = RULES_PATH) -> KopisRules:
    return build_rules(json.loads(path.read_text(encoding="utf-8")))


# ---------------------------------------------------------------- 일치
def cast_entries(cast: str | None) -> list[str]:
    """출연진 이름들. 괄호 안팎을 따로: 'YOASOBI(요아소비)' → ['YOASOBI', '요아소비']."""
    out: list[str] = []
    for name in cast_names(cast):
        out.extend(p.strip() for p in _PAREN_RE.split(name) if p.strip())
    return out


def title_spans(title: str | None) -> list[str]:
    """제목 토큰의 연속 구간 (단어 경계 일치용). 'back number LIVE' → back, back number, back number LIVE, number …"""
    tokens = [t for t in _SPLIT_RE.split(title or "") if t]
    return [" ".join(tokens[i:j]) for i in range(len(tokens))
            for j in range(i + 1, min(i + TITLE_SPAN_MAX, len(tokens)) + 1)]


def _exact_keys(title: str | None, cast: str | None) -> list[str]:
    seen: dict[str, None] = {}
    for name in [*cast_entries(cast), *title_spans(title)]:
        k = normalize_target(name)
        if k:
            seen[k] = None
    return list(seen)


def matched_targets(title: str | None, cast: str | None, *, rules: KopisRules) -> tuple[Target, ...]:
    """제목·출연진에서 이름 전체가 정확히 일치한 타겟 (decide 와 같은 일치 규칙).
    KOPIS 수집기의 저장 필터: 1개 이상이면 저장. 보컬로이드·제외 명단·트리뷰트는 여기서 보지 않음
    (저장은 하고 가공 단계 decide 가 검수 사유로 표시). 짧은 이름 오탐(리사 오노 → LiSA)도 저장되며 사람이 승인 단계에서 거름."""
    return _match(_exact_keys(title, cast), rules)


def _match(keys: Iterable[str], rules: KopisRules) -> tuple[Target, ...]:
    return tuple(dict.fromkeys(rules.key_index[k] for k in keys if k in rules.key_index))


def decide(title: str | None, cast: str | None, *, rules: KopisRules, fuzzy_candidate: bool = False) -> KopisDecision:
    text = " ".join(filter(None, [title, cast]))
    keys = _exact_keys(title, cast)

    hard: list[str] = []
    if text and is_vocaloid(text):
        hard.append("vocaloid")
    if any(k in rules.exclude_keys for k in keys):
        hard.append("excluded_name")
    if hard:
        return KopisDecision("hard_exclude", tuple(hard))

    matched = _match(keys, rules)
    if matched:
        # 트리뷰트·커버 공연은 원 아티스트 이름이 들어가도 그 아티스트 공연이 아님 → 자동 게시 X (출연진 일치여도)
        cover = ("tribute_or_cover",) if any(p in _phrase_norm(text) for p in rules.cover_phrases) else ()
        if len(matched) > 1:
            return KopisDecision("target_review", ("multiple_targets", *cover), matched)
        if matched[0].auto_publish and not cover:
            return KopisDecision("target_auto", (), matched)
        why = () if matched[0].auto_publish else ("target_ambiguous",)
        return KopisDecision("target_review", (*why, *cover), matched)

    signals: list[str] = []
    if KANA_RE.search(unicodedata.normalize("NFKC", text)):
        signals.append("kana")
    norm_text = normalize_target(text)
    if norm_text and any(len(k) >= SUBSTRING_MIN and k in norm_text for k in rules.key_index):
        signals.append("target_substring")
    if fuzzy_candidate:
        signals.append("fuzzy_candidate")
    return KopisDecision("signal", tuple(signals)) if signals else KopisDecision("none", ("no_signal",))


# ---------------------------------------------------------------- 카탈로그(artist_id) 확정
def catalog_index(names: Iterable[Any]) -> dict[str, set[int]]:
    """backend 카탈로그 이름(CatalogName: kind·id·name) → 정규화 키별 artist id 집합."""
    index: dict[str, set[int]] = {}
    for n in names:
        if n.kind == "artist":
            k = normalize_target(n.name)
            if k:
                index.setdefault(k, set()).add(n.id)
    return index


def resolve_artist_id(target: Target, catalog: dict[str, set[int]]) -> tuple[int | None, str | None]:
    """타겟 별칭 3종 중 하나라도 카탈로그 이름과 정규화 후 완전 일치 → artist id 1개일 때만 확정.
    반환 (artist_id, 실패 사유). 0개 = target_not_in_catalog, 2개 이상 = target_catalog_ambiguous."""
    ids: set[int] = set()
    for k in target.keys:
        ids |= catalog.get(k, set())
    if len(ids) == 1:
        return next(iter(ids)), None
    return None, ("target_not_in_catalog" if not ids else "target_catalog_ambiguous")


# ---------------------------------------------------------------- 종료일 (게시 직전 검사)
def end_date_reason(raw_data: dict[str, Any] | None, today: date) -> str | None:
    """자동 게시 직전: 종료일이 없거나 형식 이상이면 'end_date_invalid', 지났으면 'ended', 괜찮으면 None.
    종료일 = KOPIS 상세 prfpdto ('YYYY.MM.DD'). 오늘 종료는 통과."""
    end = parse_kopis_date((raw_data or {}).get("end_date"))
    if end is None:
        return "end_date_invalid"
    return "ended" if end < today else None
