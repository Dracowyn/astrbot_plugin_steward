// pages/console/app.js
import { renderBlacklist } from "./tab_blacklist.js";
import { renderLogs } from "./tab_logs.js";
import { renderOverview } from "./tab_overview.js";
import { renderRequests } from "./tab_requests.js";
import { renderRoster } from "./tab_roster.js";
import { apiGet, initConfirmModal, showError } from "./util.js";

const TABS = ["overview", "roster", "requests", "blacklist", "logs"];
const RENDERERS = {
  overview: renderOverview,
  roster: renderRoster,
  requests: renderRequests,
  blacklist: renderBlacklist,
  logs: renderLogs,
};

const state = { selfId: "", accounts: [] };

function currentTab() {
  const hash = (window.location.hash || "#overview").replace("#", "");
  return TABS.includes(hash) ? hash : "overview";
}

function showTab(tab) {
  for (const name of TABS) {
    document.getElementById(`panel-${name}`).hidden = name !== tab;
  }
  for (const link of document.querySelectorAll(".tab-link")) {
    link.classList.toggle("active", link.dataset.tab === tab);
  }
  const renderer = RENDERERS[tab];
  if (renderer) renderer(state).catch(showError);
}

function onHashChange() {
  showTab(currentTab());
}

async function loadAccounts() {
  const select = document.getElementById("account-select");
  try {
    const summary = await apiGet("summary", {});
    state.accounts = summary.accounts || [];
  } catch (err) {
    showError(err);
    state.accounts = [];
  }
  while (select.firstChild) select.removeChild(select.firstChild);
  for (const account of state.accounts) {
    const option = document.createElement("option");
    option.value = account.self_id;
    option.textContent = `${account.self_id}（${account.platform_id}）`;
    select.appendChild(option);
  }
  if (state.accounts.length > 0) {
    state.selfId = state.accounts[0].self_id;
    select.value = state.selfId;
  }
  select.addEventListener("change", () => {
    state.selfId = select.value;
    showTab(currentTab());
  });
}

async function bootstrap() {
  initConfirmModal();
  window.addEventListener("hashchange", onHashChange);
  await window.AstrBotPluginPage.ready();
  await loadAccounts();
  showTab(currentTab());
}

bootstrap().catch(showError);
