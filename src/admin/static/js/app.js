// 진입점 (바닐라 JS ES module, 빌드 없음). 부팅·해시 라우팅·헤더.
// 규칙: 서버 응답·사용자 입력은 전부 textContent 로만 넣는다 (innerHTML 금지 → XSS 차단).
//       오류 화면에는 고정 문구만. 서버 에러 본문·stack 은 화면에 절대 안 그림.
// 라우트는 해시(#/, #/login, #/manage) → 서버·프록시 경로는 /status (또는 / rewrite) 하나로 그대로.
import { api, AuthError, isAuthed, session } from "/status/static/js/api.js";
import { initDashboard, loadDashboard } from "/status/static/js/dashboard.js";
import { $ } from "/status/static/js/dom.js";
import { initLogin, LOGIN_MESSAGES, prepareLogin } from "/status/static/js/login.js";
import { initManage, loadManage } from "/status/static/js/manage.js";
import { initReview, loadReview } from "/status/static/js/review.js";
import { initConfirm } from "/status/static/js/ui.js";

const VIEWS = { dashboard: "view-dashboard", login: "view-login", review: "view-review", manage: "view-manage" };
const LOADERS = { dashboard: loadDashboard, review: loadReview, manage: loadManage };
let retryFn = null;

function currentRoute() {
  const h = location.hash;
  if (!h.startsWith("#/")) return "dashboard";          // #main(본문 바로가기) 같은 앵커는 라우트 아님
  const name = h.slice(2).split("?")[0];
  return name === "" ? "dashboard" : (name in VIEWS ? name : "dashboard");
}

function showOnly(route) {
  for (const [name, id] of Object.entries(VIEWS)) $(id).hidden = name !== route;
  for (const a of document.querySelectorAll(".top-nav a")) {
    if (a.dataset.route === route) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
}

function setLoading(on) {
  $("loading").hidden = !on;
  if (on) $("error").hidden = true;
}

function showError(fn) {
  setLoading(false);
  retryFn = fn;
  for (const id of Object.values(VIEWS)) $(id).hidden = true;
  $("error").hidden = false;
}

function renderHeader() {
  const authed = isAuthed();
  document.body.classList.toggle("authed", authed);
  $("who-name").textContent = authed ? session.me.username + " (" + session.me.role + ")" : "";
  $("btn-logout").hidden = !authed;
  $("btn-login").hidden = authed;
}

function showLogin(message) {
  setLoading(false);
  $("error").hidden = true;
  showOnly("login");
  prepareLogin(message, !!(session.me && session.me.public_read));   // 보인 뒤 문구 → role=alert 가 읽힘
}

let loginNotice = "";
let returnTo = "";                                         // 로그인 성공 뒤 돌아갈 라우트 ("" = #/)

// 로그인 뒤 복귀 대상은 알려진 라우트만 (임의 해시·외부 주소로 보내지 않음)
const safeReturn = (name) => (name in LOADERS ? name : "");

function goLogin(notice, from) {
  loginNotice = notice || "";
  returnTo = safeReturn(from || "");
  if (location.hash === "#/login") route();
  else location.hash = "#/login";                         // hashchange → route()
}

function afterLogin() {
  renderHeader();
  const target = returnTo && returnTo !== "dashboard" ? "#/" + returnTo : "#/";
  returnTo = "";
  if (location.hash === target) route();
  else location.hash = target;
}

function handleFailure(e) {
  if (e instanceof AuthError) {
    // 로그인 상태였는데 401 → 세션 만료. 아니면 PUBLIC_READ=false 등으로 로그인이 필요한 경우
    const expired = isAuthed();
    const from = currentRoute();
    session.me = { authenticated: false, public_read: session.me ? session.me.public_read : false };
    renderHeader();
    goLogin(expired ? LOGIN_MESSAGES.expired : LOGIN_MESSAGES.required, from === "login" ? "" : from);
  } else {
    showError(route);
  }
}

async function route() {
  const name = currentRoute();
  if (name === "login") {
    if (isAuthed()) { location.hash = "#/"; return; }
    showLogin(loginNotice);
    loginNotice = "";
    return;
  }
  returnTo = "";                                           // 로그인 화면을 떠나면 이전 복귀 대상은 버림 (아래 goLogin 이 다시 정함)
  const loginOnly = name === "manage" || name === "review";
  if (!isAuthed() && (loginOnly || !session.me.public_read)) {
    goLogin(loginOnly ? (name === "review" ? "검수 화면은 " : "관리 화면은 ") + LOGIN_MESSAGES.required : "", name);
    return;
  }
  // 대시보드는 섹션별 스켈레톤을 보여 주므로 전체 로딩 문구는 관리 화면에서만
  if (name === "dashboard") { $("error").hidden = true; showOnly(name); }
  else { setLoading(true); for (const id of Object.values(VIEWS)) $(id).hidden = true; }
  try {
    await LOADERS[name]();
    setLoading(false);
    showOnly(name);
  } catch (e) {
    handleFailure(e);
  }
}

async function boot() {
  setLoading(true);
  try {
    session.me = (await api("/me")).data;
  } catch (_) {
    return showError(boot);
  }
  setLoading(false);
  renderHeader();
  route();
}

document.addEventListener("DOMContentLoaded", () => {
  $("btn-retry").addEventListener("click", () => retryFn && retryFn());
  $("btn-logout").addEventListener("click", async () => {
    try { await api("/logout", { method: "POST" }); } catch (_) { /* 실패해도 화면은 초기화 */ }
    session.me = null;
    returnTo = "";
    if (location.hash !== "#/") history.replaceState(null, "", "#/");   // 로그아웃 뒤엔 항상 #/ 에서 다시 부팅
    boot();
  });
  initDashboard(handleFailure);
  initLogin(afterLogin);
  initConfirm();
  initManage(handleFailure);
  initReview(handleFailure);
  window.addEventListener("hashchange", () => {
    // #main(본문 바로가기) 같은 일반 앵커는 무시 → 화면을 다시 불러오지 않음
    if (session.me && (location.hash === "" || location.hash.startsWith("#/"))) route();
  });
  boot();
});
