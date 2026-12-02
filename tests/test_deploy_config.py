"""(d) 배포 설정 회귀 테스트 — 파일 내용만 검사 (docker·caddy 실행 X, 네트워크 X).

실제 프록시 동작(허용 200 / 차단 404)은 배포 후 curl 로 확인. 여기서는 '누가 실수로 규칙을 넓히는 것'만 막는다.
"""
import asyncio
import posixpath
import re
from pathlib import Path
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).parent.parent
CADDY = (ROOT / "Caddyfile").read_text(encoding="utf-8")
COMPOSE = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
ENV_EXAMPLE = (ROOT / ".env.example").read_text(encoding="utf-8")


def _code_lines(text: str) -> list[str]:
    """주석(#...) 과 빈 줄 제거."""
    return [ln.split("#")[0].strip() for ln in text.splitlines() if ln.split("#")[0].strip()]


def test_caddy_allows_only_root_status_and_health():
    """허용 = 정확히 / (@root, 원문 경로 비교) + @allowed(/status, /status/*, /health). 와일드카드(/*, /internal/* 등) 추가 시 깨진다."""
    matchers = sorted(ln for ln in _code_lines(CADDY) if ln.startswith("@"))
    assert matchers == ["@allowed path /status /status/* /health",
                        '@root expression {http.request.uri.path} == "/"']
    proxies = [ln for ln in _code_lines(CADDY) if ln.startswith("reverse_proxy")]
    assert proxies == ["reverse_proxy sc:8000"]          # 통과 경로는 한 곳뿐
    code = "\n".join(_code_lines(CADDY))
    assert re.search(r"handle @allowed\s*\{\s*reverse_proxy sc:8000\s*\}", code)
    assert re.search(r"handle\s*\{\s*respond 404\s*\}", code)   # 나머지 전부 404
    assert "internal" not in code and "/docs" not in code and "openapi" not in code
    assert "admin off" in code                             # Caddy 관리 API 끔 (전역 옵션, 경로 아님)


def test_caddy_rewrites_only_root_to_status():
    """/ 는 /status 로 내부 rewrite (주소창은 / 유지, 리다이렉트 아님). rewrite 는 이 한 줄뿐이고 handle 보다 앞."""
    code = _code_lines(CADDY)
    assert [ln for ln in code if "rewrite" in ln] == ["rewrite @root /status"]
    assert not any(ln.startswith(("redir", "uri ", "respond 30")) for ln in code)
    assert code.index("rewrite @root /status") < code.index("handle @allowed {")


# --- 우회 경로 회귀 -------------------------------------------------------------
# 아래 표의 '프록시' 열은 실제 caddy v2.11.9 (caddy:2-alpine) + 경로를 되돌려주는 가짜 upstream 에
# curl --path-as-is 로 보낸 결과 (4단계 작업 때 확인). 여기서는 Caddy 를 띄우지 않고 같은 규칙의 모델로 재현한다.
#   REWRITE  : 원문 경로가 정확히 / → /status 로 rewrite 되어 대시보드
#   PASS     : 허용 경로 그대로 통과
#   PROXY404 : 프록시에서 빈 404
#   APP404   : Caddy path 매처는 대소문자 무시 + 경로 정리 후 비교라 통과시키지만 원문 그대로 넘김 → 앱이 404
REWRITE, PASS, PROXY404, APP404 = "rewrite", "pass", "proxy404", "app404"
BYPASS = [
    ("/", REWRITE),
    ("/?x=1", REWRITE),
    ("/?", REWRITE),
    ("/status", PASS),
    ("/status/", PASS),
    ("/status/static/app.js", PASS),
    ("/health", PASS),
    ("//", PROXY404),
    ("/./", PROXY404),
    ("/%2e/", PROXY404),
    ("/%2E/", PROXY404),
    ("/%2f", PROXY404),
    ("/./status", APP404),
    ("/%2e/status", APP404),
    ("/%2fstatus", APP404),
    ("/%2Fstatus", APP404),
    ("/Status", APP404),
    ("/STATUS/api/me", APP404),
    ("/HEALTH", APP404),
    ("/%2fstatus/../internal/pipeline/sources", PROXY404),
    ("/status%2f..%2finternal/pipeline/sources", PROXY404),
    ("/status/../internal/pipeline/sources", PROXY404),
    ("/status/%2e%2e/internal/pipeline/sources", PROXY404),
    ("/status/%2E%2E/internal/pipeline/sources", PROXY404),
    ("/Status/../internal/x", PROXY404),
    ("//internal/pipeline/sources", PROXY404),
    ("/internal/pipeline/sources", PROXY404),
    ("/internal/", PROXY404),
    ("/admin", PROXY404),
    ("/admin/", PROXY404),
    ("/docs", PROXY404),
    ("/openapi.json", PROXY404),
    ("/index.html", PROXY404),
]


def _allowed_patterns() -> list[str]:
    line = next(ln for ln in _code_lines(CADDY) if ln.startswith("@allowed path "))
    return line.split()[2:]


def _caddy_clean(path: str) -> str:
    """Caddy path 매처가 비교에 쓰는 모양: 퍼센트 디코딩 → 중복 슬래시 합침 → 점 정리 (끝 슬래시 유지), 소문자."""
    p = re.sub(r"/+", "/", unquote(path))
    cleaned = posixpath.normpath(p)
    if p.endswith("/") and cleaned != "/":
        cleaned += "/"
    return cleaned.lower()


def _proxy(raw: str) -> tuple[str, str | None]:
    """(분류, 앱이 받는 원문 경로). Caddyfile 의 @root·@allowed 규칙 모델."""
    path, _, query = raw.partition("?")
    if unquote(path) == "/":                                # @root: {http.request.uri.path} == "/" (디코딩만, 정리 X)
        return REWRITE, "/status"
    cleaned = _caddy_clean(path)
    if any(cleaned.startswith(pat[:-1]) if pat.endswith("*") else cleaned == pat for pat in _allowed_patterns()):
        return (PASS if path == cleaned else APP404), path  # 원문 그대로 전달
    return PROXY404, None


@pytest.mark.parametrize("raw,expected", BYPASS)
def test_proxy_bypass_table(raw, expected):
    """정확히 / (쿼리 무관) 만 rewrite. 정리하면 / 가 되는 //·/./·/%2e/ 는 rewrite 되지 않고 404."""
    got, upstream = _proxy(raw)
    assert got == expected, (raw, got)
    if upstream is not None:                               # 넘어가는 건 정리 기준으로 /status 아래 또는 /health 뿐
        c = _caddy_clean(upstream)
        assert c in ("/status", "/health") or c.startswith("/status/"), (raw, upstream)


def _raw_get(path: str) -> int:
    """httpx 는 .. 를 미리 정리해 버려서 ASGI scope 를 직접 만든다 (uvicorn 처럼 path = 퍼센트 디코딩, 점 정리 안 함)."""
    from src.main import app
    sent = {}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            sent["status"] = msg["status"]

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
             "scheme": "http", "path": unquote(path), "raw_path": path.encode(), "root_path": "",
             "query_string": b"", "headers": [(b"host", b"testserver")],
             "client": ("127.0.0.1", 1), "server": ("testserver", 80)}
    asyncio.run(app(scope, receive, send))
    return sent["status"]


@pytest.mark.parametrize("path", [raw for raw, exp in BYPASS if exp == APP404] + [
    "/status/%2e%2e/internal/pipeline/sources", "/status/../internal/pipeline/sources",
    "//", "/./", "/%2e/",
])
def test_paths_reaching_app_raw_are_404(path):
    """프록시가 원문 그대로 넘기는 변형(대소문자·점·인코딩 슬래시)은 앱 라우팅에 안 걸린다.
    401(internal 키 검사)이 아니라 404 → internal 핸들러에 닿지 않았다는 뜻. 프록시 404 경로도 이중 확인."""
    assert _raw_get(path) == 404


def test_caddy_has_no_old_admin_path():
    """옛 /admin 경로는 주석까지 포함해 Caddyfile 어디에도 없다 → 프록시에서 respond 404."""
    assert "/admin" not in CADDY


def test_proxy_port_is_localhost_only_and_not_8080():
    assert '"127.0.0.1:${PROXY_PORT:-8088}:8080"' in COMPOSE


def test_sc_port_binding_unchanged_and_never_all_interfaces():
    assert '"${BIND_ADDR:-127.0.0.1}:8000:8000"' in COMPOSE
    assert "0.0.0.0:" not in "\n".join(_code_lines(COMPOSE))


def test_env_example_defaults_safe():
    lines = _code_lines(ENV_EXAMPLE)
    assert "PUBLIC_READ=false" in lines
    for key in ("COOKIE_SECURE=", "SESSION_TTL_HOURS=", "PROXY_PORT="):
        assert any(ln.startswith(key) for ln in lines)


def test_admin_cli_is_in_image_but_other_scripts_are_not():
    """docker compose exec sc python -m scripts.create_admin 이 되려면 COPY 와 .dockerignore 예외가 짝이어야 함."""
    dockerfile = _code_lines((ROOT / "Dockerfile").read_text(encoding="utf-8"))
    ignore = _code_lines((ROOT / ".dockerignore").read_text(encoding="utf-8"))
    allowed = ("create_admin.py", "dump_kopis_visit.py")
    for name in allowed:
        assert f"COPY --chown=app:app scripts/{name} ./scripts/{name}" in dockerfile
        assert ignore.index("scripts/*") < ignore.index(f"!scripts/{name}")   # 뒤의 ! 가 이김
    assert not any(ln.startswith("COPY") and ln.split()[-2] in ("scripts", "scripts/") for ln in dockerfile)
    # 이미지에 들어가는 scripts 는 이 둘뿐 (외부 사이트를 긁는 개발용 스크립트는 제외)
    copied = {ln.split()[-2].removeprefix("scripts/") for ln in dockerfile
              if ln.startswith("COPY") and ln.split()[-2].startswith("scripts/")}
    unignored = {ln.removeprefix("!scripts/") for ln in ignore if ln.startswith("!scripts/")}
    assert copied == unignored == set(allowed)
