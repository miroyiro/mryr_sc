// 5-d KOPIS 검수 화면 (#/review, 로그인 전용). 기획팀(editor·admin) 모두 승인(O)·반려(X).
// - 서버가 고른 화이트리스트 필드만 그림 (예매처·포스터·가격·URL 은 응답에 없음).
// - 승인: 확인창 → POST approve. 게시가 실패해도 항목은 대기로 남음 → 같은 버튼으로 다시 승인 = 재시도.
// - 반려: 확인창의 사유 칸(필수). 빈 사유는 서버에 보내지 않음.
// - 오류 문구는 서버 detail.code 로 고른 고정 문구만 (review_router.py 의 code 와 정확히 같은 키 — 테스트가 비교).
import { api, AuthError, isAuthed } from "/status/static/js/api.js";
import { $, button, fromTemplate, setChip } from "/status/static/js/dom.js";
import { FAILED, openConfirm, send as sendWith, setMsg, withBusy } from "/status/static/js/ui.js";

const state = { page: 1, limit: 20, total: 0 };
let onFailure = () => {};
const send = (path, options) => sendWith(path, options, onFailure);   // 401 → 로그인 화면 (5-b)

export const REVIEW_ERRORS = {
  reason_required: "반려 사유를 입력해 주세요",
  reason_too_long: "반려 사유는 255자까지 쓸 수 있습니다",
  publish_invalid: "공연 날짜가 없어 승인할 수 없습니다",
  review_item_not_found: "항목을 찾을 수 없습니다. 목록을 새로 불러왔습니다",
  already_published: "이미 승인된 항목입니다. 목록을 새로 불러왔습니다",
  already_rejected: "이미 반려된 항목입니다. 목록을 새로 불러왔습니다",
  event_ended: "이미 끝난 공연이라 승인할 수 없습니다",
  publish_failed: "게시에 실패했습니다. 항목은 대기 상태로 남아 있으니 잠시 후 다시 승인해 주세요",
};
const STATUS_MESSAGES = {
  403: "권한이 없거나 세션이 바뀌었습니다. 새로고침 후 다시 시도해 주세요",
  422: "입력값을 확인해 주세요",
};
const RELOAD_CODES = new Set(["review_item_not_found", "already_published", "already_rejected"]);

// 규칙 판정 (can_auto_publish 를 서버가 계산). 칩은 색 + 글자 함께
const VERDICT = {
  target_auto: ["자동 게시 대상", "collecting"],
  signal: ["J-POP 신호", "pending"],
  none: ["해당 없음", "paused"],
};
const REASON_LABEL = {
  source_auto_publish_off: "자동 게시가 꺼진 소스",
  missing_title: "제목 없음",
  missing_start_at: "시작일 없음",
  missing_source_url: "원본 주소 없음",
  visit_not_y: "내한 공연 표시 없음",
  artist_unmatched: "아티스트 매칭 없음",
  vocaloid: "보컬로이드 공연",
  anime_unmatched: "작품 매칭 없음",
  no_source_rule: "규칙 없는 소스",
};

function messageFor(status, code) {
  return REVIEW_ERRORS[code] || STATUS_MESSAGES[status] || FAILED;
}

function fmtDate(iso) {
  return iso ? new Date(iso).toLocaleDateString("ko-KR", { timeZone: "Asia/Seoul" }) : "";
}

function period(it) {
  if (it.missing_dates) return "날짜 없음";
  const start = fmtDate(it.start_at);
  const end = fmtDate(it.end_at);
  return end && end !== start ? start + " ~ " + end : start;
}

function flag(text, kind) {
  const s = document.createElement("span");
  setChip(s, kind, text);
  return s;
}

function renderCard(it) {
  const [vText, vKind] = VERDICT[it.rule.verdict] || [it.rule.verdict, ""];
  const reasons = it.rule.reasons.map((r) => REASON_LABEL[r] || r);
  const node = fromTemplate("tpl-review", {
    title: it.title,
    cast: it.cast || it.cast_names.join(", ") || "-",
    period: period(it),
    venue: [it.venue, it.area].filter(Boolean).join(" · ") || "-",
    genre: [it.genre, it.visit === "Y" ? "내한" : it.visit === "N" ? "내한 아님" : null, it.performance_status]
      .filter(Boolean).join(" · ") || "-",
    reasons: reasons.length ? reasons.join(", ") : "없음",
    matched: it.artist_matched ? "있음" : "없음",
    llm: it.llm_suggestion ? String(it.llm_suggestion) : "준비 중",   // 나중에 LLM 추천이 붙을 자리
    kopis: it.kopis_id || "-",
  });
  node.dataset.id = String(it.id);
  setChip(node.querySelector('[data-f="verdict"]'), vKind, vText);

  const flags = node.querySelector('[data-f="flags"]');
  if (it.ended) flags.appendChild(flag("종료됨", "error"));
  if (it.missing_dates) flags.appendChild(flag("날짜 없음", "error"));
  if (it.rule.hard_excluded) flags.appendChild(flag("보컬로이드 주의", "pending"));

  // 승인할 수 없는 이유 → 버튼 옆 문구 + aria-describedby
  const blockId = "review-block-" + it.id;
  const block = node.querySelector('[data-f="block"]');
  block.id = blockId;
  block.textContent = it.ended ? "이미 끝난 공연이라 승인할 수 없습니다 (반려는 가능)"
    : it.missing_dates ? "날짜가 없어 승인할 수 없습니다 (반려는 가능)" : "";
  block.hidden = !block.textContent;

  const actions = node.querySelector('[data-f="actions"]');
  const ok = button("승인 (O)", () => confirmApprove(it, ok));
  ok.classList.add("btn-primary");
  ok.setAttribute("aria-label", it.title + " 승인");
  if (it.ended || it.missing_dates) {
    ok.disabled = true;
    ok.setAttribute("aria-describedby", blockId);
  }
  const no = button("반려 (X)", () => confirmReject(it, no));
  no.classList.add("btn-warn");
  no.setAttribute("aria-label", it.title + " 반려");
  actions.append(ok, no);
  return node;
}

function render(data, meta) {
  state.total = meta.total;
  $("review-list").replaceChildren(...data.map(renderCard));
  $("review-empty").hidden = data.length > 0;
  $("review-list").hidden = data.length === 0;
  $("review-count").textContent = "대기 " + meta.total + "건";
  const pages = Math.max(1, Math.ceil(state.total / state.limit));
  $("review-page").textContent = state.page + " / " + pages;
  $("review-prev").disabled = state.page <= 1;
  $("review-next").disabled = state.page >= pages;
}

async function fetchPage() {
  const { data } = await api("/review/kopis?page=" + state.page + "&limit=" + state.limit);
  if (!data.data.length && state.page > 1) {      // 마지막 장의 마지막 항목을 처리한 경우 → 앞 장으로
    state.page -= 1;
    return fetchPage();
  }
  render(data.data, data.meta);
}

/** 처리 뒤 목록 다시 받기 + 같은 자리(없으면 마지막) 카드의 첫 사용 가능한 버튼으로 포커스 */
async function reload(index) {
  try {
    await fetchPage();
  } catch (e) {
    if (e instanceof AuthError) return onFailure(e);
    setMsg("review-msg", FAILED);
    return;
  }
  const cards = [...$("review-list").children];
  const card = cards[Math.min(index, cards.length - 1)];
  const btn = card && [...card.querySelectorAll("button")].find((b) => !b.disabled);
  (btn || $("review-title")).focus();
}

const indexOf = (id) => [...$("review-list").children].findIndex((li) => li.dataset.id === String(id));

async function finish(it, r, doneText) {
  const index = Math.max(0, indexOf(it.id));
  if (r.status === 200) {
    setMsg("review-msg", doneText, true);
    await reload(index);
    return;
  }
  setMsg("review-msg", "「" + it.title + "」 " + messageFor(r.status, r.code));
  if (RELOAD_CODES.has(r.code)) await reload(index);
}

function confirmApprove(it, btn) {
  openConfirm({
    title: "승인: " + it.title,
    line1: "승인하면 미로이로 앱에 공연 일정으로 게시됩니다.",
    line2: [period(it), it.venue].filter(Boolean).join(" · "),
    warn: it.rule.hard_excluded ? "보컬로이드 공연으로 판정된 항목입니다. 한 번 더 확인해 주세요" : "",
    okText: "승인 (게시)",
    opener: btn,
    fallbackId: "review-title",
    onOk: () => withBusy(btn, async () => {
      const r = await send("/review/kopis/" + encodeURIComponent(it.id) + "/approve", { method: "POST" });
      if (r) await finish(it, r, "「" + it.title + "」 승인했습니다 — 게시됨");
    }),
  });
}

function confirmReject(it, btn) {
  openConfirm({
    title: "반려: " + it.title,
    line1: "반려하면 이 공연은 게시되지 않고 검수 목록에서 빠집니다.",
    line2: [period(it), it.venue].filter(Boolean).join(" · "),
    okText: "반려",
    opener: btn,
    fallbackId: "review-title",
    reason: true,
    onOk: (reason) => withBusy(btn, async () => {
      const r = await send("/review/kopis/" + encodeURIComponent(it.id) + "/reject",
        { method: "POST", body: { reason } });
      if (r) await finish(it, r, "「" + it.title + "」 반려했습니다");
    }),
  });
}

export async function loadReview() {
  if (!isAuthed()) throw new AuthError();
  setMsg("review-msg", "");
  await fetchPage();
}

export function initReview(failureHandler) {
  onFailure = failureHandler;
  const go = (delta) => {
    state.page += delta;
    setMsg("review-msg", "");
    fetchPage().catch((e) => (e instanceof AuthError ? onFailure(e) : setMsg("review-msg", FAILED)));
  };
  $("review-prev").addEventListener("click", () => go(-1));
  $("review-next").addEventListener("click", () => go(1));
}
