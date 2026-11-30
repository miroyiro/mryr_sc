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
    """허용 매처는 정확히 이 목록. / 외 와일드카드(/*, /internal/* 등)를 넣으면 깨진다."""
    matchers = sorted(ln for ln in _code_lines(CADDY) if ln.startswith("@"))
    assert matchers == ["@allowed path / /status /status/* /health", "@root path /"]
    proxies = [ln for ln in _code_lines(CADDY) if ln.startswith("reverse_proxy")]
    assert proxies == ["reverse_proxy sc:8000"]          # 통과 경로는 한 곳뿐
    code = "\n".join(_code_lines(CADDY))
    assert re.search(r"handle\s*\{\s*respond 404\s*\}", code)   # 나머지 전부 404
    assert "internal" not in code and "/docs" not in code and "openapi" not in code
    assert "admin off" in code                             # Caddy 관리 API 끔 (전역 옵션, 경로 아님)


def test_caddy_rewrites_only_root_to_status():
    """/ 는 /status 로 내부 rewrite (주소창은 / 유지, 리다이렉트 아님). rewrite 는 이 한 줄뿐."""
    code = _code_lines(CADDY)
    assert [ln for ln in code if "rewrite" in ln] == ["rewrite @root /status"]
    assert not any(ln.startswith(("redir", "uri ")) for ln in code)


# --- 우회 경로 회귀 -------------------------------------------------------------
# Caddy 실행 없이 볼 수 있는 것만: (1) 허용 목록 모델 (2) 프록시를 통과할 수도 있는 경로가 앱에서 404 인지.
# 실제 '빈 404'(본문 0바이트)는 배포 후 curl --path-as-is 로 확인 (보고서 명령).
BYPASS = [
    "//internal/pipeline/sources",
    "/status/../internal/pipeline/sources",
    "/status/%2e%2e/internal/pipeline/sources",
    "/status/%2E%2E/internal/pipeline/sources",
    "/openapi.json",
    "/docs",
    "/internal/pipeline/sources",
    "/admin",
]


def _allowed_patterns() -> list[str]:
    line = next(ln for ln in _code_lines(CADDY) if ln.startswith("@allowed path "))
    return line.split()[2:]


def _proxy_forwards(path: str) -> bool:
    """Caddy path 매처 근사: 정확히 같거나, '/x/*' 면 '/x/' 로 시작. 대소문자·디코딩·정리 차이는 아래에서 둘 다 검사."""
    p = path.lower()
    return any(p.startswith(pat[:-1]) if pat.endswith("*") else p == pat for pat in _allowed_patterns())


def _forms(path: str) -> set[str]:
    """프록시가 볼 수 있는 경로 모양: 원문 / 퍼센트 디코딩 / 점 정리·중복 슬래시 합침."""
    decoded = unquote(path)
    out = {path, decoded}
    for p in (path, decoded):
        cleaned = posixpath.normpath(p)
        out.add("/" + cleaned.lstrip("/") if cleaned != "." else "/")
    return out


@pytest.mark.parametrize("path", BYPASS)
def test_bypass_never_forwards_outside_status(path):
    """어떤 해석으로 봐도 프록시가 넘기는 건 /status 아래뿐. /internal·/openapi·/docs·/admin 으로는 안 넘어간다."""
    for form in _forms(path):
        if _proxy_forwards(form):
            assert form == "/" or form == "/status" or form.lower().startswith("/status/"), (path, form)
    cleaned = {f for f in _forms(path) if ".." not in f and "%" not in f and "//" not in f}
    assert not any(_proxy_forwards(f) for f in cleaned)      # 정리된 경로 기준으로는 전부 차단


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


@pytest.mark.parametrize("path", [p for p in BYPASS if p.lower().startswith("/status/")])
def test_bypass_forwarded_under_status_is_404_in_app(path):
    """프록시가 원문 그대로 /status/* 로 보고 넘겨도 앱은 /internal 로 라우팅하지 않는다.
    401(internal 키 검사)이 아니라 404 → internal 핸들러에 닿지 않았다는 뜻."""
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
    assert "COPY --chown=app:app scripts/create_admin.py ./scripts/create_admin.py" in dockerfile
    assert not any(ln.startswith("COPY") and ln.split()[-2] in ("scripts", "scripts/") for ln in dockerfile)
    assert ignore.index("scripts/*") < ignore.index("!scripts/create_admin.py")   # 뒤의 ! 가 이김
