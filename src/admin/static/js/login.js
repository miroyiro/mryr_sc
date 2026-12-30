// 5-b 로그인 화면 (#/login).
// - 오류는 role="alert" 영역(#login-msg) 하나에 고정 문구로만. 서버 본문은 그리지 않음.
// - 입력칸은 aria-describedby="login-msg" 로 오류 문구와 연결, 실패 시 aria-invalid.
// - 제출 중에는 버튼 disabled + aria-busy → 중복 제출 방지.
import { api, AuthError, session } from "/status/static/js/api.js";
import { $ } from "/status/static/js/dom.js";

export const LOGIN_MESSAGES = {
  401: "아이디 또는 비밀번호가 올바르지 않습니다",
  429: "로그인 시도가 너무 많습니다. 15분 뒤 다시 시도해 주세요",
  failed: "로그인하지 못했습니다. 잠시 후 다시 시도해 주세요",   // 네트워크·5xx·그 밖의 응답
  empty: "아이디와 비밀번호를 입력해 주세요",
  expired: "다시 로그인해 주세요",                                // 로그인 상태였는데 401 (세션 만료)
  required: "로그인이 필요합니다",                                // PUBLIC_READ=false 또는 관리 화면 직접 진입
};

let submitting = false;

function setInvalid(on) {
  for (const id of ["login-username", "login-password"]) {
    if (on) $(id).setAttribute("aria-invalid", "true");
    else $(id).removeAttribute("aria-invalid");
  }
}

export function setLoginMessage(text) {
  $("login-msg").textContent = text || "";
}

// 로그인 화면을 보여 준 직후 호출: 안내 문구·공개 화면 복귀 링크·포커스.
export function prepareLogin(notice, publicRead) {
  setInvalid(false);
  setLoginMessage(notice);
  $("login-back").hidden = !publicRead;                    // PUBLIC_READ=false 면 돌아갈 공개 화면이 없음
  $("login-password").value = "";
  $("login-username").focus();
}

export function initLogin(onSuccess) {
  $("login-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (submitting) return;                                // Enter 연타 등 중복 제출 방지
    const f = ev.target;
    const submit = f.querySelector('button[type="submit"]');
    if (!f.username.value.trim() || !f.password.value) {   // 브라우저 말풍선 대신 같은 alert 영역에 안내
      setLoginMessage(LOGIN_MESSAGES.empty);
      (f.username.value.trim() ? f.password : f.username).focus();
      return;
    }
    submitting = true;
    setLoginMessage("");
    setInvalid(false);
    submit.disabled = true;
    submit.setAttribute("aria-busy", "true");
    let message = "";
    try {
      const { status, data } = await api("/login", {
        method: "POST", body: { username: f.username.value, password: f.password.value },
      });
      if (status === 200 && data) {
        f.password.value = "";
        session.me = data;
        onSuccess();
        return;
      }
      message = LOGIN_MESSAGES[status] || LOGIN_MESSAGES.failed;
    } catch (e) {
      message = e instanceof AuthError ? LOGIN_MESSAGES[401] : LOGIN_MESSAGES.failed;
    } finally {
      submitting = false;
      submit.disabled = false;
      submit.removeAttribute("aria-busy");
    }
    f.password.value = "";
    setInvalid(message === LOGIN_MESSAGES[401]);
    setLoginMessage(message);
    f.password.focus();
  });
}
