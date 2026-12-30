"""0단계: 화면·정적·API 접두어 /admin → /status. 옛 /admin 은 앱에서 열리지 않음 (리다이렉트 없음).

실제 앱(src.main.app) + 가짜 저장소, DB 없음. 프록시(Caddy) 규칙은 test_deploy_config.py.
"""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.admin import paths
from src.admin.deps import get_store
from src.admin.security import login_limiter
from src.config.settings import settings
from src.main import app
from tests.admin_fake import PASSWORD, FakeReadStore

STATIC = Path(__file__).parent.parent / "src" / "admin" / "static"
# 5단계: css/·js/ 하위 폴더로 나뉨 → 텍스트 프런트 파일 전부 (이미지 등 다른 파일은 보지 않음)
FRONTEND_FILES = tuple(sorted(str(p.relative_to(STATIC)).replace("\\", "/")
                              for p in STATIC.rglob("*") if p.suffix in (".html", ".js", ".css")))
LOGO = "miroyiro-logo.jpg"


@pytest.fixture
def store():
    s = FakeReadStore()
    s.add_user("ed", "editor")
    return s


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_READ", True)
    login_limiter.reset()
    app.dependency_overrides[get_store] = lambda: store
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_prefix_constants():
    assert paths.UI_PREFIX == "/status"
    assert paths.STATIC_PREFIX == "/status/static"
    assert paths.API_PREFIX == "/status/api"
    assert paths.COOKIE_PATH == "/status"


def test_status_page_served_with_security_headers(client):
    r = client.get("/status")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert client.get("/status/static/js/app.js").status_code == 200
    assert client.get("/status/api/me").headers["cache-control"] == "no-store"


@pytest.mark.parametrize("method,path", [
    ("GET", "/admin"), ("GET", "/admin/"), ("GET", "/admin/static/app.js"),
    ("GET", "/admin/api/me"), ("GET", "/admin/api/dashboard"), ("POST", "/admin/api/login"),
])
def test_old_admin_paths_are_404(client, method, path):
    r = client.request(method, path, json={"username": "ed", "password": PASSWORD})
    assert r.status_code == 404


def test_cookie_path_is_status(client):
    r = client.post("/status/api/login", json={"username": "ed", "password": PASSWORD})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "path=/status" in cookie and "path=/admin" not in cookie
    out = client.post("/status/api/logout", headers={"X-CSRF-Token": r.json()["csrf_token"]})
    assert out.status_code == 204
    deleted = out.headers["set-cookie"].lower()
    assert "path=/status" in deleted and "path=/admin" not in deleted


@pytest.mark.parametrize("path,expected", [
    ("/status", True), ("/status/", True), ("/status/api/me", True), ("/status/static/js/app.js", True),
    ("/statusx", False), ("/status-old", False), ("/admin", False), ("/admin/api/me", False),
    ("/health", False), ("/", False),
])
def test_is_ui_path(path, expected):
    """보안 헤더·500 고정 JSON 범위. /statusX 같은 다른 경로는 포함하지 않는다."""
    assert paths.is_ui_path(path) is expected


@pytest.mark.parametrize("name", FRONTEND_FILES)
def test_frontend_has_no_admin_path(name):
    assert "/admin" not in (STATIC / name).read_text(encoding="utf-8")


def _read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


def _files(suffix: str) -> list[str]:
    return [n for n in FRONTEND_FILES if n.endswith(suffix)]


def test_index_assets_use_status_prefix():
    html = _read("index.html")
    assert f'href="{paths.STATIC_PREFIX}/css/tokens.css"' in html
    assert f'href="{paths.STATIC_PREFIX}/css/app.css"' in html
    assert f'<script type="module" src="{paths.STATIC_PREFIX}/js/app.js">' in html
    assert f'src="{paths.STATIC_PREFIX}/{LOGO}"' in html
    assert f'fetch("{paths.API_PREFIX}"' in _read("js/api.js")
    # fetch 는 api.js 한 곳에서만 (CSRF 헤더·401 처리 누락 방지)
    assert [n for n in _files(".js") if "fetch(" in _read(n)] == ["js/api.js"]


def test_frontend_references_are_absolute_status_paths():
    """4단계: / 에서도 같은 화면이 열린다 (Caddy rewrite, 주소창은 /). 상대경로면 / 기준으로 풀려 깨지므로
    HTML href·src, CSS url(), JS fetch(·import 경로는 전부 /status/ 로 시작해야 한다.
    예외: '#' 으로 시작하는 문서 안 앵커·해시 라우트(#/, #/login, #main) — 서버로 가는 요청이 아님."""
    import re
    refs, imports, fetches = [], [], []
    for name in _files(".html"):
        refs += [r for r in re.findall(r'\b(?:href|src)\s*=\s*["\']([^"\']*)["\']', _read(name)) if not r.startswith("#")]
    for name in _files(".css"):
        refs += re.findall(r'url\(\s*["\']?([^"\')]*)', _read(name))
    for name in _files(".js"):
        js = _read(name)
        fetches += re.findall(r'fetch\(\s*([^,)]*)', js)
        imports += re.findall(r'\bfrom\s+["\']([^"\']+)["\']', js)
        imports += re.findall(r'\bimport\s*\(\s*([^)]*)\)', js)
        imports += re.findall(r'^\s*import\s+["\']([^"\']+)["\']', js, re.M)
    assert refs and fetches and imports
    for ref in refs:
        assert ref.startswith(paths.UI_PREFIX + "/"), ref
    for arg in fetches:
        assert re.match(r'["\']' + re.escape(paths.UI_PREFIX + "/"), arg.strip()), arg
    for spec in imports:
        assert spec.strip("'\" ").startswith(paths.STATIC_PREFIX + "/js/"), spec


def test_logo_served_and_original_design_images_not_referenced(client):
    """로고는 ASCII 이름 복사본만 쓴다. 디자인 원본(image.jpg·한글 이름 PNG)은 어느 프런트 파일에도 안 나온다."""
    r = client.get(f"{paths.STATIC_PREFIX}/{LOGO}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    for name in FRONTEND_FILES:
        text = _read(name)
        assert "image.jpg" not in text and ".png" not in text, name


def test_rewritten_root_request_keeps_public_read_and_write_auth(client):
    """4단계: Caddy 가 / 와 /?x=1 을 /status, /status?x=1 로 rewrite 해서 넘긴다 (앱 코드는 그대로).
    rewrite 뒤에도 익명 읽기(PUBLIC_READ)는 되고 변경은 401 — 인증·CSRF 세부는 test_admin_auth.py."""
    for path in ("/status", "/status?x=1"):
        r = client.get(path)
        assert r.status_code == 200 and "text/html" in r.headers["content-type"], path
    assert client.get("/status/api/dashboard").status_code == 200
    assert client.patch("/status/api/targets/1/note", json={"note": "x"}).status_code == 401
    assert client.get("/").status_code == 404           # 앱 자체엔 / 라우트 없음 (/ 는 프록시 rewrite 로만)


def test_static_files_served_only_under_status_static(client):
    """5단계 전제: 정적 파일(로고·이미지 포함)은 /status/static/<파일명> 하나로만 서빙 → 프록시 허용 경로(/status/*) 안."""
    for name in ("css/app.css", "css/tokens.css", "js/app.js", LOGO):
        assert client.get(f"/status/static/{name}").status_code == 200, name
        assert client.get(f"/static/{name}").status_code == 404, name
    for old in ("app.js", "app.css"):                   # 5단계에서 css/·js/ 로 옮김 → 옛 경로는 없음
        assert client.get(f"/status/static/{old}").status_code == 404
