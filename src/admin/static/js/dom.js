// DOM 도우미. 서버 응답·사용자 입력은 전부 textContent 로만 넣는다 (HTML 해석 금지 → XSS 차단).
export const $ = (id) => document.getElementById(id);

export function fmtTime(iso) {
  return iso ? new Date(iso).toLocaleString("ko-KR", {
    timeZone: "Asia/Seoul", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit",
  }) : "-";
}

export function fmtDateTime(iso) {
  return iso ? new Date(iso).toLocaleString("ko-KR", { timeZone: "Asia/Seoul" }) : "-";
}

export function fmtUsd(n) {
  if (typeof n !== "number" || !isFinite(n)) return "-";
  if (n > 0 && n < 0.01) return "<$0.01";
  return "$" + n.toFixed(2);
}

export function fmtCount(n) {
  return typeof n === "number" ? n.toLocaleString("ko-KR") : "-";
}

/** <template id> 의 첫 요소를 복제. fill 의 키 = data-f 이름, 값은 textContent 로만 들어감 */
export function fromTemplate(id, fill) {
  const node = $(id).content.firstElementChild.cloneNode(true);
  for (const [key, val] of Object.entries(fill)) {
    const target = node.querySelector('[data-f="' + key + '"]');
    if (target) target.textContent = val === null || val === undefined ? "-" : String(val);
  }
  return node;
}

/** 칩 요소의 글자·색 클래스 교체 (색 + 글자 함께) */
export function setChip(chip, kind, text) {
  chip.className = "chip" + (kind ? " chip-" + kind : "");
  chip.textContent = text;
}

/** <meter> 값. 인라인 style 없이 진행률 표시 */
export function setMeter(meter, pct) {
  meter.value = Math.max(0, Math.min(100, pct));
}

export function row(cells, extra) {
  const tr = document.createElement("tr");
  for (const c of cells) {
    const td = document.createElement("td");
    td.textContent = c === null || c === undefined ? "-" : String(c);
    tr.appendChild(td);
  }
  if (extra) {
    const td = document.createElement("td");
    td.appendChild(extra);
    tr.appendChild(td);
  }
  return tr;
}

export function emptyRow(colspan, text) {
  const tr = document.createElement("tr");
  const td = document.createElement("td");
  td.colSpan = colspan;
  td.textContent = text;
  tr.appendChild(td);
  return tr;
}

export function button(text, onClick) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "btn btn-small";
  b.textContent = text;
  b.addEventListener("click", onClick);
  return b;
}
