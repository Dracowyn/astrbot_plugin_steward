// pages/console/tab_blacklist.js
import { apiGet, apiPost, clear, confirmDialog, el, formatTimestamp, showError } from "./util.js";

let page = 1;
let wired = false;

async function handleAdd(state) {
  const targetType = window.prompt("拉黑类型：输入 group 或 user", "group");
  if (!targetType) return;
  const targetId = window.prompt("目标 ID（群号或 QQ 号）");
  if (!targetId) return;
  const reason = window.prompt("拉黑原因（可留空）") || "";
  const confirmed = await confirmDialog(
    `即将拉黑${targetType.trim() === "group" ? "群" : "用户"} ${targetId.trim()}，确认吗？`,
  );
  if (!confirmed) return;
  try {
    await apiPost("blacklist/add", { target_type: targetType.trim(), target_id: targetId.trim(), reason });
    await renderBlacklist(state);
  } catch (err) {
    showError(err);
  }
}

async function handleRemove(state, row) {
  const label = row.target_type === "group" ? "群" : "用户";
  const confirmed = await confirmDialog(`即将解除拉黑${label} ${row.target_id}，确认吗？`);
  if (!confirmed) return;
  try {
    await apiPost("blacklist/remove", { target_type: row.target_type, target_id: row.target_id });
    await renderBlacklist(state);
  } catch (err) {
    showError(err);
  }
}

function renderRow(state, row) {
  return el("tr", {}, [
    el("td", {}, row.target_type === "group" ? "群" : "用户"),
    el("td", {}, row.target_id),
    el("td", {}, row.reason || "-"),
    el("td", {}, row.operator),
    el("td", {}, row.source),
    el("td", {}, el("button", { class: "btn-link btn-danger", onClick: () => handleRemove(state, row) }, "解除")),
  ]);
}

export async function renderBlacklist(state) {
  const resp = await apiGet("blacklist", { page, page_size: 20 });
  const tbody = document.querySelector("#blacklist-table tbody");
  clear(tbody);
  for (const row of resp.data || []) {
    tbody.appendChild(renderRow(state, row));
  }
  const pager = document.getElementById("blacklist-pager");
  clear(pager);
  pager.appendChild(el("span", {}, `第 ${resp.page} 页，共 ${resp.total} 条`));

  if (!wired) {
    wired = true;
    document
      .getElementById("blacklist-refresh")
      .addEventListener("click", () => renderBlacklist(state).catch(showError));
    document.getElementById("blacklist-add-btn").addEventListener("click", () => handleAdd(state));
    document
      .getElementById("mutes-refresh")
      .addEventListener("click", () => renderMutes(state).catch(showError));
  }

  await renderMutes(state);
}

async function handleRevokeMute(state, row) {
  const confirmed = await confirmDialog(`即将撤销对 ${row.user_id} 的自主屏蔽，确认吗？`);
  if (!confirmed) return;
  try {
    await apiPost("mutes/revoke", { user_id: row.user_id });
    await renderMutes(state);
  } catch (err) {
    showError(err);
  }
}

function renderMuteRow(state, row) {
  return el("tr", {}, [
    el("td", {}, row.user_id),
    el("td", {}, row.tier || "-"),
    el("td", {}, formatTimestamp(row.until_ts)),
    el("td", {}, row.reason || "-"),
    el("td", {}, row.created_by || "-"),
    el("td", {}, el("button", { class: "btn-link btn-danger", onClick: () => handleRevokeMute(state, row) }, "撤销")),
  ]);
}

export async function renderMutes(state) {
  const resp = await apiGet("mutes", {});
  const tbody = document.querySelector("#mutes-table tbody");
  clear(tbody);
  for (const row of resp.data || []) {
    tbody.appendChild(renderMuteRow(state, row));
  }
}
