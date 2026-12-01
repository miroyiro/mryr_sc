// 관리 화면 (로그인 전용). 5-a 에서는 기존 기능(최근 잡·오류·소스·대상·메모·verify)을 그대로 옮겨 둔다.
// X 추가·일시정지·미리보기와 화면 디자인은 5-c. 버튼 숨김은 편의일 뿐, 권한은 서버가 매번 검사.
import { api, AuthError, isAuthed, session } from "/status/static/js/api.js";
import { $, button, emptyRow, fmtDateTime, row } from "/status/static/js/dom.js";

const state = { page: 1, limit: 20, total: 0, targetId: null };
let onFailure = () => {};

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
  $("note-input").value = t.admin_note || "";     // value 는 텍스트로만 들어감 (HTML 해석 X)
  $("btn-verify").hidden = !(session.me.role === "admin" && t.target_type === "x_account" && !t.is_verified);
  setEditMsg("");
}

function setEditMsg(text, ok) {
  $("edit-msg").textContent = text;
  $("edit-msg").classList.toggle("ok", !!ok);
}

const WRITE_ERRORS = {
  400: "이 대상은 여기서 검증할 수 없습니다 (X 계정만)",
  403: "권한이 없거나 세션이 바뀌었습니다. 새로고침 후 다시 시도해 주세요",
  404: "대상을 찾을 수 없습니다",
  409: "이 소스의 월 예산(monthly_budget_usd)이 설정되지 않아 검증할 수 없습니다",
  422: "입력값을 확인해 주세요 (메모는 500자까지)",
};

async function write(path, options, doneText) {
  const id = state.targetId;
  try {
    const { status } = await api(path, options);
    if (status === 200) {
      await openTarget(id, { focus: false });   // 서버가 저장한 값으로 다시 그림
      setEditMsg(doneText, true);
    } else {
      setEditMsg(WRITE_ERRORS[status] || "저장하지 못했습니다. 잠시 후 다시 시도해 주세요");
    }
  } catch (e) {
    if (e instanceof AuthError) return onFailure(e);
    setEditMsg("저장하지 못했습니다. 잠시 후 다시 시도해 주세요");   // 5xx·네트워크: 고정 문구만
  }
}

export async function loadManage() {
  if (!isAuthed()) throw new AuthError();
  await Promise.all([loadJobs(), loadSourceTable(), loadTargets()]);
}

export function initManage(failureHandler) {
  onFailure = failureHandler;
  $("btn-prev").addEventListener("click", () => { state.page -= 1; loadTargets().catch(onFailure); });
  $("btn-next").addEventListener("click", () => { state.page += 1; loadTargets().catch(onFailure); });
  $("btn-note-save").addEventListener("click", () =>
    write("/targets/" + encodeURIComponent(state.targetId) + "/note",
      { method: "PATCH", body: { admin_note: $("note-input").value } }, "메모를 저장했습니다"));
  $("btn-verify").addEventListener("click", () => {
    if (!window.confirm("이 X 계정을 검증하면 수집이 시작됩니다(유료 API). 진행할까요?")) return;
    write("/targets/" + encodeURIComponent(state.targetId) + "/verify", { method: "POST" }, "검증했습니다");
  });
}
