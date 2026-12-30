"use strict";
const $ = (s, root = document) => root.querySelector(s), $$ = (s, root = document) => [...root.querySelectorAll(s)];

// 5초마다 같은 화면을 다시 받아 [data-live] 부분만 바꾼다.
const live = $("[data-live]");
if (live) {
  let busy = false;
  setInterval(async () => {
    if (busy || document.hidden || live.contains(document.activeElement) || String(getSelection())) return;
    busy = true;
    try {
      const r = await fetch(location.href, { headers: { "X-Live": "1" } });
      if (r.status === 401 || r.status === 403) return location.reload();
      if (!r.ok) return;
      const next = new DOMParser().parseFromString(await r.text(), "text/html").getElementById(live.id);
      if (next && next.innerHTML !== live.innerHTML) {
        const at = $$(".scroll", live).map((e) => [e.scrollLeft, e.scrollTop]);
        live.innerHTML = next.innerHTML;
        $$(".scroll", live).forEach((e, i) => at[i] && ([e.scrollLeft, e.scrollTop] = at[i]));
      }
    } catch { /* 잠깐 끊긴 것이면 다음 번에 다시 받는다 */ } finally { busy = false; }
  }, 5000);
}

document.addEventListener("submit", (e) => {
  const ask = e.submitter?.dataset.confirm || e.target.dataset.confirm;
  if (ask && !confirm(ask)) e.preventDefault();
});

// 문서 고르기
const need = $("[data-needs]");
if (need) {
  const boxes = $$(`input[name=${need.dataset.needs}]`), all = $("[data-all]");
  const sync = () => { const n = boxes.filter((b) => b.checked).length; need.disabled = !n; all.checked = n === boxes.length; all.indeterminate = n > 0 && n < boxes.length; };
  all.addEventListener("change", () => { boxes.forEach((b) => (b.checked = all.checked)); sync(); });
  boxes.forEach((b) => b.addEventListener("change", sync));
  sync();
}

async function send(url, body) {
  try {
    const r = await fetch(url, { method: "POST", body });
    if (!r.ok) return { ok: false, detail: r.status === 401 ? "다시 로그인하세요." : `요청이 실패했습니다 (${r.status}).` };
    return await r.json();
  } catch { return { ok: false, detail: "서버에 연결하지 못했습니다." }; }
}
function show(el, r) {
  const b = document.createElement("span");
  b.className = `badge ${r.ok ? "ok" : "bad"}`;
  b.textContent = r.ok ? "성공" : "실패";
  el.replaceChildren(b, " " + r.detail);
}
async function press(button, el, work) {
  button.disabled = true;
  el.textContent = "확인하는 중...";
  show(el, await work());
  button.disabled = false;
}

// 저장소 입력
const source = $("#source");
if (source) {
  $$("[data-secret]").forEach((f) => {
    const mode = $("select", f);
    const sync = () => $$("[data-mode]", f).forEach((e) => (e.hidden = e.dataset.mode !== mode.value));
    mode.addEventListener("change", sync);
    sync();
  });
  $("#test").addEventListener("click", (e) => press(e.target, $("#test-result"), () => send("/sources/test", new FormData(source))));
  $("#host-key")?.addEventListener("click", (e) => press(e.target, $("#host-key-result"), async () => {
    const r = await send("/sources/host-key", new FormData(source));
    if (r.ok) source.elements.host_key.value = r.key;
    return r;
  }));
}
$$("[data-check]").forEach((b) => b.addEventListener("click", () => {
  const body = new FormData();
  body.append("name", b.dataset.check);
  press(b, $("[data-test-result]", b.closest(".card")), () => send("/sources/check", body));
}));

// 스케줄 입력
const schedule = $("#schedule");
if (schedule) {
  const sync = () => {
    $$("[data-show]").forEach((e) => (e.hidden = !e.dataset.show.split(" ").includes(schedule.elements.mode.value)));
    $$("[data-scope]").forEach((e) => (e.hidden = schedule.elements.scope.value !== e.dataset.scope));
  };
  schedule.addEventListener("change", sync);
  sync();
}
