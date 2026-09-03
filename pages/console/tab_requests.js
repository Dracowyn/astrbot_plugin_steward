// pages/console/tab_requests.js
import { apiGet, apiPost, clear, confirmDialog, el, showError } from "./util.js";

const KIND_LABELS = {
  friend: "好友申请",
  group_invite: "群邀请",
  leave_group: "退群提议",
  mute_user: "屏蔽提议",
};

let page = 1;
let wired = false;

async function handleDecide(state, row, action) {
  const labels = { approve: "同意", reject: "拒绝", block: "拒绝并拉黑" };
  const target = row.nickname || row.user_id;
  const confirmed = await confirmDialog(`即将对申请 #${row.id}（${target}）执行「${labels[action]}」，确认吗？`);
  if (!confirmed) return;
  try {
    await apiPost("requests/decide", { id: row.id, action, reason: "" });
    await renderRequests(state);
  } catch (err) {
    showError(err);
  }
}

// 好友申请的 QQ 等级落在 requests.payload 里（后端 core/approval.py 写入）；
// payload 也承载提议参数，故按"没有 qq_level 就是未知"处理，不做强校验。
function levelFor(row) {
  let level = null;
  try {
    level = JSON.parse(row.payload || "{}").qq_level;
  } catch {
    level = null;
  }
  return Number.isInteger(level) && level > 0 ? String(level) : "未知";
}

function targetFor(row) {
  if (row.kind === "group_invite" || row.kind === "leave_group") {
    return row.group_name || row.group_id || "-";
  }
  if (row.kind === "mute_user") {
    return row.user_id || "-";
  }
  return "-";
}

function renderRow(state, row) {
  const target = targetFor(row);
  const actionsCell =
    row.status === "pending"
      ? el("td", {}, [
          el("button", { class: "btn-link", onClick: () => handleDecide(state, row, "approve") }, "同意"),
          el("button", { class: "btn-link", onClick: () => handleDecide(state, row, "reject") }, "拒绝"),
          el(
            "button",
            { class: "btn-link btn-danger", onClick: () => handleDecide(state, row, "block") },
            "拉黑",
          ),
        ])
      : el("td", {}, "-");
  return el("tr", {}, [
    el("td", {}, String(row.id)),
    el("td", {}, KIND_LABELS[row.kind] || row.kind),
    el("td", {}, `${row.nickname || "-"}（${row.user_id}）`),
    el("td", {}, levelFor(row)),
    el("td", {}, target),
    el("td", {}, row.status),
    actionsCell,
  ]);
}

export async function renderRequests(state) {
  const statusSelect = document.getElementById("requests-status-filter");
  const status = statusSelect.value || undefined;
  const resp = await apiGet("requests", {
    status,
    page,
    page_size: 20,
    self_id: state.selfId || undefined,
  });
  const tbody = document.querySelector("#requests-table tbody");
  clear(tbody);
  for (const row of resp.data || []) {
    tbody.appendChild(renderRow(state, row));
  }
  const pager = document.getElementById("requests-pager");
  clear(pager);
  pager.appendChild(el("span", {}, `第 ${resp.page} 页`));

  if (!wired) {
    wired = true;
    document
      .getElementById("requests-refresh")
      .addEventListener("click", () => renderRequests(state).catch(showError));
    statusSelect.addEventListener("change", () => {
      page = 1;
      renderRequests(state).catch(showError);
    });
  }
}
