// /status/api 호출 래퍼. 세션 상태(me)도 여기 둔다.
// 규칙: 서버 오류 본문(message·stack)은 화면에 그리지 않는다 → 호출부는 status 로 고정 문구를 고른다.
export class AuthError extends Error {}   // 401 → 로그인 화면으로
export class LoadError extends Error {}   // 5xx·네트워크 → 고정 오류 문구 + 다시 시도

export const session = { me: null };

export const isAuthed = () => !!(session.me && session.me.authenticated);

// codes: true → 4xx·5xx 응답의 detail.code(문자열)만 꺼내 { status, data, code } 로 돌려줌 (쓰기 호출용).
//   message 는 읽지 않는다. 5xx 인데 code 가 없으면(500 internal_error·프록시 오류) 지금처럼 LoadError.
export async function api(path, { method = "GET", body, codes = false } = {}) {
  const headers = { Accept: "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET" && session.me && session.me.csrf_token) headers["X-CSRF-Token"] = session.me.csrf_token;
  let resp;
  try {
    resp = await fetch("/status/api" + path, {
      method, headers, credentials: "same-origin",
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (_) {
    throw new LoadError();               // 네트워크 실패
  }
  if (resp.status === 401) throw new AuthError();
  if (resp.status >= 500 && !codes) throw new LoadError();
  const data = resp.status === 204 ? null : await resp.json().catch(() => null);
  if (!codes || resp.status < 400) return { status: resp.status, data };
  const code = errorCode(data);
  if (resp.status >= 500 && !code) throw new LoadError();
  return { status: resp.status, data: null, code };       // 오류 본문은 code 말고 넘기지 않음
}

// {"detail": {"code": "x_api_error", ...}} → "x_api_error". 형식이 다르면 "" (문자열 아닌 값·긴 값은 버림)
function errorCode(data) {
  const d = data && typeof data === "object" ? data.detail : null;
  const code = d && typeof d === "object" ? d.code : null;
  return typeof code === "string" && /^[a-z_]{1,40}$/.test(code) ? code : "";
}
