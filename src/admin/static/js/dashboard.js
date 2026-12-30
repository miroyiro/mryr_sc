// 5-a 공개 대시보드. 로그인 여부와 무관하게 Public 응답 필드만 읽는다
// (로그인 응답에 더 있는 필드도 여기서는 안 씀 → tests/test_frontend_contract.py 가 필드 이름으로 검사).
import { api, AuthError } from "/status/static/js/api.js";
import { $, fmtCount, fmtDateTime, fmtTime, fmtUsd, fromTemplate, setChip, setMeter } from "/status/static/js/dom.js";

// 상태 칩 순서 고정: 사람이 멈춘 것 → 오류 → 검증 대기 → 수집 중 (서버 account_state 와 같은 우선순위)
export const STATE_ORDER = ["paused", "error", "pending", "collecting"];
export const STATE_LABEL = { paused: "일시정지", error: "오류", pending: "검증 대기", collecting: "수집 중" };

const BUDGET_STATE = {
  unset: ["paused", "예산 미설정"],
  ok: ["collecting", "예산 여유"],
  warn: ["pending", "예산 80% 이상 사용"],
  over: ["error", "예산 한도 도달 · 수집 중지"],
};

const SOURCE_LABEL = { kopis: "KOPIS 공연", anissia: "Anissia 애니 편성", tmdb: "TMDB 영화·드라마" };

function sourceState(card) {
  if (!card.enabled) return ["paused", "꺼짐"];
  switch (card.last_job_status) {
    case "failed": return ["error", "오류"];
    case "running":
    case "queued": return ["brand", "수집 중"];
    case "completed": return ["collecting", "정상"];
    default: return ["paused", "대기"];
  }
}

// --- 섹션 상태 (로딩·오류·본문). 한 섹션이 실패해도 다른 섹션은 그대로 보임 ---
function xMode(mode) {
  $("x-loading").hidden = mode !== "loading";
  $("x-error").hidden = mode !== "error";
  $("x-body").hidden = mode !== "body";
  $("x-title").parentElement.parentElement.setAttribute("aria-busy", String(mode === "loading"));
}

function sourcesMode(mode) {
  $("sources-loading").hidden = mode !== "loading";
  $("sources-error").hidden = mode !== "error";
  $("source-cards").hidden = mode !== "body";
  if (mode !== "body") $("sources-empty").hidden = true;
  $("sources-title").parentElement.parentElement.setAttribute("aria-busy", String(mode === "loading"));
}

// --- X 영역 ---
function renderX(d) {
  const accounts = d.accounts || [];
  $("x-month").textContent = d.month + " 기준";
  // N = 상한 계산과 같은 정의: status 가 active 인 계정 (검증 대기 포함, 일시정지·고장 제외)
  $("x-active").textContent = String(accounts.filter((a) => a.status === "active").length);
  $("x-max").textContent = String(d.max_active_accounts);

  $("x-spent").textContent = fmtUsd(d.est_spent_usd);
  const hasBudget = typeof d.monthly_budget_usd === "number";
  $("x-budget").textContent = hasBudget ? " / " + fmtUsd(d.monthly_budget_usd) : "";
  const meter = $("x-meter");
  meter.hidden = typeof d.budget_used_pct !== "number";
  if (!meter.hidden) setMeter(meter, d.budget_used_pct);
  const [kind, text] = BUDGET_STATE[d.budget_state] || BUDGET_STATE.unset;
  setChip($("x-budget-state"), kind, hasBudget && typeof d.budget_used_pct === "number"
    ? text + " · " + d.budget_used_pct + "%" : text);

  for (const li of $("x-chips").children) {
    const n = accounts.filter((a) => a.state === li.dataset.state).length;
    li.querySelector("[data-count]").textContent = String(n);
    li.classList.toggle("is-zero", n === 0);
  }

  const sorted = [...accounts].sort((a, b) =>
    (STATE_ORDER.indexOf(a.state) - STATE_ORDER.indexOf(b.state)) || a.handle.localeCompare(b.handle));
  $("x-accounts").replaceChildren(...sorted.map((a) => {
    const label = STATE_LABEL[a.state] || a.state;
    const node = fromTemplate("tpl-account", {
      handle: "@" + a.handle, state: label,
      collected: fmtCount(a.month_collected) + "건", last_run: fmtTime(a.last_run_at),
    });
    setChip(node.querySelector('[data-f="state"]'), STATE_LABEL[a.state] ? a.state : "", label);
    return node;
  }));
  $("x-empty").hidden = accounts.length > 0;
  $("x-accounts").hidden = accounts.length === 0;

  $("x-footnote").textContent = "사용액은 읽은 글 수 × " + "$" + d.cost_per_read_usd + " 로 계산한 추정치입니다"
    + (d.lookup_cost_included ? "" : " · 계정 조회 비용은 포함되지 않습니다");
}

async function loadX() {
  xMode("loading");
  try {
    const { data } = await api("/dashboard/x");
    renderX(data.data);
    xMode("body");
  } catch (e) {
    if (e instanceof AuthError) throw e;
    xMode("error");
  }
}

// --- 소스 카드 ---
function renderSources(d) {
  const started = fmtDateTime(d.started_at);
  $("sources-started").textContent = "가동 시작 " + started;
  const cards = d.sources || [];
  $("source-cards").replaceChildren(...cards.map((c) => {
    const [kind, text] = sourceState(c);
    const node = fromTemplate("tpl-source", {
      name: SOURCE_LABEL[c.name] || c.name, state: text, count: fmtCount(c.collected_count),
      last_run: fmtTime(c.last_run_at), last_success: fmtTime(c.last_success_at),
    });
    setChip(node.querySelector('[data-f="state"]'), kind, text);
    return node;
  }));
  $("sources-empty").textContent = "수집 준비 중 · 가동 시작 " + started;
  $("sources-empty").hidden = cards.length > 0;
  $("source-cards").hidden = cards.length === 0;
}

async function loadSources() {
  sourcesMode("loading");
  try {
    const { data } = await api("/dashboard/sources");
    renderSources(data.data);
    sourcesMode("body");
    if (!(data.data.sources || []).length) $("source-cards").hidden = true;
  } catch (e) {
    if (e instanceof AuthError) throw e;
    sourcesMode("error");
  }
}

/** 두 영역을 동시에 받는다. 401(PUBLIC_READ=false·세션 만료)만 위로 올려 로그인 화면으로 */
export async function loadDashboard() {
  const results = await Promise.allSettled([loadX(), loadSources()]);
  const auth = results.find((r) => r.status === "rejected" && r.reason instanceof AuthError);
  if (auth) throw auth.reason;
}

export function initDashboard(onFailure) {
  const retry = { x: loadX, sources: loadSources };
  for (const b of document.querySelectorAll("[data-retry]")) {
    b.addEventListener("click", () => retry[b.dataset.retry]().catch(onFailure));
  }
}
