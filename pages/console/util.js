// pages/console/util.js
// DOM 工具 + API 封装 + 二次确认弹窗。全站禁止 innerHTML 拼接动态数据，
// 所有动态内容一律经本文件的 el()/clear() 构建（DESIGN §12.1 XSS 硬性规范）。

const bridge = () => window.AstrBotPluginPage;

export function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === "class") {
      node.className = value;
    } else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (value !== null && value !== undefined) {
      node.setAttribute(key, value);
    }
  }
  const list = Array.isArray(children) ? children : [children];
  for (const child of list) {
    if (child === null || child === undefined) continue;
    node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

export function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

export async function apiGet(endpoint, params) {
  return bridge().apiGet(endpoint, params);
}

export async function apiPost(endpoint, body) {
  return bridge().apiPost(endpoint, body);
}

export function formatTimestamp(seconds) {
  if (!seconds) return "-";
  return new Date(seconds * 1000).toLocaleString();
}

const TOS_STATUS_LABELS = { pending: "待同意", agreed: "已同意", exempt: "豁免", left: "已退出" };

export function tosStatusLabel(status) {
  return TOS_STATUS_LABELS[status] || status;
}

let confirmResolver = null;

export function initConfirmModal() {
  const modal = document.getElementById("confirm-modal");
  const okBtn = document.getElementById("confirm-modal-ok");
  const cancelBtn = document.getElementById("confirm-modal-cancel");
  okBtn.addEventListener("click", () => {
    modal.hidden = true;
    if (confirmResolver) confirmResolver(true);
    confirmResolver = null;
  });
  cancelBtn.addEventListener("click", () => {
    modal.hidden = true;
    if (confirmResolver) confirmResolver(false);
    confirmResolver = null;
  });
}

export function confirmDialog(message) {
  const modal = document.getElementById("confirm-modal");
  const textEl = document.getElementById("confirm-modal-text");
  clear(textEl);
  textEl.appendChild(document.createTextNode(message));
  modal.hidden = false;
  return new Promise((resolve) => {
    confirmResolver = resolve;
  });
}

export function showError(err) {
  window.alert(err && err.message ? err.message : String(err));
}
