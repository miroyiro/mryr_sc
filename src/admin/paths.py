"""수집 현황 화면의 URL 접두어 — 이 파일 한 곳에서만 정한다.

라우터(auth·read·write)·web.py(화면·정적·보안 헤더·500 고정)·쿠키 Path 가 전부 여기 값을 쓴다.
index.html·app.js 는 Python 값을 못 읽어서 같은 문자열을 직접 씀 → tests/test_status_paths.py 가 일치를 검사.
옛 /admin 은 어디에도 등록하지 않음 (앱 404, 리다이렉트 없음). 패키지 이름 src/admin 은 그대로.
"""
UI_PREFIX = "/status"                    # 화면
STATIC_PREFIX = f"{UI_PREFIX}/static"    # css·js·이미지
API_PREFIX = f"{UI_PREFIX}/api"          # JSON API
COOKIE_PATH = UI_PREFIX                  # 세션 쿠키는 이 경로 아래 요청에만 붙음 (/internal·/health 엔 X)


def is_ui_path(path: str) -> bool:
    """/status 또는 /status/… 만 True. /statusX 같은 다른 경로는 False."""
    return path == UI_PREFIX or path.startswith(UI_PREFIX + "/")
