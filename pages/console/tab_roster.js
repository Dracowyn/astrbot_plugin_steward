// pages/console/tab_roster.js
import { apiGet, apiPost, clear, confirmDialog, el, showError } from "./util.js";

let activeKind = "groups"; // "groups" | "friends"
let wired = false;

const COLUMNS = {
  groups: ["群号", "群名", "人数", "操作"],
  friends: ["QQ 号", "昵称", "备注", "操作"],
};

async function handleLeaveGroup(state, groupId) {
  const confirmed = await confirmDialog(`即将退出群 ${groupId}，确认吗？`);
  if (!confirmed) return;
  try {
    await apiPost("groups/leave", { self_id: state.selfId, group_ids: [groupId] });
    await renderRoster(state);
  } catch (err) {
    showError(err);
  }
}

async function handleDeleteFriend(state, userId) {
  const confirmed = await confirmDialog(`即将删除好友 ${userId}，确认吗？`);
  if (!confirmed) return;
  try {
    await apiPost("friends/delete", { self_id: state.selfId, user_ids: [userId] });
    await renderRoster(state);
  } catch (err) {
    showError(err);
  }
}

function renderGroupRow(state, group) {
  return el("tr", {}, [
    el("td", {}, group.group_id),
    el("td", {}, group.group_name || "-"),
    el("td", {}, String(group.member_count ?? "-")),
    el(
      "td",
      {},
      el(
        "button",
        { class: "btn-link btn-danger", onClick: () => handleLeaveGroup(state, group.group_id) },
        "退群",
      ),
    ),
  ]);
}

function renderFriendRow(state, friend) {
  return el("tr", {}, [
    el("td", {}, friend.user_id),
    el("td", {}, friend.nickname || "-"),
    el("td", {}, friend.remark || "-"),
    el(
      "td",
      {},
      el(
        "button",
        { class: "btn-link btn-danger", onClick: () => handleDeleteFriend(state, friend.user_id) },
        "删除",
      ),
    ),
  ]);
}

function renderHead() {
  const row = document.getElementById("roster-thead-row");
  clear(row);
  for (const label of COLUMNS[activeKind]) {
    row.appendChild(el("th", {}, label));
  }
}

export async function renderRoster(state) {
  if (!state.selfId) return;
  renderHead();
  const badge = document.getElementById("roster-stale-badge");
  const endpoint = activeKind === "groups" ? "groups" : "friends";
  let resp;
  try {
    resp = await apiGet(endpoint, { self_id: state.selfId });
  } catch (err) {
    showError(err);
    return;
  }
  badge.hidden = !resp.stale;
  const tbody = document.querySelector("#roster-table tbody");
  clear(tbody);
  const rows = resp.data || [];
  for (const row of rows) {
    tbody.appendChild(activeKind === "groups" ? renderGroupRow(state, row) : renderFriendRow(state, row));
  }

  if (!wired) {
    wired = true;
    const groupsTab = document.getElementById("roster-groups-tab");
    const friendsTab = document.getElementById("roster-friends-tab");
    groupsTab.addEventListener("click", () => {
      activeKind = "groups";
      groupsTab.classList.add("active");
      friendsTab.classList.remove("active");
      renderRoster(state).catch(showError);
    });
    friendsTab.addEventListener("click", () => {
      activeKind = "friends";
      friendsTab.classList.add("active");
      groupsTab.classList.remove("active");
      renderRoster(state).catch(showError);
    });
    document.getElementById("roster-refresh").addEventListener("click", () => renderRoster(state).catch(showError));
  }
}
