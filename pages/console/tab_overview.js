// pages/console/tab_overview.js
import { apiGet, apiPost, clear, confirmDialog, el, showError, tosStatusLabel } from "./util.js";

let wired = false;

function renderCards(summary) {
  const container = document.getElementById("overview-cards");
  clear(container);
  const counts = summary.tos_counts || {};
  const items = [
    ["待处理申请", summary.pending_requests],
    ["黑名单条数", summary.blacklist_count],
    ["待同意群", counts.pending || 0],
    ["已同意群", counts.agreed || 0],
  ];
  for (const [label, value] of items) {
    container.appendChild(
      el("div", { class: "card" }, [
        el("div", { class: "card-value" }, String(value ?? 0)),
        el("div", { class: "card-label" }, label),
      ]),
    );
  }
}

async function handleAction(state, groupId, action) {
  const labels = { agree: "标记同意", exempt: "标记豁免", reset: "重置为待同意", leave: "退群" };
  const confirmed = await confirmDialog(`即将对群 ${groupId} 执行「${labels[action]}」，确认吗？`);
  if (!confirmed) return;
  try {
    await apiPost("tos/set", { group_id: groupId, self_id: state.selfId, action });
    await renderOverview(state);
  } catch (err) {
    showError(err);
  }
}

function renderRow(state, row) {
  const actions = el("td", {}, [
    el("button", { class: "btn-link", onClick: () => handleAction(state, row.group_id, "agree") }, "同意"),
    el("button", { class: "btn-link", onClick: () => handleAction(state, row.group_id, "exempt") }, "豁免"),
    el("button", { class: "btn-link", onClick: () => handleAction(state, row.group_id, "reset") }, "重置"),
    el(
      "button",
      { class: "btn-link btn-danger", onClick: () => handleAction(state, row.group_id, "leave") },
      "退群",
    ),
  ]);
  return el("tr", {}, [
    el("td", {}, row.group_id),
    el("td", {}, row.group_name || "-"),
    el("td", {}, tosStatusLabel(row.status)),
    el("td", {}, row.status_source),
    actions,
  ]);
}

export async function renderOverview(state) {
  const summary = await apiGet("summary", state.selfId ? { self_id: state.selfId } : {});
  renderCards(summary);

  const statusSelect = document.getElementById("tos-status-filter");
  const status = statusSelect.value || undefined;
  const tosResp = await apiGet("tos", { self_id: state.selfId || undefined, status });
  const tbody = document.querySelector("#tos-table tbody");
  clear(tbody);
  for (const row of tosResp.data || []) {
    tbody.appendChild(renderRow(state, row));
  }

  if (!wired) {
    wired = true;
    document.getElementById("tos-refresh").addEventListener("click", () => renderOverview(state).catch(showError));
    statusSelect.addEventListener("change", () => renderOverview(state).catch(showError));
  }
}
