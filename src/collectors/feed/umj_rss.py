"""UMJ(Universal Music Japan) 아티스트 RSS 컬렉터. 규약: UmjRssCollector(source, client=None) · collect(target, params) · aclose().

- target: target_type='rss_feed', value = 피드 URL 전체 (아티스트 1명 = 대상 1개).
  URL 은 관리자가 실응답으로 확인해 등록한 값만 쓴다 — 여기서 slug 로 조합하지 않는다.
- 저장: 제목·날짜·URL 만. content·images·author 는 항상 None (본문·이미지 복사 금지).
- external_id = guid(Atom 은 id) → 없으면 정규화한 link. 100자 넘으면 'sha256:' + 40자 (raw_item.external_id 길이).
  중복 방지는 raw_item (source_id, external_id) UNIQUE + hash(url·title·content·published_at) 그대로:
  같은 글 재수집 = duplicate, 제목·날짜가 고쳐지면 changed(재가공). content 는 늘 None 이라 해시에 영향 없음.
- 피드 형식: RSS 2.0 · Atom · RSS 1.0(RDF) — 네임스페이스와 상관없이 태그 이름(localname)으로 읽는다.
- 실패: 404·410 → FeedGone(대상 broken) / XML 아님·피드 아님 → LayoutChanged(대상 broken)
        항목 0건 → 정상 완료 + 경고 로그 / 필수값(제목·링크·날짜) 빠진 항목 → 그 항목만 건너뜀 + 경고 로그
- robots.txt·Crawl-delay·요청 간격(config.delay_ms)·재시도는 BaseScraper 그대로. 하루 1회는 스케줄(cron)로.
- 아티스트 목록 시드: src/config/umj_artists.json (feed_url 은 확인 전 null)
- 2026-12-01: UMJ 사이트가 Incapsula 봇 차단으로 robots.txt 에 403 → RobotsDisallowed, 피드 요청 0건.
  대상은 broken 이 아니라 그대로 (잡만 failed · robots_disallow). 우회하지 않는다 → 지금은 구조만, 실행 안 함.
"""
import hashlib
import logging
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

import httpx

from src.collectors.scraping.base_scraper import BaseScraper, FeedGone, LayoutChanged
from src.collectors.types import CollectedItem, CollectResult
from src.models import ScrapeTarget
from src.models.enums import TargetType
from src.utils.time import ensure_kst

log = logging.getLogger(__name__)

JST = ZoneInfo("Asia/Tokyo")   # 시간대 없는 날짜는 일본 사이트 기준으로 해석
EXTERNAL_ID_MAX = 100          # raw_item.external_id VARCHAR(100)
TITLE_MAX = 300
GONE_STATUS = (404, 410)


class UmjRssCollector(BaseScraper):
    source_name = "umj"
    store_content = False
    default_delay_ms = 5000      # config.delay_ms 가 우선 (0007 에서 5000)

    async def collect(self, target: ScrapeTarget | None, params: dict | None = None) -> CollectResult:
        if target is None or target.target_type != TargetType.RSS_FEED:
            raise ValueError("umj 는 target_type='rss_feed' 대상이 필요함")
        url = (target.value or "").strip()
        if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).netloc:
            raise ValueError(f"umj 대상 value 는 피드 URL 전체여야 함: {url!r}")

        try:
            resp = await self.fetch(url)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in GONE_STATUS:
                raise FeedGone(f"{url} → {exc.response.status_code}") from exc
            raise

        kind, entries = _entries(resp.content, url)
        items, skipped = [], 0
        for el in entries:
            item = _to_item(el, kind, url)
            if item is None:
                skipped += 1
                continue
            items.append(self.sanitize(item))

        if skipped:
            log.warning("umj: %s 필수값(제목·링크·날짜) 없는 항목 %d건 건너뜀", url, skipped)
        if not items:
            log.warning("umj: %s 항목 0건 (피드 %d개 중)", url, len(entries))
        return CollectResult(items=items)   # last_seen 안 씀: RSS 는 since 가 없고 중복은 upsert 가 막음


# ---------------------------------------------------------------- 파싱
def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _child(el, name: str):
    return next((c for c in el if _local(c.tag) == name), None)


def _text(el, *names: str) -> str | None:
    """names 순서대로 처음 값이 있는 자식의 텍스트 (앞뒤 공백 제거)."""
    for name in names:
        c = _child(el, name)
        if c is not None and c.text and c.text.strip():
            return c.text.strip()
    return None


def _entries(xml_bytes: bytes, url: str) -> tuple[str, list]:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise LayoutChanged(f"{url}: XML 아님 ({exc})") from exc
    kind = _local(root.tag)
    if kind == "rss":
        channel = _child(root, "channel")
        if channel is None:
            raise LayoutChanged(f"{url}: rss 에 channel 없음")
        return "rss", [c for c in channel if _local(c.tag) == "item"]
    if kind == "feed":
        return "atom", [c for c in root if _local(c.tag) == "entry"]
    if kind == "RDF":
        return "rdf", [c for c in root if _local(c.tag) == "item"]
    raise LayoutChanged(f"{url}: 피드 아님 (루트 <{kind}>)")


def _atom_link(el) -> str | None:
    for c in el:
        if _local(c.tag) == "link" and c.get("rel", "alternate") == "alternate" and c.get("href"):
            return c.get("href").strip()
    return None


def _to_item(el, kind: str, feed_url: str) -> CollectedItem | None:
    """필수값(제목·링크·날짜)이 하나라도 없거나 날짜를 못 읽으면 None."""
    title = _text(el, "title")
    if kind == "atom":
        link = _atom_link(el)
        ident = _text(el, "id")
        published = _parse_date(_text(el, "published", "updated"))
    else:
        link = _text(el, "link")
        ident = _text(el, "guid")
        published = _parse_date(_text(el, "pubDate", "date"))    # date = dc:date (RDF·일부 RSS)
    if not title or not link or published is None:
        return None
    return CollectedItem(
        external_id=_external_id(ident or _normalize_link(link)),
        url=link,
        title=title[:TITLE_MAX],
        content=None,
        images=None,
        published_at=published,
        raw_data={"feed_url": feed_url, "format": kind},
    )


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)                           # RSS: RFC 822
    except (TypeError, ValueError, IndexError):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))   # Atom·dc:date: ISO 8601
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=JST)
    return ensure_kst(dt)


_TRACKING_PREFIXES = ("utm_",)
_TRACKING_KEYS = {"fbclid", "gclid"}


def _normalize_link(link: str) -> str:
    """guid 없을 때 external_id 용: fragment·추적 쿼리 제거 (같은 글이 다른 글로 잡히는 것 방지)."""
    p = urlsplit(link)
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not k.startswith(_TRACKING_PREFIXES) and k not in _TRACKING_KEYS]
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(query), ""))


def _external_id(value: str) -> str:
    if len(value) <= EXTERNAL_ID_MAX:
        return value
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:40]
