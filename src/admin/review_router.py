"""/status/api/review/kopis — KOPIS 검수 (O/X). 기획팀(editor·admin)용.

- 대상: source=kopis · status=pending 만. 다른 소스(anissia·tmdb …) 항목은 404 (존재를 드러내지 않음).
- 목록: 로그인 필요 (PUBLIC_READ 와 무관). 응답 필드는 schemas.ReviewItem 화이트리스트만 (예매처·포스터·URL X).
- 승인: 기존 publish_service.publish 그대로 (FOR UPDATE → pending 확인 → backend 게시 → published).
  게시가 실패하면 DB 는 rollback 되어 pending 그대로 → 같은 버튼으로 다시 승인 = 재시도 (backend 멱등키 processed_item_id).
- 반려: 사유 필수 (1~255자). pending 일 때만 바뀜.
- 이미 처리된 항목은 409 (상태 안 바뀜). 같은 요청을 두 번 보내도 두 번째는 409.
- 누가 했는지는 감사 로그 한 줄 (reviewed_by 는 main.users.id 뜻이라 NULL 로 둠).
권한은 EditorDep 가 세션(401) → CSRF(403) → 역할(403) 순서로 검사. 오류 본문은 {"detail": {"code", "message"}}.
"""
import logging
from datetime import date, datetime
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from src.admin.deps import EditorDep, LoggedInDep, Principal, StoreDep
from src.admin.paths import API_PREFIX
from src.admin.schemas import Page, ReviewItem, ReviewList, RuleVerdict
from src.api.deps import PageDep
from src.clients.backend_client import BackendError
from src.models.enums import ProcessedStatus
from src.services.auto_publish import PublishCandidate, can_auto_publish
from src.services.publish_service import PublishConflict, PublishInvalid
from src.utils.time import KST, now_kst

router = APIRouter(prefix=f"{API_PREFIX}/review/kopis", tags=["admin:review"])
log = logging.getLogger("miroyiro-scrap.admin")   # write_router 와 같은 로거. 감사 로그 = INFO 한 줄

SOURCE = "kopis"
REASON_MAX = 255                                    # processed_item.reject_reason VARCHAR(255)
TEXT_MAX = 300                                      # raw_data 문자열을 화면에 낼 때 자르는 길이


class RejectIn(BaseModel):
    reason: Any = None                              # 검사는 핸들러에서 (누락·빈 값도 422 대신 400 + code)


def _err(http: int, code: str, message: str) -> HTTPException:
    return HTTPException(http, {"code": code, "message": message})


def _audit(action: str, who: Principal, item_id: int, *, result: str, code: str | None = None,
           reason: str | None = None) -> None:
    """사유는 %r + 80자 → 줄바꿈·제어문자가 가짜 로그 줄을 못 만듦."""
    log.info("review action=%s by=%s item=%s result=%s%s%s", action, who.username, item_id, result,
             f" code={code}" if code else "", f" reason={reason[:80]!r}" if reason is not None else "")


def _reject(action: str, who: Principal, item_id: int, http: int, code: str, message: str) -> HTTPException:
    _audit(action, who, item_id, result="rejected", code=code)
    return _err(http, code, message)


# ---------------------------------------------------------------- 화면용 변환 (화이트리스트)
def rule_verdict(item, raw, source) -> RuleVerdict:
    """can_auto_publish 결과 → target_auto(자동 게시 대상인데 남음) / signal(J-POP 신호) / none. 저장 X, 조회 때 계산."""
    d = can_auto_publish(PublishCandidate(
        source_name=source.name, source_auto_publish=bool(source.auto_publish), title=item.title,
        event_data=item.event_data, artist_id=item.artist_id, anime_id=item.anime_id, raw_data=raw.raw_data or {},
    ))
    verdict = "target_auto" if d.ok else ("signal" if d.jpop_hint else "none")
    return RuleVerdict(verdict=verdict, reasons=list(d.reasons), hard_excluded=d.hard_excluded, jpop_hint=d.jpop_hint)


def _dt(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt.replace(tzinfo=KST) if dt.tzinfo is None else dt.astimezone(KST)


def is_ended(event_data: dict | None, today: date) -> bool:
    """종료일(없으면 시작일)이 오늘(KST)보다 앞이면 끝난 공연. 오늘 끝나는 공연은 아직 승인 가능."""
    ev = event_data or {}
    last = _dt(ev.get("end_at")) or _dt(ev.get("start_at"))
    return last is not None and last.date() < today


def _text(value: Any) -> str | None:
    """raw_data 값은 문자열만, 공백 정리 + 길이 제한. dict·list(예매처 목록 등)는 버림."""
    if not isinstance(value, str):
        return None
    return " ".join(value.split())[:TEXT_MAX] or None


def to_review_item(item, raw, source, today: date) -> ReviewItem:
    rd = raw.raw_data if isinstance(raw.raw_data, dict) else {}
    ev = item.event_data if isinstance(item.event_data, dict) else {}
    start, end = _dt(ev.get("start_at")), _dt(ev.get("end_at"))
    return ReviewItem(
        id=item.id, title=item.title, cast=_text(rd.get("cast")),
        cast_names=[k for k in (item.keywords or []) if isinstance(k, str)][:20],
        start_at=start.isoformat() if start else None, end_at=end.isoformat() if end else None,
        ended=is_ended(ev, today), missing_dates=start is None,
        venue=_text(ev.get("venue")), area=_text(rd.get("area")), genre=_text(rd.get("genre_name")),
        visit=_text(rd.get("visit")), performance_status=_text(rd.get("performance_status")),
        kopis_id=_text(raw.external_id), artist_matched=item.artist_id is not None,
        confidence=float(item.confidence) if item.confidence is not None else None,
        rule=rule_verdict(item, raw, source), created_at=item.created_at,
    )


# ---------------------------------------------------------------- 읽기
@router.get("", response_model=ReviewList)
async def list_kopis_pending(_: LoggedInDep, store: StoreDep, page: PageDep) -> ReviewList:
    rows, total = await store.kopis_pending(page)
    today = now_kst().date()
    return ReviewList(data=[to_review_item(i, r, s, today) for i, r, s in rows],
                      meta=Page(page=page.page, limit=page.limit, total=total))


# ---------------------------------------------------------------- 쓰기
DONE_CODES = {ProcessedStatus.PUBLISHED: "already_published", ProcessedStatus.REJECTED: "already_rejected"}


async def _load_pending(action: str, who: Principal, store, item_id: int):
    """범위(kopis) 밖·없는 id → 404, 이미 처리됨 → 409. 통과하면 (item, raw, source)."""
    found = await store.review_item(item_id)
    if found is None or found[2].name != SOURCE:
        raise _reject(action, who, item_id, 404, "review_item_not_found", "kopis review item not found")
    item = found[0]
    if item.status != ProcessedStatus.PENDING:
        raise _reject(action, who, item_id, 409, DONE_CODES.get(item.status, "already_published"),
                      "item is already reviewed")
    return found


async def _conflict(action: str, who: Principal, store, item_id: int) -> HTTPException:
    """검사 뒤 다른 요청이 먼저 처리한 경우 (동시 클릭). 지금 상태를 다시 읽어 code 를 고름."""
    found = await store.review_item(item_id)
    status_ = found[0].status if found else None
    return _reject(action, who, item_id, 409, DONE_CODES.get(status_, "already_published"), "item is already reviewed")


@router.post("/{item_id}/approve", response_model=None)
async def approve(item_id: int, who: EditorDep, store: StoreDep) -> dict:
    action = "approve"
    item, _, _ = await _load_pending(action, who, store, item_id)
    ev = item.event_data if isinstance(item.event_data, dict) else {}
    if not ev.get("start_at"):
        raise _reject(action, who, item_id, 400, "publish_invalid", "event_data.start_at is missing")
    if is_ended(ev, now_kst().date()):
        raise _reject(action, who, item_id, 409, "event_ended", "event has already ended")
    try:
        await store.publish(item_id)
    except LookupError:
        raise _reject(action, who, item_id, 404, "review_item_not_found", "kopis review item not found") from None
    except PublishConflict:
        raise await _conflict(action, who, store, item_id) from None
    except PublishInvalid:
        raise _reject(action, who, item_id, 400, "publish_invalid", "item cannot be published") from None
    except (BackendError, httpx.TransportError):
        # rollback 됨 → pending 그대로. 같은 버튼으로 다시 승인하면 재시도 (backend 멱등키)
        _audit(action, who, item_id, result="failed", code="publish_failed")
        raise _err(502, "publish_failed", "publish to backend failed; item is still pending") from None
    _audit(action, who, item_id, result="ok")
    return {"data": {"id": item_id, "status": ProcessedStatus.PUBLISHED.value}}


@router.post("/{item_id}/reject", response_model=None)
async def reject(item_id: int, body: RejectIn, who: EditorDep, store: StoreDep) -> dict:
    action = "reject"
    reason = body.reason.strip() if isinstance(body.reason, str) else ""
    if not reason:
        raise _reject(action, who, item_id, 400, "reason_required", "reject reason is required")
    if len(reason) > REASON_MAX:
        raise _reject(action, who, item_id, 400, "reason_too_long", f"reject reason must be <= {REASON_MAX} chars")
    await _load_pending(action, who, store, item_id)
    if not await store.reject(item_id, reason):
        raise await _conflict(action, who, store, item_id)
    _audit(action, who, item_id, result="ok", reason=reason)
    return {"data": {"id": item_id, "status": ProcessedStatus.REJECTED.value}}
