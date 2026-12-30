"""공개 API 컬렉터 공통 베이스 (kopis·anissia). registry 규약 cls(source) · collect() · aclose().

- 같은 소스 요청 간격: scrape_source.config.delay_ms (스크래퍼와 같은 게이트 재사용)
- 429/5xx/연결 오류만 재시도 (Retry-After 존중), 4xx 는 바로 실패
- 실패 메시지에 API 키를 남기지 않음: httpx 예외는 요청 URL(?service=<KEY>)을 품고 있고,
  collect_service 가 repr(exc) + traceback 을 scrape_error 에 저장하므로 → 키 없는 ApiError 로 바꿔 던진다
- robots.txt 는 보지 않음 (웹페이지가 아니라 키 발급받은 공개 API)
"""
import asyncio
import logging
from typing import Any, ClassVar
from urllib.parse import urlsplit

import httpx

from src.collectors.scraping.base_scraper import _retry_after_sec, _SourceGate
from src.config.settings import settings
from src.models import ScrapeSource

log = logging.getLogger(__name__)

# 무엇: httpx 요청 로그(INFO, 쿼리 포함 전체 URL)를 WARNING 이상만 남긴다.
# 막는 것: KOPIS ?service=<키> · TMDB v3 ?api_key=<키> 가 'HTTP Request: GET …' 로그에 그대로 찍히는 것.
# 왜 여기: 키를 쓰는 API 컬렉터는 전부 이 모듈을 import → main·스케줄러·scripts 어디서 돌려도 적용
#          (registry 가 lazy import 라, 한 컬렉터 모듈에만 두면 그 모듈이 아직 안 불린 프로세스에선 안 걸림).
# 주의: 프로세스 전역 설정. httpcore 는 DEBUG 에서만 로그하고 URL·헤더를 찍지 않아 따로 설정 안 함.
logging.getLogger("httpx").setLevel(logging.WARNING)

_sleep = asyncio.sleep   # 테스트에서 바꿔 끼워 재시도 대기를 0으로


class ApiError(Exception):
    """키가 빠진 실패 메시지. status = HTTP 상태 (연결 오류면 None).
    detail = 응답 본문에서 컬렉터가 골라 낸 실패 이유 (예: KOPIS returncode·errmsg). 키 제거·길이 제한된 값만."""

    def __init__(self, message: str, status: int | None = None, detail: str | None = None):
        super().__init__(message)
        self.status = status
        self.detail = detail


class TooManySkipped(Exception):
    """항목 단위로 건너뛴 게(예: KOPIS 상세 4xx) 임계치를 넘어 잡 전체를 실패시킴. 메시지에 키 없음.
    건너뛴 항목은 컬렉터의 `skipped` 목록 → 잡이 성공하면 collect_service 가 scrape_error 로 남긴다."""


class BaseApiCollector:
    source_name: ClassVar[str]
    default_delay_ms: ClassVar[int] = 1000
    accept: ClassVar[str] = "application/json"

    _gates: ClassVar[dict[str, _SourceGate]] = {}

    def __init__(self, source: ScrapeSource, client: httpx.AsyncClient | None = None):
        self.source = source
        self._own_client = client is None
        self.client = client or httpx.AsyncClient(
            headers={"User-Agent": settings.SCRAPER_USER_AGENT, "Accept": self.accept},
            timeout=settings.HTTP_TIMEOUT_SEC,
        )
        delay_ms = int(source.cfg("delay_ms", self.default_delay_ms))
        self.gate = self._gates.setdefault(source.name, _SourceGate(delay_ms / 1000))
        self.retry_waited = 0.0   # 이 컬렉터가 get() 재시도로 기다린 초 합계 (잡 단위 예산 계산용)

    async def aclose(self) -> None:
        if self._own_client:
            await self.client.aclose()

    def error_detail(self, resp: httpx.Response) -> str | None:
        """4xx·5xx 응답 본문에서 실패 이유를 골라 돌려주는 훅. 기본은 아무것도 안 남김 (본문 원문은 절대 X).
        오버라이드 규칙: 필요한 필드만 꺼내고, 키가 섞여 있으면 지우고, 길이를 자른다. 못 읽으면 None."""
        return None

    def _http_error(self, where: str, resp: httpx.Response) -> ApiError:
        detail = self.error_detail(resp)
        msg = f"{where} → {resp.status_code}" + (f" ({detail})" if detail else "")
        return ApiError(msg, resp.status_code, detail)

    async def get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        retry_status: frozenset[int] = frozenset(),
        backoff: tuple[float, ...] | None = None,
        max_total_wait: float | None = None,
    ) -> httpx.Response:
        """GET + 재시도. 시도 횟수 = settings.HTTP_MAX_RETRIES (재시도 아닌 총 시도).
        - 기본 재시도 대상: 429 · 5xx · 연결 오류(타임아웃 포함). retry_status 로 4xx 를 추가할 수 있다 (예: KOPIS 목록 400)
        - 대기: Retry-After > backoff[n] (모자라면 마지막 값 반복) > 2**n. 마지막 시도 뒤에는 기다리지 않는다
        - max_total_wait: 다음 대기까지 더해 이 초를 넘으면 더 기다리지 않고 바로 실패
        - 로그·예외 메시지는 경로만 (쿼리스트링 = 키 제외)"""
        where = f"{self.source.name} GET {urlsplit(url).path}"   # 쿼리스트링(키) 제외
        attempts = settings.HTTP_MAX_RETRIES
        waited = 0.0
        last: ApiError | None = None
        for attempt in range(1, attempts + 1):
            await self.gate.wait()
            retry_after: float | None = None
            try:
                resp = await self.client.get(url, params=params)
            except httpx.TransportError as exc:
                last = ApiError(f"{where} → {type(exc).__name__}")
            else:
                code = resp.status_code
                if code == 429 or code >= 500 or code in retry_status:
                    last = self._http_error(where, resp)
                    retry_after = _retry_after_sec(resp)
                elif code >= 400:
                    raise self._http_error(where, resp)
                else:
                    return resp
            if attempt == attempts:
                break
            wait = retry_after or (backoff[min(attempt - 1, len(backoff) - 1)] if backoff else 2 ** attempt)
            if max_total_wait is not None and waited + wait > max_total_wait:
                log.warning("%s, attempt %d/%d — wait budget %ss exhausted, giving up",
                            last, attempt, attempts, max_total_wait)
                break
            waited += wait
            self.retry_waited += wait
            log.warning("%s, attempt %d/%d failed, retry in %ss", last, attempt, attempts, wait)
            await _sleep(wait)
        assert last is not None
        raise last
