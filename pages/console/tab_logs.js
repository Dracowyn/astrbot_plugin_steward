// pages/console/tab_logs.js
import { apiGet, clear, el, formatTimestamp, showError } from "./util.js";

let page = 1;
let wired = false;

function renderRow(row) {
  return el("tr", {}, [
    el("td", {}, formatTimestamp(row.created_at)),
    el("td", {}, row.action),
    el("td", {}, row.target || "-"),
    el("td", {}, row.operator),
    el("td", {}, row.source),
    el("td", {}, row.detail || "-"),
  ]);
}

export async function renderLogs(state) {
  const actionInput = document.getElementById("logs-action-filter");
  const sourceSelect = document.getElementById("logs-source-filter");
  const resp = await apiGet("logs", {
    action: actionInput.value.trim() || undefined,
    source: sourceSelect.value || undefined,
    page,
    page_size: 20,
  });
  const tbody = document.querySelector("#logs-table tbody");
  clear(tbody);
  for (const row of resp.data || []) {
    tbody.appendChild(renderRow(row));
  }
  const pager = document.getElementById("logs-pager");
  clear(pager);
  pager.appendChild(el("span", {}, `第 ${resp.page} 页`));

  if (!wired) {
    wired = true;
    document.getElementById("logs-refresh").addEventListener("click", () => renderLogs(state).catch(showError));
    actionInput.addEventListener("keyup", (event) => {
      if (event.key === "Enter") {
        page = 1;
        renderLogs(state).catch(showError);
      }
    });
    sourceSelect.addEventListener("change", () => {
      page = 1;
      renderLogs(state).catch(showError);
    });
  }
}
