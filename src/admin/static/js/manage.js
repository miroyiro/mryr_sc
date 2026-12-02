// 관리 화면 (#/manage, 로그인 전용).
// 5-c-1: X 계정 추가(admin)·검증·일시정지/재개(admin)·메모(editor 이상).
// 기존 표(최근 잡·소스·대상·상세)는 5-a 에서 옮긴 그대로 — 대상 표 버튼 전환·미리보기는 5-c-2.
// 버튼·폼 숨김은 편의일 뿐, 권한은 서버가 매번 검사 (401 → CSRF 403 → 역할 403).
// 오류 문구는 서버 detail.code 로 고른 고정 문구만. 서버 message 는 읽지도 그리지도 않음.
// 활성 계정 상한은 숫자로 쓰지 않는다 → 항상 /dashboard/x 의 max_active_accounts.
import { api, AuthError, isAuthed, session } from "/status/static/js/api.js";
import { STATE_LABEL, STATE_ORDER } from "/status/static/js/dashboard.js";
import { $, button, emptyRow, fmtDateTime, fmtTime, fmtUsd, fromTemplate, row, setChip } from "/status/static/js/dom.js";

const state = { page: 1, limit: 20, total: 0, targetId: null, targetHandle: "" };
const xState = { dash: null };
let onFailure = () => {};

const HANDLE_RE = /^@?[A-Za-z0-9_]{1,15}$/;     // 서버와 같은 형식. 최종 판정은 서버
const FAILED = "처리하지 못했습니다. 잠시 후 다시 시도해 주세요";

// write_router.py 의 detail.code 전부 (tests/test_frontend_contract.py 가 서버 code 집합과 정확히 비교)
export const ERROR_MESSAGES = {
  invalid_handle: "핸들 형식이 올바르지 않습니다 (영문·숫자·_ 1~15자)",
  unsupported_target_type: "X 계정만 추가·일시정지·재개할 수 있습니다",
  invalid_status: "바꿀 수 없는 상태입니다 (수집 중·일시정지만 가능)",
  source_not_found: "X 소스가 등록되어 있지 않습니다",
  x_user_not_found: "X에서 이 계정을 찾을 수 없습니다",
  target_not_found: "대상을 찾을 수 없습니다. 목록을 새로 불러와 주세요",
  x_budget_not_set: "X 월 예산이 설정되지 않아 추가할 수 없습니다",
  x_budget_exceeded: "이번 달 X 예산을 다 써서 추가할 수 없습니다",
  duplicate_target: "이미 등록된 계정입니다",
  account_limit_reached: (max) => (max
    ? "활성 계정이 " + max + "개로 가득 찼습니다. 다른 계정을 일시정지한 뒤 다시 시도해 주세요"
    : "활성 계정 상한에 도달했습니다. 다른 계정을 일시정지한 뒤 다시 시도해 주세요"),
  lookup_daily_limit: "오늘 계정 조회 한도에 도달했습니다. 내일 다시 시도해 주세요",
  x_api_error: "X API 응답에 실패했습니다. 잠시 후 다시 시도해 주세요",
  x_token_not_set: "X API 토큰이 설정되지 않았습니다 (서버 설정 필요)",
};

// code 가 없을 때 HTTP 상태로 고르는 문구
const STATUS_MESSAGES = {
  403: "권한이 없거나 세션이 바뀌었습니다. 새로고침 후 다시 시도해 주세요",
  422: "입력값을 확인해 주세요",
};

// 메모·검증(verify) 은 code 없는 기존 응답 → 상태 기준
const WRITE_ERRORS = {
  400: "이 대상은 여기서 검증할 수 없습니다 (X 계정만)",
  403: STATUS_MESSAGES[403],
  404: "대상을 찾을 수 없습니다",
  409: "이 소스의 월 예산(monthly_budget_usd)이 설정되지 않아 검증할 수 없습니다",
  422: "입력값을 확인해 주세요 (메모는 500자까지)",
};

function messageFor(status, code) {
  const m = ERROR_MESSAGES[code];
  if (typeof m === "function") return m(xState.dash ? xState.dash.max_active_accounts : null);
  return m || STATUS_MESSAGES[status] || FAILED;
}

function setMsg(id, text, ok) {
  $(id).textContent = text || "";
  $(id).classList.toggle("ok", !!ok);
}

const isAdmin = () => !!(session.me && session.me.role === "admin");
const activeCount = (d) => d.accounts.filter((a) => a.status === "active").length;

/** 처리 중에는 누른 버튼 하나만 disabled + aria-busy (다른 버튼은 그대로) */
async function withBusy(btn, fn) {
  if (btn.disabled) return;
  const hadFocus = document.activeElement === btn;
  btn.disabled = true;                            // disabled 되면 브라우저가 포커스를 body 로 보냄 → 끝나고 되돌림
  btn.setAttribute("aria-busy", "true");
  try {
    await fn();
  } finally {
    btn.disabled = false;
    btn.removeAttribute("aria-busy");
    const lost = !document.activeElement || document.activeElement === document.body;
    if (hadFocus && lost && btn.isConnected) btn.focus();
  }
}

/** 쓰기 호출: { status, data, code }. 401 은 로그인 화면으로 넘기고 null, 5xx·네트워크는 status 0 */
async function send(path, options) {
  try {
    return await api(path, { ...options, codes: true });
  } catch (e) {
    if (e instanceof AuthError) { onFailure(e); return null; }
    return { status: 0, data: null, code: "" };
  }
}

// ---------------------------------------------------------------- 확인창 (<dialog>)
let confirmAction = null;
let confirmOpener = null;

function openConfirm({ title, line1, line2, warn, okText, opener, onOk }) {
  $("confirm-title").textContent = title;
  $("confirm-line1").textContent = line1;
  $("confirm-line2").textContent = line2 || "";
  $("confirm-warn").textContent = warn || "";
  $("confirm-warn").hidden = !warn;
  $("confirm-ok").textContent = okText;
  confirmAction = onOk;
  confirmOpener = opener;
  $("confirm-dialog").showModal();
  $("confirm-cancel").focus();                    // 기본 포커스는 '취소' (비용 발생 버튼을 Enter 한 번에 누르지 않게)
}

function restoreFocus(fallbackId) {
  if (confirmOpener && confirmOpener.isConnected) confirmOpener.focus();
  else if (fallbackId) $(fallbackId).focus();
}

function budgetLine(d) {
  return "현재 최악 추정 " + fmtUsd(d.worst_case_month_usd) + "/월 · 예산 "
    + (d.monthly_budget_usd === null || d.monthly_budget_usd === undefined ? "미설정" : fmtUsd(d.monthly_budget_usd));
}

// ---------------------------------------------------------------- X 계정 관리 목록
function verifiedText(a) {
  return a.is_verified ? "검증됨" : "미검증";
}

function renderXManage(d) {
  xState.dash = d;
  const max = d.max_active_accounts;
  $("xmanage-cap").textContent = "활성 " + activeCount(d) + " / " + max + " · 이번 달 추정 사용 "
    + fmtUsd(d.est_spent_usd) + " · " + budgetLine(d);
  const admin = isAdmin();
  const sorted = [...d.accounts].sort((a, b) =>
    (STATE_ORDER.indexOf(a.state) - STATE_ORDER.indexOf(b.state)) || a.handle.localeCompare(b.handle));
  $("xmanage-list").replaceChildren(...sorted.map((a) => {
    const label = STATE_LABEL[a.state] || a.state;
    const node = fromTemplate("tpl-xmanage", {
      handle: "@" + a.handle, state: label, verified: verifiedText(a),
      error: a.last_error_type ? a.last_error_type + " · " + fmtTime(a.last_error_at) : "없음",
    });
    node.dataset.id = String(a.id);
    setChip(node.querySelector('[data-f="state"]'), STATE_LABEL[a.state] ? a.state : "", label);
    const actions = node.querySelector('[data-f="actions"]');
    const add = (text, cls, fn) => {
      const b = button(text, () => fn(b));
      b.setAttribute("aria-label", "@" + a.handle + " " + text);
      if (cls) b.classList.add(cls);
      actions.appendChild(b);
    };
    if (admin && !a.is_verified) add("검증", "", (b) => confirmVerify(a.id, a.handle, b, reportList(a.id)));
    if (admin && a.status === "active") add("일시정지", "btn-warn", (b) => setStatus(a, "paused", b));
    if (admin && a.status === "paused") add("재개", "", (b) => setStatus(a, "active", b));
    add("메모", "btn-ghost", () => openTarget(a.id));
    return node;
  }));
  $("xmanage-empty").hidden = d.accounts.length > 0;
  $("xmanage-list").hidden = d.accounts.length === 0;
}

async function loadXManage() {
  const { data } = await api("/dashboard/x");
  renderXManage(data.data);
}

/** 쓰기 뒤 목록 다시 그림 + 같은 계정 카드의 첫 버튼으로 포커스 (눌렀던 버튼은 새로 그려져 사라짐) */
async function refreshXManage(focusId) {
  try {
    await loadXManage();
  } catch (e) {
    if (e instanceof AuthError) return onFailure(e);
    setMsg("xmanage-msg", FAILED);
    return;
  }
  if (focusId !== undefined) {
    const card = $("xmanage-list").querySelector('[data-id="' + String(Number(focusId)) + '"]');
    const first = card && card.querySelector("button");
    if (first) first.focus();
  }
}

function reportList(id) {
  return async (ok, text) => {
    setMsg("xmanage-msg", text, ok);
    if (ok) await refreshXManage(id);
  };
}

async function setStatus(a, next, btn) {
  setMsg("xmanage-msg", "");
  await withBusy(btn, async () => {
    const r = await send("/targets/" + encodeURIComponent(a.id), { method: "PATCH", body: { status: next } });
    if (!r) return;
    if (r.status === 200) {
      setMsg("xmanage-msg", "@" + a.handle + (next === "paused" ? " 일시정지했습니다" : " 재개했습니다"), true);
      await refreshXManage(a.id);
      await loadTargets().catch(() => {});        // 아래 대상 표의 상태도 맞춤 (실패해도 목록 결과는 그대로)
    } else {
      if (r.code === "account_limit_reached") await refreshXManage(a.id);   // 상한 숫자는 최신 값으로
      setMsg("xmanage-msg", "@" + a.handle + ": " + messageFor(r.status, r.code));
    }
  });
}

function confirmVerify(id, handle, btn, report) {
  const d = xState.dash;
  openConfirm({
    title: "@" + handle + " 검증",
    line1: "검증하면 다음 수집부터 이 계정의 글을 읽습니다 (유료 API · 글 1건당 "
      + (d ? "$" + d.cost_per_read_usd : "-") + ")",
    line2: d ? budgetLine(d) : "",
    okText: "검증 (수집 시작)",
    opener: btn,
    onOk: () => withBusy(btn, async () => {
      const r = await send("/targets/" + encodeURIComponent(id) + "/verify", { method: "POST" });
      if (!r) return;
      const ok = r.status === 200;
      await report(ok, ok ? "@" + handle + " 검증했습니다 — 다음 수집부터 시작됩니다"
        : WRITE_ERRORS[r.status] || STATUS_MESSAGES[r.status] || FAILED);
    }),
  });
}

// ---------------------------------------------------------------- X 계정 추가
async function onAddSubmit(ev) {
  ev.preventDefault();
  const btn = $("xadd-submit");
  const input = $("xadd-handle");
  if (btn.disabled) return;
  const raw = input.value.trim();
  if (!HANDLE_RE.test(raw)) {                     // 형식이 틀리면 서버를 부르지 않음 (조회 비용 X)
    input.setAttribute("aria-invalid", "true");
    setMsg("xadd-msg", ERROR_MESSAGES.invalid_handle);
    input.focus();
    return;
  }
  input.removeAttribute("aria-invalid");
  setMsg("xadd-msg", "");
  const handle = raw.replace(/^@/, "");
  let d = null;
  await withBusy(btn, async () => {               // 확인창 숫자는 열 때마다 새로 받은 값
    try {
      const res = await api("/dashboard/x");
      d = res.data.data;
    } catch (e) {
      if (e instanceof AuthError) return onFailure(e);
      setMsg("xadd-msg", FAILED);
    }
  });
  if (!d) return;
  renderXManage(d);
  const n = activeCount(d);
  const max = d.max_active_accounts;
  const warns = [];
  if (n >= max) warns.push("활성 계정이 상한(" + max + "개)에 도달해 추가가 거부됩니다");
  if (d.budget_state === "unset") warns.push(ERROR_MESSAGES.x_budget_not_set);
  if (d.budget_state === "over") warns.push(ERROR_MESSAGES.x_budget_exceeded);
  openConfirm({
    title: "@" + handle + " 추가",
    line1: "조회 비용 " + fmtUsd(d.lookup_cost_usd) + " · 현재 " + n + " / " + max
      + " · 최악 월 추정 +" + fmtUsd(d.worst_case_per_account_usd),
    line2: budgetLine(d),
    warn: warns.join(" · "),
    okText: "추가 (조회 비용 발생)",
    opener: btn,
    onOk: () => doAdd(handle, btn),
  });
}

async function doAdd(handle, btn) {
  await withBusy(btn, async () => {
    const r = await send("/targets", { method: "POST", body: { target_type: "x_account", value: handle } });
    if (!r) return;
    if (r.status === 201) {
      $("xadd-handle").value = "";
      setMsg("xadd-msg", "@" + handle + " 추가됨 — 검증 후 수집이 시작됩니다", true);
      await refreshXManage();
      await loadTargets().catch(() => {});
    } else {
      if (r.code === "invalid_handle") $("xadd-handle").setAttribute("aria-invalid", "true");
      if (r.code === "account_limit_reached") await refreshXManage();       // 상한 숫자는 최신 값으로
      setMsg("xadd-msg", messageFor(r.status, r.code));
    }
  });
}

function renderRole() {
  const admin = isAdmin();
  $("xadd-form").hidden = !admin;
  $("xadd-editor-note").hidden = admin;
  setMsg("xadd-msg", "");
  setMsg("xmanage-msg", "");
}

// ---------------------------------------------------------------- 기존 표 (5-a 이전)
async function loadJobs() {
  const { data } = await api("/dashboard");
  $("dash-jobs").replaceChildren(...(data.recent_jobs.length
    ? data.recent_jobs.map((j) => row([j.id, j.source_name, j.status, j.collected_count, j.duplicate_count,
        j.error_count, fmtDateTime(j.started_at), fmtDateTime(j.finished_at)]))
    : [emptyRow(8, "아직 실행된 잡이 없습니다")]));
  const errs = data.error_counts || [];
  $("dash-errors").replaceChildren(...(errs.length
    ? errs.map((e) => row([e.type, e.count])) : [emptyRow(2, "미해결 에러 없음")]));
}

async function loadSourceTable() {
  const { data } = await api("/sources");
  $("sources-body").replaceChildren(...(data.length
    ? data.map((s) => row([s.name, s.type, s.enabled ? "켜짐" : "꺼짐", s.last_job_status || "-",
        s.monthly_budget_usd ?? "미설정"]))
    : [emptyRow(5, "수집 준비 중")]));
}

async function loadTargets() {
  const { data } = await api("/targets?page=" + state.page + "&limit=" + state.limit);
  state.total = data.meta.total;
  $("target-detail").hidden = true;
  $("targets-body").replaceChildren(...(data.data.length
    ? data.data.map((t) => row(
        [t.id, t.source_name, t.target_type, t.value, t.status, t.is_verified ? "검증됨" : "미검증"],
        button("상세", () => openTarget(t.id))))            // 행 클릭 대신 버튼 → 키보드로도 열림
    : [emptyRow(7, "등록된 수집 대상이 없습니다")]));
  const pages = Math.max(1, Math.ceil(state.total / state.limit));
  $("page-info").textContent = state.page + " / " + pages;
  $("btn-prev").disabled = state.page <= 1;
  $("btn-next").disabled = state.page >= pages;
}

const DETAIL_LABELS = {
  id: "ID", source_name: "소스", target_type: "타입", handle: "X 핸들", value: "값", status: "상태",
  is_verified: "검증", crawl_interval_sec: "수집 간격(초)", last_crawled_at: "마지막 수집",
  admin_note: "메모", verified_by: "검증자 ID", verified_at: "검증 시각", created_at: "등록",
};

async function openTarget(id, { focus = true } = {}) {
  try {
    const { status, data } = await api("/targets/" + encodeURIComponent(id));
    if (status !== 200) return;
    const items = [];
    for (const [key, label] of Object.entries(DETAIL_LABELS)) {
      if (!(key in data)) continue;
      const dt = document.createElement("dt"); dt.textContent = label;
      const dd = document.createElement("dd");
      const v = data[key];
      dd.textContent = key.endsWith("_at") ? fmtDateTime(v) : v === null ? "-" : String(v);
      items.push(dt, dd);
    }
    $("target-detail-list").replaceChildren(...items);
    $("target-detail").hidden = false;
    renderEdit(data);
    if (focus) $("target-detail-title").focus();
  } catch (e) {
    onFailure(e);
  }
}

function renderEdit(t) {
  state.targetId = t.id;
  state.targetHandle = String(t.handle || t.value || "").replace(/^@/, "");
  $("note-input").value = t.admin_note || "";     // value 는 텍스트로만 들어감 (HTML 해석 X)
  $("btn-verify").hidden = !(isAdmin() && t.target_type === "x_account" && !t.is_verified);
  setMsg("edit-msg", "");
}

async function saveNote(btn) {
  const id = state.targetId;
  await withBusy(btn, async () => {
    const r = await send("/targets/" + encodeURIComponent(id) + "/note",
      { method: "PATCH", body: { admin_note: $("note-input").value } });
    if (!r) return;
    if (r.status === 200) {
      await openTarget(id, { focus: false });     // 서버가 저장한 값으로 다시 그림
      setMsg("edit-msg", "메모를 저장했습니다", true);
    } else {
      setMsg("edit-msg", WRITE_ERRORS[r.status] || FAILED);
    }
  });
}

export async function loadManage() {
  if (!isAuthed()) throw new AuthError();
  renderRole();
  await Promise.all([loadXManage(), loadJobs(), loadSourceTable(), loadTargets()]);
}

export function initManage(failureHandler) {
  onFailure = failureHandler;
  $("btn-prev").addEventListener("click", () => { state.page -= 1; loadTargets().catch(onFailure); });
  $("btn-next").addEventListener("click", () => { state.page += 1; loadTargets().catch(onFailure); });
  $("btn-note-save").addEventListener("click", () => saveNote($("btn-note-save")));
  $("btn-verify").addEventListener("click", () => {
    const id = state.targetId;
    confirmVerify(id, state.targetHandle, $("btn-verify"), async (ok, text) => {
      if (ok) await openTarget(id, { focus: false });
      setMsg("edit-msg", text, ok);
      if (ok) await refreshXManage();
    });
  });
  $("xadd-form").addEventListener("submit", onAddSubmit);
  $("xadd-handle").addEventListener("input", () => $("xadd-handle").removeAttribute("aria-invalid"));

  const dlg = $("confirm-dialog");
  $("confirm-cancel").addEventListener("click", () => { confirmAction = null; dlg.close("cancel"); });
  $("confirm-ok").addEventListener("click", () => dlg.close("ok"));
  dlg.addEventListener("close", () => {          // 버튼·ESC 모두 여기로. ESC 는 returnValue 가 "ok" 가 아님
    const run = dlg.returnValue === "ok" ? confirmAction : null;
    confirmAction = null;
    dlg.returnValue = "";
    restoreFocus("xmanage-title");
    if (run) run();
  });
}
