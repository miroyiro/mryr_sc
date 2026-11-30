"""/status/api 쓰기 — 메모(editor 이상) · X 대상 verify(admin) · X 계정 추가(admin) · 일시정지/재개(admin).

삭제·키워드 추가·예산 설정은 만들지 않음 (일시정지가 '삭제' 역할. 나머지는 기존 /internal API 로).
권한은 EditorDep/AdminDep 가 세션(401) → CSRF(403) → 역할(403) 순서로 검사. PUBLIC_READ·화면 버튼 숨김과 무관하게 서버가 막음.
새 쓰기(POST·PATCH /targets)의 오류 본문은 {"detail": {"code", "message"}} — 화면은 code 로 고정 문구를 고름.
"""
import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from src.admin.deps import AdminDep, EditorDep, Principal, StoreDep, utcnow
from src.admin.paths import API_PREFIX
from src.admin.read_router import to_admin_target
from src.admin.schemas import AdminTargetOut
from src.admin.security import lookup_limiter
from src.admin.store import DuplicateTarget
from src.collectors.api.x import XCollector, XUserNotFound
from src.collectors.base_api_collector import ApiError
from src.config.settings import settings
from src.services import x_budget
# 예산 '설정됨' 판정은 X 컬렉터와 같은 함수 (0 초과 유한 숫자만). 이 모듈에서 import 하던 코드·테스트 호환용으로 이름 유지
from src.services.x_budget import budget_is_set

router = APIRouter(prefix=f"{API_PREFIX}/targets", tags=["admin:write"])
log = logging.getLogger("miroyiro-scrap.admin")   # web.py 와 같은 로거. 감사 로그 = INFO 한 줄

HANDLE_RE = re.compile(r"[A-Za-z0-9_]{1,15}")     # fullmatch 로만 씀 ($ 는 끝 줄바꿈을 통과시킴)
ALLOWED_STATUS = ("active", "paused")

# 검사 → INSERT 사이 경합 막기. uq_target(source_id, value) 은 대소문자를 구분해서 'ABC'·'abc' 동시 추가를 못 막고,
# 상한(활성 계정 수)도 동시 요청이면 둘 다 통과할 수 있음 → 이 프로세스 안에서는 한 번에 하나씩.
# 한계: workers=1 전제. 프로세스가 여럿이거나 /internal API 로 동시에 넣으면 이 잠금 밖 (그때는 DB 유니크만 남음)
_x_write_lock = asyncio.Lock()


class NoteIn(BaseModel):
    admin_note: str | None = Field(None, max_length=500)   # DB VARCHAR(500) 와 같은 한도 → DB 오류 대신 422


class TargetCreateIn(BaseModel):
    target_type: str = Field(max_length=20)
    value: str = Field(max_length=100)       # 형식(핸들 정규식)은 핸들러에서 검사 → 422 대신 400 + code


class TargetStatusIn(BaseModel):
    status: Any = None                       # 값 검사는 핸들러에서 (문자열이 아니어도 400 invalid_status)


def _err(code: int, err: str, message: str) -> HTTPException:
    return HTTPException(code, {"code": err, "message": message})


async def _load(store, target_id: int):
    found = await store.target_with_source(target_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "target not found")
    return found


@router.patch("/{target_id}/note", response_model=AdminTargetOut)
async def set_note(target_id: int, body: NoteIn, _: EditorDep, store: StoreDep):
    target, source = await _load(store, target_id)
    note = (body.admin_note or "").strip() or None      # 빈 문자열 = 메모 지움
    await store.set_note(target, note)
    return to_admin_target(target, source.name)


@router.post("/{target_id}/verify", response_model=AdminTargetOut)
async def verify(target_id: int, who: AdminDep, store: StoreDep):
    """X 대상 검증 → 스케줄러가 수집 시작. X API 는 유료라 소스 월 예산이 없으면 거부(409)."""
    target, source = await _load(store, target_id)
    if target.target_type != "x_account":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "only x_account targets can be verified here")
    if not budget_is_set(source.config):
        raise HTTPException(status.HTTP_409_CONFLICT, "monthly_budget_usd is not set for this source")
    await store.mark_verified(target, user_id=who.user_id, at=utcnow())
    return to_admin_target(target, source.name)


# ---------------------------------------------------------------- X 계정 추가
XLookup = Callable[[Any, str], Awaitable[str]]


async def _x_lookup(source, handle: str) -> str:
    """실제 users/by 조회 (1회, 재시도 없음). 테스트는 get_x_lookup 을 가짜 transport 로 바꿔 끼움."""
    collector = XCollector(source)
    try:
        return await collector.lookup_user(handle)
    finally:
        await collector.aclose()


def get_x_lookup() -> XLookup:
    return _x_lookup


def _audit(action: str, who: Principal, handle: Any, *, result: str, code: str | None = None,
           target_id: int | None = None) -> None:
    """누가·무엇을 한 줄. handle 은 %r 로 → 입력의 줄바꿈·제어문자가 가짜 로그 줄을 못 만듦. 토큰·x_user_id 는 안 남김."""
    log.info("status-write action=%s by=%s handle=%r target_id=%s result=%s%s",
             action, who.username, handle, target_id, result, f" code={code}" if code else "")


def _reject(action: str, who: Principal, handle: Any, http: int, code: str, message: str) -> HTTPException:
    _audit(action, who, handle, result="rejected", code=code)
    return _err(http, code, message)


@router.post("", status_code=status.HTTP_201_CREATED, response_model=None)
async def create_x_account(
    body: TargetCreateIn, who: AdminDep, store: StoreDep, lookup: Annotated[XLookup, Depends(get_x_lookup)],
) -> dict:
    """X 계정 추가 → is_verified=false 로 생성 (수집은 verify 뒤에 시작).

    검사 순서 (고정): 형식 → x 소스 → 예산 → 중복 → 활성 계정 상한 → 일일 조회 한도 → users/by → INSERT.
    앞 단계에서 막히면 X 를 부르지 않음 (조회 비용 $0.01/명 이 안 나감).
    알려진 한계: 조회 비용은 scrape_job.total_count 에 안 잡혀 월 예산 합계(month_reads)에서 빠진다 → 일일 한도로만 묶음.
    """
    action = "create"
    handle = body.value.strip(" \t").removeprefix("@")   # 앞뒤 공백·탭만. 줄바꿈 등 제어문자는 그대로 남겨 형식 오류로
    if body.target_type != "x_account":
        raise _reject(action, who, body.value, 400, "unsupported_target_type", "only x_account can be added here")
    if not HANDLE_RE.fullmatch(handle):
        raise _reject(action, who, body.value, 400, "invalid_handle", "handle must match ^[A-Za-z0-9_]{1,15}$")

    async with _x_write_lock:
        source = await store.source_by_name("x")
        if source is None:
            raise _reject(action, who, handle, 404, "source_not_found", "x source not found")
        try:   # 미설정·0 이하·숫자 아님 → NotSet / 이번 달 추정액 ≥ 예산 → Exceeded (컬렉터와 같은 판정)
            x_budget.check((source.config or {}).get("monthly_budget_usd"), await store.x_month_reads(source.id))
        except x_budget.XBudgetNotSet:
            raise _reject(action, who, handle, 409, "x_budget_not_set", "monthly_budget_usd is not set") from None
        except x_budget.XBudgetExceeded:
            raise _reject(action, who, handle, 409, "x_budget_exceeded", "monthly budget exceeded") from None
        if await store.find_x_account_ci(source.id, handle) is not None:
            raise _reject(action, who, handle, 409, "duplicate_target", "this x account already exists")
        if await store.active_x_account_count(source.id) >= settings.X_MAX_ACTIVE_ACCOUNTS:
            raise _reject(action, who, handle, 409, "account_limit_reached", "active x account limit reached")
        # 토큰이 없으면 요청 자체가 안 나감 → 한도를 소비하기 전에 확인 (순서 목록 밖의 무비용 검사)
        if not (settings.X_BEARER_TOKEN and settings.X_BEARER_TOKEN.get_secret_value()):
            raise _reject(action, who, handle, 503, "x_token_not_set", "x api token is not configured")
        # 한도는 호출 '직전'에 센다: 실패·타임아웃이어도 과금됐을 수 있으므로 성공 뒤에 세지 않음
        if not lookup_limiter.try_take():
            raise _reject(action, who, handle, 429, "lookup_daily_limit", "daily x lookup limit reached")
        try:
            x_user_id = await lookup(source, handle)
        except XUserNotFound:
            raise _reject(action, who, handle, 404, "x_user_not_found", "x user not found") from None
        except ApiError:
            raise _reject(action, who, handle, 502, "x_api_error", "x api request failed") from None
        except RuntimeError:     # _auth: 토큰 없음 (위에서 확인했지만 경합 대비)
            raise _reject(action, who, handle, 503, "x_token_not_set", "x api token is not configured") from None
        try:
            target = await store.create_x_account(source.id, handle, x_user_id)
        except DuplicateTarget:
            raise _reject(action, who, handle, 409, "duplicate_target", "this x account already exists") from None

    _audit(action, who, handle, result="ok", target_id=target.id)
    return {"data": to_admin_target(target, source.name), "meta": {"lookup_cost_usd": x_budget.LOOKUP_COST_USD}}


# ---------------------------------------------------------------- 일시정지 / 재개
@router.patch("/{target_id}", response_model=None)
async def set_status(target_id: int, body: TargetStatusIn, who: AdminDep, store: StoreDep) -> dict:
    """status 를 active(재개) / paused(일시정지) 로만. broken 등 다른 값은 400. 삭제 대신 일시정지(기록 보존)."""
    new = body.status
    if not isinstance(new, str) or new not in ALLOWED_STATUS:
        raise _err(400, "invalid_status", "status must be 'active' or 'paused'")
    async with _x_write_lock:
        found = await store.target_with_source(target_id)
        if found is None:
            raise _err(404, "target_not_found", "target not found")
        target, source = found
        action = "resume" if new == "active" else "pause"
        if target.target_type != "x_account" or source.name != "x":
            raise _reject(action, who, target.value if target.target_type == "x_account" else f"#{target.id}",
                          400, "unsupported_target_type", "only x accounts can be paused or resumed here")
        if target.status != new:
            if new == "active" and await store.active_x_account_count(source.id) >= settings.X_MAX_ACTIVE_ACCOUNTS:
                raise _reject(action, who, target.value, 409, "account_limit_reached",
                              "active x account limit reached")
            await store.set_status(target, new)
            _audit(action, who, target.value, result="ok", target_id=target.id)
    return {"data": to_admin_target(target, source.name)}
