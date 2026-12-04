async function jpost(url, body) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({ ok: false, error: "响应无法解析" }));
  return { status: res.status, data };
}

function setResult(el, text, kind) {
  el.textContent = text || "";
  el.className = "result" + (kind ? " " + kind : "");
}

function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function renderStats(stats) {
  const box = document.getElementById("stats");
  const items = [
    ["逻辑页总数", stats.logical_count],
    ["其中冷数据", stats.cold_count],
    ["冷数据池空闲页", stats.cold_free],
    ["各块擦除次数合计", stats.total_erase],
    ["本次搬页数", stats.last_moved ?? "—"],
    ["累计搬页数", stats.total_moved],
    ["物理写入累计", stats.physical_writes],
  ];
  box.innerHTML = items.map(([label, value]) =>
    `<div class="stat"><div class="label">${esc(label)}</div><div class="value">${esc(value)}</div></div>`
  ).join("");
}

function pageTitle(p) {
  if (p.state === "free") return `p${p.index} 空闲`;
  const kind = p.state === "obsolete" ? "无效" : p.state === "staged" ? "暂存" : "有效";
  const cold = p.cold ? "冷" : "普通";
  return `p${p.index} · ${kind}${cold} L${p.lpn}\n${p.content}\n写入序号 ${p.write_seq ?? "—"}`;
}

function renderBlocks(blocks, size) {
  const box = document.getElementById("blocks");
  box.innerHTML = blocks.map((b) => {
    const pages = b.pages.map((p) => {
      const cls = p.state === "free" ? "free" : `${p.state}${p.state === "valid" ? (p.cold ? " cold" : " normal") : ""}`;
      const label = p.state === "free" ? "" : "L" + p.lpn;
      return `<div class="page-cell ${cls}" title="${esc(pageTitle(p))}">${label}</div>`;
    }).join("");
    const poolBadge = b.pool === "cold"
      ? `<span class="badge cold">冷数据池</span>`
      : `<span class="badge normal">普通池</span>`;
    return `<div class="block ${b.pool === "cold" ? "cold-pool" : ""}">
      <header><h3>${b.id}</h3>${poolBadge}</header>
      <div class="meta">${esc(b.note)}</div>
      <div class="pages">${pages}</div>
      <div class="meta" style="margin-top:8px">
        <span class="erase">擦除 ${b.erase}</span> ·
        有效 ${b.valid} · 无效 ${b.obsolete} · 空闲 ${b.free}
      </div>
    </div>`;
  }).join("");
}

function renderLogical(pages) {
  const body = document.getElementById("logicalBody");
  if (!pages.length) {
    body.innerHTML = `<tr><td colspan="4" class="meta">暂无有效逻辑页</td></tr>`;
    return;
  }
  body.innerHTML = pages.map((p) =>
    `<tr>
      <td class="mono">L${p.lpn}</td>
      <td>${esc(p.content)}</td>
      <td class="mono">${p.block} / p${p.page}</td>
      <td>${p.cold ? "冷数据" : "普通"}</td>
    </tr>`
  ).join("");
}

function renderEvents(events) {
  const box = document.getElementById("events");
  box.innerHTML = events.map((e) =>
    `<li><span class="time">${esc(e.time)}</span><span class="action">${esc(e.action)}</span><span class="lv-${esc(e.level)}">${esc(e.detail)}</span></li>`
  ).join("") || `<li class="meta">暂无事件</li>`;
}

function renderFault(fault) {
  const badge = document.getElementById("faultBadge");
  document.getElementById("faultToggle").checked = fault.enabled;
  document.getElementById("faultPage").value = fault.at_page;
  badge.textContent = fault.enabled ? `故障启用：第 ${fault.at_page} 页失败` : "故障未启用";
  badge.className = "fault-badge" + (fault.enabled ? " on" : "");
}

function renderMigration(m) {
  if (!m) return;
  const kind = m.status === "success" ? "ok" : m.status === "none" ? "warn" : "err";
  setResult(document.getElementById("migrateResult"), m.message, kind);
}

let state = null;

async function refresh() {
  const res = await fetch("/api/state");
  state = await res.json();
  renderStats(state.stats);
  renderBlocks(state.blocks, state.block_size);
  renderLogical(state.logical_pages);
  renderEvents(state.events);
  renderFault(state.fault);
  if (!document.getElementById("threshold").dataset.touched) {
    document.getElementById("threshold").value = state.threshold;
  }
  const migrateOut = document.getElementById("migrateResult");
  if (!migrateOut.textContent) renderMigration(state.last_migration);
  if (!document.getElementById("lpn").dataset.touched && state.logical_pages.length) {
    document.getElementById("lpn").value = state.logical_pages[0].lpn;
  }
}

document.getElementById("threshold").addEventListener("input", (e) => {
  e.target.dataset.touched = "1";
});
document.getElementById("lpn").addEventListener("input", (e) => {
  e.target.dataset.touched = "1";
});
document.getElementById("faultPage").addEventListener("input", () => {
  syncFault();
});
document.getElementById("faultToggle").addEventListener("change", () => {
  syncFault();
});

async function syncFault() {
  const enabled = document.getElementById("faultToggle").checked;
  const atPage = Number(document.getElementById("faultPage").value) || 2;
  const { data } = await jpost("/api/fault", { enabled, at_page: atPage });
  if (!data.ok) alert(data.error);
  await refresh();
}

document.getElementById("migrateBtn").addEventListener("click", async () => {
  const threshold = Number(document.getElementById("threshold").value);
  const { data } = await jpost("/api/migrate", { threshold });
  const kind = data.ok ? "ok" : data.status === "none" ? "warn" : "err";
  setResult(document.getElementById("migrateResult"), data.message || data.error, kind);
  await refresh();
});

document.getElementById("retryBtn").addEventListener("click", async () => {
  const threshold = Number(document.getElementById("threshold").value);
  await jpost("/api/fault", { enabled: false, at_page: Number(document.getElementById("faultPage").value) || 2 });
  const { data } = await jpost("/api/migrate", { threshold });
  const kind = data.ok ? "ok" : data.status === "none" ? "warn" : "err";
  setResult(document.getElementById("migrateResult"), (data.ok ? "已解除故障并重试：\n" : "重试：") + (data.message || data.error), kind);
  await refresh();
});

document.getElementById("readBtn").addEventListener("click", async () => {
  const lpn = Number(document.getElementById("lpn").value);
  const res = await fetch(`/api/read?lpn=${encodeURIComponent(lpn)}`);
  const data = await res.json();
  const out = document.getElementById("writeResult");
  if (!data.found) {
    setResult(out, `L${lpn} 尚未写入。`, "warn");
    return;
  }
  document.getElementById("content").value = data.content;
  document.getElementById("coldWrite").checked = data.cold;
  setResult(out, `L${lpn} = “${data.content}”\n实际位置：${data.block} / p${data.page}（${data.cold ? "冷数据" : "普通"}，写入序号 ${data.write_seq}）`, "ok");
});

document.getElementById("writeBtn").addEventListener("click", async () => {
  const lpn = Number(document.getElementById("lpn").value);
  const content = document.getElementById("content").value;
  const cold = document.getElementById("coldWrite").checked;
  const { data } = await jpost("/api/write", { lpn, content, cold });
  const out = document.getElementById("writeResult");
  if (!data.ok) {
    setResult(out, data.error, "err");
    return;
  }
  const overwrite = data.overwrote
    ? `覆盖了 ${data.overwrote.block}/p${data.overwrote.page}（该页标记为无效）`
    : "首次写入";
  setResult(out, `L${lpn} 写入成功 → ${data.block} / p${data.page}（${data.cold ? "冷数据" : "普通"}）\n${overwrite}，写入序号 ${data.write_seq}`, "ok");
  await refresh();
});

document.getElementById("resetBtn").addEventListener("click", async () => {
  if (!confirm("重置演练并恢复预置的冷/热数据块？")) return;
  await jpost("/api/reset", {});
  document.getElementById("threshold").dataset.touched = "";
  document.getElementById("lpn").dataset.touched = "";
  document.getElementById("migrateResult").textContent = "";
  document.getElementById("writeResult").textContent = "";
  await refresh();
});

refresh();
