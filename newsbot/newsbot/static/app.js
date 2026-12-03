// 청년의사 브리핑 — 화면 스크립트 v2
// 원칙: 키보드로 분류(J/K·E·C·O·Z), 명령 팔레트(Ctrl K), 즉시 반영 + 되돌리기, 글자는 textContent로만 넣기(XSS 방지)
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const LV = { red: { label: "중요" }, yellow: { label: "일반" }, gray: { label: "기록" } };
const SPLITS = {
  inbox: { title: "미확인", empty: ["최근 3일 동안 확인할 공시가 없습니다", "새 공시는 수집되는 대로 여기에 나옵니다."],
    next: [["중요 목록", "#s/red"], ["전체 보기", "#s/all"]], key: "1" },
  red: { title: "중요", empty: ["확인하지 않은 중요 공시가 없습니다", "중요 공시는 알림으로도 발송됩니다."], next: [["전체 보기", "#s/all"]], key: "2" },
  beat: { title: "내 출입처", empty: ["내 출입처에 해당하는 공시가 없습니다", "출입처 기업과 키워드는 설정에서 지정합니다."],
    next: [["출입처 설정", "#settings"]], key: "3" },
  unclaimed: { title: "담당 미지정", empty: ["최근 3일 동안 담당이 없는 중요 공시가 없습니다", "3일보다 오래된 중요 공시 가운데 확인하지 않은 것은 '중요' 목록에 있습니다."],
    next: [["중요 목록", "#s/red"]], key: "4" },
  alio: { title: "알리오", empty: ["알리오 공시가 없습니다", "공공기관 공시는 6시간마다 수집합니다."], key: "5" },
  mfds: { title: "식약처", empty: ["식약처 소식이 없습니다", "회수·안전성서한·행정처분·공급중단·임상·허가를 10분마다 수집합니다."], key: "6" },
  assembly: { title: "국회", empty: ["국회 소식이 없습니다", "보건복지위 법안 발의·본회의 처리·보건의료 토론회를 10분마다 수집합니다."], key: "7" },
  gov: { title: "정부", empty: ["정부 소식이 없습니다", "복지부·식약처·질병청 입법예고와 정책뉴스를 수집합니다."], key: "8" },
  all: { title: "전체", empty: ["수집된 공시가 없습니다", "DART 인증키를 등록하면 수집을 시작합니다."], key: "9" },
  mine: { title: "내 담당", empty: ["담당 공시가 없습니다", "공시를 선택한 뒤 C 키로 담당을 지정합니다."], next: [["미확인 보기", "#s/inbox"]], key: "" },
};

// 출처별 표기 (DART가 아닌 것은 회사 히스토리·실적 비교를 숨긴다)
const SOURCE = {
  dart: { name: "DART", origin: "DART 원문" },
  alio: { name: "알리오", origin: "알리오 원문", tag: "알리오" },
  mfds: { name: "식약처", origin: "식약처 원문", tag: "식약처" },
  assembly: { name: "국회", origin: "국회 원문", tag: "국회" },
  gov: { name: "정부", origin: "원문 (관보·정책브리핑)", tag: "정부" },
};
const src = (d) => SOURCE[d.source] || SOURCE.dart;
const isDart = (d) => !d.source || d.source === "dart";

const state = {
  me: null, view: "list", split: "inbox", q: "", filterLevel: "", filterUnseen: false,
  items: [], hasMore: false, selected: -1, detail: null,
  counts: {}, summary: null, lastVisit: null, draftSource: null, undo: null, loading: false,
};

// ---------- 공통 ----------
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k === "style") node.style.cssText = v; // CSP: style 속성 대신 CSSOM
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) if (c != null && c !== false) node.append(c instanceof Node ? c : document.createTextNode(c));
  return node;
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    credentials: "same-origin",
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (res.status === 401 && !path.startsWith("/api/login")) {
    showAuth();
    throw new Error("로그인이 필요합니다.");
  }
  const data = res.headers.get("content-type")?.includes("json") ? await res.json() : null;
  if (!res.ok) throw new Error((data && typeof data.detail === "string" && data.detail) || "요청을 처리하지 못했습니다.");
  return data;
}

const store = {
  get(k, d = null) { try { return localStorage.getItem(k) ?? d; } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch {} },
};

// 마우스로 한 동작 뒤에 같은 일을 하는 키를 알려 준다 (키마다 3번까지)
function keyHint(key, mouse) {
  if (!mouse) return "";
  const k = `hint:${key}`;
  const n = Number(store.get(k) || 0);
  if (n >= 3) return "";
  store.set(k, String(n + 1));
  return ` 다음엔 ${key} 키로 할 수 있습니다.`;
}

let toastTimer;
function toast(msg, undo) {
  const t = $("#toast");
  clearTimeout(toastTimer);
  t.replaceChildren(el("span", { text: msg }));
  state.undo = undo || null;
  if (undo) t.append(el("button", { type: "button", text: "실행 취소 Z", onclick: runUndo }), el("span", { class: "bar" }));
  t.hidden = false;
  toastTimer = setTimeout(() => { t.hidden = true; state.undo = null; }, undo ? 5000 : 2600);
}
async function runUndo() {
  const u = state.undo;
  if (!u) return;
  state.undo = null;
  $("#toast").hidden = true;
  try { await u(); toast("실행을 취소했습니다."); } catch (e) { toast(e.message); }
}

function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const now = new Date();
  const hm = d.toLocaleTimeString("ko-KR", { hour: "2-digit", minute: "2-digit", hour12: false });
  if (d.toDateString() === now.toDateString()) return hm;
  const y = new Date(now); y.setDate(now.getDate() - 1);
  if (d.toDateString() === y.toDateString()) return `어제 ${hm}`;
  return `${d.getMonth() + 1}/${d.getDate()}`;
}
const fmtDate = (s) => (s && s.length === 8 ? `${s.slice(0, 4)}.${s.slice(4, 6)}.${s.slice(6)}` : s || "");
const initials = (name) => (name || "?").trim().slice(0, 1);
const won = (v) => (v == null ? "-" : Math.round(v).toLocaleString("ko-KR"));
const isTyping = () => ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName);

// ---------- 인증 ----------
function showAuth(joinCode) {
  $("#app").hidden = true;
  $("#auth").hidden = false;
  $("#login-form").hidden = !!joinCode;
  $("#join-form").hidden = !joinCode;
  $("#join-form").dataset.code = joinCode || "";
  (joinCode ? $("#join-form input") : $("#login-form input")).focus();
}
$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = e.target.querySelector("button[type=submit]");
  const f = new FormData(e.target);
  btn.disabled = true;
  try {
    await api("/api/login", { method: "POST", body: { username: f.get("username"), password: f.get("password") } });
    $("#auth-error").textContent = "";
    await boot();
  } catch (err) { $("#auth-error").textContent = err.message; }
  finally { btn.disabled = false; }
});
$("#join-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = e.target.querySelector("button[type=submit]");
  const f = new FormData(e.target);
  btn.disabled = true;
  try {
    await api("/api/register", { method: "POST", body: { code: e.target.dataset.code, username: f.get("username"), display_name: f.get("display_name"), password: f.get("password") } });
    location.hash = "#settings";
    await boot();
    toast("계정을 만들었습니다. 알림과 출입처를 설정하세요.");
  } catch (err) { $("#auth-error").textContent = err.message; }
  finally { btn.disabled = false; }
});
$("#logout-btn").addEventListener("click", async () => {
  try { await api("/api/logout", { method: "POST" }); } catch {}
  setSidebar(false);
  location.hash = "";
  showAuth();
});

// ---------- 화면 전환 ----------
const VIEWS = ["list", "ask", "draft", "finance", "company", "mail", "settings", "admin"];
const TAB_DIRECT = new Set(["s/inbox", "s/red", "ask", "s/mine"]);
function setSidebar(open) {
  $(".sidebar").classList.toggle("open", !!open);
  $("#sidebar-backdrop").hidden = !open;
}
function setView(view, navKey) {
  if (view === "admin" && state.me?.role !== "admin") view = "list";
  state.view = view;
  VIEWS.forEach((v) => ($(`#view-${v}`).hidden = v !== view));
  $$("[data-nav]").forEach((a) => a.setAttribute("aria-current", a.dataset.nav === navKey ? "page" : "false"));
  $("#more-tab").setAttribute("aria-current", TAB_DIRECT.has(navKey) ? "false" : "page");
  setSidebar(false);
  if (view !== "list") closeDetail(true);
  if (view === "ask") renderChats();
  if (view === "draft") renderDrafts();
  if (view === "finance") renderFinance();
  if (view === "company") renderCompany();
  if (view === "mail") renderMail();
  if (view === "settings") renderSettings();
  if (view === "admin") renderAdmin();
  window.scrollTo(0, 0);
}

function syncSearchClear() {
  const hasVal = !!$("#search").value;
  $("#search-clear").hidden = !hasVal;
  $(".search kbd").hidden = hasVal;
}

function route() {
  const h = decodeURIComponent(location.hash.slice(1));
  if (h.startsWith("join/")) return showAuth(h.slice(5));
  if (!state.me) return;
  if (h.startsWith("d/")) {
    if (state.view !== "list") { setView("list", `s/${state.split}`); loadList(true); }
    return openDetail(h.slice(2));
  }
  if (h.startsWith("draft/")) {
    const [kind, ...rest] = h.slice(6).split("/");
    state.draftSource = { kind: kind === "m" ? "mail" : "disclosure", ref: rest.join("/") };
    return setView("draft", "draft");
  }
  if (h === "draft") state.draftSource = null;
  if (h === "company" || h.startsWith("company/")) return setView("company", "company");
  if (h.startsWith("s/") && SPLITS[h.slice(2)]) {
    closeDetail(true);  // 뒤로 가기·목록 이동이면 상세(휴대폰에서는 전체 화면)를 닫는다
    const nextSplit = h.slice(2);
    const changed = state.split !== nextSplit || state.view !== "list";
    // 다른 목록으로 옮기면 검색어와 필터를 비운다 (남아 있으면 새 목록이 비어 보인다). 명령 팔레트의 '공시 검색'만 예외
    if (state.split !== nextSplit) {
      state.filterLevel = "";
      state.filterUnseen = false;
      if (!state.keepQuery) {
        clearTimeout(state.searchTimer);  // 입력하고 0.25초 안에 옮겨도 옛 검색이 새 목록에 걸리지 않게
        state.q = "";
        $("#search").value = "";
      }
      syncSearchClear();
    }
    state.keepQuery = false;
    state.split = nextSplit;
    setView("list", h);
    if (changed || !state.items.length) loadList(true);
    return;
  }
  if (["ask", "draft", "finance", "mail", "settings", "admin"].includes(h)) return setView(h, h);
  location.replace("#s/inbox");
}
window.addEventListener("hashchange", route);

// ---------- 개수·오늘 요약 ----------
function applyStatus(s) {
  if (!s) return;
  state.summary = s;
  const banner = $("#mode-banner");
  banner.hidden = s.alert_mode !== "log";
  banner.textContent = "기록 모드입니다. 공시는 수집하지만 알림은 발송하지 않습니다.";
  const st = $("#status-dot");
  const ok = s.dart_status === "정상";
  st.classList.toggle("ok", ok);
  st.classList.toggle("bad", !ok && s.dart_status !== "대기 중");
  $(".status-text", st).textContent = ok ? `DART 정상 · ${fmtTime(s.last_poll_at)} 수집` : s.dart_status;
  st.title = `DART: ${s.dart_status} / 알리오: ${s.alio_status} / 식약처·국회: ${s.gov_status || "-"}`;
}

async function loadCounts() {
  const c = (state.counts = await api("/api/counts"));
  $$("[data-count]").forEach((n) => (n.textContent = c[n.dataset.count] ? c[n.dataset.count] : ""));
  document.title = c.inbox ? `(${c.inbox}) 청년의사 브리핑` : "청년의사 브리핑";
  if (state.view === "list" && state.split === "inbox" && !$("#today").hidden) renderToday().catch(() => {});
  return c;
}

async function renderToday() {
  const box = $("#today");
  const s = await api("/api/summary");
  applyStatus(s);
  if (state.split !== "inbox" || state.q) { box.hidden = true; return; }
  const c = state.counts.inbox !== undefined ? state.counts : await api("/api/counts");
  // 한 문장 요약 + 숫자 한 줄 (카드·알약 배지 없이)
  const story = el("p", { class: "story" });
  const red3 = c.inbox_red ?? 0, unc3 = c.inbox_red_unclaimed ?? 0;
  if (red3) {
    story.append("최근 3일 미확인 중요 공시 ", el("b", { text: `${red3}건` }));
    story.append(unc3 ? ` 중 ${unc3}건이 담당 미지정입니다.` : ". 모두 담당이 있습니다.");
  } else if (c.inbox) story.append(`최근 3일 미확인 중요 공시는 없습니다. 확인할 공시 ${c.inbox}건이 남아 있습니다.`);
  else story.append("최근 3일 동안 확인할 공시가 없습니다.");
  const older = (c.red_all ?? c.red ?? 0) - red3;  // 같은 쿼리에서 센 값끼리 뺀다
  const olderNote = older > 0 ? el("p", { class: "older" }, `3일 지난 미확인 중요 공시 ${older}건은 `,
    el("a", { href: "#s/red", text: "중요 목록" }), "에 있습니다.") : null;
  const fig = (label, n, href) => el("a", { class: "fig", href }, `${label} `, el("span", { class: "num", text: n }));
  const figs = [fig("미확인", c.inbox || 0, "#s/inbox"), fig("중요", c.red || 0, "#s/red"), fig("담당 미지정", c.unclaimed || 0, "#s/unclaimed"),
    fig("내 담당", c.mine || 0, "#s/mine"), fig("오늘 수집 중요", s.red || 0, "#s/all")];
  if (s.mails_today != null) figs.push(fig("오늘 메일", s.mails_today, "#mail"));
  // replaceChildren는 null을 "null" 글자로 넣으므로 빈 값은 빼고 넘긴다
  box.replaceChildren(...[
    story,
    olderNote,
    el("p", { class: "figures" }, figs.flatMap((f, i) => (i ? [el("span", { class: "sep", "aria-hidden": "true", text: "·" }), f] : [f]))),
    s.briefing ? el("details", { class: "digest" },
      el("summary", { text: `정기 브리핑 ${s.briefing.slot.slice(11)}${s.briefing.model ? " (AI 요약)" : ""}` }),
      el("p", { text: s.briefing.content })) : null,
  ].filter(Boolean));
  box.hidden = false;
}

// ---------- 목록 ----------
const FILTERABLE_SPLITS = new Set(["alio", "mfds", "assembly", "gov", "all", "beat"]);
const UNSEEN_FILTER_SPLITS = new Set(["alio", "mfds", "assembly", "gov", "all"]);
function renderFilters() {
  const bar = $("#list-filters");
  if (!FILTERABLE_SPLITS.has(state.split)) { bar.hidden = true; return; }
  const hasUnseen = UNSEEN_FILTER_SPLITS.has(state.split);
  const btn = (label, pressed, fn) => el("button", {
    class: "filter-btn", type: "button", "aria-pressed": pressed ? "true" : "false", text: label, onclick: fn,
  });
  bar.replaceChildren(...[
    btn("전체", !state.filterLevel && !state.filterUnseen, () => {
      state.filterLevel = ""; state.filterUnseen = false; loadList(true);
    }),
    btn("중요만", state.filterLevel === "red", () => {
      state.filterLevel = state.filterLevel === "red" ? "" : "red"; loadList(true);
    }),
    hasUnseen ? btn("미확인만", state.filterUnseen, () => {
      state.filterUnseen = !state.filterUnseen; loadList(true);
    }) : null,
  ].filter(Boolean));
  bar.hidden = false;
}

function listQuery(before = "") {
  const p = new URLSearchParams({ split: state.split });
  if (state.q) p.set("q", state.q);
  if (state.filterLevel) p.set("level", state.filterLevel);
  if (state.filterUnseen) p.set("unseen", "1");
  if (before) p.set("before", before);
  return `/api/feed?${p}`;
}

async function loadList(reset) {
  const feed = $("#feed");
  const req = (state.listReq = (state.listReq || 0) + 1);  // 목록을 빨리 바꾸면 늦게 온 옛 응답은 버린다
  if (reset) {
    state.loading = true;
    state.hasMore = false;
    $("#more-btn").hidden = true;  // 옛 목록 기준으로 이어 붙이지 않게
    feed.replaceChildren(...Array.from({ length: 8 }, () => el("div", { class: "skeleton", "aria-hidden": "true" })));
    $("#empty").hidden = true;
    $("#list-title").textContent = SPLITS[state.split].title;
    $("#done-all").hidden = !["inbox", "red", "beat"].includes(state.split);
    renderFilters();
  }
  const lastItem = reset ? null : state.items.at(-1);
  const before = lastItem ? `${lastItem.first_seen_at}|${lastItem.rcept_no}` : "";
  try {
    const { items } = await api(listQuery(before));
    if (req !== state.listReq) return;
    state.listFailed = false;
    state.items = reset ? items : [...state.items, ...items];
    state.hasMore = items.length >= 50;
    if (reset) state.selected = -1;
    $("#more-btn").hidden = !state.hasMore;
  } catch (err) {
    if (req !== state.listReq) return;
    if (reset) {
      state.listFailed = true;
      // 보이지 않는 옛 줄에 단축키가 먹지 않게, 더 보기도 옛 목록 기준으로 이어지지 않게 비운다
      state.items = [];
      state.hasMore = false;
      state.selected = -1;
      $("#more-btn").hidden = true;
      feed.replaceChildren();
      const empty = $("#empty");
      empty.replaceChildren(el("strong", { text: "목록을 불러오지 못했습니다" }), el("span", { text: err.message || "연결을 확인하세요." }),
        el("p", { class: "next" }, el("button", { class: "text-btn", type: "button", text: "다시 시도", onclick: () => loadList(true) })));
      empty.hidden = false;
      renderListCount();
    } else toast(err.message);
    return;
  } finally { if (req === state.listReq) state.loading = false; }
  renderList();
  loadCounts().then(renderListCount).catch(() => {});
  if (reset) renderToday().catch(() => {});
}

function renderListCount() {
  const filtered = Boolean(state.q || state.filterLevel || state.filterUnseen);
  if (filtered || state.split === "all") {
    const len = state.items.length;
    const prefix = state.q ? "검색 " : "";
    $("#list-count").textContent = len ? `${prefix}${len}건${state.hasMore ? "+" : ""}` : (state.q ? "검색 0건" : "");
  } else {
    const n = state.counts[state.split];
    $("#list-count").textContent = n ? `${n}건` : state.items.length ? `${state.items.length}건` : "";
  }
  $("#done-all").disabled = !state.items.length;
}

function bucketOf(it) {
  const t = new Date(it.first_seen_at);
  if (state.lastVisit && t > state.lastVisit && !it.done_at && state.split !== "all") return "새 공시";
  const now = new Date();
  if (t.toDateString() === now.toDateString()) return "오늘";
  const y = new Date(now); y.setDate(now.getDate() - 1);
  if (t.toDateString() === y.toDateString()) return "어제";
  return "이전";
}

function rowFor(it, idx, fresh) {
  const lv = LV[it.level] || LV.yellow;
  const unread = state.lastVisit && new Date(it.first_seen_at) > state.lastVisit && !it.done_at;
  // 행 안의 버튼은 마우스용. 키보드는 단축키(O·C·E)로 같은 동작을 하므로 탭 순서와 보조기술에서 뺀다
  const act = (label, title, fn) => el("button", { class: "icon-btn", type: "button", title, tabindex: "-1", "aria-hidden": "true",
    onclick: (e) => { e.stopPropagation(); fn(true); } }, label);
  const mine = it.claimed_by === state.me.id;
  return el("div", {
    class: `item lv-${it.level}${unread ? " unread" : ""}${fresh ? " fresh" : ""}${it.done_at ? " done" : ""}`, role: "option",
    id: `it-${idx}`, "data-id": it.rcept_no, "aria-selected": idx === state.selected ? "true" : "false",
    onclick: () => select(idx, true),
  },
    el("span", { class: `lv ${it.level}`, text: lv.label }),
    el("span", { class: "who", text: it.corp_name }),
    el("span", { class: "title", text: it.report_nm, title: it.report_nm }),
    el("span", { class: "meta" },
      it.is_correction ? el("span", { class: "tag-s fix", text: "정정" }) : null,
      SOURCE[it.source]?.tag && state.split !== it.source ? el("span", { class: `tag-s ${it.source}`, text: SOURCE[it.source].tag }) : null,
      it.done_at ? el("span", { class: "seen", text: "확인함" }) : null,
      it.claimed_name ? el("span", { class: "claimed-by", title: `담당: ${it.claimed_name}${it.written_at ? " (기사화)" : ""}` },
        el("span", { class: "avatar", text: initials(it.claimed_name) }),
        el("span", { class: "cname", text: it.written_at ? `${it.claimed_name} · 기사화` : it.claimed_name })) : null,
      el("span", { class: "acts" },
        act("원문", "원문 보기 (O)", () => window.open(it.url, "_blank", "noopener")),
        act(mine ? "해제" : "담당", mine ? "담당 해제 (C)" : "담당 지정 (C)", (mouse) => toggleClaim(it, mouse)),
        it.done_at
          ? act("미확인", "확인 취소 (E)", (mouse) => undoDone(it, mouse))
          : act("확인", "확인 처리 (E)", (mouse) => markDone(it, mouse))),
      el("time", { class: "time", datetime: it.first_seen_at, text: fmtTime(it.first_seen_at) })),
  );
}

function searchInAll(q) {
  $("#search").value = q;
  state.q = q;
  syncSearchClear();
  if (location.hash === "#s/all") loadList(true);
  else { state.keepQuery = true; location.hash = "#s/all"; }
}

function clearSearch() {
  clearTimeout(state.searchTimer);
  state.q = "";
  $("#search").value = "";
  syncSearchClear();
  loadList(true);
}

function renderList(freshIds = new Set()) {
  const nodes = [];
  let last = null;
  const groups = {};
  state.items.forEach((it) => { const b = bucketOf(it); groups[b] = (groups[b] || 0) + 1; });
  state.items.forEach((it, idx) => {
    const b = bucketOf(it);
    if (b !== last) { nodes.push(el("div", { class: "group-head", role: "presentation" }, b, el("span", { class: "n", text: groups[b] }))); last = b; }
    nodes.push(rowFor(it, idx, freshIds.has(it.rcept_no)));
  });
  $("#feed").replaceChildren(...nodes);
  const empty = $("#empty");
  empty.hidden = state.items.length > 0;
  if (!state.items.length) {
    const hasFilter = Boolean(state.filterLevel || state.filterUnseen);
    if (state.q) {
      const actions = [];
      if (state.split !== "all") actions.push(el("button", { class: "text-btn", type: "button", text: `전체 목록에서 '${state.q}' 검색`, onclick: () => searchInAll(state.q) }));
      actions.push(el("button", { class: "text-btn", type: "button", text: "검색 지우기", onclick: clearSearch }));
      empty.replaceChildren(
        el("strong", { text: `'${state.q}' 검색 결과가 없습니다` }),
        el("span", { text: state.split !== "all" ? `현재 '${SPLITS[state.split].title}' 목록 안에서만 검색했습니다.` : "다른 기업명이나 단어로 검색하세요." }),
        el("p", { class: "next" }, ...actions.flatMap((a, i) => (i ? [el("span", { class: "sep", "aria-hidden": "true", text: "·" }), a] : [a]))),
      );
    } else if (hasFilter) {
      empty.replaceChildren(
        el("strong", { text: "선택한 필터 조건에 맞는 공시가 없습니다" }),
        el("span", { text: "필터를 해제하면 이 목록의 공시를 모두 볼 수 있습니다." }),
        el("p", { class: "next" }, el("button", { class: "text-btn", type: "button", text: "필터 해제", onclick: () => { state.filterLevel = ""; state.filterUnseen = false; loadList(true); } })),
      );
    } else {
      const [rawT, s] = SPLITS[state.split].empty;
      // 미확인 화면은 상단 요약에서 이미 '최근 3일 동안 확인할 공시가 없습니다.'를 보여 주므로 중복 문구를 피한다
      const t = state.split === "inbox" && !$("#today").hidden ? "새 공시가 들어오면 여기에 표시됩니다" : rawT;
      const next = SPLITS[state.split].next || [];
      empty.replaceChildren(el("strong", { text: t }), el("span", { text: s }),
        ...(next.length ? [el("p", { class: "next" }, ...next.flatMap(([label, href], i) =>
          [i ? el("span", { class: "sep", "aria-hidden": "true", text: "·" }) : null, el("a", { href, text: label })]).filter(Boolean))] : []));
    }
  }
  renderListCount();
}

function select(idx, open) {
  if (idx < 0 || idx >= state.items.length) return;
  state.selected = idx;
  $$(".item").forEach((n) => n.setAttribute("aria-selected", n.id === `it-${idx}` ? "true" : "false"));
  $("#feed").setAttribute("aria-activedescendant", `it-${idx}`);
  $(`#it-${idx}`)?.scrollIntoView({ block: "nearest" });
  if (open) location.hash = `#d/${encodeURIComponent(state.items[idx].rcept_no)}`;
  else if (state.detail) openDetail(state.items[idx].rcept_no, true);
}

$("#more-btn").addEventListener("click", () => loadList(false));
$("#search").addEventListener("input", (e) => {
  syncSearchClear();
  clearTimeout(state.searchTimer);
  state.searchTimer = setTimeout(() => { state.q = e.target.value.trim(); loadList(true); }, 250);
});
$("#search-clear").addEventListener("click", clearSearch);
$("#done-all").addEventListener("click", async () => {
  if (!state.items.length) return;
  const total = state.counts[state.split] || state.items.length;
  const splitName = SPLITS[state.split].title;
  if (state.split !== "inbox" || total > 20) {
    const cap = Math.min(total, 500);
    if (!confirm(`'${splitName}' 목록의 공시 ${cap}건을 모두 확인 처리합니다. 계속하시겠습니까?`)) return;
  }
  const btn = $("#done-all");
  btn.disabled = true;
  try {
    const r = await api(`/api/done-all?split=${state.split}`, { method: "POST" });
    const ids = r.ids;
    state.items = [];
    state.hasMore = false;
    $("#more-btn").hidden = true;
    renderList();
    loadCounts().catch(() => {});
    toast(`${r.done}건을 확인 처리했습니다.`, async () => {
      await api("/api/done-all/undo", { method: "POST", body: { ids } });
      await loadList(true);
      if (state.items.length) select(0, false);
    });
  } catch (err) { toast(err.message); btn.disabled = !state.items.length; }
});

// ---------- 동작: 확인·맡기 (즉시 반영 + 되돌리기) ----------
const currentItem = () => state.detail || state.items[state.selected];
const PERSISTENT_SPLITS = new Set(["all", "mine", "alio", "mfds", "assembly", "gov"]);

async function toggleDone(it, mouse = false) {
  if (!it) return;
  if (it.done_at) return undoDone(it, mouse);
  return markDone(it, mouse);
}

async function markDone(it, mouse = false) {
  if (!it || it.done_at) return;
  const idx = state.items.findIndex((x) => x.rcept_no === it.rcept_no);
  const removeFromList = !PERSISTENT_SPLITS.has(state.split) || state.filterUnseen;
  if (removeFromList) $(`.item[data-id="${CSS.escape(it.rcept_no)}"]`)?.classList.add("leaving");
  const nowIso = new Date().toISOString();
  setTimeout(() => {
    if (removeFromList && idx >= 0) {
      state.items.splice(idx, 1);
      state.selected = Math.min(idx, state.items.length - 1);
    } else if (idx >= 0) state.items[idx].done_at = nowIso;
    renderList();
    if (state.selected >= 0) select(state.selected, false);
  }, removeFromList ? 150 : 0);
  if (state.detail?.rcept_no === it.rcept_no) {
    if (removeFromList) closeDetail();
    else { state.detail.done_at = nowIso; openDetail(it.rcept_no, true); }
  }
  try {
    await api(`/api/done/${encodeURIComponent(it.rcept_no)}`, { method: "POST" });
    loadCounts().catch(() => {});
    toast(`확인 처리했습니다.${keyHint("E", mouse)}`, async () => { await api(`/api/done/${encodeURIComponent(it.rcept_no)}`, { method: "DELETE" }); await refreshAfterChange(it.rcept_no); });
  } catch (e) { toast(e.message); loadList(true); }
}

async function undoDone(it, mouse = false) {
  if (!it || !it.done_at) return;
  const idx = state.items.findIndex((x) => x.rcept_no === it.rcept_no);
  try {
    await api(`/api/done/${encodeURIComponent(it.rcept_no)}`, { method: "DELETE" });
    if (idx >= 0) state.items[idx].done_at = null;
    if (state.detail?.rcept_no === it.rcept_no) { state.detail.done_at = null; openDetail(it.rcept_no, true); }
    renderList();
    loadCounts().catch(() => {});
    toast(`확인을 취소했습니다.${keyHint("E", mouse)}`, async () => {
      await api(`/api/done/${encodeURIComponent(it.rcept_no)}`, { method: "POST" });
      await refreshAfterChange(it.rcept_no);
    });
  } catch (e) { toast(e.message); }
}

async function toggleClaim(it, mouse = false) {
  if (!it) return;
  const mine = it.claimed_by === state.me.id;
  if (it.claimed_by && !mine) { toast(`${it.claimed_name} 기자가 담당하고 있습니다.`); return; }
  try {
    await api(`/api/claims/${encodeURIComponent(it.rcept_no)}`, { method: mine ? "DELETE" : "POST" });
    const undo = async () => { await api(`/api/claims/${encodeURIComponent(it.rcept_no)}`, { method: mine ? "POST" : "DELETE" }); await refreshAfterChange(it.rcept_no); };
    toast((mine ? "담당을 해제했습니다." : "담당으로 지정했습니다.") + keyHint("C", mouse), undo);
    await refreshAfterChange(it.rcept_no);
  } catch (e) { toast(e.message); }
}

async function refreshAfterChange(id) {
  await loadList(true);
  const idx = state.items.findIndex((x) => x.rcept_no === id);
  if (idx >= 0) select(idx, false);
  if (state.detail?.rcept_no === id) openDetail(id, true);
}

// ---------- 상세 ----------
async function copyText(text, okMsg = "복사했습니다.") {
  try { await navigator.clipboard.writeText(text); toast(okMsg); }
  catch { toast("클립보드에 복사하지 못했습니다."); }
}

async function openDetail(id, quiet) {
  let d;
  try { d = await api(`/api/disclosures/${encodeURIComponent(id)}`); }
  catch (err) { toast(err.message); return; }
  state.detail = d;
  const idx = state.items.findIndex((i) => i.rcept_no === id);
  if (idx >= 0 && idx !== state.selected) { state.selected = idx; $$(".item").forEach((n) => n.setAttribute("aria-selected", n.id === `it-${idx}` ? "true" : "false")); }
  const lv = LV[d.level] || LV.yellow;
  const mine = d.claimed_by === state.me.id;
  const other = d.claimed_by && !mine;
  const done = Boolean(d.done_at);
  const bar = (label, title, fn, opts = {}) => {
    const parts = label.split(" ");
    const key = parts.length > 1 ? parts.pop() : "";
    const text = parts.join(" ");
    return el("button", { class: "icon-btn", type: "button", title, "aria-label": title, disabled: opts.disabled, onclick: fn },
      text, key ? el("span", { class: "k", "aria-hidden": "true", text: ` ${key}` }) : null);
  };
  const ask = (q) => { location.hash = "#ask"; setTimeout(() => sendQuestion(q), 50); };
  const meta = [src(d).name, d.is_correction ? "정정공시" : null,
    d.watched && d.source !== "alio" ? "감시 기업" : null, done ? "확인함" : null].filter(Boolean).join(" · ");
  const historyHref = isDart(d)
    ? `#company/c/${d.corp_code}/${encodeURIComponent(d.corp_name)}`
    : (d.source === "mfds" && d.corp_name ? `#company/${encodeURIComponent(d.corp_name)}` : null);
  const shareText = `[${lv.label}] ${d.corp_name} | ${d.report_nm} (${fmtDate(d.rcept_dt)})\n${d.url}`;
  const writtenWrap = el("div", { class: "stack", id: "written-wrap" });
  const renderWrittenControl = (editing = false) => {
    if (!mine) { writtenWrap.replaceChildren(); return; }
    if (!editing) {
      writtenWrap.replaceChildren(el("div", { class: "d-actions" },
        el("button", { class: "btn sm", type: "button", text: d.written_at ? "기사 URL 수정" : "기사화 기록", onclick: () => renderWrittenControl(true) })));
      return;
    }
    const urlInput = el("input", { type: "url", name: "url", value: d.written_url || "", placeholder: "https://www.docdocdoc.co.kr/... (비워도 기록 가능)", "aria-label": "기사 URL" });
    const form = el("form", { class: "written-form", onsubmit: async (e) => {
      e.preventDefault();
      const saveBtn = form.querySelector("button[type=submit]");
      saveBtn.disabled = true;
      try {
        await api(`/api/claims/${encodeURIComponent(d.rcept_no)}/written`, { method: "POST", body: { url: urlInput.value.trim() } });
        toast("기사화로 기록했습니다.");
        await refreshAfterChange(d.rcept_no);
      } catch (err) { toast(err.message); saveBtn.disabled = false; }
    } },
      el("label", {}, "기사 URL (선택)", urlInput),
      el("div", { class: "row" },
        el("button", { class: "btn primary sm", type: "submit", text: "저장" }),
        el("button", { class: "btn ghost sm", type: "button", text: "취소", onclick: () => renderWrittenControl(false) })));
    writtenWrap.replaceChildren(form);
    urlInput.focus();
  };
  renderWrittenControl(false);
  const panel = $("#detail");
  panel.replaceChildren(
    el("div", { class: "d-bar" },
      bar("✕", "닫기 (Esc)", () => closeDetail()),
      el("span", { class: "sp" }),
      bar(done ? "미확인 E" : "확인 E", done ? "확인 취소 (E)" : "확인 처리 (E)", () => toggleDone(d, true)),
      bar(mine ? "해제 C" : "담당 C", other ? `담당: ${d.claimed_name}` : mine ? "담당 해제 (C)" : "담당 지정 (C)", () => toggleClaim(d, true), { disabled: other }),
      bar("원문 O", "원문 보기 (O)", () => window.open(d.url, "_blank", "noopener")),
      bar("초안 D", state.me.llm_ready ? "초안 작성 (D)" : "AI 인증키 등록 후 사용 가능", () => (location.hash = `#draft/d/${encodeURIComponent(d.rcept_no)}`), { disabled: !state.me.llm_ready })),
    el("div", { class: "d-body" },
      el("div", { class: "d-head" },
        el("h2", { class: "d-title", text: d.report_nm }),
        el("p", { class: "d-corp" }, el("strong", { text: d.corp_name }), el("span", { class: `lv ${d.level}`, text: lv.label }), el("span", { class: "muted", text: meta }))),
      el("div", { class: "row", style: "gap:16px" },
        el("a", { class: "source", href: d.url, target: "_blank", rel: "noopener noreferrer" }, src(d).origin),
        historyHref ? el("a", { class: "source", href: historyHref }, "기업 히스토리") : null,
        el("button", { class: "text-btn", type: "button", text: "보고용 복사", onclick: () => copyText(shareText, "공시 정보를 복사했습니다.") })),
      d.rm ? el("section", {},
        el("h3", { class: "section-label", text: isDart(d) ? "비고" : "주요 내용" }),
        el("div", { class: "d-note", text: d.rm })) : null,
      el("dl", { class: "props" },
        el("dt", { text: isDart(d) || d.source === "alio" ? "접수일" : "날짜" }), el("dd", { text: fmtDate(d.rcept_dt) }),
        el("dt", { text: isDart(d) || d.source === "alio" ? "제출인" : "출처" }), el("dd", { text: d.flr_nm || "-" }),
        el("dt", { text: "분류 근거" }), el("dd", { text: d.keyword ? (isDart(d) ? `제목 키워드 ${d.keyword}` : `${src(d).name} · ${d.keyword}`) : "해당 키워드 없음" }),
        el("dt", { text: "접수번호" }), el("dd", { class: "mono", text: d.rcept_no }),
        el("dt", { text: "수집" }), el("dd", { text: fmtTime(d.first_seen_at) }),
        el("dt", { text: "담당" }), el("dd", { text: d.claimed_name ? `${d.claimed_name} (${fmtTime(d.claimed_at)})` : "미지정" }),
        el("dt", { text: "기사화" }), el("dd", {}, d.written_at ? (d.written_url ? el("a", { href: d.written_url, target: "_blank", rel: "noopener noreferrer", text: fmtTime(d.written_at) }) : fmtTime(d.written_at)) : "-")),
      mine ? writtenWrap : null,
      state.me.llm_ready ? el("section", {}, el("h3", { class: "section-label", text: "AI 질문" }),
        el("ul", { class: "text-list" },
          el("li", {}, el("button", { class: "text-btn", type: "button", text: "핵심 요약", onclick: () => ask(`${d.corp_name} ${d.report_nm}(접수번호 ${d.rcept_no}) 핵심 요약`) })),
          isDart(d) ? el("li", {}, el("button", { class: "text-btn", type: "button", text: "전년 실적 비교", onclick: () => ask(`${d.corp_name} 최근 사업연도 매출액·영업이익·당기순이익 전년 대비`) })) : null,
          el("li", {}, el("button", { class: "text-btn", type: "button", text: "최근 30일 공시", onclick: () => ask(`${d.corp_name} 최근 30일 공시 시간순 정리`) })))) : null,
      isDart(d) ? el("p", { class: "muted small", text: "DART 공개는 제출 후 약 15분 늦습니다." }) : null),
  );
  panel.hidden = false;
  $("#app").classList.add("has-detail");
  if (!quiet) panel.querySelector(".d-bar button")?.focus({ preventScroll: true });
}

function closeDetail(silent) {
  if ($("#detail").hidden) return;
  $("#detail").hidden = true;
  $("#app").classList.remove("has-detail");
  state.detail = null;
  if (!silent && location.hash.startsWith("#d/")) history.replaceState(null, "", `#s/${state.split}`);
  if (!silent) $("#feed").focus({ preventScroll: true });
}

// ---------- 명령 팔레트 ----------
let paletteItems = [];
let paletteIdx = 0;
let paletteReturn = null;
function commands(query) {
  const it = currentItem();
  const go = (h) => () => (location.hash = h);
  const list = [
    ...Object.entries(SPLITS).map(([k, v]) => ({ grp: "이동", label: v.title, key: v.key, run: go(`#s/${k}`) })),
    { grp: "이동", label: "AI 질문", run: go("#ask") },
    { grp: "이동", label: "기사 초안", run: go("#draft") },
    { grp: "이동", label: "기업 히스토리", run: go("#company") },
    { grp: "이동", label: "공공기관 결산", run: go("#finance") },
    { grp: "이동", label: "보도자료 메일", run: go("#mail") },
    { grp: "이동", label: "설정", run: go("#settings") },
    state.me?.role === "admin" ? { grp: "이동", label: "관리자", run: go("#admin") } : null,
    it ? { grp: "선택한 공시", label: `${it.done_at ? "확인 취소" : "확인 처리"} · ${it.corp_name}`, key: "E", run: () => toggleDone(it) } : null,
    it ? { grp: "선택한 공시", label: `${it.claimed_by === state.me.id ? "담당 해제" : "담당 지정"} · ${it.corp_name}`, key: "C", run: () => toggleClaim(it) } : null,
    it ? { grp: "선택한 공시", label: "원문 보기", key: "O", run: () => window.open(it.url, "_blank", "noopener") } : null,
    it && isDart(it) ? { grp: "선택한 공시", label: `기업 히스토리 · ${it.corp_name}`, run: go(`#company/c/${it.corp_code}/${encodeURIComponent(it.corp_name)}`) } : null,
    it && state.me.llm_ready ? { grp: "선택한 공시", label: "초안 작성", key: "D", run: go(`#draft/d/${encodeURIComponent(it.rcept_no)}`) } : null,
    { grp: "작업", label: "현재 목록 전체 확인 처리", run: () => $("#done-all").click() },
    { grp: "작업", label: "이 기기 알림 설정", run: () => enablePush().catch((e) => toast(e.message)) },
    { grp: "보기", label: "테마 전환 (시스템, 라이트, 다크)", run: cycleTheme },
    { grp: "보기", label: "목록 밀도 전환 (기본, 촘촘)", run: () => applyDensity(store.get("nb-density") === "compact" ? "comfy" : "compact") },
    { grp: "도움말", label: "단축키 J/K 이동, Enter 열기, E 확인/취소, C 담당, O 원문, D 초안, Z 실행 취소(5초 안), 1~9 목록 전환, / 검색, Esc 닫기", run: () => {} },
  ].filter(Boolean);
  const q = query.trim().toLowerCase();
  const hits = q ? list.filter((c) => c.label.toLowerCase().includes(q) || c.grp.includes(q)) : list;
  if (q) hits.push({ grp: "검색", label: `공시 검색: ${query.trim()}`, run: () => searchInAll(query.trim()) });
  // AI 질문은 비용이 드므로 맨 끝에 둔다 (Enter 한 번에 질문이 나가지 않게)
  if (q && state.me?.llm_ready) hits.push({ grp: "AI", label: `AI에게 질문: ${query.trim()}`, run: () => { location.hash = "#ask"; setTimeout(() => sendQuestion(query.trim()), 50); } });
  return hits;
}
function renderPalette() {
  paletteItems = commands($("#palette-input").value);
  paletteIdx = Math.min(paletteIdx, Math.max(0, paletteItems.length - 1));
  const nodes = [];
  let grp = null;
  paletteItems.forEach((c, i) => {
    if (c.grp !== grp) { nodes.push(el("li", { class: "grp", role: "presentation", text: c.grp })); grp = c.grp; }
    nodes.push(el("li", { class: "opt", role: "option", id: `po-${i}`, "aria-selected": i === paletteIdx ? "true" : "false",
      onclick: () => runPalette(i), onmousemove: () => { if (paletteIdx !== i) { paletteIdx = i; renderPaletteSel(); } } },
      el("span", { class: "lbl", text: c.label }), c.key ? el("kbd", { text: c.key }) : null));
  });
  $("#palette-list").replaceChildren(...nodes);
  $("#palette-input").setAttribute("aria-activedescendant", `po-${paletteIdx}`);
}
function renderPaletteSel() {
  $$("#palette-list .opt").forEach((n) => n.setAttribute("aria-selected", n.id === `po-${paletteIdx}` ? "true" : "false"));
  $(`#po-${paletteIdx}`)?.scrollIntoView({ block: "nearest" });
  $("#palette-input").setAttribute("aria-activedescendant", `po-${paletteIdx}`);
}
function openPalette(prefill = "") {
  paletteReturn = document.activeElement;
  $("#palette").hidden = false;
  $("#palette-input").value = prefill;
  paletteIdx = 0;
  renderPalette();
  $("#palette-input").focus();
}
function closePalette() {
  $("#palette").hidden = true;
  paletteReturn?.focus?.({ preventScroll: true });
}
function runPalette(i) {
  const c = paletteItems[i];
  closePalette();
  c?.run();
}
$("#palette-btn").addEventListener("click", () => openPalette());
$("#palette-input").addEventListener("input", () => { paletteIdx = 0; renderPalette(); });
$("#palette-input").addEventListener("keydown", (e) => {
  if (e.key === "ArrowDown") { e.preventDefault(); paletteIdx = Math.min(paletteIdx + 1, paletteItems.length - 1); renderPaletteSel(); }
  else if (e.key === "ArrowUp") { e.preventDefault(); paletteIdx = Math.max(paletteIdx - 1, 0); renderPaletteSel(); }
  else if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); runPalette(paletteIdx); }
  else if (e.key === "Escape") { e.preventDefault(); closePalette(); }
  else if (e.key === "Tab") e.preventDefault();
});
$("#palette").addEventListener("click", (e) => { if (e.target.id === "palette") closePalette(); });

// ---------- 키보드 ----------
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k" && state.me && !$("#app").hidden) { e.preventDefault(); $("#palette").hidden ? openPalette() : closePalette(); return; }
  if (!$("#palette").hidden || !state.me || $("#app").hidden) return;
  if (e.key === "Escape") {
    if ($(".sidebar").classList.contains("open")) { setSidebar(false); return; }
    if (isTyping()) document.activeElement.blur();
    else closeDetail();
    return;
  }
  if (isTyping() || e.ctrlKey || e.metaKey || e.altKey || e.isComposing) return;
  if (e.key === ".") { e.preventDefault(); openPalette(); return; }
  if (e.key === "?") { e.preventDefault(); openPalette("도움말"); return; }
  if (e.key.toLowerCase() === "z" && state.undo) { e.preventDefault(); runUndo(); return; }
  const n = Object.entries(SPLITS).find(([, v]) => v.key && v.key === e.key);
  if (n) { location.hash = `#s/${n[0]}`; return; }
  if (state.view !== "list") return;
  const it = currentItem();
  switch (e.key.toLowerCase()) {
    case "/": e.preventDefault(); $("#search").focus(); break;
    case "j": case "arrowdown": e.preventDefault(); select(Math.min(state.selected + 1, state.items.length - 1), false); break;
    case "k": case "arrowup": e.preventDefault(); select(Math.max(state.selected - 1, 0), false); break;
    case "enter": if (state.selected >= 0 && !state.detail) select(state.selected, true); break;
    case "e": toggleDone(it); break;
    case "c": toggleClaim(it); break;
    case "o": if (it) window.open(it.url, "_blank", "noopener"); break;
    case "d": if (it && state.me.llm_ready) location.hash = `#draft/d/${encodeURIComponent(it.rcept_no)}`; break;
  }
});

// ---------- AI 질문 ----------
const TOOL_NAMES = { search_disclosures: "공시 검색", get_disclosure: "공시 원문", company_financials: "DART 재무",
  alio_finance: "알리오 결산", company_history: "기업 히스토리", search_newsroom_articles: "기사 검색", search_my_mail: "내 메일",
  drug_price: "약가", drug_usage: "의약품 사용량", drug_patent_reexam: "특허·재심사", emergency_import_drugs: "긴급도입 의약품",
  clinical_trial_detail: "임상시험", medical_device_info: "의료기기 허가", medical_device_trial: "의료기기 임상",
  infectious_disease_stats: "감염병 통계", emergency_room_status: "응급실 현황", hospital_evaluation: "병원평가" };
const ASK_EXAMPLES = ["이번 주 기술이전 공시 목록", "유한양행 최근 3년 행보", "키트루다 상한금액과 사용금액",
  "지금 서울 응급실 진료 제한 있는 곳", "올해 백일해 월별 발생 추이", "이번 달 식약처 회수 명령"];

function linkify(text) {
  const frag = document.createDocumentFragment();
  let last = 0;
  for (const m of text.matchAll(/https?:\/\/[^\s)\]>]+/g)) {
    frag.append(text.slice(last, m.index));
    frag.append(el("a", { href: m[0], target: "_blank", rel: "noopener noreferrer", text: m[0] }));
    last = m.index + m[0].length;
  }
  frag.append(text.slice(last));
  return frag;
}
function answerBubble(answer, trace = []) {
  // qa.py 가 답변 끝에 붙이는 '확인 필요:' 경고는 기자가 놓치지 않도록 분리해 강조한다
  const marker = "\n\n확인 필요: ";
  const cut = (answer || "").indexOf(marker);
  const bodyText = cut >= 0 ? answer.slice(0, cut) : (answer || "");
  const warnText = cut >= 0 ? answer.slice(cut + 2) : "";
  const b = el("div", { class: "bubble a" }, el("div", {}, linkify(bodyText)));
  if (warnText) b.append(el("div", { class: "bubble-warn", role: "note", text: warnText }));
  const tools = trace.length
    ? el("div", { class: "tools" }, [...new Set(trace.map((t) => TOOL_NAMES[t.tool] || t.tool))].map((n) => el("span", { class: "tag-s", text: n })))
    : el("div", { class: "tools" });
  b.append(el("div", { class: "bubble-foot" }, tools,
    el("button", { class: "btn ghost xs", type: "button", text: "복사", onclick: () => copyText(answer || "", "답변을 복사했습니다.") })));
  return b;
}
function renderAskExamplesBar(show) {
  const box = $("#ask-examples-box");
  box.hidden = !show;
  if (!show) return;
  $("#ask-examples-list").replaceChildren(...ASK_EXAMPLES.map((q) =>
    el("li", {}, el("button", { class: "text-btn", type: "button", text: q, onclick: () => { box.open = false; sendQuestion(q); } }))));
}
async function renderChats() {
  const box = $("#chat");
  if (!state.me.llm_ready) {
    box.replaceChildren(el("div", { class: "empty" }, el("strong", { text: "AI 인증키가 등록되지 않았습니다" }), el("span", { text: "관리자가 .env에 인증키를 등록하면 사용할 수 있습니다." })));
    $("#ask-form").hidden = true;
    renderAskExamplesBar(false);
    return;
  }
  $("#ask-form").hidden = false;
  let items = [];
  try { ({ items } = await api("/api/chats")); }
  catch (err) {
    box.replaceChildren(el("div", { class: "empty" }, el("strong", { text: "대화 기록을 불러오지 못했습니다" }), el("span", { text: err.message }),
      el("p", { class: "next" }, el("button", { class: "text-btn", type: "button", text: "다시 시도", onclick: renderChats }))));
    renderAskExamplesBar(false);
    return;
  }
  box.replaceChildren(...items.reverse().flatMap((c) => [el("div", { class: "bubble q", text: c.question }), answerBubble(c.answer, c.trace)]));
  if (!items.length) {
    renderAskExamplesBar(false);
    box.append(el("div", { class: "examples" }, el("p", { class: "muted small", text: "질문 예" }),
      el("ul", { class: "text-list" }, ASK_EXAMPLES.map((q) =>
        el("li", {}, el("button", { class: "text-btn", type: "button", text: q, onclick: () => sendQuestion(q) }))))));
  } else renderAskExamplesBar(true);
  box.lastElementChild?.scrollIntoView({ block: "end" });
  $("#ask-input").focus({ preventScroll: true });
}
async function sendQuestion(q) {
  q = (q || "").trim();
  if (!q) return;
  if (!state.me.llm_ready) { toast("AI 인증키 등록 후 사용할 수 있습니다."); return; }
  const input = $("#ask-input");
  const submitBtn = $("#ask-form button[type=submit]");
  input.value = "";
  input.disabled = true;
  submitBtn.disabled = true;
  $(".examples", $("#chat"))?.remove();
  renderAskExamplesBar(true);
  const pending = el("div", { class: "bubble a muted", text: "자료 검색 중" });
  $("#chat").append(el("div", { class: "bubble q", text: q }), pending);
  pending.scrollIntoView({ block: "end" });
  try {
    const r = await api("/api/ask", { method: "POST", body: { question: q } });
    pending.replaceWith(answerBubble(r.answer, r.trace));
  } catch (err) { pending.textContent = err.message; pending.classList.remove("muted"); pending.classList.add("error"); }
  finally { input.disabled = false; submitBtn.disabled = false; input.focus({ preventScroll: true }); }
}
$("#ask-form").addEventListener("submit", (e) => { e.preventDefault(); sendQuestion($("#ask-input").value); });
$("#ask-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); sendQuestion(e.target.value); }
});

// ---------- 기사 초안 ----------
function updateDraftChars() {
  const val = $("#draft-text").value || "";
  const withSpace = val.length;
  const noSpace = val.replace(/\s+/g, "").length;
  $("#draft-chars").textContent = withSpace ? `공백 포함 ${withSpace.toLocaleString("ko-KR")}자 · 제외 ${noSpace.toLocaleString("ko-KR")}자` : "";
}
function focusDraftNumber(numStr) {
  const ta = $("#draft-text");
  const idx = ta.value.indexOf(numStr);
  if (idx < 0) { toast(`초안에서 '${numStr}'을 찾지 못했습니다.`); return; }
  ta.focus();
  ta.setSelectionRange(idx, idx + numStr.length);
  const line = ta.value.slice(0, idx).split("\n").length;
  ta.scrollTop = Math.max(0, (line - 4) * 22);
}
$("#draft-text").addEventListener("input", updateDraftChars);
$("#draft-source-clear").addEventListener("click", () => {
  state.draftSource = null;
  if (location.hash !== "#draft") location.hash = "#draft";
  else renderDrafts();
});
async function renderDrafts() {
  const src = state.draftSource;
  const title = $("#draft-form").elements.namedItem("title");
  $("#draft-source-clear").hidden = !src;
  if (src?.kind === "disclosure") {
    let label = "공시";
    try { const d = await api(`/api/disclosures/${encodeURIComponent(src.ref)}`); label = `${d.corp_name} · ${d.report_nm}`; } catch {}
    $("#draft-source").textContent = `${label}. 공시 원문은 자동으로 첨부됩니다. 취재 메모가 있으면 입력하세요.`;
    title.hidden = true;
  } else if (src?.kind === "mail") {
    $("#draft-source").textContent = "선택한 보도자료 메일을 원자료로 사용합니다.";
    title.hidden = true;
  } else {
    $("#draft-source").textContent = "보도자료나 취재 메모를 입력하세요. 공시 상세에서도 바로 작성할 수 있습니다.";
    title.hidden = false;
  }
  try {
    const { items } = await api("/api/drafts");
    $("#draft-list").replaceChildren(...(items.length ? items.map((d) => el("li", {},
      el("button", { type: "button", onclick: () => showDraft(d.id) }, `${fmtTime(d.created_at)} · ${d.source_title || "제목 없음"}`)))
      : [el("li", { class: "muted small", text: "작성한 초안이 없습니다." })]));
  } catch (err) {
    $("#draft-list").replaceChildren(el("li", { class: "error small", text: err.message }));
  }
}
function renderDraftResult(d) {
  $("#draft-result").hidden = false;
  $("#draft-text").value = d.draft;
  updateDraftChars();
  const miss = d.checks.filter((c) => !c.found);
  $("#draft-checks").replaceChildren(
    el("p", { class: `check-head${miss.length ? " warn" : ""}`, text: miss.length ? `원자료에서 확인되지 않은 숫자 ${miss.length}개 (누르면 본문에서 위치 표시)` : "모든 숫자가 원자료와 일치합니다." }),
    el("ul", { class: "checks" }, d.checks.map((c) => el("li", {},
      el("button", { class: `chk-btn${c.found ? "" : " miss"}`, type: "button", title: `${c.context} (누르면 본문에서 찾기)`,
        text: `${c.found ? "✓" : "✗"} ${c.number}`, onclick: () => focusDraftNumber(c.number) })))));
  $("#draft-examples").textContent = d.examples?.length ? "참고 기사: " + d.examples.map((e) => e.title).join(" / ") : "";
  $("#draft-result").scrollIntoView({ block: "start", behavior: "smooth" });
}
async function showDraft(id) { try { renderDraftResult(await api(`/api/drafts/${id}`)); } catch (e) { toast(e.message); } }
$("#draft-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!state.me.llm_ready) { toast("AI 인증키 등록 후 사용할 수 있습니다."); return; }
  const f = new FormData(e.target);
  const src = state.draftSource;
  const body = src ? { source_kind: src.kind, source_ref: src.ref, text: f.get("text") || "", kind: f.get("kind") }
    : { source_kind: "text", title: f.get("title") || "", text: f.get("text") || "", kind: f.get("kind") };
  const btn = e.target.querySelector("button[type=submit]");
  $("#draft-busy").hidden = false; btn.disabled = true;
  try { renderDraftResult(await api("/api/drafts", { method: "POST", body })); renderDrafts(); }
  catch (err) { toast(err.message); }
  finally { $("#draft-busy").hidden = true; btn.disabled = false; }
});
$("#draft-copy").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText($("#draft-text").value); toast("복사했습니다."); }
  catch { $("#draft-text").select(); toast("Ctrl+C로 복사하세요."); }
});

// ---------- 공공기관 결산 ----------
async function renderFinance() {
  let a;
  try { a = await api("/api/alio"); }
  catch (err) {
    $("#alio-finance").replaceChildren(el("div", { class: "empty" }, el("strong", { text: "결산 자료를 불러오지 못했습니다" }), el("span", { text: err.message }),
      el("p", { class: "next" }, el("button", { class: "text-btn", type: "button", text: "다시 시도", onclick: renderFinance }))));
    return;
  }
  $("#alio-status").textContent = a.enabled ? `${a.status}${a.last_poll_at ? " · 마지막 수집 " + fmtTime(a.last_poll_at) : ""}` : "알리오 수집 꺼짐";
  $("#alio-orgs").textContent = a.orgs.length ? a.orgs.map((o) => o.name).join(", ") : "기관 목록을 아직 불러오지 못했습니다.";
  $("#alio-missing").textContent = a.missing.length ? `알리오에 없는 기관명: ${a.missing.join(", ")}. config/alio.toml의 표기를 확인하세요.` : "";
  $("#alio-finance").replaceChildren(...(a.finance.length ? a.finance.map((f) => el("section", { class: "card stack" },
    el("div", { class: "row between" }, el("h2", { class: "h3", text: f.org }),
      el("a", { class: "source", href: f.url, target: "_blank", rel: "noopener noreferrer" }, "알리오 원문")),
    el("p", { class: "muted small", style: "margin:0", text: [f.title, f.unit].filter(Boolean).join(" · ") }),
    el("table", { class: "fin" }, el("thead", {}, el("tr", {}, ["항목", "당기", "전기", "증감", "증감률"].map((h) => el("th", { scope: "col", text: h })))),
      el("tbody", {}, f.items.map((i) => el("tr", {},
        el("td", { text: i.label + (i.year ? ` (${i.year})` : "") }), el("td", { text: won(i.value) }), el("td", { text: won(i.prev) }),
        el("td", { class: i.change > 0 ? "up" : i.change < 0 ? "down" : "", text: i.change == null ? "-" : (i.change > 0 ? "+" : "") + won(i.change) }),
        el("td", { class: i.pct > 0 ? "up" : i.pct < 0 ? "down" : "", text: i.pct == null ? "-" : `${i.pct > 0 ? "+" : ""}${i.pct}%` })))))))
    : [el("div", { class: "empty" }, el("strong", { text: "수집된 결산이 없습니다" }), el("span", { text: "결산 공시(통상 3~4월)가 올라오면 전년 대비 표가 생성됩니다." }))]));
}

// ---------- 기업 히스토리 ----------
const eok = (v) => {
  if (v == null) return "-";
  if (Math.abs(v) >= 1e8) return `${(v / 1e8).toLocaleString("ko-KR", { maximumFractionDigits: 1 })}억원`;
  return `${Math.round(v / 1e4).toLocaleString("ko-KR")}만원`;
};
const ymd = (s) => (s && s.length === 8 ? `${s.slice(0, 4)}.${s.slice(4, 6)}.${s.slice(6)}` : s || "");
const company = { data: null, all: false, summary: null, candTimer: null };

function companyRoute() {
  // #company, #company/회사명, #company/c/고유번호/회사명
  const rest = decodeURIComponent(location.hash.slice(1)).replace(/^company\/?/, "");
  if (!rest) return null;
  if (rest.startsWith("c/")) { const [, code, ...name] = rest.split("/"); return { corp_code: code, name: name.join("/") }; }
  return { name: rest };
}

async function renderCompany() {
  const r = companyRoute();
  $("#company-cands").hidden = true;
  if (!r) { $("#company-q").focus(); return; }
  $("#company-q").value = r.name || "";
  const years = $("#company-years").value;
  $("#company-body").replaceChildren(...Array.from({ length: 6 }, () => el("div", { class: "skeleton", "aria-hidden": "true" })));
  const p = new URLSearchParams({ name: r.name || "", years });
  if (r.corp_code) p.set("corp_code", r.corp_code);
  try {
    company.data = await api(`/api/company?${p}`);
    company.summary = null;
    drawCompany();
  } catch (e) {
    $("#company-body").replaceChildren(el("p", { class: "error", text: e.message }));
  }
}

function drawCompany() {
  const h = company.data;
  const body = $("#company-body");
  if (!h.company) { body.replaceChildren(el("div", { class: "empty" }, el("strong", { text: "회사를 찾지 못했습니다" }), el("span", { text: h.notice || "" }))); return; }
  const c = h.company;
  const shown = company.all ? h.filings : h.filings.filter((f) => f.level !== "gray");
  const sub = el("select", { "aria-label": "이 회사 공시 알림", onchange: (e) => setCompanySub(c.corp_name, e.target.value) },
    ...[["", "알림 받지 않음"], ["red", "중요 공시만 알림"], ["all", "모든 공시 알림"]].map(([v, t]) =>
      el("option", { value: v, text: t, ...(String(c.subscription || "") === v ? { selected: "selected" } : {}) })));
  const groups = [];
  let last = "";
  for (const f of shown) {
    const ym = (f.rcept_dt || "").slice(0, 6);
    if (ym !== last) { groups.push(el("div", { class: "group-head", role: "presentation" }, `${ym.slice(0, 4)}년 ${Number(ym.slice(4))}월`)); last = ym; }
    groups.push(el("div", { class: "item hist", role: "listitem" },
      el("span", { class: `lv ${f.level}`, text: (LV[f.level] || LV.yellow).label }),
      el("time", { class: "who mono", datetime: f.rcept_dt, text: ymd(f.rcept_dt).slice(5) }),
      f.in_feed ? el("a", { class: "title", href: `#d/${encodeURIComponent(f.rcept_no)}`, text: f.report_nm, title: f.report_nm })
        : el("a", { class: "title", href: f.url, target: "_blank", rel: "noopener noreferrer", text: f.report_nm, title: f.report_nm }),
      el("span", { class: "meta" },
        f.is_correction ? el("span", { class: "tag-s fix", text: "정정" }) : null,
        f.claimed_name ? el("span", { class: "claimed-by", text: f.written_url ? `${f.claimed_name} 기사화` : `담당 ${f.claimed_name}` }) : null)));
  }
  const fin = h.financials;
  body.replaceChildren(...[  // replaceChildren 은 null 을 글자 "null" 로 넣으므로 걸러 낸다
    el("div", { class: "company-head" },
      el("div", {},
        el("h2", { class: "d-title", text: c.corp_name }),
        el("p", { class: "d-corp" }, el("span", { text: [c.stock_code ? `상장 ${c.stock_code}` : "비상장", `DART ${c.corp_code}`, `최근 ${h.years}년`, c.watched ? "감시 기업" : null].filter(Boolean).join(" · ") }))),
      el("div", { class: "row" }, sub,
        state.me.llm_ready ? el("button", { class: "btn", type: "button", id: "company-ai", text: "AI 타임라인 요약", onclick: summarizeCompany }) : null,
        el("a", { class: "btn ghost", href: `https://dart.fss.or.kr/dsab007/main.do?textCrpNm=${encodeURIComponent(c.corp_name)}`, target: "_blank", rel: "noopener noreferrer", text: "DART에서 보기" }))),
    h.notice ? el("p", { class: "banner", text: h.notice }) : null,
    company.summary ? el("section", { class: "card stack" }, el("h3", { class: "section-label", text: "AI 타임라인 요약" }),
      el("p", { class: "pre", text: company.summary.summary }),
      el("p", { class: "muted small", text: `${company.summary.model} · 공시 목록과 기사 제목만 근거로 작성했습니다. 원문으로 확인한 뒤 쓰세요.` })) : null,
    fin && fin.rows.length ? el("section", { class: "stack" }, el("h3", { class: "section-label", text: `주요 실적 (${fin.year}년 사업보고서, ${fin.fs})` }),
      el("table", { class: "fin" },
        el("thead", {}, el("tr", {}, el("th", { scope: "col", text: "계정" }), ...(fin.rows[0].values.map((v) => el("th", { scope: "col", text: `${v.year}년` }))))),
        el("tbody", {}, fin.rows.map((r) => el("tr", {}, el("td", { text: r.account }), ...r.values.map((v) => el("td", { text: eok(v.amount) }))))))) : null,
    el("section", { class: "stack" },
      el("div", { class: "row between" },
        el("h3", { class: "section-label", text: `공시 ${shown.length}건` }),
        el("p", { class: "figures" }, `중요 `, el("span", { class: "num", text: h.counts.red }), el("span", { class: "sep", text: "·" }),
          `일반 `, el("span", { class: "num", text: h.counts.yellow }), el("span", { class: "sep", text: "·" }),
          `기록 `, el("span", { class: "num", text: h.counts.gray }), el("span", { class: "sep", text: "·" }),
          el("button", { class: "text-btn", type: "button", text: company.all ? "기록성 공시 숨기기" : "기록성 공시도 보기", onclick: () => { company.all = !company.all; drawCompany(); } }))),
      shown.length ? el("div", { class: "feed", role: "list" }, groups) : el("p", { class: "muted", text: "해당 기간 공시가 없습니다." })),
    el("section", { class: "stack" },
      el("h3", { class: "section-label", text: `청년의사 과거 기사 ${h.articles.length}건` }),
      h.articles.length ? el("ul", { class: "text-list" }, h.articles.map((a) => el("li", { class: "article-row" },
        el("time", { class: "mono muted", text: a.published_at }), el("a", { href: a.url, target: "_blank", rel: "noopener noreferrer", text: a.title }),
        a.author ? el("span", { class: "muted small", text: a.author }) : null)))
        : el("p", { class: "muted small", text: "수집된 자사 기사 중 이 회사 이름이 들어간 기사가 없습니다. 설정에서 기사 수집을 하면 늘어납니다." })),
  ].filter(Boolean));
}

async function summarizeCompany() {
  const c = company.data.company;
  const btn = $("#company-ai");
  btn.disabled = true; btn.textContent = "요약 중";
  try {
    company.summary = await api("/api/company/summary", { method: "POST", body: { name: c.corp_name, corp_code: c.corp_code, years: Number(company.data.years) } });
    drawCompany();
  } catch (e) { toast(e.message); btn.disabled = false; btn.textContent = "AI 타임라인 요약"; }
}

async function setCompanySub(name, levels) {
  try {
    if (!levels) await api(`/api/subscriptions?kind=company&value=${encodeURIComponent(name)}`, { method: "DELETE" });
    else await api("/api/subscriptions", { method: "POST", body: { kind: "company", value: name, levels } });
    company.data.company.subscription = levels || null;
    toast(levels ? `${name} ${levels === "all" ? "모든 공시" : "중요 공시"}를 알림으로 받습니다.` : `${name} 알림을 끊었습니다.`);
    loadCounts().catch(() => {});
  } catch (e) { toast(e.message); }
}

function goCompany(c) {
  $("#company-cands").hidden = true;
  const target = c.corp_code ? `#company/c/${c.corp_code}/${encodeURIComponent(c.corp_name)}` : `#company/${encodeURIComponent(c.corp_name)}`;
  if (location.hash === target) renderCompany(); else location.hash = target;
}

$("#company-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const q = $("#company-q").value.trim();
  if (!q) return;
  const sel = $("#company-cands [aria-selected=true] button");
  if (!$("#company-cands").hidden && sel) { sel.click(); return; }
  goCompany({ corp_name: q });
});
$("#company-q").addEventListener("keydown", (e) => {
  const opts = $$("#company-cands li");
  if ($("#company-cands").hidden || !opts.length || !["ArrowDown", "ArrowUp", "Escape"].includes(e.key)) return;
  e.preventDefault();
  if (e.key === "Escape") { $("#company-cands").hidden = true; return; }
  let i = opts.findIndex((o) => o.getAttribute("aria-selected") === "true");
  i = e.key === "ArrowDown" ? Math.min(i + 1, opts.length - 1) : Math.max(i - 1, 0);
  opts.forEach((o, j) => o.setAttribute("aria-selected", j === i ? "true" : "false"));
});
$("#company-years").addEventListener("change", () => { if (companyRoute()) renderCompany(); });
$("#company-q").addEventListener("input", (e) => {
  clearTimeout(company.candTimer);
  const q = e.target.value.trim();
  if (!q) { $("#company-cands").hidden = true; return; }
  company.candTimer = setTimeout(async () => {
    try {
      const { items } = await api(`/api/companies?q=${encodeURIComponent(q)}`);
      const list = $("#company-cands");
      list.replaceChildren(...items.map((c, i) => el("li", { role: "option", "aria-selected": i === 0 ? "true" : "false" },
        el("button", { type: "button", onclick: () => goCompany(c) }, c.corp_name, el("span", { class: "muted small", text: c.stock_code ? `  상장 ${c.stock_code}` : "  비상장" })))));
      list.hidden = !items.length;
    } catch { /* 후보는 보조 기능이라 조용히 넘어감 */ }
  }, 250);
});

// ---------- 메일 ----------
async function renderMail() {
  const off = !state.me.mail_enabled;
  $("#mail-off").hidden = !off;
  $("#mail-wrap").hidden = off;
  if (off) return;
  let items;
  try { ({ items } = await api("/api/mail")); }
  catch (err) {
    $("#mail-list").replaceChildren(el("div", { class: "empty" }, el("strong", { text: "메일을 불러오지 못했습니다" }), el("span", { text: err.message }),
      el("p", { class: "next" }, el("button", { class: "text-btn", type: "button", text: "다시 시도", onclick: renderMail }))));
    return;
  }
  $("#mail-list").replaceChildren(...(items.length ? items.map((m) => el("div", { class: "item", role: "listitem", tabindex: "0",
    onclick: () => openMail(m.id), onkeydown: (e) => { if (e.key === "Enter") openMail(m.id); } },
    el("span", { class: "lv", text: "메일" }), el("span", { class: "who", text: m.sender }), el("span", { class: "title", text: m.subject }),
    el("span", { class: "meta" }, m.embargo ? el("span", { class: "mail-embargo", text: "엠바고" }) : null, el("time", { class: "time", text: fmtTime(m.sent_at || m.first_seen_at) }))))
    : [el("div", { class: "empty" }, el("strong", { text: "수집된 메일이 없습니다" }), el("span", { text: "설정에서 메일을 연결하세요." }))]));
}
async function openMail(id) {
  let m;
  try { m = await api(`/api/mail/${id}`); } catch (err) { toast(err.message); return; }
  const box = $("#mail-detail");
  box.hidden = false;
  box.replaceChildren(el("div", { class: "muted small", text: `${m.sender} · ${fmtTime(m.sent_at)}` }), el("h2", { class: "h3", text: m.subject }),
    m.embargo ? el("p", { class: "mail-embargo", text: m.embargo }) : null, el("div", { class: "pre", text: m.body }),
    el("div", { class: "row" }, el("button", { class: "btn", type: "button", text: "초안 작성", onclick: () => (location.hash = `#draft/m/${m.id}`) })));
  box.scrollIntoView({ block: "start", behavior: "smooth" });
}

// ---------- 설정 ----------
async function renderSettings() {
  let me;
  try { me = (state.me = await api("/api/me")); } catch (err) { toast(err.message); return; }
  const kindName = { all: "보건의료 전체", watch: "감시 기업 전체", company: "기업", keyword: "키워드" };
  $("#subs").replaceChildren(...(me.subscriptions.length ? me.subscriptions.map((s) =>
    el("span", { class: "tag" }, `${kindName[s.kind]}${s.value ? ": " + s.value : ""}${s.kind === "company" && s.levels === "all" ? " (모든 공시)" : ""}`,
      el("button", { type: "button", "aria-label": `${s.value || kindName[s.kind]} 삭제`, text: "×", onclick: async () => {
        try { await api(`/api/subscriptions?kind=${s.kind}&value=${encodeURIComponent(s.value)}`, { method: "DELETE" }); renderSettings(); loadCounts(); }
        catch (err) { toast(err.message); }
      } }))) : [el("span", { class: "muted small", text: "지정된 항목이 없습니다." })]));
  $("#push-state").textContent = `알림 수신: 브라우저 ${me.push_devices}대 · PC 프로그램 ${(me.pc_devices || []).length}대 · 서버 ${me.alert_mode === "notify" ? "알림 발송 중" : "기록 모드(알림 미발송)"}`;
  $("#font-size").value = parseInt(getComputedStyle(document.documentElement).getPropertyValue("--fs")) || 14;
  $("#theme-select").value = store.get("nb-theme", "auto");
  $("#density-select").value = store.get("nb-density", "comfy");
  $("#reporter-form").reporter_id.value = me.reporter_id || "";
  $("#stylebook-meta").textContent = me.stylebook ? `${fmtTime(me.stylebook.updated_at)} 수정 · 기사 ${me.stylebook.source_count}편 분석` : "없음";
  try { $("#stylebook").value = (await api("/api/stylebook")).content || ""; } catch { $("#stylebook").value = ""; }
  $("#stylebook-build").disabled = !me.llm_ready;
  $("#mail-settings").hidden = !me.mail_enabled;
  const acc = me.mail_account;
  $("#mail-account-state").textContent = acc ? `연결: ${acc.username} · ${acc.folder}${acc.last_error ? " · 오류: " + acc.last_error : ""}` : "연결된 메일 계정이 없습니다.";
  renderPcDevices(me.pc_devices || []);
  renderMcp();
  $("#usage").textContent = me.llm_ready ? `이번 달 AI 사용 ${me.spent_krw.toLocaleString("ko-KR")}원 / 한도 ${me.limit_krw.toLocaleString("ko-KR")}원` : "AI 인증키가 등록되지 않았습니다.";
  pollArticles().catch(() => {});
}
function renderPcDevices(list) {
  $("#pc-devices").replaceChildren(...(list.length ? list.map((d) =>
    el("div", { class: "row" },
      el("span", { class: "small", text: `${d.name} · ${fmtTime(d.created_at)} 등록${d.last_seen_at ? " · 마지막 연결 " + fmtTime(d.last_seen_at) : ""}` }),
      el("button", { type: "button", class: "btn sm", text: "연결 해제", onclick: async () => {
        await api(`/api/devices/${d.id}`, { method: "DELETE" }); toast("연결을 해제했습니다."); renderSettings();
      } }))) : [el("span", { class: "muted small", text: "연결된 PC 프로그램이 없습니다." })]));
}
async function renderMcp() {
  let m;
  try { m = await api("/api/mcp"); } catch { $("#mcp-settings").hidden = true; return; }  // MCP_ENABLED=false
  $("#mcp-settings").hidden = false;
  $("#mcp-url").value = m.url;
  const list = m.connections.map((c) => `${c.client_name}(${fmtTime(c.connected_at)} 연결${c.last_used_at ? ", " + fmtTime(c.last_used_at) + " 사용" : ""})`);
  $("#mcp-state").textContent = (m.https ? "" : "아직 https 주소가 없어 이 PC 밖에서는 연결할 수 없습니다. ")
    + (list.length ? `연결된 앱: ${list.join(", ")}` : "연결된 앱이 없습니다.");
  $("#mcp-disconnect").disabled = !list.length;
}
$("#mcp-copy").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText($("#mcp-url").value); toast("주소를 복사했습니다."); }
  catch { $("#mcp-url").select(); toast("주소를 선택했습니다. Ctrl+C로 복사하세요."); }
});
$("#mcp-disconnect").addEventListener("click", async () => {
  if (!confirm("연결된 AI 앱을 모두 끊을까요? 다시 쓰려면 앱에서 커넥터를 다시 연결해야 합니다.")) return;
  try { await api("/api/mcp/connections", { method: "DELETE" }); toast("연결을 끊었습니다."); renderMcp(); }
  catch (err) { toast(err.message); }
});
$("#sub-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  try { await api("/api/subscriptions", { method: "POST", body: { kind: f.get("kind"), value: f.get("value") || "", levels: f.get("kind") === "company" ? f.get("levels") : "red" } }); e.target.reset(); renderSettings(); loadCounts(); }
  catch (err) { toast(err.message); }
});
$("#sub-form select[name=kind]").addEventListener("change", (e) => {
  $("#sub-form input").hidden = ["all", "watch"].includes(e.target.value);
  $("#sub-form select[name=levels]").hidden = e.target.value !== "company";
});
$("#reporter-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try { await api("/api/me/reporter", { method: "POST", body: { reporter_id: e.target.reporter_id.value.trim() } }); toast("저장했습니다."); renderSettings(); }
  catch (err) { toast(err.message); }
});
let articlesTimer;
async function pollArticles() {
  clearTimeout(articlesTimer);
  const st = await api("/api/articles/status");
  const j = st.job;
  let msg = `수집한 내 기사 ${st.count}편`;
  if (j?.state === "running") msg += ` · 수집 중 (확인 ${j.checked || 0}건, 추가 ${j.added || 0}건)`;
  else if (j?.state === "done") msg += ` · ${fmtTime(j.at)} 완료 (추가 ${j.added}건)`;
  else if (j?.state === "error") msg += ` · 오류: ${j.error}`;
  $("#articles-state").textContent = msg;
  if (j?.state === "running" && state.view === "settings") articlesTimer = setTimeout(pollArticles, 4000);
}
$("#articles-btn").addEventListener("click", async () => {
  try { const r = await api("/api/articles/collect", { method: "POST" }); toast(r.started ? "기사 수집을 시작했습니다." : r.message); pollArticles(); }
  catch (err) { toast(err.message); }
});
$("#stylebook-build").addEventListener("click", async (e) => {
  e.target.disabled = true;
  toast("스타일북 생성 중");
  try { const r = await api("/api/stylebook/build", { method: "POST" }); $("#stylebook").value = r.content; toast("스타일북을 생성했습니다. 내용을 검토하세요."); renderSettings(); }
  catch (err) { toast(err.message); }
  finally { e.target.disabled = false; }
});
$("#stylebook-save").addEventListener("click", async () => {
  try { await api("/api/stylebook", { method: "PUT", body: { content: $("#stylebook").value } }); toast("저장했습니다."); } catch (err) { toast(err.message); }
});
$("#mail-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try { await api("/api/mail/account", { method: "PUT", body: Object.fromEntries(new FormData(e.target).entries()) }); e.target.password.value = ""; toast("메일 계정을 연결했습니다."); renderSettings(); }
  catch (err) { toast(err.message); }
});
$("#mail-disconnect").addEventListener("click", async () => {
  if (!confirm("메일 연결을 해제하고 수집된 메일을 삭제합니다. 계속하시겠습니까?")) return;
  await api("/api/mail/account", { method: "DELETE" }); toast("연결을 해제했습니다."); renderSettings();
});
$("#font-size").addEventListener("input", (e) => { document.documentElement.style.setProperty("--fs", `${e.target.value}px`); store.set("nb-fs", e.target.value); });
$("#theme-select").addEventListener("change", (e) => applyTheme(e.target.value));
$("#density-select").addEventListener("change", (e) => applyDensity(e.target.value));

function applyTheme(t) {
  if (t === "auto") document.documentElement.removeAttribute("data-theme");
  else document.documentElement.setAttribute("data-theme", t);
  store.set("nb-theme", t);
}
function cycleTheme() {
  const order = ["auto", "light", "dark"];
  const next = order[(order.indexOf(store.get("nb-theme", "auto")) + 1) % 3];
  applyTheme(next);
  toast({ auto: "테마: 시스템 설정", light: "테마: 라이트", dark: "테마: 다크" }[next]);
}
function applyDensity(d) {
  if (d === "compact") document.documentElement.setAttribute("data-density", "compact");
  else document.documentElement.removeAttribute("data-density");
  store.set("nb-density", d);
}

// ---------- 푸시 알림 ----------
function b64ToBytes(b64) {
  const pad = "=".repeat((4 - (b64.length % 4)) % 4);
  const raw = atob((b64 + pad).replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
}
async function enablePush() {
  if (!("serviceWorker" in navigator) || !("PushManager" in window)) { toast("이 브라우저는 알림을 지원하지 않습니다. 아이폰은 홈 화면에 추가한 앱에서 설정하세요."); return; }
  const perm = await Notification.requestPermission();
  if (perm !== "granted") { toast("알림 권한이 차단되어 있습니다. 브라우저 설정에서 허용하세요."); return; }
  const reg = await navigator.serviceWorker.register("/sw.js");
  const { key } = await api("/api/push/key");
  const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64ToBytes(key) });
  await api("/api/push/subscribe", { method: "POST", body: sub.toJSON() });
  $("#push-btn").hidden = true;
  toast("이 기기에서 알림을 받습니다.");
  if (state.view === "settings") renderSettings();
}
$("#push-btn").addEventListener("click", () => enablePush().catch((e) => toast(e.message)));
$("#push-enable").addEventListener("click", () => enablePush().catch((e) => toast(e.message)));
$("#push-test").addEventListener("click", async () => {
  try { const { sent } = await api("/api/push/test", { method: "POST" }); toast(sent ? `테스트 알림을 ${sent}대에 보냈습니다.` : "알림 수신 기기가 없습니다. 먼저 알림을 설정하세요."); }
  catch (err) { toast(err.message); }
});
async function checkPushButton() {
  if (!("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) return;
  const reg = await navigator.serviceWorker.getRegistration();
  const sub = reg && (await reg.pushManager.getSubscription());
  $("#push-btn").hidden = !!sub && Notification.permission === "granted";
}

// ---------- 관리자 ----------
async function renderAdmin() {
  let st, us, mt;
  try { [st, us, mt] = await Promise.all([api("/api/admin/status"), api("/api/admin/users"), api("/api/admin/metrics")]); }
  catch (err) { toast(err.message); return; }
  const t = mt.totals;
  const kv = (k, v) => [el("dt", { text: k }), el("dd", { text: v })];
  $("#metrics-totals").replaceChildren(...kv("수집 공시", `${t.disclosures}건 (중요 ${t.red}건)`), ...kv("발송 알림", `${t.alerts}건`),
    ...kv("수집 가동률", t.uptime_pct == null ? "DART 인증키 없음" : `${t.uptime_pct}%`), ...kv("AI 비용", `${t.cost_krw.toLocaleString("ko-KR")}원`));
  $("#metrics-users").replaceChildren(...mt.users.map((u) => el("tr", {}, el("td", { text: u.display_name }), el("td", { text: u.claims }),
    el("td", { text: u.written }), el("td", { text: u.questions }), el("td", { text: u.drafts }), el("td", { text: `${u.cost_krw.toLocaleString("ko-KR")}원` }))));
  $("#admin-status").replaceChildren(
    el("dt", { text: "DART" }), el("dd", { text: `${st.dart_status} · 오늘 호출 ${st.dart_calls_today}건` }),
    el("dt", { text: "마지막 수집" }), el("dd", { text: st.last_poll_at ? fmtTime(st.last_poll_at) : "-" }),
    el("dt", { text: "알림 모드" }), el("dd", { text: st.alert_mode === "notify" ? "알림 발송" : "기록 모드 (.env에서 ALERT_MODE=notify로 전환)" }),
    el("dt", { text: "알리오" }), el("dd", { text: st.alio_status }),
    el("dt", { text: "식약처·국회" }), el("dd", { text: `${st.gov_status}${st.gov_last_poll_at ? " · 마지막 수집 " + fmtTime(st.gov_last_poll_at) : ""}` }),
    ...Object.entries(st.gov_feeds || {}).flatMap(([k, v]) => [el("dt", { class: "sub", text: k }), el("dd", { class: "small", text: v })]),
    el("dt", { text: "AI" }), el("dd", { text: st.llm }), el("dt", { text: "메일" }), el("dd", { text: st.mail }));
  $("#users").replaceChildren(...us.users.map((u) => el("tr", {},
    el("td", { text: u.display_name }), el("td", { text: u.username }), el("td", { text: u.role === "admin" ? "관리자" : "기자" }),
    el("td", {}, `${u.spent_krw.toLocaleString("ko-KR")} / `, el("input", { class: "limit-input", type: "number", min: "0", step: "1000", value: u.limit_krw,
      "aria-label": `${u.display_name} 월 한도(원)`, onchange: async (e) => {
        try { await api(`/api/admin/users/${u.id}/limit`, { method: "POST", body: { krw: Number(e.target.value) } }); toast("한도를 변경했습니다."); }
        catch (err) { toast(err.message); }
      } }), "원"),
    el("td", { text: u.active ? "활성" : "비활성" }),
    el("td", {}, u.id === state.me.id ? null : el("button", { class: "btn xs", type: "button", text: u.active ? "비활성화" : "활성화",
      onclick: async () => {
        try { await api(`/api/admin/users/${u.id}/active?active=${u.active ? 0 : 1}`, { method: "POST" }); renderAdmin(); }
        catch (err) { toast(err.message); }
      } })))));
  $("#events").replaceChildren(...st.events.map((ev) => el("li", { text: `${fmtTime(ev.at)} [${ev.kind}] ${ev.detail || ""}` })));
}
$("#invite-btn").addEventListener("click", async () => {
  try {
    const r = await api("/api/admin/invites", { method: "POST", body: { role: "reporter" } });
    $("#invite-url").value = r.url;
    $("#invite-url").select();
    try { await navigator.clipboard.writeText(r.url); toast("초대 링크를 복사했습니다."); } catch { toast("초대 링크를 생성했습니다."); }
  } catch (err) { toast(err.message); }
});

// ---------- 휴대폰 '더보기' ----------
$("#more-tab").addEventListener("click", (e) => { e.stopPropagation(); setSidebar(!$(".sidebar").classList.contains("open")); });
$("#side-close").addEventListener("click", () => setSidebar(false));
$("#sidebar-backdrop").addEventListener("click", () => setSidebar(false));
document.addEventListener("click", (e) => {
  const sb = $(".sidebar");
  if (sb.classList.contains("open") && !sb.contains(e.target)) setSidebar(false);
});

// ---------- 실시간 갱신 (1분마다) ----------
async function refresh() {
  if (!state.me || document.hidden) return;
  try {
    await loadCounts();
    if (state.view !== "list" || state.loading) return;
    if (state.listFailed) { await loadList(true); return; }
    if (state.q) return;
    const req = state.listReq;
    const { items } = await api(listQuery());
    if (req !== state.listReq) return;
    const known = new Set(state.items.map((i) => i.rcept_no));
    const fresh = items.filter((i) => !known.has(i.rcept_no));
    if (!fresh.length) return;
    const selId = state.items[state.selected]?.rcept_no;
    state.items = [...fresh, ...state.items];
    state.selected = selId ? state.items.findIndex((i) => i.rcept_no === selId) : -1;
    renderList(new Set(fresh.map((f) => f.rcept_no)));
    toast(`새 공시 ${fresh.length}건`);
    renderToday().catch(() => {});
  } catch {}
}
setInterval(refresh, 60_000);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) store.set("nb-last-visit", new Date().toISOString());
  else refresh();
});

// ---------- 시작 ----------
async function boot() {
  try { state.me = await api("/api/me"); } catch { return; }
  $("#auth").hidden = true;
  $("#app").hidden = false;
  $$(".admin-only").forEach((n) => (n.hidden = state.me.role !== "admin"));
  $("#me-name").textContent = state.me.display_name;
  $("#me-avatar").textContent = initials(state.me.display_name);
  const lv = store.get("nb-last-visit");
  state.lastVisit = lv ? new Date(lv) : new Date(Date.now() - 12 * 3600 * 1000);
  store.set("nb-last-visit", new Date().toISOString());
  checkPushButton().catch(() => {});
  api("/api/summary").then(applyStatus).catch(() => {});
  if (!location.hash || location.hash === "#") location.replace("#s/inbox");
  else route();
}

(function init() {
  const fs = store.get("nb-fs");
  if (fs) document.documentElement.style.setProperty("--fs", `${fs}px`);
  applyTheme(store.get("nb-theme", "auto"));
  applyDensity(store.get("nb-density", "comfy"));
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
  if (location.hash.startsWith("#join/")) showAuth(location.hash.slice(6));
  else boot();
})();
