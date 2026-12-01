"""5단계 프런트 계약 — 파일만 읽는 정적 검사 (브라우저·서버 실행 X).

- 누출: 공개 대시보드 모듈(js/dashboard.js)은 로그인 응답에만 있는 필드 이름을 쓰지 않는다.
- 접근성: lang·h1·라벨·alt·button type·tabindex·live 영역·본문 바로가기·키보드로 못 여는 클릭 핸들러.
- 대비: css/tokens.css 의 글자/배경 쌍이 WCAG AA(4.5:1) 이상.
"""
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

from src.admin import schemas

STATIC = Path(__file__).parent.parent / "src" / "admin" / "static"
HTML = (STATIC / "index.html").read_text(encoding="utf-8")
TOKENS = (STATIC / "css" / "tokens.css").read_text(encoding="utf-8")


def _code(path: Path) -> str:
    """// 주석 제거 (문자열 안의 // 는 프런트 코드에 없음 → 외부 URL 금지 테스트가 보장)."""
    return "\n".join(line.split("//")[0] for line in path.read_text(encoding="utf-8").splitlines())


# ---------------------------------------------------------------- 누출
PAIRS = [
    (schemas.AdminXAccount, schemas.PublicXAccount), (schemas.AdminXDashboard, schemas.PublicXDashboard),
    (schemas.AdminSourceCard, schemas.PublicSourceCard), (schemas.AdminSourcesDashboard, schemas.PublicSourcesDashboard),
    (schemas.AdminDashboardOut, schemas.PublicDashboardOut), (schemas.AdminTargetOut, schemas.PublicTargetOut),
    (schemas.AdminSourceOut, schemas.PublicSourceOut),
]


def login_only_fields() -> set[str]:
    """Admin* 에만 있는 필드 − 어느 Public* 에든 있는 필드 (예: monthly_budget_usd 는 X 대시보드에서 공개)."""
    admin_only = set().union(*(set(a.model_fields) - set(p.model_fields) for a, p in PAIRS))
    public = set().union(*(set(p.model_fields) for _, p in PAIRS))
    return admin_only - public


def test_login_only_field_list_is_meaningful():
    fields = login_only_fields()
    assert {"last_error_type", "last_error_at", "unresolved_scrape_errors", "admin_note", "error_counts",
            "verified_by", "value"} <= fields
    assert "max_active_accounts" not in fields and "monthly_budget_usd" not in fields


def test_public_dashboard_module_uses_no_login_only_fields():
    code = _code(STATIC / "js" / "dashboard.js")
    used = sorted(f for f in login_only_fields() if re.search(r"\b" + re.escape(f) + r"\b", code))
    assert used == []


def test_public_dashboard_reads_max_active_accounts():
    """'N/30' 의 30 은 하드코딩이 아니라 공개 필드에서 (설정 변경을 화면이 따라감)."""
    code = _code(STATIC / "js" / "dashboard.js")
    assert "max_active_accounts" in code
    assert not re.search(r"\b30\b", code)


def test_state_chip_order_is_fixed():
    """상태 칩 순서: 일시정지 → 오류 → 검증 대기 → 수집 중 (HTML 요약 칩과 JS 정렬 순서 모두)."""
    order = ["paused", "error", "pending", "collecting"]
    assert re.findall(r'data-state="(\w+)"', HTML) == order
    code = _code(STATIC / "js" / "dashboard.js")
    assert 'STATE_ORDER = ["paused", "error", "pending", "collecting"]' in code


# ---------------------------------------------------------------- 접근성 (정적)
class _Scan(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags: list[tuple[str, dict]] = []
        self.label_for: set[str] = set()
        self.ids: set[str] = set()
        self.inside_label = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        a["_in_label"] = self.inside_label > 0
        self.tags.append((tag, a))
        if "id" in a:
            self.ids.add(a["id"])
        if tag == "label":
            self.inside_label += 1
            if a.get("for"):
                self.label_for.add(a["for"])

    def handle_endtag(self, tag):
        if tag == "label":
            self.inside_label -= 1


@pytest.fixture(scope="module")
def scan():
    s = _Scan()
    s.feed(HTML)
    return s


def test_html_lang_and_single_h1(scan):
    assert re.search(r'<html lang="ko">', HTML)
    assert sum(1 for t, _ in scan.tags if t == "h1") == 1


def test_form_controls_have_labels(scan):
    controls = [(t, a) for t, a in scan.tags if t in ("input", "textarea", "select") and a.get("type") != "hidden"]
    assert controls
    for t, a in controls:
        assert a["_in_label"] or a.get("id") in scan.label_for or a.get("aria-label"), (t, a)


def test_images_have_alt_and_buttons_have_type(scan):
    for t, a in scan.tags:
        if t == "img":
            assert a.get("alt"), a
        if t == "button":
            assert a.get("type") in ("button", "submit"), a


def test_no_positive_tabindex(scan):
    for _, a in scan.tags:
        if "tabindex" in a:
            assert int(a["tabindex"]) <= 0, a


def test_live_regions_and_skip_link(scan):
    assert any(a.get("aria-live") or a.get("role") in ("alert", "status") for _, a in scan.tags)
    skip = [a for t, a in scan.tags if t == "a" and "skip" in (a.get("class") or "")]
    assert skip and skip[0]["href"] == "#main" and "main" in scan.ids
    assert any(t == "main" and a.get("id") == "main" for t, a in scan.tags)


def test_sections_are_labelled(scan):
    for t, a in scan.tags:
        if t == "section":
            assert a.get("aria-labelledby") in scan.ids, a


def test_meter_has_accessible_name(scan):
    for t, a in scan.tags:
        if t in ("meter", "progress"):
            assert a.get("aria-label") or a.get("aria-labelledby"), a


def test_no_click_handlers_on_non_interactive_elements():
    """행·카드 클릭으로만 열리는 기능 금지 → 키보드로 못 씀. 클릭은 button·a 에만."""
    for p in (STATIC / "js").glob("*.js"):
        code = _code(p)
        assert not re.search(r'\b(?:tr|td|li|div|card|row)\.addEventListener\(\s*["\']click', code), p.name


# ---------------------------------------------------------------- 대비 (WCAG 2.x)
def _tokens() -> dict[str, str]:
    return dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})\s*;", TOKENS))


def _lum(hex_: str) -> float:
    def ch(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (int(hex_[i:i + 2], 16) / 255 for i in (1, 3, 5))
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


TEXT_PAIRS = [
    ("--fg", "--bg"), ("--fg", "--surface"), ("--muted", "--surface"), ("--muted", "--bg"),
    ("--on-brand", "--brand-strong"), ("--brand-strong", "--surface"), ("--brand-strong", "--bg"),
    ("--brand-strong", "--brand-tint"),
    ("--chip-paused-fg", "--chip-paused-bg"), ("--chip-error-fg", "--chip-error-bg"),
    ("--chip-pending-fg", "--chip-pending-bg"), ("--chip-collecting-fg", "--chip-collecting-bg"),
    ("--chip-error-fg", "--surface"), ("--chip-collecting-fg", "--surface"),
]


@pytest.mark.parametrize("fg,bg", TEXT_PAIRS)
def test_text_contrast_aa(fg, bg):
    t = _tokens()
    assert contrast(t[fg], t[bg]) >= 4.5, (fg, t[fg], bg, t[bg], round(contrast(t[fg], t[bg]), 2))


def test_brand_is_design_pink_and_not_used_for_small_text():
    """--brand(#fe4482) 는 흰 글자 대비 3.3:1 → 글자색(color:)·글자 배경에 쓰지 않는다 (테두리·장식만)."""
    assert _tokens()["--brand"].lower() == "#fe4482"
    css = (STATIC / "css" / "app.css").read_text(encoding="utf-8")
    assert not re.search(r"(?<![\w-])color:\s*var\(--brand\)", css)
    assert not re.search(r"background:\s*var\(--brand\)\s*;", css)


# ---------------------------------------------------------------- 5-b 로그인 폼 (정적)
def _by_id(scan, id_):
    found = [(t, a) for t, a in scan.tags if a.get("id") == id_]
    assert len(found) == 1, id_
    return found[0]


@pytest.mark.parametrize("id_,name,type_,autocomplete", [
    ("login-username", "username", "text", "username"),
    ("login-password", "password", "password", "current-password"),
])
def test_login_inputs_label_autocomplete_and_error_link(scan, id_, name, type_, autocomplete):
    """비밀번호 관리자가 채울 수 있게 autocomplete, 스크린리더가 오류를 입력칸과 함께 읽게 aria-describedby."""
    tag, a = _by_id(scan, id_)
    assert tag == "input" and a.get("name") == name and a.get("type") == type_
    assert a.get("autocomplete") == autocomplete
    assert id_ in scan.label_for                                   # <label for=...>
    assert a.get("required") is not None or "required" in a
    assert a.get("aria-describedby") == "login-msg"


def test_login_error_region_and_submit(scan):
    tag, a = _by_id(scan, "login-msg")
    assert a.get("role") == "alert"
    form_tags = [(t, x) for t, x in scan.tags if t == "button" and x.get("type") == "submit"]
    assert len(form_tags) == 1                                     # 제출 버튼은 로그인 폼 하나
    tag, back = _by_id(scan, "login-back")
    assert tag == "a" and back.get("href") == "#/" and "hidden" in back   # PUBLIC_READ=true 일 때만 JS 가 보임


def test_login_module_prevents_double_submit_and_uses_fixed_messages():
    code = _code(STATIC / "js" / "login.js")
    assert "submit.disabled = true" in code and 'setAttribute("aria-busy", "true")' in code
    assert "if (submitting) return" in code
    for status in ("401", "429"):
        assert re.search(r"\b" + status + r":\s*\"", code)
    assert "다시 로그인해 주세요" in code
    # 서버 응답 본문(detail·message)을 화면 문구로 쓰지 않는다
    assert ".detail" not in code and ".message" not in code and "statusText" not in code
    assert 'f.password.value = ""' in code


def test_login_return_target_is_whitelisted():
    """로그인 뒤 복귀는 알려진 라우트만 (#/ 또는 #/manage). 임의 해시·URL 로 보내지 않는다."""
    code = _code(STATIC / "js" / "app.js")
    assert "const safeReturn = (name) => (name in LOADERS ? name : \"\")" in code
    assert "location.href" not in code and "location.assign" not in code and "location.replace" not in code
