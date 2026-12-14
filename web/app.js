/* ============================================================
   直播数据采集助手 · 网页工作台前端
   ============================================================ */
const $ = (s, root = document) => root.querySelector(s);
const $$ = (s, root = document) => Array.from(root.querySelectorAll(s));

const state = {
  boot: null,
  activePage: "dashboard",
  groupKey: "",
  talentSelected: new Set(),
  talentAccounts: [],
  scheduleResult: null,
  editingRoom: null,
  watchTimer: null,
  watchRunning: false,
  watchPhotos: {},
  shotOpen: {},
  shotSig: {},
  frChats: null,
  frChatsTried: false,
  schedMode: "grid",
  schedTemplateMode: "link",
  schedHeaders: [],
  schedRows: loadSchedRows(),
  todaySourceMode: "grid",
  todayTemplateMode: "link",
  todayHeaders: [],
};

/** 在线排班存在浏览器本地，刷新页面 / 重开窗口都还在。 */
function loadSchedRows() {
  try {
    const rows = JSON.parse(localStorage.getItem("liveboard.schedRows") || "[]");
    return Array.isArray(rows) ? rows : [];
  } catch (e) { return []; }
}

function saveSchedRows() {
  try {
    localStorage.setItem("liveboard.schedRows", JSON.stringify(state.schedRows));
  } catch (e) { /* 存不下就算了，不影响生成 */ }
}

const PAGE_META = {
  dashboard: ["OVERVIEW", "看板"],
  watch: ["WATCH", "直播值守"],
  data: ["ARCHIVE", "数据"],
  schedule: ["PLANNER", "排班"],
  feishu: ["FEISHU", "飞书报表"],
  talent: ["CREATORS", "达人数据"],
  settings: ["SYSTEM", "设置"],
};

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function toast(msg, ms = 2600) {
  const el = $("#toast");
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { el.hidden = true; }, ms);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  let data = null;
  try { data = await res.json(); } catch (e) { data = {}; }
  if (!res.ok) throw new Error(data.error || `请求失败 ${res.status}`);
  return data;
}

function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

function fmt(value) {
  const text = String(value ?? "").trim();
  return text || "—";
}

function num2(value) {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(String(value).replace(/,/g, "").replace("%", "").trim());
  if (!Number.isFinite(n)) return String(value);
  return n.toLocaleString("zh-CN", {
    minimumFractionDigits: 2, maximumFractionDigits: 2,
  });
}

function pct2(value) {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(String(value).replace(/,/g, "").replace("%", "").trim());
  if (!Number.isFinite(n)) return String(value);
  return `${n.toFixed(2)}%`;
}

/** 表格单元格：数字保留两位小数；纯文本原样。 */
function cell2(value) {
  if (typeof value === "number") {
    return Number.isInteger(value) ? String(value) : value.toFixed(2);
  }
  const text = String(value ?? "").trim();
  if (!text) return "";
  if (!/^[-\d.,%]+$/.test(text)) return text;
  const n = Number(text.replace(/,/g, "").replace("%", ""));
  if (!Number.isFinite(n)) return text;
  return n.toFixed(2) + (text.endsWith("%") ? "%" : "");
}

/* ---------------- 导航 ---------------- */
function bindNav() {
  $$("#nav .nav-item").forEach(btn => {
    btn.addEventListener("click", () => showPage(btn.dataset.page));
  });
}

function showPage(page) {
  state.activePage = page;
  $$("#nav .nav-item").forEach(b => b.classList.toggle("active", b.dataset.page === page));
  $$(".page").forEach(p => p.classList.toggle("active", p.dataset.page === page));
  const [eyebrow, title] = PAGE_META[page] || ["", ""];
  $("#pageEyebrow").textContent = eyebrow;
  $("#pageTitle").textContent = title;
  window.scrollTo({ top: 0, behavior: "smooth" });
  if (page === "data") loadRecords();
  if (page === "schedule") fillFeishuLink();
  if (page === "feishu") refreshFeishuReport();
  if (page === "talent") renderTalentAccounts();
  if (page === "settings") loadSettings();
  if (page === "watch") refreshWatch();
  if (page === "dashboard") refreshDashboard();
}

/* ---------------- 初始化 ---------------- */
async function loadBootstrap() {
  const boot = await api("/api/bootstrap");
  state.boot = boot;

  $("#dataCount").textContent = boot.records_total;
  $("#dataToday").textContent = boot.today_count;
  $("#dataLatest").textContent = num2(boot.latest_cost);

  renderWatchGroups();
  renderSettingsRooms();
  renderSettingsGroups();
  renderTodayRooms();
  fillFeishuLink();
  if (!state.talentAccounts.length) {
    state.talentAccounts = boot.talent_accounts || [];
  }
  renderTalentAccounts();
  dashFilters();
  refreshDashboard();
  if (boot.watch) renderWatch(boot.watch);
}

/* ---------------- 采集页 ---------------- */
async function pollJob(jobId, logEl, stateEl) {
  let result = null;
  for (;;) {
    let job;
    try { job = await api(`/api/jobs/${jobId}`); }
    catch (e) { if (stateEl) stateEl.textContent = e.message; return null; }
    if (logEl) {
      logEl.textContent = (job.logs || []).join("\n");
      logEl.scrollTop = logEl.scrollHeight;
    }
    if (stateEl) {
      stateEl.textContent = job.status === "running" ? "进行中…"
        : job.status === "done" ? "已完成" : "出错";
    }
    if (job.status === "done") { result = job.result; break; }
    if (job.status === "error") {
      if (logEl) {
        logEl.textContent += `\n\n${job.error || ""}`;
        logEl.scrollTop = logEl.scrollHeight;
      }
      break;
    }
    await sleep(900);
  }
  return result;
}

/* ---------------- 看板：运营概览（排班 × 采集记录） ---------------- */
const DASH = { data: null, room: "", anchor: "", start: "", end: "" };

function toNum(value) {
  const n = Number(String(value ?? "").replace(/[,%\s]/g, ""));
  return Number.isFinite(n) ? n : 0;
}

function dashYmd(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function dashMoney(v) {
  const n = Number(v) || 0;
  if (n === 0) return "0";
  if (Math.abs(n) >= 10000) return `${(n / 10000).toFixed(n >= 100000 ? 0 : 1)}万`;
  return n.toFixed(n >= 100 ? 0 : 2);
}

/** 迷你走势线（KPI 卡右上角）。 */
function dashSpark(values, color) {
  const list = values.filter(v => v != null).map(v => Number(v));
  if (list.length < 2) return "";
  const max = Math.max(...list, 1e-6);
  const min = Math.min(...list, 0);
  const span = max - min || 1;
  const w = 64, h = 22;
  const pts = list.map((v, i) => {
    const x = (i / (list.length - 1)) * w;
    const y = h - ((v - min) / span) * (h - 4) - 2;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  return `<svg class="spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">`
    + `<polyline points="${pts.join(" ")}" fill="none" stroke="${color}" `
    + `stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round"/></svg>`;
}

function dashDelta(cur, prev) {
  if (prev == null || !prev) return `<i class="kpi-delta">较上期 —</i>`;
  const diff = (cur - prev) / Math.abs(prev) * 100;
  const up = diff >= 0;
  return `<i class="kpi-delta ${up ? "up" : "down"}">${up ? "▲" : "▼"} ${Math.abs(diff).toFixed(1)}%</i>`;
}

async function refreshDashboard(fresh = false) {
  try { DASH.data = await api(`/api/dashboard${fresh ? "?fresh=1" : ""}`); }
  catch (e) { /* 网络抖动下一拍再试 */ }
  renderDashboard();
}

function dashFilters() {
  const payload = DASH.data?.data || {};
  const rooms = [...new Set([
    ...(payload.rooms || []),
    ...(payload.rows || []).map(r => r.room),
    ...Object.keys(payload.by_room || {}),
  ].filter(Boolean))];
  const anchors = [...new Set((payload.rows || []).map(r => r.anchor).filter(Boolean))];
  const keepRoom = DASH.room, keepAnchor = DASH.anchor;
  const fill = (sel, list, keep, allLabel) => {
    const el = $(sel);
    if (!el) return;
    const now = [...el.options].map(o => o.value);
    const want = ["", ...list];
    // 选项没变就别重画，免得正在下拉的时候被 5 秒轮询刷掉
    if (now.length === want.length && now.every((v, i) => v === want[i])) {
      el.value = keep;
      return;
    }
    el.innerHTML = `<option value="">${allLabel}</option>`
      + list.map(v => `<option>${esc(v)}</option>`).join("");
    el.value = keep;
  };
  fill("#dfRoom", rooms, keepRoom, "全部直播间");
  fill("#dfAnchor", anchors, keepAnchor, "全部主播");
}

function dashPass(r) {
  if (DASH.room && r.room !== DASH.room) return false;
  if (DASH.anchor && r.anchor !== DASH.anchor) return false;
  if (DASH.start && r.date < DASH.start) return false;
  if (DASH.end && r.date > DASH.end) return false;
  return true;
}

/** 走势/KPI 序列：跟着筛选走。
 *  有排班段 → 按筛选后的段按天聚合（直播间+主播都生效）；
 *  没排班选了单间 → 用该间的按天记录；
 *  否则 → 全部记录。 */
function dashSeries() {
  const payload = DASH.data?.data || {};
  const dateOk = d => (!DASH.start || d.date >= DASH.start)
                   && (!DASH.end || d.date <= DASH.end);
  const rows = (payload.rows || []).filter(dashPass);
  if (rows.length) {
    const g = {};
    rows.forEach(r => {
      const d = g[r.date] || (g[r.date] = { date: r.date, cost: 0, gmv: 0, refund: 0, rn: 0 });
      d.cost += r.cost || 0;
      d.gmv += r.gmv || 0;
      if (r.refund != null) { d.refund += r.refund; d.rn += 1; }
    });
    return { from: "rows", days: Object.keys(g).sort().map(k => ({
      date: k, cost: g[k].cost, gmv: g[k].gmv,
      refund: g[k].rn ? g[k].refund / g[k].rn : null,
    })).filter(dateOk) };
  }
  if (DASH.room && (payload.by_room || {})[DASH.room]) {
    return { from: "room", days: (payload.by_room[DASH.room] || []).filter(dateOk) };
  }
  return { from: "all", days: (payload.days || []).filter(dateOk) };
}

/** 上一窗口（同样长度、紧挨着筛选起点之前），与当前序列同源。 */
function dashPrevDays(days) {
  const payload = DASH.data?.data || {};
  const n = Math.max(1, days.length);
  const scopeOk = r => (!DASH.room || r.room === DASH.room)
                    && (!DASH.anchor || r.anchor === DASH.anchor);
  const rowsAll = (payload.rows || []).filter(scopeOk);
  let all;
  if (rowsAll.length) {
    const g = {};
    rowsAll.forEach(r => {
      const d = g[r.date] || (g[r.date] = { date: r.date, cost: 0, gmv: 0, refund: 0, rn: 0 });
      d.cost += r.cost || 0;
      d.gmv += r.gmv || 0;
      if (r.refund != null) { d.refund += r.refund; d.rn += 1; }
    });
    all = Object.keys(g).sort().map(k => ({
      date: k, cost: g[k].cost, gmv: g[k].gmv,
      refund: g[k].rn ? g[k].refund / g[k].rn : null }));
  } else if (DASH.room && (payload.by_room || {})[DASH.room]) {
    all = payload.by_room[DASH.room] || [];
  } else {
    all = payload.days || [];
  }
  const first = days[0]?.date || "";
  const idx = all.findIndex(d => d.date === first);
  if (idx <= 0) return [];
  return all.slice(Math.max(0, idx - n), idx);
}

function renderKpis(rows, series) {
  const days = series.days;
  const prev = dashPrevDays(days);
  const sum = (arr, k) => arr.reduce((s, d) => s + (d[k] || 0), 0);
  const avgRef = arr => {
    const list = arr.filter(d => d.refund != null);
    return list.length ? list.reduce((s, d) => s + d.refund, 0) / list.length : null;
  };
  const cost = sum(days, "cost");
  const gmv = sum(days, "gmv");
  const refund = avgRef(days);
  const scope = series.from === "rows"
    ? (DASH.room || DASH.anchor ? "当前筛选" : "全部")
    : series.from === "room" ? "单间（未生成排班）" : "全部";
  const done = rows.filter(r => r.target > 0 && r.gmv >= r.target * 10000).length;
  const cards = [
    { label: "成交金额", value: dashMoney(gmv), delta: dashDelta(gmv, sum(prev, "gmv")),
      spark: dashSpark(days.map(d => d.gmv), "#e4572e"), sub: scope },
    { label: "总消耗", value: dashMoney(cost), delta: dashDelta(cost, sum(prev, "cost")),
      spark: dashSpark(days.map(d => d.cost), "#2f8f6b"), sub: `${days.length} 天有记录` },
    { label: "退款率", value: refund == null ? "—" : `${refund.toFixed(2)}%`,
      delta: dashDelta(refund, avgRef(prev)),
      spark: dashSpark(days.map(d => d.refund), "#c0392b"), sub: scope },
    { label: "达标场次", value: rows.length ? `${done}` : "—",
      unit: rows.length ? ` / ${rows.length} 段` : "",
      delta: `<i class="kpi-delta">完成率 ≥ 100%</i>`,
      sub: rows.length ? "排班时段对照" : "生成排班后可看" },
  ];
  $("#dashKpis").innerHTML = cards.map(c => `
    <article class="kpi-card">
      <span class="kpi-label">${c.label}</span>
      <div class="kpi-value">${esc(c.value)}<small>${esc(c.unit || "")}</small></div>
      <div class="kpi-foot">${c.delta}<em>${esc(c.sub)}</em></div>
      ${c.spark ? `<div class="kpi-spark">${c.spark}</div>` : ""}
    </article>`).join("");
}

/** 时段结束分钟（跨天段自动 +1440）。 */
function dashSpanEnd(r) {
  const [, e] = String(r.span || "").split("-");
  const [h, m] = String(e || "0:0").split(":").map(Number);
  let end = (h || 0) * 60 + (m || 0);
  const [sh] = String(r.span || "0:0").split("-");
  const [shh, smm] = sh.split(":").map(Number);
  if (end <= (shh || 0) * 60 + (smm || 0)) end += 1440;
  return end;
}

function renderHighlights(rows) {
  const now = new Date();
  const today = dashYmd(now);
  const nowMin = now.getHours() * 60 + now.getMinutes();
  const next = rows.find(r => r.date === today && dashSpanEnd(r) > nowMin);
  const top = rows.slice().sort((a, b) => (b.gmv || 0) - (a.gmv || 0))[0];
  const worst = rows.filter(r => r.refund != null)
    .sort((a, b) => (b.refund || 0) - (a.refund || 0))[0];
  const cards = [
    next && {
      tag: "下一场 / 进行中", value: next.span, accent: "",
      sub: `${next.room} · ${next.anchor || "主播待定"}`, foot: `目标 ${next.target ? `${next.target}万` : "—"}`,
    },
    top && (top.gmv || 0) > 0 && {
      tag: "成交最高场次", value: dashMoney(top.gmv), accent: "hot",
      sub: `${top.date} ${top.span} · ${top.anchor || "—"}`,
      foot: `${top.room} · 消耗 ${dashMoney(top.cost)}`,
    },
    worst && {
      tag: "退款率最高场次", value: `${worst.refund.toFixed(2)}%`, accent: "warn",
      sub: `${worst.date} ${worst.span} · ${worst.anchor || "—"}`,
      foot: worst.room,
    },
  ].filter(Boolean);
  $("#dashHl").innerHTML = cards.length ? cards.map(c => `
    <article class="hl-card ${c.accent}">
      <span class="hl-tag">${c.tag}</span>
      <strong>${esc(c.value)}</strong>
      <p>${esc(c.sub)}</p>
      <em>${esc(c.foot || "")}</em>
    </article>`).join("") : "";
}

/** 成交走势：柱=成交金额，线=退款率（右轴）。 */
function renderTrend(days) {
  const host = $("#dashTrend");
  if (!days.length) {
    host.innerHTML = `<div class="empty"><span>所选区间还没有采集记录</span></div>`;
    return;
  }
  const W = 760, H = 250, L = 46, R = 40, T = 14, B = 26;
  const plotW = W - L - R, plotH = H - T - B;
  const maxV = Math.max(...days.map(d => Math.max(d.gmv, d.cost)), 1);
  const yMax = maxV * 1.12;
  const maxR = Math.max(...days.map(d => d.refund || 0), 1);
  const slot = plotW / days.length;
  const barW = Math.max(3, Math.min(26, slot * 0.52));
  const yOf = v => T + plotH - (v / yMax) * plotH;
  const rOf = v => T + plotH - (v / maxR) * plotH;
  const grid = [0, 0.25, 0.5, 0.75, 1].map(p => {
    const y = T + plotH - p * plotH;
    return `<line x1="${L}" y1="${y.toFixed(1)}" x2="${W - R}" y2="${y.toFixed(1)}" class="chart-grid"/>`
      + `<text x="${L - 8}" y="${(y + 4).toFixed(1)}" class="chart-ytick" text-anchor="end">${dashMoney(yMax * p)}</text>`;
  }).join("");
  const bars = days.map((d, i) => {
    const x = L + slot * i + (slot - barW) / 2;
    const y = yOf(d.gmv);
    const h = Math.max(d.gmv > 0 ? 2 : 0, T + plotH - y);
    return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${h.toFixed(1)}" rx="3" class="chart-bar"><title>${d.date} 成交 ${dashMoney(d.gmv)} · 消耗 ${dashMoney(d.cost)}</title></rect>`;
  }).join("");
  const pts = days.map((d, i) =>
    `${(L + slot * i + slot / 2).toFixed(1)},${rOf(d.refund || 0).toFixed(1)}`).join(" ");
  const rAxis = [0, 0.5, 1].map(p =>
    `<text x="${W - R + 6}" y="${(rOf(maxR * p) + 4).toFixed(1)}" class="chart-ytick">${(maxR * p).toFixed(1)}%</text>`).join("");
  const step = Math.ceil(days.length / 10);
  const xticks = days.map((d, i) => i % step ? "" :
    `<text x="${(L + slot * i + slot / 2).toFixed(1)}" y="${H - 6}" class="chart-xtick" text-anchor="middle">${d.date.slice(5)}</text>`).join("");
  host.innerHTML = `<svg viewBox="0 0 ${W} ${H}" class="trend-svg" preserveAspectRatio="xMidYMid meet">`
    + grid + bars + `<polyline points="${pts}" fill="none" class="chart-line"/>` + rAxis + xticks + `</svg>`;
  $("#trendSub").textContent = `${days.length} 天 · 柱 = 成交金额 · 线 = 退款率（右轴）`;
}

function renderRank(rows) {
  const payload = DASH.data?.data || {};
  const dateOk = d => (!DASH.start || d.date >= DASH.start)
                   && (!DASH.end || d.date <= DASH.end);
  let list, sub;
  if (rows.length) {
    // 有排班段：按主播排（支持单选主播后看它相对其他主播的位置）
    const pool = (payload.rows || []).filter(
      r => (!DASH.room || r.room === DASH.room) && dateOk(r));
    const groups = {};
    pool.forEach(r => {
      const a = r.anchor || "—";
      groups[a] = groups[a] || { gmv: 0, cost: 0, segs: 0 };
      groups[a].gmv += r.gmv || 0;
      groups[a].cost += r.cost || 0;
      groups[a].segs += 1;
    });
    list = Object.entries(groups)
      .map(([name, v]) => ({ name, ...v }));
    sub = `${list.length} 位主播 · 按成交金额${DASH.anchor ? "（当前主播标蓝）" : ""}`;
  } else {
    // 没排班：按直播间排（记录口径）；单选直播间时只留这一间
    list = Object.entries(payload.by_room || {})
      .filter(([name]) => !DASH.room || name === DASH.room)
      .map(([name, days]) => ({
        name,
        gmv: days.filter(dateOk).reduce((s, d) => s + (d.gmv || 0), 0),
        cost: days.filter(dateOk).reduce((s, d) => s + (d.cost || 0), 0),
        segs: days.filter(dateOk).length,
      }));
    sub = `${list.length} 间直播间 · 按成交金额（无排班，记录口径）`;
  }
  list.sort((a, b) => b.gmv - a.gmv);
  list = list.slice(0, 6);
  if (!list.length || list.every(x => !x.gmv && !x.cost)) {
    $("#rankSub").textContent = sub;
    $("#dashRank").innerHTML = `<div class="empty"><span>所选区间还没有对照数据</span></div>`;
    return;
  }
  $("#rankSub").textContent = sub;
  const max = Math.max(...list.map(x => x.gmv), 1);
  $("#dashRank").innerHTML = list.map((x, i) => `
    <div class="rank-item">
      <div class="rank-top">
        <i class="rank-no ${i < 3 ? "top" : ""}">${i + 1}</i>
        <strong>${esc(x.name)}</strong>
        <b>${dashMoney(x.gmv)}</b>
      </div>
      <div class="rank-bar"><i style="width:${Math.max(3, Math.round(x.gmv / max * 100))}%"></i></div>
      <span class="rank-sub">${rows.length ? `${x.segs} 段 · ` : ""}消耗 ${dashMoney(x.cost)}</span>
    </div>`).join("");
}

/** 分时数据表列：和飞书分时表一致，直播间由上方下拉选，所以表里不再重复这一列。 */
const DASH_COLS = [
  ["日期", "日期"], ["主播", "主播"], ["目标gmv", "目标gmv"],
  ["实时完成率", "实时完成率"], ["时段起止", "时间"],
  ["分时消耗", "该小时投放金额"], ["单小时gmv", "单小时gmv"],
  ["单小时roi", "单小时Roi"], ["单人总roi", "单人总roi"],
  ["单人总gmv", "单人总gmv"], ["整体roi", "整体roi"],
  ["当前退货率", "累计退货率"], ["小时退货率", "小时退货率"],
  ["总销售额", "总销售额（加智能优惠券）"], ["总消耗", "总消耗"],
  ["千川智能优惠券", "智能优惠券"], ["平台补贴金额", "平台补贴"],
  ["百应大屏GMV", "百应大屏gmv"], ["直投消耗", "直投消耗"],
  ["直投整体GMV", "直投整体GMV"], ["单主播直投消耗", "单主播直投消耗"],
  ["主播直投成交gmv", "单主播直投成交gmv"],
  ["单主播直投roi", "单主播直投roi"],
];
const DASH_PCT_COLS = ["实时完成率", "当前退货率", "小时退货率"];
const DASH_ROI_COLS = ["单小时roi", "单人总roi", "整体roi", "直投roi", "单主播直投roi"];
const DASH_MONEY_COLS = [
  "分时消耗", "单小时gmv", "单人总gmv", "总销售额", "总消耗", "千川智能优惠券",
  "平台补贴金额", "百应大屏GMV", "用户实际支付金额", "直投消耗", "直投整体GMV",
  "直投智能优惠券", "单主播直投消耗", "主播直投成交gmv",
];
const DASH_NUM_KEYS = new Set([
  ...DASH_PCT_COLS, ...DASH_ROI_COLS, ...DASH_MONEY_COLS, "目标gmv",
]);

function dashCellText(key, value) {
  if (value === "" || value === null || value === undefined) return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return esc(String(value));
  if (key === "目标gmv") return n >= 1000 ? num2(n) : `${Number(n.toFixed(2))}万`;
  if (DASH_PCT_COLS.includes(key)) return `${n.toFixed(2)}%`;
  if (DASH_ROI_COLS.includes(key)) return n.toFixed(2);
  if (DASH_MONEY_COLS.includes(key)) return num2(n);
  return esc(String(value));
}

function renderTable(rows) {
  const allRooms = !DASH.room;
  const headRow = $("#dashTable thead tr");
  if (headRow) {
    headRow.innerHTML = (allRooms ? `<th>直播间</th>` : "")
      + DASH_COLS.map(([key, label]) =>
        `<th class="${DASH_NUM_KEYS.has(key) ? "num" : ""}">${esc(label)}</th>`).join("");
  }
  const today = schedToday();
  const todayRows = rows.filter(r => r.date === today);
  todayRows.sort((a, b) => {
    if (allRooms && a.room !== b.room) return String(a.room).localeCompare(String(b.room), "zh");
    return dashSpanEnd(a) - dashSpanEnd(b);
  });
  // 同一主播的连续时段、同一天的日期像飞书分时表那样合并成一格
  const MERGE_KEYS = ["主播", "目标gmv", "单人总roi", "单人总gmv"];
  const buildSpans = list => {
    const spans = list.map(() => ({}));
    if (!list.length) return spans;
    spans[0]["日期"] = list.length;
    for (let k = 1; k < list.length; k++) spans[k]["日期"] = 0;
    let i = 0;
    while (i < list.length) {
      let j = i + 1;
      while (j < list.length && list[j].anchor === list[i].anchor
        && list[j].anchor && list[j].date === list[i].date) j++;
      const n = j - i;
      for (const key of MERGE_KEYS) spans[i][key] = n;
      for (let k = i + 1; k < j; k++) {
        for (const key of MERGE_KEYS) spans[k][key] = 0;
      }
      i = j;
    }
    return spans;
  };
  const cellsHtml = (r, spans = {}) => {
    const cells = r.cells || {};
    let html = "";
    for (const [key] of DASH_COLS) {
      if (spans[key] === 0) continue;
      const cls = DASH_NUM_KEYS.has(key) ? "num" : "";
      const merged = spans[key] > 1 ? ` rowspan="${spans[key]}"` : "";
      html += `<td${merged} class="${cls}${merged ? " dash-merge" : ""}">`
        + `${dashCellText(key, cells[key])}</td>`;
    }
    return html;
  };
  let body = "";
  if (allRooms) {
    // 「全部」时按直播间分组，第一行显示直播间名并合并单元格
    let i = 0;
    while (i < todayRows.length) {
      let j = i;
      while (j < todayRows.length && todayRows[j].room === todayRows[i].room) j++;
      const span = j - i;
      const group = todayRows.slice(i, j);
      const spans = buildSpans(group);
      for (let k = 0; k < span; k++) {
        body += `<tr>`
          + (k === 0 ? `<td rowspan="${span}" class="dash-room">${esc(group[0].room)}</td>` : "")
          + cellsHtml(group[k], spans[k]) + `</tr>`;
      }
      i = j;
    }
  } else {
    const spans = buildSpans(todayRows);
    body = todayRows.map((r, k) => `<tr>${cellsHtml(r, spans[k])}</tr>`).join("");
  }
  const colSpan = DASH_COLS.length + (allRooms ? 1 : 0);
  $("#dashRows").innerHTML = body
    || `<tr><td colspan="${colSpan}" class="entry-empty">今天还没有排班时段</td></tr>`;
}

function renderDashboard() {
  const payload = DASH.data?.data || {};
  // 排班换过之后，之前选中的直播间可能已经不存在了 → 自动回到「全部」
  const rooms = [...new Set((payload.rows || []).map(r => r.room).filter(Boolean))];
  if (DASH.room && rooms.length && !rooms.includes(DASH.room)) {
    DASH.room = "";
    if ($("#dfRoom")) $("#dfRoom").value = "";
  }
  dashFilters();
  const rows = (payload.rows || []).filter(dashPass);
  const series = dashSeries();
  const empty = $("#dashEmpty");
  // 没排班明细时表格空着提示，但 KPI/走势单靠采集记录照样出
  if (!payload.rows?.length && !series.days.length) {
    empty.hidden = false;
    $("#dashRows").innerHTML = "";
    $("#dashKpis").innerHTML = "";
    $("#dashHl").innerHTML = "";
    $("#dashTrend").innerHTML = "";
    $("#dashRank").innerHTML = "";
    $("#dashSub").textContent = "还没有排班明细和采集记录";
    return;
  }
  empty.hidden = Boolean(payload.rows?.length);
  $("#dashSub").textContent = payload.rows?.length
    ? `排班 ${payload.rows.length} 段 · 命中 ${rows.length} 段 · 更新于 ${payload.updated.slice(11, 19)}`
    : `暂无排班明细（先去「排班」生成）· 显示采集记录汇总 · 更新于 ${payload.updated.slice(11, 19)}`;
  renderKpis(rows, series);
  renderHighlights(rows);
  renderTrend(series.days);
  renderRank(rows);
  renderTable(rows);
}

function bindDashboardFilters() {
  // 直播间 / 主播下拉改完立刻生效，不用再点「搜索」；日期区间仍走搜索
  const applySel = () => {
    DASH.room = $("#dfRoom").value;
    DASH.anchor = $("#dfAnchor").value;
    renderDashboard();
  };
  $("#dfRoom").addEventListener("change", applySel);
  $("#dfAnchor").addEventListener("change", applySel);
  $("#dfApply").addEventListener("click", () => {
    DASH.room = $("#dfRoom").value;
    DASH.anchor = $("#dfAnchor").value;
    DASH.start = $("#dfStart").value;
    DASH.end = $("#dfEnd").value;
    renderDashboard();
  });
  $("#dfReset").addEventListener("click", () => {
    DASH.room = DASH.anchor = DASH.start = DASH.end = "";
    $("#dfStart").value = "";
    $("#dfEnd").value = "";
    dashFilters();
    renderDashboard();
  });
  $("#dashRefresh").addEventListener("click", async () => {
    await refreshDashboard(true);
    toast("已刷新");
  });
}
function metric(label, value, kind = "money") {
  let text;
  if (kind === "pct") text = pct2(value);
  else if (kind === "plain") {
    const n = Number(value);
    text = Number.isFinite(n) ? n.toFixed(2) : fmt(value);
  } else text = num2(value);
  return `<div class="metric"><span>${label}</span><b>${esc(text)}</b></div>`;
}

function resultText(result) {
  // 微信里复制的那串：5分钟消耗×12 的「X.XK小时」+ 飞书表的单小时ROI + 单人总ROI
  if (result?.report_line) return result.report_line;
  const v = result?.values || {};
  return `【${result?.room_name || result?.room || "未命名"}】`
    + `消耗 ${num2(v.cost)}，优惠券 ${num2(v.coupon)}，`
    + `补贴 ${num2(v.subsidy)}，GMV ${num2(v.pay_amount)}，`
    + `退货率 ${pct2(v.refund_rate)}`;
}

/** 这一轮两个 ROI 都没有：给提示补一句「无投产数据」，文本里保持留空。 */
function resultRoiNote(result) {
  const s = result?.sheet_roi || {};
  const missing = s["时段"] && s["单小时Roi"] == null && s["单人总roi"] == null;
  return missing ? "（本时段无投产数据，ROI 已留空）" : "";
}

function copyImage(url) {
  if (!url) return toast("这一轮没有这张截图");
  fetch(url).then(r => r.blob()).then(blob => {
    if (!window.ClipboardItem) throw new Error("no clipboard");
    return navigator.clipboard.write([new ClipboardItem({ "image/png": blob })]);
  }).then(() => toast("图片已复制"))
    .catch(() => { openLightbox(url); toast("浏览器不支持直接复制，已打开原图，右键复制"); });
}

/** 把千川/罗盘/素材表现三张竖着拼成一张再复制，微信里一粘就是三张。 */
async function copyImagesCombined(urls, label = "三张大屏") {
  const list = (urls || []).filter(Boolean);
  if (!list.length) return toast("这一轮没有大屏截图");
  let merged = null;
  try {
    const bitmaps = [];
    for (const url of list) {
      const blob = await (await fetch(url)).blob();
      bitmaps.push(await createImageBitmap(blob));
    }
    const naturalHeight = bitmaps.reduce((sum, b) => sum + b.height, 0);
    // 浏览器画布高度有上限；3~5 间 × 3 张时按比例缩一下，保证能装进一张图
    const scale = Math.min(1, 15000 / naturalHeight);
    const width = Math.round(Math.max(...bitmaps.map(b => b.width)) * scale);
    const height = Math.round(naturalHeight * scale);
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, width, height);
    let y = 0;
    for (const bitmap of bitmaps) {
      const drawW = Math.round(bitmap.width * scale);
      const drawH = Math.round(bitmap.height * scale);
      ctx.drawImage(bitmap, 0, y, drawW, drawH);
      y += drawH;
    }
    merged = await new Promise(resolve => canvas.toBlob(resolve, "image/png"));
    if (!window.ClipboardItem) throw new Error("no clipboard");
    await navigator.clipboard.write([
      new ClipboardItem({ "image/png": merged }),
    ]);
    toast(`${label}已合并复制（${list.length} 张）`);
  } catch (e) {
    if (merged) {
      const link = document.createElement("a");
      link.href = URL.createObjectURL(merged);
      link.download = "三张大屏.png";
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 4000);
      toast("浏览器不让直接写剪贴板，已下载合并图，可直接拖进微信");
    } else {
      openLightbox(list[0]);
      toast("合并失败，已打开第一张，右键保存");
    }
  }
}

function dashboardUrls(result) {
  const shots = result?.shot_urls || {};
  return ["千川", "罗盘", "素材表现"].map(k => shots[k]).filter(Boolean);
}

function openLightbox(url) {
  $("#lightboxImg").src = url;
  $("#lightbox").hidden = false;
}
$("#lightbox").addEventListener("click", () => { $("#lightbox").hidden = true; });

/* ---------------- 直播值守 ---------------- */
function roomLabel(key) {
  const room = (state.boot?.rooms || []).find(r => r.key === key);
  return room ? room.name : key;
}

function goSettingsGroups() {
  showPage("settings");
  $('#settingTabs .tab[data-tab="rooms"]').click();
}

function liveBadge(rec) {
  // 只有接口确认过的 2/4 才显示在播/已结束；其余一律中性，绝不拿旧状态充数。
  if (!rec) {
    return { cls: "unknown", text: "确认中", at: "", tip: "还没有接口确认" };
  }
  const at = rec.confirmed_at || "";
  if (rec.state === "live") {
    return { cls: "live", text: "直播中", at,
      tip: `接口确认直播中 · 最后确认 ${at}（server_cur_ts=${rec.server_cur_ts}）` };
  }
  if (rec.state === "ended") {
    return { cls: "ended", text: "已结束", at,
      tip: `接口确认已结束 · live_end_time=${rec.live_end_time || "空"} · 最后确认 ${at}` };
  }
  if (rec.stale) {
    return { cls: "unknown", text: "确认中", at,
      tip: `接口最后确认 ${at}，已 ${Math.round(rec.age)} 秒没有新响应` };
  }
  return { cls: "unknown", text: "未知", at,
    tip: `接口 live_status=${rec.live_status}，不是 2/4，不判在播也不判已结束` };
}

function roomLiveChip(key, rec, withName = true) {
  const s = liveBadge(rec);
  return `<span class="room-live ${s.cls}" title="${esc(s.tip)}">
    <i class="room-dot"></i>${withName ? `<b>${esc(roomLabel(key))}</b>` : ""}
    <em>${s.text}</em>${s.at ? `<span class="room-at">最后确认 ${esc(s.at)}</span>` : ""}
  </span>`;
}

function renderWatchGroups() {
  const groups = state.boot?.groups || [];
  if (!state.groupKey && groups.length) state.groupKey = groups[0].key;
  if (!groups.length) {
    $("#watchGroups").innerHTML = `
      <div class="empty">
        <span>还没有采集组</span>
        <p>去「设置 → 直播间管理 → 采集组」建一个，值守只跑组里的直播间。</p>
        <button class="btn primary" onclick="goSettingsGroups()">去设置建组</button>
      </div>`;
    return;
  }
  const live = state.watchLive?.rooms || {};
  $("#watchGroups").innerHTML = groups.map(g => {
    const rooms = g.rooms || [];
    return `
    <div class="group-card ${g.key === state.groupKey ? "on" : ""}" data-key="${esc(g.key)}">
      <strong>${esc(g.name || g.key)}</strong>
      <span>${rooms.length} 间</span>
      <div class="group-rooms">
        ${rooms.map(key => roomLiveChip(key, live[key])).join("")}
      </div>
    </div>`;
  }).join("");
  $$(".group-card", $("#watchGroups")).forEach(card => {
    card.addEventListener("click", () => {
      state.groupKey = card.dataset.key;
      renderWatchGroups();
    });
  });
}

function renderWatchLast(results) {
  state.watchLast = results || [];
  const photos = state.watchPhotos || {};
  const host = $("#watchCopyList");
  const known = new Set(state.watchLast.map(r => r.room));
  // 本轮刚拍到的图先出卡：首轮还没有结果卡时也能马上看到图，不用等整轮
  const extras = state.watchRunning
    ? Object.entries(photos)
        .filter(([key]) => !known.has(key))
        .map(([key, p]) => ({ room: key, room_name: p.name || key,
                              values: {}, shot_urls: p.shots || {},
                              photos_only: true }))
    : [];
  if (!state.watchLast.length && !extras.length) {
    host.innerHTML = `<span class="watch-hint">值守跑完第一轮后，每间直播间都会出现一组复制按钮。</span>`;
    return;
  }
  // 内容没变就不重建：2 秒轮询一次，重建会把所有图片重新拉一遍，反而更慢
  const cacheKey = JSON.stringify([
    state.watchLast.concat(extras).map(r => [r.room, r.at, r.hourly,
      r.values, r.shot_urls, r.errors, r.photos_only]),
    photos, state.shotOpen, state.watchLive,
  ]);
  if (host.dataset.key === cacheKey) return;
  host.dataset.key = cacheKey;
  host.innerHTML = state.watchLast.concat(extras).map((r, i) => {
    const v = r.values || {};
    const fresh = (photos[r.room] || {}).shots || {};
    // 拍到一张就先显示一张，别等整轮所有间一起出
    const merged = Object.assign({}, r.shot_urls || {}, fresh);
    const shots = Object.entries(merged).filter(([, url]) => url);
    const sig = shots.map(([, url]) => url).join("|");
    if (state.shotSig[r.room] !== sig) {
      state.shotSig[r.room] = sig;
      if (Object.keys(fresh).length) state.shotOpen[r.room] = true;
    }
    const open = !!state.shotOpen[r.room];
    if (r.photos_only) {
      return `<div class="copy-room">
        <div class="copy-room-head">
          <strong>${esc(r.room_name || r.room || "未命名")}</strong>
          <span>本轮图片已到，正在读数…</span>
        </div>
        <div class="shot-strip">
          ${shots.map(([tag, url]) => `
            <figure class="shot-card" onclick="openLightbox('${url}')">
              <img src="${url}" alt="${esc(tag)}" loading="lazy">
              <figcaption><span>${esc(tag)}</span><span>本轮</span></figcaption>
            </figure>`).join("")}
        </div>
      </div>`;
    }
    const errors = r.errors || [];
    const warn = errors.find(e => String(e).includes("流速")) || errors[0] || "";
    const cost5 = String(v.cost_5min ?? "").replace(/,/g, "");
    const flow = cost5 !== "" && Number.isFinite(Number(cost5))
      ? num2(Number(cost5) * 12) + "/小时" : "—";
    const meta = `5分钟消耗 ${num2(v.cost_5min)} · 流速 ${flow} · ROI ${num2(v.roi_5min)}`
      + (v.tip_range ? ` · ${esc(v.tip_range)}` : "");
    // 这一轮按类型该有哪些图：整点轮是 千川/罗盘/提示框，15 分钟轮只有提示框。
    // 缺哪张、缺哪项都直接写出来，卡片不因少图或缺数消失。
    const expected = r.hourly ? ["千川", "罗盘", "提示框"] : ["提示框"];
    const missShots = expected.filter(tag => !merged[tag]);
    const missValues = r.missing || [];
    const detail = [
      shots.length ? `图 ${shots.length} 张：${shots.map(([tag]) => tag).join("/")}` : "图 0 张",
      missShots.length ? `缺图：${missShots.join("、")}` : "",
      missValues.length ? `缺项：${missValues.join("、")}` : "",
      r.shot_metric ? `截图指标：${r.shot_metric}` : "",
      r.cost_legend_state ? `分时图指标：${r.cost_legend_state}` : "",
      r.shot_error ? `截图失败：${r.shot_error}` : "",
      r.live_conflict ? `接口冲突：${r.live_conflict}` : "",
      r.no_schedule_segment
        ? "在播但今天排班缺时段（no_schedule_segment），本轮未写表，请补排班"
        : "",
      r.need_login
        ? `需重新登录千川${r.login_reason ? `：${r.login_reason}` : ""}`
        : "",
      r.mask_detected ? `遮罩：${r.mask_detected}` : "",
    ].filter(Boolean).join(" · ");
    return `<div class="copy-room">
      <div class="copy-room-head">
        <strong>${esc(r.room_name || r.room || "未命名")}</strong>
        ${roomLiveChip(r.room || "", (state.watchLive?.rooms || {})[r.room || ""], false)}
        <span>${meta}</span>
      </div>
      <p class="copy-detail">${esc(detail)}</p>
      ${warn ? `<p class="copy-warn">⚠ ${esc(warn)}</p>` : ""}
      <div class="copy-bar">
        <button class="btn primary small" onclick="copyWatchTextAt(${i})">复制文本</button>
        <button class="btn primary small" onclick="copyWatchFlowAt(${i})">复制5分钟流速</button>
        <button class="btn ghost small" onclick="copyWatchDashAt(${i})">复制大屏（千川+罗盘+素材表现）</button>
        <button class="btn ghost small" onclick="toggleWatchShotsAt(${i})">${open ? "收起截图" : "展开截图"}</button>
        <button class="btn ghost small" onclick="manualFlowAt(${i})">手动采集</button>
      </div>
      <div class="shot-strip" id="watchShots${i}" ${open ? "" : "hidden"}>
        ${shots.map(([tag, url]) => `
          <figure class="shot-card" onclick="openLightbox('${url}')">
            <img src="${url}" alt="${esc(tag)}" loading="lazy">
            <figcaption><span>${esc(tag)}</span><span>本轮</span></figcaption>
          </figure>`).join("")}
      </div>
    </div>`;
  }).join("");
}

function watchRoomAt(index) {
  return (state.watchLast || [])[index];
}

async function copyWatchTextAt(index) {
  const result = watchRoomAt(index);
  if (!result) return toast("这一轮没有这间直播间");
  const key = result.room || "";
  let text = resultText(result);
  let note = "";
  try {
    // 飞书 ROI 是公式，一直在变；复制时现读一遍，别把十几分钟前的数发出去
    const fresh = await api(`/api/watch/copy?room=${encodeURIComponent(key)}`);
    if (fresh && fresh.line) text = fresh.line;
    if (fresh && fresh.roi_missing) note = "（本时段无投产数据，ROI 已留空）";
  } catch (e) { /* 飞书没读到时用这一轮存下的文本 */ }
  navigator.clipboard.writeText(text)
    .then(() => toast(`已复制：${text}${note}`));
}

function copyWatchFlowAt(index) {
  const result = watchRoomAt(index);
  const url = (result?.shot_urls || {})["提示框"];
  if (!url) return toast("这间没截到 5 分钟提示框");
  copyImage(url);
}

function copyWatchDashAt(index) {
  const result = watchRoomAt(index);
  const urls = dashboardUrls(result);
  if (!urls.length) return toast("这间没有大屏截图");
  copyImagesCombined(urls, "大屏");
}

function toggleWatchShotsAt(index) {
  const box = $(`#watchShots${index}`);
  if (!box) return;
  const room = (state.watchLast || [])[index]?.room || `#${index}`;
  box.hidden = !box.hidden;
  // 记住开/关：每 2~5 秒会重绘一次，不记就会被重新收起
  state.shotOpen[room] = !box.hidden;
  const bar = box.previousElementSibling;
  const btn = bar && Array.from(bar.querySelectorAll("button"))
    .find(b => String(b.textContent || "").includes("截图"));
  if (btn) btn.textContent = box.hidden ? "展开截图" : "收起截图";
  if (!box.hidden) box.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

async function manualFlowAt(index) {
  const result = watchRoomAt(index);
  if (!result) return toast("这一轮没有这间直播间");
  const key = result.room || "";
  if (!key) return toast("缺少直播间标识，没法手动采集");
  const name = result.room_name || key;
  state.manualBusy = state.manualBusy || new Set();
  if (state.manualBusy.has(key)) return toast("这一间正在手动采集中…");
  state.manualBusy.add(key);
  toast(`手动采集中：${name}（只补 5 分钟流速）…`);
  try {
    const job = await api("/api/watch/manual", {
      method: "POST",
      body: JSON.stringify({ room: key }),
    });
    const done = await pollJob(job.job, null, null);
    await refreshWatch();
    if (!done) return toast("手动采集失败，详见任务日志");
    const item = (done.results || [])[0] || {};
    const fresh = done.values || 0;
    toast(fresh
      ? (item.flow_ok
        ? `手动采集完成：${name}（数值 + 5分钟流速已更新）`
        : `数值已更新，流速没采到：${item.tip_error || "提示框还没回填"}`)
      : `这间没取到数：${(item.errors || [])[0] || "大屏可能没打开"}`);
  } catch (e) {
    toast(`手动采集失败：${e.message || e}`);
  } finally {
    state.manualBusy.delete(key);
  }
}

function renderWatch(watch) {
  const on = !!watch.running;
  state.watchRunning = on;
  state.watchPhotos = watch.photos || {};
  state.watchLive = watch.live || { rooms: {} };
  renderWatchLast(watch.last);
  if (state.activePage === "watch") renderWatchGroups();
  $("#watchBanner").classList.toggle("on", on);
  $("#watchDot").classList.toggle("on", on);
  $("#watchTitle").textContent = on ? "值守进行中" : "值守未启动";
  $("#watchSub").textContent = on
    ? `开始于 ${watch.started || ""} · ${(watch.rooms || []).length} 间`
    : "选一个采集组：每间按表里自己的时段起点排 15 分钟轮，每小时第一轮截图取数。";
  $("#watchStart").disabled = on;
  $("#watchStop").disabled = !on;
  renderWatchLog(watch.logs);
  renderCompassBlock(watch.compass);
  renderWatchHealth(watch.health, on);
}

// 值守健康态：无人值守时只回答两件事 —— 还活着吗、要不要我动手。
function renderWatchHealth(health, running) {
  const line = $("#watchHealth");
  if (!line) return;
  const h = health || {};
  if (!running || !h.title) { line.hidden = true; return; }
  line.hidden = false;
  const color = h.state === "needs_human" ? "#b91c1c"
    : h.state === "warn" ? "#c2410c" : "#15803d";
  const when = h.at ? ` ${h.at}` : "";
  line.style.color = color;
  line.textContent = `值守状态：${h.title}${when}`
    + (h.auto ? `｜${h.auto}` : "")
    + (h.action ? `｜${h.action}` : "")
    + (h.detail ? `（${h.detail}）` : "");
}

// 值守日志：把 "[21:00:30] xxx" 拆成时间 chip + 正文，按关键词上色。
const WATCH_LOG_LEVELS = [
  ["error", /(失败|错误|异常|报错|登录墙|封盘|打不开|不可用|为空|没开出来)/],
  ["skip", /(跳过|已结束|本轮不采|不采|没有对应时段|下播)/],
  ["warn", /(超时|缺项|缺图|没认到|没取到|没等到|重试|回退|确认中|占用|落后|未确认)/],
  ["ok", /(采到|取到|完成|已写入|写入|成功|已启动|解除|直播中|在播)/],
];
const WATCH_LOG_ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" };

function watchLogLine(raw) {
  const text = String(raw || "");
  const hit = text.match(/^\[(\d{2}:\d{2}:\d{2})\]\s*([\s\S]*)$/);
  const time = hit ? hit[1] : "";
  const msg = hit ? hit[2] : text;
  const level = (WATCH_LOG_LEVELS.find(([, re]) => re.test(msg)) || ["info"])[0];
  const safe = msg.replace(/[&<>"]/g, (c) => WATCH_LOG_ESC[c]) || "&nbsp;";
  return `<div class="log-line ${level}">`
    + (time ? `<span class="log-time">${time}</span>` : "")
    + `<span class="log-msg">${safe}</span></div>`;
}

function renderWatchLog(lines) {
  const box = $("#watchLog");
  if (!box) return;
  const list = Array.isArray(lines) ? lines.filter(Boolean) : [];
  // 内容没变就不重建，免得每次轮询把用户往上翻的位置弹回底部。
  const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 30;
  const key = list.join("\n");
  if (box.dataset.key !== key) {
    box.innerHTML = list.length
      ? list.map(watchLogLine).join("")
      : '<div class="log-empty">还没有日志。先扫码登录，再开始值守。</div>';
    box.dataset.key = key;
  }
  if (stick) box.scrollTop = box.scrollHeight;
}

function renderCompassBlock(cb) {
  const line = $("#watchBlock");
  const unblock = $("#watchUnblock");
  if (!line || !unblock) return;
  if (!cb) { line.hidden = true; unblock.hidden = true; return; }
  unblock.hidden = !cb.blocked;
  line.hidden = false;
  if (cb.blocked) {
    const ev = cb.evidence || {};
    const shot = ev.shot ? String(ev.shot).split(/[\\/]/).pop() : "";
    const mins = (cb.blocked_minutes === null || cb.blocked_minutes === undefined)
      ? "" : ` · 已 ${cb.blocked_minutes} 分钟`;
    line.textContent = `罗盘：封盘于 ${cb.blocked_at || "-"}${mins}`
      + `（${cb.blocked_reason || "登录墙"}`
      + (shot ? `，证据 ${shot}` : "，无截图证据") + "）"
      + (cb.expired ? " · 已过期，下一轮自动复核" : " · 重新登录后点右边按钮解除");
    return;
  }
  const by = { user: "手动解除", login: "重新登录后自动解除",
    ttl: "超时自动解除" }[cb.unblocked_by] || "";
  line.textContent = "罗盘：正常" + (by ? `（${cb.unblocked_at || ""} ${by}）` : "");
}

async function refreshWatch() {
  try {
    const watch = await api("/api/watch/status");
    renderWatch(watch);
  } catch (e) { /* 服务刚起时忽略 */ }
}

function bindWatch() {
  const login = async (account, label) => {
    try {
      const { job } = await api("/api/watch/login", {
        method: "POST", body: JSON.stringify({ account }),
      });
      const log = $("#watchLog");
      log.textContent = `正在打开${label}扫码窗口…`;
      await pollJob(job, log, $("#watchTitle"));
      toast(`${label}登录流程结束`);
      refreshWatch();
    } catch (e) { toast(e.message); }
  };
  $("#watchLoginCompass").addEventListener("click", () => login("compass_1", "罗盘"));
  $("#watchLoginFangzhou").addEventListener("click", () => login("fangzhou_1", "方舟"));
  $("#watchUnblock").addEventListener("click", async () => {
    try {
      const r = await api("/api/watch/compass/unblock", {
        method: "POST", body: "{}",
      });
      toast(r.cleared ? "已解除封盘，下一轮恢复访问" : "当前没有封盘");
      refreshWatch();
    } catch (e) { toast(`解除封盘失败：${e.message || e}`); }
  });
  $("#watchRooms").addEventListener("click", async () => {
    try {
      const { job } = await api("/api/watch/rooms", { method: "POST", body: "{}" });
      const log = $("#watchLog");
      log.textContent = "正在刷新三个店铺的在播场次…";
      const result = await pollJob(job, log, $("#watchTitle"));
      if (result) {
        const rooms = result.rooms || [];
        log.textContent += `\n共 ${rooms.length} 间在播：\n`
          + rooms.map(r => `· ${r.name || r.room || ""} ${r.store || ""}`).join("\n");
      }
    } catch (e) { toast(e.message); }
  });
  $("#watchStart").addEventListener("click", async () => {
    if (!state.groupKey) return toast("先去「设置 → 直播间管理」建一个采集组");
    try {
      const { job } = await api("/api/watch/start", {
        method: "POST", body: JSON.stringify({ group: state.groupKey }),
      });
      await pollJob(job, $("#watchLog"), $("#watchTitle"));
      refreshWatch();
    } catch (e) { toast(e.message); }
  });
  $("#watchStop").addEventListener("click", async () => {
    await api("/api/watch/stop", { method: "POST", body: "{}" });
    toast("已发出停止指令");
    setTimeout(refreshWatch, 800);
  });
  // 值守跑着的时候 2 秒刷一次，图片拍一张就能看到一张；平时 5 秒。
  const tick = () => {
    if (state.activePage === "watch") refreshWatch();
    if (state.activePage === "dashboard") refreshDashboard();
    if (state.activePage === "feishu") refreshFeishuReport();
    const fast = state.activePage === "watch" && state.watchRunning;
    state.watchTimer = setTimeout(tick, fast ? 2000 : 5000);
  };
  state.watchTimer = setTimeout(tick, 5000);
  bindDashboardFilters();
  // 立即采一轮：以前点了没有任何反馈（其实在后台跑 1~3 分钟），
  // 现在按钮转「采集中…」、把日志打到值守日志区、完了给一句结果。
  $("#watchCollectNow").addEventListener("click", async () => {
    const btn = $("#watchCollectNow");
    if (btn.disabled) return;
    const groups = state.boot?.groups || [];
    const keys = [...new Set(groups.flatMap(g => g.rooms || []))];
    if (!keys.length) return toast("先去「设置 → 直播间管理」建采集组");
    const log = $("#watchLog");
    const restore = () => { btn.disabled = false; btn.textContent = "立即采一轮"; };
    btn.disabled = true;
    btn.textContent = "采集中…";
    if (log) log.textContent = `正在采集 ${keys.length} 间（约 1~2 分钟）…`;
    try {
      const { job } = await api("/api/collect", {
        method: "POST",
        body: JSON.stringify({ rooms: keys, material: false }),
      });
      const result = await pollJob(job, log, $("#watchTitle"));
      await refreshWatch();
      refreshDashboard(true);
      if (!result) { toast("采集没完成，看看值守日志"); return; }
      const list = result.results || [];
      const ok = list.filter(r => Object.keys(r.values || {}).length).length;
      const skip = list.length - ok;
      toast(`采集结束：${ok} 间有数${skip ? `，${skip} 间没取到` : ""}`, 4200);
    } catch (e) {
      toast(`采集失败：${e.message}`, 4500);
    } finally {
      restore();
    }
  });
}

/* ---------------- 飞书报表 ---------------- */
function renderFeishuReport(st) {
  if (!st) return;
  const on = !!st.running;
  const watchOn = !!st.watch_running;
  $("#frBanner .watch-state").classList.toggle("on", on);
  $("#frTitle").textContent = on
    ? (watchOn ? "飞书报表运行中" : "值守已停止，报表待命")
    : "飞书报表未启动";
  $("#frSub").textContent = on
    ? (watchOn
      ? `开始于 ${st.started || ""} · 已发送 ${st.sent || 0} 条`
      : "值守停了，报表不会发；值守重新启动后自动接上。")
    : (watchOn
      ? "值守在跑，点「启动报表」开始发群。"
      : "需要先启动「直播值守」，报表只发值守采到的数据。");
  $("#frStart").disabled = on || !watchOn;
  $("#frStop").disabled = !on;
  $("#frText15").checked = !!st.text15;
  $("#frHourly").checked = !!st.hourly;
  $("#frFlowShot").checked = st.flow_shot !== false;
  $("#frLogin").textContent = st.feishu_ready ? "飞书重新登录" : "飞书扫码登录";

  const rows = st.rooms || [];
  // 5 秒自动刷新会把正在展开的下拉框重画掉，手选的时候先别动这张表
  const active = document.activeElement;
  if (!(active && active.classList && active.classList.contains("fr-bind"))) {
    $("#frRooms tbody").innerHTML = rows.length ? rows.map(r => `
      <tr>
        <td>${esc(r.name || r.key)}<br>
          <span class="fr-sub">工作表 ${esc(r.sheet_account || "—")}</span></td>
        <td>${renderFrBind(r)}</td>
      </tr>`).join("")
      : `<tr><td colspan="2">还没有可发的直播间</td></tr>`;
  }

  const log = $("#frLog");
  log.textContent = (st.logs || []).join("\n")
    || "还没有日志。先启动直播值守，再点「启动报表」。";
  log.scrollTop = log.scrollHeight;
}

/* 自动识别结果放上面，手动下拉只作覆盖；选一下立刻存。 */
function renderFrBind(r) {
  const d = r.decision || {};
  const reason = d.reason || "";
  let note;
  if (reason === "conflict") {
    note = `<span class="tag warn">群冲突</span>`
      + `<span class="fr-sub">${esc(d.detail || "")}</span>`;
  } else if (reason === "chat_missing" || reason === "error") {
    note = `<span class="tag warn">发不出</span>`
      + `<span class="fr-sub">${esc(d.detail || "")}</span>`;
  } else if (r.mapped && r.source === "manual") {
    note = `<span class="tag ok">手动：${esc(r.group)}</span>`;
  } else if (reason === "ambiguous" || reason === "none") {
    note = `<span class="tag warn">未识别到对应群</span>`
      + ((d.candidates || []).length
        ? `<span class="fr-sub">候选：${esc(d.candidates.join(" / "))}</span>` : "");
  } else if (r.mapped) {
    note = `<span class="tag ok">自动：${esc(r.group)}</span>`
      + (reason === "matched" && d.score
        ? `<span class="fr-sub">群名匹配 ${Number(d.score).toFixed(2)}</span>` : "");
  } else {
    note = `<span class="tag">待自动识别</span>`;
  }
  return `<div class="fr-bind-box">${note}${renderFrSelect(r)}</div>`;
}

function renderFrSelect(r) {
  const chats = state.frChats;
  if (!chats) return "";
  const stale = r.chat_id && !chats.some(c => c.chat_id === r.chat_id)
    ? `<option value="${esc(r.chat_id)}" selected>${esc(r.group || r.chat_id)}（已不在群里）</option>`
    : "";
  const opts = chats.map(c => `<option value="${esc(c.chat_id)}"${c.chat_id === r.chat_id ? " selected" : ""}>${esc(c.name || c.chat_id)}</option>`).join("");
  return `<select class="fr-bind" data-key="${esc(r.key)}">
      <option value=""${r.chat_id ? "" : " selected"}>自动识别（不手选）</option>${stale}${opts}</select>`;
}

async function loadFrChats(force = false) {
  if (state.frChats && !force) return state.frChats;
  const data = await api("/api/feishu-report/chats");
  state.frChats = data.chats || [];
  state.frChatsTried = true;
  return state.frChats;
}

async function refreshFeishuReport() {
  try {
    const st = await api("/api/feishu-report/status");
    renderFeishuReport(st);
    if (!state.frChats && !state.frChatsTried) {
      try {
        await loadFrChats();
        renderFeishuReport(st);
      } catch (e) {
        state.frChatsTried = true;   // 拉不到就退回文字，不每轮重试
      }
    }
  } catch (e) { /* 服务刚起时忽略 */ }
}

async function saveFeishuOptions() {
  try {
    const st = await api("/api/feishu-report/config", {
      method: "POST",
      body: JSON.stringify({
        text15: $("#frText15").checked,
        hourly: $("#frHourly").checked,
        flow_shot: $("#frFlowShot").checked,
      }),
    });
    renderFeishuReport(st);
    toast("播报开关已保存");
  } catch (e) { toast(e.message); }
}

function bindFeishuReport() {
  $("#frLogin").addEventListener("click", async () => {
    try {
      const { job } = await api("/api/feishu-report/login", {
        method: "POST", body: "{}",
      });
      const log = $("#frLog");
      log.textContent = "正在打开飞书扫码窗口…";
      await pollJob(job, log, $("#frTitle"));
      refreshFeishuReport();
      toast("飞书登录流程结束");
    } catch (e) { toast(e.message); }
  });
  $("#frTest").addEventListener("click", async () => {
    try {
      const { job } = await api("/api/feishu-report/test", {
        method: "POST", body: "{}",
      });
      const result = await pollJob(job, $("#frLog"), $("#frTitle"));
      if (result) toast(`测试消息已发：${(result.sent || []).join("、")}`);
      refreshFeishuReport();
    } catch (e) { toast(e.message); }
  });
  $("#frStart").addEventListener("click", async () => {
    try {
      const { job } = await api("/api/feishu-report/start", {
        method: "POST", body: "{}",
      });
      await pollJob(job, $("#frLog"), $("#frTitle"));
      refreshFeishuReport();
      toast("飞书报表已启动");
    } catch (e) { toast(e.message); }
  });
  $("#frStop").addEventListener("click", async () => {
    try {
      await api("/api/feishu-report/stop", { method: "POST", body: "{}" });
      toast("飞书报表已停止");
      refreshFeishuReport();
    } catch (e) { toast(e.message); }
  });
  $("#frText15").addEventListener("change", saveFeishuOptions);
  $("#frHourly").addEventListener("change", saveFeishuOptions);
  $("#frFlowShot").addEventListener("change", saveFeishuOptions);
  $("#frChatsRefresh").addEventListener("click", async () => {
    try {
      await loadFrChats(true);
      await refreshFeishuReport();
      toast("群列表已刷新");
    } catch (e) { toast(e.message); }
  });
  /* 新群绑定：选完立刻落盘，报表线程下一轮就会按新群发。 */
  $("#frRooms").addEventListener("change", async (ev) => {
    const sel = ev.target.closest("select.fr-bind");
    if (!sel) return;
    try {
      const st = await api("/api/feishu-report/bind", {
        method: "POST",
        body: JSON.stringify({ room: sel.dataset.key, chat_id: sel.value }),
      });
      renderFeishuReport(st);
      toast(sel.value ? "已手动指定，下一轮就发到这个群" : "已改回自动识别");
    } catch (e) {
      toast(e.message);
      refreshFeishuReport();
    }
  });
}

/* ---------------- 数据 ---------------- */
async function loadRecords() {
  // 不分账号：每个投放账户一个桶，数据页要把所有桶都列出来
  try {
    const data = await api("/api/records?limit=300");
    state.records = data.records || [];
    renderRecords(state.records);
  } catch (e) { toast(e.message); }
}

function renderRecords(records) {
  const keyword = $("#dataSearch").value.trim().toLowerCase();
  const rows = records.filter(r => !keyword ||
    JSON.stringify(r).toLowerCase().includes(keyword));
  $("#dataTable").querySelector("tbody").innerHTML = rows.map(r => `
    <tr>
      <td>${esc(r.collect_time || "")}</td>
      <td>${esc(r.account_name || "")}</td>
      <td>${esc(num2(r.cost))}</td>
      <td>${esc(num2(r.coupon))}</td>
      <td>${esc(num2(r.subsidy))}</td>
      <td>${esc(num2(r.pay_amount))}</td>
      <td>${esc(pct2(r.refund_rate))}</td>
      <td>${r.shot_url ? `<span class="link" onclick="openLightbox('${r.shot_url}')">看截图</span>` : "—"}</td>
    </tr>`).join("") || `<tr><td colspan="8" style="color:#77827a">还没有记录</td></tr>`;
}

function bindData() {
  $("#dataReload").addEventListener("click", loadRecords);
  $("#dataSearch").addEventListener("input", () => renderRecords(state.records || []));
  $("#dataCleanup").addEventListener("click", async () => {
    if (!confirm("只保留最近 3 天：更早的采集记录、Excel 行和截图都会删掉，删了找不回来。继续？")) return;
    try {
      const result = await api("/api/records/clear", {
        method: "POST", body: JSON.stringify({ days: 3 }),
      });
      toast(`已清除：记录 ${Math.max(0, result.db_rows)} 条、Excel ${Math.max(0, result.excel_rows)} 行、截图 ${result.screenshots} 张`);
      loadRecords();
      loadBootstrap();
    } catch (e) { toast(e.message); }
  });
}

/** 关掉本地服务（exe 没控制台窗口，退出程序走这里）。 */
async function shutdownApp() {
  if (!confirm("关掉本地服务后网页就打不开了，要用再双击一次程序。确定关闭？")) return;
  try { await api("/api/shutdown", { method: "POST", body: "{}" }); } catch (e) { /* 进程已经退了 */ }
  document.body.innerHTML =
    '<div style="min-height:100vh;display:flex;align-items:center;justify-content:center;' +
    'font:16px/1.8 system-ui,sans-serif;color:#3f4a43;background:#f6f2e9;text-align:center">' +
    '<div><b>服务已关闭</b><p>这个页面可以直接关掉，下次双击程序图标就行。</p></div></div>';
}

/* ---------------- 排班 ---------------- */
function bindTabs(rootId, onChange) {
  const root = $(rootId);
  $$(".tab", root).forEach(tab => {
    tab.addEventListener("click", () => {
      $$(".tab", root).forEach(t => t.classList.toggle("active", t === tab));
      const page = tab.closest(".page");
      $$(".tab-page", page).forEach(p =>
        p.classList.toggle("active", p.dataset.tab === tab.dataset.tab));
      if (onChange) onChange(tab.dataset.tab);
    });
  });
}

function fillFeishuLink() {
  if (!$("#schedSource").value) {
    $("#schedSource").value = (state.boot?.schedule_url || "").trim()
      || TODAY_SCHEDULE_URL;
  }
  if (!state.boot?.feishu_url) return;
  if (!$("#schedTemplate").value) $("#schedTemplate").value = state.boot.feishu_url;
  if (!$("#feishuUrl").value) $("#feishuUrl").value = state.boot.feishu_url;
}

/* ---------------- 表格高度：拖动底边把手 ---------------- */
function bindSheetResize(wrapSel, gripSel, key, min = 150) {
  const wrap = $(wrapSel);
  const grip = $(gripSel);
  if (!wrap || !grip) return;
  const saved = Number(localStorage.getItem(key) || 0);
  if (saved > 0) wrap.style.maxHeight = `${saved}px`;
  let startY = 0, startH = 0, dragging = false;
  const move = e => {
    if (!dragging) return;
    const max = Math.max(min, window.innerHeight - 150);
    const next = Math.min(max, Math.max(min, startH + (e.clientY - startY)));
    wrap.style.maxHeight = `${next}px`;
  };
  const stop = () => {
    if (!dragging) return;
    dragging = false;
    grip.classList.remove("dragging");
    localStorage.setItem(key, String(Math.round(wrap.getBoundingClientRect().height)));
  };
  grip.addEventListener("pointerdown", e => {
    dragging = true;
    startY = e.clientY;
    startH = wrap.getBoundingClientRect().height;
    grip.classList.add("dragging");
    try { grip.setPointerCapture(e.pointerId); } catch (_e) { /* 老浏览器 */ }
    e.preventDefault();
  });
  grip.addEventListener("pointermove", move);
  grip.addEventListener("pointerup", stop);
  grip.addEventListener("pointercancel", stop);
  grip.addEventListener("dblclick", () => {
    wrap.style.maxHeight = "";
    localStorage.removeItem(key);
  });
}

/* ---------------- 每日排班表（排班生成 / 今日表格共用一份，按日期分组展示） ---------------- */
const SCHED_COLS = [
  { key: "日期", ph: "9-6 / 2026-09-06" },
  { key: "直播间", ph: "直播A" },
  { key: "主播", ph: "闫熙桐" },
  { key: "开播时间", ph: "6:07" },
  { key: "时长小时", ph: "4.5" },
  { key: "目标gmv", ph: "25万" },
];

/** 排班展示：顶部切直播间，每个直播间只看当天（像共用飞书表一天一页）。 */
function schedDateNorm(text) {
  const s = String(text || "").trim();
  const p = n => String(Number(n)).padStart(2, "0");
  let m = s.match(/(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})/);
  if (m) return `${m[1]}-${p(m[2])}-${p(m[3])}`;
  m = s.match(/(\d{1,2})月(\d{1,2})日/);
  if (m) return `${new Date().getFullYear()}-${p(m[1])}-${p(m[2])}`;
  m = s.match(/^(\d{1,2})[-/.](\d{1,2})$/);
  if (m) return `${new Date().getFullYear()}-${p(m[1])}-${p(m[2])}`;
  return "";
}

function schedDateCN(ymd) {
  const m = String(ymd || "").match(/\d{4}-(\d{2})-(\d{2})/);
  return m ? `${Number(m[1])}月${Number(m[2])}日` : String(ymd || "");
}

function schedTimeMin(text) {
  const m = String(text || "").trim().match(/(\d{1,2})[:：点](\d{1,2})?/);
  if (!m) return null;
  const h = Number(m[1]), min = Number(m[2] || 0);
  if (h > 23 || min > 59) return null;
  return h * 60 + min;
}

/** 开播时间 + 时长小时 →「6:07-10:37」时段和小时数（跨天自动折回）。 */
function schedSpan(row) {
  const startMin = schedTimeMin(row["开播时间"]);
  const hours = Number(String(row["时长小时"] || "").replace(/[^\d.]/g, "")) || 0;
  const fmt = m => `${Math.floor((m % 1440) / 60)}:${String(m % 60).padStart(2, "0")}`;
  const endMin = startMin != null ? startMin + Math.round(hours * 60) : null;
  return {
    span: startMin != null && endMin != null ? `${fmt(startMin)}-${fmt(endMin)}` : "—",
    hours: hours ? String(hours) : "",
    startMin: startMin == null ? -1 : startMin,
  };
}

const SCHED_VIEW = { room: "" };

function schedToday() {
  const now = new Date();
  const p = n => String(n).padStart(2, "0");
  return `${now.getFullYear()}-${p(now.getMonth() + 1)}-${p(now.getDate())}`;
}

function schedRoomList() {
  return [...new Set(state.schedRows
    .map(r => String(r["直播间"] || "").trim()).filter(Boolean))];
}

function schedTodayRows() {
  const day = schedToday();
  return state.schedRows.filter(r =>
    schedDateNorm(r["日期"]) === day
    && (!SCHED_VIEW.room || String(r["直播间"] || "").trim() === SCHED_VIEW.room));
}

function renderSchedRoomSwitch() {
  const rooms = schedRoomList();
  const chips = rooms.map(r =>
    `<button class="room-chip ${r === SCHED_VIEW.room ? "on" : ""}" data-room="${esc(r)}">${esc(r)}</button>`
  ).join("") + `<button class="room-chip all ${SCHED_VIEW.room ? "" : "on"}" data-room="">全部</button>`;
  ["#schedRoomSwitch", "#todayRoomSwitch"].forEach(sel => {
    const host = $(sel);
    if (host) host.innerHTML = chips;
  });
  $$(".room-chip").forEach(btn => btn.addEventListener("click", () => {
    SCHED_VIEW.room = btn.dataset.room;
    renderSchedGrids();
  }));
}

function schedCells(r, span) {
  return [
    `<td class="mono">${esc(schedDateCN(schedDateNorm(r["日期"])) || r["日期"] || "—")}</td>`,
    `<td class="mono">${esc(span.span)}</td>`,
    `<td>${span.hours ? `${esc(span.hours)}h` : "—"}</td>`,
    `<td>${esc(r["主播"] || "—")}</td>`,
    `<td class="num">${esc(r["目标gmv"] || "—")}</td>`,
  ].join("");
}

function renderSchedGroupBody(sel, rows, emptyHint) {
  const host = $(sel);
  if (!host) return;
  if (!rows.length) {
    host.innerHTML = `<tr><td colspan="5" class="entry-empty">${esc(emptyHint)}</td></tr>`;
    return;
  }
  host.innerHTML = rows
    .map(r => ({ r, span: schedSpan(r) }))
    .sort((a, b) => a.span.startMin - b.span.startMin)
    .map(({ r, span }) => `<tr>${schedCells(r, span)}</tr>`)
    .join("");
}

function renderSchedGrids() {
  saveSchedRows();
  renderSchedRoomSwitch();
  const day = schedToday();
  const rows = schedTodayRows();
  const n = state.schedRows.length;
  const hint = n
    ? `${schedDateCN(day)} 还没有排班（导入的 ${n} 行里没有今天的）`
    : "还没有排班：点右上角「导入排班」选 Excel，或从飞书表复制后粘贴";
  renderSchedGroupBody("#schedGroupRows", rows, hint);
  renderSchedGroupBody("#todayGroupRows", rows,
    n ? hint : "还没有排班：去「排班生成」导入 Excel，或点「粘贴导入」");
  const total = `${n ? `共 ${n} 行排班 · ` : ""}${schedDateCN(day)} ${rows.length} 场`;
  const c1 = $("#schedGridCount");
  if (c1) c1.textContent = n ? total : "还没有导入排班";
  const c2 = $("#todayGridCount");
  if (c2) c2.textContent = n ? total : "还没有导入排班";
}

function schedRowsFilled() {
  return state.schedRows.filter(row =>
    SCHED_COLS.some(c => String(row[c.key] ?? "").trim()));
}

/** 粘贴的 TSV（飞书/Excel 复制出来就是制表符分隔）→ 排班行。 */
function parseSchedText(text) {
  const norm = s => String(s ?? "").replace(/\s|　/g, "");
  const lines = String(text || "").replace(/\r/g, "").split("\n")
    .filter(line => line.trim());
  if (!lines.length) return [];
  const grid = lines.map(line => line.split("\t").map(c => c.trim()));
  const head = grid[0].map(norm);
  const findCol = key => {
    const nk = norm(key);
    let pos = head.indexOf(nk);
    if (pos < 0) pos = head.findIndex(h => h && (h.includes(nk) || nk.includes(h)));
    return pos;
  };
  const order = SCHED_COLS.map(c => findCol(c.key));
  const hasHeader = order.some(i => i >= 0);
  return (hasHeader ? grid.slice(1) : grid).map(cells => {
    const row = {};
    SCHED_COLS.forEach((c, ci) => {
      const pos = hasHeader ? order[ci] : ci;
      row[c.key] = pos >= 0 ? (cells[pos] ?? "") : "";
    });
    return row;
  }).filter(row => SCHED_COLS.some(c => String(row[c.key] ?? "").trim()));
}

function importSchedText(text) {
  const rows = parseSchedText(text);
  if (!rows.length) return toast("没认出排班，确认表头有：日期、直播间、主播、开播时间、时长小时");
  state.schedRows = rows;
  renderSchedGrids();
  toast(`已导入 ${rows.length} 行排班`);
}/** 文件 → base64（Excel/CSV 上传给后端解析）。 */
function bytesToB64(buf) {
  const bytes = new Uint8Array(buf);
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000)
    bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}

/** 导入每日排班表 Excel/CSV：后端认表头，返回排班行覆盖当前在线排班。 */
async function importSchedFile(file) {
  try {
    const data = bytesToB64(await file.arrayBuffer());
    const res = await api("/api/schedule/upload", {
      method: "POST",
      body: JSON.stringify({ name: file.name, data }),
    });
    state.schedRows = res.rows || [];
    renderSchedGrids();
    toast(`已导入 ${res.count} 行排班（${file.name}）`);
  } catch (e) { toast(e.message, 4800); }
}

function pasteSchedFromClipboard() {
  navigator.clipboard.readText().then(text => {
    if (!text.trim()) return toast("剪贴板里没有表格内容");
    importSchedText(text);
  }).catch(() => toast("读不到剪贴板，先在页面里点一下再试", 3600));
}

/** 导入排班菜单 + 筛选栏 + 清空（排班生成 / 今日表格两处）。 */
function bindSchedImport() {
  const menu = $("#schedImportMenu");
  const drop = menu?.querySelector(".import-drop");
  if (menu && drop) {
    $("#schedImportBtn").addEventListener("click", e => {
      e.stopPropagation();
      drop.hidden = !drop.hidden;
    });
    document.addEventListener("click", e => {
      if (!menu.contains(e.target)) drop.hidden = true;
    });
    drop.addEventListener("click", e => {
      const item = e.target.closest(".drop-item");
      if (!item) return;
      drop.hidden = true;
      if (item.dataset.import === "file") $("#schedFile").click();
      if (item.dataset.import === "paste") pasteSchedFromClipboard();
    });
  }
  $("#schedFile").addEventListener("change", e => {
    const file = e.target.files && e.target.files[0];
    e.target.value = "";
    if (file) importSchedFile(file);
  });
  $("#schedClearRows").addEventListener("click", () => {
    if (!state.schedRows.length) return;
    state.schedRows = [];
    renderSchedGrids();
    toast("已清空排班");
  });
  $("#todayPasteBtn").addEventListener("click", pasteSchedFromClipboard);
  $("#todayClearRows").addEventListener("click", () => {
    if (!state.schedRows.length) return;
    state.schedRows = [];
    renderSchedGrids();
    toast("已清空排班");
  });
}

/** 表头那一行 → 列名数组（飞书是制表符，手打可能是逗号/多空格）。 */
function parseHeaderLine(text) {
  const line = String(text || "").replace(/\r/g, "").split("\n")
    .find(l => l.trim()) || "";
  const cells = line.includes("\t")
    ? line.split("\t")
    : line.split(/[,，]|\s{2,}/);
  return cells.map(c => c.trim()).filter(Boolean);
}

function bindHeaderInput(inputSel, noteSel, storeKey, emptyNote) {
  const input = $(inputSel);
  if (!input) return;
  const cacheKey = `liveboard.${storeKey}Text`;
  const saved = localStorage.getItem(cacheKey);
  if (saved) input.value = saved;
  const sync = () => {
    const heads = parseHeaderLine(input.value);
    state[storeKey] = heads;
    const note = $(noteSel);
    if (note) {
      note.textContent = heads.length
        ? `已识别 ${heads.length} 列：${heads.slice(0, 6).join(" / ")}${heads.length > 6 ? " …" : ""}`
        : emptyNote;
    }
  };
  input.addEventListener("input", () => {
    try { localStorage.setItem(cacheKey, input.value); } catch (e) { /* 存不下就算了 */ }
    sync();
  });
  sync();
}

function setSeg(segSel, mode) {
  $$(`${segSel} .seg-btn`).forEach(btn =>
    btn.classList.toggle("active", btn.dataset.mode === mode));
}

function bindSeg(segSel, onChange) {
  const seg = $(segSel);
  if (!seg) return;
  seg.addEventListener("click", e => {
    const btn = e.target.closest(".seg-btn");
    if (!btn) return;
    setSeg(segSel, btn.dataset.mode);
    onChange(btn.dataset.mode);
  });
}

function setSchedMode(mode) {
  state.schedMode = mode;
  setSeg("#schedMode", mode);
  $$("[data-mode-panel]").forEach(panel => {
    panel.hidden = panel.dataset.modePanel !== mode;
  });
}

function setSchedTemplateMode(mode) {
  state.schedTemplateMode = mode;
  setSeg("#schedTemplateMode", mode);
  $$("[data-tpl-panel]").forEach(panel => {
    panel.hidden = panel.dataset.tplPanel !== mode;
  });
}

function setTodayMode(kind, mode) {
  state[kind === "source" ? "todaySourceMode" : "todayTemplateMode"] = mode;
  const segId = kind === "source" ? "#todaySourceMode" : "#todayTemplateMode";
  setSeg(segId, mode);
  $$(`[data-today-panel^="${kind}-"]`).forEach(panel => {
    panel.hidden = panel.dataset.todayPanel !== `${kind}-${mode}`;
  });
}

function bindSchedGrid() {
  bindSeg("#schedMode", setSchedMode);
  bindSeg("#schedTemplateMode", setSchedTemplateMode);
  bindSeg("#todaySourceMode", mode => setTodayMode("source", mode));
  bindSeg("#todayTemplateMode", mode => setTodayMode("template", mode));
  bindHeaderInput("#schedTemplateHead", "#schedHeadNote", "schedHeaders",
    "从飞书/Excel 复制表头行贴进来，不用配飞书链接");
  bindHeaderInput("#todayTemplateHead", "#todayHeadNote", "todayHeaders",
    "只导出本地 CSV、不动飞书表；按列名对应填数");
  bindSchedImport();
  setSchedMode(state.schedMode || "grid");
  setSchedTemplateMode(state.schedTemplateMode || "link");
  setTodayMode("source", state.todaySourceMode || "grid");
  setTodayMode("template", state.todayTemplateMode || "link");
  renderSchedGrids();
}

function sharedOnlineSheet() {
  const rows = schedRowsFilled();
  if (!rows.length) return null;
  return {
    title: "今日在线排班（未配飞书）",
    headers: SCHED_COLS.map(c => c.key),
    count: rows.length,
    rows,
  };
}

function bindSchedule() {
  $("#fillFeishu").addEventListener("click", () => {
    if (!state.boot?.feishu_url) return toast("还没有配共用飞书链接");
    setSchedTemplateMode("link");
    $("#schedTemplate").value = state.boot.feishu_url;
    toast("已把共用链接填成分时数据表");
  });
  bindSchedGrid();
  $("#schedRun").addEventListener("click", async () => {
    const template = state.schedTemplateMode === "grid"
      ? "" : $("#schedTemplate").value.trim();
    const date = $("#schedDate").value;
    const payload = { template, date };
    if (state.schedTemplateMode === "grid") {
      const headers = state.schedHeaders || [];
      if (!headers.length) return toast("先把模板表头粘进来");
      payload.headers = headers;
    }
    if (state.schedMode === "grid") {
      const rows = schedRowsFilled();
      if (!rows.length) return toast("先导入排班（Excel 或粘贴）");
      payload.rows = rows;
    } else {
      const source = $("#schedSource").value.trim();
      if (!source) return toast("先填每日排班表链接");
      payload.source = source;
    }
    try {
      const { job } = await api("/api/schedule/import", {
        method: "POST", body: JSON.stringify(payload),
      });
      $("#scheduleJob").hidden = false;
      const result = await pollJob(job, $("#schedLog"), $("#schedState"));
      if (result) {
        state.scheduleResult = result;
        renderSchedule(result);
        $("#schedDownload").hidden = false;
        $("#schedDownload").href = result.file_url;
        $("#schedDownload").setAttribute("download", result.file_name || "排班明细.csv");
        $("#schedResultNote").textContent =
          `${result.total} 行 · ${result.headers.length} 列 · ${result.file_name}`;
        $('#scheduleTabs .tab[data-tab="result"]').click();
        toast("排班已生成");
      }
    } catch (e) { toast(e.message, 4200); }
  });
}

/* ---------------- 今日表格 ---------------- */
const TODAY_SCHEDULE_URL =
  "https://example.feishu.cn/wiki/REPLACE_WITH_YOUR_SCHEDULE_SHEET?sheet=REPLACE_SHEET_ID";
const TODAY_TEMPLATE_URL =
  "https://example.feishu.cn/wiki/REPLACE_WITH_YOUR_TEMPLATE_SHEET?sheet=REPLACE_SHEET_ID";

function todayISO() {
  const d = new Date();
  const p = n => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

let _todayDateDone = false;

function renderTodayRooms() {
  const sel = $("#todayRoom");
  if (!sel) return;
  const rooms = (state.boot?.rooms || []).filter(r => r.sheet_account || r.name);
  sel.innerHTML = rooms.map(r =>
    `<option value="${r.key}">${esc(r.name)}${r.sheet_account
      ? " · " + esc(r.sheet_account) : ""}</option>`).join("");
  const target = rooms.find(r => (r.sheet_account || "").includes("产品A"))
    || rooms[0];
  if (target) sel.value = target.key;
  // 排班链接：优先用服务端记住的（导入/生成今日表时写下的那张）
  if (!$("#todaySource").value) {
    $("#todaySource").value = (state.boot?.schedule_url || "").trim()
      || TODAY_SCHEDULE_URL;
  }
  if (!$("#todayTemplate").value) $("#todayTemplate").value = TODAY_TEMPLATE_URL;
  // 日期每次打开页面都重置成今天，避免浏览器恢复上次填的旧日期
  if (!_todayDateDone) {
    $("#todayDate").value = todayISO();
    _todayDateDone = true;
  }
}

function bindTodayTable() {
  const btn = $("#todayRun");
  if (!btn) return;
  btn.addEventListener("click", async () => {
    const room = $("#todayRoom").value;
    const day = $("#todayDate").value;
    if (!room) return toast("先选直播间");
    const payload = { room, date: day };
    if (state.todaySourceMode === "grid") {
      const rows = schedRowsFilled();
      if (!rows.length) return toast("先导入排班，或切到「飞书链接」");
      payload.rows = rows;
    } else {
      const source = $("#todaySource").value.trim();
      if (!source) return toast("先填排班链接");
      payload.source = source;
    }
    if (state.todayTemplateMode === "grid") {
      const headers = state.todayHeaders || [];
      if (!headers.length) return toast("先把模板表头粘进来");
      payload.headers = headers;
    } else {
      payload.template = $("#todayTemplate").value.trim();
    }
    $("#todayJob").hidden = false;
    $("#todayResult").hidden = true;
    try {
      const { job } = await api("/api/schedule/today", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      const result = await pollJob(job, $("#todayLog"), $("#todayState"));
      if (!result) return;
      $("#todayResult").hidden = false;
      $("#todayDone").textContent =
        `已生成「${result.sheet_title}」 · ${result.rows} 行 · ${result.date}`;
      const link = $("#todayLink");
      link.href = result.sheet_url;
      link.textContent = result.local ? `下载 ${result.file_name}` : result.sheet_url;
      if (result.local) link.setAttribute("download", result.file_name || "");
      else link.removeAttribute("download");
      toast(result.local ? "已导出本地 CSV" : "今日表格已生成");
    } catch (e) { toast(e.message, 4200); }
  });
}

function renderSchedule(result) {
  const table = $("#schedTable");
  const headers = result.headers || [];
  table.querySelector("thead").innerHTML =
    `<tr>${headers.map(h => `<th>${esc(h)}</th>`).join("")}</tr>`;
  table.querySelector("tbody").innerHTML = (result.rows || []).map(row =>
    `<tr>${headers.map(h => `<td>${esc(cell2(row[h]))}</td>`).join("")}</tr>`
  ).join("") || `<tr><td colspan="${headers.length}" style="color:#77827a">没有生成明细</td></tr>`;
  const count = $("#schedResultCount");
  if (count) {
    const shown = (result.rows || []).length;
    count.textContent = `预览 ${shown} 行 · 共 ${result.total ?? shown} 行`;
  }
}

/* ---------------- 达人数据 ---------------- */
function renderTalentAccounts() {
  const host = $("#talentAccounts");
  const list = state.boot?.talent_accounts || state.talentAccounts || [];
  host.innerHTML = list.map(a => `
    <label class="account-check ${state.talentSelected.has(a.id) ? "on" : ""}" data-id="${esc(a.id)}">
      <input type="checkbox" ${state.talentSelected.has(a.id) ? "checked" : ""}>
      <i>✓</i><b>${esc(a.name || a.id)}</b><span>${esc(a.id)}</span>
    </label>`).join("") || `<div class="empty"><span>还没有投放账户</span><p>在设置里录直播间账户，或配置 manual-accounts.json。</p></div>`;
  $$(".account-check", host).forEach(el => {
    el.addEventListener("click", e => {
      e.preventDefault();
      const id = el.dataset.id;
      if (state.talentSelected.has(id)) state.talentSelected.delete(id);
      else state.talentSelected.add(id);
      el.classList.toggle("on");
    });
  });
}

function bindTalent() {
  $("#talentAll").addEventListener("click", () => {
    (state.boot?.talent_accounts || []).forEach(a => state.talentSelected.add(a.id));
    renderTalentAccounts();
  });
  $("#talentNone").addEventListener("click", () => {
    state.talentSelected.clear();
    renderTalentAccounts();
  });
  const today = new Date();
  const before = new Date(today.getTime() - 7 * 86400000);
  $("#talentEnd").value = today.toISOString().slice(0, 10);
  $("#talentStart").value = before.toISOString().slice(0, 10);
  $("#talentRun").addEventListener("click", async () => {
    const creators = $("#talentNames").value.split(/[\n,，、]/)
      .map(s => s.trim()).filter(Boolean);
    if (!creators.length) return toast("先填达人名字");
    if (!state.talentSelected.size) return toast("先勾投放账户");
    try {
      const { job } = await api("/api/talent/collect", {
        method: "POST",
        body: JSON.stringify({
          accounts: Array.from(state.talentSelected),
          creators,
          start: $("#talentStart").value,
          end: $("#talentEnd").value,
        }),
      });
      $("#talentJob").hidden = false;
      const result = await pollJob(job, $("#talentLog"), $("#talentState"));
      if (result) renderTalent(result);
    } catch (e) { toast(e.message, 4200); }
  });
}

function renderTalent(result) {
  $("#talentResult").hidden = false;
  $("#talentNote").textContent =
    `${result.start_day || ""} ~ ${result.end_day || ""} · ${result.count || 0} 条素材`;
  const groups = result.groups || [];
  $("#talentGrid").innerHTML = groups.map(g => {
    const s = g.summary || {};
    return `<article class="result-card">
      <div class="result-top"><strong>${esc(g.creator)}</strong><i>${g.count || 0} 条</i></div>
      <div class="metrics">
        ${metric("消耗", s.cost)}
        ${metric("GMV", s.gmv)}
        ${metric("ROI", s.roi, "plain")}
        ${metric("成交单量", s.orders, "plain")}
      </div>
      ${(g.rows || []).slice(0, 3).map(row => `
        <div style="font-size:11px;color:#77827a;margin-top:8px;border-top:1px dashed #e3ddd1;padding-top:6px">
          ${esc(row.name || "素材")} · 消耗 ${esc(num2(row.cost))} · GMV ${esc(num2(row.gmv))}
        </div>`).join("")}
    </article>`;
  }).join("") || `<div class="empty"><span>没有命中素材</span><p>${esc((result.errors || []).join("；"))}</p></div>`;
}

/* ---------------- 设置 ---------------- */
function renderSettingsRooms() {
  const rooms = state.boot?.rooms || [];
  $("#settingsRooms").innerHTML = rooms.map(r => `
    <div class="room-row">
      <div><strong>${esc(r.name)}</strong><span>${esc(r.store_name)}${r.compass_room_name ? " · " + esc(r.compass_room_name) : ""}</span></div>
      <div><span>${esc(r.account_name || "未录")}</span><span class="mono">${esc(r.aavid || "—")}</span></div>
      <div><span>${esc(r.sheet_account || "按名称匹配")}</span><span>飞书工作表</span></div>
      <div style="display:flex;gap:6px;align-items:center">
        ${r.has_aavid ? `<span class="tag ok">可采</span>` : `<span class="tag warn">缺账户</span>`}
        <button class="btn ghost small" onclick="openRoomModalByKey('${esc(r.key)}')">编辑</button>
      </div>
    </div>`).join("") || `<div class="empty"><span>还没有直播间</span><p>点右上角录入一间。</p></div>`;
}

function renderSettingsGroups() {
  const groups = state.boot?.groups || [];
  $("#settingsGroups").innerHTML = groups.map(g => `
    <div class="room-row">
      <div><strong>${esc(g.name || g.key)}</strong><span>${(g.rooms || []).length} 间</span></div>
      <div style="grid-column: span 2">
        <span>${esc((g.rooms || []).map(roomLabel).join("、") || "还没勾直播间")}</span>
        <span>组内直播间</span>
      </div>
      <div style="display:flex;gap:6px;align-items:center">
        <button class="btn ghost small" onclick="openGroupModalByKey('${esc(g.key)}')">编辑</button>
      </div>
    </div>`).join("") || `<div class="empty"><span>还没有采集组</span><p>点右上角「新建采集组」，勾几间直播间。</p></div>`;
}

function loadSettings() {
  const boot = state.boot || {};
  $("#feishuUrl").value = boot.feishu_url || "";
  $("#feishuAppId").placeholder = boot.feishu_ready ? "已配置，留空不改" : "cli_xxxxxxxx";
  $("#feishuSecret").placeholder = boot.feishu_ready ? "已配置，留空不改" : "App Secret";
  $("#qcToken").placeholder = boot.qc_token_ready ? "已配置，留空不改" : "粘贴 Access-Token";
  renderSettingsRooms();
  renderSettingsGroups();
}

function openGroupModalByKey(key) {
  const group = (state.boot?.groups || []).find(g => g.key === key) || null;
  openGroupModal(group);
}

function openGroupModal(group = null) {
  state.editingGroup = group ? { ...group, rooms: [...(group.rooms || [])] } : null;
  state.groupSelected = new Set(group?.rooms || []);
  $("#groupModalTitle").textContent = group ? "编辑采集组" : "新建采集组";
  $("#groupName").value = group?.name || "";
  $("#groupDelete").hidden = !group;
  renderGroupRooms();
  $("#groupModal").hidden = false;
}

function closeGroupModal() { $("#groupModal").hidden = true; }

function renderGroupRooms() {
  const rooms = state.boot?.rooms || [];
  $("#groupRooms").innerHTML = rooms.map(r => `
    <label class="account-check ${state.groupSelected.has(r.key) ? "on" : ""}" data-key="${esc(r.key)}">
      <input type="checkbox">
      <i>✓</i><b>${esc(r.name)}</b><span>${esc(r.store_name)}</span>
    </label>`).join("") || `<div class="empty"><span>还没有直播间</span><p>先自动同步或录入。</p></div>`;
  $$(".account-check", $("#groupRooms")).forEach(el => {
    el.addEventListener("click", event => {
      event.preventDefault();
      const key = el.dataset.key;
      if (state.groupSelected.has(key)) state.groupSelected.delete(key);
      else state.groupSelected.add(key);
      el.classList.toggle("on");
      $("#groupCount").textContent = `已选 ${state.groupSelected.size} 间`;
    });
  });
  $("#groupCount").textContent = `已选 ${state.groupSelected.size} 间`;
}

function bindSettings() {
  bindTabs("#settingTabs");
  $("#loginClear").addEventListener("click", async () => {
    if (!confirm("打包发给别人之前用：会删掉方舟/罗盘的浏览器登录态、账号缓存、" +
                 "直播间配置，以及千川 Token、飞书密钥。删完都得重新登录/配置，" +
                 "值守会先停掉。继续？")) return;
    try {
      const { job } = await api("/api/login-data/clear",
        { method: "POST", body: "{}" });
      const result = await pollJob(job, null, null);
      if (!result) { toast("清除失败，看运行日志", 5000); return; }
      if (result.ok) {
        toast(`已清除登录数据：${result.removed} 项 / ${result.mb} MB，配置已恢复默认`);
      } else {
        toast(`还有 ${(result.errors || []).length} 项没删掉：${(result.errors || []).join("；")}`, 8000);
      }
      loadBootstrap();
      loadRecords();
    } catch (e) { toast(e.message); }
  });
  $("#syncRooms").addEventListener("click", async () => {
    if (!confirm("会打开罗盘和方舟，把正在直播的场次、店铺、投放账户自动写进直播间配置。继续？")) {
      return;
    }
    $("#syncJob").hidden = false;
    try {
      const { job } = await api("/api/rooms/sync", {
        method: "POST", body: JSON.stringify({ write: true }),
      });
      const result = await pollJob(job, $("#syncLog"), $("#syncState"));
      if (result) {
        toast(`同步完成：${(result.rooms || []).length} 间直播间`);
        await loadBootstrap();
      }
    } catch (e) { toast(e.message, 4200); }
  });
  $("#newGroup").addEventListener("click", () => openGroupModal());
  $("#groupSave").addEventListener("click", async () => {
    const name = $("#groupName").value.trim();
    if (!name) return toast("先填采集组名称");
    if (!state.groupSelected.size) return toast("至少勾一间直播间");
    const group = {
      ...(state.editingGroup || {}),
      name,
      rooms: Array.from(state.groupSelected),
    };
    try {
      await api("/api/groups/save", {
        method: "POST", body: JSON.stringify({ group }),
      });
      closeGroupModal();
      toast("采集组已保存");
      await loadBootstrap();
    } catch (e) { toast(e.message); }
  });
  $("#groupDelete").addEventListener("click", async () => {
    if (!state.editingGroup?.key) return;
    if (!confirm(`删除采集组「${state.editingGroup.name}」？`)) return;
    try {
      await api("/api/groups/delete", {
        method: "POST", body: JSON.stringify({ key: state.editingGroup.key }),
      });
      closeGroupModal();
      toast("采集组已删除");
      await loadBootstrap();
    } catch (e) { toast(e.message); }
  });
  $("#saveSettings").addEventListener("click", async () => {
    const body = { feishu_url: $("#feishuUrl").value.trim() };
    if ($("#feishuAppId").value.trim()) body.feishu_app_id = $("#feishuAppId").value.trim();
    if ($("#feishuSecret").value.trim()) body.feishu_app_secret = $("#feishuSecret").value.trim();
    if ($("#qcToken").value.trim()) body.qianchuan_token = $("#qcToken").value.trim();
    try {
      await api("/api/settings", { method: "POST", body: JSON.stringify(body) });
      toast("设置已保存");
      $("#feishuAppId").value = "";
      $("#feishuSecret").value = "";
      $("#qcToken").value = "";
      loadBootstrap();
    } catch (e) { toast(e.message); }
  });
}

/* ---------------- 直播间弹窗 ---------------- */
function openRoomModalByKey(key) {
  const room = (state.boot?.rooms || []).find(r => r.key === key) || null;
  openRoomModal(room);
}

function openRoomModal(room = null) {
  state.editingRoom = room ? { ...room } : null;
  $("#roomModalTitle").textContent = room ? "编辑直播间" : "录入直播间";
  $("#roomName").value = room?.name || "";
  $("#roomAavid").value = room?.aavid || "";
  $("#roomKeyword").value = room?.name || "";
  $("#roomQcUrl").value = room?.qianchuan_url || "";
  $("#roomCompassUrl").value = room?.compass_url || "";
  $("#roomCompassName").value = room?.compass_room_name || "";
  $("#roomSheetAccount").value = room?.sheet_account || "";
  const select = $("#roomStore");
  select.innerHTML = (state.boot?.stores || []).map(s =>
    `<option value="${esc(s.key)}" ${room?.store === s.key ? "selected" : ""}>${esc(s.name)}</option>`
  ).join("");
  // 方舟拉到的全部账户直接列出来：不用再一个个关键字搜（搜一次十几秒）
  const accounts = state.boot?.accounts || [];
  const pick = $("#roomAccountPick");
  pick.innerHTML = `<option value="">— 不选，手填下面的 ID —</option>`
    + accounts.map(a => `<option value="${esc(a.id || "")}" data-name="${esc(a.name || "")}">${esc(a.name || "未命名")} · ${esc(a.id || "")}</option>`).join("");
  pick.value = room?.aavid || "";
  if (pick.value !== (room?.aavid || "")) pick.value = "";
  $("#roomDelete").hidden = !room;
  $("#roomModalLog").textContent = accounts.length
    ? `方舟共 ${accounts.length} 个账户，挑一个即可`
    : "还没同步过方舟账户：先去「自动同步」，或者用关键字搜";
  $("#roomModal").hidden = false;
}

function closeRoomModal() { $("#roomModal").hidden = true; }

function bindRoomModal() {
  $("#roomAccountPick").addEventListener("change", () => {
    const opt = $("#roomAccountPick").selectedOptions[0];
    if (!opt || !opt.value) return;
    $("#roomAavid").value = opt.value;
    if (!$("#roomName").value.trim()) $("#roomName").value = opt.dataset.name || "";
  });
  $("#roomSearch").addEventListener("click", async () => {
    const kw = $("#roomKeyword").value.trim() || $("#roomName").value.trim();
    if (!kw) return toast("先填名称或关键字");
    const log = $("#roomModalLog");
    log.textContent = "正在打开方舟搜账户…（约 10~20 秒）";
    try {
      const { job } = await api("/api/accounts/search", {
        method: "POST", body: JSON.stringify({ keyword: kw }),
      });
      const result = await pollJob(job, log, null);
      if (!result) return;
      const matches = result.matches || [];
      log.textContent = matches.length ? `找到 ${matches.length} 个候选，点一个填入：` : "没搜到，手填账户 ID";
      matches.forEach(m => {
        const btn = document.createElement("button");
        btn.className = "btn ghost small";
        btn.style.margin = "6px 6px 0 0";
        btn.textContent = `${m.name || "未命名"} · ${m.id}`;
        btn.onclick = () => {
          $("#roomAavid").value = m.id;
          if (!$("#roomName").value.trim()) $("#roomName").value = m.name || "";
          log.textContent = `已选 ${m.name || ""} ${m.id}`;
        };
        log.appendChild(btn);
      });
    } catch (e) { log.textContent = e.message; }
  });
  $("#roomProbe").addEventListener("click", async () => {
    const aavid = $("#roomAavid").value.trim();
    if (!/^\d+$/.test(aavid)) return toast("账户 ID 必须是纯数字");
    const log = $("#roomModalLog");
    log.textContent = "正在点开这一行的千川大屏…（约 10~20 秒）";
    try {
      const { job } = await api("/api/accounts/probe", {
        method: "POST", body: JSON.stringify({ aavid }),
      });
      const result = await pollJob(job, log, null);
      if (result?.info?.url) $("#roomQcUrl").value = result.info.url;
      log.textContent = result ? "链接已带回，点保存即可" : "没拿到链接，可留空自动拼";
    } catch (e) { log.textContent = e.message; }
  });
  $("#roomSave").addEventListener("click", async () => {
    const name = $("#roomName").value.trim();
    if (!name) return toast("直播间名称不能为空");
    const aavid = $("#roomAavid").value.trim();
    if (aavid && !/^\d+$/.test(aavid)) return toast("账户 ID 必须是纯数字");
    const room = {
      ...(state.editingRoom || {}),
      name,
      store: $("#roomStore").value,
      aavid,
      qianchuan_url: $("#roomQcUrl").value.trim(),
      compass_url: $("#roomCompassUrl").value.trim(),
      compass_room_name: $("#roomCompassName").value.trim(),
      sheet_account: $("#roomSheetAccount").value.trim(),
      confirmed: !!aavid,
    };
    try {
      await api("/api/rooms/save", { method: "POST", body: JSON.stringify({ room }) });
      closeRoomModal();
      toast("直播间已保存");
      await loadBootstrap();
    } catch (e) { toast(e.message); }
  });
  $("#roomDelete").addEventListener("click", async () => {
    if (!state.editingRoom?.key) return;
    if (!confirm(`删除「${state.editingRoom.name}」？`)) return;
    try {
      await api("/api/rooms/delete", {
        method: "POST", body: JSON.stringify({ key: state.editingRoom.key }),
      });
      closeRoomModal();
      toast("已删除");
      await loadBootstrap();
    } catch (e) { toast(e.message); }
  });
}

/* ---------------- 其它绑定 ---------------- */
function bindTopbar() {
  $("#refreshBtn").addEventListener("click", async () => {
    await loadBootstrap();
    if (state.activePage === "data") loadRecords();
    toast("已刷新");
  });
}

/* ---------------- 页面心跳：关网页 → 值守自动结束 ---------------- */
// 页面开着每 15 秒 ping 一次；关页面/刷新前发 bye。服务端没人 20 秒
// 之后就停值守（程序和小窗还在托盘里，不会退出）。
const PAGE_CLIENT = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;

function pagePing() {
  api("/api/page/ping", {
    method: "POST",
    body: JSON.stringify({ client: PAGE_CLIENT }),
  }).catch(() => {});
}

function pageBye() {
  try {
    navigator.sendBeacon("/api/page/bye",
      new Blob([JSON.stringify({ client: PAGE_CLIENT })],
        { type: "application/json" }));
  } catch (e) { /* 页面正在卸载，发不出去就算了 */ }
}

setInterval(pagePing, 15000);
window.addEventListener("load", pagePing);
window.addEventListener("pageshow", pagePing);
window.addEventListener("pagehide", pageBye);
window.addEventListener("beforeunload", pageBye);

async function main() {
  bindNav();
  bindTopbar();
  bindWatch();
  bindFeishuReport();
  bindData();
  bindSchedule();
  bindTodayTable();
  bindTalent();
  bindSettings();
  bindRoomModal();
  bindTabs("#scheduleTabs");
  bindSheetResize("#schedGridWrap", "#schedGridGrip", "schedGridHeight", 120);
  bindSheetResize("#todayGridWrap", "#todayGridGrip", "todayGridHeight", 120);
  bindSheetResize("#schedResultWrap", "#schedResultGrip", "schedResultHeight");
  try {
    await loadBootstrap();
    showPage(state.activePage);
    refreshDashboard();
  } catch (e) {
    toast("加载失败：" + e.message, 5000);
  }
}

main();
