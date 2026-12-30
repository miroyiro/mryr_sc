// 관리 화면 공용 UI (5-c-1 의 manage.js 에서 옮김 → 5-d 검수 화면과 같이 씀).
// - withBusy : 처리 중엔 누른 버튼 하나만 disabled + aria-busy
// - send     : 쓰기 호출 (codes: true → detail.code 만). 401 은 로그인 화면으로
// - 확인창   : <dialog id="confirm-dialog"> 하나를 모드만 바꿔 씀. ESC = 취소, 닫히면 연 버튼으로 포커스 복귀.
//              reason: true 면 사유 입력칸(필수)을 보이고, 비어 있으면 닫지 않고 안내 (서버 요청 X)
import { api, AuthError } from "/status/static/js/api.js";
import { $ } from "/status/static/js/dom.js";

export const FAILED = "처리하지 못했습니다. 잠시 후 다시 시도해 주세요";
export const REASON_REQUIRED = "반려 사유를 입력해 주세요";

export function setMsg(id, text, ok) {
  $(id).textContent = text || "";
  $(id).classList.toggle("ok", !!ok);
}

/** 처리 중에는 누른 버튼 하나만 disabled + aria-busy (다른 버튼은 그대로) */
export async function withBusy(btn, fn) {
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

/** 쓰기 호출: { status, data, code }. 401 은 onFailure(로그인 화면)로 넘기고 null, 5xx·네트워크는 status 0 */
export async function send(path, options, onFailure) {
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
let confirmFallback = null;
let reasonMode = false;
let confirmReason = "";

export function openConfirm({ title, line1, line2, warn, okText, opener, onOk, reason = false, fallbackId = null }) {
  $("confirm-title").textContent = title;
  $("confirm-line1").textContent = line1;
  $("confirm-line2").textContent = line2 || "";
  $("confirm-warn").textContent = warn || "";
  $("confirm-warn").hidden = !warn;
  $("confirm-ok").textContent = okText;
  reasonMode = reason;
  $("confirm-reason-wrap").hidden = !reason;
  $("confirm-reason").value = "";
  $("confirm-reason").removeAttribute("aria-invalid");
  setMsg("confirm-reason-msg", "");
  confirmAction = onOk;
  confirmOpener = opener;
  confirmFallback = fallbackId;
  confirmReason = "";
  $("confirm-dialog").showModal();
  // 사유 모드는 바로 입력칸, 그 밖에는 '취소' (비용·게시가 생기는 버튼을 Enter 한 번에 누르지 않게)
  (reason ? $("confirm-reason") : $("confirm-cancel")).focus();
}

function restoreFocus() {
  if (confirmOpener && confirmOpener.isConnected) confirmOpener.focus();
  else if (confirmFallback && $(confirmFallback)) $(confirmFallback).focus();
}

export function initConfirm() {
  const dlg = $("confirm-dialog");
  $("confirm-cancel").addEventListener("click", () => { confirmAction = null; dlg.close("cancel"); });
  $("confirm-ok").addEventListener("click", () => {
    if (reasonMode) {
      const value = $("confirm-reason").value.trim();
      if (!value) {                               // 빈 사유는 닫지 않고 안내 (서버 요청 X)
        $("confirm-reason").setAttribute("aria-invalid", "true");
        setMsg("confirm-reason-msg", REASON_REQUIRED);
        $("confirm-reason").focus();
        return;
      }
      confirmReason = value;
    }
    dlg.close("ok");
  });
  $("confirm-reason").addEventListener("input", () => {
    $("confirm-reason").removeAttribute("aria-invalid");
    setMsg("confirm-reason-msg", "");
  });
  dlg.addEventListener("close", () => {          // 버튼·ESC 모두 여기로. ESC 는 returnValue 가 "ok" 가 아님
    const run = dlg.returnValue === "ok" ? confirmAction : null;
    const reason = confirmReason;
    confirmAction = null;
    confirmReason = "";
    dlg.returnValue = "";
    restoreFocus();
    if (run) run(reason);
  });
}
