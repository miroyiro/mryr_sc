"""관리 GUI 테스트용 가짜 저장소 — AdminStore 와 같은 메서드를 메모리로. 실제 DB 없이 권한 로직만 검사."""
from datetime import UTC, datetime
from types import SimpleNamespace

from src.admin.security import hash_password

PASSWORD = "correct-horse-battery"   # 테스트 전용 값
_HASH = hash_password(PASSWORD)      # scrypt 는 느려서 모듈 로드 때 1번만


class FakeStore:
    def __init__(self):
        self.users: dict[str, SimpleNamespace] = {}
        self.sessions: dict[str, SimpleNamespace] = {}   # token_hash → 세션

    def add_user(self, username: str, role: str, *, active: bool = True) -> SimpleNamespace:
        u = SimpleNamespace(id=len(self.users) + 1, username=username, password_hash=_HASH,
                            role=role, is_active=active)
        self.users[username] = u
        return u

    async def get_user_by_username(self, username):
        return self.users.get(username)

    async def create_session(self, user_id, token_hash, csrf_token, expires_at, now):
        self.sessions[token_hash] = SimpleNamespace(admin_user_id=user_id, csrf_token=csrf_token,
                                                    expires_at=expires_at)

    async def get_session_user(self, token_hash, now):
        s = self.sessions.get(token_hash)
        if s is None or s.expires_at <= now:
            return None
        user = next(u for u in self.users.values() if u.id == s.admin_user_id)
        return (s, user) if user.is_active else None

    async def delete_session(self, token_hash):
        self.sessions.pop(token_hash, None)


# --- 읽기 데이터 (b) ---
# 금지 필드에는 전부 LEAK 표식을 심는다 → 응답 어디에든 'LEAK' 가 보이면 화이트리스트가 뚫린 것
LEAK = "LEAK-SENTINEL"
T0 = datetime(2026, 11, 26, 9, 0, tzinfo=UTC)


def _source(id_, name, **kw):
    return SimpleNamespace(
        id=id_, name=name, type="api", enabled=True, auto_publish=False, description="설명",
        base_url=f"http://10.0.0.5:9000/{LEAK}",
        config={"monthly_budget_usd": 5, "api_key": f"sk-{LEAK}", "internal_url": f"http://{LEAK}"}, **kw)


def _target(id_, source_id, ttype, value):
    return SimpleNamespace(
        id=id_, source_id=source_id, target_type=ttype, value=value, status="active", is_verified=False,
        x_user_id=f"{LEAK}-xid", crawl_interval_sec=3600, last_crawled_at=T0,
        last_seen_external_id=f"{LEAK}-ext", admin_note=f"메모 {LEAK}", verified_by=None, verified_at=None,
        created_at=T0, updated_at=T0)


def _job(id_, source_id):
    return SimpleNamespace(
        id=id_, source_id=source_id, status="failed", total_count=3, collected_count=2, duplicate_count=1,
        error_count=1, started_at=T0, finished_at=T0, created_at=T0,
        target=f"https://internal.example/{LEAK}", error_message=f"Traceback {LEAK} /srv/app/x.py key=sk-{LEAK}",
        raw_data={"content": LEAK})


class FakeReadStore(FakeStore):
    def __init__(self, *, empty: bool = False, fail: bool = False):
        super().__init__()
        self.fail = fail
        x, animate = _source(1, "x"), _source(2, "animate")
        self.source_by_id = {1: x, 2: animate}
        self.sources = [] if empty else [(animate, "completed"), (x, "failed")]
        self.counts = [] if empty else [("animate", 12), ("x", 0)]
        self.jobs = [] if empty else [(_job(10, 1), "x")]
        self.errors = [] if empty else [("http_429", 2)]
        self.target_rows = [] if empty else [
            (_target(1, 1, "x_account", "@miroyiro_official"), "x"),
            (_target(2, 2, "board", f"https://www.animate-onlineshop.co.kr/board?{LEAK}"), "animate"),
        ]

    def _check(self):
        if self.fail:
            raise RuntimeError(f"db down at /srv/app/secret.py password=hunter2 {LEAK}")

    async def first_job_at(self):
        self._check()
        return T0 if self.jobs else None

    async def sources_with_last_status(self):
        self._check()
        return self.sources

    async def collected_counts(self):
        self._check()
        return self.counts

    async def recent_jobs(self, limit=10):
        self._check()
        return self.jobs[:limit]

    async def error_type_counts(self):
        self._check()
        return self.errors

    async def targets(self, page, source_id, target_type=None):
        self._check()
        rows = [r for r in self.target_rows if (source_id is None or r[0].source_id == source_id)
                and (target_type is None or r[0].target_type == target_type)]
        return rows[page.offset: page.offset + page.limit], len(rows)

    async def target(self, target_id):
        self._check()
        return next((r for r in self.target_rows if r[0].id == target_id), None)

    # --- 쓰기 (c) ---
    async def target_with_source(self, target_id):
        self._check()
        row = next((r for r in self.target_rows if r[0].id == target_id), None)
        return (row[0], self.source_by_id[row[0].source_id]) if row else None

    async def set_note(self, target, note):
        target.admin_note = note

    async def mark_verified(self, target, *, user_id, at):
        target.is_verified, target.verified_by, target.verified_at = True, user_id, at


# --- 2단계 읽기 (X 대시보드 · 소스 카드 · 미리보기) ---
# 기존 FakeReadStore 데이터는 그대로 두고 (기존 테스트가 행 순서에 기댐) 하위 클래스에만 추가한다.
T_OLD = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
X_LONG = "가" * 79 + "나" + f"다 이 뒤는 화면에 나가면 안 됨 {LEAK} https://t.co/x"   # 81번째 글자부터 금지 내용


def _x_target(id_, value, *, status="active", verified=True, ttype="x_account", crawled=T0):
    t = _target(id_, 1, ttype, value)
    t.status, t.is_verified, t.last_crawled_at = status, verified, crawled
    t.verified_by, t.verified_at = (99, T0) if verified else (None, None)
    return t


def _last_job(status, at):
    return SimpleNamespace(status=status, started_at=at, finished_at=at, created_at=at,
                           error_message=f"Traceback {LEAK} key=sk-{LEAK}", target=f"https://{LEAK}")


def _raw(id_, source_id, *, title, content):
    return SimpleNamespace(id=id_, source_id=source_id, title=title, content=content,
                           url=f"https://internal.example/{LEAK}", raw_data={"secret": LEAK},
                           images=[f"https://{LEAK}"], author=f"author-{LEAK}", collected_at=T0)


def _processed(category, title, *, start_at=None, venue=None, status="pending"):
    return SimpleNamespace(category=category, title=title, status=status, keywords=[LEAK],
                           reject_reason=LEAK, summary=LEAK,
                           event_data={"start_at": start_at, "venue": venue, "source_url": f"https://{LEAK}"})


class FakeDashboardStore(FakeReadStore):
    """X 계정 4개(미검증·일시정지·오류·수집 중) + 키워드 1개 + 소스 카드 + 미리보기."""

    def __init__(self, *, x_budget=5, with_x=True):
        super().__init__()
        x = self.source_by_id[1]
        x.config = {**x.config, "monthly_budget_usd": x_budget}
        kopis, anissia, tmdb = _source(3, "kopis"), _source(4, "anissia"), _source(5, "tmdb")
        self.source_by_id.update({3: kopis, 4: anissia, 5: tmdb})
        if not with_x:
            del self.source_by_id[1]
        self.target_rows = [
            (_x_target(11, "pending_acc", verified=False, crawled=None), "x"),
            (_x_target(12, "paused_acc", status="paused"), "x"),
            (_x_target(13, "broken_acc"), "x"),
            (_x_target(14, "ANIPLUSTV"), "x"),
            (_x_target(15, f"팝업 {LEAK}", ttype="keyword"), "x"),
            (_target(2, 2, "board", f"https://www.animate-onlineshop.co.kr/board?{LEAK}"), "animate"),
        ]
        self.month_reads_total = 340                       # x_budget.month_reads 자리 (소스 전체)
        self.month_stats = {12: (40, 4), 13: (100, 0), 14: (200, 30), 15: (999, 9)}   # (읽음, 새로 수집)
        self.last_jobs = {12: _last_job("failed", T0), 13: _last_job("failed", T0), 14: _last_job("completed", T0),
                          15: _last_job("completed", T0)}
        self.last_errors = {13: ("http_429", T0), 12: ("parse_error", T_OLD)}
        self.summaries = [
            (kopis, _last_job("completed", T0), T0, 120, 0),
            (anissia, _last_job("failed", T0), T_OLD, 139, 2),
            (tmdb, None, None, 0, 0),
        ]
        self.previews = {
            1: [(_raw(101, 1, title=X_LONG.split()[0], content=X_LONG), None),
                (_raw(102, 1, title="짧은 글", content="짧은 글"), _processed("popup", "짧은 글"))],
            3: [(_raw(201, 3, title="내한 공연", content=f"{LEAK} 본문"),
                 _processed("concert", "내한 공연", start_at="2026-12-01T19:00:00+09:00", venue="KSPO DOME"))] * 7,
            5: [(_raw(301, 5, title="장송의 프리렌", content=None), None)],
        }

    async def source_by_name(self, name):
        self._check()
        return next((s for s in self.source_by_id.values() if s.name == name), None)

    async def source(self, source_id):
        self._check()
        return self.source_by_id.get(source_id)

    async def x_accounts(self, source_id):
        self._check()
        return [t for t, _ in self.target_rows if t.source_id == source_id and t.target_type == "x_account"]

    async def x_month_reads(self, source_id):
        self._check()
        return self.month_reads_total

    async def x_target_month_stats(self, source_id):
        self._check()
        return self.month_stats

    async def last_job_by_target(self, source_id):
        self._check()
        return self.last_jobs

    async def last_error_by_target(self, source_id):
        self._check()
        return self.last_errors

    async def source_summaries(self, names):
        self._check()
        return [row for row in self.summaries if row[0].name in names]

    async def preview(self, source_id, limit):
        self._check()
        return self.previews.get(source_id, [])[:limit]


# --- 3단계 쓰기 (X 계정 추가 · 일시정지/재개) ---
class FakeWriteStore(FakeDashboardStore):
    """FakeDashboardStore + 쓰기. uq_target(source_id, value) 는 대소문자 구분 → 정확히 같은 값만 DB 오류 흉내."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.created: list[SimpleNamespace] = []
        self.force_db_duplicate = False      # 앱 검사를 통과했는데 DB 유니크에 걸린 경우(경합) 흉내

    def add_x_accounts(self, n, *, status="active", prefix="acc"):
        start = max(t.id for t, _ in self.target_rows) + 1
        for i in range(n):
            self.target_rows.append((_x_target(start + i, f"{prefix}{i}", status=status), "x"))

    async def find_x_account_ci(self, source_id, handle):
        self._check()
        want = handle.lower()
        return next((t for t, _ in self.target_rows if t.source_id == source_id and t.target_type == "x_account"
                     and t.value.lstrip("@").lower() == want), None)

    async def active_x_account_count(self, source_id):
        self._check()
        return sum(1 for t, _ in self.target_rows if t.source_id == source_id
                   and t.target_type == "x_account" and t.status == "active")

    async def create_x_account(self, source_id, handle, x_user_id):
        from src.admin.store import DuplicateTarget
        self._check()
        if self.force_db_duplicate or any(t.source_id == source_id and t.value == handle for t, _ in self.target_rows):
            raise DuplicateTarget(handle)
        t = SimpleNamespace(
            id=max(t.id for t, _ in self.target_rows) + 1, source_id=source_id, target_type="x_account",
            value=handle, x_user_id=x_user_id, is_verified=False, status="active", crawl_interval_sec=3600,
            last_crawled_at=None, last_seen_external_id=None, admin_note=None, verified_by=None, verified_at=None,
            created_at=T0, updated_at=T0)
        self.target_rows.append((t, "x"))
        self.created.append(t)
        return t

    async def set_status(self, target, status):
        target.status = status


# --- 5-d KOPIS 검수 ---
def _review_raw(id_, source_id, *, visit="Y", cast="Ado", external_id=None):
    """금지 필드(예매처·포스터·가격·URL·회차 안내)에 LEAK·URL 을 심음 → 응답에 보이면 화이트리스트가 뚫린 것."""
    return SimpleNamespace(
        id=id_, source_id=source_id, external_id=external_id or f"PF{id_}", title=None,
        url=f"https://www.kopis.or.kr/{LEAK}", raw_data={
            "title": "원본 제목", "cast": cast, "visit": visit, "area": "서울특별시", "genre_name": "대중음악",
            "performance_status": "공연예정", "venue_id": f"FC-{LEAK}", "poster_url": f"https://poster/{LEAK}.jpg",
            "booking_sites": [{"name": f"예매처 {LEAK}", "url": f"https://ticket.example/{LEAK}"}],
            "ticket_price": f"전석 99,000원 {LEAK}", "schedule": f"토요일(18:00) {LEAK}",
            "first_registered_at": LEAK, "updated_at": LEAK})


def _review_item(id_, raw_id, *, title, start=None, end=None, artist_id=None, status="pending", no_event=False):
    ev = None if no_event else {
        "category": "jpop", "type": "concert", "title": title, "venue": "  KSPO DOME\t (올림픽홀) ",
        "start_at": start.isoformat() if start else None, "end_at": end.isoformat() if end else None,
        "is_all_day": True, "source": "kopis", "source_id": f"PF{raw_id}",
        "source_url": f"https://www.kopis.or.kr/{LEAK}"}
    return SimpleNamespace(
        id=id_, raw_item_id=raw_id, category="concert", title=title, summary=LEAK, keywords=["Ado"],
        event_data=ev, status=status, confidence=None, artist_id=artist_id, anime_id=None,
        reviewed_by=None, reviewed_at=None, reject_reason=None, published_event_id=None, created_at=T0)


class FakeReviewStore(FakeStore):
    """KOPIS pending 검수용. 날짜는 '오늘(KST)' 기준으로 만들어 테스트가 시간이 지나도 안 깨짐.

    publish 는 실제 publish_service 처럼: 잠금 → pending 확인(아니면 PublishConflict) → event_data 확인(PublishInvalid)
    → (주입한 실패가 있으면 그 예외, 상태는 pending 그대로) → published.
    """

    def __init__(self):
        super().__init__()
        import asyncio
        from datetime import timedelta

        from src.utils.time import KST, now_kst
        today = now_kst().replace(hour=0, minute=0, second=0, microsecond=0)
        day = timedelta(days=1)
        kopis, anissia, tmdb = (_source(3, "kopis", ), _source(4, "anissia"), _source(5, "tmdb"))
        kopis.auto_publish = anissia.auto_publish = True
        self.sources = {3: kopis, 4: anissia, 5: tmdb}
        future, past = today + 30 * day, today - 3 * day
        rows = [
            # (item, raw)
            (_review_item(101, 1, title="Ado WORLD TOUR", start=future, end=future + day, artist_id=7),
             _review_raw(1, 3)),                                            # target_auto
            (_review_item(102, 2, title="ヨルシカ LIVE", start=future), _review_raw(2, 3, cast="ヨルシカ")),  # signal
            (_review_item(103, 3, title="재즈 나잇", start=future), _review_raw(3, 3, visit="N", cast="Kim")),  # none
            (_review_item(104, 4, title="끝난 공연", start=past - day, end=past), _review_raw(4, 3)),
            (_review_item(105, 5, title="날짜 없는 공연", no_event=True), _review_raw(5, 3)),
            (_review_item(106, 6, title="初音ミク マジカルミライ", start=future), _review_raw(6, 3, cast="初音ミク")),
            (_review_item(107, 7, title="게시된 공연", start=future, status="published"), _review_raw(7, 3)),
            (_review_item(108, 8, title="반려된 공연", start=future, status="rejected"), _review_raw(8, 3)),
            (_review_item(109, 9, title="시작일만 지난 공연", start=past), _review_raw(9, 3)),
            (_review_item(110, 10, title="오늘 끝나는 공연", start=past, end=today.replace(hour=23, minute=59)),
             _review_raw(10, 3)),
            (_review_item(201, 21, title="애니 방영", start=future), _review_raw(21, 4)),    # anissia → 범위 밖
            (_review_item(301, 31, title="영화", start=future), _review_raw(31, 5)),         # tmdb → 범위 밖
        ]
        self.items = {i.id: i for i, _ in rows}
        self.raws = {r.id: r for _, r in rows}
        self.publish_errors: list[Exception] = []   # 다음 publish 호출들에서 차례로 던질 예외 (backend 실패 흉내)
        self.publish_calls = 0
        self.fail = False
        self._lock = asyncio.Lock()
        self._kst = KST

    def _check(self):
        if self.fail:
            raise RuntimeError(f"db down at /srv/app/secret.py password=hunter2 {LEAK}")

    def _row(self, item):
        raw = self.raws[item.raw_item_id]
        return item, raw, self.sources[raw.source_id]

    async def kopis_pending(self, page):
        self._check()
        rows = [self._row(i) for i in sorted(self.items.values(), key=lambda i: (i.created_at, i.id))
                if i.status == "pending" and self._row(i)[2].name == "kopis"]
        return rows[page.offset:page.offset + page.limit], len(rows)

    async def review_item(self, item_id):
        self._check()
        item = self.items.get(item_id)
        return self._row(item) if item else None

    async def publish(self, item_id):
        from src.services.publish_service import PublishConflict, PublishInvalid
        self._check()
        async with self._lock:
            import asyncio
            await asyncio.sleep(0)                 # 동시 요청이 실제로 겹치게
            item = self.items.get(item_id)
            if item is None:
                raise LookupError(item_id)
            if item.status != "pending":
                raise PublishConflict(f"{item_id} is {item.status}")
            if not item.event_data or not item.event_data.get("start_at"):
                raise PublishInvalid("event_data.start_at 없음")
            self.publish_calls += 1
            if self.publish_errors:
                raise self.publish_errors.pop(0)   # rollback 흉내: 상태는 pending 그대로
            item.status = "published"
            item.reviewed_by = None
            item.published_event_id = 9000 + item_id

    async def reject(self, item_id, reason):
        self._check()
        item = self.items.get(item_id)
        if item is None or item.status != "pending":
            return False
        item.status, item.reject_reason, item.reviewed_by = "rejected", reason, None
        return True
