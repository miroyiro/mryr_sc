"""관리 GUI 의 DB 접근을 한 클래스에 모음.

라우터는 AdminStore 메서드만 부름 → 테스트는 get_store 의존성을 가짜 저장소로 바꿔서 실제 DB 없이 돈다.
여기 SQL 은 실제 Postgres 에서만 검증 가능 (pytest 대상 아님).
"""
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import (
    AdminSession, AdminUser, ProcessedItem, RawItem, ScrapeError, ScrapeJob, ScrapeSource, ScrapeTarget,
)
from src.models.enums import ProcessedStatus
from src.repositories import processed_item_repository
from src.schemas.common import PageParams
from src.services import publish_service, x_budget


class DuplicateTarget(Exception):
    """INSERT 가 uq_target(source_id, value) 에 걸림 — 앱 검사 뒤에 같은 값이 먼저 들어온 경우."""


class AdminStore:
    def __init__(self, db: AsyncSession):
        self.db = db

    # --- 계정 ---
    async def get_user_by_username(self, username: str) -> AdminUser | None:
        return await self.db.scalar(select(AdminUser).where(AdminUser.username == username))

    async def create_user(self, username: str, password_hash: str, role: str) -> AdminUser:
        user = AdminUser(username=username, password_hash=password_hash, role=role, is_active=True)
        self.db.add(user)
        await self.db.commit()
        return user

    async def update_user(self, user: AdminUser, *, password_hash: str, role: str) -> None:
        """비밀번호 재설정 → 그 계정의 기존 세션 전부 삭제 (유출된 세션도 같이 끊김)."""
        user.password_hash = password_hash
        user.role = role
        await self.db.execute(delete(AdminSession).where(AdminSession.admin_user_id == user.id))
        await self.db.commit()

    # --- 세션 ---
    async def create_session(self, user_id: int, token_hash: str, csrf_token: str,
                             expires_at: datetime, now: datetime) -> None:
        # 로그인할 때마다 만료된 세션 청소 → 테이블이 계속 커지지 않게
        await self.db.execute(delete(AdminSession).where(AdminSession.expires_at <= now))
        self.db.add(AdminSession(admin_user_id=user_id, token_hash=token_hash,
                                 csrf_token=csrf_token, expires_at=expires_at))
        await self.db.commit()

    async def get_session_user(self, token_hash: str, now: datetime) -> tuple[AdminSession, AdminUser] | None:
        """유효한 세션만: 만료 전 + 계정 활성. 비활성화된 계정은 기존 세션도 즉시 무효."""
        stmt = (
            select(AdminSession, AdminUser)
            .join(AdminUser, AdminUser.id == AdminSession.admin_user_id)
            .where(AdminSession.token_hash == token_hash,
                   AdminSession.expires_at > now,
                   AdminUser.is_active.is_(True))
        )
        row = (await self.db.execute(stmt)).first()
        return (row[0], row[1]) if row else None

    async def delete_session(self, token_hash: str) -> None:
        await self.db.execute(delete(AdminSession).where(AdminSession.token_hash == token_hash))
        await self.db.commit()

    # --- 읽기 (b). 모델 객체를 돌려주고, 어떤 필드를 내보낼지는 read_router 의 스키마 변환이 정함 ---
    async def first_job_at(self) -> datetime | None:
        return await self.db.scalar(select(func.min(ScrapeJob.created_at)))

    async def sources_with_last_status(self) -> list[tuple[ScrapeSource, str | None]]:
        last_status = (
            select(ScrapeJob.status).where(ScrapeJob.source_id == ScrapeSource.id)
            .order_by(ScrapeJob.id.desc()).limit(1).scalar_subquery()
        )
        rows = await self.db.execute(select(ScrapeSource, last_status).order_by(ScrapeSource.name))
        return [(r[0], r[1]) for r in rows]

    async def collected_counts(self) -> list[tuple[str, int]]:
        """소스별 raw_item 건수. 0건 소스도 나오게 LEFT JOIN."""
        stmt = (
            select(ScrapeSource.name, func.count(RawItem.id))
            .outerjoin(RawItem, RawItem.source_id == ScrapeSource.id)
            .group_by(ScrapeSource.name).order_by(ScrapeSource.name)
        )
        return [(r[0], int(r[1])) for r in await self.db.execute(stmt)]

    async def recent_jobs(self, limit: int = 10) -> list[tuple[ScrapeJob, str]]:
        stmt = (
            select(ScrapeJob, ScrapeSource.name).join(ScrapeSource, ScrapeSource.id == ScrapeJob.source_id)
            .order_by(ScrapeJob.id.desc()).limit(limit)
        )
        return [(r[0], r[1]) for r in await self.db.execute(stmt)]

    async def error_type_counts(self) -> list[tuple[str, int]]:
        """미해결 에러의 유형별 건수 (로그인 전용)."""
        stmt = (
            select(ScrapeError.type, func.count()).where(ScrapeError.status == "unresolved")
            .group_by(ScrapeError.type).order_by(func.count().desc())
        )
        return [(r[0], int(r[1])) for r in await self.db.execute(stmt)]

    async def targets(self, page: PageParams, source_id: int | None,
                      target_type: str | None = None) -> tuple[list[tuple[ScrapeTarget, str]], int]:
        base = select(ScrapeTarget, ScrapeSource.name).join(ScrapeSource, ScrapeSource.id == ScrapeTarget.source_id)
        if source_id is not None:
            base = base.where(ScrapeTarget.source_id == source_id)
        if target_type is not None:
            base = base.where(ScrapeTarget.target_type == target_type)
        total = await self.db.scalar(select(func.count()).select_from(base.subquery()))
        rows = await self.db.execute(base.order_by(ScrapeTarget.id.desc()).offset(page.offset).limit(page.limit))
        return [(r[0], r[1]) for r in rows], int(total or 0)

    # --- 쓰기 (c). 메모·verify 만 ---
    async def target_with_source(self, target_id: int) -> tuple[ScrapeTarget, ScrapeSource] | None:
        """verify 는 소스 config(monthly_budget_usd)까지 봐야 해서 소스 객체를 같이 돌려줌."""
        stmt = (
            select(ScrapeTarget, ScrapeSource).join(ScrapeSource, ScrapeSource.id == ScrapeTarget.source_id)
            .where(ScrapeTarget.id == target_id)
        )
        row = (await self.db.execute(stmt)).first()
        return (row[0], row[1]) if row else None

    async def set_note(self, target: ScrapeTarget, note: str | None) -> None:
        target.admin_note = note
        await self.db.commit()

    async def mark_verified(self, target: ScrapeTarget, *, user_id: int, at: datetime) -> None:
        target.is_verified = True
        target.verified_by = user_id
        target.verified_at = at
        await self.db.commit()

    async def target(self, target_id: int) -> tuple[ScrapeTarget, str] | None:
        stmt = (
            select(ScrapeTarget, ScrapeSource.name).join(ScrapeSource, ScrapeSource.id == ScrapeTarget.source_id)
            .where(ScrapeTarget.id == target_id)
        )
        row = (await self.db.execute(stmt)).first()
        return (row[0], row[1]) if row else None

    # --- 2단계 읽기: X 대시보드 · 소스 카드 · 미리보기 (모델·값만 돌려주고, 내보낼 필드는 read_router 가 고름) ---
    async def source(self, source_id: int) -> ScrapeSource | None:
        return await self.db.get(ScrapeSource, source_id)

    async def source_by_name(self, name: str) -> ScrapeSource | None:
        return await self.db.scalar(select(ScrapeSource).where(ScrapeSource.name == name))

    async def x_accounts(self, source_id: int) -> list[ScrapeTarget]:
        stmt = (select(ScrapeTarget)
                .where(ScrapeTarget.source_id == source_id, ScrapeTarget.target_type == "x_account")
                .order_by(ScrapeTarget.id))
        return list((await self.db.scalars(stmt)).all())

    async def x_month_reads(self, source_id: int) -> int:
        """이번 달(KST) X 소스 전체 읽은 수 — 컬렉터 예산 차단과 같은 함수 (x_budget.month_reads)."""
        return await x_budget.month_reads(self.db, source_id)

    async def x_target_month_stats(self, source_id: int) -> dict[int, tuple[int, int]]:
        """target_id → (이번 달 읽은 수, 새로 수집한 수). 월 경계는 x_budget.month_start (KST 1일 0시)."""
        stmt = (
            select(ScrapeJob.target_id, func.coalesce(func.sum(ScrapeJob.total_count), 0),
                   func.coalesce(func.sum(ScrapeJob.collected_count), 0))
            .where(ScrapeJob.source_id == source_id, ScrapeJob.target_id.is_not(None),
                   ScrapeJob.created_at >= x_budget.month_start())
            .group_by(ScrapeJob.target_id)
        )
        return {r[0]: (int(r[1]), int(r[2])) for r in await self.db.execute(stmt)}

    async def last_job_by_target(self, source_id: int) -> dict[int, ScrapeJob]:
        """target_id → 그 대상의 가장 최근 scrape_job (성공·실패 무관)."""
        latest = (select(func.max(ScrapeJob.id))
                  .where(ScrapeJob.source_id == source_id, ScrapeJob.target_id.is_not(None))
                  .group_by(ScrapeJob.target_id))
        jobs = await self.db.scalars(select(ScrapeJob).where(ScrapeJob.id.in_(latest)))
        return {j.target_id: j for j in jobs}

    async def last_error_by_target(self, source_id: int) -> dict[int, tuple[str, datetime]]:
        """target_id → (가장 최근 미해결 수집 오류의 type, created_at). message·stack 은 읽지도 않음."""
        joined = (ScrapeError.job_type == "scrape") & (ScrapeJob.id == ScrapeError.job_id)
        cond = (ScrapeJob.source_id == source_id, ScrapeJob.target_id.is_not(None), ScrapeError.status == "unresolved")
        latest = (select(func.max(ScrapeError.id)).select_from(ScrapeError).join(ScrapeJob, joined)
                  .where(*cond).group_by(ScrapeJob.target_id))
        stmt = (select(ScrapeJob.target_id, ScrapeError.type, ScrapeError.created_at)
                .select_from(ScrapeError).join(ScrapeJob, joined).where(ScrapeError.id.in_(latest)))
        return {r[0]: (r[1], r[2]) for r in await self.db.execute(stmt)}

    async def source_summaries(
        self, names: tuple[str, ...],
    ) -> list[tuple[ScrapeSource, ScrapeJob | None, datetime | None, int, int]]:
        """소스 카드: (소스, 최신 잡, 마지막 성공 시각, raw_item 건수, 미해결 수집 오류 수). 없는 이름은 빠짐."""
        out = []
        for src in await self.db.scalars(select(ScrapeSource).where(ScrapeSource.name.in_(names))):
            last = await self.db.scalar(select(ScrapeJob).where(ScrapeJob.source_id == src.id)
                                        .order_by(ScrapeJob.id.desc()).limit(1))
            success = await self.db.scalar(select(func.max(ScrapeJob.finished_at))
                                           .where(ScrapeJob.source_id == src.id, ScrapeJob.status == "completed"))
            count = await self.db.scalar(select(func.count(RawItem.id)).where(RawItem.source_id == src.id))
            errors = await self.db.scalar(
                select(func.count(ScrapeError.id)).select_from(ScrapeError)
                .join(ScrapeJob, (ScrapeError.job_type == "scrape") & (ScrapeJob.id == ScrapeError.job_id))
                .where(ScrapeJob.source_id == src.id, ScrapeError.status == "unresolved"))
            out.append((src, last, success, int(count or 0), int(errors or 0)))
        return out

    async def preview(self, source_id: int, limit: int) -> list[tuple[RawItem, ProcessedItem | None]]:
        """최근 raw_item + 가공 결과(없으면 None). 원문을 읽긴 하지만 내보낼 필드는 read_router 가 고름."""
        stmt = (select(RawItem, ProcessedItem)
                .outerjoin(ProcessedItem, ProcessedItem.raw_item_id == RawItem.id)
                .where(RawItem.source_id == source_id)
                .order_by(RawItem.id.desc()).limit(limit))
        return [(r[0], r[1]) for r in await self.db.execute(stmt)]

    # --- 3단계 쓰기: X 계정 추가 · 일시정지/재개 ---
    async def find_x_account_ci(self, source_id: int, handle: str) -> ScrapeTarget | None:
        """대소문자 무시 + 앞 @ 무시 중복 검사. uq_target 은 대소문자를 구분해서 DB 만으로는 못 막음."""
        norm = func.lower(func.ltrim(ScrapeTarget.value, "@"))
        stmt = select(ScrapeTarget).where(ScrapeTarget.source_id == source_id,
                                          ScrapeTarget.target_type == "x_account", norm == handle.lower()).limit(1)
        return await self.db.scalar(stmt)

    async def active_x_account_count(self, source_id: int) -> int:
        """상한 계산용: status='active' 인 x_account (검증 대기 포함, paused·broken 제외)."""
        stmt = select(func.count(ScrapeTarget.id)).where(
            ScrapeTarget.source_id == source_id, ScrapeTarget.target_type == "x_account",
            ScrapeTarget.status == "active")
        return int(await self.db.scalar(stmt) or 0)

    async def create_x_account(self, source_id: int, handle: str, x_user_id: str) -> ScrapeTarget:
        """is_verified=False 로 생성 → 기존 verify 흐름으로만 수집 시작. 유니크 위반은 DuplicateTarget."""
        target = ScrapeTarget(source_id=source_id, target_type="x_account", value=handle, x_user_id=x_user_id,
                              is_verified=False, status="active")
        self.db.add(target)
        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise DuplicateTarget(handle) from exc
        await self.db.refresh(target)        # created_at(DB 기본값) 다시 읽기
        return target

    async def set_status(self, target: ScrapeTarget, status: str) -> None:
        target.status = status
        await self.db.commit()

    # --- 5-d KOPIS 검수 (승인·반려) ---
    async def kopis_pending(self, page: PageParams) -> tuple[list[tuple[ProcessedItem, RawItem, ScrapeSource]], int]:
        """source=kopis · status=pending 만, 오래된 것부터. 다른 소스(anissia·tmdb …)는 이 화면 범위 밖."""
        stmt = (select(ProcessedItem, RawItem, ScrapeSource)
                .join(RawItem, RawItem.id == ProcessedItem.raw_item_id)
                .join(ScrapeSource, ScrapeSource.id == RawItem.source_id)
                .where(ScrapeSource.name == "kopis", ProcessedItem.status == ProcessedStatus.PENDING))
        total = await self.db.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = await self.db.execute(stmt.order_by(ProcessedItem.created_at, ProcessedItem.id)
                                     .offset(page.offset).limit(page.limit))
        return [(r[0], r[1], r[2]) for r in rows], int(total or 0)

    async def review_item(self, item_id: int) -> tuple[ProcessedItem, RawItem, ScrapeSource] | None:
        stmt = (select(ProcessedItem, RawItem, ScrapeSource)
                .join(RawItem, RawItem.id == ProcessedItem.raw_item_id)
                .join(ScrapeSource, ScrapeSource.id == RawItem.source_id)
                .where(ProcessedItem.id == item_id)
                .execution_options(populate_existing=True))   # 승인은 다른 세션(publish_service)에서 → 최신 상태로 다시 읽음
        row = (await self.db.execute(stmt)).first()
        return (row[0], row[1], row[2]) if row else None

    async def publish(self, item_id: int) -> None:
        """승인 = 기존 publish_service 그대로 (FOR UPDATE → pending 확인 → backend 게시 → published).
        reviewed_by 는 main.users.id 뜻이라 GUI 사용자 id 를 넣지 않음 (None). 누가 했는지는 감사 로그."""
        await publish_service.publish(item_id, reviewed_by=None)

    async def reject(self, item_id: int, reason: str) -> bool:
        """pending 일 때만 rejected (조건부 UPDATE 한 번). 이미 처리됐으면 False."""
        ok = await processed_item_repository.mark_rejected(self.db, item_id, reviewed_by=None, reason=reason)
        await self.db.commit()
        return ok
