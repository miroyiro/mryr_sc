// /status/api 호출 래퍼. 세션 상태(me)도 여기 둔다.
// 규칙: 서버 오류 본문(message·stack)은 화면에 그리지 않는다 → 호출부는 status 로 고정 문구를 고른다.
export class AuthError extends Error {}   // 401 → 로그인 화면으로
export class LoadError extends Error {}   // 5xx·네트워크 → 고정 오류 문구 + 다시 시도

export const session = { me: null };

export const isAuthed = () => !!(session.me && session.me.authenticated);

export async function api(path, { method = "GET", body } = {}) {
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
  if (resp.status >= 500) throw new LoadError();
  const data = resp.status === 204 ? null : await resp.json().catch(() => null);
  return { status: resp.status, data };
}
