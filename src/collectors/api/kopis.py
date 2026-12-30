"""KOPIS 공연 컬렉터 (준현). 규약: KopisCollector(source, client=None) · collect(target, params) · aclose().

흐름: 31일 구간별 목록(afterdate 증분, shcate 장르) → 종료된 공연 제외(종료일 < 기준일) → 상세 → visit=Y(내한)만
      → 타겟 57명 이름(일·영·한) 정확 일치(kopis_rules.matched_targets, 제목·출연진)만 → CollectedItem
명단 밖 공연은 저장하지 않음 (이미 저장된 raw_item 은 지우지 않음). 명단 로드 실패(RulesError)는 목록 호출 전에 잡 실패.
보컬로이드·제외 명단·트리뷰트는 저장 필터가 아님 → 가공 단계 kopis_rules.decide 가 검수 사유로 표시.
기준일(as_of) = 실행 시점 KST 오늘. 테스트는 collector.as_of 로 고정. 종료일 불명은 수집(게시 단계에서 자동 게시만 막음).
API 키: settings.KOPIS_API_KEY (SecretStr). URL 쿼리 service= 로 나가므로 실패 메시지는 base_api_collector 가 키 없이 만든다.
DB 저장·이벤트 변환은 여기서 안 함 → collect_service(raw_item) · parsers/kopis_parser(event)
"""
import logging
import math
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from typing import Literal

from src.collectors.base_api_collector import ApiError, BaseApiCollector, TooManySkipped
from src.collectors.types import CollectedItem, CollectResult
from src.config.settings import settings
from src.models import ScrapeTarget
from src.parsers.kopis_parser import parse_kopis_date
from src.services import kopis_rules
from src.utils.time import KST

log = logging.getLogger(__name__)

BASE_URL = "http://www.kopis.or.kr/openApi/restful/pblprfr"
# 사람이 보는 공연 상세 페이지 (event.source_url). mt20Id 하나만 (검색 상태 파라미터 붙이지 않음, 명주 확정)
DETAIL_PAGE_URL = "https://kopis.or.kr/por/db/pblprfr/pblprfrView.do?mt20Id={mt20id}"

ROWS = 100

# 공연 조회 기간
PAST_DAYS = 30
FUTURE_DAYS = 365

# params 없이(스케줄) 돌 때 기본값: 최근 7일 갱신분 · 대중음악만 (전 장르 전체면 상세 호출이 수천 번)
DEFAULT_AFTERDATE_DAYS = 7
DEFAULT_SHCATE = "CCCD"   # 대중음악 — 코드 확인 필요

# 상세 조회 4xx: 그 공연만 건너뛰고(→ collect_service 가 scrape_error 에 한 줄씩) 나머지는 계속.
# 401·403(키·권한)·429(재시도 소진한 호출 한도)는 모든 항목에 똑같이 걸리는 문제라 건너뛰지 않고 잡 실패.
NO_SKIP_STATUS = frozenset({401, 403, 429})
# 건너뛴 게 이보다 많으면(>) 잡 실패: 조용히 '완료'로 끝나며 대부분을 놓치는 것 방지
MAX_SKIP_COUNT = 20        # 개수 — 넘는 순간 남은 상세 호출 없이 바로 중단. 상세가 많으면 비례해서 커짐 (skip_limit)
SKIP_COUNT_PER_TOTAL = 0.02  # 절대 상한 = max(20, ceil(상세 건수 × 2%)) — 수천 건 백필이 20건에 막히지 않게
MAX_SKIP_RATIO = 0.2       # 비율 — 상세를 다 돈 뒤 판정 (상세 RATIO_MIN_TOTAL 건 이상일 때)
RATIO_MIN_TOTAL = 10       # 이보다 적으면 비율 대신 '과반 건너뜀'이면 실패 (8건 중 5건처럼 소량에서 덮이는 것 방지)
# 건수와 상관없이 상세를 전부 건너뛰면 실패 (소량이라 위 기준에 안 걸려도 '0건 완료'로 덮지 않음)
# 분모 = 종료 공연을 뺀 뒤 실제로 상세를 부른 건수

# 상세 400 재시도: 12/2 06:47 상세 400 20건, 같은 afterdate 의 06:17 은 0건 → 일시 오류 정황.
# 총 3회(재시도 2회), 대기 2s→5s. 잡 전체 재시도 대기 합이 예산을 넘으면 이후 상세는 재시도 없이 바로 건너뜀.
DETAIL_RETRY_STATUS = frozenset({400})
DETAIL_BACKOFF = (2, 5)
DETAIL_RETRY_BUDGET_SEC = 60

# 목록 단계 종료 판정: 종료일 우선, 종료일이 없거나 형식이 이상할 때만 상태 보조
ENDED_STATUS = "공연완료"
PeriodClass = Literal["keep", "ended", "keep_unknown"]


# 목록 호출 4xx 실패 메시지에 남길 요청 파라미터 — 화이트리스트. service(키)는 절대 넣지 않는다
LIST_PARAM_KEYS = ("stdate", "eddate", "afterdate", "shcate", "cpage", "rows")
ERROR_DETAIL_MAX = 200

# 목록 호출 재시도: 06:00 스케줄에서 400 이 났다가 같은 요청 수동 재현은 성공 → 일시 오류로 보고 400 도 재시도.
# 429·5xx·타임아웃은 base get() 이 원래 재시도. 총 3회(settings.HTTP_MAX_RETRIES), 대기 2s→5s, 대기 합 상한 15s.
# 상세 400 은 아래 DETAIL_* (잡 예산 안에서 재시도, 그래도 실패하면 그 공연만 건너뜀). 401·403·404 등 나머지 4xx 는 재시도 안 함.
LIST_RETRY_STATUS = frozenset({400})
LIST_BACKOFF = (2, 5)
LIST_MAX_TOTAL_WAIT = 15


class KopisCollector(BaseApiCollector):
    source_name = "kopis"
    accept = "application/xml"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 건너뛴 상세 {mt20id, status, message(키 없는 path)} → collect_service 가 scrape_error 로 남김
        self.skipped: list[dict] = []
        self.as_of: date | None = None        # 기준일. None = 실행 시점 KST 오늘 (테스트에서 고정)
        self.detail_retry_waited = 0.0        # 이번 잡에서 상세 재시도로 기다린 초 (DETAIL_RETRY_BUDGET_SEC 와 비교)
        self.period_stats: dict[str, int] = {}
        self.rules: kopis_rules.KopisRules | None = None   # None = 설정 파일 명단 (테스트에서 주입)
        self.match_stats: dict[str, int] = {}

    def today(self) -> date:
        return self.as_of or datetime.now(KST).date()

    @property
    def api_key(self) -> str:
        if settings.KOPIS_API_KEY is None or not settings.KOPIS_API_KEY.get_secret_value():
            raise ApiError("KOPIS_API_KEY not set")
        return settings.KOPIS_API_KEY.get_secret_value()

    def error_detail(self, resp) -> str | None:
        """KOPIS 에러 XML 에서 returncode·errmsg 만. 본문 원문은 안 남김, 키가 섞여 있으면 ***, 200자 제한.
        XML 이 아니거나 두 태그가 다 없으면 None → 기존 메시지(경로 → 상태코드)만."""
        try:
            root = ET.fromstring(resp.text)
        except ET.ParseError:
            return None
        code, msg = root.findtext(".//returncode"), root.findtext(".//errmsg")
        if code is None and msg is None:
            return None
        detail = f"returncode={(code or '').strip()}, errmsg={(msg or '').strip()}"
        key = settings.KOPIS_API_KEY.get_secret_value() if settings.KOPIS_API_KEY else ""
        if key:
            detail = detail.replace(key, "***")
        return detail[:ERROR_DETAIL_MAX]

    async def collect(self, target: ScrapeTarget | None, params: dict | None = None) -> CollectResult:
        """POST /internal/kopis/sync {afterdate?, shcate?, period_from?, period_to?} 또는 스케줄(params 없음).
        period_from·period_to(YYYYMMDD): 조회 기간을 그 구간으로 좁힘 (백필을 나눠 돌릴 때 — 실패해도 그 구간만 손실).
        afterdate = KOPIS 수정일 이후 갱신분만 받는 증분 필터 (공연 기간 필터 아님). 생략하면 기준일−7일.
        full=True: afterdate 를 보내지 않음 → 수정일 무관 전체. period_from/period_to 와 조합해 구간별 1회 백필 (afterdate 와 동시 지정 불가)."""
        params = params or {}
        today = self.today()
        # 명단을 먼저 읽음: 잘못되면(RulesError) 외부 호출 없이 잡 실패 (전부 버리는 '0건 완료'로 덮지 않음)
        rules = self.rules or kopis_rules.load_rules()
        full = bool(params.get("full"))
        if full and params.get("afterdate"):
            raise ValueError("full=true 와 afterdate 는 같이 쓸 수 없음")
        afterdate = None if full else (
            params.get("afterdate") or (today - timedelta(days=DEFAULT_AFTERDATE_DAYS)).strftime("%Y%m%d"))
        shcate = params.get("shcate") or DEFAULT_SHCATE
        periods = get_search_periods(today, period_from=params.get("period_from"), period_to=params.get("period_to"))

        # 날짜 구간 간 중복 공연 제거
        performance_map: dict[str, dict] = {}
        for period in periods:
            for item in await self.fetch_all(stdate=period["stdate"], eddate=period["eddate"],
                                             afterdate=afterdate, shcate=shcate):
                if item.get("mt20id"):
                    performance_map[item["mt20id"]] = item

        # 상세 호출 전에 종료된 공연 제외 (종료일 < 기준일). 종료일 불명은 수집
        targets: list[str] = []
        stats = {"listed": len(performance_map), "ended": 0, "unknown": 0}
        for mt20id, item in performance_map.items():
            c = classify_period(item, today)
            if c == "ended":
                stats["ended"] += 1
                continue
            stats["unknown"] += c == "keep_unknown"
            targets.append(mt20id)
        stats["detail"] = len(targets)
        self.period_stats = stats
        log.info("kopis: 목록 %d건 → 종료 제외 %d, 종료일 불명 %d, 상세 %d (기준일 %s, 구간 %d)",
                 stats["listed"], stats["ended"], stats["unknown"], stats["detail"], today.isoformat(), len(periods))

        details = []
        total = len(targets)
        limit = skip_limit(total)
        for mt20id in targets:
            try:
                detail = await self.fetch_detail(mt20id)
            except ApiError as exc:
                if exc.status is None or not 400 <= exc.status < 500 or exc.status in NO_SKIP_STATUS:
                    raise
                self.skipped.append({"mt20id": mt20id, "status": exc.status, "message": str(exc)})
                if len(self.skipped) > limit:
                    raise TooManySkipped(self._skip_summary(total)) from exc
                continue
            # 내한 공연만
            if detail is not None and detail.get("visit") == "Y":
                details.append(detail)

        if total and len(self.skipped) == total:
            raise TooManySkipped(self._skip_summary(total, all_skipped=True))
        if too_many_skipped(total, len(self.skipped)):
            raise TooManySkipped(self._skip_summary(total))

        # 저장 직전 명단 대조 (건너뜀 판정은 위에서 끝남 → 분모는 그대로 상세 호출 건수)
        kept = [d for d in details if kopis_rules.matched_targets(d.get("title"), d.get("cast"), rules=rules)]
        self.match_stats = {"visit_y": len(details), "target": len(kept), "not_target": len(details) - len(kept)}
        log.info("kopis: 내한 %d건 → 명단 일치 %d, 명단 밖 %d (저장 안 함)",
                 len(details), len(kept), len(details) - len(kept))
        return CollectResult(items=[self.to_item(d) for d in kept])

    def _skip_summary(self, total: int, all_skipped: bool = False) -> str:
        head = ", ".join(f"{s['mt20id']}({s['status']})" for s in self.skipped[:5])
        rule = ("전부 건너뜀" if all_skipped else
                f"임계치(>{skip_limit(total)}건, 또는 {RATIO_MIN_TOTAL}건 이상일 때 >{MAX_SKIP_RATIO:.0%}"
                f" / 미만일 때 과반) 초과")
        return (f"kopis 상세 4xx 로 {len(self.skipped)}/{total}건 건너뜀 → {rule}: "
                f"{head}{' …' if len(self.skipped) > 5 else ''}")

    def to_item(self, detail: dict) -> CollectedItem:
        """상세 1건 → raw_item 1건. 포스터는 raw_data 에만 (images 저장 X). 날짜·장소 해석은 kopis_parser."""
        return CollectedItem(
            external_id=detail["mt20id"],
            url=DETAIL_PAGE_URL.format(mt20id=detail["mt20id"]),
            title=detail.get("title"),
            published_at=_parse_updated(detail.get("updated_at")),
            raw_data=detail,
        )

    async def fetch_list(
        self,
        stdate: str,
        eddate: str,
        afterdate: str | None = None,
        shcate: str | None = None,
        page: int = 1,
        rows: int = ROWS,
    ):
        """KOPIS 공연 목록 조회."""

        if rows < 1 or rows > 100:
            raise ValueError(
                "rows must be between 1 and 100"
            )

        if page < 1:
            raise ValueError("page must be greater than 0")

        # 날짜 형식 및 유효성 검사
        start = datetime.strptime(stdate, "%Y%m%d").date()
        end = datetime.strptime(eddate, "%Y%m%d").date()

        if start > end:
            raise ValueError(
                "stdate must be earlier than eddate"
            )

        # KOPIS 검색 기간을 31일 이내로 제한
        if (end - start).days > 30:
            raise ValueError(
                "date range must not exceed 31 days"
            )

        params = {
            "service": self.api_key,
            "stdate": stdate,
            "eddate": eddate,
            "cpage": page,
            "rows": rows,
        }

        if afterdate:
            params["afterdate"] = afterdate

        if shcate:
            params["shcate"] = shcate

        try:
            response = await self.get(BASE_URL, params=params, retry_status=LIST_RETRY_STATUS,
                                      backoff=LIST_BACKOFF, max_total_wait=LIST_MAX_TOTAL_WAIT)
        except ApiError as exc:
            if exc.status is None or not 400 <= exc.status < 500:
                raise
            # 어떤 조건으로 불렀다가 거절됐는지 — 화이트리스트 키만 (service 제외)
            shown = " ".join(f"{k}={params[k]}" for k in LIST_PARAM_KEYS if k in params)
            raise ApiError(f"{exc} [params: {shown}]", exc.status, exc.detail) from exc

        return self.parse_list(response.text)

    async def fetch_all(
        self,
        stdate: str,
        eddate: str,
        afterdate: str | None = None,
        shcate: str | None = None,
    ):
        """공연 목록 전체 페이지 조회."""

        results = []
        page = 1

        while True:
            items = await self.fetch_list(
                stdate=stdate,
                eddate=eddate,
                afterdate=afterdate,
                shcate=shcate,
                page=page,
                rows=ROWS,
            )

            results.extend(items)

            if len(items) < ROWS:
                break

            page += 1

        return results

    async def fetch_detail(self, mt20id: str):
        """KOPIS 공연 상세 정보 조회. 400 은 잡 예산(DETAIL_RETRY_BUDGET_SEC) 안에서만 재시도 (2s→5s).
        예산을 다 쓰면 예전처럼 400 은 바로 실패(→ collect 가 건너뜀), 429·5xx 는 base 기본 재시도."""
        remaining = DETAIL_RETRY_BUDGET_SEC - self.detail_retry_waited
        retry = {"retry_status": DETAIL_RETRY_STATUS, "backoff": DETAIL_BACKOFF,
                 "max_total_wait": remaining} if remaining > 0 else {}
        before = self.retry_waited
        try:
            response = await self.get(f"{BASE_URL}/{mt20id}", params={"service": self.api_key}, **retry)
        finally:
            self.detail_retry_waited += self.retry_waited - before

        return self.parse_detail(response.text)

    def parse_list(self, xml_text: str):
        """공연 목록 XML 파싱."""

        root = ET.fromstring(xml_text)

        return [
            {
                "mt20id": item.findtext("mt20id"),
                "title": item.findtext("prfnm"),
                "start_date": item.findtext("prfpdfrom"),
                "end_date": item.findtext("prfpdto"),
                "venue": item.findtext("fcltynm"),
                "poster_url": item.findtext("poster"),
                "area": item.findtext("area"),
                "genre_name": item.findtext("genrenm"),
                "performance_status": item.findtext("prfstate"),
            }
            for item in root.findall(".//db")
        ]

    def parse_detail(self, xml_text: str):
        """공연 상세 XML 파싱."""

        root = ET.fromstring(xml_text)

        item = root.find(".//db")

        if item is None:
            return None

        return {
            "mt20id": item.findtext("mt20id"),
            "title": item.findtext("prfnm"),
            "venue_id": item.findtext("mt10id"),
            "venue": item.findtext("fcltynm"),
            "start_date": item.findtext("prfpdfrom"),
            "end_date": item.findtext("prfpdto"),
            "first_registered_at": item.findtext("frstregdt"),
            "updated_at": item.findtext("updatedate"),
            "cast": item.findtext("prfcast"),
            "poster_url": item.findtext("poster"),
            "genre_name": item.findtext("genrenm"),
            "area": item.findtext("area"),
            "visit": item.findtext("visit"),
            "performance_status": item.findtext("prfstate"),
            "schedule": item.findtext("dtguidance"),
            "ticket_price": item.findtext("pcseguidance"),
            "booking_sites": self.parse_booking_sites(item),
        }

    def parse_booking_sites(self, item):
        """예매처 목록 파싱."""

        result = []

        # KOPIS XML의 relate 항목 조회
        bookings = item.findall(".//relate")

        for booking in bookings:
            result.append({
                "name": booking.findtext("relatenm"),
                "url": booking.findtext("relateurl"),
            })

        return result

def skip_limit(total: int) -> int:
    """상세 4xx 건너뜀 절대 상한: 20건, 상세가 많으면 2% 까지 (2,000건 → 40)."""
    return max(MAX_SKIP_COUNT, math.ceil(total * SKIP_COUNT_PER_TOTAL))


def too_many_skipped(total: int, skipped: int) -> bool:
    """상세를 다 돈 뒤 판정. total = 종료 공연을 뺀, 실제로 상세를 부른 건수.
    10건 이상: 20% 초과 / 10건 미만: 과반 초과 (비율 판정이 아예 안 돌아 소량 실패가 덮이는 것 방지)."""
    if not total:
        return False
    if total >= RATIO_MIN_TOTAL:
        return skipped / total > MAX_SKIP_RATIO
    return skipped * 2 > total


def classify_period(item: dict, today: date) -> PeriodClass:
    """목록 1건이 기준일에 진행중·진행예정인가. 종료일(end_date='YYYY.MM.DD') 우선, 상태는 보조.
    keep = 종료일 ≥ 기준일(오늘 종료 포함) / ended = 지남 / keep_unknown = 종료일 없음·형식 이상(수집, 자동 게시만 막힘)."""
    end = parse_kopis_date(item.get("end_date"))
    status = (item.get("performance_status") or "").strip()
    if end is not None:
        if end < today:
            return "ended"
        if status == ENDED_STATUS:
            log.warning("kopis %s: 종료일 %s ≥ 기준일인데 상태 '%s' → 종료일 따름(수집)",
                        item.get("mt20id"), end.isoformat(), status)
        return "keep"
    return "ended" if status == ENDED_STATUS else "keep_unknown"


def _ymd(value: str, name: str) -> date:
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 는 YYYYMMDD: {value!r}") from exc


def get_search_periods(today: date | None = None, *, period_from: str | None = None,
                       period_to: str | None = None):
    """KOPIS 조회 기간을 31일 단위로 분리. 기본 = 기준일−30 ~ +365 (13구간).
    period_from·period_to(YYYYMMDD) 를 주면 그 구간만 (백필 분할용). 한쪽만 주면 다른 쪽은 기본값."""

    today = today or datetime.now(KST).date()

    start_date = _ymd(period_from, "period_from") if period_from else today - timedelta(days=PAST_DAYS)
    end_date = _ymd(period_to, "period_to") if period_to else today + timedelta(days=FUTURE_DAYS)
    if start_date > end_date:
        raise ValueError(f"period_from({start_date}) 가 period_to({end_date}) 보다 늦음")

    periods = []

    current = start_date

    while current <= end_date:

        period_end = min(
            current + timedelta(days=30),
            end_date,
        )

        periods.append({
            "stdate": current.strftime("%Y%m%d"),
            "eddate": period_end.strftime("%Y%m%d"),
        })

        current = period_end + timedelta(days=1)

    return periods


def _parse_updated(value: str | None) -> datetime | None:
    """updatedate '2026-11-24 15:00:03.04272'(소수 초 자릿수 일정치 않음, 2026-11-24 실제 응답) → KST datetime.
    바뀌면 raw_item hash 가 달라져 재가공됨."""
    try:
        return datetime.fromisoformat(value.strip()).replace(tzinfo=KST) if value else None
    except ValueError:
        return None
