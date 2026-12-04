"""라프텔 '라프텔에서 보기' 링크 — 사이트맵 기반 (명주).

왜 사이트맵인가 (2026-11-10 확인)
  - 검색(/search)은 SPA라 HTML 에 /item/ 링크가 없음 → 키워드 검색 방식은 폐기
  - robots.txt 전부 허용. /sitemap.xml(인덱스) → /sitemaps/items.xml 에 작품 4,386개
      <url><loc>https://laftel.net/item/48046</loc><lastmod>2026-11-10</lastmod>…</url>
  - lastmod 는 매일 전부 같은 날짜로 재생성됨 → 증분 기준으로 못 씀
    → laftel_id(숫자, 새 작품일수록 큼)를 커서로 사용: last_seen_external_id = 마지막으로 처리한 id
  - 작품 페이지는 SSR: <meta property="og:title" content="(더빙) 슈가슈가룬 ㅣ 라프텔"/>
    + <link rel="canonical" href="https://laftel.net/item/48046"/>

약관 27조: 복제·배포 금지 → 작품명·URL·laftel_id 만. 줄거리(og:description)·이미지 저장 X.
간격 1.5초(config.delay_ms). 한 번에 최대 config.batch_size(기본 100)편 → 약 2.5분.
처음 한 바퀴(4,386편)는 여러 번 나눠서 돌고, 그 뒤엔 새 작품만.

target: target_type='sitemap', value='https://laftel.net/sitemaps/items.xml'
결과 용도: catalog_service → backend /internal/catalog/streaming (platform=laftel, source=laftel)
⚠️ 로톡 Q3 답변 전까지 scrape_source.enabled = FALSE 유지
"""
import math
import re
from xml.etree import ElementTree as ET

import httpx
from bs4 import BeautifulSoup

from src.collectors.base_api_collector import TooManySkipped
from src.collectors.scraping.base_scraper import BaseScraper, LayoutChanged
from src.collectors.types import CollectedItem, CollectResult
from src.models import ScrapeTarget

SM_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
ITEM_RE = re.compile(r"/item/(\d+)")
TITLE_SUFFIX_RE = re.compile(r"\s*[ㅣ|│]\s*라프텔\s*$")
VERSION_RE = re.compile(r"^\s*\((더빙|자막|무삭제)\)\s*|\s*\((더빙|자막|무삭제)\)\s*$")

# 작품 페이지 404·410(사이트맵 반영 지연으로 내려간 작품, /404 리다이렉트 포함)은 그 작품만 건너뛰고
# collect_service 가 scrape_error 에 한 줄씩 남긴다. 커서는 건너뛴 작품을 지나간다.
# 401·403·429(재시도 소진)·5xx 등 나머지는 사이트 전체 문제(차단·장애)라 건너뛰지 않고 잡 실패.
SKIP_STATUS = frozenset({404, 410})
# 건너뜀이 max(MIN, ceil(이번 배치 대상 수 × RATIO)) 를 넘으면(>) TooManySkipped — 사이트 전체 장애·차단 신호.
# 내려간 작품 몇 건은 누락해도 되는 정상 데이터라 그것만으로 잡을 멈추지 않는다.
MAX_SKIP_MIN = 20
MAX_SKIP_RATIO = 0.10


def max_skip(total: int) -> int:
    return max(MAX_SKIP_MIN, math.ceil(round(total * MAX_SKIP_RATIO, 6)))   # round: 30*0.1=3.0000000000000004 방지


class LaftelSitemapCollector(BaseScraper):
    source_name = "laftel"
    store_content = False
    default_delay_ms = 1500

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 건너뛴 작품 {id, status, message(최종 경로)} → collect_service 가 scrape_error 로 남김 (키·쿠키 없음)
        self.skipped: list[dict] = []

    async def collect(self, target: ScrapeTarget | None, params: dict | None = None) -> CollectResult:
        if target is None:
            raise ValueError("laftel 은 sitemap target 이 필요함")
        resp = await self.fetch(target.value)
        ids = parse_items_sitemap(resp.content)

        cursor = int(target.last_seen_external_id) if (target.last_seen_external_id or "").isdigit() else 0
        batch_size = int((params or {}).get("batch_size") or self.source.cfg("batch_size", 100))
        todo = sorted(i for i in ids if i > cursor)[:batch_size]

        limit = max_skip(len(todo))
        items: list[CollectedItem] = []
        for laftel_id in todo:
            url = f"https://laftel.net/item/{laftel_id}"
            try:
                page = await self.fetch(url)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in SKIP_STATUS:
                    raise
                self._skip(laftel_id, exc.response.status_code, exc.response.url.path)
            else:
                if page.url.path == "/404":   # 200 으로 /404 안내 페이지를 주는 경우도 같은 취급
                    self._skip(laftel_id, 404, page.url.path, note=f"응답 {page.status_code}")
                else:
                    item = parse_item_page(page.text, laftel_id=laftel_id, url=url)
                    if item is not None:
                        items.append(self.sanitize(item))
                    continue
            if len(self.skipped) > limit:   # 넘는 순간 중단 → 남은 요청을 보내지 않음
                raise TooManySkipped(self._skip_summary(len(todo), limit))
        return CollectResult(
            items=items,
            last_seen_external_id=str(todo[-1]) if todo else target.last_seen_external_id,
        )


    def _skip(self, laftel_id: int, status: int, final_path: str, note: str = "") -> None:
        msg = f"/item/{laftel_id} → 최종 경로 {final_path}" + (f" ({note})" if note else "")
        self.skipped.append({"id": laftel_id, "status": status, "message": msg})

    def _skip_summary(self, total: int, limit: int) -> str:
        head = ", ".join(f"{s['id']}({s['status']})" for s in self.skipped[:5])
        return (f"laftel 작품 페이지 404/410 으로 {len(self.skipped)}/{total}건 건너뜀 → 상한({limit}건 = "
                f"max({MAX_SKIP_MIN}, 대상×{MAX_SKIP_RATIO:.0%})) 초과: {head}{' …' if len(self.skipped) > 5 else ''}")


def parse_items_sitemap(xml_bytes: bytes) -> list[int]:
    root = ET.fromstring(xml_bytes)
    ids: list[int] = []
    for loc in root.iterfind("sm:url/sm:loc", SM_NS):
        if loc.text and (m := ITEM_RE.search(loc.text)):
            ids.append(int(m[1]))
    if not ids:
        raise LayoutChanged("laftel: items sitemap 에서 /item/{id} 를 하나도 못 찾음")
    return ids


def split_version(title: str) -> tuple[str, str | None]:
    """'(더빙) 슈가슈가룬' → ('슈가슈가룬', 'dub'). 매칭은 앞의 값으로 한다."""
    m = VERSION_RE.search(title)
    if not m:
        return title.strip(), None
    word = m[1] or m[2]
    base = VERSION_RE.sub("", title).strip()
    return base, {"더빙": "dub", "자막": "sub", "무삭제": "uncut"}[word]


def parse_item_page(html: str, *, laftel_id: int, url: str) -> CollectedItem | None:
    soup = BeautifulSoup(html, "lxml")
    og = soup.find("meta", attrs={"property": "og:title"})
    raw_title = (og.get("content") if og else None) or (soup.title.string if soup.title else None)
    if not raw_title:
        return None   # 삭제/비공개 작품 → 건너뜀 (사이트맵 반영 지연)
    title = TITLE_SUFFIX_RE.sub("", raw_title).strip()
    base_title, version = split_version(title)
    canonical = soup.find("link", rel="canonical")
    return CollectedItem(
        external_id=f"item:{laftel_id}",
        url=(canonical.get("href") if canonical else None) or url,
        title=title[:300],
        raw_data={"laftel_id": str(laftel_id), "base_title": base_title, "version": version,
                  "platform": "laftel"},
    )
