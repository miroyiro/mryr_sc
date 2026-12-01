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
FRONTEND_FILES = ("index.html", "app.js", "app.css")   # 정적 폴더의 다른 파일(이미지 등)은 보지 않음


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
    assert client.get("/status/static/app.js").status_code == 200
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
    ("/status", True), ("/status/", True), ("/status/api/me", True), ("/status/static/app.js", True),
    ("/statusx", False), ("/status-old", False), ("/admin", False), ("/admin/api/me", False),
    ("/health", False), ("/", False),
])
def test_is_ui_path(path, expected):
    """보안 헤더·500 고정 JSON 범위. /statusX 같은 다른 경로는 포함하지 않는다."""
    assert paths.is_ui_path(path) is expected


@pytest.mark.parametrize("name", FRONTEND_FILES)
def test_frontend_has_no_admin_path(name):
    assert "/admin" not in (STATIC / name).read_text(encoding="utf-8")


def test_index_assets_use_status_prefix():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert f'href="{paths.STATIC_PREFIX}/app.css"' in html
    assert f'src="{paths.STATIC_PREFIX}/app.js"' in html
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert f'fetch("{paths.API_PREFIX}"' in js


def test_frontend_references_are_absolute_status_paths():
    """4단계: / 에서도 같은 화면이 열린다 (Caddy rewrite, 주소창은 /). 상대경로면 / 기준으로 풀려 깨지므로
    index.html 의 href·src, app.css 의 url(), app.js 의 fetch( 첫 인자는 전부 /status/ 로 시작해야 한다."""
    import re
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    refs = re.findall(r'\b(?:href|src)\s*=\s*["\']([^"\']*)["\']', html)
    refs += re.findall(r'url\(\s*["\']?([^"\')]*)', css)
    fetches = re.findall(r'fetch\(\s*([^,)]*)', js)
    assert refs and fetches
    for ref in refs:
        assert ref.startswith(paths.UI_PREFIX + "/"), ref
    for arg in fetches:
        assert re.match(r'["\']' + re.escape(paths.UI_PREFIX + "/"), arg.strip()), arg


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
    assert client.get("/status/static/app.css").status_code == 200
    for name in ("app.css", "app.js", "index.html"):
        assert client.get(f"/static/{name}").status_code == 404
    images = sorted(p.name for p in STATIC.iterdir() if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".svg", ".webp"))
    for name in images[:1]:                             # 이미지가 있으면 하나만 확인 (없어도 통과)
        assert client.get(f"/status/static/{name}").status_code == 200
