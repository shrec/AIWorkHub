"use strict";

// NF-2026-03134: the modern dashboard view. getHtmlForWebview links this file
// only when the owner chose "modern", after the inline foundation script and
// before manager_console.js and app.js. It builds a full-width shell and MOVES
// today's nodes into it with appendChild: no node is copied and no second
// element gets an existing id, so app.js and manager_console.js still find
// every element by id and keep every handler and live counter. Layout and
// colour live in modern.css; this script only places nodes and switches state.
(function modernDashboardView(doc) {
  if (!doc || !doc.body || typeof doc.getElementById !== "function") return;
  const byId = (id) => doc.getElementById(id);
  const first = (selector) => doc.querySelector(selector);
  const make = (tag, className, text) => {
    const node = doc.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  };
  const put = (parent, nodes) => {
    for (const node of nodes) if (node) parent.appendChild(node);
    return parent;
  };
  const button = (className, text, id) => {
    const node = make("button", className, text);
    node.type = "button";
    if (id) node.id = id;
    return node;
  };
  const group = (label, nodes, extraClass) => {
    const section = make("div", "modern-nav-group" + (extraClass ? " " + extraClass : ""));
    section.setAttribute("role", "group");
    section.setAttribute("aria-label", label);
    return put(section, [make("div", "modern-nav-heading", label)].concat(nodes));
  };
  // A clickable twin in the nav with the live value of its header div beside it.
  const twin = (buttonId, valueId) => put(make("div", "modern-nav-twin"), [byId(buttonId), byId(valueId)]);
  const sectionOf = (id) => {
    const node = byId(id);
    return node && typeof node.closest === "function" ? node.closest("section") : null;
  };

  doc.documentElement.classList.add("modern-view");
  const shell = make("div", "modern-shell");
  shell.id = "modern-shell";
  const topbar = make("div", "modern-topbar");
  const notices = make("div", "modern-notices");
  const frame = make("div", "modern-body");
  const nav = make("nav", "modern-nav");
  nav.setAttribute("aria-label", "Dashboard sections");
  const pages = make("div", "modern-pages");
  pages.id = "modern-pages";
  const right = make("div", "modern-right");
  right.setAttribute("aria-label", "Task details and manager chat");
  const bottom = make("div", "modern-bottom");
  // Attach the empty shell first: getElementById only finds connected nodes,
  // so every container must be in the document before nodes move into it.
  put(frame, [nav, pages, right]);
  put(shell, [topbar, notices, frame, bottom]);
  doc.body.insertBefore(shell, byId("dashboard-shell"));

  // Top bar: logo, name, repo, connection, sync, Auto, interval, Refresh and the
  // view toggle -- the whole .header-main; its release line goes to the nav.
  const readonlyBadge = first(".readonly-badge");
  const releaseLine = first(".release-metadata");
  put(topbar, [first(".header-main")]);
  put(notices, ["source-alert", "offline-alert", "reload-alert", "uninitialized-alert", "owner-escalation-alert"].map(byId));

  const tasksEntry = button("modern-nav-entry", "Tasks", "modern-nav-tasks");
  put(nav, [
    group("Work", [tasksEntry, byId("header-needfix"), byId("header-roadmap"), byId("header-history")]),
    group("Knowledge", [twin("open-sessions", "header-session-manager"), twin("open-ai-memory", "header-ai-memory"),
      twin("open-kb", "header-kb"), byId("header-development-rules"), byId("header-skills"),
      byId("header-tool-recipes"), byId("header-semantic-edit-coverage"), byId("header-mail")]),
    group("System", ["open-system-log", "open-operations", "open-tool-use", "open-settings"].map(byId)),
    group("Health", [byId("header-preflight"), byId("header-storage"), byId("header-source-graph"),
      byId("header-context-graph")], "modern-health"),
  ]);

  // Tasks page: pipeline tiles, outcome totals, wave line, filters and table.
  const tasksPage = make("section", "modern-page modern-tasks-page");
  tasksPage.id = "modern-tasks-page";
  tasksPage.setAttribute("aria-label", "Tasks");
  const pipeline = sectionOf("metric-active");
  put(tasksPage, [
    put(make("div", "modern-coordination"), [byId("identity-alert"), byId("callback-observability")]),
    pipeline, sectionOf("metric-accepted"), first(".task-workspace")]);
  put(pages, [tasksPage]);

  // Pages: every dialog opens inside the page area, never as a modal popup.
  const pageEntry = {
    "history-dialog": "header-history", "system-log-dialog": "open-system-log",
    "ai-memory-dialog": "open-ai-memory", "sessions-dialog": "open-sessions", "kb-dialog": "open-kb",
    "needfix-dialog": "header-needfix", "roadmap-dialog": "header-roadmap", "mail-dialog": "header-mail",
    "settings-dialog": "open-settings", "operations-dialog": "open-operations",
    "coding-foundation-dialog": "header-development-rules",
  };
  let current = null;
  let marked = null;
  let trigger = null;
  const mark = (entry) => {
    if (marked && marked !== entry) marked.removeAttribute("aria-current");
    marked = entry || null;
    if (marked) marked.setAttribute("aria-current", "page");
  };
  const showTasksPage = () => {
    tasksPage.hidden = false;
    mark(tasksEntry);
  };
  const showTasks = () => {
    const open = current;
    current = null;
    if (open && open.open) open.close();
    showTasksPage();
  };
  const showPage = (dialog) => {
    const entry = trigger || byId(pageEntry[dialog.id]);
    trigger = null;
    if (current !== dialog) {
      const previous = current;
      current = dialog; // set first: the late close event of `previous` is ignored
      if (previous && previous.open) previous.close();
    }
    tasksPage.hidden = true;
    if (!dialog.open) dialog.show();
    mark(entry);
  };
  for (const dialog of Array.from(doc.querySelectorAll("dialog"))) {
    pages.appendChild(dialog);
    dialog.showModal = function showModalAsPage() { showPage(dialog); };
    dialog.addEventListener("close", () => {
      if (current === dialog) {
        current = null;
        showTasksPage();
      }
    });
  }
  // As a page the dialog's padding is the old backdrop: a click whose target
  // is the dialog itself must not reach the existing close-on-backdrop handlers.
  doc.addEventListener("click", (event) => {
    const target = event.target;
    if (target && target.tagName === "DIALOG" && target.parentNode === pages) event.stopPropagation();
  }, true);
  doc.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && current && current.contains(event.target)) showTasks();
  });
  // Remember which nav button opened a page, so that entry is the marked one.
  nav.addEventListener("click", (event) => {
    trigger = event.target && typeof event.target.closest === "function" ? event.target.closest("button") : null;
  }, true);
  nav.addEventListener("click", () => {
    if (trigger && current && trigger.getAttribute("aria-controls") === current.id) mark(trigger);
    trigger = null;
  });
  tasksEntry.addEventListener("click", showTasks);

  // A pipeline tile chooses the matching status filter button.
  const chooseStatus = (status) => {
    const filters = byId("status-filters");
    const filter = filters ? filters.querySelector(`[data-status="${status}"]`) : null;
    if (filter) filter.click();
    showTasks();
  };
  for (const key of ["active", "pending", "processing", "review", "blocked", "stale"]) {
    const value = byId("metric-" + key);
    const tile = value ? value.parentNode : null;
    if (!tile) continue;
    tile.classList.add("modern-tile");
    tile.setAttribute("role", "button");
    tile.setAttribute("tabindex", "0");
    const status = key === "active" ? "all" : key;
    tile.addEventListener("click", () => chooseStatus(status));
    tile.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") chooseStatus(status);
    });
  }

  // Right panel: Details (the inspector) | Manager chat (the sidebar, whole).
  const tabs = make("div", "modern-tabs");
  tabs.setAttribute("role", "tablist");
  const paneTabs = [["details", "Details"], ["chat", "Manager chat"]].map(([name, label]) => {
    const tab = button("modern-tab", label);
    tab.setAttribute("role", "tab");
    tab.setAttribute("data-pane", name);
    const pane = make("div", "modern-pane");
    pane.setAttribute("role", "tabpanel");
    pane.setAttribute("data-pane", name);
    return { name, tab, pane };
  });
  const selectPane = (name) => {
    for (const item of paneTabs) {
      item.tab.setAttribute("aria-selected", String(item.name === name));
      item.pane.classList.toggle("is-active", item.name === name);
    }
  };
  const widen = button("modern-widen", "Widen");
  widen.setAttribute("aria-pressed", "false");
  widen.addEventListener("click", () => {
    const wide = shell.classList.toggle("is-wide");
    widen.setAttribute("aria-pressed", String(wide));
    widen.textContent = wide ? "Narrow" : "Widen";
  });
  put(tabs, paneTabs.map((item) => item.tab).concat([widen]));
  put(right, [tabs].concat(paneTabs.map((item) => item.pane)));
  put(paneTabs[0].pane, [first(".inspector")]);
  put(paneTabs[1].pane, [byId("manager-chat-sidebar")]);
  for (const item of paneTabs) item.tab.addEventListener("click", () => selectPane(item.name));

  // Details sub-tabs. Inactive blocks get a class; app.js owns `hidden`.
  const resultValue = byId("detail-result");
  const blocks = {
    transcript: [byId("detail-live-output-block")],
    overview: [byId("detail-objective"), byId("detail-metadata"), byId("detail-writes-block")],
    result: [resultValue ? resultValue.parentNode : null],
    context: [byId("detail-ai-infra-block"), byId("detail-evidence-block")],
  };
  const subtabs = make("div", "modern-subtabs");
  subtabs.setAttribute("role", "tablist");
  subtabs.setAttribute("aria-label", "Task detail sections");
  const subButtons = [["transcript", "Transcript"], ["overview", "Overview"], ["result", "Result"], ["context", "Context"]]
    .map(([name, label]) => {
      const tab = button("modern-subtab", label);
      tab.setAttribute("role", "tab");
      tab.setAttribute("data-subtab", name);
      return tab;
    });
  const selectSubtab = (name) => {
    for (const tab of subButtons) tab.setAttribute("aria-selected", String(tab.getAttribute("data-subtab") === name));
    for (const pane of Object.keys(blocks)) {
      for (const node of blocks[pane]) if (node) node.classList.toggle("is-modern-off", pane !== name);
    }
  };
  for (const tab of subButtons) tab.addEventListener("click", () => selectSubtab(tab.getAttribute("data-subtab")));
  put(subtabs, subButtons);
  const content = byId("detail-content");
  const objective = byId("detail-objective");
  if (content && objective && objective.parentNode === content) {
    content.insertBefore(subtabs, objective);
    const actions = byId("detail-task-actions");
    if (actions) content.insertBefore(actions, subtabs); // title, status, actions stay above
  }
  // Choosing a task shows its worker transcript at once, as today.
  const tableBody = byId("task-table-body");
  const showTranscript = (event) => {
    if (event.type === "keydown" && event.key !== "Enter" && event.key !== " ") return;
    if (!event.target || typeof event.target.closest !== "function" || !event.target.closest("tr")) return;
    selectPane("details");
    selectSubtab("transcript");
  };
  if (tableBody) {
    tableBody.addEventListener("click", showTranscript);
    tableBody.addEventListener("keydown", showTranscript);
  }

  // In the modern view the tab decides whether the chat shows: a collapse
  // persisted by the classic view must not empty the panel (app.js state kept).
  const sidebar = byId("manager-chat-sidebar");
  const keepExpanded = () => {
    if (sidebar && sidebar.classList.contains("is-collapsed")) sidebar.classList.remove("is-collapsed");
  };
  if (sidebar && typeof MutationObserver === "function") {
    new MutationObserver(keepExpanded).observe(sidebar, { attributes: true, attributeFilter: ["class"] });
  }

  // Bottom line: the last system log and a way to the Logs page.
  const openLogs = button("modern-open-logs", "Open logs");
  openLogs.addEventListener("click", () => {
    const logs = byId("open-system-log");
    if (logs) logs.click();
  });
  put(bottom, [first(".activity-peek"), openLogs, releaseLine, readonlyBadge]);

  selectPane("details");
  selectSubtab("transcript");
  showTasksPage();
})(typeof document !== "undefined" ? document : null);
