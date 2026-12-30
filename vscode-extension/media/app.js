"use strict";

// Native VS Code Webview UI for AIWorkHub. Runs entirely inside
// the Webview sandbox: it never fetches a URL, never opens an embedded frame, and
// never receives a coordinator token, filesystem path, or MCP capability.
// The extension host is the only thing that talks to the Task MCP server;
// it also caches the resolved repository identity between polls (NF-2026-02963),
// so nothing here consumes identity fields or changes behaviour;
// this script only ever posts the fixed message enum (ready / refresh /
// selectTask / setAutoRefresh / setRefreshInterval) and renders whatever the
// host posts back (snapshot / taskDetail / offline / error).

const vscode = acquireVsCodeApi();

const ACTIVE_STATUSES = ["pending", "processing", "review"];
const STATUS_ORDER = { processing: 0, review: 1, blocked: 2, pending: 3, archived: 4, finished: 5 };
const TASK_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$/;
// Matches the server-side bound (MAX_LIVE_OUTPUT_BYTES in dashboard_mcp_app.py):
// the client-retained tail is capped at the same 64 KiB so a long-lived poll
// never grows the Webview's own memory past what one server response could
// ever contain.
const LIVE_OUTPUT_MAX_CLIENT_CHARS = 64 * 1024;
// A single line up to this size is never cut; a longer one becomes one size row (appendLiveOutputText).
const LIVE_OUTPUT_MAX_LINE_CHARS = 1024 * 1024;
// Bounded, single-task-only poll cadence for the selected task's Live
// Output -- independent of the dashboard-wide snapshot refresh timer, and
// only ever running while exactly one task is selected (see
// startLiveOutputPolling/stopLiveOutputPolling).
const LIVE_OUTPUT_POLL_MS = 4000;
// Re-poll quickly while the server reports more output waiting (info.truncated).
const LIVE_OUTPUT_CATCHUP_POLL_MS = 150;
const READY_RETRY_MS = 1000;
const READY_MAX_ATTEMPTS = 30;
// Above the host's 60 s TASK_DETAIL_REQUEST_TIMEOUT_MS (extension.js pushTaskDetail),
// so a live host always replies before this fires (NF-2026-02628).
const TASK_DETAIL_WATCHDOG_MS = 75000;
// The default <option> of #refresh-interval; silence for this many refresh
// intervals with auto refresh on raises the stale/disconnected banner.
const DEFAULT_REFRESH_INTERVAL_MS = 30000;
const HOST_SILENCE_REFRESH_MULTIPLE = 3;
const HOST_UNRESPONSIVE_HINT =
  "the AIWorkHub extension host is not responding. Run 'AIWorkHub: Open Dashboard' to reopen the dashboard, or 'Developer: Reload Window'.";
// Bounded poll cadence for the Manager transcript while a session is active --
// independent of the dashboard-wide snapshot refresh. Polling follows the
// session, including while the sidebar is collapsed.
const MANAGER_CHAT_POLL_MS = 1500;
const MANAGER_CHAT_BACKENDS = new Set(["claude_cli", "codex_cli", "opencode_cli"]);

const persisted = vscode.getState() || {};

const state = {
  snapshot: null,
  tasks: [],
  selectedTaskId: persisted.selectedTaskId || null,
  status: persisted.status || "all",
  search: "",
  topic: "all",
  runner: "all",
  sort: persisted.sort || "status",
  detailRequest: 0,
  liveOutputTaskId: null,
  liveOutputCursor: 0,
  liveOutputText: "",
  liveOutputOversizeChars: 0,
  liveOutputTimer: null,
  systemLogs: [],
  // Host cursor of the newest system-log entry this view holds; -1 = none yet.
  systemLogCursor: -1,
  memoryEntries: [],
  sessionEntries: [],
  kbEntries: [],
  needfixEntries: [],
  needfixFinished: [],
  needfixByWorkState: null,
  needfixWorkFilter: "open",
  needfixDetail: null,
  needfixConversionPreview: null,
  roadmapEntries: [],
  roadmapDetail: null,
  waveMiniRoadmapEntries: [],
  waveMiniRoadmapCurrent: null,
  waveMiniRoadmapDetail: null,
  waveMiniRoadmapWaitingFor: null,
  waveMiniRoadmapRequested: false,
  waveMiniRoadmapGeneration: 0,
  waveMiniRoadmapTaskStates: null,
  featureSettings: null,
  featureSettingsRequested: false,
  settingsPendingIdentity: null,
  settingsCollapsedFamilies: {},
  settingsTab: "features",
  planScope: persisted.planScope === "all" ? "all" : "active",
  planSearch: "",
  returnPage: 0,
  returnSearch: "",
  returnTopic: "all",
  returnRunner: "all",
  returnPageSize: 20,
  // The history series is never carried by the fast summary snapshot, so the
  // page starts as NOT-YET-LOADED. "pending" and "absent" are different
  // sentences and the page prints different words for them (NF-2026-00675).
  historySeries: null,
  historyState: "pending",
  managerChatSession: null,
  managerChatBackend: null,
  managerChatModel: null,
  managerChatModelByBackend: {},
  managerChatRunning: false,
  managerChatImages: [],
  managerChatEvents: [],
  managerChatPartial: null,
  managerChatRenderLimit: MANAGER_CONSOLE_BLOCK_LIMIT,
  managerChatAnnouncedSeq: 0,
  managerChatLastSeq: 0,
  managerChatPollTimer: null,
  managerChatCollapsed: Boolean(persisted.managerChatCollapsed),
  managerChatPendingSends: [],
  managerChatSentHistory: [],
  managerChatHistoryIndex: -1,
  managerChatPollErrors: 0,
  managerChatPollNoticeFromError: false,
  managerChatHighestSeenTurn: 0,
  // Non-empty while status/events replies fail: the error the header's Disconnected state names.
  managerChatStale: "",
  // True while Running is only the submit's optimistic guess, not something a reply or status said.
  managerChatRunningOptimistic: false,
  managerChatStopping: false,
  managerChatStopTimer: null,
  managerChatNotFoundStreak: 0,
  // Highest turn the capped event log (MANAGER_CHAT_EVENT_LOG_LIMIT) dropped events of.
  managerChatTrimmedTurn: 0,
  managerChatQueuePayload: null,
  managerChatDraft: String(persisted.managerChatDraft || ""),
  // NF-2026-02522: the bound session's checkpoint and the kept transcripts, from webview state only.
  // Read as saved; managerChatCheckpointFor and the kept-block renderer validate them where used.
  managerChatCheckpoint: persisted.managerChatCheckpoint || null,
  managerChatArchive: Array.isArray(persisted.managerChatArchive) ? persisted.managerChatArchive : [],
};

let readyRetryTimer = null;
let readyAttempts = 0;
let hostConnected = false;
// NF-2026-02628 orphaned-webview guards (armTaskDetailWatchdog / noteHostMessage).
let taskDetailWatchdogTimer = null;
let hostSilenceTimer = null;
let hostSilenceBanner = null;
let lastHostMessageAt = Date.now();
// The worker Live Output chat's own render state (workerChatViewState), reset with the panel.
let liveOutputChatState = null;

function persistState() {
  vscode.setState({
    selectedTaskId: state.selectedTaskId,
    status: state.status,
    sort: state.sort,
    planScope: state.planScope,
    managerChatCollapsed: Boolean(state.managerChatCollapsed),
    managerChatDraft: state.managerChatDraft || "",
    ...managerChatPersistedState(),
  });
}

function stopReadyRetry() {
  hostConnected = true;
  if (readyRetryTimer !== null) {
    window.clearTimeout(readyRetryTimer);
    readyRetryTimer = null;
  }
}

function signalReady() {
  if (hostConnected || readyAttempts >= READY_MAX_ATTEMPTS) return;
  readyAttempts += 1;
  vscode.postMessage({ type: "ready" });
  readyRetryTimer = window.setTimeout(signalReady, READY_RETRY_MS);
}

const elements = {
  connectionState: document.querySelector("#connection-state"),
  connectionLabel: document.querySelector("#connection-label"),
  lastSync: document.querySelector("#last-sync"),
  autoRefresh: document.querySelector("#auto-refresh"),
  refreshInterval: document.querySelector("#refresh-interval"),
  refreshButton: document.querySelector("#refresh-button"),
  headerStorage: document.querySelector("#header-storage"),
  headerStorageManaged: document.querySelector("#header-storage-managed"),
  headerStorageFree: document.querySelector("#header-storage-free"),
  headerSourceGraph: document.querySelector("#header-source-graph"),
  headerSourceGraphRate: document.querySelector("#header-source-graph-rate"),
  headerSourceGraphDetail: document.querySelector("#header-source-graph-detail"),
  headerSessionManager: document.querySelector("#header-session-manager"),
  headerSessionManagerValue: document.querySelector("#header-session-manager-value"),
  headerSessionManagerDetail: document.querySelector("#header-session-manager-detail"),
  headerAiMemory: document.querySelector("#header-ai-memory"),
  headerAiMemoryValue: document.querySelector("#header-ai-memory-value"),
  headerAiMemoryDetail: document.querySelector("#header-ai-memory-detail"),
  headerKb: document.querySelector("#header-kb"),
  headerKbValue: document.querySelector("#header-kb-value"),
  headerKbDetail: document.querySelector("#header-kb-detail"),
  headerContextGraph: document.querySelector("#header-context-graph"),
  headerContextGraphValue: document.querySelector("#header-context-graph-value"),
  headerContextGraphDetail: document.querySelector("#header-context-graph-detail"),
  headerNeedfix: document.querySelector("#header-needfix"),
  headerNeedfixValue: document.querySelector("#header-needfix-value"),
  headerNeedfixDetail: document.querySelector("#header-needfix-detail"),
  headerRoadmap: document.querySelector("#header-roadmap"),
  headerRoadmapValue: document.querySelector("#header-roadmap-value"),
  headerRoadmapDetail: document.querySelector("#header-roadmap-detail"),
  headerPreflight: document.querySelector("#header-preflight"),
  headerPreflightValue: document.querySelector("#header-preflight-value"),
  headerPreflightDetail: document.querySelector("#header-preflight-detail"),
  headerHistory: document.querySelector("#header-history"),
  headerHistoryValue: document.querySelector("#header-history-value"),
  headerHistoryDetail: document.querySelector("#header-history-detail"),
  headerSkills: document.querySelector("#header-skills"),
  headerToolRecipes: document.querySelector("#header-tool-recipes"),
  headerSemanticEdit: document.querySelector("#header-semantic-edit-coverage"),
  codingFoundationDialog: document.querySelector("#coding-foundation-dialog"),
  codingFoundationDialogTitle: document.querySelector("#coding-foundation-dialog-title"),
  codingFoundationDialogSummary: document.querySelector("#coding-foundation-dialog-summary"),
  codingFoundationDialogBody: document.querySelector("#coding-foundation-dialog-body"),
  sourceAlert: document.querySelector("#source-alert"),
  sourceAlertTitle: document.querySelector("#source-alert-title"),
  sourceAlertMessage: document.querySelector("#source-alert-message"),
  reloadAlert: document.querySelector("#reload-alert"),
  reloadAlertTitle: document.querySelector("#reload-alert-title"),
  reloadAlertMessage: document.querySelector("#reload-alert-message"),
  offlineAlert: document.querySelector("#offline-alert"),
  offlineAlertTitle: document.querySelector("#offline-alert-title"),
  offlineAlertMessage: document.querySelector("#offline-alert-message"),
  offlineRetryButton: document.querySelector("#offline-retry-button"),
  uninitializedAlert: document.querySelector("#uninitialized-alert"),
  uninitializedAlertHeading: document.querySelector("#uninitialized-alert strong"),
  uninitializedAlertMessage: document.querySelector("#uninitialized-alert-message"),
  initializeButton: document.querySelector("#initialize-button"),
  ownerEscalationAlert: document.querySelector("#owner-escalation-alert"),
  identityAlert: document.querySelector("#identity-alert"),
  identityAlertTitle: document.querySelector("#identity-alert-title"),
  identityManagerCheck: document.querySelector("#identity-manager-check"),
  identityRouteCheck: document.querySelector("#identity-route-check"),
  identityCallbackCheck: document.querySelector("#identity-callback-check"),
  identityRoleBadge: document.querySelector("#identity-role-badge"),
  identityProviderBadge: document.querySelector("#identity-provider-badge"),
  identityInfo: document.querySelector("#identity-info"),
  waveMiniRoadmapContent: document.querySelector("#wave-mini-roadmap-content"),
  waveMiniRoadmap: document.querySelector("#wave-mini-roadmap-info"),
  identityWindowId: document.querySelector("#identity-window-id"),
  identityThreadId: document.querySelector("#identity-thread-id"),
  identitySessionId: document.querySelector("#identity-session-id"),
  identityRouteState: document.querySelector("#identity-route-state"),
  identityCallbackState: document.querySelector("#identity-callback-state"),
  identityRepoId: document.querySelector("#identity-repo-id"),
  identityDiagnostics: document.querySelector("#identity-diagnostics"),
  callbackObservability: document.querySelector("#callback-observability"),
  callbackBacklog: document.querySelector("#callback-backlog"),
  callbackDelivery: document.querySelector("#callback-delivery"),
  callbackRetries: document.querySelector("#callback-retries"),
  callbackDegraded: document.querySelector("#callback-degraded"),
  filteredCount: document.querySelector("#filtered-count"),
  statusFilters: document.querySelector("#status-filters"),
  taskSearch: document.querySelector("#task-search"),
  topicFilter: document.querySelector("#topic-filter"),
  runnerFilter: document.querySelector("#runner-filter"),
  sortOrder: document.querySelector("#sort-order"),
  tableBody: document.querySelector("#task-table-body"),
  tableEmpty: document.querySelector("#table-empty"),
  tableLoading: document.querySelector("#table-loading"),
  topicStats: document.querySelector("#topic-stats"),
  runnerStats: document.querySelector("#runner-stats"),
  kpiDashboard: document.querySelector("#kpi-dashboard"),
  planDag: document.querySelector("#plan-dag"),
  workforceList: document.querySelector("#workforce-list"),
  toolUseList: document.querySelector("#tool-use-list"),
  usageList: document.querySelector("#usage-list"),
  storageList: document.querySelector("#storage-list"),
  storageCleanupPreview: document.querySelector("#storage-cleanup-preview"),
  storageRegistrationPrune: document.querySelector("#storage-registration-prune"),
  terminalLogCleanupPreview: document.querySelector("#terminal-log-cleanup-preview"),
  taskCleanupPreview: document.querySelector("#task-cleanup-preview"),
  runtimeCleanupPreview: document.querySelector("#runtime-cleanup-preview"),
  systemLogList: document.querySelector("#system-log-list"),
  systemLogCopy: document.querySelector("#system-log-copy"),
  systemLogClear: document.querySelector("#system-log-clear"),
  systemLogCount: document.querySelector("#system-log-count"),
  lastSystemLog: document.querySelector("#last-system-log"),
  openSystemLog: document.querySelector("#open-system-log"),
  systemLogDialog: document.querySelector("#system-log-dialog"),
  openAiMemory: document.querySelector("#open-ai-memory"),
  aiMemoryDialog: document.querySelector("#ai-memory-dialog"),
  aiMemorySummary: document.querySelector("#ai-memory-summary"),
  aiMemorySearch: document.querySelector("#ai-memory-search"),
  aiMemoryList: document.querySelector("#ai-memory-list"),
  openSessions: document.querySelector("#open-sessions"),
  sessionsDialog: document.querySelector("#sessions-dialog"),
  sessionsSummary: document.querySelector("#sessions-summary"),
  sessionsSearch: document.querySelector("#sessions-search"),
  sessionsList: document.querySelector("#sessions-list"),
  openKb: document.querySelector("#open-kb"),
  openOperations: document.querySelector("#open-operations"),
  openHistory: document.querySelector("#open-history"),
  historyDialog: document.querySelector("#history-dialog"),
  historyBody: document.querySelector("#history-body"),
  historyPopulation: document.querySelector("#history-population"),
  openToolUse: document.querySelector("#open-tool-use"),
  operationsDialog: document.querySelector("#operations-dialog"),
  kbDialog: document.querySelector("#kb-dialog"),
  kbSummary: document.querySelector("#kb-summary"),
  kbSearch: document.querySelector("#kb-search"),
  kbList: document.querySelector("#kb-list"),
  openNeedfix: document.querySelector("#open-needfix"),
  needfixDialog: document.querySelector("#needfix-dialog"),
  needfixSummary: document.querySelector("#needfix-summary"),
  needfixCaptureForm: document.querySelector("#needfix-capture-form"),
  needfixTitle: document.querySelector("#needfix-title"),
  needfixKind: document.querySelector("#needfix-kind"),
  needfixSeverity: document.querySelector("#needfix-severity"),
  needfixDescription: document.querySelector("#needfix-description"),
  needfixScope: document.querySelector("#needfix-scope"),
  needfixTags: document.querySelector("#needfix-tags"),
  needfixSearch: document.querySelector("#needfix-search"),
  needfixStatusFilter: document.querySelector("#needfix-status-filter"),
  needfixKindFilter: document.querySelector("#needfix-kind-filter"),
  needfixSeverityFilter: document.querySelector("#needfix-severity-filter"),
  needfixSort: document.querySelector("#needfix-sort"),
  needfixIncludeArchived: document.querySelector("#needfix-include-archived"),
  needfixRefresh: document.querySelector("#needfix-refresh"),
  needfixList: document.querySelector("#needfix-list"),
  needfixDetailPanel: document.querySelector("#needfix-detail"),
  openRoadmap: document.querySelector("#open-roadmap"),
  roadmapDialog: document.querySelector("#roadmap-dialog"),
  roadmapSummary: document.querySelector("#roadmap-summary"),
  roadmapSearch: document.querySelector("#roadmap-search"),
  roadmapStatusFilter: document.querySelector("#roadmap-status-filter"),
  roadmapIncludeArchived: document.querySelector("#roadmap-include-archived"),
  roadmapRefresh: document.querySelector("#roadmap-refresh"),
  roadmapList: document.querySelector("#roadmap-list"),
  roadmapDetailPanel: document.querySelector("#roadmap-detail-panel"),
  headerMail: document.querySelector("#header-mail"),
  mailDialog: document.querySelector("#mail-dialog"),
  mailSummary: document.querySelector("#mail-summary"),
  mailListener: document.querySelector("#mail-listener"),
  mailIncludeArchived: document.querySelector("#mail-include-archived"),
  mailRefresh: document.querySelector("#mail-refresh"),
  mailInboxList: document.querySelector("#mail-inbox-list"),
  mailPeersList: document.querySelector("#mail-peers-list"),
  mailDetailPanel: document.querySelector("#mail-detail-panel"),
  mailDiscover: document.querySelector("#mail-discover"),
  mailFoundList: document.querySelector("#mail-found-list"),
  mailRequestsList: document.querySelector("#mail-requests-list"),
  mailPairAddress: document.querySelector("#mail-pair-address"),
  mailPairManual: document.querySelector("#mail-pair-manual"),
  mailPeersResult: document.querySelector("#mail-peers-result"),
  openSettings: document.querySelector("#open-settings"),
  settingsDialog: document.querySelector("#settings-dialog"),
  settingsSummary: document.querySelector("#settings-summary"),
  settingsList: document.querySelector("#settings-list"),
  returnList: document.querySelector("#return-list"),
  returnSearch: document.querySelector("#return-search"),
  returnTopic: document.querySelector("#return-topic"),
  returnRunner: document.querySelector("#return-runner"),
  returnPrevious: document.querySelector("#return-previous"),
  returnNext: document.querySelector("#return-next"),
  returnPage: document.querySelector("#return-page"),
  returnTab: document.querySelector("#tab-returns"),
  runList: document.querySelector("#run-list"),
  runTab: document.querySelector("#tab-runs"),
  warningList: document.querySelector("#warning-list"),
  warningTab: document.querySelector("#tab-warnings"),
  detailHeading: document.querySelector("#detail-heading"),
  detailStatus: document.querySelector("#detail-status"),
  detailLoading: document.querySelector("#detail-loading"),
  detailError: document.querySelector("#detail-error"),
  detailEmpty: document.querySelector("#detail-empty"),
  detailContent: document.querySelector("#detail-content"),
  detailObjective: document.querySelector("#detail-objective"),
  detailArchiveTask: document.querySelector("#detail-archive-task"),
  detailRestartTask: document.querySelector("#detail-restart-task"),
  detailRestoreTask: document.querySelector("#detail-restore-task"),
  detailMetadata: document.querySelector("#detail-metadata"),
  detailValidation: document.querySelector("#detail-validation"),
  detailResult: document.querySelector("#detail-result"),
  detailAiInfraBlock: document.querySelector("#detail-ai-infra-block"),
  detailAiInfra: document.querySelector("#detail-ai-infra"),
  detailEvidenceBlock: document.querySelector("#detail-evidence-block"),
  detailEvidence: document.querySelector("#detail-evidence"),
  detailWritesBlock: document.querySelector("#detail-writes-block"),
  detailWrites: document.querySelector("#detail-writes"),
  detailLiveOutputBlock: document.querySelector("#detail-live-output-block"),
  detailLiveOutputState: document.querySelector("#detail-live-output-state"),
  detailLiveOutputContainer: document.querySelector("#detail-live-output-container"),
  detailLiveOutputStderr: document.querySelector("#detail-live-output-stderr"),
  detailLiveOutputRaw: document.querySelector("#detail-live-output-raw"),
  detailLiveOutputRawContent: document.querySelector("#detail-live-output-raw-content"),
  toast: document.querySelector("#toast"),
  extensionVersion: document.querySelector("#extension-version"),
  mcpRuntimeVersion: document.querySelector("#mcp-runtime-version"),
  targetButtons: Array.from(document.querySelectorAll("[data-provider]")),
  managerChatSidebar: document.querySelector("#manager-chat-sidebar"),
  managerChatShell: document.querySelector("#dashboard-shell"),
  managerChatCollapse: document.querySelector("#manager-chat-collapse"),
  managerChatSummary: document.querySelector("#manager-chat-summary"),
  managerChatBackendSelect: document.querySelector("#manager-chat-backend"),
  managerChatModelInput: document.querySelector("#manager-chat-model"),
  managerChatReasoningSelect: document.querySelector("#manager-chat-reasoning"),
  managerChatRotate: document.querySelector("#manager-chat-rotate"),
  managerChatRotateForm: document.querySelector("#manager-chat-rotate-form"),
  managerChatRotateKeep: document.querySelector("#manager-chat-rotate-keep"),
  managerChatRotateDrop: document.querySelector("#manager-chat-rotate-drop"),
  managerChatRotateCancel: document.querySelector("#manager-chat-rotate-cancel"),
  managerChatRotateSubmit: document.querySelector("#manager-chat-rotate-submit"),
  managerChatClose: document.querySelector("#manager-chat-close"),
  managerChatStop: document.querySelector("#manager-chat-stop"),
  managerChatStatus: document.querySelector("#manager-chat-status"),
  managerChatStatusLabel: document.querySelector("#manager-chat-status-label"),
  managerChatSessionLine: document.querySelector("#manager-chat-session-line"),
  managerChatHairline: document.querySelector("#manager-chat-hairline"),
  managerChatContext: document.querySelector("#manager-chat-context"),
  managerChatBudget: document.querySelector("#manager-chat-budget"),
  managerChatSessionSelect: document.querySelector("#manager-chat-session"),
  managerChatRenameSession: document.querySelector("#manager-chat-rename-session"),
  managerChatDeleteSession: document.querySelector("#manager-chat-delete-session"),
  managerChatNewSession: document.querySelector("#manager-chat-new-session"),
  managerChatSessionId: document.querySelector("#manager-chat-session-id"),
  managerChatSessionBackend: document.querySelector("#manager-chat-session-backend"),
  managerChatTranscript: document.querySelector("#manager-chat-transcript"),
  managerChatLatest: document.querySelector("#manager-chat-latest"),
  managerChatAnnouncer: document.querySelector("#manager-chat-announcer"),
  managerChatNotice: document.querySelector("#manager-chat-notice"),
  managerChatMenu: document.querySelector("#manager-chat-menu"),
  managerChatProviderBanner: document.querySelector("#manager-chat-provider-banner"),
  managerChatStrip: document.querySelector("#manager-chat-strip"),
  managerChatStripPhase: document.querySelector("#manager-chat-strip-phase"),
  managerChatStripAge: document.querySelector("#manager-chat-strip-age"),
  managerChatStripQueued: document.querySelector("#manager-chat-strip-queued"),
  managerChatComposer: document.querySelector("#manager-chat-composer"),
  managerChatInput: document.querySelector("#manager-chat-input"),
  managerChatSend: document.querySelector("#manager-chat-send"),
  managerChatAttach: document.querySelector("#manager-chat-attach"),
  managerChatFile: document.querySelector("#manager-chat-file"),
  managerChatAttachments: document.querySelector("#manager-chat-attachments"),
};

function createElement(tag, className, text) {
  const element = document.createElement(tag);
  if (className) {
    element.className = className;
  }
  if (text !== undefined && text !== null) {
    element.textContent = String(text);
  }
  return element;
}

function asArray(value) {
  return Array.isArray(value) ? value : [];
}

function numberValue(value) {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : 0;
}

// "We did not measure this" is not "we measured zero", and the panel must not
// flatten the two. The payload already keeps them apart -- a metric arrives as
// a number, or as one of these sentinels, or not at all -- and an operator who
// reads "we never sampled the callback backlog" as "the backlog is 0" has been
// told the opposite of the truth. numberValue() coerces every one of those to
// 0, so anything that could be absent goes through isMeasured() first.
const NO_MEASUREMENT_STATES = new Set([
  "unknown",
  "no_sample",
  "not_available",
  "unavailable",
  "not_measured",
  "not_applicable",
]);

// A word, not a digit and not a bare dash: in a column of figures a dash still
// scans as a value, and this must never be mistaken for one.
const NO_MEASUREMENT_LABEL = "not measured";

function isMeasured(value) {
  if (value === null || value === undefined || value === "") return false;
  if (typeof value === "string" && NO_MEASUREMENT_STATES.has(value.trim().toLowerCase())) return false;
  return Number.isFinite(Number(value));
}

function measuredCount(value) {
  return isMeasured(value) ? formatCount(value) : NO_MEASUREMENT_LABEL;
}

// One argument on purpose: this exact declaration is the seam other extension
// tests extract verbatim from the shipped file, and history-charts.test.js
// evaluates everything from this line down to formatRelativeTime() on its own.
// So the compact helpers live BELOW this declaration rather than above it:
// hoisting makes the call work either way, but only this order keeps the
// extracted seam self-contained. Locale resolution stays internal, and
// formatCompactNumber() is the locale-taking helper a deterministic harness
// drives directly, so pinning a locale never changes this signature.
function formatCount(value) {
  return formatCompactNumber(value, compactLocale());
}

const COMPACT_COUNT_TIERS = [
  { limit: 1e12, suffix: "T" },
  { limit: 1e9, suffix: "B" },
  { limit: 1e6, suffix: "M" },
  { limit: 1e3, suffix: "k" },
];
const COMPACT_FULL_LIMIT = 1e5;

// Resolved through navigator so the decimal separator follows the reader's
// locale and tests can pin one deterministic locale instead of asserting
// against whatever locale the webview host happens to run.
function compactLocale() {
  return typeof navigator !== "undefined" && navigator.language ? navigator.language : undefined;
}

// From 100,000 up the compact tiers keep at least four significant digits
// (123.5k, 1.235M) within the six-character tile budget; smaller values print
// as full grouped integers, so two different integers never share a label.
function compactFractionDigits(mantissa) {
  const magnitude = Math.abs(mantissa);
  if (magnitude < 10) {
    return 3;
  }
  if (magnitude < 100) {
    return 2;
  }
  return 1;
}

function roundToDigits(value, digits) {
  const factor = 10 ** digits;
  const rounded = Math.round(Math.abs(value) * factor) / factor;
  return value < 0 ? -rounded : rounded;
}

function formatMantissa(value, digits, locale) {
  return new Intl.NumberFormat(locale, {
    minimumFractionDigits: 0,
    maximumFractionDigits: digits,
    useGrouping: false,
  }).format(value);
}

function formatCompactNumber(value, locale) {
  const amount = numberValue(value);
  const magnitude = Math.abs(amount);
  // Below 100,000 the whole grouped integer fits the tile and keeps every
  // integer distinct (2,058 / 11,280 / 99,999); only larger values go compact.
  if (Math.round(magnitude) < COMPACT_FULL_LIMIT) {
    return new Intl.NumberFormat(locale, { maximumFractionDigits: 0 }).format(amount);
  }
  let index = COMPACT_COUNT_TIERS.length - 1;
  while (index > 0 && magnitude >= COMPACT_COUNT_TIERS[index - 1].limit) {
    index -= 1;
  }
  // Rounding can carry the mantissa up to 1000; promote a tier instead so
  // 999999999 reads as 1B rather than a grouped 1,000M artifact.
  for (;;) {
    const tier = COMPACT_COUNT_TIERS[index];
    const mantissa = amount / tier.limit;
    const digits = compactFractionDigits(mantissa);
    const rounded = roundToDigits(mantissa, digits);
    if (Math.abs(rounded) >= 1000 && index > 0) {
      index -= 1;
      continue;
    }
    return `${formatMantissa(rounded, digits, locale)}${tier.suffix}`;
  }
}

// "access observed" was too short a label for a two-disjunct fact, and the
// row printed it next to a round-trip verdict that could say "unknown" in the
// same breath. Name which evidence made it true, and never let it read as a
// recent round trip: the access probe is not windowed.
function accessObservationLabel(worker) {
  const observation = worker.availability_observation;
  if (!observation) {
    return worker.availability_observed ? "access observed" : "access unverified";
  }
  if (!observation.observed) {
    return "access unverified";
  }
  if (observation.basis === "adapter_access_probe") {
    return "access probe ok";
  }
  if (observation.basis === "historical_quality_cards") {
    return `access from ${formatCount(observation.historical_quality_cards)} prior cards`;
  }
  return "access observed";
}

function formatMoney(value) {
  return new Intl.NumberFormat(undefined, {
    style: "currency",
    currency: "USD",
    minimumFractionDigits: 2,
    maximumFractionDigits: numberValue(value) < 1 ? 4 : 2,
  }).format(numberValue(value));
}

function formatRelativeTime(value) {
  if (!value) {
    return "Unknown";
  }
  const timestamp = new Date(value).getTime();
  if (!Number.isFinite(timestamp)) {
    return String(value);
  }
  const elapsed = Math.max(0, Date.now() - timestamp);
  const minutes = Math.floor(elapsed / 60000);
  if (minutes < 1) {
    return "Now";
  }
  if (minutes < 60) {
    return `${minutes}m ago`;
  }
  const hours = Math.floor(minutes / 60);
  if (hours < 48) {
    return `${hours}h ago`;
  }
  return `${Math.floor(hours / 24)}d ago`;
}

function flattenTasks(snapshot) {
  const byId = new Map();
  const groups = snapshot && snapshot.tasks ? snapshot.tasks : {};
  for (const status of ACTIVE_STATUSES) {
    for (const rawTask of asArray(groups[status])) {
      if (!rawTask || !rawTask.task_id) {
        continue;
      }
      const task = { ...rawTask, status: rawTask.status || status };
      byId.set(String(task.task_id), task);
    }
  }
  for (const status of ["blocked", "finished", "archived"]) {
    for (const rawTask of asArray(groups[status])) {
      if (!rawTask || !rawTask.task_id) {
        continue;
      }
      const task = { ...rawTask, status: rawTask.status || status };
      if (!byId.has(String(task.task_id))) {
        byId.set(String(task.task_id), task);
      }
    }
  }
  for (const stale of asArray(groups.stale)) {
    if (!stale || !stale.task_id) {
      continue;
    }
    const taskId = String(stale.task_id);
    const existing = byId.get(taskId) || { ...stale, task_id: taskId, status: "processing" };
    byId.set(taskId, { ...existing, ...stale, status: existing.status || "processing", stale: true });
  }
  return Array.from(byId.values());
}

function setConnection(mode, label) {
  elements.connectionState.classList.remove("is-live", "is-degraded", "is-offline");
  elements.connectionState.classList.add(`is-${mode}`);
  elements.connectionLabel.textContent = label;
}

// A header tile's status dot: ok | warn | error | neutral | loading. Always
// derived from the same fields the tile prints, so the dot and the text can
// never disagree, and never from anything the tile does not show.
function setTileHealth(card, health) {
  if (card && card.dataset) card.dataset.health = health;
}

// Over-cap Storage tile: flip an ok dot to warn so the existing warn rules paint
// dot, rule and ink together, name the state in text, and put the exact overage
// in the title; the title is cleared otherwise.
function applyStorageOverCap(card, storage) {
  if (!card) return;
  const retention = storage && storage.retention_preview && typeof storage.retention_preview === "object"
    ? storage.retention_preview
    : null;
  const over = retention ? numberValue(retention.over_limit_bytes) : 0;
  if (over > 0) {
    if (card.dataset && card.dataset.health === "ok") setTileHealth(card, "warn");
    elements.headerStorageFree.textContent += ` · over cap by ${formatBytes(over)}`;
    card.title = `Over the ${formatBytes(retention.max_bytes)} cap by ${formatBytes(over)}`;
  } else {
    card.removeAttribute("title");
  }
}

function renderSummary(snapshot) {
  const counts = snapshot.status_counts || {};
  for (const metric of ["active", "pending", "processing", "review", "blocked", "stale"]) {
    const target = document.querySelector(`#metric-${metric}`);
    target.textContent = formatCount(counts[metric]);
    target.title = String(numberValue(counts[metric]));
  }
  const outcomes = snapshot.outcome_counts || {};
  // Accepted/Rejected count distinct WORK cards (reviewer children excluded)
  // from work_card_outcomes; outcome_counts counts decision EVENTS across every
  // topic and is only the fallback when work_card_outcomes is absent. An
  // unmeasured work_card_outcomes (null counts) is unknown, shown as a dash.
  const workCardOutcomes = snapshot.work_card_outcomes && typeof snapshot.work_card_outcomes === "object"
    ? snapshot.work_card_outcomes
    : null;
  const outcomeSeries = (key) => (workCardOutcomes && workCardOutcomes[key] && typeof workCardOutcomes[key] === "object"
    ? workCardOutcomes[key]
    : {});
  const isKnownCount = (value) => typeof value === "number" && Number.isFinite(value) && value >= 0;
  const outcomeTitle = {
    archived: "cards archived (current card count)",
    superseded: "cards superseded by a newer card (current card count)",
    finished: "accepted cards not yet archived (kept as evidence; current card count)",
  };
  for (const metric of ["accepted", "rejected", "archived", "superseded", "finished"]) {
    const target = document.querySelector(`#metric-${metric}`);
    if (metric === "accepted" || metric === "rejected") {
      if (workCardOutcomes) {
        const cardCount = outcomeSeries("work_cards")[metric];
        if (isKnownCount(cardCount)) {
          const childCount = outcomeSeries("reviewer_children")[metric];
          const eventCount = outcomeSeries("work_card_events")[metric];
          target.textContent = formatCount(cardCount);
          target.title = `${numberValue(cardCount)} work cards ${metric} (distinct cards, reviewer children excluded). `
            + `Decision events: ${isKnownCount(eventCount) ? numberValue(eventCount) : "unknown"}; `
            + `reviewer-child cards ${metric}: ${isKnownCount(childCount) ? numberValue(childCount) : "unknown"}`;
        } else {
          target.textContent = "—";
          target.title = `Work-card ${metric} count unavailable: ${String(workCardOutcomes.reason || "unmeasured")}`;
        }
      } else {
        target.textContent = formatCount(outcomes[metric]);
        target.title = `${numberValue(outcomes[metric])} ${metric} decision events (all topics, reviewer children included; `
          + "a card decided repeatedly counts each time)";
      }
      continue;
    }
    target.textContent = formatCount(outcomes[metric]);
    target.title = `${numberValue(outcomes[metric])} ${outcomeTitle[metric]}`;
  }
  const totals = snapshot.cost_usage && snapshot.cost_usage.totals ? snapshot.cost_usage.totals : {};
  const syncedAgo = formatRelativeTime(snapshot.generated_at);
  elements.lastSync.textContent = syncedAgo === "Now" ? "Synced just now" : `Synced ${syncedAgo}`;
  // Unknown usage is a dash, never 0; a reported total_tokens of 0 is a real 0.
  const tokensKnown = totals.available !== false && isKnownCount(totals.total_tokens);
  const tokensMetric = document.querySelector("#metric-tokens");
  tokensMetric.textContent = tokensKnown ? formatCount(totals.total_tokens) : "—";
  tokensMetric.title = tokensKnown ? `${numberValue(totals.total_tokens)} tokens` : "Usage unknown: no token totals reported";
  const costMetric = document.querySelector("#metric-cost");
  const costKnown = totals.cost_known_records;
  const costUnknown = totals.cost_unknown_records;
  const costRecords = totals.records;
  const costCountsValid = [costKnown, costUnknown, costRecords].every(
    value => Number.isSafeInteger(value) && value >= 0,
  ) && Number.isSafeInteger(costKnown + costUnknown) && costKnown + costUnknown === costRecords;
  const costObserved = totals.available === true && costCountsValid && costKnown > 0
    && totals.cost_complete === (costUnknown === 0)
    && typeof totals.cost_usd === "number" && Number.isFinite(totals.cost_usd) && totals.cost_usd >= 0;
  costMetric.textContent = costObserved
    ? (costUnknown > 0 ? `Known ${formatMoney(totals.cost_usd)}` : formatMoney(totals.cost_usd))
    : "Cost unavailable";
  costMetric.title = costObserved
    ? `Known cost for ${costKnown} of ${costRecords} records${costUnknown > 0 ? `; ${costUnknown} records unpriced` : ""}`
    : "Cost unavailable";
  const storage = snapshot && snapshot.storage_usage && typeof snapshot.storage_usage === "object"
    ? snapshot.storage_usage
    : null;
  elements.headerStorageManaged.textContent = storage
    ? (storage.scan_status === "scanning" ? "Calculating" : formatBytes(storage.managed_total_bytes))
    : "Unavailable";
  elements.headerStorageFree.textContent = storage
    ? `Free ${formatBytes(storage.disk_free_bytes)}`
    : "Free —";
  setTileHealth(elements.headerStorage, !storage ? "neutral" : storage.scan_status === "scanning" ? "loading" : "ok");
  applyStorageOverCap(elements.headerStorage, storage);
  const sourceGraph = snapshot && snapshot.source_graph_telemetry
    && typeof snapshot.source_graph_telemetry === "object"
    ? snapshot.source_graph_telemetry
    : null;
  const sourceGraphHealth = snapshot && snapshot.source_graph_index_health
    && typeof snapshot.source_graph_index_health === "object"
    ? snapshot.source_graph_index_health
    : null;
  if (elements.headerSourceGraphRate && elements.headerSourceGraphDetail) {
    const gated = sourceGraph ? numberValue(sourceGraph.gated_tasks) : 0;
    const live = sourceGraph ? numberValue(sourceGraph.source_graph_live_tasks) : 0;
    const violations = sourceGraph ? numberValue(sourceGraph.policy_violations) : 0;
    elements.headerSourceGraphRate.textContent = gated ? `${numberValue(sourceGraph.live_rate).toFixed(1)}% live` : "No sample";
    const recommendation = sourceGraphHealth && sourceGraphHealth.recommendation_resolvability;
    const resolvability = recommendation && Number.isFinite(Number(recommendation.resolvability_ratio))
      ? `${(Number(recommendation.resolvability_ratio) * 100).toFixed(1)}% guidance`
      : "guidance unmeasured";
    elements.headerSourceGraphDetail.textContent = gated
      ? `${live}/${gated} live · ${resolvability}`
      : resolvability;
    // From the printed live/gated figures only; contract violations live in
    // the tooltip, and a red dot beside "100.0% live" would contradict the tile.
    setTileHealth(elements.headerSourceGraph, !gated ? "neutral" : live < gated ? "warn" : "ok");
    const quality = sourceGraphHealth && sourceGraphHealth.index_quality;
    const edgeRatio = quality && quality.edges && Number.isFinite(Number(quality.edges.resolved_ratio))
      ? `${(Number(quality.edges.resolved_ratio) * 100).toFixed(1)}% resolved edges`
      : "resolved edges unmeasured";
    elements.headerSourceGraph.title = sourceGraph
      ? `${numberValue(sourceGraph.source_graph_calls)} calls · ${numberValue(sourceGraph.source_graph_hit_count)} hits · ${numberValue(sourceGraph.source_graph_zero_hit_calls)} zero-hit · ${formatBytes(sourceGraph.source_graph_bytes)} measured return bytes · ${resolvability} · ${edgeRatio} · ${violations} MCP contract violations`
      : "Source Graph telemetry unavailable";
  }
  const contextTelemetry = snapshot && snapshot.project_context_telemetry
    && typeof snapshot.project_context_telemetry === "object"
    ? snapshot.project_context_telemetry
    : {};
  for (const [name, card, value, detail] of [
    ["session_current_state", elements.headerSessionManager, elements.headerSessionManagerValue, elements.headerSessionManagerDetail],
    ["ai_memory", elements.headerAiMemory, elements.headerAiMemoryValue, elements.headerAiMemoryDetail],
    ["kb", elements.headerKb, elements.headerKbValue, elements.headerKbDetail],
    ["context_graph", elements.headerContextGraph, elements.headerContextGraphValue, elements.headerContextGraphDetail],
  ]) {
    if (!value || !detail) continue;
    const telemetry = contextTelemetry[name] && typeof contextTelemetry[name] === "object"
      ? contextTelemetry[name]
      : null;
    const executed = telemetry ? numberValue(telemetry.executed_tasks) : 0;
    const hits = telemetry ? numberValue(telemetry.hit_count) : 0;
    const bytes = telemetry ? numberValue(telemetry.bytes) : 0;
    const degraded = telemetry ? numberValue(telemetry.degraded_tasks) : 0;
    const requested = telemetry ? numberValue(telemetry.requested_tasks) : 0;
    value.textContent = telemetry ? `${formatCount(executed)}/${formatCount(requested)} runs` : "No sample";
    detail.textContent = telemetry
      ? (name === "context_graph"
        ? `${formatCount(telemetry.events)} events · ${formatCount(telemetry.nodes)} nodes`
        : `${formatCount(hits)} matches · ${formatBytes(bytes)} returned`)
      : "No evidence";
    if (card) card.title = telemetry
      ? `${formatCount(requested)} requested · ${formatCount(executed)} executed · ${formatCount(hits)} context matches · ${formatBytes(bytes)} returned · ${degraded} degraded`
      : "Context telemetry unavailable";
    // "0/0 runs" is not a health signal, so it stays neutral rather than green.
    setTileHealth(card, !requested ? "neutral" : degraded || executed < requested ? "warn" : "ok");
  }
  const needfix = snapshot && snapshot.needfix && typeof snapshot.needfix === "object"
    ? snapshot.needfix
    : null;
  if (elements.headerNeedfixValue && elements.headerNeedfixDetail) {
    if (!needfix || needfix.available === false) {
      elements.headerNeedfixValue.textContent = "Unavailable";
      elements.headerNeedfixDetail.textContent = needfix && needfix.error ? String(needfix.error) : "No evidence";
    } else {
      elements.headerNeedfixValue.textContent = `${formatCount(needfix.open)} open`;
      elements.headerNeedfixDetail.textContent = `${formatCount(needfix.stored ?? needfix.total)} stored`;
    }
    setTileHealth(elements.headerNeedfix, !needfix ? "neutral" : needfix.available === false ? "error" : "ok");
    if (elements.headerNeedfix) {
      elements.headerNeedfix.title = needfix && needfix.available !== false
        ? `${numberValue(needfix.open)} open NeedFix entries · ${numberValue(needfix.stored ?? needfix.total)} stored`
        : `NeedFix unavailable: ${String((needfix && needfix.error) || "unknown")}`;
    }
  }
  const roadmap = snapshot && snapshot.roadmap && typeof snapshot.roadmap === "object"
    ? snapshot.roadmap
    : null;
  if (elements.headerRoadmapValue && elements.headerRoadmapDetail) {
    if (!roadmap || roadmap.available === false) {
      elements.headerRoadmapValue.textContent = "Unavailable";
      elements.headerRoadmapDetail.textContent = roadmap && roadmap.error ? String(roadmap.error) : "No evidence";
    } else {
      elements.headerRoadmapValue.textContent = `${formatCount(roadmap.active)} active`;
      elements.headerRoadmapDetail.textContent = `${formatCount(roadmap.total)} outcomes${roadmap.truncated ? " · partial" : ""}`;
    }
    setTileHealth(elements.headerRoadmap, !roadmap ? "neutral" : roadmap.available === false ? "error" : "ok");
    if (elements.headerRoadmap) {
      elements.headerRoadmap.title = roadmap && roadmap.available !== false
        ? `${numberValue(roadmap.active)} active Roadmap outcomes · ${numberValue(roadmap.total)} visible`
        : `Roadmap unavailable: ${String((roadmap && roadmap.error) || "unknown")}`;
    }
  }
  const preflight = snapshot && snapshot.environment_preflight
    && typeof snapshot.environment_preflight === "object"
    ? snapshot.environment_preflight
    : null;
  if (elements.headerPreflightValue && elements.headerPreflightDetail) {
    const errors = preflight ? asArray(preflight.errors) : [];
    const providers = preflight ? asArray(preflight.providers) : [];
    const readyProviders = providers.filter((item) => item && item.launchable).length;
    const providerSummary = preflight && preflight.provider_summary
      && typeof preflight.provider_summary === "object"
      ? preflight.provider_summary
      : {};
    const unavailableRoutes = asArray(providerSummary.unavailable_routes).length
      ? asArray(providerSummary.unavailable_routes)
      : providers.filter((item) => item && item.coverage_required !== false && !item.launchable);
    const excludedRoutes = asArray(providerSummary.excluded_routes);
    const eligibleRouteCount = Number.isFinite(Number(providerSummary.eligible_route_count))
      ? Number(providerSummary.eligible_route_count)
      : Math.max(0, providers.length - excludedRoutes.length);
    const coverageStatus = String(providerSummary.coverage_status || (
      readyProviders === 0 ? "blocked" : (readyProviders < providers.length ? "degraded" : "full")
    ));
    const broker = providers.find((item) => item && item.adapter_id === "vscode_lm") || null;
    const brokerModels = broker ? asArray(broker.observed_models) : [];
    elements.headerPreflightValue.textContent = preflight
      ? (!preflight.ok ? "Blocked" : (coverageStatus === "degraded" ? "Degraded" : "Ready"))
      : "Unavailable";
    setTileHealth(elements.headerPreflight, !preflight ? "neutral" : !preflight.ok ? "error" : coverageStatus === "degraded" ? "warn" : "ok");
    elements.headerPreflightDetail.textContent = preflight
      ? (brokerModels.length
        ? `${brokerModels.length} editor models · ${readyProviders}/${eligibleRouteCount} secure routes · ${unavailableRoutes.length} unavailable${excludedRoutes.length ? ` · ${excludedRoutes.length} platform/policy excluded` : ""}`
        : `${readyProviders}/${eligibleRouteCount} secure routes · ${unavailableRoutes.length} unavailable${excludedRoutes.length ? ` · ${excludedRoutes.length} platform/policy excluded` : ""}`)
      : "No evidence";
    if (elements.headerPreflight) {
      const unavailableDetail = unavailableRoutes
        .map((item) => `${String((item && item.adapter_id) || "unknown")}: ${String((item && item.reason) || "unavailable")}`)
        .join(" · ");
      const excludedDetail = excludedRoutes
        .map((item) => `${String((item && item.adapter_id) || "unknown")}: ${String((item && item.reason) || "excluded")}`)
        .join(" · ");
      elements.headerPreflight.title = preflight
        ? (errors.length
          ? errors.join(" · ")
          : (unavailableDetail
            ? `Usable with reduced route coverage · ${unavailableDetail}`
            : (broker && !broker.launchable
            ? `Core preflight passed; editor model broker ${broker.reason || "unavailable"}`
            : `Repository, policy, runtime and editor model broker preflight passed${excludedDetail ? ` · Optional routes excluded: ${excludedDetail}` : ""}`)))
        : "Unified preflight unavailable";
    }
  }
}

// A bounded summary arrives before the expensive full snapshot. It contains
// queue/storage fields plus deliberate empty placeholders for every rich
// observability section. Rendering it as a full snapshot made each 30-second
// refresh erase the last good Source Graph, context, NeedFix, Roadmap and
// preflight cards until the full read completed. Update only the fields that
// the summary actually owns; never replace the last full snapshot or task rows.
function renderSummaryProjection(snapshot) {
  const counts = snapshot && snapshot.status_counts ? snapshot.status_counts : {};
  for (const metric of ["active", "pending", "processing", "review", "blocked", "finished", "stale"]) {
    const target = document.querySelector(`#metric-${metric}`);
    target.textContent = formatCount(counts[metric]);
    target.title = String(numberValue(counts[metric]));
  }
  if (snapshot && snapshot.generated_at) {
    elements.lastSync.textContent = `Synced ${formatRelativeTime(snapshot.generated_at)}`;
  }
  const storage = snapshot && snapshot.storage_usage && typeof snapshot.storage_usage === "object"
    ? snapshot.storage_usage
    : null;
  if (storage) {
    elements.headerStorageManaged.textContent = storage.scan_status === "scanning"
      ? "Calculating"
      : formatBytes(storage.managed_total_bytes);
    elements.headerStorageFree.textContent = `Free ${formatBytes(storage.disk_free_bytes)}`;
    setTileHealth(elements.headerStorage, storage.scan_status === "scanning" ? "loading" : "ok");
    applyStorageOverCap(elements.headerStorage, storage);
  }
  // The summary deliberately omits history_series. Telling the History page
  // so is what keeps it saying "loading" instead of asserting an
  // unavailability that was never measured.
  applyHistorySnapshot(snapshot);
  renderHeaderSignals();
}

function renderSourceHealth(snapshot) {
  const errors = asArray(snapshot.errors);
  if (errors.length === 0) {
    elements.sourceAlert.hidden = true;
    setConnection("live", "Live");
    return;
  }
  elements.sourceAlert.hidden = false;
  elements.sourceAlertTitle.textContent = "Partial data";
  const sources = Array.from(new Set(errors.map((error) => error.source).filter(Boolean)));
  elements.sourceAlertMessage.textContent = `${errors.length} read source issue${errors.length === 1 ? "" : "s"}: ${sources.slice(0, 4).join(", ")}`;
  setConnection("degraded", "Degraded");
}

function setIdentityCheck(element, ready, label) {
  if (!element) return;
  element.classList.toggle("identity-check-ok", ready);
  element.classList.toggle("identity-check-warn", !ready);
  element.textContent = `${ready ? "✓" : "!"} ${label}`;
  element.setAttribute("aria-label", `${label}: ${ready ? "verified" : "attention required"}`);
}

// Owner escalation banner (read-only).
// NF-2026-02910: shown while the wake path is missing or a card has waited
// past the escalation threshold. Built from snapshot.callback_delivery (the
// dispatcher_health payload) with createElement/textContent only; an older
// server without the two fields shows nothing.
const OWNER_ESCALATION_LISTED_MAX = 5;

function ownerEscalationOldest(values) {
  let oldest = "";
  let oldestMs = Infinity;
  for (const value of values) {
    const text = String(value || "");
    const ms = text ? Date.parse(text) : NaN;
    if (Number.isFinite(ms) && ms < oldestMs) {
      oldest = text;
      oldestMs = ms;
    }
  }
  return oldest;
}

function renderOwnerEscalationBanner(snapshot) {
  const banner = elements.ownerEscalationAlert;
  if (!banner) return;
  const delivery = snapshot && snapshot.callback_delivery && typeof snapshot.callback_delivery === "object"
    ? snapshot.callback_delivery
    : {};
  const wake = delivery.wake_path && typeof delivery.wake_path === "object" ? delivery.wake_path : {};
  const escalations = asArray(delivery.owner_escalations)
    .filter((record) => record && typeof record === "object" && record.task_id);
  const wakeMissing = wake.state === "missing";
  if (!wakeMissing && !escalations.length) {
    banner.hidden = true;
    banner.replaceChildren();
    return;
  }
  const escalated = escalations.length + numberValue(delivery.owner_escalations_hidden);
  const parts = [];
  if (wakeMissing) {
    parts.push(`No live wake path: ${numberValue(wake.waiting_cards)} card(s) and ${numberValue(wake.waiting_callbacks)} callback(s) waiting`);
  }
  if (escalated) parts.push(`${escalated} card(s) waiting past the escalation threshold`);
  const oldest = ownerEscalationOldest([wake.oldest_waiting_at, ...escalations.map((record) => record.waiting_since)]);
  if (oldest) parts.push(`oldest waiting since ${oldest}`);
  const titles = new Map(asArray(state.tasks).map((task) => [String((task && task.task_id) || ""), String((task && task.title) || "").trim()]));
  const children = [
    createElement("strong", "", "Cards are waiting without a manager decision"),
    createElement("span", "owner-escalation-summary", parts.join(" · ")),
  ];
  if (escalations.length) {
    const list = createElement("ul", "owner-escalation-list");
    const listed = escalations.slice(0, OWNER_ESCALATION_LISTED_MAX);
    for (const record of listed) {
      const taskId = String(record.task_id);
      const since = record.waiting_since ? ` · waiting since ${String(record.waiting_since)}` : "";
      list.append(createElement("li", "owner-escalation-item", `${titles.get(taskId) || taskId} · ${String(record.state || "unknown")}${since}`));
    }
    if (escalated > listed.length) {
      list.append(createElement("li", "owner-escalation-item", `and ${escalated - listed.length} more`));
    }
    children.push(list);
  }
  banner.replaceChildren(...children);
  banner.hidden = false;
}
// End owner escalation banner.

function renderManagerIdentity(snapshot) {
  if (!elements.identityAlert) {
    return;
  }
  const identity = snapshot && typeof snapshot.manager_identity === "object" ? snapshot.manager_identity : null;
  if (!identity) {
    elements.identityAlert.hidden = true;
    return;
  }
  const role = String(identity.role || "unknown");
  const route = identity.manager_route && typeof identity.manager_route === "object" ? identity.manager_route : {};
  const chat = route.manager_chat && typeof route.manager_chat === "object" ? route.manager_chat : null;
  const chatSession = String((chat && chat.session_id) || "");
  const chatActive = /^mls-[0-9a-f]{32}$/i.test(chatSession);
  const isManager = role === "manager" && Boolean(chatActive || route.session_id || route.thread_id);
  const delivery = snapshot && typeof snapshot.callback_delivery === "object" ? snapshot.callback_delivery : {};
  const managerInboxReady = delivery.status === "manager_inbox" && delivery.healthy === true;
  const dispatcherReady = (
    delivery.dispatch_expected === true
    && delivery.healthy === true
    && delivery.dispatcher_running === true
    && delivery.registered === true
    && Boolean(delivery.repo_id)
    && delivery.repo_id === delivery.dispatcher_repo_id
  );
  const target = snapshot && snapshot.manager_identity_target && typeof snapshot.manager_identity_target === "object"
    ? snapshot.manager_identity_target
    : {};
  // NF-2026-02325: a live, claimed Claude Code session waits for callbacks itself.
  const claudeLaneReady = (
    target.selected_provider === "claude"
    && target.capability_state === "available"
    && target.callback_lane === "claude_callback_wait"
  );
  const callbackReady = chatActive || managerInboxReady || dispatcherReady || claudeLaneReady;
  const routeState = chatActive
    ? "ready"
    : String(target.capability_state || route.route_state || "unknown").toLowerCase();
  const routeReason = chatActive ? "" : String(target.reason || "");
  const routeReady = chatActive || ["available", "ready"].includes(routeState);
  const fullyReady = isManager && routeReady && callbackReady;
  elements.identityAlert.hidden = false;
  elements.identityAlert.classList.toggle("identity-ok", fullyReady);
  elements.identityAlert.classList.toggle("identity-warn", !fullyReady);
  elements.identityAlertTitle.textContent = fullyReady ? "Manager coordination" : "Manager coordination needs attention";
  setIdentityCheck(elements.identityManagerCheck, isManager, "Manager");
  setIdentityCheck(elements.identityRouteCheck, routeReady, "Route");
  setIdentityCheck(elements.identityCallbackCheck, callbackReady, "Callback");
  elements.identityRoleBadge.textContent = `role: ${role}`;
  // NF-2026-02325: the selected route names the provider; a Claude lane never says provider: codex.
  const targetProvider = String(target.selected_provider || "");
  const providerLabel = chatActive
    ? String(chat.backend_id || identity.provider || "manager_chat")
    : String(targetProvider || identity.provider || "unknown");
  elements.identityProviderBadge.textContent = `provider: ${providerLabel}`;
  const deliveryProblems = Array.isArray(delivery.problems) ? delivery.problems.filter(Boolean) : [];
  setIdentityDetailLabel(elements.identityWindowId, chatActive ? "Session" : "Window ID");
  setIdentityDetailLabel(elements.identityThreadId, chatActive ? "Model" : "Thread ID");
  setIdentityDetailLabel(elements.identitySessionId, chatActive ? "Backend" : "Session ID");
  elements.identityWindowId.textContent = chatActive
    ? chatSession
    : String(route.window_id || "Not available");
  elements.identityThreadId.textContent = chatActive
    ? String(chat.model || "Not available")
    : String(route.thread_id || "Not available");
  elements.identitySessionId.textContent = chatActive
    ? String(chat.backend_id || "manager_chat")
    : String(route.session_id || "Not available");
  elements.identityRouteState.textContent = routeState;
  elements.identityCallbackState.textContent = chatActive
    ? "manager_chat"
    : (claudeLaneReady ? "claude_callback_wait" : String(delivery.status || "unknown"));
  elements.identityRepoId.textContent = String(delivery.repo_id || identity.repo_id || "Not available");
  const diagnostics = [identity.reason, routeReason, ...deliveryProblems].filter((item) => item && !(chatActive && item === "codex_thread_id_not_observed"));
  elements.identityDiagnostics.textContent = diagnostics.length ? diagnostics.join(" · ") : "none";
}

function setIdentityDetailLabel(valueNode, label) {
  const term = valueNode && valueNode.previousElementSibling;
  if (term) term.textContent = label;
}

// ── wave-mini-roadmap-helpers-begin ─────────────────────────────────────────
// Pure, self-contained helpers for the identity-alert Wave Mini-Roadmap popup.
// No DOM, no storage, no vscode access: wave-mini-roadmap.test.js extracts this
// block verbatim and evaluates it in isolation to pin wave selection/counting.

// The dashboard server's current_wave projection is the only wave authority: the
// popup never ranks Roadmap outcomes by version itself. A ready projection names
// one exact wave id; anything else is a typed UNKNOWN with the server's reason.
const WAVE_SELECTION_REASONS = {
  truncated_roadmap: "Roadmap list is truncated; wave selection is incomplete",
  invalid_installed_version: "The installed AIWorkHub version is not verifiable",
  invalid_wave_version: "An active wave has no verifiable target version",
  no_active_wave: "No active wave with declared goals is available",
  ambiguous_active_wave: "Wave selection is ambiguous: several active waves share the highest target",
  missing_goal_data: "The current wave's goals are missing or malformed",
  malformed_roadmap_row: "A Roadmap row is malformed; wave selection is unavailable",
};

function waveCurrentReady(current) {
  return Boolean(current) && typeof current === "object" && current.state === "ready"
    && typeof current.wave_id === "string" && current.wave_id.trim() !== "";
}

function waveCurrentReason(current) {
  if (!current || typeof current !== "object") return "The server reported no current-wave projection";
  const reason = typeof current.selection_reason === "string" ? current.selection_reason.slice(0, 64) : "";
  const text = Object.prototype.hasOwnProperty.call(WAVE_SELECTION_REASONS, reason)
    ? WAVE_SELECTION_REASONS[reason]
    : "The server current-wave projection is not ready";
  return reason ? `${text} (${reason})` : text;
}

// List rows carrying the server-selected wave id exactly; more than one is ambiguous.
function waveCurrentEntries(current, entries) {
  if (!waveCurrentReady(current)) return [];
  return (Array.isArray(entries) ? entries : [])
    .filter((entry) => entry && typeof entry === "object" && entry.id === current.wave_id);
}

// Installed and target versions are separate server fields; neither is derived from the other.
function waveVersionText(value) {
  return typeof value === "string" && value.trim() !== "" ? value.trim().slice(0, 64) : "UNKNOWN";
}

const WAVE_COMPLETE_STATUSES = new Set(["finished", "accepted"]);
const WAVE_UNRESOLVED_STATUSES = new Set(["missing", "unknown"]);

function waveRowStatus(row) {
  return row && typeof row.status === "string" ? row.status.trim().toLowerCase() : "";
}

// Canonical joined status: finished covers completed/stale_already_done status
// or a done worker; blocked covers blocked*/deferred* workers.
function canonicalStatus(task) {
  if (String(task.archived_at || "").trim()) {
    return "archived";
  }
  const status = String(task.status || "").trim().toLowerCase();
  const worker = String(task.worker_status || "").trim().toLowerCase();
  if (["finished", "completed", "stale_already_done"].includes(status) || worker === "done") {
    return "finished";
  }
  if (status.startsWith("blocked") || worker.startsWith("blocked") || worker.startsWith("deferred")) {
    return "blocked";
  }
  if (["review", "ready_for_review", "codex_review", "awaiting_review"].includes(status) ||
      ["review", "ready_for_review", "codex_review", "awaiting_review"].includes(worker)) {
    return "review";
  }
  if (["processing", "in_progress"].includes(status) || ["claimed", "in_progress"].includes(worker)) {
    return "processing";
  }
  return "pending";
}

// provenance.wave_goals is [{id, label, task_ids}]; any other shape counts as absent.
function waveGoalsFromDetail(detail) {
  const provenance = detail && typeof detail.provenance === "object" ? detail.provenance : null;
  return provenance && Array.isArray(provenance.wave_goals) ? provenance.wave_goals : null;
}

function waveTaskRowsById(taskRows) {
  const byId = new Map();
  for (const row of Array.isArray(taskRows) ? taskRows : []) {
    if (!row || typeof row.task_id !== "string" || row.task_id === "") continue;
    const rows = byId.get(row.task_id);
    if (rows) rows.push(row);
    else byId.set(row.task_id, [row]);
  }
  return byId;
}

// Missing, duplicated, statusless, stale or unreadable rows are unresolved; a duplicate that also holds a blocked row is unresolved_blocked.
// An archived row is history, never completion, whatever status it kept.
function waveTaskEvidence(rowsById, taskId) {
  const rows = rowsById.get(taskId) || [];
  if (rows.length !== 1) {
    return rows.some((row) => canonicalStatus(row) === "blocked") ? "unresolved_blocked" : "unresolved";
  }
  const row = rows[0];
  const status = waveRowStatus(row);
  if (status === "" || WAVE_UNRESOLVED_STATUSES.has(status) || row.stale === true) return "unresolved";
  const canonical = canonicalStatus(row);
  if (canonical === "archived") return "open";
  if (WAVE_COMPLETE_STATUSES.has(status)) return "complete";
  if (canonical === "finished") return "complete";
  if (canonical === "blocked") return "blocked";
  return "open";
}

// Checked needs at least one task and every one complete. A known unfinished task keeps the box open even beside unresolved evidence, which stays flagged UNKNOWN.
function waveGoalState(goal, rowsById, duplicateId) {
  const source = goal && typeof goal === "object" ? goal : {};
  const label = typeof source.label === "string" ? source.label.trim() : "";
  const listed = Array.isArray(source.task_ids) ? source.task_ids : [];
  const taskIds = Array.from(new Set(listed.filter((id) => typeof id === "string" && id.trim() !== "")));
  let unresolved = Boolean(duplicateId) || label === ""
    || typeof source.id !== "string" || source.id.trim() === ""
    || taskIds.length === 0 || taskIds.length !== listed.length;
  let open = false;
  let blocked = false;
  for (const taskId of taskIds) {
    const evidence = waveTaskEvidence(rowsById, taskId);
    if (evidence === "unresolved" || evidence === "unresolved_blocked") unresolved = true;
    if (evidence !== "complete" && evidence !== "unresolved") open = true;
    if (evidence === "blocked" || evidence === "unresolved_blocked") blocked = true;
  }
  return {
    label: label || "Unlabelled goal",
    state: open ? "open" : unresolved ? "unknown" : "checked",
    unresolved,
    blocked,
  };
}

function waveGoalChecklist(goals, taskRows) {
  const rowsById = waveTaskRowsById(taskRows);
  const goalKey = (goal) => (goal && typeof goal.id === "string" ? goal.id.trim() : "");
  const idCounts = new Map();
  for (const goal of goals) idCounts.set(goalKey(goal), (idCounts.get(goalKey(goal)) || 0) + 1);
  const items = goals.map((goal) => waveGoalState(goal, rowsById, idCounts.get(goalKey(goal)) > 1));
  let blockedTasks = 0;
  for (const rows of rowsById.values()) {
    if (rows.some((row) => canonicalStatus(row) === "blocked")) blockedTasks += 1;
  }
  return { items, blockedTasks };
}

// The server projection holds the only goal verdict. The local join may keep a goal
// open or UNKNOWN and flag blockers, but never checks a goal the server did not.
// A goal missing on either side, or matched ambiguously by id, is UNKNOWN.
function waveServerGoalGate(goals, items, serverGoals) {
  const goalKey = (goal) => (goal && typeof goal.id === "string" ? goal.id.trim() : "");
  const byId = new Map();
  for (const goal of Array.isArray(serverGoals) ? serverGoals : []) {
    byId.set(goalKey(goal), (byId.get(goalKey(goal)) || []).concat([goal]));
  }
  const referenced = new Set();
  const gated = items.map((item, index) => {
    const id = goalKey(goals[index]);
    const match = id ? byId.get(id) || [] : [];
    if (id) referenced.add(id);
    if (match.length !== 1) return Object.assign({}, item, { state: "unknown", unresolved: true });
    if (match[0].state === "checked") return item;
    if (match[0].state === "open") return Object.assign({}, item, { state: "open" });
    return Object.assign({}, item, { state: "unknown", unresolved: true });
  });
  for (const [id, match] of byId) {
    if (referenced.has(id)) continue;
    for (const goal of match) {
      const label = goal && typeof goal.label === "string" && goal.label.trim() ? goal.label.trim() : "Unlabelled goal";
      gated.push({ label, state: "unknown", unresolved: true, blocked: false });
    }
  }
  return gated;
}

// build_snapshot() ships task rows for active statuses only; these reach the webview solely as exact status_counts totals.
const WAVE_ROWLESS_STATUSES = ["blocked", "superseded", "finished", "archived"];

// What a snapshot says about task state: a status fingerprint per task row it carries, plus the rowless status totals.
function waveTaskStates(snapshot, tasks) {
  const rows = new Map();
  for (const task of Array.isArray(tasks) ? tasks : []) {
    if (!task || task.task_id === undefined || task.task_id === null) continue;
    rows.set(String(task.task_id), `${task.status}|${task.worker_status}|${task.archived_at ? "archived" : ""}`);
  }
  const counts = snapshot && typeof snapshot.status_counts === "object" && snapshot.status_counts ? snapshot.status_counts : {};
  const totals = WAVE_ROWLESS_STATUSES
    .map((status) => `${status}=${Number.isFinite(counts[status]) ? counts[status] : "?"}`)
    .join("|");
  return { rows, totals };
}

// Task ids the server-selected wave depends on; null while no current wave is known.
function waveWatchedTaskIds(current, entries, detail) {
  if (!waveCurrentReady(current)) return null;
  const ids = new Set();
  const add = (list) => {
    for (const id of Array.isArray(list) ? list : []) {
      if (typeof id === "string") ids.add(id);
    }
  };
  for (const entry of waveCurrentEntries(current, entries)) add(entry.task_ids);
  for (const goal of Array.isArray(current.goals) ? current.goals : []) {
    add((goal && Array.isArray(goal.tasks) ? goal.tasks : []).map((task) => task && task.task_id));
  }
  if (detail && detail.id === current.wave_id) {
    add(detail.task_ids);
    for (const goal of waveGoalsFromDetail(detail) || []) add(goal && goal.task_ids);
  }
  return ids;
}

// Changed if a watched task's row moved, or a rowless status total moved (such a task leaves no row to compare).
function waveTaskStatesChanged(before, after, watched) {
  if (watched.size === 0) return false;
  if (before.totals !== after.totals) return true;
  for (const taskId of watched) {
    if (before.rows.get(taskId) !== after.rows.get(taskId)) return true;
  }
  return false;
}
// ── wave-mini-roadmap-helpers-end ───────────────────────────────────────────

function renderWaveMiniRoadmap(snapshot) {
  const content = elements.waveMiniRoadmapContent;
  if (!content) return;
  const roadmap = snapshot && snapshot.roadmap && typeof snapshot.roadmap === "object"
    ? snapshot.roadmap
    : null;
  if (!roadmap || roadmap.available === false) {
    renderWaveMiniRoadmapState(
      content,
      "UNKNOWN",
      roadmap && roadmap.error ? String(roadmap.error) : "Roadmap data unavailable",
    );
    return;
  }
  if (roadmap.truncated === true) {
    renderWaveMiniRoadmapState(
      content,
      "UNKNOWN",
      "Roadmap list is truncated; wave selection is incomplete",
    );
    return;
  }
  // Only the server's exact current_wave receipt selects the wave; the popup never ranks versions.
  const current = state.waveMiniRoadmapCurrent;
  if (!waveCurrentReady(current)) {
    renderWaveMiniRoadmapState(content, "UNKNOWN", waveCurrentReason(current));
    return;
  }
  const listed = waveCurrentEntries(current, state.waveMiniRoadmapEntries);
  if (listed.length > 1) {
    renderWaveMiniRoadmapState(content, "UNKNOWN", "The server-selected wave id matches more than one Roadmap row");
    return;
  }
  const detail = state.waveMiniRoadmapDetail && typeof state.waveMiniRoadmapDetail === "object"
    ? state.waveMiniRoadmapDetail
    : null;
  if (!detail || detail.id !== current.wave_id) {
    renderWaveMiniRoadmapState(
      content,
      "UNKNOWN",
      "Wave detail is unavailable for the server-selected wave; goal status is unavailable",
    );
    return;
  }
  const target = waveVersionText(current.target_milestone);
  if (target === "UNKNOWN" || waveVersionText(detail.milestone) !== target) {
    renderWaveMiniRoadmapState(content, "UNKNOWN", "Wave detail disagrees with the server's target version; evidence is stale");
    return;
  }
  const goals = waveGoalsFromDetail(detail);
  if (!goals || goals.length === 0) {
    renderWaveMiniRoadmapState(content, "UNKNOWN", "Wave goals are not recorded for the current wave");
    return;
  }
  const wave = Object.assign({}, listed[0] || {}, detail);
  const { items: joined, blockedTasks } = waveGoalChecklist(goals, detail.tasks);
  const items = waveServerGoalGate(goals, joined, current.goals);
  const done = items.filter((item) => item.state === "checked").length;
  const unknown = items.filter((item) => item.unresolved).length;
  const summary = [`${done}/${items.length} goal${items.length === 1 ? "" : "s"} done`];
  if (unknown) summary.push(`${unknown} UNKNOWN`);
  if (blockedTasks) summary.push(`${blockedTasks} blocked task${blockedTasks === 1 ? "" : "s"}`);
  const goalCap = 20;
  const list = createElement("div", "wave-mini-roadmap-goals");
  list.setAttribute("role", "group");
  list.setAttribute("aria-label", "Wave goals");
  for (const item of items.slice(0, goalCap)) list.appendChild(waveGoalRow(item));
  if (items.length > goalCap) {
    list.appendChild(createElement("div", "wave-mini-roadmap-more", `...${items.length - goalCap} more`));
  }
  // Installed runtime and wave target are separate facts; a passed target stays the target, marked overdue.
  const installed = `Installed ${waveVersionText(current.installed_version)}`;
  const overdue = current.overdue === true ? " (overdue)" : "";
  const versions = createElement("div", "wave-mini-roadmap-milestone");
  versions.title = `${installed} · Target ${target}${overdue}`;
  versions.append(
    createElement("span", "wave-mini-roadmap-installed", installed),
    createElement("span", "wave-mini-roadmap-separator", " · "),
    createElement("span", "wave-mini-roadmap-target", `Target ${target}`),
  );
  if (overdue) versions.appendChild(createElement("span", "wave-mini-roadmap-overdue", overdue));
  const fragment = document.createDocumentFragment();
  fragment.append(
    createElement("strong", "", "Wave mini-roadmap"),
    createElement("div", "wave-mini-roadmap-title", String(wave.title || wave.roadmap_id || wave.id || "Untitled wave")),
    versions,
    createElement("div", "wave-mini-roadmap-count", summary.join(" · ")),
    list,
  );
  content.replaceChildren(fragment);
}

function waveGoalRow(item) {
  const row = createElement("div", `wave-goal wave-goal-${item.state}`);
  row.setAttribute("role", "checkbox");
  row.setAttribute("aria-checked", item.state === "checked" ? "true" : item.state === "unknown" ? "mixed" : "false");
  row.setAttribute("aria-readonly", "true");
  const mark = createElement("span", "wave-goal-mark", item.state === "checked" ? "✓" : item.state === "unknown" ? "?" : "");
  mark.setAttribute("aria-hidden", "true");
  const truncated = item.label.length > 160;
  const label = createElement("span", "wave-goal-label", truncated ? `${item.label.slice(0, 159)}…` : item.label);
  if (truncated) label.title = item.label;
  row.append(mark, label);
  if (item.unresolved) row.appendChild(createElement("span", "wave-goal-flag", "UNKNOWN"));
  if (item.blocked) row.appendChild(createElement("span", "wave-goal-flag wave-goal-flag-blocked", "blocked"));
  return row;
}

function renderWaveMiniRoadmapState(content, headline, reason) {
  content.replaceChildren(
    createElement("strong", "", "Wave mini-roadmap"),
    createElement("div", "wave-mini-roadmap-unknown", headline),
    createElement("p", "wave-mini-roadmap-reason", String(reason || "")),
  );
}

function renderCallbackObservability(snapshot) {
  if (!elements.callbackObservability) return;
  const health = snapshot && typeof snapshot.callback_bridge_health === "object"
    ? snapshot.callback_bridge_health
    : {};
  const delivery = snapshot && typeof snapshot.callback_delivery === "object"
    ? snapshot.callback_delivery
    : {};
  const states = health.by_state && typeof health.by_state === "object" ? health.by_state : {};
  const backlog = Number.isFinite(Number(health.backlog_count))
    ? numberValue(health.backlog_count)
    : numberValue(states.pending) + numberValue(states.inflight);
  const lastDelivery = health.last_delivered_at || delivery.last_delivery_at || delivery.last_claude_delivery_at || "";
  const retries = numberValue(health.retry_count);
  const problems = asArray(delivery.problems).filter(Boolean);
  const deadLetters = numberValue(states.dead_letter);
  const currentDeliveryError = String(health.current_delivery_error || "");
  const degradedReason = currentDeliveryError || delivery.last_deferral_reason || problems.join(", ") || "none";
  const currentlyDegraded = Boolean(currentDeliveryError || delivery.last_deferral_reason || problems.length);
  elements.callbackBacklog.textContent = formatCount(backlog);
  elements.callbackBacklog.title = `pending=${numberValue(states.pending)}, inflight=${numberValue(states.inflight)}`;
  elements.callbackDelivery.textContent = lastDelivery ? formatRelativeTime(lastDelivery) : "Never";
  elements.callbackDelivery.title = lastDelivery || "No delivered callback recorded";
  elements.callbackRetries.textContent = formatCount(retries);
  elements.callbackRetries.title = `max attempts=${numberValue(health.max_attempts)}`;
  // Amber only when the number is actually bad; a zero stays plain ink.
  elements.callbackBacklog.classList.toggle("is-warn", backlog > 0);
  elements.callbackRetries.classList.toggle("is-warn", retries > 0);
  elements.callbackDegraded.textContent = currentlyDegraded
    ? degradedReason
    : deadLetters
      ? `Healthy · ${formatCount(deadLetters)} historical`
      : "Healthy";
  elements.callbackDegraded.title = currentlyDegraded
    ? degradedReason
    : deadLetters
      ? `${formatCount(deadLetters)} historical dead letters; latest terminal delivery recovered`
      : "No current callback delivery failure";
  elements.callbackObservability.classList.toggle("is-degraded", currentlyDegraded);
}

function replaceSelectOptions(select, values, allLabel, currentValue) {
  const fragment = document.createDocumentFragment();
  const allOption = document.createElement("option");
  allOption.value = "all";
  allOption.textContent = allLabel;
  fragment.appendChild(allOption);
  for (const value of values) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = value;
    fragment.appendChild(option);
  }
  select.replaceChildren(fragment);
  select.value = values.includes(currentValue) ? currentValue : "all";
}

function renderFilterOptions() {
  const topics = Array.from(new Set(state.tasks.map((task) => String(task.topic || "unknown")))).sort((a, b) => a.localeCompare(b));
  const runners = Array.from(new Set(state.tasks.map((task) => String(task.runner || "unassigned")))).sort((a, b) => a.localeCompare(b));
  replaceSelectOptions(elements.topicFilter, topics, "All topics", state.topic);
  replaceSelectOptions(elements.runnerFilter, runners, "All runners", state.runner);
  state.topic = elements.topicFilter.value;
  state.runner = elements.runnerFilter.value;
}

function filteredTasks() {
  const needle = state.search.trim().toLowerCase();
  const tasks = state.tasks.filter((task) => {
    if (state.status === "stale" && !task.stale) {
      return false;
    }
    if (state.status !== "all" && state.status !== "stale" && canonicalStatus(task) !== state.status) {
      return false;
    }
    if (state.topic !== "all" && String(task.topic || "unknown") !== state.topic) {
      return false;
    }
    if (state.runner !== "all" && String(task.runner || "unassigned") !== state.runner) {
      return false;
    }
    if (!needle) {
      return true;
    }
    const searchable = [task.task_id, task.topic, task.runner, task.claimed_by, task.objective, task.validation_status]
      .map((value) => String(value || "").toLowerCase())
      .join(" ");
    return searchable.includes(needle);
  });

  tasks.sort((left, right) => {
    if (state.sort === "task") {
      return String(left.task_id).localeCompare(String(right.task_id));
    }
    if (state.sort === "topic") {
      return String(left.topic || "").localeCompare(String(right.topic || "")) || String(left.task_id).localeCompare(String(right.task_id));
    }
    if (state.sort === "updated") {
      const leftTime = new Date(left.updated_at || left.last_activity_at || 0).getTime() || 0;
      const rightTime = new Date(right.updated_at || right.last_activity_at || 0).getTime() || 0;
      return rightTime - leftTime || String(left.task_id).localeCompare(String(right.task_id));
    }
    const leftOrder = STATUS_ORDER[canonicalStatus(left)] ?? 99;
    const rightOrder = STATUS_ORDER[canonicalStatus(right)] ?? 99;
    return leftOrder - rightOrder || Number(Boolean(right.stale)) - Number(Boolean(left.stale)) || String(left.task_id).localeCompare(String(right.task_id));
  });
  return tasks;
}

function statusBadge(status) {
  return createElement("span", `status-badge ${status}`, status);
}

function validationClass(value) {
  const normalized = String(value || "").toLowerCase();
  if (["pass", "passed", "ok", "success"].includes(normalized)) {
    return "pass";
  }
  if (["fail", "failed", "error", "blocked"].includes(normalized)) {
    return "fail";
  }
  return "";
}

// The row's second line: the card's human title when it carries one, else its
// objective. Worker cards open the objective with a fixed "WORKER: use only
// aiworkhub_worker_* tools..." contract line, identical on every card, so the
// first line that is not that preamble is what tells two rows apart. The full
// objective stays in the tooltip.
function taskSummaryLine(task) {
  const title = String(task.title || "").trim();
  if (title) return title;
  const objective = String(task.objective || "").trim();
  const lines = objective.split(/\n+/).map((line) => line.trim()).filter(Boolean);
  return lines.find((line) => !/^WORKER:/i.test(line)) || objective;
}

// ═══ TASK_ROW_SUBSTATE_BEGIN
// NF-2026-02604: what a PROCESSING row is doing right now. The server already
// merges liveness_state and validation_progress (the finalizer's own progress
// text, sub-stage included) into every task row; this turns them into one short
// badge. "lost" is the resting state of any exited process, not a live
// sub-state, so it adds no badge; an unrecognised state is shown verbatim,
// never guessed into "running". Text only -- every value lands in textContent.
const TASK_SUBSTATE_MAX_CHARS = 160;
const TASK_LIVENESS_BADGES = new Map([
  ["alive", ["worker running", "live"]],
  ["quiet", ["worker quiet", "live"]],
  ["unresponsive", ["worker unresponsive", "stale"]],
]);

function boundedSubstateText(value) {
  const text = String(value || "").replace(/\s+/g, " ").trim();
  return text.length > TASK_SUBSTATE_MAX_CHARS ? `${text.slice(0, TASK_SUBSTATE_MAX_CHARS - 1)}…` : text;
}

function taskLiveSubstate(task) {
  const liveness = boundedSubstateText(task && task.liveness_state).toLowerCase();
  const progress = boundedSubstateText(task && task.validation_progress);
  if (liveness === "finalizing" || (!liveness && progress)) {
    return { text: boundedSubstateText(progress ? `finalizing · ${progress}` : "finalizing"), tone: "live" };
  }
  if (!liveness || liveness === "lost") return null;
  const known = TASK_LIVENESS_BADGES.get(liveness);
  if (known) return { text: known[0], tone: known[1] };
  return { text: `worker ${liveness}`, tone: "" };
}

// The newer of the card's own update and the process's last observed activity:
// a card finalizing for an hour has an old updated_at and a fresh activity.
function taskActivityTimestamp(task) {
  let newest = null;
  let newestTime = -Infinity;
  for (const value of [task.updated_at, task.last_activity_at]) {
    if (!value) continue;
    const time = new Date(value).getTime();
    if (Number.isFinite(time) && time > newestTime) {
      newest = value;
      newestTime = time;
    }
  }
  return newest !== null ? newest : (task.updated_at || task.last_activity_at || null);
}

function renderTaskSignals(task) {
  const signalStack = createElement("div", "signal-stack");
  if (task.stale) {
    signalStack.appendChild(createElement("span", "signal-badge stale", "stale"));
  }
  const validation = String(task.validation_status || "").trim();
  if (validation && validation.toLowerCase() !== "unreported") {
    signalStack.appendChild(createElement("span", `signal-badge ${validationClass(validation)}`, validation));
  }
  const live = taskLiveSubstate(task);
  if (live) {
    const badge = createElement("span", `signal-badge substate ${live.tone}`.trim(), live.text);
    badge.title = live.text;
    signalStack.appendChild(badge);
  }
  if (!signalStack.childNodes.length) {
    signalStack.appendChild(createElement("span", "cell-secondary", "None"));
  }
  return signalStack;
}
// ═══ TASK_ROW_SUBSTATE_END

function renderTaskTable() {
  const tasks = filteredTasks();
  const fragment = document.createDocumentFragment();

  for (const task of tasks) {
    const row = document.createElement("tr");
    const taskId = String(task.task_id);
    // The whole row opens Details, so the whole row must select the task.
    row.dataset.taskId = taskId;
    if (taskId === state.selectedTaskId) {
      row.classList.add("is-selected");
    }

    const statusCell = document.createElement("td");
    statusCell.appendChild(statusBadge(canonicalStatus(task)));
    row.appendChild(statusCell);

    const taskCell = document.createElement("td");
    const taskButton = createElement("button", "task-link", taskId);
    taskButton.type = "button";
    taskButton.dataset.taskId = taskId;
    taskButton.title = taskId;
    taskCell.appendChild(taskButton);
    const summary = taskSummaryLine(task);
    if (summary) {
      const objective = createElement("span", "cell-secondary", summary);
      objective.title = String(task.objective || summary);
      taskCell.appendChild(objective);
    }
    row.appendChild(taskCell);

    const topicCell = document.createElement("td");
    const topic = createElement("span", "cell-primary", task.topic || "unknown");
    topic.title = topic.textContent;
    topicCell.appendChild(topic);
    row.appendChild(topicCell);

    const runnerCell = document.createElement("td");
    const runner = createElement("span", "cell-primary", task.runner || "unassigned");
    runner.title = runner.textContent;
    runnerCell.appendChild(runner);
    if (task.claimed_by && task.claimed_by !== task.runner) {
      runnerCell.appendChild(createElement("span", "cell-secondary", `claimed: ${task.claimed_by}`));
    }
    row.appendChild(runnerCell);

    const modelCell = document.createElement("td");
    const modelName = task.model || task.recommended_model || "";
    const model = createElement("span", modelName ? "cell-primary" : "cell-secondary", modelName || "unknown");
    model.title = modelName || "No model recorded";
    modelCell.appendChild(model);
    row.appendChild(modelCell);

    const effortCell = document.createElement("td");
    const effortName = typeof task.effort === "string" ? task.effort.trim() : "";
    const effort = createElement("span", effortName ? "cell-primary" : "cell-secondary", effortName || "—");
    const effortDetail = [
      task.effort_profile ? `profile ${task.effort_profile}` : "",
      task.effort_status ? `status ${task.effort_status}` : "",
    ].filter(Boolean).join(", ");
    effort.title = effortName
      ? effortDetail || effortName
      : "No reasoning effort recorded (editor bridge or older run)";
    effortCell.appendChild(effort);
    row.appendChild(effortCell);

    const activityAt = taskActivityTimestamp(task);
    const activityCell = createElement("td", "activity-cell", formatRelativeTime(activityAt));
    activityCell.title = String(activityAt || "Unknown");
    row.appendChild(activityCell);

    const signalCell = document.createElement("td");
    signalCell.appendChild(renderTaskSignals(task));
    row.appendChild(signalCell);
    fragment.appendChild(row);
  }

  elements.tableBody.replaceChildren(fragment);
  elements.tableLoading.hidden = true;
  elements.tableEmpty.hidden = tasks.length !== 0;
  elements.filteredCount.textContent = `${tasks.length} shown`;
}

function renderStats(target, values) {
  const rows = asArray(values);
  if (rows.length === 0) {
    target.replaceChildren(createElement("div", "panel-list-empty", "No active queue data"));
    return;
  }
  const maximum = Math.max(...rows.map((row) => numberValue(row.total)), 1);
  const fragment = document.createDocumentFragment();
  for (const item of rows.slice(0, 40)) {
    const row = createElement("div", "stat-row");
    const main = createElement("div", "stat-main");
    const labels = createElement("div", "stat-labels");
    const name = createElement("span", "stat-name", item.name || "unknown");
    name.title = name.textContent;
    const breakdown = createElement(
      "span",
      "stat-breakdown",
      `${numberValue(item.processing)} run | ${numberValue(item.review)} review | ${numberValue(item.blocked)} blocked`,
    );
    labels.append(name, breakdown);
    const track = createElement("div", "stat-track");
    const fill = createElement("span", "stat-fill");
    fill.style.width = `${Math.max(3, Math.round((numberValue(item.total) / maximum) * 100))}%`;
    track.appendChild(fill);
    main.append(labels, track);
    row.append(main, createElement("strong", "stat-total", numberValue(item.total)));
    fragment.appendChild(row);
  }
  target.replaceChildren(fragment);
}

function renderUsage(snapshot) {
  const costUsage = snapshot.cost_usage || {};
  const totals = costUsage.totals || {};
  const ledger = costUsage.ledger || {};
  const aggregates = ledger.aggregates || {};
  const byRunner = aggregates.by_runner && typeof aggregates.by_runner === "object"
    ? aggregates.by_runner
    : {};

  // Transcript counters are independent repository history, never task totals or prices.
  const fragment = document.createDocumentFragment();
  const transcript = ledger.claude_code_sessions;
  if (transcript && transcript.status === "measured" && transcript.source === "claude_code_transcripts"
      && transcript.totals && typeof transcript.totals === "object") {
    const section = createElement("div", "usage-transcript");
    section.appendChild(createElement("strong", "", "Claude Code transcript usage"));
    section.appendChild(createElement("div", "", "Repository history — unpriced; not task-attributed; excluded from canonical totals"));
    const validCount = (value) => typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
    for (const [label, bucket] of [["Main", transcript.totals.main], ["Subagents", transcript.totals.subagent]]) {
      const keys = ["api_calls", "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"];
      const measured = bucket && keys.every((key) => validCount(bucket[key]));
      section.appendChild(createElement("div", "", measured
        ? `${label}: ${formatCount(bucket.api_calls)} calls | ${formatCount(bucket.input_tokens)} input | ${formatCount(bucket.output_tokens)} output | ${formatCount(bucket.cache_read_input_tokens)} cache-read | ${formatCount(bucket.cache_creation_input_tokens)} cache-creation tokens`
        : `${label}: unavailable`));
    }
    const total = transcript.total_count;
    const returned = transcript.returned_count;
    const sessions = transcript.totals.sessions;
    const subagents = transcript.totals.subagent_transcripts;
    section.appendChild(createElement("div", "", validCount(sessions) && validCount(subagents)
      ? `${formatCount(sessions)} sessions | ${formatCount(subagents)} subagent transcripts`
      : "Session coverage unavailable"));
    section.appendChild(createElement("div", "", validCount(total) && validCount(returned) && typeof transcript.truncated === "boolean"
      ? `Session details: ${formatCount(Math.min(returned, total))} of ${formatCount(total)} — ${transcript.truncated ? "truncated" : "not truncated"}`
      : "Session detail coverage unavailable"));
    fragment.appendChild(section);
  }

  if (!totals.available) {
    fragment.appendChild(createElement("div", "panel-list-empty", "Canonical usage data unavailable"));
    elements.usageList.replaceChildren(fragment);
    return;
  }

  const overview = createElement("div", "usage-overview");
  const usageObserved = numberValue(totals.usage_observed_records) > 0;
  const costObserved = numberValue(totals.cost_known_records) > 0;
  const overviewValues = [
    ["Records", formatCount(totals.records)],
    ["Input", usageObserved ? formatCount(totals.input_tokens) : "Unavailable"],
    ["Output", usageObserved ? formatCount(totals.output_tokens) : "Unavailable"],
    ["Cost", costObserved ? formatMoney(totals.cost_usd) : "Unavailable"],
  ];
  for (const [label, value] of overviewValues) {
    const metric = createElement("div", "usage-metric");
    metric.title = `${label}: ${value}`;
    metric.append(createElement("span", "usage-label", label), createElement("strong", "", value));
    overview.appendChild(metric);
  }
  fragment.appendChild(overview);

  const rows = Object.entries(byRunner)
    .filter(([, value]) => value && typeof value === "object")
    .map(([name, value]) => ({ name, ...value }))
    .sort((left, right) => numberValue(right.total_tokens) - numberValue(left.total_tokens) || left.name.localeCompare(right.name));
  if (rows.length === 0) {
    fragment.appendChild(createElement("div", "panel-list-empty compact", "No usage recorded"));
    elements.usageList.replaceChildren(fragment);
    return;
  }

  const maximum = Math.max(...rows.map((row) => numberValue(row.total_tokens)), 1);
  for (const item of rows.slice(0, 40)) {
    const row = createElement("div", "stat-row usage-row");
    const itemUsageObserved = numberValue(item.usage_observed_records) > 0;
    const itemCostObserved = numberValue(item.cost_known_records) > 0;
    const itemCost = itemCostObserved ? formatMoney(item.cost_usd) : "cost unavailable";
    row.title = `${numberValue(item.records)} records, ${itemUsageObserved ? formatCount(item.total_tokens) : "usage unavailable"}, ${itemCost}`;
    const main = createElement("div", "stat-main");
    const labels = createElement("div", "stat-labels");
    const name = createElement("span", "stat-name", item.name || "unknown");
    name.title = name.textContent;
    const breakdown = createElement(
      "span",
      "stat-breakdown",
      itemUsageObserved ? `${formatCount(item.input_tokens)} in | ${formatCount(item.output_tokens)} out | ${itemCost}` : `usage unavailable | ${itemCost}`,
    );
    labels.append(name, breakdown);
    const track = createElement("div", "stat-track");
    const fill = createElement("span", "stat-fill usage-fill");
    fill.style.width = `${Math.max(3, Math.round((numberValue(item.total_tokens) / maximum) * 100))}%`;
    track.appendChild(fill);
    main.append(labels, track);
    row.append(main, createElement("strong", "stat-total", itemUsageObserved ? formatCount(item.total_tokens) : "N/A"));
    fragment.appendChild(row);
  }
  elements.usageList.replaceChildren(fragment);
}

// NF-2026-03396: real call outcomes. ``calls - failures`` of ``calls`` is the
// successful count; the gates' evidence counter (tool_success_counts) is NOT
// a call outcome and is not read here. ``unmeasured`` is the number of calls
// whose run carried no failure number: those are never presented as successful.
function toolCallOutcomeLabel(calls, failed, unmeasured) {
  const total = Math.max(0, numberValue(calls));
  const notMeasured = Math.min(total, Math.max(0, numberValue(unmeasured)));
  const measured = total - notMeasured;
  if (total > 0 && measured === 0) {
    return "failures not measured";
  }
  const failures = Math.min(measured, Math.max(0, numberValue(failed)));
  let label = `${measured - failures}/${measured} successful`;
  if (failures > 0) {
    label += ` · ${failures} failed`;
  }
  if (notMeasured > 0) {
    label += ` · ${notMeasured} calls not measured for failures`;
  }
  return label;
}

function renderToolUse(snapshot) {
  const telemetry = snapshot && snapshot.source_graph_telemetry
    && typeof snapshot.source_graph_telemetry === "object"
    ? snapshot.source_graph_telemetry
    : null;
  const observedToolCounts = telemetry && telemetry.tool_call_counts
    && typeof telemetry.tool_call_counts === "object"
    ? telemetry.tool_call_counts
    : {};
  const indexHealth = snapshot && snapshot.source_graph_index_health
    && typeof snapshot.source_graph_index_health === "object"
    ? snapshot.source_graph_index_health
    : {};
  const hasIndexHealth = Boolean(
    indexHealth.index_quality || indexHealth.recommendation_resolvability,
  );
  if (!telemetry || (
    !numberValue(telemetry.gated_tasks)
    && !Object.keys(observedToolCounts).length
    && !hasIndexHealth
  )) {
    elements.toolUseList.replaceChildren(
      createElement("div", "panel-list-empty", "No authenticated worker tool-use evidence yet"),
    );
    return;
  }

  const fragment = document.createDocumentFragment();
  const overview = createElement("div", "usage-overview tool-use-overview");
  const indexQuality = indexHealth.index_quality && typeof indexHealth.index_quality === "object"
    ? indexHealth.index_quality
    : {};
  const edgeQuality = indexQuality.edges && typeof indexQuality.edges === "object"
    ? indexQuality.edges
    : {};
  const artifactQuality = indexQuality.artifacts && typeof indexQuality.artifacts === "object"
    ? indexQuality.artifacts
    : {};
  const storageQuality = indexQuality.storage && typeof indexQuality.storage === "object"
    ? indexQuality.storage
    : {};
  const recommendation = indexHealth.recommendation_resolvability
    && typeof indexHealth.recommendation_resolvability === "object"
    ? indexHealth.recommendation_resolvability
    : {};
  const overviewValues = [
    ["Live", `${numberValue(telemetry.live_rate).toFixed(1)}%`],
    ["Live tasks", `${formatCount(telemetry.source_graph_live_tasks)}/${formatCount(telemetry.gated_tasks)}`],
    ["Injected only", formatCount(telemetry.source_graph_injected_only_tasks)],
    ["Missing/stale", formatCount(
      numberValue(telemetry.source_graph_missing_tasks)
      + numberValue(telemetry.source_graph_stale_or_cached_tasks),
    )],
    ["SG calls", formatCount(telemetry.source_graph_calls)],
    ["Entity hits", formatCount(telemetry.source_graph_hit_count)],
    ["Zero-hit calls", formatCount(telemetry.source_graph_zero_hit_calls)],
    ["Failed calls", formatCount(telemetry.source_graph_failed_calls)],
    ["SG bytes", formatBytes(telemetry.source_graph_bytes)],
    ["Mode attribution", `${formatCount(telemetry.source_graph_mode_attributed_calls)}/${formatCount(telemetry.source_graph_calls)}`],
    ["Distinct modes", formatCount(telemetry.source_graph_distinct_modes)],
    ["MCP violations", formatCount(telemetry.policy_violations)],
    ["Raw discovery denied", formatCount(telemetry.raw_discovery_denials)],
    ["Denial evidence", `${formatCount(telemetry.provider_denial_evidence_tasks)}/${formatCount(telemetry.gated_tasks)} tasks`],
    ["Tampered", formatCount(telemetry.tampered_ledger_tasks)],
    ["Receipt failures", formatCount(telemetry.receipt_conformance_failures)],
    ["Tool discipline", telemetry.tool_discipline_score_average == null
      ? "Unmeasured"
      : `${Number(telemetry.tool_discipline_score_average).toFixed(1)}/100`],
    ["Repeated queries", formatCount(telemetry.repeated_source_graph_queries)],
    ["Compact replay", `${formatCount(telemetry.compact_replay_receipts)} · ${formatBytes(telemetry.compact_replay_bytes_avoided)} avoided`],
    ["Guidance resolves", Number.isFinite(Number(recommendation.resolvability_ratio))
      ? `${(Number(recommendation.resolvability_ratio) * 100).toFixed(1)}%`
      : "Unmeasured"],
    ["Resolved edges", Number.isFinite(Number(edgeQuality.resolved_ratio))
      ? `${(Number(edgeQuality.resolved_ratio) * 100).toFixed(1)}%`
      : "Unmeasured"],
    ["Cross-language", formatCount(edgeQuality.cross_language)],
    ["Artifact entities", Number.isFinite(Number(artifactQuality.entity_share))
      ? `${(Number(artifactQuality.entity_share) * 100).toFixed(1)}%`
      : "Unmeasured"],
    ["Index DB", formatBytes(storageQuality.db_bytes)],
  ];
  for (const [label, value] of overviewValues) {
    const metric = createElement("div", "usage-metric");
    metric.append(createElement("span", "usage-label", label), createElement("strong", "", value));
    overview.appendChild(metric);
  }
  fragment.appendChild(overview);
  fragment.appendChild(createElement(
    "div",
    "telemetry-note",
    "Bytes are authenticated bounded tool return bytes. They are not inferred token or cost savings. Denial counts appear only when the provider emitted structured denial evidence.",
  ));
  fragment.appendChild(createElement(
    "div",
    "telemetry-note",
    "Guidance and index-quality values are generation-bound structural measurements. They do not claim provider-token savings or model correctness.",
  ));

  const toolCounts = observedToolCounts;
  const toolFailures = telemetry.tool_failure_counts && typeof telemetry.tool_failure_counts === "object"
    ? telemetry.tool_failure_counts
    : {};
  // A snapshot without the unmeasured map predates the failure field: every
  // call is then unmeasured, never zero failures.
  const toolUnmeasured = telemetry.tool_failure_unmeasured_calls
    && typeof telemetry.tool_failure_unmeasured_calls === "object"
    ? telemetry.tool_failure_unmeasured_calls
    : null;
  const toolBytes = telemetry.tool_bytes && typeof telemetry.tool_bytes === "object"
    ? telemetry.tool_bytes
    : {};
  const toolCache = telemetry.tool_cache_hits && typeof telemetry.tool_cache_hits === "object"
    ? telemetry.tool_cache_hits
    : {};
  const toolRows = Object.entries(toolCounts)
    .map(([name, calls]) => ({
      name,
      calls: numberValue(calls),
      failed: numberValue(toolFailures[name]),
      unmeasured: toolUnmeasured ? numberValue(toolUnmeasured[name]) : numberValue(calls),
      bytes: numberValue(toolBytes[name]),
      cache: numberValue(toolCache[name]),
    }))
    .sort((left, right) => right.calls - left.calls || left.name.localeCompare(right.name));
  if (toolRows.length) {
    fragment.appendChild(createElement("h3", "telemetry-section-title", "Authenticated MCP tools"));
    for (const item of toolRows) {
      const row = createElement("div", "stat-row tool-use-row");
      const main = createElement("div", "stat-main");
      const labels = createElement("div", "stat-labels");
      labels.append(
        createElement("span", "stat-name", item.name),
        createElement(
          "span",
          "stat-breakdown",
          `${toolCallOutcomeLabel(item.calls, item.failed, item.unmeasured)} · ${formatBytes(item.bytes)} · ${item.cache} cache`,
        ),
      );
      main.appendChild(labels);
      row.append(main, createElement("strong", "stat-total", formatCount(item.calls)));
      fragment.appendChild(row);
    }
  }

  const observedModeCounts = telemetry.source_graph_mode_counts
    && typeof telemetry.source_graph_mode_counts === "object"
    ? telemetry.source_graph_mode_counts
    : {};
  const coreModes = ["focus", "slice", "context", "calls", "trace", "impact", "testmap", "coverage", "bundle"];
  const extraModes = Object.keys(observedModeCounts)
    .filter((name) => !coreModes.includes(name) && numberValue(observedModeCounts[name]) > 0)
    .sort((left, right) => numberValue(observedModeCounts[right]) - numberValue(observedModeCounts[left]) || left.localeCompare(right));
  const modeCounts = [...coreModes, ...extraModes]
    .map((name) => ({ name, count: numberValue(observedModeCounts[name]) }));
  fragment.appendChild(createElement("h3", "telemetry-section-title", "Source Graph modes"));
  const modeGrid = createElement("div", "telemetry-mode-grid");
  for (const item of modeCounts) {
    const badge = createElement("span", `telemetry-mode-badge${item.count ? "" : " is-zero"}`);
    badge.append(createElement("span", "", item.name), createElement("strong", "", formatCount(item.count)));
    modeGrid.appendChild(badge);
  }
  fragment.appendChild(modeGrid);
  const attributedCalls = numberValue(telemetry.source_graph_mode_attributed_calls);
  const unattributedCalls = numberValue(telemetry.source_graph_mode_unattributed_calls);
  fragment.appendChild(createElement(
    "div",
    `telemetry-note${unattributedCalls ? " is-warning" : ""}`,
    unattributedCalls
      ? `${formatCount(attributedCalls)}/${formatCount(telemetry.source_graph_calls)} calls include authenticated mode metadata; ${formatCount(unattributedCalls)} older or unattributed calls remain visible without being guessed.`
      : `${formatCount(attributedCalls)} authenticated Source Graph calls include mode metadata.`,
  ));
  const modeSequence = Array.isArray(telemetry.source_graph_mode_sequence)
    ? telemetry.source_graph_mode_sequence.slice(-16)
    : [];
  if (modeSequence.length) {
    fragment.appendChild(createElement(
      "div",
      "telemetry-mode-sequence",
      `Recent mode path: ${modeSequence.join(" → ")}`,
    ));
  }

  const blockedReasons = telemetry.blocked_reason_counts
    && typeof telemetry.blocked_reason_counts === "object"
    ? Object.entries(telemetry.blocked_reason_counts)
      .map(([reason, count]) => ({ reason, count: numberValue(count) }))
      .filter((item) => item.count > 0)
      .sort((left, right) => right.count - left.count || left.reason.localeCompare(right.reason))
      .slice(0, 5)
    : [];
  for (const item of blockedReasons) {
    const row = createElement("div", "stat-row tool-use-row");
    const main = createElement("div", "stat-main");
    const labels = createElement("div", "stat-labels");
    labels.append(
      createElement("span", "stat-name", "Blocked tool-use gate"),
      createElement("span", "stat-breakdown", item.reason),
    );
    main.appendChild(labels);
    row.append(main, createElement("strong", "stat-total", formatCount(item.count)));
    fragment.appendChild(row);
  }

  const byAdapter = telemetry.by_adapter && typeof telemetry.by_adapter === "object"
    ? telemetry.by_adapter
    : {};
  const rows = Object.entries(byAdapter)
    .filter(([, value]) => value && typeof value === "object")
    .map(([name, value]) => ({ name, ...value }))
    .sort((left, right) => numberValue(right.gated_tasks) - numberValue(left.gated_tasks) || left.name.localeCompare(right.name));
  for (const item of rows) {
    const gated = numberValue(item.gated_tasks);
    const live = numberValue(item.live_tasks);
    const row = createElement("div", "stat-row tool-use-row");
    row.title = `${numberValue(item.source_graph_calls)} Source Graph calls · ${numberValue(item.source_graph_hit_count)} hits · ${numberValue(item.source_graph_zero_hit_calls)} zero-hit · ${numberValue(item.source_graph_failed_calls)} failed · ${numberValue(item.raw_discovery_denials)} raw discovery denials · ${numberValue(item.policy_violations)} MCP contract violations`;
    const main = createElement("div", "stat-main");
    const labels = createElement("div", "stat-labels");
    labels.append(
      createElement("span", "stat-name", item.name || "unknown"),
      createElement(
        "span",
        "stat-breakdown",
        `${live} live | ${numberValue(item.injected_only_tasks)} injected | ${numberValue(item.missing_or_stale_tasks)} missing/stale`,
      ),
    );
    const adapterModes = item.source_graph_mode_counts && typeof item.source_graph_mode_counts === "object"
      ? Object.entries(item.source_graph_mode_counts)
        .map(([mode, count]) => ({ mode, count: numberValue(count) }))
        .filter((entry) => entry.count > 0)
        .sort((left, right) => right.count - left.count || left.mode.localeCompare(right.mode))
        .slice(0, 6)
      : [];
    labels.append(createElement(
      "span",
      "stat-breakdown",
      adapterModes.length
        ? `modes: ${adapterModes.map((entry) => `${entry.mode} ${formatCount(entry.count)}`).join(" · ")}`
        : `${formatCount(item.source_graph_mode_unattributed_calls)} calls without mode metadata`,
    ));
    const track = createElement("div", "stat-track");
    const fill = createElement("span", "stat-fill");
    fill.style.width = `${gated ? Math.max(3, Math.round((live / gated) * 100)) : 0}%`;
    track.appendChild(fill);
    main.append(labels, track);
    row.append(main, createElement("strong", "stat-total", gated ? `${Math.round((live / gated) * 100)}%` : "0%"));
    fragment.appendChild(row);
  }
  elements.toolUseList.replaceChildren(fragment);
}

function kpiPercent(value) {
  return isMeasured(value) ? `${Number(value).toFixed(1)}%` : NO_MEASUREMENT_LABEL;
}

function kpiBarRow(label, value, maximum, tone = "neutral", detail = "", unit = "") {
  const safeValue = Math.max(0, numberValue(value));
  const safeMaximum = Math.max(0, numberValue(maximum));
  const row = createElement("div", "kpi-bar-row");
  const heading = createElement("div", "kpi-bar-heading");
  // The value carries the weight; whatever qualifies it sits beside it,
  // smaller and lighter, as its own element. Joining the two with a middle dot
  // made them look like one string and gave the qualifier equal billing.
  const figure = createElement("strong", "kpi-bar-value", detail || formatCount(safeValue));
  if (unit) {
    figure.append(createElement("span", "kpi-bar-unit", unit));
  }
  heading.append(createElement("span", "kpi-bar-label", label), figure);
  const track = createElement("div", "kpi-bar-track");
  const fill = createElement("span", `kpi-bar-fill ${tone}`);
  fill.style.width = `${safeMaximum ? Math.max(safeValue ? 2 : 0, Math.round((safeValue / safeMaximum) * 100)) : 0}%`;
  track.appendChild(fill);
  row.append(heading, track);
  return row;
}

function renderKpis(snapshot) {
  if (!elements.kpiDashboard) return;
  const kpis = snapshot && snapshot.kpi_analytics && typeof snapshot.kpi_analytics === "object"
    ? snapshot.kpi_analytics
    : null;
  if (!kpis || ![
    "aiworkhub.kpi.dashboard.v1",
    "aiworkhub.kpi.dashboard.v2",
    "aiworkhub.kpi.dashboard.v3",
    "aiworkhub.kpi.dashboard.v4",
  ].includes(kpis.schema_id)) {
    elements.kpiDashboard.replaceChildren(
      createElement("div", "panel-list-empty", "No KPI evidence in this snapshot"),
    );
    return;
  }

  const headline = kpis.headline && typeof kpis.headline === "object" ? kpis.headline : {};
  const windowInfo = kpis.window && typeof kpis.window === "object" ? kpis.window : {};
  const readEfficiency = snapshot && snapshot.read_efficiency_telemetry
    && typeof snapshot.read_efficiency_telemetry === "object"
    ? snapshot.read_efficiency_telemetry
    : null;
  const readObservedTasks = readEfficiency ? numberValue(readEfficiency.observed_tasks) : 0;
  const readEvidenceTasks = readEfficiency ? numberValue(readEfficiency.evidence_observed_tasks) : 0;
  const readEvidenceRate = readObservedTasks
    ? (readEvidenceTasks / readObservedTasks) * 100
    : null;
  const contextDirection = String(headline.context_delivery_direction || "unmeasured");
  const contextDeltaCard = contextDirection === "expanded"
    ? [
      "Delivery overhead",
      kpiPercent(headline.context_expansion_rate),
      `${measuredCount(headline.estimated_context_bytes_added)} estimated bytes added`,
      "bad",
    ]
    : contextDirection === "compressed"
      ? [
        "Delivery reduction",
        kpiPercent(headline.context_compression_rate),
        `${measuredCount(headline.estimated_context_bytes_avoided)} estimated bytes avoided`,
        "accent",
      ]
      : contextDirection === "unchanged"
        ? ["Context delivery", "0.0%", "declared bytes unchanged", "neutral"]
        : ["Context delivery", "—", "no comparable byte evidence", "neutral"];
  const recognizedReads = readEfficiency ? numberValue(readEfficiency.total_reads) : 0;
  const semanticEdit = kpis.semantic_edit && typeof kpis.semantic_edit === "object"
    ? kpis.semantic_edit
    : null;
  const semanticObservedRuns = semanticEdit
    ? numberValue(semanticEdit.evidence_observed_runs)
    : 0;
  const fragment = document.createDocumentFragment();
  const header = createElement("div", "kpi-heading");
  const headingText = createElement("div");
  headingText.append(
    createElement("h3", "kpi-title", "Effectiveness (bounded process evidence)"),
    createElement(
      "p",
      "kpi-subtitle",
      `${windowInfo.label || "bounded process window"} · ${formatCount(windowInfo.observed_runs)} observed${windowInfo.truncated ? " · truncated" : ""}`,
    ),
  );
  header.appendChild(headingText);
  fragment.appendChild(header);

  const cards = createElement("div", "kpi-grid");
  const skills = snapshot && snapshot.skills && typeof snapshot.skills === "object" ? snapshot.skills : {};
  const skillSelection = skills.selection && typeof skills.selection === "object" ? skills.selection : {};
  const skillInvocation = skills.invocation && typeof skills.invocation === "object" ? skills.invocation : {};
  const skillOutcome = skills.outcome && typeof skills.outcome === "object" ? skills.outcome : {};
  const skillLifecycle = skills.lifecycle && typeof skills.lifecycle === "object" ? skills.lifecycle : {};
  const skillSelections = numberValue(skillSelection.count === "unknown" ? skillSelection.returned_count : skillSelection.count);
  const skillInvocations = numberValue(skillInvocation.count === "unknown" ? skillInvocation.returned_count : skillInvocation.count);
  const skillOutcomes = numberValue(skillOutcome.count === "unknown" ? skillOutcome.returned_count : skillOutcome.count);
  const skillSample = skillInvocation.state === "measured" && skillInvocations > 0;
  // The lifecycle breakdown is shown only when the backend counted it. When
  // skills.lifecycle is absent (list truncated) no zeros are printed; the
  // skill count stands in for it, and the part is left out when even that is
  // not a number.
  const skillLifecyclePresent = Boolean(skills.lifecycle && typeof skills.lifecycle === "object");
  const skillLifecycleDetail = skillLifecyclePresent
    ? `${formatCount(skillLifecycle.proposed)} proposed · ${formatCount(skillLifecycle.active)} active · ${formatCount(skillLifecycle.retired)} retired`
    : (typeof skills.count === "number" && Number.isFinite(skills.count) ? `${formatCount(skills.count)} skills` : "");
  const skillDetailPrefix = skillLifecycleDetail ? `${skillLifecycleDetail} · ` : "";
  const cardValues = [
    ["Manager acceptance rate", kpiPercent(headline.manager_acceptance_rate), `${measuredCount(headline.accepted_decisions)}/${measuredCount(headline.manager_decisions)} all-time explicit manager decisions accepted`, "good"],
    ["Actionable passed review", kpiPercent(headline.actionable_review_ready_rate), `${measuredCount(headline.actionable_review_ready_runs)}/${measuredCount(headline.actionable_terminal_runs)} worker runs passed review (accepted or review ready) in ${windowInfo.label || "bounded process window"}, reviewer runs not counted`, "good"],
    ["Validation failure (recent window)", kpiPercent(headline.validation_failed_rate), `${measuredCount(headline.actionable_validation_failed_runs)}/${measuredCount(headline.actionable_terminal_runs)} worker runs failed validation in ${windowInfo.label || "bounded process window"}`, numberValue(headline.actionable_validation_failed_runs) ? "bad" : "good"],
    ["Callback delivery / backlog", kpiPercent(headline.callback_delivery_rate), `${measuredCount(headline.callback_backlog)} current backlog · ${measuredCount(headline.callback_dead_letters)} dead letters`, numberValue(headline.callback_dead_letters) ? "bad" : "good"],
    ["Skill lifecycle", skillSample ? formatCount(skillInvocations) : "No sample", skillSample ? `${skillDetailPrefix}${formatCount(skillSelections)} selections · ${formatCount(skillInvocations)} invocations · ${formatCount(skillOutcomes)} outcomes` : `${skillDetailPrefix}${formatCount(skillSelections)} selections · no invocation evidence; efficacy unavailable`, skillSample ? "accent" : "neutral"],
    ["Source Graph live", kpiPercent(headline.source_graph_live_rate), "authenticated live-task rate", "accent"],
    ["SG call success", kpiPercent(headline.source_graph_useful_call_rate), "calls without a recorded failure", "accent"],
    ["SG workflow stages", kpiPercent(headline.source_graph_stage_attribution_rate), "calls carrying authenticated workflow-stage metadata", "accent"],
    ["SG call gap p95", headline.source_graph_call_gap_p95_seconds == null ? "—" : formatDuration(numberValue(headline.source_graph_call_gap_p95_seconds) * 1000), "time between authenticated Source Graph calls", "accent"],
    ["SG long gaps", measuredCount(headline.source_graph_long_call_gap_count), `${kpiPercent(headline.source_graph_long_call_gap_rate)} at or above the informational threshold`, numberValue(headline.source_graph_long_call_gap_count) ? "bad" : "good"],
    ["SG evidence rows", formatCount(numberValue(headline.source_graph_entity_rows) + numberValue(headline.source_graph_edge_rows) + numberValue(headline.source_graph_file_rows)), `${measuredCount(headline.source_graph_entity_rows)} entities · ${measuredCount(headline.source_graph_edge_rows)} edges · ${measuredCount(headline.source_graph_file_rows)} files`, "accent"],
    ["Read trace coverage", kpiPercent(readEvidenceRate), `${formatCount(readEvidenceTasks)}/${formatCount(readObservedTasks)} current tasks · ${formatCount(readEfficiency ? readEfficiency.legacy_evidence_tasks : 0)} legacy excluded`, "accent"],
    ["Bounded file reads", recognizedReads ? kpiPercent(readEfficiency.bounded_read_rate) : "—", `${formatCount(readEfficiency ? readEfficiency.bounded_reads : 0)}/${formatCount(recognizedReads)} recognized reads`, "accent"],
    ["Exact rereads", readEfficiency ? formatCount(readEfficiency.exact_rereads) : "—", `${formatBytes(readEfficiency ? readEfficiency.exact_reread_bytes : 0)} observed redundant bytes`, numberValue(readEfficiency && readEfficiency.exact_rereads) ? "bad" : "good"],
    [
      "Focused edits",
      semanticObservedRuns ? formatCount(semanticObservedRuns) : "—",
      semanticObservedRuns
        ? `${formatCount(semanticEdit.range_count)} ranges · ${formatCount(semanticEdit.file_count)} files`
        : "no authenticated semantic-edit receipts",
      semanticObservedRuns ? "good" : "neutral",
    ],
    [
      "Replacement / file bytes",
      semanticEdit && semanticEdit.replacement_to_file_byte_rate != null
        ? kpiPercent(semanticEdit.replacement_to_file_byte_rate)
        : "—",
      semanticObservedRuns
        ? `${formatBytes(semanticEdit.replacement_bytes)} replacements vs ${formatBytes(semanticEdit.file_bytes)} source files`
        : "structural byte evidence only",
      "accent",
    ],
    contextDeltaCard,
    ["Optional suppression", headline.optimization_reduction_rate == null ? "—" : kpiPercent(headline.optimization_reduction_rate), `${measuredCount(headline.optimization_bytes_removed)} section bytes removed`, "accent"],
    ["Envelope overhead", headline.envelope_overhead_rate == null ? "—" : kpiPercent(headline.envelope_overhead_rate), `${measuredCount(headline.envelope_bytes_added)} serialization bytes added`, numberValue(headline.envelope_bytes_added) ? "neutral" : "good"],
    ["Provider cache hit", kpiPercent(headline.provider_cache_hit_rate), `${measuredCount(headline.provider_measured_tasks)} provider-measured tasks`, "accent"],
    ["Cost / review-ready", headline.cost_per_review_ready_usd == null ? "—" : formatMoney(headline.cost_per_review_ready_usd), "provider-reported cost only", "neutral"],
    ["Observed cost", formatMoney(headline.cost_usd || 0), `${measuredCount(headline.total_tokens)} recorded tokens`, "neutral"],
  ];
  // A cell with no measurement is styled as prose, not as a figure, so it
  // cannot be scanned as a number in a column of numbers.
  const UNMEASURED_VALUES = new Set([NO_MEASUREMENT_LABEL, "No sample"]);
  for (const [label, value, detail, tone] of cardValues) {
    const unmeasured = UNMEASURED_VALUES.has(value);
    const card = createElement("div", `kpi-card ${tone}${unmeasured ? " is-unmeasured" : ""}`);
    const figure = createElement("strong", "kpi-card-value", value);
    if (unmeasured) {
      figure.setAttribute("title", "No measurement in this window — this is not a value of zero");
    }
    card.append(
      createElement("span", "kpi-card-label", label),
      figure,
      createElement("span", "kpi-card-detail", detail),
    );
    cards.appendChild(card);
  }
  fragment.appendChild(cards);

  const chartGrid = createElement("div", "kpi-chart-grid");
  // The canonical daily terminal order is emitted by the backend KPI
  // payload (dashboard_kpis.DAILY_STATE_ORDER) so the Webview never keeps
  // an independent copy of it that could drift out of sync.
  const DAILY_STATE_ORDER = asArray(kpis.daily_state_order).map((name) => String(name));
  const MIN_SEGMENT_SHARE = 0.03;
  const humanizeState = (name) => String(name || "unknown").replaceAll("_", " ");
  // Ordinal (code-point) comparison, not localeCompare/Intl.Collator, so
  // unknown-state ordering is identical regardless of the Webview host's
  // configured locale.
  const byCodePoint = (left, right) => (left < right ? -1 : left > right ? 1 : 0);

  // Outcome colour slots: fixed, keyed by the STATE, and ordered.
  //
  // The previous chart derived each hue from the state's position in the list
  // with a golden-angle formula. That painted review_ready -- the successful
  // outcome, 58.7% of all terminal runs -- pure red, and painted
  // validation_failed and scope_rejected green. The two signals that matter
  // most were exactly inverted, and the generated set failed the palette
  // validator's lightness band on 4 of its 9 slots.
  //
  // Colour now follows the entity and never its rank. The slot ORDER is also
  // declared here rather than taken from the payload, because the order decides
  // which fills end up touching inside a stacked column, and those touching
  // pairs are what the palette was validated on.
  //
  // This is not a second copy of the backend's daily terminal order: it never
  // decides which states exist, which render, or in what order a payload lists
  // them. A state the backend adds later still renders, still carries its own
  // tooltip and its own accessible label, and folds into a failure or neutral
  // slot instead of being dropped or handed an invented hue.
  //
  // How the resolution is spent. review_ready is the largest slice (58.7%) and
  // the least informative -- it is the baseline, what happens when nothing goes
  // wrong. The 41.3% that did not land is the whole signal, and a rare failure
  // mode is rare, not unimportant: seven of them sit at or under 0.5% and each
  // one names a different thing for the operator to go and fix. So success
  // takes ONE colour and is never subdivided, and no resolution is spent
  // subdividing it.
  //
  // A stacked column cannot carry the failure taxonomy, and that is measured,
  // not assumed: severity here is ordinal, so it is one hue in lightness
  // steps, and the ordinal gate (adjacent dL >= 0.06, light end >= 2:1 on the
  // panel surface) admits exactly THREE steps -- a four-step ramp fails the dL
  // floor in both light and dark. Nine failure modes will not fit in three
  // fills at any lightness.
  //
  // The answer is not to merge them into an anonymous "other". It is that the
  // failure taxonomy gets its own composition: the "Failure modes" panel below
  // ranks every failure mode individually, uncapped, one row each, so a
  // six-event mode gets the same row as a sixteen-hundred-event one. This
  // stack is the TREND; that panel is the taxonomy. And the legend here names
  // every state individually too, so a mode that shares a lightness step with
  // another is never anonymous -- it shares a band, not an identity.
  const OUTCOME_SLOTS = [
    ["review_ready", "Review ready", ["review_ready"]],
    ["decided", "Cancelled or rejected", ["cancelled", "scope_rejected"]],
    ["validation_failed", "Validation failed", ["validation_failed"]],
    ["worker_failed", "Worker failed", ["worker_failed"]],
    ["run_failed", "Run failures", [
      "launch_failed", "timed_out", "exited", "finalize_failed",
      "liveness_lost", "output_budget_exceeded", "token_budget_exceeded",
    ]],
    ["blocked", "Blocked", ["blocked"]],
    ["other", "Other outcomes", []],
  ];
  // Slots whose members are failures. Used to keep the failure side of the
  // panel unfolded and uncapped wherever a chart form can carry it.
  const FAILURE_SLOTS = new Set(["validation_failed", "worker_failed", "run_failed"]);
  const SLOT_RANK = new Map(OUTCOME_SLOTS.map(([slot], index) => [slot, index]));
  const SLOT_OF_STATE = new Map();
  for (const [slot, , states] of OUTCOME_SLOTS) {
    for (const state of states) {
      SLOT_OF_STATE.set(state, slot);
    }
  }
  // An unrecognised state counts as a failure only when it says so in the
  // naming convention the backend already uses for every failure it emits
  // (`*_failed`). Anything else takes the neutral slot rather than being
  // guessed into a red one -- a wrong alarm is worse than an honest "other".
  // accepted and rejected are terminal states the backend now publishes in
  // the daily order. They are folded into existing series on purpose rather
  // than given a slot of their own: an accepted run passed review, so it
  // wears the success colour (it stays its own legend row, so it is counted
  // and named), and a rejected run was returned by review, which is a
  // decision, not a machine failure. The slot list above stays untouched.
  const SLOT_ALIAS = new Map([["accepted", "review_ready"], ["rejected", "decided"]]);
  const slotForState = (name) => SLOT_OF_STATE.get(name)
    || SLOT_ALIAS.get(name)
    || (/_failed$/.test(String(name)) ? "run_failed" : "other");
  const isFailureState = (name) => FAILURE_SLOTS.has(slotForState(name));

  const dailyPanel = createElement("section", "kpi-chart-panel");
  dailyPanel.appendChild(createElement("h3", "kpi-chart-title", "Daily worker outcomes"));
  const days = asArray(kpis.daily);
  if (days.length) {
    const maxRuns = Math.max(1, ...days.map((item) => numberValue(item.runs)));
    const stateTotals = new Map();
    for (const day of days) {
      for (const entry of asArray(day.states)) {
        const name = String((entry && entry.state) || "").trim();
        if (!name) continue;
        stateTotals.set(name, numberValue(stateTotals.get(name)) + numberValue(entry.count));
      }
    }
    const nonterminalObserved = Array.from(stateTotals.keys())
      .filter((name) => !DAILY_STATE_ORDER.includes(name))
      .sort(byCodePoint);
    const supplied = [...DAILY_STATE_ORDER, ...nonterminalObserved];
    const suppliedRank = new Map(supplied.map((name, index) => [name, index]));
    // Fills render in slot order so the pairs that touch in a column are the
    // pairs the palette was validated on; the payload still decides the order
    // of states *within* a slot, so nothing here overrides backend authority
    // over the states themselves.
    const paletteOrder = [...supplied].sort((left, right) => (
      (SLOT_RANK.get(slotForState(left)) - SLOT_RANK.get(slotForState(right)))
      || (suppliedRank.get(left) - suppliedRank.get(right))
    ));
    const orderedStateNames = paletteOrder.filter((name) => numberValue(stateTotals.get(name)) > 0);
    const paletteIndex = new Map(paletteOrder.map((name, index) => [name, index]));

    const chart = createElement("div", "kpi-daily-chart");
    chart.setAttribute("role", "img");
    chart.setAttribute(
      "aria-label",
      `Daily observed worker outcomes across ${orderedStateNames.length} states: ${orderedStateNames.map(humanizeState).join(", ")}`,
    );
    for (const day of days) {
      const total = Math.max(1, numberValue(day.runs));
      const dayStates = asArray(day.states)
        .filter((entry) => entry && numberValue(entry.count) > 0)
        .sort((left, right) => paletteIndex.get(left.state) - paletteIndex.get(right.state));
      const column = createElement("div", "kpi-day-column");
      const titleParts = dayStates.map((entry) => `${numberValue(entry.count)} ${humanizeState(entry.state)}`);
      column.title = `${day.date}: ${total} runs${titleParts.length ? ` (${titleParts.join(", ")})` : ""}`;
      const stack = createElement("div", "kpi-day-stack");
      stack.style.height = `${Math.max(6, Math.round((total / maxRuns) * 100))}%`;
      // Flex-grow weights, not percentage heights: flex distributes exactly
      // the stack's own height among segments in proportion to their
      // weight, so the segments can never sum past 100% no matter how many
      // low-count states share the day. The floor on the weight (not on a
      // height percentage) keeps rare states visible without risking
      // overflow, since flex normalizes weights to the container size.
      const minShare = total * MIN_SEGMENT_SHARE;
      for (const entry of dayStates) {
        const count = numberValue(entry.count);
        const label = humanizeState(entry.state);
        // The fill is a class, not an inline colour: the actual value is a
        // var(--vscode-charts-*) theme token in app.css, so the chart follows
        // the user's VS Code theme instead of hard-coding a colour over it.
        const segment = createElement("span", `kpi-day-segment state-${slotForState(entry.state)}`);
        segment.style.flexGrow = String(Math.max(count, minShare));
        segment.style.flexBasis = "0%";
        segment.title = `${day.date}: ${count} ${label}`;
        segment.setAttribute("aria-label", `${label}: ${count} on ${day.date}`);
        stack.appendChild(segment);
      }
      column.append(stack, createElement("span", "kpi-day-label", String(day.date || "").slice(5)));
      chart.appendChild(column);
    }
    dailyPanel.appendChild(chart);
    // The legend is this chart's table view, not a colour key: ONE ROW PER
    // STATE -- never one row per colour. Three fills is all the ordinal gate
    // allows for failure severity, so several failure modes share a lightness
    // band; sharing a band must not mean losing a name. Every mode appears
    // here with its own label, its own count and its own share, so identity
    // survives a greyscale print, a colour-blind reader and a screen reader,
    // and nothing is ever folded away into an anonymous "other".
    const legend = createElement("div", "kpi-legend");
    const observedTotal = orderedStateNames.reduce(
      (sum, name) => sum + numberValue(stateTotals.get(name)),
      0,
    );
    for (const name of orderedStateNames) {
      const slot = slotForState(name);
      const label = humanizeState(name);
      const count = numberValue(stateTotals.get(name));
      const share = observedTotal ? Math.round((count / observedTotal) * 1000) / 10 : 0;
      const item = createElement("span", `kpi-legend-item state-${slot}`);
      item.title = `${label}: ${count} of ${observedTotal} observed outcomes`;
      item.setAttribute("aria-label", `${label}: ${count} outcomes, ${share}%`);
      const swatch = createElement("i");
      swatch.setAttribute("aria-hidden", "true");
      // Value first and heaviest, the unit that qualifies it smaller and
      // lighter beside it.
      item.append(
        swatch,
        document.createTextNode(label),
        createElement("b", "", String(count)),
        createElement("span", "kpi-legend-share", `${share}%`),
      );
      legend.appendChild(item);
    }
    dailyPanel.appendChild(legend);
  } else {
    dailyPanel.appendChild(createElement("div", "panel-list-empty", "No timestamped process outcomes"));
  }
  chartGrid.appendChild(dailyPanel);

  // ── Failure modes ────────────────────────────────────────────────────────
  // The failure taxonomy, uncapped and unfolded, and the panel that carries
  // this dashboard's weight.
  //
  // It replaces an "Outcome mix" list that ranked every outcome together and
  // then cut it off at `.slice(0, 8)`. Ranked by count, the eight survivors
  // were led by review_ready -- the outcome that needs no action -- and the
  // rows the cut removed were precisely the rare failure modes: the budget
  // states, liveness_lost, and anything new the backend started emitting. The
  // panel was truncating the only rows worth reading.
  //
  // A ranked bar is the right form here because a row is a row: a six-event
  // mode gets the same height, the same label and the same legibility as a
  // sixteen-hundred-event one. Rare is not the same as unimportant, and each
  // of these names a different thing to go and fix -- validation_failed means
  // the work was wrong, launch_failed means the route was wrong, timed_out
  // means it hung, finalize_failed means the work survived but the ledger did
  // not.
  //
  // All bars wear one hue on purpose. Identity is carried by the row label, so
  // spending the colour channel on it as well would re-encode what the label
  // and the bar length already say.
  const outcomes = asArray(kpis.outcome_mix);
  const failureOutcomes = outcomes.filter((item) => isFailureState(String(item.state || "")));
  const otherOutcomes = outcomes.filter((item) => !isFailureState(String(item.state || "")));
  const failureTotal = failureOutcomes.reduce((sum, item) => sum + numberValue(item.count), 0);
  const outcomeTotal = outcomes.reduce((sum, item) => sum + numberValue(item.count), 0);
  // Denominator for the failure note: only states the backend publishes as
  // terminal (DAILY_STATE_ORDER). Running states stay out of it.
  const finishedTotal = outcomes
    .filter((item) => DAILY_STATE_ORDER.includes(String(item.state || "")))
    .reduce((sum, item) => sum + numberValue(item.count), 0);

  const failurePanel = createElement("section", "kpi-chart-panel kpi-failure-panel");
  failurePanel.appendChild(createElement("h3", "kpi-chart-title", "Failure modes"));
  if (failureOutcomes.length) {
    failurePanel.appendChild(createElement(
      "p",
      "kpi-chart-note",
      `${failureTotal} of ${finishedTotal} finished runs failed`,
    ));
    // Shares are of the failures, not of everything: this panel answers "which
    // way does it break", and measuring each mode against the successful runs
    // it is not competing with would flatten every one of them to a rounding
    // error.
    const failureMax = Math.max(1, ...failureOutcomes.map((item) => numberValue(item.count)));
    for (const item of failureOutcomes) {
      const count = numberValue(item.count);
      const share = failureTotal ? Math.round((count / failureTotal) * 1000) / 10 : 0;
      failurePanel.appendChild(kpiBarRow(
        String(item.state || "unknown").replaceAll("_", " "),
        count,
        failureMax,
        `state-${slotForState(String(item.state || ""))}`,
        String(count),
        `${share}%`,
      ));
    }
  } else if (outcomes.length) {
    failurePanel.appendChild(createElement("div", "panel-list-empty compact", "No failed outcomes in this window"));
  } else {
    failurePanel.appendChild(createElement("div", "panel-list-empty", "No process outcomes"));
  }
  // Success and the decisions collapse to a quiet footer: one line each, no
  // subdivision, no resolution spent on the part of the chart that needs no
  // action. This is the only place anything folds, and it folds on the side
  // that is not a failure.
  if (otherOutcomes.length) {
    const rest = createElement("div", "kpi-outcome-rest");
    for (const item of otherOutcomes) {
      const count = numberValue(item.count);
      const share = outcomeTotal ? Math.round((count / outcomeTotal) * 1000) / 10 : 0;
      const row = createElement("span", `kpi-outcome-rest-item state-${slotForState(String(item.state || ""))}`);
      const swatch = createElement("i");
      swatch.setAttribute("aria-hidden", "true");
      row.append(
        swatch,
        document.createTextNode(String(item.state || "unknown").replaceAll("_", " ")),
        createElement("b", "", String(count)),
        createElement("span", "kpi-legend-share", `${share}%`),
      );
      rest.appendChild(row);
    }
    failurePanel.appendChild(rest);
  }
  // First in the grid, so this is the panel that gets the extra column and the
  // operator's first look. The daily trend keeps a single column behind it.
  chartGrid.insertBefore(failurePanel, chartGrid.firstChild);

  const adapterPanel = createElement("section", "kpi-chart-panel");
  adapterPanel.appendChild(createElement("h3", "kpi-chart-title", "Worker effectiveness (passed review)"));
  const adapters = asArray(kpis.adapters).slice(0, 8);
  if (adapters.length) {
    for (const item of adapters) {
      adapterPanel.appendChild(kpiBarRow(
        item.name || "unknown",
        item.review_ready_rate,
        100,
        "good",
        kpiPercent(item.review_ready_rate),
        `${formatCount(item.review_ready_runs)}/${formatCount(item.terminal_runs)} passed review`,
      ));
    }
  } else {
    adapterPanel.appendChild(createElement("div", "panel-list-empty", "No adapter outcomes"));
  }
  chartGrid.appendChild(adapterPanel);

  const stagePanel = createElement("section", "kpi-chart-panel");
  stagePanel.appendChild(createElement("h3", "kpi-chart-title", "Source Graph workflow stages"));
  const stages = asArray(kpis.source_graph_stages);
  const stageMax = Math.max(1, ...stages.map((item) => numberValue(item.calls)));
  if (stages.length) {
    for (const item of stages) {
      stagePanel.appendChild(kpiBarRow(
        String(item.name || "unspecified").replaceAll("_", " "),
        item.calls,
        stageMax,
        item.name === "unspecified" ? "neutral" : "accent",
      ));
    }
  } else {
    stagePanel.appendChild(createElement("div", "panel-list-empty", "No workflow-stage attribution yet"));
  }
  chartGrid.appendChild(stagePanel);

  const modesPanel = createElement("section", "kpi-chart-panel");
  modesPanel.appendChild(createElement("h3", "kpi-chart-title", "Source Graph modes"));
  const modes = asArray(kpis.source_graph_modes);
  const modeMax = Math.max(1, ...modes.map((item) => numberValue(item.calls)));
  if (modes.length) {
    for (const item of modes.slice(0, 12)) {
      modesPanel.appendChild(kpiBarRow(item.name || "unknown", item.calls, modeMax, "accent"));
    }
  } else {
    modesPanel.appendChild(createElement("div", "panel-list-empty", "No authenticated mode metadata yet"));
  }
  chartGrid.appendChild(modesPanel);

  const generationPanel = createElement("section", "kpi-chart-panel");
  generationPanel.appendChild(createElement("h3", "kpi-chart-title", "Source Graph index generations"));
  const generations = asArray(kpis.source_graph_index_revisions);
  const generationMax = Math.max(1, ...generations.map((item) => numberValue(item.calls)));
  if (generations.length) {
    for (const item of generations.slice(0, 8)) {
      generationPanel.appendChild(kpiBarRow(item.name || "unknown", item.calls, generationMax, "accent"));
    }
  } else {
    generationPanel.appendChild(createElement("div", "panel-list-empty", "No authenticated index-generation metadata yet"));
  }
  chartGrid.appendChild(generationPanel);

  const cohortPanel = createElement("section", "kpi-chart-panel");
  cohortPanel.appendChild(createElement("h3", "kpi-chart-title", "Tool-use cohorts"));
  const cohorts = asArray(kpis.tool_use_cohorts);
  if (cohorts.length) {
    for (const item of cohorts) {
      cohortPanel.appendChild(kpiBarRow(
        String(item.name || "unknown").replaceAll("_", " "),
        item.review_ready_rate,
        100,
        item.name === "continuous_use" ? "good" : "neutral",
        kpiPercent(item.review_ready_rate),
        `${formatCount(item.review_ready_runs)}/${formatCount(item.terminal_runs)} passed review`,
      ));
    }
  } else {
    cohortPanel.appendChild(createElement("div", "panel-list-empty", "No cohort evidence yet"));
  }
  chartGrid.appendChild(cohortPanel);

  const contextPanel = createElement("section", "kpi-chart-panel");
  contextPanel.appendChild(createElement("h3", "kpi-chart-title", "Context execution"));
  for (const item of asArray(kpis.context)) {
    contextPanel.appendChild(kpiBarRow(
      item.label || item.key || "Context",
      item.execution_rate,
      100,
      numberValue(item.degraded_tasks) ? "bad" : "accent",
      kpiPercent(item.execution_rate),
      `${formatCount(item.hit_count)} hits`,
    ));
  }
  chartGrid.appendChild(contextPanel);

  const readPanel = createElement("section", "kpi-chart-panel");
  readPanel.appendChild(createElement("h3", "kpi-chart-title", "Worker read efficiency"));
  if (readEfficiency && readEvidenceTasks) {
    const readMaximum = Math.max(1, recognizedReads);
    for (const [label, value, tone] of [
      ["Bounded reads", readEfficiency.bounded_reads, "good"],
      ["Unbounded reads", readEfficiency.unbounded_reads, "bad"],
      ["Exact rereads", readEfficiency.exact_rereads, "bad"],
      ["Overlapping rereads", readEfficiency.overlap_rereads, "bad"],
    ]) {
      readPanel.appendChild(kpiBarRow(label, value, readMaximum, tone));
    }
    readPanel.appendChild(createElement(
      "div",
      "telemetry-note",
      `${formatBytes(readEfficiency.total_read_bytes)} observed across ${formatCount(readEfficiency.read_bytes_observed)} byte-bearing reads; ${formatCount(readEfficiency.legacy_evidence_tasks)} incompatible legacy task(s) excluded. Provider event/byte evidence only; no token or savings claim.`,
    ));
  } else {
    readPanel.appendChild(createElement("div", "panel-list-empty", "No provider read-event evidence yet"));
  }
  chartGrid.appendChild(readPanel);

  const readAdapterPanel = createElement("section", "kpi-chart-panel");
  readAdapterPanel.appendChild(createElement("h3", "kpi-chart-title", "Read evidence by adapter"));
  const readAdapters = readEfficiency && readEfficiency.by_adapter
    && typeof readEfficiency.by_adapter === "object"
    ? Object.entries(readEfficiency.by_adapter)
      .map(([name, value]) => ({ name, ...(value && typeof value === "object" ? value : {}) }))
      .filter((item) => numberValue(item.tasks) > 0)
      .sort((left, right) => numberValue(right.tasks) - numberValue(left.tasks) || left.name.localeCompare(right.name))
    : [];
  if (readAdapters.length) {
    for (const item of readAdapters.slice(0, 8)) {
      const tasks = numberValue(item.tasks);
      const observed = numberValue(item.evidence_observed_tasks);
      readAdapterPanel.appendChild(kpiBarRow(
        item.name || "unknown",
        observed,
        tasks,
        observed ? "accent" : "neutral",
        `${observed}/${tasks} tasks`,
        `${formatCount(item.total_reads)} reads`,
      ));
    }
  } else {
    readAdapterPanel.appendChild(createElement("div", "panel-list-empty", "No adapter read evidence yet"));
  }
  chartGrid.appendChild(readAdapterPanel);

  const semanticPanel = createElement("section", "kpi-chart-panel");
  semanticPanel.appendChild(createElement("h3", "kpi-chart-title", "Focused semantic edits"));
  if (semanticEdit && semanticObservedRuns) {
    const semanticMaximum = Math.max(
      1,
      numberValue(semanticEdit.file_bytes),
      numberValue(semanticEdit.old_region_bytes),
      numberValue(semanticEdit.replacement_bytes),
    );
    for (const [label, value, tone] of [
      ["Existing file bytes", semanticEdit.file_bytes, "neutral"],
      ["Selected old-region bytes", semanticEdit.old_region_bytes, "accent"],
      ["Model replacement bytes", semanticEdit.replacement_bytes, "good"],
      ["Old bytes re-emitted by model", semanticEdit.model_reemitted_old_bytes, "bad"],
    ]) {
      semanticPanel.appendChild(kpiBarRow(label, value, semanticMaximum, tone, formatBytes(value)));
    }
    semanticPanel.appendChild(createElement(
      "div",
      "telemetry-note",
      `${formatCount(semanticObservedRuns)} authenticated run(s); structural ratio ${semanticEdit.structural_byte_ratio == null ? "—" : `${Number(semanticEdit.structural_byte_ratio).toFixed(2)}×`} and ${formatBytes(semanticEdit.structural_bytes_not_reemitted)} whole-file bytes not re-emitted. This is byte-shape evidence, not a token, cost, speed, or quality-savings claim. Paired baselines are required for those claims.`,
    ));
  } else {
    semanticPanel.appendChild(createElement("div", "panel-list-empty", "No authenticated semantic-edit evidence yet"));
  }
  chartGrid.appendChild(semanticPanel);
  fragment.appendChild(chartGrid);

  const quality = kpis.data_quality && typeof kpis.data_quality === "object" ? kpis.data_quality : {};
  fragment.appendChild(createElement(
    "div",
    `kpi-disclosure${quality.process_window_truncated || numberValue(quality.invalid_timestamp_rows) ? " warning" : ""}`,
    `Measurement: worker outcomes and explicit manager decisions are separate. Sample ${formatCount(quality.sample_size)}; ${formatCount(quality.source_graph_unattributed_calls)} calls lack mode attribution; ${formatCount(quality.source_graph_stage_unattributed_calls)} lack workflow-stage attribution; Source Graph latency p50 ${headline.source_graph_latency_p50_ms == null ? "—" : `${Number(headline.source_graph_latency_p50_ms).toFixed(1)} ms`} / p95 ${headline.source_graph_latency_p95_ms == null ? "—" : `${Number(headline.source_graph_latency_p95_ms).toFixed(1)} ms`}; authenticated call-gap sample ${formatCount(quality.source_graph_call_gap_samples)} with an informational ${formatDuration(numberValue(quality.source_graph_long_call_gap_threshold_seconds) * 1000)} threshold. A long gap is an observed interval, not proof that the model was inactive. Context delivery reports the signed net delta between pre-optimization tool-section payload and delivered bundle bytes. It is not raw repository-file, counterfactual read, or token-savings evidence. Read efficiency uses provider event and observed-byte evidence only; semantic-edit ratios use authenticated structural bytes only. No token-savings or causal quality claim is inferred.`,
  ));
  elements.kpiDashboard.replaceChildren(fragment);
}

function renderPlanDag(snapshot) {
  if (!elements.planDag) return;
  const plan = snapshot && snapshot.task_plan && typeof snapshot.task_plan === "object"
    ? snapshot.task_plan
    : null;
  if (!plan || !Array.isArray(plan.layers) || !plan.task_ids || !plan.task_ids.length) {
    elements.planDag.replaceChildren(
      createElement("div", "panel-list-empty", "No task dependency graph yet"),
    );
    return;
  }

  const fragment = document.createDocumentFragment();
  const overview = createElement("div", "usage-overview plan-overview");
  for (const [label, value] of [
    ["Nodes", formatCount(plan.task_ids.length)],
    ["Edges", formatCount(plan.edge_count)],
    ["Ready capacity", formatCount(plan.ready_capacity)],
    ["Blocked total", formatCount(plan.blocked_count)],
    ["DAG-blocked", formatCount(plan.dependency_blocked_count)],
    ["Lifecycle-blocked", formatCount(plan.lifecycle_blocked_count)],
    ["Critical path", formatCount(plan.critical_path_length)],
    ["DAG valid", plan.dag_valid ? "yes" : "no"],
  ]) {
    const metric = createElement("div", "usage-metric");
    metric.append(createElement("span", "usage-label", label), createElement("strong", "", value));
    overview.appendChild(metric);
  }
  fragment.appendChild(overview);

  if (Array.isArray(plan.cycle_nodes) && plan.cycle_nodes.length) {
    fragment.appendChild(createElement(
      "div", "plan-alert", `Cycle detected: ${plan.cycle_nodes.join(", ")}`,
    ));
  }

  const dependencies = plan.dependencies && typeof plan.dependencies === "object" ? plan.dependencies : {};
  const blockers = plan.blockers && typeof plan.blockers === "object" ? plan.blockers : {};
  const lifecycle = plan.lifecycle && typeof plan.lifecycle === "object" ? plan.lifecycle : {};
  const ready = new Set(Array.isArray(plan.ready) ? plan.ready : []);
  const critical = new Set(Array.isArray(plan.critical_path) ? plan.critical_path : []);
  const terminalStates = new Set(["finished", "archived", "superseded", "cancelled"]);
  const taskById = new Map(state.tasks.map((task) => [String(task.task_id || ""), task]));
  const query = state.planSearch.trim().toLowerCase();
  const visibleTask = (taskId) => {
    const lifecycleState = String(lifecycle[taskId] || "pending").toLowerCase();
    if (state.planScope !== "all" && terminalStates.has(lifecycleState)) return false;
    if (!query) return true;
    const task = taskById.get(String(taskId)) || {};
    return [taskId, lifecycleState, task.objective, task.topic, task.runner]
      .map((value) => String(value || "").toLowerCase())
      .join(" ")
      .includes(query);
  };
  const visibleCount = plan.layers.reduce(
    (count, layer) => count + (Array.isArray(layer?.task_ids) ? layer.task_ids.filter(visibleTask).length : 0),
    0,
  );
  const toolbar = createElement("div", "plan-toolbar");
  const scope = createElement("div", "plan-scope", "");
  for (const [value, label] of [["active", "Current work"], ["all", "All history"]]) {
    const button = createElement("button", `plan-scope-button${state.planScope === value ? " is-active" : ""}`, label);
    button.type = "button";
    button.dataset.planScope = value;
    button.setAttribute("aria-pressed", String(state.planScope === value));
    scope.appendChild(button);
  }
  const search = document.createElement("input");
  search.type = "search";
  search.className = "plan-search";
  search.placeholder = "Filter task id, objective, topic or runner";
  search.setAttribute("aria-label", "Filter Plan DAG");
  search.value = state.planSearch;
  search.dataset.planSearch = "true";
  toolbar.append(scope, search, createElement(
    "span",
    "plan-visible-count",
    `Showing ${formatCount(visibleCount)} of ${formatCount(plan.task_ids.length)} tasks`,
  ));
  fragment.appendChild(toolbar);
  const dag = createElement("div", "plan-dag-grid");
  for (const layer of plan.layers) {
    if (!layer || !Array.isArray(layer.task_ids)) continue;
    const visibleIds = layer.task_ids.filter(visibleTask);
    if (!visibleIds.length) continue;
    const column = createElement("section", "plan-layer");
    column.appendChild(createElement("h3", "plan-layer-title", `Stage ${numberValue(layer.index) + 1} · ${formatCount(visibleIds.length)}`));
    for (const taskId of visibleIds) {
      const task = taskById.get(String(taskId)) || {};
      const card = createElement("button", "plan-node");
      card.type = "button";
      card.dataset.taskId = String(taskId);
      if (critical.has(taskId)) card.classList.add("critical");
      if (ready.has(taskId)) card.classList.add("ready");
      if (Array.isArray(blockers[taskId]) && blockers[taskId].length) card.classList.add("blocked");
      card.append(
        createElement("strong", "plan-node-id", taskId),
        createElement("span", "plan-node-state", String(lifecycle[taskId] || "pending")),
      );
      if (task.objective) {
        card.appendChild(createElement("span", "plan-node-objective", String(task.objective)));
      }
      const deps = Array.isArray(dependencies[taskId]) ? dependencies[taskId] : [];
      if (deps.length) card.appendChild(createElement("span", "plan-node-deps", `← ${formatCount(deps.length)} dependenc${deps.length === 1 ? "y" : "ies"}`));
      const blockedBy = Array.isArray(blockers[taskId]) ? blockers[taskId] : [];
      if (blockedBy.length) card.appendChild(createElement("span", "plan-node-blockers", `blocked by ${formatCount(blockedBy.length)}`));
      card.title = [taskId, task.objective, deps.length ? `depends on: ${deps.join(", ")}` : "", blockedBy.length ? `blocked by: ${blockedBy.join(", ")}` : ""]
        .filter(Boolean)
        .join("\n");
      column.appendChild(card);
    }
    dag.appendChild(column);
  }
  fragment.appendChild(visibleCount ? dag : createElement("div", "panel-list-empty", "No tasks match this Plan DAG view"));

  if (Array.isArray(plan.critical_path) && plan.critical_path.length) {
    fragment.appendChild(createElement(
      "div", "telemetry-note", `Critical path: ${plan.critical_path.join(" → ")}`,
    ));
  }
  elements.planDag.replaceChildren(fragment);
}

function renderWorkforce(snapshot) {
  if (!elements.workforceList) return;
  const catalog = snapshot && snapshot.workforce_catalog
    && typeof snapshot.workforce_catalog === "object"
    ? snapshot.workforce_catalog
    : null;
  const workers = catalog ? asArray(catalog.workers) : [];
  if (!workers.length) {
    elements.workforceList.replaceChildren(
      createElement("div", "panel-list-empty", "No configured worker models"),
    );
    return;
  }
  const fragment = document.createDocumentFragment();
  const summary = catalog.summary && typeof catalog.summary === "object" ? catalog.summary : {};
  const overview = createElement("div", "usage-overview workforce-overview");
  for (const [label, value] of [
    ["Models", formatCount(summary.workers)],
    ["Enabled", formatCount(summary.enabled)],
    ["Available", formatCount(summary.available)],
    ["Observed", formatCount(summary.observed)],
  ]) {
    const metric = createElement("div", "usage-metric");
    metric.append(createElement("span", "usage-label", label), createElement("strong", "", value));
    overview.appendChild(metric);
  }
  fragment.appendChild(overview);
  const list = createElement("div", "workforce-grid");
  for (const worker of workers) {
    if (!worker || typeof worker !== "object") continue;
    const outcomes = worker.outcomes && typeof worker.outcomes === "object" ? worker.outcomes : {};
    const row = createElement("article", "workforce-row");
    if (worker.available) row.classList.add("available");
    if (!worker.enabled) row.classList.add("disabled");
    const heading = createElement("div", "workforce-heading");
    heading.append(
      createElement("strong", "", worker.worker_id || worker.model || "worker"),
      createElement("span", "", `${worker.provider || "provider"} · ${worker.adapter_id || "adapter"}`),
    );
    const score = createElement(
      "strong",
      "workforce-score",
      `${numberValue(worker.effective_score).toFixed(1)}`,
    );
    score.title = worker.observed_score === null || worker.observed_score === undefined
      ? `Conservative prior + manager adjustment ${numberValue(worker.manager_score_adjustment)}`
      : `Observed ${numberValue(worker.observed_score).toFixed(1)} + manager adjustment ${numberValue(worker.manager_score_adjustment)}`;
    row.append(heading, score);
    row.appendChild(createElement(
      "div",
      "workforce-metrics",
      `${worker.readiness_status || (worker.available ? "ready" : "unavailable")} · ${accessObservationLabel(worker)} · ${formatCount(outcomes.sample_count)} samples · ${outcomes.accepted_rate === null || outcomes.accepted_rate === undefined ? "accept n/a" : `${(numberValue(outcomes.accepted_rate) * 100).toFixed(1)}% accepted`} · ${formatCount(outcomes.retry_count)} retries`,
    ));
    list.appendChild(row);
  }
  fragment.appendChild(list);
  fragment.appendChild(createElement(
    "div",
    "telemetry-note",
    "Scores use canonical outcomes; missing samples use a labeled conservative prior. Provider quota is never fabricated.",
  ));
  elements.workforceList.replaceChildren(fragment);
}

function formatBytes(value) {
  let amount = Math.max(0, numberValue(value));
  const units = ["B", "KB", "MB", "GB", "TB"];
  let unit = 0;
  while (amount >= 1024 && unit < units.length - 1) {
    amount /= 1024;
    unit += 1;
  }
  const digits = unit === 0 || amount >= 100 ? 0 : amount >= 10 ? 1 : 2;
  return `${amount.toFixed(digits)} ${units[unit]}`;
}

function renderStorage(snapshot) {
  const usage = snapshot && snapshot.storage_usage && typeof snapshot.storage_usage === "object"
    ? snapshot.storage_usage
    : null;
  if (!usage) {
    elements.storageList.replaceChildren(createElement("div", "panel-list-empty", "Storage data unavailable"));
    return;
  }
  const fragment = document.createDocumentFragment();
  const overview = createElement("div", "usage-overview storage-overview");
  const overviewValues = [
    ["Managed", formatBytes(usage.managed_total_bytes)],
    ["Repo data", formatBytes(usage.repo_data_bytes)],
    ["Worker trees", formatBytes(usage.worker_tree_bytes)],
    ["Quarantine", formatBytes(usage.quarantine_bytes)],
  ];
  for (const [label, value] of overviewValues) {
    const metric = createElement("div", "usage-metric");
    metric.title = `${label}: ${value}`;
    metric.append(createElement("span", "usage-label", label), createElement("strong", "", value));
    overview.appendChild(metric);
  }
  fragment.appendChild(overview);

  const rows = [
    ["Repository .aiworkhub", `${formatBytes(usage.repo_data_bytes)} · ${formatCount(usage.repo_data_files)} files`],
    ["Retained worker trees", `${formatBytes(usage.worker_tree_bytes)} · ${formatCount(usage.worker_tree_count)} trees`],
    ["Safe reclaimable", formatBytes(usage.safe_reclaimable_bytes)],
    ["Quarantine", formatBytes(usage.quarantine_bytes)],
    ["Disk", `${formatBytes(usage.disk_used_bytes)} / ${formatBytes(usage.disk_total_bytes)} · ${numberValue(usage.disk_used_percent).toFixed(1)}% used`],
  ];
  for (const [label, value] of rows) {
    const row = createElement("div", "storage-row");
    row.append(createElement("span", "storage-label", label), createElement("strong", "storage-value", value));
    fragment.appendChild(row);
  }
  const components = asArray(usage.components)
    .filter((item) => item && typeof item === "object")
    .sort((left, right) => numberValue(right.bytes) - numberValue(left.bytes));
  if (components.length) {
    fragment.appendChild(createElement("div", "storage-section-title", "Repository components"));
    for (const component of components) {
      const row = createElement("div", "storage-row storage-component-row");
      row.append(
        createElement("span", "storage-label", String(component.id || "component")),
        createElement(
          "strong",
          "storage-value",
          `${formatBytes(component.bytes)} · ${formatCount(component.files)} files`,
        ),
      );
      fragment.appendChild(row);
    }
  }
  const retention = usage.retention_preview && typeof usage.retention_preview === "object"
    ? usage.retention_preview
    : null;
  if (retention) {
    fragment.appendChild(createElement("div", "storage-section-title", "Retention dry run"));
    for (const [label, value] of [
      ["Policy", `keep ${formatCount(retention.policy_days)} days`],
      ["Size cap", `${formatBytes(retention.current_bytes)} / ${formatBytes(retention.max_bytes)}`],
      ["Eligible", `${formatCount(retention.eligible_count)} trees · ${formatBytes(retention.eligible_bytes)}`],
      ["After quarantine", formatBytes(retention.projected_bytes)],
      ["Protected", `${formatCount(retention.protected_count)} trees`],
      ["Scope", retention.repository_scoped ? "This repository only" : "Unavailable"],
    ]) {
      const row = createElement("div", "storage-row storage-retention-row");
      row.append(createElement("span", "storage-label", label), createElement("strong", "storage-value", value));
      fragment.appendChild(row);
    }
    fragment.appendChild(createElement(
      "div",
      "telemetry-note",
      "Preview only. Unsaved, unpushed, active, foreign-repository and orphaned worktrees are protected.",
    ));
    const registrations = retention.registrations && typeof retention.registrations === "object"
      ? retention.registrations
      : null;
    if (registrations) {
      for (const [label, value] of [
        ["Git registrations", `${formatCount(registrations.aiworkhub_registered_count)} AIWorkHub / ${formatCount(registrations.registered_count)} total`],
        ["Stale registrations", `${formatCount(registrations.stale_candidate_count)} owned · ${formatCount(registrations.foreign_stale_count)} foreign`],
        ["Preview overflow", formatCount(registrations.candidate_overflow_count)],
        ["Prune status", registrations.safe_to_prune ? "Ready for confirmation" : "Protected / nothing eligible"],
      ]) {
        const row = createElement("div", "storage-row storage-retention-row");
        row.append(createElement("span", "storage-label", label), createElement("strong", "storage-value", value));
        fragment.appendChild(row);
      }
    }
  }
  const terminalLogs = usage.terminal_log_retention && typeof usage.terminal_log_retention === "object"
    ? usage.terminal_log_retention
    : null;
  if (terminalLogs) {
    fragment.appendChild(createElement("div", "storage-section-title", "Terminal log retention"));
    for (const [label, value] of [
      ["Policy", `keep ${formatCount(terminalLogs.logs_days)} days`],
      ["Current", formatBytes(terminalLogs.current_bytes)],
      ["Eligible", `${formatCount(terminalLogs.candidate_count)} runs · ${formatBytes(terminalLogs.candidate_bytes)}`],
      ["After quarantine", formatBytes(terminalLogs.projected_bytes)],
      ["Protected", `${formatCount(terminalLogs.protected_count)} runs`],
    ]) {
      const row = createElement("div", "storage-row storage-retention-row");
      row.append(createElement("span", "storage-label", label), createElement("strong", "storage-value", value));
      fragment.appendChild(row);
    }
    fragment.appendChild(createElement(
      "div",
      "telemetry-note",
      terminalLogs.ok === false
        ? `Terminal log scan degraded: ${String(terminalLogs.error || "unknown")}`
        : "The append-only process ledger and active/review task output are never cleanup candidates.",
    ));
  }
  const archivedTasks = usage.task_retention && typeof usage.task_retention === "object"
    ? usage.task_retention
    : null;
  if (archivedTasks) {
    fragment.appendChild(createElement("div", "storage-section-title", "Archived task retention"));
    for (const [label, value] of [
      ["Default policy", `keep ${formatCount(archivedTasks.policy_days || 90)} days after archive`],
      ["Archived", formatCount(archivedTasks.archived_total)],
      ["Eligible now", `${formatCount(archivedTasks.candidate_count)} shown · ${formatCount(archivedTasks.candidate_total)} total`],
      ["Callback-protected", formatCount(archivedTasks.protected_callback_count)],
    ]) {
      const row = createElement("div", "storage-row storage-retention-row");
      row.append(createElement("span", "storage-label", label), createElement("strong", "storage-value", value));
      fragment.appendChild(row);
    }
    fragment.appendChild(createElement(
      "div",
      "telemetry-note",
      archivedTasks.ok === false
        ? `Archived task scan degraded: ${String(archivedTasks.error || "unknown")}`
        : "Only already-archived, policy-aged tasks with no pending callback can enter seven-day undo quarantine. Active, Processing and Review tasks are protected.",
    ));
  }
  const runtimeStorage = snapshot && snapshot.extension_runtime_storage
    && typeof snapshot.extension_runtime_storage === "object"
    ? snapshot.extension_runtime_storage
    : null;
  if (runtimeStorage) {
    fragment.appendChild(createElement("div", "storage-section-title", "Extension runtime cache"));
    for (const [label, value] of [
      ["Scope", "Shared AIWorkHub extension storage"],
      ["Generations", `${formatCount(runtimeStorage.generation_count)} · keep latest ${formatCount(runtimeStorage.keep_generations)}`],
      ["Current", formatBytes(runtimeStorage.current_bytes)],
      ["Eligible", `${formatCount(runtimeStorage.candidate_count)} generations · ${formatBytes(runtimeStorage.candidate_bytes)}`],
      ["Protected", `${formatCount(runtimeStorage.protected_count)} generations`],
    ]) {
      const row = createElement("div", "storage-row storage-retention-row");
      row.append(createElement("span", "storage-label", label), createElement("strong", "storage-value", value));
      fragment.appendChild(row);
    }
    fragment.appendChild(createElement(
      "div",
      "telemetry-note",
      runtimeStorage.ok === false
        ? `Runtime cache scan degraded: ${String(runtimeStorage.error || "unknown")}`
        : "Current, latest-three rollback and every live or invalid-lease generation are protected.",
    ));
  }
  const batches = asArray(usage.quarantine_batches)
    .filter((item) => item && typeof item === "object");
  if (batches.length) {
    fragment.appendChild(createElement("div", "storage-section-title", "Quarantine batches"));
    for (const batch of batches) {
      const row = createElement("div", "storage-batch-row");
      const detail = createElement("div", "storage-batch-detail");
      detail.append(
        createElement("strong", "", String(batch.batch_id || "batch")),
        createElement(
          "span",
          "storage-label",
          `${formatCount(batch.quarantined_count)} quarantined · ${formatBytes(batch.bytes)} · restore until ${batch.restore_deadline ? new Date(batch.restore_deadline).toLocaleString() : "unknown"}`,
        ),
      );
      const actions = createElement("div", "storage-batch-actions");
      if (numberValue(batch.quarantined_count) > 0) {
        const restore = createElement("button", "secondary-button", "Restore");
        restore.type = "button";
        restore.dataset.restoreBatch = String(batch.batch_id || "");
        actions.appendChild(restore);
      }
      if (batch.purge_eligible) {
        const purge = createElement("button", "danger-button", "Purge");
        purge.type = "button";
        purge.dataset.purgeBatch = String(batch.batch_id || "");
        actions.appendChild(purge);
      }
      row.append(detail, actions);
      fragment.appendChild(row);
    }
  }
  const terminalBatches = asArray(usage.terminal_log_quarantine_batches)
    .filter((item) => item && typeof item === "object");
  if (terminalBatches.length) {
    fragment.appendChild(createElement("div", "storage-section-title", "Terminal log quarantine"));
    for (const batch of terminalBatches) {
      const row = createElement("div", "storage-batch-row");
      const detail = createElement("div", "storage-batch-detail");
      detail.append(
        createElement("strong", "", String(batch.batch_id || "batch")),
        createElement("span", "storage-label", `${formatCount(batch.quarantined_count)} runs · ${formatBytes(batch.bytes)} · restore until ${batch.restore_deadline ? new Date(batch.restore_deadline).toLocaleString() : "unknown"}`),
      );
      const actions = createElement("div", "storage-batch-actions");
      if (numberValue(batch.quarantined_count) > 0) {
        const restore = createElement("button", "secondary-button", "Restore logs");
        restore.type = "button";
        restore.dataset.restoreTerminalLogBatch = String(batch.batch_id || "");
        actions.appendChild(restore);
      }
      if (batch.purge_eligible) {
        const purge = createElement("button", "danger-button", "Purge logs");
        purge.type = "button";
        purge.dataset.purgeTerminalLogBatch = String(batch.batch_id || "");
        actions.appendChild(purge);
      }
      row.append(detail, actions);
      fragment.appendChild(row);
    }
  }
  const taskBatches = asArray(usage.task_retention_batches)
    .filter((item) => item && typeof item === "object");
  if (taskBatches.length) {
    fragment.appendChild(createElement("div", "storage-section-title", "Archived task quarantine"));
    for (const batch of taskBatches) {
      const row = createElement("div", "storage-batch-row");
      const detail = createElement("div", "storage-batch-detail");
      detail.append(
        createElement("strong", "", String(batch.batch_id || "batch")),
        createElement("span", "storage-label", `${formatCount(batch.task_count)} tasks · ${formatBytes(batch.bytes)} · ${batch.restored ? "restored" : `restore until ${batch.restore_deadline ? new Date(batch.restore_deadline).toLocaleString() : "unknown"}`}`),
      );
      const actions = createElement("div", "storage-batch-actions");
      if (!batch.restored) {
        const restore = createElement("button", "secondary-button", "Restore tasks");
        restore.type = "button";
        restore.dataset.restoreTaskBatch = String(batch.batch_id || "");
        actions.appendChild(restore);
      }
      if (batch.purge_eligible) {
        const purge = createElement("button", "danger-button", "Purge tasks");
        purge.type = "button";
        purge.dataset.purgeTaskBatch = String(batch.batch_id || "");
        actions.appendChild(purge);
      }
      row.append(detail, actions);
      fragment.appendChild(row);
    }
  }
  const runtimeBatches = asArray(runtimeStorage && runtimeStorage.quarantine_batches)
    .filter((item) => item && typeof item === "object");
  if (runtimeBatches.length) {
    fragment.appendChild(createElement("div", "storage-section-title", "Runtime cache quarantine"));
    for (const batch of runtimeBatches) {
      const row = createElement("div", "storage-batch-row");
      const detail = createElement("div", "storage-batch-detail");
      detail.append(
        createElement("strong", "", String(batch.batch_id || "batch")),
        createElement("span", "storage-label", `${formatCount(batch.quarantined_count)} generations · ${formatBytes(batch.bytes)} · restore until ${batch.restore_deadline ? new Date(batch.restore_deadline).toLocaleString() : "unknown"}`),
      );
      const actions = createElement("div", "storage-batch-actions");
      if (numberValue(batch.quarantined_count) > 0) {
        const restore = createElement("button", "secondary-button", "Restore runtimes");
        restore.type = "button";
        restore.dataset.restoreRuntimeBatch = String(batch.batch_id || "");
        actions.appendChild(restore);
      }
      if (batch.purge_eligible) {
        const purge = createElement("button", "danger-button", "Purge runtimes");
        purge.type = "button";
        purge.dataset.purgeRuntimeBatch = String(batch.batch_id || "");
        actions.appendChild(purge);
      }
      row.append(detail, actions);
      fragment.appendChild(row);
    }
  }
  const stateLabel = String(usage.scan_status || "unknown");
  const timestamp = usage.scanned_at ? new Date(usage.scanned_at).toLocaleString() : "calculating now";
  fragment.appendChild(createElement("div", "storage-scan-state", `${stateLabel} · ${timestamp}`));
  elements.storageList.replaceChildren(fragment);
}

const SYSTEM_LOG_VIEW_LIMIT = 1200;

function createSystemLogRow(entry) {
  const row = createElement("div", `system-log-row level-${String(entry.level || "info")}`);
  const timestamp = entry.timestamp ? new Date(entry.timestamp).toLocaleTimeString() : "—";
  row.append(
    createElement("time", "system-log-time", timestamp),
    createElement("span", "system-log-level", String(entry.level || "info").toUpperCase()),
    createElement("span", "system-log-component", String(entry.component || "system")),
    createElement("span", "system-log-message", String(entry.message || "")),
  );
  return row;
}

function renderSystemLogHeader() {
  const entries = state.systemLogs;
  elements.systemLogCount.textContent = `${entries.length} event${entries.length === 1 ? "" : "s"}`;
  const latest = entries[0];
  elements.lastSystemLog.textContent = latest
    ? `${String(latest.level || "info").toUpperCase()} · ${String(latest.component || "system")} · ${String(latest.message || "")}`
    : "No system events yet";
  elements.lastSystemLog.title = elements.lastSystemLog.textContent;
}

// Full replacement of the list (first paint, clear, resync).
function replaceSystemLogRows(entries) {
  state.systemLogs = entries.slice(0, SYSTEM_LOG_VIEW_LIMIT);
  renderSystemLogHeader();
  if (!state.systemLogs.length) {
    elements.systemLogList.replaceChildren(createElement("div", "panel-list-empty compact", "No system events yet"));
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const entry of state.systemLogs) fragment.appendChild(createSystemLogRow(entry));
  elements.systemLogList.replaceChildren(fragment);
}

// Appends only the entries newer than the cursor (newest first) at the top of
// the list; rows already in the DOM are never rebuilt.
function prependSystemLogRows(entries) {
  if (!entries.length) return;
  const hadRows = state.systemLogs.length > 0;
  state.systemLogs = entries.concat(state.systemLogs).slice(0, SYSTEM_LOG_VIEW_LIMIT);
  renderSystemLogHeader();
  const list = elements.systemLogList;
  if (!hadRows) list.replaceChildren();
  const fragment = document.createDocumentFragment();
  for (const entry of entries.slice(0, SYSTEM_LOG_VIEW_LIMIT)) fragment.appendChild(createSystemLogRow(entry));
  list.insertBefore(fragment, list.firstChild);
  while (list.childElementCount > SYSTEM_LOG_VIEW_LIMIT) list.lastElementChild.remove();
}

// Payload: a bare entries array (legacy: full replacement), or an object with
// `system_logs` plus the host's cursor fields. `system_log_since` 0 marks a full
// list; any other value is the cursor the delta continues from, and must equal
// the cursor this view already applied -- otherwise the delta cannot be merged
// (reload, lost message) and the host is asked for the full list again.
function renderSystemLogs(snapshotOrEntries) {
  const payload = Array.isArray(snapshotOrEntries) ? null : snapshotOrEntries;
  const entries = payload ? asArray(payload.system_logs) : snapshotOrEntries;
  const cursor = payload && payload.system_log_cursor !== undefined ? Number(payload.system_log_cursor) : null;
  if (cursor === null || !Number.isFinite(cursor)) {
    replaceSystemLogRows(entries);
    return;
  }
  const since = Number(payload.system_log_since) || 0;
  // Already applied (a re-render of an older snapshot) -- nothing to do.
  if (cursor <= state.systemLogCursor) return;
  if (since === 0) {
    replaceSystemLogRows(entries);
    state.systemLogCursor = cursor;
    return;
  }
  if (since !== state.systemLogCursor) {
    vscode.postMessage({ type: "requestSystemLogs" });
    return;
  }
  prependSystemLogRows(entries);
  state.systemLogCursor = cursor;
}

function renderMemoryEntries() {
  const query = String(elements.aiMemorySearch.value || "").trim().toLocaleLowerCase();
  const filtered = state.memoryEntries.filter((entry) => {
    if (!query) return true;
    return [entry.key, entry.value, entry.tags, entry.scope]
      .some((value) => String(value || "").toLocaleLowerCase().includes(query));
  });
  if (!filtered.length) {
    elements.aiMemoryList.replaceChildren(createElement("div", "panel-list-empty", query ? "No matching memory" : "No saved memory"));
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const entry of filtered) {
    const article = createElement("article", "memory-entry");
    const heading = createElement("div", "memory-entry-heading");
    heading.append(
      createElement("strong", "memory-key", String(entry.key || "Untitled memory")),
      createElement("span", "memory-scope", `${String(entry.scope || "persistent")} · ${String(entry.status || "active")}`),
    );
    const meta = [entry.tags, entry.updated_at ? new Date(entry.updated_at).toLocaleString() : ""].filter(Boolean).join(" · ");
    article.appendChild(heading);
    appendStoredText(article, entry.value);
    if (meta) article.appendChild(createElement("span", "memory-meta", meta));
    fragment.appendChild(article);
  }
  elements.aiMemoryList.replaceChildren(fragment);
}

function renderMemory(payload) {
  if (!payload || payload.ok === false) {
    state.memoryEntries = [];
    elements.aiMemorySummary.textContent = (payload && payload.error) || "Memory unavailable";
    renderMemoryEntries();
    return;
  }
  state.memoryEntries = asArray(payload.entries);
  elements.aiMemorySummary.textContent = `${formatCount(payload.total)} stored · showing ${formatCount(payload.count)}`;
  renderMemoryEntries();
}

function renderSessionEntries() {
  const query = String(elements.sessionsSearch.value || "").trim().toLocaleLowerCase();
  const filtered = state.sessionEntries.filter((entry) => {
    if (!query) return true;
    return [entry.source_id, entry.kind, entry.content]
      .some((value) => String(value || "").toLocaleLowerCase().includes(query));
  });
  if (!filtered.length) {
    elements.sessionsList.replaceChildren(createElement("div", "panel-list-empty", query ? "No matching session evidence" : "No session evidence"));
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const entry of filtered) {
    const article = createElement("article", "memory-entry context-entry");
    const heading = createElement("div", "memory-entry-heading");
    heading.append(
      createElement("strong", "memory-key", String(entry.source_id || "Session event")),
      createElement("span", "memory-scope", String(entry.kind || "event")),
    );
    article.appendChild(heading);
    appendStoredText(article, entry.content);
    if (entry.timestamp) article.appendChild(createElement("time", "memory-meta", new Date(entry.timestamp).toLocaleString()));
    fragment.appendChild(article);
  }
  elements.sessionsList.replaceChildren(fragment);
}

function renderSessions(payload) {
  if (!payload || payload.ok === false) {
    state.sessionEntries = [];
    elements.sessionsSummary.textContent = (payload && payload.error) || "Session Manager unavailable";
    renderSessionEntries();
    return;
  }
  state.sessionEntries = asArray(payload.entries);
  elements.sessionsSummary.textContent = `${formatCount(payload.total)} stored · showing ${formatCount(payload.count)}`;
  renderSessionEntries();
}

function renderKbEntries() {
  const query = String(elements.kbSearch.value || "").trim().toLocaleLowerCase();
  const filtered = state.kbEntries.filter((entry) => {
    if (!query) return true;
    return [entry.key, entry.title, entry.category, entry.tags, entry.body, entry.source_refs]
      .some((value) => String(value || "").toLocaleLowerCase().includes(query));
  });
  if (!filtered.length) {
    elements.kbList.replaceChildren(createElement("div", "panel-list-empty", query ? "No matching knowledge" : "Knowledge Base is empty"));
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const entry of filtered) {
    const article = createElement("article", "memory-entry context-entry");
    const heading = createElement("div", "memory-entry-heading");
    heading.append(
      createElement("strong", "memory-key", String(entry.title || entry.key || "Knowledge entry")),
      createElement("span", "memory-scope", `${String(entry.category || "knowledge")} · ${String(entry.status || "active")}`),
    );
    const key = entry.title && entry.key ? createElement("span", "memory-meta", String(entry.key)) : null;
    if (key) article.append(heading, key);
    else article.appendChild(heading);
    appendStoredText(article, entry.body);
    const meta = [entry.tags, entry.source_refs].filter(Boolean).join(" · ");
    if (meta) article.appendChild(createElement("span", "memory-meta", meta));
    fragment.appendChild(article);
  }
  elements.kbList.replaceChildren(fragment);
}

function renderKb(payload) {
  if (!payload || payload.ok === false) {
    state.kbEntries = [];
    elements.kbSummary.textContent = (payload && payload.error) || "Knowledge Base unavailable";
    renderKbEntries();
    return;
  }
  state.kbEntries = asArray(payload.entries);
  elements.kbSummary.textContent = `${formatCount(payload.total)} stored · showing ${formatCount(payload.count)}`;
  renderKbEntries();
}

// Work state is derived by the NeedFix backend store; the
// popup only groups and counts by the value each row carries. "closed" is the
// one finished work state, every other state is open work.
const NEEDFIX_WORK_STATE_LABELS = {
  open: "Open",
  finished: "Finished",
  all: "All",
  untriaged: "Untriaged",
  decided_no_card: "Decided, no card",
  in_work: "In work",
  stalled: "Stalled",
  reopened: "Reopened",
  deferred: "Deferred",
  closed: "Closed",
};
const NEEDFIX_FINISHED_WORK_STATES = new Set(["closed"]);
const NEEDFIX_WORK_STATE_FILTERS = [
  "open", "untriaged", "decided_no_card", "in_work", "stalled", "reopened", "deferred", "finished", "all",
];

function needfixWorkStateLabel(workState) {
  const key = String(workState || "");
  return NEEDFIX_WORK_STATE_LABELS[key] || key.replace(/_/g, " ");
}

// One label for every raw state badge: "review_ready" reads "Review ready".
function stateLabelText(value) {
  const text = String(value || "").replace(/_/g, " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function needfixIsFinished(entry) {
  return NEEDFIX_FINISHED_WORK_STATES.has(String((entry && entry.work_state) || ""));
}

function needfixUnionEntries(entries, finishedEntries) {
  const seen = new Set();
  const union = [];
  for (const entry of [...asArray(entries), ...asArray(finishedEntries)]) {
    const id = String((entry && entry.id) || "");
    if (id && seen.has(id)) continue;
    if (id) seen.add(id);
    union.push(entry);
  }
  return union;
}

function needfixRowsForWorkFilter(entries, finishedEntries, filter) {
  const rows = needfixUnionEntries(entries, finishedEntries);
  if (filter === "all") return rows;
  if (filter === "finished") return rows.filter((entry) => needfixIsFinished(entry));
  if (filter === "open") return rows.filter((entry) => !needfixIsFinished(entry));
  return rows.filter((entry) => String(entry.work_state || "") === filter);
}

// Per-filter chip counts. The backend by_work_state map is authoritative; only
// when it is absent (no task store) do the loaded rows stand in for it.
function needfixWorkStateCounts(byWorkState, entries, finishedEntries) {
  const perState = {};
  if (byWorkState && typeof byWorkState === "object") {
    for (const [name, value] of Object.entries(byWorkState)) perState[name] = numberValue(value);
  } else {
    for (const entry of needfixUnionEntries(entries, finishedEntries)) {
      const name = String(entry.work_state || "");
      if (name) perState[name] = (perState[name] || 0) + 1;
    }
  }
  let finished = 0;
  let open = 0;
  for (const [name, count] of Object.entries(perState)) {
    if (NEEDFIX_FINISHED_WORK_STATES.has(name)) finished += count;
    else open += count;
  }
  return { ...perState, open, finished, all: open + finished };
}

function needfixFilters() {
  return {
    status: String(elements.needfixStatusFilter.value || ""),
    kind: String(elements.needfixKindFilter.value || ""),
    severity: String(elements.needfixSeverityFilter.value || ""),
    includeArchived: Boolean(elements.needfixIncludeArchived.checked),
  };
}

function requestNeedfixList() {
  vscode.postMessage({ type: "requestNeedfix", ...needfixFilters() });
}

const NEEDFIX_CLOSED_STATUSES = new Set(["resolved", "archived", "rejected", "duplicate"]);

function needfixDifficulty(entry) {
  const manual = asArray(entry.tags)
    .map((tag) => String(tag || "").trim().toLocaleLowerCase())
    .find((tag) => /^difficulty:(easy|moderate|hard|very-hard)$/.test(tag));
  if (manual) {
    const label = manual.slice("difficulty:".length);
    return {
      score: { easy: 15, moderate: 40, hard: 65, "very-hard": 90 }[label],
      label: label.replace("-", " "),
      source: "manager tag",
    };
  }

  const kindBase = {
    docs: 10,
    documentation_drift: 12,
    bug: 24,
    benchmark_gap: 30,
    improvement: 34,
    optimization: 38,
    other: 40,
    idea: 44,
    investigation: 48,
    feature: 52,
    technical_debt: 56,
    roadmap_candidate: 58,
    security_risk: 62,
    refactor: 66,
  };
  const kind = String(entry.kind || "other").toLocaleLowerCase();
  const readiness = Math.max(0, Math.min(100, numberValue(entry.readiness_score)));
  const fileCount = asArray(entry.scope_files).length;
  const symbolCount = asArray(entry.scope_symbols).length;
  const referenceCount = asArray(entry.evidence_refs).length;
  let score = kindBase[kind] ?? kindBase.other;
  score += Math.min(24, (fileCount * 4) + (symbolCount * 2));
  score += Math.round((100 - readiness) / 5);
  if (!entry.scope && fileCount === 0 && symbolCount === 0) score += 8;
  if (referenceCount > 0) score -= Math.min(6, referenceCount);
  if (entry.converted_task_id) score -= 6;
  if (entry.status === "accepted") score -= 4;
  score = Math.max(0, Math.min(100, score));
  return {
    score,
    label: score <= 25 ? "easy" : score <= 50 ? "moderate" : score <= 75 ? "hard" : "very hard",
    source: "estimated from kind, scope and readiness",
  };
}

function compareNeedfixEntries(left, right, sortMode) {
  const leftClosed = NEEDFIX_CLOSED_STATUSES.has(String(left.status || ""));
  const rightClosed = NEEDFIX_CLOSED_STATUSES.has(String(right.status || ""));
  if (leftClosed !== rightClosed) return leftClosed ? 1 : -1;
  if (sortMode === "newest") return String(right.created_at || "").localeCompare(String(left.created_at || ""));
  if (sortMode === "oldest") return String(left.created_at || "").localeCompare(String(right.created_at || ""));
  if (sortMode === "readiness") {
    const delta = numberValue(right.readiness_score) - numberValue(left.readiness_score);
    if (delta) return delta;
  } else if (sortMode === "severity") {
    const weight = { critical: 0, high: 1, medium: 2, low: 3 };
    const delta = (weight[String(left.severity || "medium")] ?? 2) - (weight[String(right.severity || "medium")] ?? 2);
    if (delta) return delta;
  } else {
    const delta = needfixDifficulty(left).score - needfixDifficulty(right).score;
    if (delta) return delta;
  }
  return String(left.id || "").localeCompare(String(right.id || ""));
}

function needfixWorkStateBar() {
  let bar = document.querySelector("#needfix-work-state-filter");
  if (bar) return bar;
  const host = elements.needfixList && (elements.needfixList.parentElement || elements.needfixList.parentNode);
  if (!host) return null;
  bar = createElement("div", "needfix-work-state-filter");
  bar.id = "needfix-work-state-filter";
  bar.setAttribute("role", "group");
  bar.setAttribute("aria-label", "Filter NeedFix by work state");
  bar.addEventListener("click", (event) => {
    const chip = event.target.closest("[data-needfix-work-state]");
    if (!chip) return;
    state.needfixWorkFilter = String(chip.dataset.needfixWorkState || "open");
    renderNeedfixList();
  });
  host.insertBefore(bar, elements.needfixList);
  return bar;
}

function renderNeedfixWorkStateBar() {
  const bar = needfixWorkStateBar();
  if (!bar) return;
  const counts = needfixWorkStateCounts(state.needfixByWorkState, state.needfixEntries, state.needfixFinished);
  const fragment = document.createDocumentFragment();
  for (const filter of NEEDFIX_WORK_STATE_FILTERS) {
    const finished = filter === "finished";
    const chip = createElement(
      "button",
      `needfix-work-state-chip${state.needfixWorkFilter === filter ? " active" : ""}${finished ? " finished" : ""}`,
      `${needfixWorkStateLabel(filter)} ${formatCount(counts[filter] || 0)}`,
    );
    chip.type = "button";
    chip.dataset.needfixWorkState = filter;
    chip.setAttribute("aria-pressed", state.needfixWorkFilter === filter ? "true" : "false");
    fragment.appendChild(chip);
  }
  bar.replaceChildren(fragment);
}

function renderNeedfixList() {
  renderNeedfixWorkStateBar();
  const query = String(elements.needfixSearch.value || "").trim().toLocaleLowerCase();
  const sortMode = String((elements.needfixSort && elements.needfixSort.value) || "difficulty");
  // An explicit status filter already chose the rows; the default open view must not hide them.
  const workFilter = needfixFilters().status && state.needfixWorkFilter === "open" ? "all" : state.needfixWorkFilter;
  const rows = needfixRowsForWorkFilter(state.needfixEntries, state.needfixFinished, workFilter)
    .filter((entry) => !query || [
      entry.id, entry.title, entry.status, entry.kind, entry.severity, entry.work_state, asArray(entry.tags).join(" "),
    ].some((value) => String(value || "").toLocaleLowerCase().includes(query)))
    .sort((left, right) => compareNeedfixEntries(left, right, sortMode));
  if (!rows.length) {
    const hidden = workFilter === "open"
      ? needfixWorkStateCounts(state.needfixByWorkState, state.needfixEntries, state.needfixFinished).finished
      : 0;
    const message = query
      ? "No matching NeedFix entries"
      : hidden > 0
        ? `No open NeedFix entries · ${formatCount(hidden)} finished hidden`
        : "NeedFix inbox is empty";
    elements.needfixList.replaceChildren(createElement("div", "panel-list-empty", message));
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const entry of rows) {
    const difficulty = needfixDifficulty(entry);
    const button = createElement("button", "needfix-list-item");
    button.type = "button";
    button.dataset.needfixId = String(entry.id || "");
    const heading = createElement("span", "needfix-list-heading");
    heading.append(
      createElement("strong", "", String(entry.title || entry.id || "Untitled")),
    );
    const workStateLabel = entry.work_state ? needfixWorkStateLabel(entry.work_state) : "";
    if (entry.work_state) {
      const finished = needfixIsFinished(entry);
      const badge = createElement(
        "span",
        `work-state-badge work-state-${String(entry.work_state)} ${finished ? "work-state-finished" : "work-state-open"}`,
        workStateLabel,
      );
      badge.title = finished ? "Finished: no longer open work" : "Open work";
      heading.appendChild(badge);
    }
    const statusLabel = stateLabelText(entry.status || "captured");
    if (statusLabel !== workStateLabel) {
      heading.appendChild(createElement("span", `status-badge status-${String(entry.status || "captured")}`, statusLabel));
    }
    button.append(
      heading,
      createElement("span", "needfix-list-meta", `${String(entry.id || "")} · ${String(entry.kind || "other")} · ${String(entry.severity || "medium")} impact · ${difficulty.label} difficulty (${difficulty.score}) · readiness ${numberValue(entry.readiness_score)}`),
    );
    button.title = `Difficulty: ${difficulty.label} (${difficulty.score}/100), ${difficulty.source}. Severity remains impact, not effort.`;
    fragment.appendChild(button);
  }
  elements.needfixList.replaceChildren(fragment);
}

function renderNeedfix(payload) {
  if (!payload || payload.ok === false) {
    state.needfixEntries = [];
    state.needfixFinished = [];
    state.needfixByWorkState = null;
    elements.needfixSummary.textContent = (payload && payload.error) || "NeedFix unavailable";
    renderNeedfixList();
    return;
  }
  state.needfixEntries = asArray(payload.entries);
  state.needfixFinished = asArray(payload.finished_entries);
  state.needfixByWorkState = payload.by_work_state && typeof payload.by_work_state === "object" ? payload.by_work_state : null;
  elements.needfixSummary.textContent = `${formatCount(payload.count)} shown${payload.truncated ? " · more available" : ""}`;
  renderNeedfixList();
}

function humanizeJsonKey(value) {
  return String(value || "value")
    .replace(/_/g, " ")
    .replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function parseJsonLike(value) {
  if (typeof value !== "string") return value;
  const trimmed = value.trim();
  if (!trimmed || !["{", "["].includes(trimmed[0])) return value;
  try {
    return JSON.parse(trimmed);
  } catch {
    return value;
  }
}

function jsonScalarText(value) {
  if (value === null || value === undefined) return "Not set";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (typeof value === "number") return new Intl.NumberFormat().format(value);
  const text = String(value);
  if (/^\d{4}-\d{2}-\d{2}T/.test(text)) {
    const date = new Date(text);
    if (!Number.isNaN(date.getTime())) return date.toLocaleString();
  }
  return text || "Empty";
}

function appendJsonNode(parent, key, rawValue, depth = 0) {
  const value = parseJsonLike(rawValue);
  if (Array.isArray(value)) {
    const group = createElement("details", "json-tree-group");
    group.open = depth < 1;
    group.appendChild(createElement("summary", "", `${humanizeJsonKey(key)} · ${value.length} item${value.length === 1 ? "" : "s"}`));
    const body = createElement("div", "json-tree-children");
    if (!value.length) body.appendChild(createElement("span", "json-empty", "No entries"));
    value.forEach((item, index) => appendJsonNode(body, `Item ${index + 1}`, item, depth + 1));
    group.appendChild(body);
    parent.appendChild(group);
    return;
  }
  if (value && typeof value === "object") {
    const entries = Object.entries(value);
    const group = createElement("details", "json-tree-group");
    group.open = depth < 1;
    group.appendChild(createElement("summary", "", `${humanizeJsonKey(key)} · ${entries.length} field${entries.length === 1 ? "" : "s"}`));
    const body = createElement("div", "json-tree-children");
    if (!entries.length) body.appendChild(createElement("span", "json-empty", "No fields"));
    for (const [childKey, childValue] of entries) appendJsonNode(body, childKey, childValue, depth + 1);
    group.appendChild(body);
    parent.appendChild(group);
    return;
  }
  const row = createElement("div", "json-field-row");
  row.append(
    createElement("span", "json-field-key", humanizeJsonKey(key)),
    createElement("span", `json-field-value json-${typeof value}`, jsonScalarText(value)),
  );
  parent.appendChild(row);
}

function appendNeedfixObject(parent, title, value, open = false) {
  const section = createElement("details", "needfix-object");
  section.open = open;
  section.appendChild(createElement("summary", "", title));
  const visualizer = createElement("div", "json-visualizer");
  const parsed = parseJsonLike(value);
  if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
    const entries = Object.entries(parsed);
    if (!entries.length) visualizer.appendChild(createElement("span", "json-empty", "No structured data"));
    for (const [key, childValue] of entries) appendJsonNode(visualizer, key, childValue);
  } else if (Array.isArray(parsed)) {
    if (!parsed.length) visualizer.appendChild(createElement("span", "json-empty", "No entries"));
    parsed.forEach((item, index) => appendJsonNode(visualizer, `Item ${index + 1}`, item));
  } else {
    appendJsonNode(visualizer, "Value", parsed);
  }
  section.appendChild(visualizer);
  parent.appendChild(section);
}

const STORED_LEAD_KEYS = ["lesson", "summary", "root_cause", "invariant", "reason", "message", "title", "text", "content"];

// A stored entry that is a JSON object reads as its lesson (or its short
// scalar fields) with every field kept one click away; anything else prints
// as the text it is. Content only goes in through textContent.
function appendStoredText(article, text) {
  const value = parseJsonLike(text);
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    article.appendChild(createElement("p", "memory-value", String(text || "")));
    return;
  }
  let lead = STORED_LEAD_KEYS.map((key) => value[key]).find((item) => typeof item === "string" && item.trim());
  if (!lead) {
    lead = Object.entries(value)
      .filter(([key, item]) => !/^schema_id$|_id$|_sha256$/.test(key)
        && (typeof item === "number" || typeof item === "boolean" || (typeof item === "string" && item.trim() && item.length <= 80)))
      .map(([, item]) => String(item))
      .join(" · ");
  }
  if (lead) article.appendChild(createElement("p", "memory-value", lead));
  appendNeedfixObject(article, "All fields", value, false);
}

function appendNeedfixEvents(parent, events) {
  const section = createElement("details", "needfix-object needfix-events");
  section.appendChild(createElement("summary", "", `Audit events (${events.length})`));
  const timeline = createElement("div", "needfix-event-timeline");
  if (!events.length) timeline.appendChild(createElement("span", "json-empty", "No audit events"));
  for (const event of events) {
    const card = createElement("article", "needfix-event-card");
    const heading = createElement("div", "needfix-event-heading");
    heading.append(
      createElement("strong", "", humanizeJsonKey(event.event || event.type || "event")),
      createElement("time", "", jsonScalarText(event.created_at || event.timestamp || "")),
    );
    card.appendChild(heading);
    const details = { ...event };
    delete details.event;
    delete details.type;
    delete details.created_at;
    delete details.timestamp;
    const visualizer = createElement("div", "json-visualizer compact");
    for (const [key, value] of Object.entries(details)) appendJsonNode(visualizer, key, value);
    card.appendChild(visualizer);
    timeline.appendChild(card);
  }
  section.appendChild(timeline);
  parent.appendChild(section);
}

function needfixActionButton(label, action, className = "secondary-button") {
  const button = createElement("button", className, label);
  button.type = "button";
  button.dataset.needfixAction = action;
  return button;
}

function renderNeedfixDetail(payload) {
  if (!payload || payload.ok === false || !payload.item) {
    state.needfixDetail = null;
    elements.needfixDetailPanel.replaceChildren(createElement("div", "panel-list-empty", (payload && payload.error) || "NeedFix detail unavailable"));
    return;
  }
  const item = payload.item;
  state.needfixDetail = item;
  state.needfixConversionPreview = null;
  const fragment = document.createDocumentFragment();
  const heading = createElement("div", "needfix-detail-heading");
  heading.append(
    createElement("div", "", String(item.id || "")),
    createElement("h3", "", String(item.title || "Untitled")),
    createElement("span", `status-badge status-${String(item.status || "captured")}`, stateLabelText(item.status || "captured")),
  );
  fragment.appendChild(heading);
  fragment.appendChild(createElement("p", "needfix-description", String(item.description || "No description")));
  const metadata = createElement("dl", "metadata-grid needfix-metadata");
  for (const [label, value] of [
    ["Kind", item.kind], ["Severity", item.severity], ["Readiness", numberValue(item.readiness_score)],
    ["Scope", item.scope || asArray(item.scope_files).join(", ")], ["Tags", asArray(item.tags).join(", ")],
    ["Task", item.converted_task_id || "Not converted"], ["Updated", item.updated_at],
  ]) {
    metadata.append(createElement("dt", "", label), createElement("dd", "", String(value || "—")));
  }
  fragment.appendChild(metadata);
  const controls = createElement("div", "needfix-controls");
  controls.append(
    needfixActionButton("Triage", "triage"), needfixActionButton("Accept", "accept"),
    needfixActionButton("Defer", "defer"), needfixActionButton("Reject", "reject", "danger-button"),
    needfixActionButton("Duplicate", "duplicate"), needfixActionButton("Task planned", "task_planned"),
    needfixActionButton("Resolve", "resolve"),
    needfixActionButton("Resolve verified", "resolve_verified"),
    needfixActionButton("Archive", "archive"),
  );
  if (item.archived_at) controls.appendChild(needfixActionButton("Restore", "restore"));
  controls.append(needfixActionButton("Preview task", "convertPreview"), needfixActionButton("Purge", "purge", "danger-button"));
  fragment.appendChild(controls);
  const conversion = createElement("div", "needfix-conversion");
  conversion.id = "needfix-conversion";
  conversion.appendChild(createElement(
    "p",
    "",
    "Task conversion requires a preview. Paste the exact workforce launch contract; writable plans also require explicit outputs.",
  ));
  const planEditor = createElement("textarea", "needfix-plan-editor");
  planEditor.id = "needfix-task-plan";
  planEditor.rows = 6;
  planEditor.placeholder = '{"runner":"deepseek_v4-pro","topic":"needfix_fix","required_outputs":["src/file.py"]}';
  conversion.appendChild(planEditor);
  fragment.appendChild(conversion);
  appendNeedfixObject(fragment, "Provenance", item.provenance, true);
  appendNeedfixObject(fragment, "Evidence", item.evidence, true);
  appendNeedfixEvents(fragment, asArray(payload.events));
  elements.needfixDetailPanel.replaceChildren(fragment);
}

function renderNeedfixAction(payload) {
  if (!payload || payload.ok === false) {
    showToast((payload && payload.error) || "NeedFix action failed");
    return;
  }
  const tool = String(payload.server_tool || "");
  if (tool.endsWith("_convert_preview")) {
    state.needfixConversionPreview = payload;
    const box = document.querySelector("#needfix-conversion");
    if (box) {
      const preview = createElement("div", "json-visualizer needfix-conversion-preview");
      for (const [key, value] of Object.entries(payload)) appendJsonNode(preview, key, value);
      box.replaceChildren(preview, needfixActionButton("Confirm task creation", "convertCommit", "primary-button"));
    }
    return;
  }
  showToast("NeedFix updated");
  if (payload.item) renderNeedfixDetail({ ok: true, item: payload.item, events: [] });
  requestNeedfixList();
}

function requestRoadmapList() {
  vscode.postMessage({
    type: "requestRoadmap",
    status: String(elements.roadmapStatusFilter.value || ""),
    includeArchived: Boolean(elements.roadmapIncludeArchived.checked),
  });
}

function requestWaveMiniRoadmap() {
  state.waveMiniRoadmapRequested = true;
  state.waveMiniRoadmapWaitingFor = null;
  state.waveMiniRoadmapGeneration = (state.waveMiniRoadmapGeneration || 0) + 1;
  state.waveMiniRoadmapTaskStates = state.snapshot ? waveTaskStates(state.snapshot, state.tasks) : null;
  vscode.postMessage({
    type: "requestRoadmap",
    purpose: "waveMiniRoadmap",
    status: "",
    includeArchived: false,
    waveGeneration: state.waveMiniRoadmapGeneration,
  });
}

// Open popover only: a task-state change the wave depends on restarts the generation-guarded cycle once.
function refreshWaveMiniRoadmapOnTaskChange() {
  if (!elements.waveMiniRoadmap || !elements.waveMiniRoadmap.open) return;
  const current = waveTaskStates(state.snapshot, state.tasks);
  const baseline = state.waveMiniRoadmapTaskStates;
  if (!baseline) {
    state.waveMiniRoadmapTaskStates = current;
    return;
  }
  const watched = waveWatchedTaskIds(state.waveMiniRoadmapCurrent, state.waveMiniRoadmapEntries, state.waveMiniRoadmapDetail);
  if (watched && waveTaskStatesChanged(baseline, current, watched)) requestWaveMiniRoadmap();
}

// A per-popup monotonic generation tags each wave list/detail request; the
// extension bridge echoes it back as `correlation`. Responses from superseded
// cycles are ignored so a stale in-flight detail can never poison a newer cycle.
function waveCycleCurrent(correlation) {
  if (correlation === undefined || correlation === null) return true;
  return correlation === state.waveMiniRoadmapGeneration;
}

function renderWaveMiniRoadmapList(payload, correlation) {
  if (!waveCycleCurrent(correlation)) return;
  if (!payload || payload.ok === false) {
    state.waveMiniRoadmapEntries = [];
    state.waveMiniRoadmapCurrent = null;
    state.waveMiniRoadmapDetail = null;
    state.waveMiniRoadmapWaitingFor = null;
    state.waveMiniRoadmapRequested = false;
    renderWaveMiniRoadmap(state.snapshot);
    return;
  }
  state.waveMiniRoadmapEntries = asArray(payload.entries);
  state.waveMiniRoadmapCurrent = payload.current_wave && typeof payload.current_wave === "object"
    ? payload.current_wave
    : null;
  reconcileWaveMiniRoadmap();
}

// Detail is fetched for the server's exact current_wave.wave_id only, never a locally ranked row.
function reconcileWaveMiniRoadmap() {
  if (!state.waveMiniRoadmapRequested) return;
  const current = state.waveMiniRoadmapCurrent;
  if (!waveCurrentReady(current) || waveCurrentEntries(current, state.waveMiniRoadmapEntries).length > 1) {
    state.waveMiniRoadmapDetail = null;
    state.waveMiniRoadmapWaitingFor = null;
    state.waveMiniRoadmapRequested = false;
    renderWaveMiniRoadmap(state.snapshot);
    return;
  }
  if (state.waveMiniRoadmapWaitingFor !== null) return;
  state.waveMiniRoadmapWaitingFor = current.wave_id;
  vscode.postMessage({
    type: "requestRoadmapDetail",
    roadmapId: current.wave_id,
    purpose: "waveMiniRoadmap",
    waveGeneration: state.waveMiniRoadmapGeneration,
  });
}

function renderRoadmapList() {
  const query = String(elements.roadmapSearch.value || "").trim().toLocaleLowerCase();
  const rows = state.roadmapEntries.filter((entry) => !query || [
    entry.id, entry.title, entry.status, entry.priority, entry.milestone,
    asArray(entry.needfix_ids).join(" "), asArray(entry.task_ids).join(" "),
  ].some((value) => String(value || "").toLocaleLowerCase().includes(query)));
  if (!rows.length) {
    elements.roadmapList.replaceChildren(createElement("div", "panel-list-empty", query ? "No matching Roadmap outcomes" : "Roadmap is empty"));
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const entry of rows) {
    const button = createElement("button", "needfix-list-item");
    button.type = "button";
    button.dataset.roadmapId = String(entry.id || "");
    const heading = createElement("span", "needfix-list-heading");
    heading.append(
      createElement("strong", "", String(entry.title || entry.id || "Untitled")),
      createElement("span", `status-badge status-${String(entry.status || "proposed")}`, stateLabelText(entry.status || "proposed")),
    );
    button.append(
      heading,
      createElement("span", "needfix-list-meta", `${String(entry.id || "")} · ${String(entry.priority || "medium")} · ${String(entry.milestone || "No milestone")} · ${asArray(entry.task_ids).length} tasks · ${asArray(entry.dependency_blockers).length} blockers`),
    );
    fragment.appendChild(button);
  }
  elements.roadmapList.replaceChildren(fragment);
}

function renderRoadmap(payload) {
  if (!payload || payload.ok === false) {
    state.roadmapEntries = [];
    elements.roadmapSummary.textContent = (payload && payload.error) || "Roadmap unavailable";
  } else {
    state.roadmapEntries = asArray(payload.entries);
    elements.roadmapSummary.textContent = `${formatCount(payload.active)} active · ${formatCount(payload.total)} outcomes`;
  }
  renderRoadmapList();
}

function renderRoadmapDetail(payload) {
  if (!payload || payload.ok === false || !payload.item) {
    state.roadmapDetail = null;
    elements.roadmapDetailPanel.replaceChildren(createElement("div", "panel-list-empty", (payload && payload.error) || "Roadmap detail unavailable"));
    return;
  }
  const item = payload.item;
  state.roadmapDetail = item;
  const fragment = document.createDocumentFragment();
  const heading = createElement("div", "needfix-detail-heading");
  heading.append(
    createElement("div", "", String(item.id || "")),
    createElement("h3", "", String(item.title || "Untitled")),
    createElement("span", `status-badge status-${String(item.status || "proposed")}`, stateLabelText(item.status || "proposed")),
  );
  fragment.appendChild(heading);
  fragment.appendChild(createElement("p", "needfix-description", String(item.outcome || "No outcome stated")));
  const metadata = createElement("dl", "metadata-grid needfix-metadata");
  for (const [label, value] of [
    ["Priority", item.priority], ["Milestone", item.milestone || "—"],
    ["Dependency ready", item.dependency_ready ? "Yes" : "No"], ["Updated", item.updated_at],
  ]) metadata.append(createElement("dt", "", label), createElement("dd", "", String(value || "—")));
  fragment.appendChild(metadata);
  appendNeedfixObject(fragment, "Acceptance criteria", item.acceptance, true);
  appendNeedfixObject(fragment, "NeedFix links", item.needfix_ids, true);
  appendNeedfixObject(fragment, "Task DAG links", item.tasks || item.task_ids, true);
  appendNeedfixObject(fragment, "Dependencies", { depends_on: item.depends_on, blockers: item.dependency_blockers }, true);
  appendNeedfixObject(fragment, "Provenance", item.provenance, false);
  appendNeedfixObject(fragment, "Evidence references", item.evidence_refs, false);
  appendNeedfixEvents(fragment, asArray(payload.events));
  elements.roadmapDetailPanel.replaceChildren(fragment);
}

// WorkHub Mail popup (read-only). Mail text and peer labels come from other
// machines: every such field reaches the DOM through createElement/textContent.
function hubMailIdPrefix(value) {
  return String(value || "").replace(/^repo_/, "").slice(0, 8);
}

function hubMailNodeLabel(node) {
  const value = node && typeof node === "object" ? node : {};
  return `${String(value.machine_label || "unnamed")} · ${hubMailIdPrefix(value.machine_id) || "????????"}`;
}

function hubMailHubLabel(hub) {
  const value = hub && typeof hub === "object" ? hub : {};
  return `${String(value.repo_name || "unnamed")} · ${hubMailIdPrefix(value.hub_id) || "????????"}`;
}

function requestHubMail() {
  vscode.postMessage({
    type: "requestHubMail",
    includeArchived: Boolean(elements.mailIncludeArchived.checked),
  });
}

function renderHubMailListener(listener) {
  const value = listener && typeof listener === "object" ? listener : {};
  if (value.state !== "running") {
    elements.mailListener.textContent = "Listener: stopped";
    return;
  }
  elements.mailListener.textContent = `Listener: running on ${String(value.bind || "?")} · pid ${String(value.pid || "?")}${value.tls ? " · TLS" : ""}`;
}

function renderHubMailInbox(mails) {
  if (!mails.length) {
    elements.mailInboxList.replaceChildren(createElement("div", "panel-list-empty", "Inbox is empty"));
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const mail of mails) {
    const button = createElement("button", "needfix-list-item");
    button.type = "button";
    button.dataset.mailId = String(mail.message_id || "");
    const heading = createElement("span", "needfix-list-heading");
    heading.append(
      createElement("strong", "", String(mail.subject || "(no subject)")),
      createElement("span", "status-badge", String(mail.kind || "mail")),
    );
    const meta = [`from ${hubMailHubLabel(mail.from_hub)}`];
    if (mail.from_node) meta.push(`on ${hubMailNodeLabel(mail.from_node)}`);
    meta.push(String(mail.created_at || ""));
    if (mail.status) meta.push(String(mail.status));
    if (mail.in_reply_to) meta.push("reply");
    meta.push(`${formatCount(mail.attachment_count)} attachments`);
    button.append(heading, createElement("span", "needfix-list-meta", meta.join(" · ")));
    fragment.appendChild(button);
  }
  elements.mailInboxList.replaceChildren(fragment);
}

function renderHubMailPeers(peers) {
  if (!peers.length) {
    elements.mailPeersList.replaceChildren(createElement("div", "panel-list-empty", "No paired machines"));
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const peer of peers) {
    const row = createElement("div", "mail-peer");
    row.append(
      createElement("strong", "", hubMailNodeLabel(peer)),
      createElement("span", "needfix-list-meta", `${String(peer.address || "no address")} · last seen ${String(peer.last_seen || "never")}${peer.tls_pinned ? " · TLS pinned" : ""}`),
    );
    const hubs = createElement("ul", "mail-peer-hubs");
    for (const hub of asArray(peer.hubs)) hubs.appendChild(createElement("li", "", hubMailHubLabel(hub)));
    if (!asArray(peer.hubs).length) hubs.appendChild(createElement("li", "", "No hubs advertised"));
    row.appendChild(hubs);
    if (peer.machine_id) row.appendChild(hubMailPeerButton("Forget", "forget", { peerId: String(peer.machine_id) }));
    fragment.appendChild(row);
  }
  elements.mailPeersList.replaceChildren(fragment);
}

function renderHubMail(payload) {
  if (!payload || payload.ok === false) {
    elements.mailSummary.textContent = (payload && payload.error) ? String(payload.error) : "WorkHub Mail unavailable";
    renderHubMailInbox([]);
    renderHubMailPeers([]);
    renderHubMailListener(null);
    return;
  }
  const outbound = payload.outbound && typeof payload.outbound === "object" ? payload.outbound : {};
  const parts = [
    `${hubMailHubLabel(payload.hub)} on ${hubMailNodeLabel(payload.node)}`,
    `${formatCount(payload.total)} mail`,
    `${formatCount(payload.invalid_count)} invalid`,
    `${formatCount(payload.quarantined_count)} quarantined`,
    `${formatCount(outbound.queued)} queued`,
    `${formatCount(outbound.delivery_failed)} delivery failed`,
  ];
  if (payload.scan_truncated) parts.push(`partial scan · ${formatCount(payload.unscanned_count)} unscanned`);
  elements.mailSummary.textContent = parts.join(" · ");
  renderHubMailInbox(asArray(payload.mails));
  renderHubMailPeers(asArray(payload.peers));
  renderHubMailListener(payload.listener);
}

function renderHubMailDetail(payload) {
  if (!payload || payload.ok === false || !payload.mail) {
    elements.mailDetailPanel.replaceChildren(createElement("div", "panel-list-empty", (payload && payload.error) ? String(payload.error) : "Mail unavailable"));
    return;
  }
  const mail = payload.mail;
  const fragment = document.createDocumentFragment();
  const heading = createElement("div", "needfix-detail-heading");
  heading.append(
    createElement("div", "", "Untrusted mail from another hub"),
    createElement("h3", "", String(mail.subject || "(no subject)")),
    createElement("span", "status-badge", String(mail.kind || "mail")),
  );
  fragment.appendChild(heading);
  const metadata = createElement("dl", "metadata-grid needfix-metadata");
  for (const [label, value] of [
    ["From hub", hubMailHubLabel(mail.from_hub)],
    ["From machine", mail.from_node ? hubMailNodeLabel(mail.from_node) : "this machine"],
    ["Created", mail.created_at], ["Status", mail.status], ["Fixed in", mail.fixed_in],
    ["In reply to", mail.in_reply_to], ["Box", mail.box], ["Message id", mail.message_id],
  ]) metadata.append(createElement("dt", "", label), createElement("dd", "", String(value || "—")));
  fragment.appendChild(metadata);
  fragment.appendChild(createElement("pre", "mail-body", String(mail.body || "")));
  for (const attachment of asArray(mail.attachments)) {
    fragment.appendChild(createElement("div", "mail-attachment-name", String(attachment.name || "attachment")));
    fragment.appendChild(createElement("pre", "mail-body", String(attachment.text || "")));
  }
  elements.mailDetailPanel.replaceChildren(fragment);
}

// Code-free pairing controls. The only value an owner compares is the SAS both
// screens show. Each request goes to the host, which calls the dashboard peers
// tool; every label and address from the network lands in textContent only.
const HUB_MAIL_PEERS_PENDING = {
  discover: "Looking for machines on the network",
  pair: "Sending the pairing request",
  accept: "Accepting the request",
  reject: "Closing the request",
  forget: "Forgetting the machine",
};

function hubMailAddressValid(address) {
  const match = /^(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]+):(\d{1,5})$/.exec(address);
  return Boolean(match) && Number(match[1]) >= 1 && Number(match[1]) <= 65535;
}

function requestHubMailPeers(action, fields = {}) {
  elements.mailPeersResult.textContent = HUB_MAIL_PEERS_PENDING[action] || "Working";
  vscode.postMessage({ type: "hubMailPeers", action, ...fields });
}

function requestHubMailManualPair() {
  const address = String(elements.mailPairAddress.value || "").trim();
  if (!hubMailAddressValid(address)) {
    elements.mailPeersResult.textContent = "Enter the other machine as host:port";
    return;
  }
  requestHubMailPeers("pair", { address });
}

function hubMailPeerButtonClick(event) {
  const target = event.target && typeof event.target.closest === "function" ? event.target.closest("[data-mail-peer-action]") : null;
  if (!target) return;
  const action = target.dataset.mailPeerAction;
  if (action === "pair") requestHubMailPeers(action, { address: target.dataset.address || "" });
  else if (action === "accept" || action === "reject") requestHubMailPeers(action, { requestId: target.dataset.requestId || "" });
  else if (action === "forget") requestHubMailPeers(action, { peerId: target.dataset.peerId || "" });
}

function hubMailPeerButton(label, action, data) {
  const button = createElement("button", "mail-peer-button", label);
  button.type = "button";
  button.dataset.mailPeerAction = action;
  Object.assign(button.dataset, data || {});
  return button;
}

function renderHubMailFound(found) {
  if (!found.length) {
    elements.mailFoundList.replaceChildren(createElement("div", "panel-list-empty", "No machines found. Use Find machines, or enter host:port"));
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const entry of found) {
    const row = createElement("div", "mail-peer");
    const meta = [String(entry.address || "no address"), entry.paired ? "already paired" : "not paired"];
    if (entry.address_changed) meta.push("address changed");
    row.append(
      createElement("strong", "", hubMailNodeLabel(entry)),
      createElement("span", "needfix-list-meta", meta.join(" · ")),
    );
    if (!entry.paired && entry.address) row.appendChild(hubMailPeerButton("Pair", "pair", { address: String(entry.address) }));
    fragment.appendChild(row);
  }
  elements.mailFoundList.replaceChildren(fragment);
}

function renderHubMailRequests(requests) {
  if (!requests.length) {
    elements.mailRequestsList.replaceChildren(createElement("div", "panel-list-empty", "No pending pairing requests"));
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const request of requests) {
    const incoming = request.direction === "incoming";
    const sas = String(request.sas || "");
    const requestId = String(request.request_id || "");
    const row = createElement("div", "mail-peer mail-request");
    row.append(
      createElement("strong", "", `${incoming ? "Request from" : "Request to"} ${hubMailNodeLabel(request)}`),
      createElement("span", "needfix-list-meta", `${String(request.address || "no address")} · expires ${String(request.expires_at || "?")}`),
      createElement("div", "mail-sas", sas ? `Both screens must show ${sas}` : "Waiting for the other machine"),
    );
    if (incoming && sas) {
      row.append(
        hubMailPeerButton("Accept", "accept", { requestId }),
        hubMailPeerButton("Reject", "reject", { requestId }),
      );
    } else {
      row.appendChild(hubMailPeerButton(incoming ? "Reject" : "Cancel", "reject", { requestId }));
    }
    fragment.appendChild(row);
  }
  elements.mailRequestsList.replaceChildren(fragment);
}

function hubMailActionError(payload) {
  return (payload && payload.error) ? String(payload.error) : "unavailable";
}

function renderHubMailAction(action, payload) {
  if (action !== "peers") return;
  const value = payload && typeof payload === "object" ? payload : {};
  const verb = String(value.action || "request");
  const result = elements.mailPeersResult;
  if (!payload || value.ok === false) {
    result.textContent = `Hub mail ${verb} failed: ${hubMailActionError(value)}`;
    return;
  }
  if (verb === "requests") {
    renderHubMailRequests(asArray(value.requests));
  } else if (verb === "discover") {
    const found = asArray(value.found);
    renderHubMailFound(found);
    result.textContent = `${formatCount(found.length)} machine(s) found`;
  } else if (verb === "pair") {
    result.textContent = `Request sent to ${hubMailNodeLabel(value.peer)}. Ask its owner to accept it once their screen shows ${String(value.sas || "?")}`;
  } else if (verb === "accept") {
    const pending = value.confirm === "pending" ? ` · the other machine has not confirmed yet${value.confirm_error ? ` (${String(value.confirm_error)})` : ""}` : "";
    result.textContent = `Paired with ${hubMailNodeLabel(value.peer)}${pending}`;
  } else if (verb === "reject") {
    result.textContent = "Request closed";
  } else if (verb === "forget") {
    result.textContent = "Machine forgotten";
  }
}
// End WorkHub Mail popup.

function renderWaveMiniRoadmapDetail(payload, correlation) {
  if (!waveCycleCurrent(correlation)) return;
  if (!payload || payload.ok === false || !payload.item) {
    state.waveMiniRoadmapDetail = null;
    state.waveMiniRoadmapWaitingFor = null;
    state.waveMiniRoadmapRequested = false;
    renderWaveMiniRoadmap(state.snapshot);
    return;
  }
  state.waveMiniRoadmapDetail = payload.item;
  // The detail's projection is the newer server verdict; if the current wave moved
  // mid-cycle it no longer names this detail and the popup renders UNKNOWN.
  if (Object.prototype.hasOwnProperty.call(payload, "current_wave")) {
    state.waveMiniRoadmapCurrent = payload.current_wave && typeof payload.current_wave === "object"
      ? payload.current_wave
      : null;
  }
  state.waveMiniRoadmapWaitingFor = null;
  state.waveMiniRoadmapRequested = false;
  renderWaveMiniRoadmap(state.snapshot);
}

function taskSignalRow(task, badgeText, badgeClass) {
  const row = createElement("div", "signal-row");
  const top = createElement("div", "signal-topline");
  const button = createElement("button", "task-link signal-title", task.task_id || "Unknown task");
  button.type = "button";
  if (task.task_id) {
    button.dataset.taskId = String(task.task_id);
  }
  top.append(button, createElement("span", `signal-badge ${badgeClass || ""}`, badgeText));
  row.appendChild(top);
  const meta = [task.topic, task.runner || task.claimed_by].filter(Boolean).join(" | ");
  if (meta) {
    row.appendChild(createElement("span", "signal-meta", meta));
  }
  return row;
}

function renderReturns(snapshot) {
  const inbox = snapshot.completion_inbox || {};
  const reviewQueue = asArray(inbox.review_queue);
  elements.returnTab.title = `${reviewQueue.length} worker return${reviewQueue.length === 1 ? "" : "s"} awaiting review`;
  elements.returnTab.setAttribute("aria-label", `Returns, ${elements.returnTab.title}`);
  const topics = Array.from(new Set(reviewQueue.map((item) => String(item.topic || "unknown")))).sort();
  const runners = Array.from(new Set(reviewQueue.map((item) => String(item.runner || item.claimed_by || "unassigned")))).sort();
  replaceSelectOptions(elements.returnTopic, topics, "All topics", state.returnTopic);
  replaceSelectOptions(elements.returnRunner, runners, "All runners", state.returnRunner);
  state.returnTopic = elements.returnTopic.value;
  state.returnRunner = elements.returnRunner.value;
  const needle = state.returnSearch.trim().toLocaleLowerCase();
  const filtered = reviewQueue.filter((item) => {
    const topic = String(item.topic || "unknown");
    const runner = String(item.runner || item.claimed_by || "unassigned");
    if (state.returnTopic !== "all" && topic !== state.returnTopic) return false;
    if (state.returnRunner !== "all" && runner !== state.returnRunner) return false;
    if (!needle) return true;
    return [item.task_id, item.objective, item.validation_status, topic, runner]
      .some((value) => String(value || "").toLocaleLowerCase().includes(needle));
  });
  if (reviewQueue.length === 0) {
    state.returnPage = 0;
    elements.returnPage.textContent = "0 / 0";
    elements.returnPrevious.disabled = true;
    elements.returnNext.disabled = true;
    elements.returnList.replaceChildren(createElement("div", "panel-list-empty", "No worker returns awaiting review"));
    return;
  }
  const pageCount = Math.max(1, Math.ceil(filtered.length / state.returnPageSize));
  state.returnPage = Math.min(state.returnPage, pageCount - 1);
  const start = state.returnPage * state.returnPageSize;
  const page = filtered.slice(start, start + state.returnPageSize);
  elements.returnPage.textContent = `${filtered.length ? state.returnPage + 1 : 0} / ${filtered.length ? pageCount : 0} · ${filtered.length} shown`;
  elements.returnPrevious.disabled = state.returnPage <= 0;
  elements.returnNext.disabled = state.returnPage >= pageCount - 1 || filtered.length === 0;
  if (!page.length) {
    elements.returnList.replaceChildren(createElement("div", "panel-list-empty", "No matching worker returns"));
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const item of page) {
    const row = taskSignalRow(item, stateLabelText(item.validation_status || "review"), validationClass(item.validation_status));
    if (item.objective) {
      row.appendChild(createElement("span", "signal-message", item.objective));
    }
    fragment.appendChild(row);
  }
  elements.returnList.replaceChildren(fragment);
}

function renderRuns(snapshot) {
  const report = snapshot.agent_processes || {};
  const runs = asArray(report.processes);
  elements.runTab.title = `${runs.length} process run${runs.length === 1 ? "" : "s"}`;
  elements.runTab.setAttribute("aria-label", `Runs, ${elements.runTab.title}`);
  if (runs.length === 0) {
    elements.runList.replaceChildren(createElement("div", "panel-list-empty", "No MCP-launched agent runs"));
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const run of runs.slice(0, 60)) {
    const stateName = run.observed_state || run.state || "unknown";
    const stateClass = ["review_ready", "accepted", "exited"].includes(stateName)
      ? "pass"
      : ["blocked", "timed_out", "monitor_error", "exited_without_review"].includes(stateName)
        ? "fail"
        : stateName === "running" ? "" : "stale";
    const row = taskSignalRow(run, stateLabelText(stateName), stateClass);
    const details = [
      run.adapter_id,
      run.model,
      run.observed_state && run.state ? `event ${run.state}` : "",
      run.pid ? `pid ${run.pid}` : "",
      run.exit_code !== undefined ? `exit ${run.exit_code}` : "",
    ]
      .filter(Boolean)
      .join(" | ");
    if (details) {
      row.appendChild(createElement("span", "signal-message", details));
    }
    if (run.blocked_reason || run.error) {
      row.appendChild(createElement("span", "signal-message", run.blocked_reason || run.error));
    }
    fragment.appendChild(row);
  }
  elements.runList.replaceChildren(fragment);
}

function renderWarnings(snapshot) {
  const warnings = snapshot.warnings || {};
  const sourceErrors = asArray(snapshot.errors);
  const rows = [];

  for (const item of asArray(warnings.stale)) {
    rows.push({ type: "stale", item });
  }
  for (const item of asArray(warnings.collisions)) {
    rows.push({ type: "collision", item });
  }
  for (const item of asArray(warnings.runner_mismatches)) {
    rows.push({ type: "mismatch", item });
  }
  for (const item of sourceErrors) {
    rows.push({ type: "source", item });
  }

  elements.warningTab.title = `${rows.length} active warning${rows.length === 1 ? "" : "s"}`;
  elements.warningTab.setAttribute("aria-label", `Warnings, ${elements.warningTab.title}`);
  if (rows.length === 0) {
    elements.warningList.replaceChildren(createElement("div", "panel-list-empty", "No active warnings"));
    return;
  }

  const fragment = document.createDocumentFragment();
  for (const warning of rows.slice(0, 60)) {
    const item = warning.item || {};
    if (warning.type === "stale") {
      const row = taskSignalRow(item, `${numberValue(item.stale_hours).toFixed(1)}h`, "stale");
      row.classList.add("warning");
      row.appendChild(createElement("span", "signal-message", `Last activity ${formatRelativeTime(item.last_activity_at)}`));
      fragment.appendChild(row);
      continue;
    }
    const row = createElement("div", `signal-row ${warning.type === "source" ? "error" : "warning"}`);
    const top = createElement("div", "signal-topline");
    if (warning.type === "collision") {
      top.append(
        createElement("span", "signal-title", item.file || "Write-path collision"),
        createElement("span", "signal-badge fail", "collision"),
      );
      row.append(top, createElement("span", "signal-message", asArray(item.conflicting_tasks).join(", ") || "Conflicting active tasks"));
    } else if (warning.type === "mismatch") {
      const taskButton = createElement("button", "task-link signal-title", item.task_id || "Runner mismatch");
      taskButton.type = "button";
      if (item.task_id) {
        taskButton.dataset.taskId = String(item.task_id);
      }
      top.append(taskButton, createElement("span", "signal-badge fail", "mismatch"));
      row.append(top, createElement("span", "signal-message", item.warning || "Runner and task batch tokens differ"));
    } else {
      top.append(
        createElement("span", "signal-title", item.source || "Read source"),
        createElement("span", "signal-badge fail", "source"),
      );
      row.append(top, createElement("span", "signal-message", item.message || "Source unavailable"));
    }
    fragment.appendChild(row);
  }
  elements.warningList.replaceChildren(fragment);
}

// NF-2026-02966: a snapshot post is either every slice ("full": first paint,
// reload, rebind, refresh) or only the top-level slices that changed ("delta").
// A delta is merged into the held snapshot and renderSnapshot re-renders only
// the panels that read a changed slice; the result is the one a full re-render
// of the merged snapshot would produce.
//
// Which slices a panel reads is recorded while it renders, through a Proxy over
// the snapshot, so the dependency list can never drift from the renderer's body.
// A panel with no record (never rendered, or its last render threw) always
// renders, and so does every panel after a full snapshot or an offline notice.
const snapshotPanelReads = new Map();
let snapshotRenderDirty = false;
const SNAPSHOT_ALL_SLICES = "*";

function trackSnapshotReads(snapshot, reads) {
  const note = (key) => {
    if (typeof key === "string") reads.add(key);
  };
  return new Proxy(snapshot, {
    get(target, key, receiver) {
      note(key);
      return Reflect.get(target, key, receiver);
    },
    has(target, key) {
      note(key);
      return Reflect.has(target, key);
    },
    getOwnPropertyDescriptor(target, key) {
      note(key);
      return Reflect.getOwnPropertyDescriptor(target, key);
    },
    ownKeys(target) {
      reads.add(SNAPSHOT_ALL_SLICES);
      return Reflect.ownKeys(target);
    },
  });
}

function snapshotPanelStale(name, changed) {
  if (!changed) return true;
  const reads = snapshotPanelReads.get(name);
  if (!reads) return true;
  if (reads.has(SNAPSHOT_ALL_SLICES)) return changed.size > 0;
  for (const key of changed) {
    if (reads.has(key)) return true;
  }
  return false;
}

// Renders one panel when a slice it read changed (or `force`), recording what it
// read this time. state.snapshot is the tracked view for the call, so a helper
// that reads the held snapshot instead of its argument is recorded too.
function runSnapshotPanel(name, snapshot, changed, render, force) {
  if (!force && !snapshotPanelStale(name, changed)) return false;
  snapshotPanelReads.delete(name);
  const reads = new Set();
  const held = state.snapshot;
  const tracked = trackSnapshotReads(snapshot, reads);
  state.snapshot = tracked;
  try {
    render(tracked);
  } finally {
    state.snapshot = held;
  }
  snapshotPanelReads.set(name, reads);
  return true;
}

// The storage gate trusts the backend's explicit not_initialized flag.
// Only the exact canonical schema-incomplete state also offers the existing
// bounded initialization action as an explicit storage upgrade.
function renderStorageState(snapshot) {
  const storage = snapshot && typeof snapshot.storage === "object" ? snapshot.storage : null;
  const ready = !storage || storage.ready !== false;
  const notInitialized = !ready && storage.not_initialized === true;
  const upgradeRequired = !ready
    && !notInitialized
    && storage.reason === "canonical_schema_incomplete";
  const actionable = notInitialized || upgradeRequired;
  elements.uninitializedAlert.hidden = ready;
  elements.uninitializedAlertHeading.textContent = notInitialized
    ? "AIWorkHub is not initialized for this repository"
    : upgradeRequired
      ? "AIWorkHub storage upgrade required"
      : "AIWorkHub storage is degraded";
  elements.uninitializedAlertMessage.textContent = "";
  elements.initializeButton.hidden = !actionable;
  elements.initializeButton.disabled = !actionable;
  elements.initializeButton.textContent = upgradeRequired
    ? "Upgrade AIWorkHub storage"
    : "Initialize AIWorkHub";
  if (notInitialized) {
    const reason = String(storage.reason || "uninitialized");
    elements.uninitializedAlertMessage.textContent = `Storage is not ready (${reason}). Initialize to create the canonical task store for this repository.`;
    setConnection("degraded", "Uninitialized");
  } else if (upgradeRequired) {
    elements.uninitializedAlertMessage.textContent = "The canonical task store schema is incomplete. Upgrade storage to restore this repository.";
    setConnection("degraded", "Storage upgrade required");
  } else if (!ready) {
    const reason = String(storage.reason || "unknown_storage_failure");
    elements.uninitializedAlertMessage.textContent = `Storage is degraded (${reason}).`;
    setConnection("degraded", `Storage degraded: ${reason}`);
  }
  return ready;
}

function renderSnapshot(snapshot, changedKeys) {
  // `changedKeys` is the list of top-level slices that differ from the snapshot
  // held before; null renders every panel.
  const changed = changedKeys && !snapshotRenderDirty ? new Set(changedKeys) : null;
  if (!changed) {
    snapshotPanelReads.clear();
    snapshotRenderDirty = false;
  }
  elements.offlineAlert.hidden = true;
  state.snapshot = snapshot;
  const panel = (name, render, force) => runSnapshotPanel(name, snapshot, changed, render, force);
  const tasksChanged = panel("tasks", (view) => {
    state.tasks = flattenTasks(view);
  });
  // The storage verdict gates source health and repaints the connection label;
  // the summary strip is the cheap always-visible header. Both always render.
  const storageReady = renderStorageState(snapshot);
  renderSummary(snapshot);
  panel("managerIdentity", (view) => renderManagerIdentity(view));
  panel("ownerEscalationBanner", (view) => renderOwnerEscalationBanner(view));
  panel("waveMiniRoadmap", (view) => renderWaveMiniRoadmap(view));
  panel("callbackObservability", (view) => renderCallbackObservability(view));
  if (storageReady) {
    panel("sourceHealth", (view) => renderSourceHealth(view));
  } else {
    // Not rendered now, so it must render the next time storage is ready.
    snapshotPanelReads.delete("sourceHealth");
  }
  panel("filterOptions", () => renderFilterOptions(), tasksChanged);
  panel("taskTable", () => renderTaskTable(), tasksChanged);
  panel("topicStats", (view) => renderStats(elements.topicStats, view.summaries && view.summaries.topics));
  panel("runnerStats", (view) => renderStats(elements.runnerStats, view.summaries && view.summaries.runners));
  panel("kpis", (view) => renderKpis(view));
  panel("usage", (view) => renderUsage(view));
  panel("planDag", (view) => renderPlanDag(view));
  panel("workforce", (view) => renderWorkforce(view));
  panel("toolUse", (view) => renderToolUse(view));
  panel("storage", (view) => renderStorage(view));
  panel("systemLogs", (view) => renderSystemLogs(view));
  panel("returns", (view) => renderReturns(view));
  panel("runs", (view) => renderRuns(view));
  panel("warnings", (view) => renderWarnings(view));
  // Cheap by construction: it stores a reference and writes two header
  // strings. The twelve panels are built only when the page is open, so the
  // snapshot render never waits on the charts page.
  applyHistorySnapshot(snapshot);
  // Last: it reads what every renderer above wrote, history included.
  renderHeaderSignals();
  if (state.selectedTaskId && !state.tasks.some((task) => String(task.task_id) === state.selectedTaskId)) {
    clearTaskDetail();
  }
}

// Applies one host "snapshot" message. Returns true when it rendered. A delta
// with no held snapshot to merge into (a reloaded page the host still believes
// is current) renders nothing and asks the host to re-post every slice.
function applySnapshotMessage(message) {
  const payload = message.payload;
  if (message.slice_mode !== "delta") {
    renderSnapshot(payload);
    return true;
  }
  if (!state.snapshot || !payload || typeof payload !== "object") {
    vscode.postMessage({ type: "refresh" });
    return false;
  }
  const merged = { ...state.snapshot, ...payload };
  const removed = Array.isArray(message.removed_slices) ? message.removed_slices.map(String) : [];
  for (const key of removed) delete merged[key];
  renderSnapshot(merged, [...Object.keys(payload), ...removed]);
  return true;
}

let toastTimer = null;
function showToast(message) {
  window.clearTimeout(toastTimer);
  elements.toast.textContent = message;
  elements.toast.hidden = false;
  toastTimer = window.setTimeout(() => {
    elements.toast.hidden = true;
  }, 5000);
}

function showOffline(reason) {
  elements.offlineAlert.hidden = false;
  elements.offlineAlertTitle.textContent = "MCP connection unavailable";
  elements.offlineAlertMessage.textContent = reason || "The Task MCP connection is unavailable.";
  setConnection("offline", "Offline");
  if (!state.snapshot) {
    elements.tableLoading.hidden = true;
    elements.tableEmpty.hidden = false;
    elements.tableEmpty.textContent = "Queue unavailable";
  }
}

function showSnapshotDelayed(reason) {
  elements.offlineAlert.hidden = false;
  elements.offlineAlertTitle.textContent = "Dashboard snapshot delayed";
  const detail = reason ? ` (${reason})` : "";
  elements.offlineAlertMessage.textContent =
    `Dashboard snapshot delayed${detail}; MCP connection remains available.`;
  setConnection("degraded", "Snapshot delayed");
}

function renderRuntimeInfo(info) {
  const payload = info && typeof info === "object" ? info : {};
  const extensionVersion = String(payload.extensionVersion || "unknown");
  const runtimeVersion = String(payload.runtimeVersion || "unavailable");
  const expectedMcpVersion = String(payload.expectedMcpVersion || "unknown");
  elements.extensionVersion.textContent = `Extension ${extensionVersion}`;
  elements.mcpRuntimeVersion.textContent = `MCP runtime ${runtimeVersion}`;
  if (payload.degraded || payload.reloadRequired) {
    elements.reloadAlert.hidden = false;
    const attempts = Number(payload.attempts || 0);
    const maxAttempts = Number(payload.maxAttempts || 3);
    if (elements.reloadAlertTitle) {
      elements.reloadAlertTitle.textContent = payload.repairAttempted
        ? "Runtime repair failed"
        : "MCP runtime degraded";
    }
    elements.reloadAlertMessage.textContent =
      `MCP runtime degraded: ${String(payload.reason || "unavailable")} (${attempts}/${maxAttempts}).`;
  } else {
    elements.reloadAlert.hidden = true;
    if (elements.reloadAlertTitle) {
      elements.reloadAlertTitle.textContent = "MCP runtime degraded";
    }
    elements.reloadAlertMessage.textContent = "";
  }
}

function requestRefresh() {
  elements.refreshButton.disabled = true;
  elements.refreshButton.textContent = "Refreshing";
  if (!state.snapshot) {
    setConnection("offline", "Connecting");
    elements.tableLoading.hidden = false;
  }
  vscode.postMessage({ type: "refresh" });
  if (elements.waveMiniRoadmap && elements.waveMiniRoadmap.open) {
    requestWaveMiniRoadmap();
  }
  window.setTimeout(() => {
    elements.refreshButton.disabled = false;
    elements.refreshButton.textContent = "Refresh";
  }, 600);
}

function detailMetadata(card) {
  const fields = [
    ["Topic", card.topic || "unknown"],
    ["Runner", card.runner || "unassigned"],
    ["Claimed by", card.claimed_by || "unclaimed"],
    ["Priority", card.priority || "normal"],
    ["Mode", card.mode || "unspecified"],
    ["Updated", card.updated_at || card.review_at || "unknown"],
  ];
  const fragment = document.createDocumentFragment();
  for (const [label, value] of fields) {
    const group = document.createElement("div");
    group.append(createElement("dt", "", label), createElement("dd", "", value));
    group.querySelector("dd").title = String(value);
    fragment.appendChild(group);
  }
  elements.detailMetadata.replaceChildren(fragment);
}

function resultPayload(card) {
  const keys = [
    "result",
    "worker_result",
    "completion_summary",
    "review_summary",
    "review_notes",
    "validation_error",
    "blocker_reason",
    "validation_output",
    "artifacts",
    "artifact_paths",
  ];
  const result = {};
  for (const key of keys) {
    if (card[key] !== undefined && card[key] !== null && card[key] !== "") {
      result[key] = card[key];
    }
  }
  if (Object.keys(result).length === 0) {
    return "No result recorded";
  }
  if (Object.keys(result).length === 1) {
    const value = result[Object.keys(result)[0]];
    return typeof value === "string" ? value : JSON.stringify(value, null, 2);
  }
  return JSON.stringify(result, null, 2);
}

function renderAiInfra(card) {
  const info = card.ai_infra_context && typeof card.ai_infra_context === "object" ? card.ai_infra_context : null;
  const quality = card.quality_gate && typeof card.quality_gate === "object" ? card.quality_gate : null;
  if (!info && !quality) {
    elements.detailAiInfraBlock.hidden = true;
    elements.detailAiInfra.replaceChildren();
    return;
  }
  const fragment = document.createDocumentFragment();
  const overview = info ? [
    ["Injected", info.injected ? "yes" : "no"],
    ["Acknowledged", info.acknowledged ? "yes" : "no"],
  ] : [];
  if (quality) {
    overview.push(["Quality gate", quality.passed ? "passed" : "failed"]);
    overview.push(["Quality checks", String(asArray(quality.checks).length)]);
    const verdict = quality.quality_verdict && typeof quality.quality_verdict === "object"
      ? quality.quality_verdict
      : null;
    if (verdict) {
      overview.push(["Verdict", verdict.status || (verdict.passed ? "verified" : "unverified")]);
      overview.push(["Risk", verdict.risk_tier || "unknown"]);
      overview.push(["Refinement", verdict.refine_required ? "required" : "clear"]);
      const lenses = asArray(verdict.lenses);
      overview.push([
        "Quality lenses",
        `${lenses.filter((item) => item && item.status === "passed").length}/${lenses.length} passed`,
      ]);
    }
  }
  const toolUse = info && info.tool_use && typeof info.tool_use === "object" ? info.tool_use : null;
  if (toolUse && toolUse.gated) {
    overview.push(["SG live", `${numberValue(toolUse.source_graph_live_calls)} calls`]);
    overview.push(["SG total", `${numberValue(toolUse.source_graph_calls)} calls`]);
    overview.push(["SG bytes", formatBytes(toolUse.source_graph_bytes)]);
    overview.push(["Violations", String(numberValue(toolUse.policy_violations))]);
  }
  if (info && info.estimate && info.estimate.label) {
    overview.push(["Raw est.", `${numberValue(info.estimate.raw_context_bytes)} B`]);
    overview.push(["Bundle", `${numberValue(info.estimate.bundle_bytes)} B`]);
  }
  for (const [label, value] of overview) {
    const item = createElement("div", "ai-infra-item");
    item.append(createElement("span", "ai-infra-label", label), createElement("strong", "", value));
    fragment.appendChild(item);
  }
  for (const [label, key] of [
    ["Source Graph", "source_graph"],
    ["Session", "session_current_state"],
    ["AI Memory", "ai_memory"],
    ["KB", "kb"],
  ]) {
    const section = info && info[key] && typeof info[key] === "object" ? info[key] : {};
    if (!Object.keys(section).length) {
      continue;
    }
    const item = createElement("div", "ai-infra-item wide");
    const status = section.degraded_reason ? `degraded: ${section.degraded_reason}` : `${numberValue(section.hit_count)} hits`;
    item.title = `${label}: ${numberValue(section.bytes)} bytes, sha ${section.sha256 || "none"}`;
    item.append(
      createElement("span", "ai-infra-label", label),
      createElement("strong", "", status),
      createElement("span", "cell-secondary", `${numberValue(section.bytes)} B${section.truncated ? " | truncated" : ""}`),
    );
    fragment.appendChild(item);
  }
  elements.detailAiInfra.replaceChildren(fragment);
  elements.detailAiInfraBlock.hidden = false;
}

function appendEvidenceList(fragment, title, values) {
  const items = asArray(values).filter((value) => String(value || "").trim());
  if (!items.length) {
    return;
  }
  const section = createElement("section", "review-evidence-section");
  section.appendChild(createElement("h4", "", title));
  const list = createElement("ul", "path-list");
  list.replaceChildren(...items.map((value) => createElement("li", "", String(value))));
  section.appendChild(list);
  fragment.appendChild(section);
}

function renderReviewEvidence(evidence) {
  if (!evidence || typeof evidence !== "object") {
    elements.detailEvidence.replaceChildren();
    elements.detailEvidenceBlock.hidden = true;
    elements.detailEvidenceBlock.open = false;
    return;
  }
  const terminal = evidence.terminal && typeof evidence.terminal === "object" ? evidence.terminal : {};
  const diff = evidence.diff && typeof evidence.diff === "object" ? evidence.diff : {};
  const tests = asArray(evidence.tests);
  const artifacts = asArray(evidence.artifacts);
  const approvals = asArray(evidence.approvals);
  const changedPaths = asArray(diff.changed_paths);
  const overview = createElement("div", "ai-infra-grid review-evidence-overview");
  for (const [label, value] of [
    ["Status", terminal.status || "unknown"],
    ["Outcome", terminal.substatus || terminal.worker_status || "unreported"],
    ["Process", terminal.process_state || "unreported"],
    ["Changed", String(changedPaths.length)],
    ["Tests", `${tests.filter((item) => item && item.ok).length}/${tests.length} passed`],
    ["Artifacts", String(artifacts.length)],
    ["Approvals", String(approvals.length)],
  ]) {
    const item = createElement("div", "ai-infra-item");
    item.append(createElement("span", "ai-infra-label", label), createElement("strong", "", value));
    overview.appendChild(item);
  }

  const fragment = document.createDocumentFragment();
  fragment.appendChild(overview);
  if (terminal.error) {
    const error = createElement("section", "review-evidence-section evidence-error");
    error.append(createElement("h4", "", "Terminal error"), createElement("p", "", terminal.error));
    fragment.appendChild(error);
  }
  const hashes = diff.changed_path_hashes && typeof diff.changed_path_hashes === "object"
    ? diff.changed_path_hashes
    : {};
  appendEvidenceList(fragment, "Changed paths", changedPaths.map((path) => {
    const hash = hashes[path] ? ` · ${String(hashes[path]).slice(0, 12)}` : "";
    return `${path}${hash}`;
  }));
  if (tests.length) {
    const section = createElement("section", "review-evidence-section");
    section.appendChild(createElement("h4", "", "Validation"));
    const list = createElement("ul", "review-evidence-list");
    for (const test of tests) {
      if (!test || typeof test !== "object") continue;
      const row = createElement("li", test.ok ? "evidence-pass" : "evidence-fail");
      row.append(
        createElement("strong", "", test.ok ? "Passed" : "Failed"),
        createElement("span", "", test.command || "unnamed check"),
      );
      if (test.summary) row.appendChild(createElement("small", "", test.summary));
      list.appendChild(row);
    }
    section.appendChild(list);
    fragment.appendChild(section);
  }
  appendEvidenceList(fragment, "Artifacts", artifacts);
  if (approvals.length) {
    const section = createElement("section", "review-evidence-section");
    section.appendChild(createElement("h4", "", "Approval history"));
    const list = createElement("ul", "review-evidence-list");
    for (const approval of approvals) {
      if (!approval || typeof approval !== "object") continue;
      const transition = [approval.from_state, approval.to_state].filter(Boolean).join(" → ");
      const row = createElement("li", "");
      row.append(
        createElement("strong", "", approval.event || "event"),
        createElement("span", "", transition || approval.actor || "recorded"),
      );
      if (approval.reason) row.appendChild(createElement("small", "", approval.reason));
      list.appendChild(row);
    }
    section.appendChild(list);
    fragment.appendChild(section);
  }
  const summary = evidence.logs && evidence.logs.result_summary;
  if (summary) {
    const section = createElement("section", "review-evidence-section");
    section.append(createElement("h4", "", "Result summary"), createElement("p", "", summary));
    fragment.appendChild(section);
  }
  elements.detailEvidence.replaceChildren(fragment);
  elements.detailEvidenceBlock.hidden = false;
}

function renderTaskDetail(card) {
  const status = canonicalStatus(card);
  elements.detailHeading.textContent = card.task_id || state.selectedTaskId;
  if (card.title) elements.detailHeading.dataset.title = String(card.title);
  else delete elements.detailHeading.dataset.title;
  elements.detailStatus.textContent = status;
  elements.detailStatus.className = `status-badge ${status}`;
  elements.detailStatus.hidden = false;
  elements.detailObjective.textContent = card.objective || "No objective recorded";
  const taskId = String(card.task_id || state.selectedTaskId || "");
  elements.detailArchiveTask.dataset.taskId = taskId;
  elements.detailRestoreTask.dataset.taskId = taskId;
  elements.detailRestartTask.dataset.taskId = taskId;
  elements.detailArchiveTask.hidden = status === "processing" || status === "review" || status === "archived";
  elements.detailRestoreTask.hidden = status !== "archived";
  elements.detailRestartTask.hidden = status !== "pending" && status !== "blocked" && status !== "processing";
  detailMetadata(card);

  const validation = String(card.validation_status || "unreported");
  elements.detailValidation.textContent = validation;
  elements.detailValidation.className = `validation-label ${validationClass(validation)}`;
  elements.detailResult.textContent = resultPayload(card);
  renderAiInfra(card);
  renderReviewEvidence(card.review_evidence_bundle);

  const allowedWrites = asArray(card.allowed_writes);
  elements.detailWritesBlock.hidden = allowedWrites.length === 0;
  elements.detailWrites.replaceChildren(...allowedWrites.map((path) => createElement("li", "", path)));

  elements.detailLoading.hidden = true;
  elements.detailError.hidden = true;
  elements.detailEmpty.hidden = true;
  elements.detailContent.hidden = false;
}

// ── Selected-task Live Output: bounded, single-task poll loop ─────────────
// requestLiveOutput/liveOutput is a fixed-enum pair the extension host
// forwards, unchanged, to exactly one read-only MCP tool call for the
// currently selected task (see extension.js pushLiveOutput). This panel
// never fans out across other tasks and never starts polling except while a
// task is selected -- selecting a different task or clearing the selection
// always stops the previous poll first (stopLiveOutputPolling).
function stopLiveOutputPolling() {
  if (state.liveOutputTimer !== null) {
    window.clearTimeout(state.liveOutputTimer);
    state.liveOutputTimer = null;
  }
}

function resetLiveOutputPanel() {
  stopLiveOutputPolling();
  state.liveOutputTaskId = null;
  state.liveOutputCursor = 0;
  state.liveOutputText = "";
  state.liveOutputOversizeChars = 0;
  state.liveOutputRunner = "";
  liveOutputChatState = null;
  elements.detailLiveOutputBlock.hidden = true;
  elements.detailLiveOutputState.textContent = "";
  elements.detailLiveOutputState.className = "validation-label";
  elements.detailLiveOutputContainer.replaceChildren();
  elements.detailLiveOutputStderr.hidden = true;
  elements.detailLiveOutputStderr.textContent = "";
  elements.detailLiveOutputRaw.hidden = true;
  elements.detailLiveOutputRaw.open = false;
  elements.detailLiveOutputRawContent.textContent = "";
}

function startLiveOutputPolling(taskId) {
  stopLiveOutputPolling();
  state.liveOutputTaskId = taskId;
  state.liveOutputCursor = 0;
  state.liveOutputText = "";
  state.liveOutputOversizeChars = 0;
  state.liveOutputRunner = "";
  liveOutputChatState = null;
  elements.detailLiveOutputBlock.hidden = false;
  elements.detailLiveOutputState.textContent = "Loading";
  elements.detailLiveOutputState.className = "validation-label";
  elements.detailLiveOutputContainer.replaceChildren();
  elements.detailLiveOutputStderr.hidden = true;
  elements.detailLiveOutputStderr.textContent = "";
  elements.detailLiveOutputRaw.hidden = true;
  elements.detailLiveOutputRaw.open = false;
  elements.detailLiveOutputRawContent.textContent = "";
  vscode.postMessage({ type: "requestLiveOutput", taskId, cursor: 0 });
}

function scheduleNextLiveOutputPoll(taskId, delayMs = LIVE_OUTPUT_POLL_MS) {
  if (state.liveOutputTaskId !== taskId) {
    return;
  }
  // Single-owner invariant (NF-2026-00224): the server
  // (aiworkhub.process_launcher.read_live_output_for_task) is the sole
  // generator of a task's live output; this poll chain is its sole consumer.
  // start/stop already collapse to one timer, but the re-arm point did not --
  // two liveOutput responses for the same task (e.g. the initial request plus a
  // manual refresh) would each arm a timer, leaking a second concurrent poll
  // chain that both post requestLiveOutput forever. Clear any pending poll
  // before arming so at most one ever exists. This EXTENDS the re-arm-on-every-
  // outcome guarantee (NF-2026-00297): the chain still always re-arms on both
  // the ok:false and success terminal outcomes -- just never into a duplicate.
  if (state.liveOutputTimer !== null) {
    window.clearTimeout(state.liveOutputTimer);
    state.liveOutputTimer = null;
  }
  state.liveOutputTimer = window.setTimeout(() => {
    state.liveOutputTimer = null;
    if (state.liveOutputTaskId === taskId && !suspendPollWhileHidden("liveOutputPollSuspended")) {
      vscode.postMessage({ type: "requestLiveOutput", taskId, cursor: state.liveOutputCursor });
    }
  }, delayMs);
}

// NF-2026-02629: the visible edge sends the live output poll a hidden webview skipped; its reply
// re-arms the chain (renderLiveOutput).
function resumeLiveOutputPoll() {
  if (webviewHidden() || !state.liveOutputPollSuspended) return;
  state.liveOutputPollSuspended = false;
  if (state.liveOutputTaskId) {
    vscode.postMessage({ type: "requestLiveOutput", taskId: state.liveOutputTaskId, cursor: state.liveOutputCursor });
  }
}
document.addEventListener("visibilitychange", resumeLiveOutputPoll);

// The stdout tail arrives pre-escaped/redacted from
// process_launcher._sanitize_live_output_text -- appended here as HTML
// (never as a template built from unsanitized input) so entities render as
// the literal characters they represent. The client-side buffer is trimmed
// from the front at a newline boundary once it exceeds
// LIVE_OUTPUT_MAX_CLIENT_CHARS, matching the server's own bound.
function decodeLiveOutput(text) {
  const textarea = document.createElement("textarea");
  textarea.innerHTML = String(text || "");
  return textarea.value;
}

function resultEnvelope(text) {
  const lines = String(text || "").split(/\r?\n/).filter((line) => line.trim());
  for (let index = lines.length - 1; index >= 0; index -= 1) {
    try {
      const parsed = JSON.parse(lines[index]);
      if (parsed && typeof parsed === "object" &&
          (parsed.type === "result" || parsed.result !== undefined || parsed.terminal_reason)) {
        return parsed;
      }
    } catch (_error) {
      // Streaming providers may emit non-JSON progress lines before the
      // terminal result. Keep walking backwards to the last result envelope.
    }
  }
  return null;
}

function limitText(value, maxLength = 120) {
  const text = String(value === undefined || value === null ? "" : value)
    .replace(/[\u0000-\u001f\u007f]/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (text.length <= maxLength) {
    return text;
  }
  return `${text.slice(0, Math.max(0, maxLength - 1)).trimEnd()}...`;
}

// The one credential rule every Live Output surface applies: host paths and recognised
// tokens are masked; whitespace and line breaks are kept. "<redacted-host-path>" (the
// server's own mask) is left as is.
function redactCredentialText(value) {
  return String(value === undefined || value === null ? "" : value)
    .replace(/\b(?:[A-Za-z]:)?\/(?:[\w .:@-]+\/){1,}[\w .:@-]+/g, "[path]")
    .replace(/\b(?:sk|pk|ghp|github_pat|xox[baprs]|ya29|hf)_[A-Za-z0-9._-]{12,}\b/g, "[token]")
    .replace(/\b[A-Za-z0-9+/]{32,}={0,2}\b/g, "[token]");
}

function redactDisplayText(value, maxLength = 120) {
  return redactCredentialText(limitText(value, maxLength));
}

function firstText(...values) {
  for (const value of values) {
    if (value === undefined || value === null || value === "") {
      continue;
    }
    if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
      const text = String(value).trim();
      if (text) {
        return text;
      }
    }
  }
  return "";
}

function eventDuration(event) {
  return firstText(
    event.duration_ms,
    event.elapsed_ms,
    event.durationMs,
    event.duration,
    event.result && event.result.duration_ms,
    event.metrics && event.metrics.duration_ms,
  );
}

function eventUsage(event) {
  const modelUsageLabel = "Model usage";
  const usage = event.usage && typeof event.usage === "object" ? event.usage : {};
  const metrics = event.metrics && typeof event.metrics === "object" ? event.metrics : {};
  const modelUsage = event.modelUsage && typeof event.modelUsage === "object" ? event.modelUsage : {};
  const turns = firstText(event.num_turns, event.turns, metrics.turns);
  const cost = firstText(event.total_cost_usd, event.cost_usd, metrics.cost_usd);
  const totalTokens = firstText(
    usage.total_tokens,
    usage.totalTokens,
    metrics.total_tokens,
    event.total_tokens,
    numberValue(usage.input_tokens) + numberValue(usage.output_tokens),
  );
  const modelUsageSummary = Object.entries(modelUsage).slice(0, 4).map(([name, values]) => {
    const item = values && typeof values === "object" ? values : {};
    return `${redactDisplayText(name, 40)} ${formatCount(item.inputTokens)} in/${formatCount(item.outputTokens)} out/${formatMoney(item.costUSD)}`;
  }).join(", ");
  return [
    eventDuration(event) !== "" ? `duration ${formatDuration(eventDuration(event))}` : "",
    turns !== "" ? `${turns} turns` : "",
    numberValue(totalTokens) ? `${formatCount(totalTokens)} tokens` : "",
    cost !== "" ? formatMoney(cost) : "",
    modelUsageSummary ? `${modelUsageLabel}: ${modelUsageSummary}` : "",
  ].filter(Boolean);
}

function commandLabelFrom(value) {
  const source = value && typeof value === "object" ? value : {};
  const input = source.input && typeof source.input === "object" ? source.input : {};
  const result = source.result && typeof source.result === "object" ? source.result : {};
  const item = source.item && typeof source.item === "object" ? source.item : {};
  const itemInput = item.input && typeof item.input === "object" ? item.input : {};
  return redactDisplayText(firstText(
    source.command,
    source.cmd,
    source.tool_name,
    source.tool,
    source.name,
    source.subtype,
    input.command,
    input.cmd,
    result.command,
    item.command,
    item.name,
    item.tool_name,
    itemInput.command,
  ) || "event", 80);
}

function lifecycleFromType(type, event) {
  const normalized = String(type || "").toLowerCase();
  if (normalized.includes("started") || normalized.includes("start") || normalized.includes("delta")) return "running";
  if (normalized.includes("completed") || normalized.includes("finish") || normalized.includes("result")) return "completed";
  if (normalized.includes("error") || normalized.includes("failed") || event.is_error) return "error";
  if (normalized.includes("warning")) return "warning";
  return firstText(event.status, event.state, event.lifecycle) || "event";
}

function resultTextFrom(event) {
  const result = event.result && typeof event.result === "object" ? event.result : {};
  const message = event.message && typeof event.message === "object" ? event.message : {};
  const item = event.item && typeof event.item === "object" ? event.item : {};
  return redactDisplayText(firstText(
    event.error,
    event.warning,
    event.verdict,
    event.output,
    event.summary,
    event.stop_reason,
    event.terminal_reason,
    event.result,
    result.error,
    result.verdict,
    result.output,
    result.summary,
    message.error,
    message.content,
    item.error,
    item.output,
    item.message,
  ), 180);
}

function parseNestedJson(value, depth = 0) {
  if (depth > 3) {
    return value;
  }
  if (typeof value !== "string") {
    return value;
  }
  const text = value.trim();
  if (!text || !["{", "[", "\""].includes(text[0])) {
    return value;
  }
  try {
    const parsed = JSON.parse(text);
    return parsed === value ? value : parseNestedJson(parsed, depth + 1);
  } catch (_error) {
    return value;
  }
}

function safeRawEvent(value) {
  let text;
  try {
    text = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  } catch (_error) {
    text = String(value || "");
  }
  return redactDisplayText(text, 2000);
}

function jsonSummary(value) {
  const parsed = parseNestedJson(value);
  if (Array.isArray(parsed)) {
    return `${parsed.length} structured item${parsed.length === 1 ? "" : "s"}`;
  }
  if (parsed && typeof parsed === "object") {
    const keys = Object.keys(parsed).slice(0, 6);
    return keys.length ? `Structured event: ${keys.join(", ")}` : "Structured event";
  }
  return redactDisplayText(parsed, 180);
}

// Bounds for the tool_result envelope extraction below: at most one
// JSON-string decode of message.content, an explicit recursion depth for
// unwrapping content-block shapes, an item cap for multi-result messages, and
// a UTF-8 byte cap (with deterministic "...[truncated]" fallback) so a large
// excerpt can never grow the rendered row past what one poll response could
// ever contain.
const TOOL_RESULT_MAX_DEPTH = 2;
const TOOL_RESULT_MAX_ITEMS = 20;
const TOOL_RESULT_DECODE_MAX_BYTES = 4000;
const TOOL_RESULT_TEXT_MAX_BYTES = 8000;

function boundedUtf8Slice(text, maxBytes) {
  const source = String(text || "");
  if (typeof TextEncoder === "undefined" || typeof TextDecoder === "undefined") {
    return source.length > maxBytes ? source.slice(0, maxBytes) : source;
  }
  const encoded = new TextEncoder().encode(source);
  if (encoded.length <= maxBytes) {
    return source;
  }
  return new TextDecoder("utf-8", { fatal: false }).decode(encoded.slice(0, maxBytes));
}

function boundedToolResultText(text) {
  const sliced = boundedUtf8Slice(text, TOOL_RESULT_TEXT_MAX_BYTES);
  return sliced.length < text.length ? `${sliced}\n...[truncated]` : sliced;
}

// Redaction that preserves line breaks (unlike redactDisplayText/limitText,
// which collapse whitespace) so a numbered source excerpt stays readable.
function redactPreserveLines(value) {
  const text = String(value === undefined || value === null ? "" : value).replace(
    /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/g,
    " ",
  );
  return redactCredentialText(text);
}

// Unwraps a tool_result content payload. First-class: a string directly on
// the item (the exact reported envelope). Also recognized: an array of
// content blocks ({type:"text", text:...} or nested {content:...}), and the
// legacy nested {content: {content: "..."}} shape -- one level only, not a
// generic deep unwrap.
function toolResultBlockText(content, depth = 0) {
  if (depth > TOOL_RESULT_MAX_DEPTH) {
    return "";
  }
  if (typeof content === "string") {
    return content;
  }
  if (Array.isArray(content)) {
    return content
      .slice(0, TOOL_RESULT_MAX_ITEMS)
      .map((item) => {
        if (typeof item === "string") {
          return item;
        }
        if (item && typeof item === "object" && typeof item.text === "string") {
          return item.text;
        }
        return toolResultBlockText(item && item.content, depth + 1);
      })
      .filter(Boolean)
      .join("\n");
  }
  if (content && typeof content === "object" && typeof content.content === "string") {
    return content.content;
  }
  return "";
}

// Claude CLI --output-format stream-json wraps a tool_result turn as
// {type:"user", message:{role:"user", content:[{type:"tool_result", ...}]}}.
// This renders the numbered source excerpt as the row's readable text
// instead of falling through to a generic "Structured event: type, message"
// summary, and never surfaces the outer envelope keys (type/message/role/
// tool_use_id) in that display -- they remain visible only inside the
// existing collapsed "Raw event" details.
function toolResultEventFromUserMessage(event, rawLine) {
  if (!event || typeof event !== "object" || event.type !== "user") {
    return null;
  }
  const message = event.message && typeof event.message === "object" ? event.message : null;
  if (!message || message.role !== "user") {
    return null;
  }
  let content = message.content;
  if (typeof content === "string") {
    const candidate = boundedUtf8Slice(content.trim(), TOOL_RESULT_DECODE_MAX_BYTES);
    if (!candidate || (candidate[0] !== "[" && candidate[0] !== "{")) {
      return null;
    }
    try {
      content = JSON.parse(candidate);
    } catch (_error) {
      return null;
    }
  }
  if (!Array.isArray(content)) {
    return null;
  }
  const texts = [];
  for (const block of content.slice(0, TOOL_RESULT_MAX_ITEMS)) {
    if (!block || typeof block !== "object" || block.type !== "tool_result") {
      continue;
    }
    const text = toolResultBlockText(block.content);
    if (text) {
      texts.push(text);
    }
  }
  if (!texts.length) {
    return null;
  }
  return {
    kind: "event",
    title: texts.length > 1 ? `Tool result (${texts.length})` : "Tool result",
    label: "tool result",
    state: "completed",
    message: redactPreserveLines(boundedToolResultText(texts.join("\n\n"))),
    metrics: [],
    raw: safeRawEvent(rawLine),
  };
}

// Claude CLI --output-format stream-json wraps each provider-level SDK event
// as {type:"stream_event", event:{type:"content_block_delta", delta:{...}}}.
// delta.type "signature_delta" carries an opaque cryptographic signature over
// prior "thinking" content -- internal protocol bookkeeping a human never
// reads -- so callers must treat it as supported, ignorable metadata, never
// as an unrecognized shape. delta.type "text_delta" carries user-visible
// assistant text and must keep rendering normally.
function claudeStreamInnerEvent(event) {
  if (!event || typeof event !== "object" || event.type !== "stream_event") {
    return null;
  }
  const inner = event.event && typeof event.event === "object" ? event.event : null;
  return inner;
}

function claudeStreamContentBlockDelta(event) {
  const inner = claudeStreamInnerEvent(event);
  if (!inner || inner.type !== "content_block_delta") {
    return null;
  }
  return inner.delta && typeof inner.delta === "object" ? inner.delta : null;
}

function claudeStreamNoopEvent(event) {
  const inner = claudeStreamInnerEvent(event);
  return Boolean(inner && ["content_block_stop", "message_stop"].includes(inner.type));
}

function claudeStreamMessageDeltaEvent(event, rawLine) {
  const inner = claudeStreamInnerEvent(event);
  if (!inner || inner.type !== "message_delta") {
    return null;
  }
  const delta = inner.delta && typeof inner.delta === "object" ? inner.delta : {};
  const usage = inner.usage && typeof inner.usage === "object" ? inner.usage : {};
  const stopReason = firstText(delta.stop_reason);
  const stopSequence = firstText(delta.stop_sequence);
  const outputTokens = firstText(usage.output_tokens);
  const details = [
    stopReason ? `stop ${redactDisplayText(stopReason, 48)}` : "",
    stopSequence ? `sequence ${redactDisplayText(stopSequence, 48)}` : "",
    outputTokens ? `${formatCount(outputTokens)} output tokens` : "",
  ].filter(Boolean);
  return {
    kind: "event",
    title: "Message delta",
    label: "message delta",
    state: stopReason ? "completed" : "running",
    message: details.join(" | ") || "Message metadata updated",
    metrics: [],
    raw: safeRawEvent(rawLine),
  };
}

// Provider reasoning/thinking deltas. GitHub Copilot CLI, Codex and Claude all
// stream incremental "reasoning" text while the model is working but before any
// visible assistant text or tool call. The renderer dropped every one of these
// shapes, so the panel stayed blank while a healthy worker was producing output
// normally -- an operator watching it concluded the run was wedged and killed it
// (NF-2026-00182). We RENDER them as an explicit, redacted "Reasoning" row
// rather than stating "reasoning not shown": the defect is silence that reads as
// death, and a visible reasoning row is the direct cure. delta.type values are
// matched broadly because the exact spelling differs across providers.
const REASONING_DELTA_TYPES = new Set([
  "reasoning_delta",
  "reasoning_text_delta",
  "reasoning_summary_delta",
  "reasoning_summary_text_delta",
  "thinking_delta",
]);

function reasoningRow(text, rawLine) {
  return {
    kind: "event",
    title: "Reasoning",
    label: "reasoning",
    state: "running",
    message: redactDisplayText(firstText(text), 180) || "(model reasoning in progress)",
    metrics: [],
    raw: safeRawEvent(rawLine),
  };
}

function reasoningTimelineEvent(event, rawLine) {
  // Shape 1: a Claude/Codex/Copilot stream_event content_block_delta whose
  // delta.type is a reasoning/thinking delta (delta carries .thinking/.text).
  const streamDelta = claudeStreamContentBlockDelta(event);
  if (streamDelta && REASONING_DELTA_TYPES.has(String(streamDelta.type || ""))) {
    return reasoningRow(
      firstText(streamDelta.thinking, streamDelta.text, streamDelta.reasoning, streamDelta.summary_text),
      rawLine,
    );
  }
  // Shape 2: a top-level reasoning event or item -- the Copilot CLI / Codex item
  // stream names it via type/item.type "reasoning", or the object carries a
  // dedicated reasoning field. Without this the generic fallback rendered a
  // contentless "stream event / Structured event: type, event" row and dropped
  // the reasoning text entirely.
  const type = String(firstText(event.type, event.event, event.kind, event.subtype) || "").toLowerCase();
  const item = event.item && typeof event.item === "object" ? event.item : {};
  const itemType = String(firstText(item.type, item.kind) || "").toLowerCase();
  const deltaText = typeof event.delta === "string" ? event.delta : "";
  const delta = event.delta && typeof event.delta === "object" ? event.delta : {};
  const carriesResultOrToolPayload = event.result !== undefined || Boolean(event.terminal_reason)
    || type === "result" || type.includes("tool_result") || type.includes("tool_use")
    || itemType.includes("tool_result") || itemType.includes("tool_use");
  const looksLikeReasoning = !carriesResultOrToolPayload
    && (type.includes("reasoning") || itemType.includes("reasoning")
    || event.reasoning !== undefined || item.reasoning !== undefined
    || REASONING_DELTA_TYPES.has(String(delta.type || "")));
  if (!looksLikeReasoning) {
    return null;
  }
  return reasoningRow(
    firstText(
      event.reasoning, item.reasoning,
      deltaText,
      delta.text, delta.reasoning, delta.thinking,
      event.text, item.text,
      event.summary, item.summary,
      typeof item.content === "string" ? item.content : "",
      typeof event.content === "string" ? event.content : "",
    ),
    rawLine,
  );
}

// OpenCode and Kilo `run --format json`: {type, sessionID, part:{type:"text"|"reasoning"|"tool"|"step-start"|"step-finish"}}.
const OPENCODE_PART_TYPES = new Set(["text", "reasoning", "tool", "tool_use", "step_start", "step_finish"]);

function opencodeRawEvent(event) {
  const part = event.part && typeof event.part === "object" ? event.part : {};
  const metadata = part.metadata && typeof part.metadata === "object" ? part.metadata : null;
  if (!metadata || metadata.reasoningEncryptedContent === undefined) {
    return safeRawEvent(event);
  }
  // Encrypted provider reasoning is opaque bookkeeping, never shown even in the raw row.
  return safeRawEvent({...event, part: {...part, metadata: {...metadata, reasoningEncryptedContent: "[encrypted]"}}});
}

function opencodeToolText(value) {
  if (value === undefined || value === null) return "";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch (_error) {
    return String(value);
  }
}

function opencodePartTimelineEvent(event) {
  const part = event.part && typeof event.part === "object" && !Array.isArray(event.part) ? event.part : null;
  if (!part || typeof event.type !== "string") {
    return undefined;
  }
  const kind = event.type.toLowerCase().replace(/-/g, "_");
  const partKind = String(part.type || "").toLowerCase().replace(/-/g, "_");
  const resolved = kind.endsWith("part.updated") ? partKind : kind;
  if (!OPENCODE_PART_TYPES.has(resolved) && !OPENCODE_PART_TYPES.has(partKind)) {
    return undefined;
  }
  const raw = opencodeRawEvent(event);
  const type = OPENCODE_PART_TYPES.has(resolved) ? resolved : partKind;
  if (type === "step_start") {
    return null;
  }
  if (type === "reasoning") {
    const text = firstText(part.text);
    return {...reasoningRow(text, raw), raw, activityOutput: text ? redactDisplayText(text, 8192) : undefined};
  }
  if (type === "text") {
    const text = firstText(part.text);
    return {
      kind: "event", title: "Assistant", label: "assistant", state: "running",
      message: redactDisplayText(text, 180) || "(assistant response in progress)",
      metrics: [], raw, activityOutput: text ? redactDisplayText(text, 8192) : undefined,
    };
  }
  if (type === "step_finish") {
    const tokens = part.tokens && typeof part.tokens === "object" ? part.tokens : {};
    const cache = tokens.cache && typeof tokens.cache === "object" ? tokens.cache : {};
    const reason = firstText(part.reason);
    return {
      kind: "event", title: "Step finished", label: "step", state: "completed",
      message: reason ? `reason ${redactDisplayText(reason, 48)}` : "Step completed",
      metrics: [
        tokens.input !== undefined ? `${formatCount(tokens.input)} in` : "",
        tokens.output !== undefined ? `${formatCount(tokens.output)} out` : "",
        numberValue(tokens.reasoning) ? `${formatCount(tokens.reasoning)} reasoning` : "",
        numberValue(cache.read) ? `${formatCount(cache.read)} cached` : "",
        part.cost !== undefined ? formatMoney(part.cost) : "",
      ].filter(Boolean),
      raw,
    };
  }
  const state = part.state && typeof part.state === "object" ? part.state : {};
  const status = firstText(state.status) || "running";
  const failed = status === "error";
  const name = redactDisplayText(firstText(part.tool, part.name, state.title) || "tool", 80);
  const input = state.input !== undefined ? state.input : part.input;
  const inputObject = input && typeof input === "object" ? input : {};
  const summary = firstText(state.title !== name ? state.title : "", inputObject.command, inputObject.path,
    inputObject.filePath, inputObject.pattern, inputObject.url, inputObject.query);
  return {
    kind: failed ? "error" : "event",
    title: `Tool | ${name}`,
    label: name,
    state: failed ? "failed" : status,
    message: redactDisplayText(failed ? firstText(state.error, summary) : summary, 180) || name,
    metrics: [],
    raw,
    activityInput: redactDisplayText(opencodeToolText(input), 8192),
    activityOutput: redactDisplayText(opencodeToolText(failed ? firstText(state.error, state.output) : state.output), 8192),
  };
}
// VS Code LM workers (DeepSeek/GLM) emit an emulated tool call as a JSON envelope in assistant text.
function vscodeLmToolRequest(text) {
  const candidate = String(text || "").trim();
  if (!candidate.startsWith("{") || !candidate.includes("aiworkhub.vscode_lm.tool_request")) {
    return null;
  }
  try {
    const parsed = JSON.parse(candidate);
    return parsed && typeof parsed === "object" && typeof parsed.name === "string" ? parsed : null;
  } catch (_error) {
    return null;
  }
}

function vscodeLmProgressEvent(event, rawLine) {
  const phase = firstText(event.phase) || "progress";
  if (phase === "tool_turn") {
    const toolState = firstText(event.tool_state) || "unknown";
    const failed = toolState === "failed" || Boolean(firstText(event.error_code));
    return {
      kind: failed ? "error" : "event",
      title: "Tool turn",
      label: redactDisplayText(firstText(event.tool_name) || "tool", 200),
      state: toolState,
      message: [
        firstText(event.error_code) ? `error ${redactDisplayText(event.error_code, 80)}` : "",
        firstText(event.timeout_phase) ? `timeout phase ${redactDisplayText(event.timeout_phase, 48)}` : "",
      ].filter(Boolean).join(" | ") || `Tool ${toolState}`,
      metrics: isMeasured(event.elapsed_ms) ? [`duration ${formatDuration(event.elapsed_ms)}`] : [],
      raw: safeRawEvent(rawLine),
    };
  }
  const labels = {
    request_accepted: "Request accepted",
    provider_response: "Model responding",
  };
  return {
    kind: "event",
    title: labels[phase] || `Progress | ${redactDisplayText(phase.replace(/[._-]+/g, " "), 48)}`,
    label: "progress",
    state: phase === "request_accepted" ? "started" : "running",
    message: firstText(event.updated_at) ? `at ${redactDisplayText(event.updated_at, 40)}` : "Worker is active",
    metrics: [],
    raw: safeRawEvent(rawLine),
    progressPhase: phase,
  };
}

function timelineEventFromObject(event, rawLine) {
  if (event.type === "aiworkhub_live_output_oversize") {
    // Written by appendLiveOutputText in place of a line too long to keep: one size row.
    const chars = Number.isSafeInteger(event.chars) ? event.chars : 0;
    return {
      kind: "warning",
      title: "Line too large",
      label: "oversize line",
      state: "advisory",
      message: `${formatCount(chars)} characters not shown`,
      metrics: [],
      raw: safeRawEvent(rawLine),
    };
  }
  if (event.type === "aiworkhub_progress") {
    return vscodeLmProgressEvent(event, rawLine);
  }
  if (event.type === "aiworkhub_tool_activity") {
    const status = event.kind === "status";
    const capture = ["available", "limited", "unavailable", "unknown"].includes(event.capture_status)
      ? event.capture_status : "unknown";
    if (event.kind === "reasoning" || event.kind === "assistant_text") {
      const textOutput = redactDisplayText(event.text || "", 8192);
      if (event.kind === "reasoning") {
        return {...reasoningRow(event.text, rawLine), activityOutput: textOutput, reasoningChunk: String(event.text || "")};
      }
      const toolRequest = vscodeLmToolRequest(event.text);
      if (toolRequest) {
        const name = redactDisplayText(toolRequest.name, 200);
        return {kind: "event", title: `Tool request | ${name}`, label: name, state: "requested",
          message: redactDisplayText(opencodeToolText(toolRequest.input), 180) || name, metrics: [], raw: safeRawEvent(rawLine),
          activityInput: redactDisplayText(opencodeToolText(toolRequest.input), 8192)};
      }
      return {kind: "event", title: "Assistant", label: "assistant", state: "running",
        message: redactDisplayText(event.text || "", 180) || "(assistant response in progress)", metrics: [], raw: safeRawEvent(rawLine),
        activityOutput: textOutput};
    }
    return {
      kind: event.tool_state === "failed" ? "error" : "event",
      title: "Tool activity", label: status ? "Visible tool capture" : redactDisplayText(event.tool_name || "tool", 200),
      state: status ? "advisory" : String(event.tool_state || "unknown"),
      message: status
        ? `Capture ${capture}; dropped ${Number.isSafeInteger(event.dropped_events) ? event.dropped_events : "unknown"} events${event.rejected_capture ? "; capture rejected" : ""}${event.final_drain && event.capture_end !== true ? "; journal end unknown" : ""}`
        : `${event.tool_transport || "unknown"} · ${event.call_id || "unknown call"} · sequence ${event.sequence || "unknown"}${event.preview_truncated ? " · preview truncated" : ""}`,
      metrics: [], raw: safeRawEvent(rawLine),
      activityInput: redactDisplayText(event.input_preview || "", 8192),
      activityOutput: redactDisplayText(event.output_preview || event.error_code || "", 8192),
    };
  }
  if (claudeStreamNoopEvent(event)) {
    return null;
  }
  const messageDeltaEvent = claudeStreamMessageDeltaEvent(event, rawLine);
  if (messageDeltaEvent) {
    return messageDeltaEvent;
  }
  const streamDelta = claudeStreamContentBlockDelta(event);
  if (streamDelta && streamDelta.type === "signature_delta") {
    // Internal protocol metadata -- silently dropped from the human-readable
    // feed. Returning null (not a placeholder row) keeps the signature
    // payload out of every rendered surface, including the per-row "Raw
    // event" details; the full unredacted provider stream is still available
    // behind the existing top-level "Raw provider output" details affordance
    // (see appendLiveOutputText/detailLiveOutputRawContent).
    return null;
  }
  if (streamDelta && streamDelta.type === "text_delta") {
    return {
      kind: "event",
      title: "Text",
      label: "text delta",
      state: "running",
      message: redactDisplayText(firstText(streamDelta.text), 180) || "(empty text delta)",
      metrics: [],
      raw: safeRawEvent(rawLine),
    };
  }
  const opencodePartEvent = opencodePartTimelineEvent(event);
  if (opencodePartEvent !== undefined) {
    return opencodePartEvent;
  }
  const toolResultEvent = toolResultEventFromUserMessage(event, rawLine);
  if (toolResultEvent) {
    return toolResultEvent;
  }
  const reasoningEvent = reasoningTimelineEvent(event, rawLine);
  if (reasoningEvent) {
    return reasoningEvent;
  }
  const nestedResult = parseNestedJson(event.result);
  if (nestedResult && typeof nestedResult === "object" && !Array.isArray(nestedResult)) {
    event = {
      ...nestedResult,
      ...event,
      result: nestedResult.result ?? nestedResult.output ?? nestedResult.summary ?? nestedResult.verdict ?? "",
    };
  }
  const type = firstText(event.type, event.event, event.kind, event.subtype) || "json";
  const normalized = type.toLowerCase();
  const isResult = normalized === "result" || event.result !== undefined || event.terminal_reason;
  const isWarning = normalized.includes("warning") || event.warning;
  const isError = Boolean(event.is_error || event.error) || normalized.includes("error") || normalized.includes("failed");
  const item = event.item && typeof event.item === "object" ? event.item : {};
  const itemType = firstText(item.type, item.kind);
  let title = isResult ? "Result" : limitText(type.replace(/[._-]+/g, " "), 48);
  if (itemType) {
    title = limitText(`${title} | ${itemType.replace(/[._-]+/g, " ")}`, 64);
  }
  return {
    kind: isError ? "error" : isWarning ? "warning" : isResult ? "result" : "event",
    title,
    label: commandLabelFrom(event),
    state: lifecycleFromType(type, event),
    message: resultTextFrom(event) || jsonSummary(nestedResult || event),
    metrics: eventUsage(event),
    raw: safeRawEvent(rawLine),
  };
}

function timelineEventsFromText(decoded, options = {}) {
  const events = [];
  const seenJsonLines = new Set();
  // Live tail: only the last line can still be arriving. Only calls that pass liveTail get that rule;
  // one-argument calls keep the strict behaviour.
  const rawLines = String(decoded || "").split(/\r?\n/);
  const openTailIndex = options.liveTail ? rawLines.length - 1 : -1;
  for (let index = 0; index < rawLines.length; index += 1) {
    const line = rawLines[index];
    if (!line.trim()) {
      continue;
    }
    try {
      const parsed = parseNestedJson(line);
      if (parsed && typeof parsed === "object") {
        const parsedEvents = Array.isArray(parsed) ? parsed : [parsed];
        for (const parsedEvent of parsedEvents) {
          if (!parsedEvent || typeof parsedEvent !== "object") {
            continue;
          }
          const key = JSON.stringify(parsedEvent);
          if (seenJsonLines.has(key)) {
            continue;
          }
          seenJsonLines.add(key);
          const timelineEvent = timelineEventFromObject(parsedEvent, parsedEvent);
          if (timelineEvent) {
            events.push(timelineEvent);
          }
        }
        continue;
      }
    } catch (_error) {
      // Malformed provider output degrades to a text-only row.
    }
    events.push(timelineEventFromTextLine(line, index === openTailIndex));
  }
  return coalesceTimelineEvents(events);
}

// One line that is not a JSON object, as its timeline row (also the worker chat's row for it).
// A line that failed JSON.parse but still looks structured is a malformed
// or partially-buffered provider event. Degrade it to a readable raw
// rendering with a named reason (the row title) -- never a blank panel and
// never an "unsupported" label. Valid JSON never reaches here: an object
// parses above and is rendered by timelineEventFromObject, whose generic
// branch summarizes any unrecognised-but-valid shape instead of calling it
// unsupported (NF-2026-00282 / NF-2026-00183).
function timelineEventFromTextLine(line, openTail = false) {
  const looksStructured = /^[\s]*[\[{]/.test(line) || /\\"(?:type|event|result)\\"\s*:/.test(line);
  if (openTail && looksStructured) {
    // Live tail only: a structured line whose newline has not arrived yet is not malformed.
    // Show one neutral size row until the line completes.
    return {
      kind: "text",
      title: "Receiving large event...",
      label: "receiving",
      state: "line",
      message: `${Math.max(1, Math.round(line.length / 1024))} KB received`,
      metrics: [],
      raw: "",
    };
  }
  return {
    kind: "text",
    title: looksStructured ? "Unparsed provider line" : "Output",
    label: looksStructured ? "unparsed structured output" : "plain text",
    state: "line",
    message: redactDisplayText(line, 220) || (looksStructured ? "(empty structured line)" : "(empty line)"),
    metrics: [],
    raw: safeRawEvent(line),
  };
}

// Streamed reasoning chunks and model heartbeats would otherwise push tool rows out of the 200-row window.
function coalesceTimelineEvents(events) {
  const merged = [];
  let heartbeat = null;
  let heartbeatCount = 0;
  for (const event of events) {
    if (event.progressPhase === "provider_response") {
      heartbeat = event;
      heartbeatCount += 1;
      continue;
    }
    const previous = merged[merged.length - 1];
    if (event.reasoningChunk !== undefined && previous && previous.reasoningChunk !== undefined) {
      previous.reasoningChunk += event.reasoningChunk;
      previous.reasoningChunks += 1;
      previous.raw = event.raw;
      continue;
    }
    merged.push(event.reasoningChunk !== undefined ? {...event, reasoningChunks: 1} : event);
  }
  for (const event of merged) {
    if (event.reasoningChunks > 1) {
      event.message = redactDisplayText(event.reasoningChunk, 180) || event.message;
      event.activityOutput = redactDisplayText(event.reasoningChunk, 8192);
      event.metrics = [`${formatCount(event.reasoningChunks)} chunks`];
    }
  }
  if (heartbeat) {
    // Placed where the latest heartbeat would sort: just before any final result row.
    const summary = {...heartbeat, metrics: [`${formatCount(heartbeatCount)} updates`]};
    const resultIndex = merged.findIndex((event) => event.kind === "result");
    merged.splice(resultIndex === -1 ? merged.length : resultIndex, 0, summary);
  }
  return merged;
}

function formatDuration(milliseconds) {
  // A measured 0 is a real duration and renders as one; only a genuinely
  // absent value says so. The old `if (!value) return "—"` made both the same
  // cell, in both directions.
  if (!isMeasured(milliseconds)) return NO_MEASUREMENT_LABEL;
  const value = numberValue(milliseconds);
  if (value < 1000) return `${Math.round(value)} ms`;
  const seconds = value / 1000;
  if (seconds < 60) return `${seconds.toFixed(seconds < 10 ? 1 : 0)} s`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes}m ${Math.round(seconds % 60)}s`;
}

// The compact timeline row's sections are built by managerConsoleTimelineRowNode (manager_console.js).

// The decoded log as translator input: each JSON object line (or array item) as its object, each
// other non-blank line as its text. `openTail` says the last item is a live line still arriving.
function liveOutputLineItems(decoded, options = {}) {
  const items = [];
  const rawLines = String(decoded || "").split(/\r?\n/);
  const openTailIndex = options.liveTail ? rawLines.length - 1 : -1;
  let openTail = false;
  rawLines.forEach((line, index) => {
    if (!line.trim()) {
      return;
    }
    let parsed = null;
    try {
      parsed = parseNestedJson(line);
    } catch (_error) {
      parsed = null;
    }
    if (parsed && typeof parsed === "object") {
      for (const item of Array.isArray(parsed) ? parsed : [parsed]) {
        if (item && typeof item === "object") {
          items.push(item);
        }
      }
      openTail = false;
      return;
    }
    items.push(line);
    openTail = index === openTailIndex;
  });
  return { items, openTail };
}

// Every string of a translated chat event (model text, tool input and output, commands, diffs),
// bounded like a tool result and redacted by the one shared credential rule. Object keys are
// rendered as labels, so they are redacted too.
function redactLiveOutputValue(value, depth = 0) {
  if (typeof value === "string") {
    return redactCredentialText(boundedToolResultText(value));
  }
  if (!value || typeof value !== "object") {
    return value;
  }
  if (depth > TOOL_RESULT_MAX_DEPTH * 4) {
    return redactCredentialText(boundedToolResultText(JSON.stringify(value)));
  }
  if (Array.isArray(value)) {
    return value.map((item) => redactLiveOutputValue(item, depth + 1));
  }
  const redacted = {};
  for (const key of Object.keys(value)) {
    redacted[redactCredentialText(key)] = redactLiveOutputValue(value[key], depth + 1);
  }
  return redacted;
}

// Worker Live Output as a chat (NF-2026-02222): the lines are translated in the webview by the
// manager console's translator port and rendered with its row builders, oldest at the top.
// A line no translator recognises keeps its old compact timeline row. Its render state is
// liveOutputChatState (declared with the other module state, reset with the panel).
function renderFormattedLiveOutput(decoded, options = {}) {
  const container = elements.detailLiveOutputContainer;
  const context = liveOutputTurnContext();
  const lines = liveOutputLineItems(decoded, options);
  const finished = !options.liveTail;
  const events = liveOutputChatEvents(state.liveOutputRunner || "", lines.items, { context, openTail: lines.openTail, flush: finished })
    .map((event) => (event.type === "timeline_row" ? event : { type: event.type, payload: redactLiveOutputValue(event.payload) }));
  if (!liveOutputChatState) {
    liveOutputChatState = workerChatViewState();
  }
  const label = [state.liveOutputRunner || context.backend || "worker", context.model]
    .filter(Boolean).map((part) => redactDisplayText(part, 60)).join(" · ");
  if (!events.length || !renderWorkerChatEvents(container, events, { state: liveOutputChatState, finished, label })) {
    liveOutputChatState = workerChatViewState();
    container.replaceChildren(createElement("div", "panel-list-empty compact", "Waiting for model output..."));
  }
}

// The row text for a line too long to keep; timelineEventFromObject renders it as one size row.
function liveOutputOversizeLine(chars) {
  return `{"type":"aiworkhub_live_output_oversize","chars":${chars}}`;
}

// Appends a server chunk to the client buffer. Lines up to LIVE_OUTPUT_MAX_LINE_CHARS are never
// cut. Trimming drops only the oldest whole lines and keeps the newest complete line and the
// unfinished tail. A longer line is replaced by one size row, and its remaining characters are
// only counted until its newline.
function appendLiveOutputText(chunk, finished = false) {
  // A final empty page still re-renders once so an open tail stops showing as receiving; the poll
  // keeps running after exit, so later empty pages stay no-ops.
  if (!chunk && (!finished || state.liveOutputFinalRendered)) {
    return;
  }
  state.liveOutputFinalRendered = finished;
  let buffer = state.liveOutputText;
  let oversize = state.liveOutputOversizeChars;
  let cursor = 0;
  while (cursor < chunk.length) {
    const newline = chunk.indexOf("\n", cursor);
    const segment = chunk.slice(cursor, newline === -1 ? chunk.length : newline);
    if (oversize > 0) {
      oversize += segment.length;
    } else {
      buffer += segment;
      const tailLength = buffer.length - (buffer.lastIndexOf("\n") + 1);
      if (tailLength > LIVE_OUTPUT_MAX_LINE_CHARS) {
        oversize = tailLength;
        buffer = buffer.slice(0, buffer.length - tailLength);
      }
    }
    if (newline === -1) {
      break;
    }
    if (oversize > 0) {
      buffer += `${liveOutputOversizeLine(oversize)}\n`;
      oversize = 0;
    } else {
      buffer += "\n";
    }
    cursor = newline + 1;
  }
  if (buffer.length > LIVE_OUTPUT_MAX_CLIENT_CHARS) {
    // Never drop past the start of the newest complete line, so it and the unfinished tail survive.
    const tailStart = buffer.lastIndexOf("\n") + 1;
    const newestLineStart = tailStart >= 2 ? buffer.lastIndexOf("\n", tailStart - 2) + 1 : 0;
    const newline = buffer.indexOf("\n", buffer.length - LIVE_OUTPUT_MAX_CLIENT_CHARS);
    const keepFrom = newline === -1 ? newestLineStart : Math.min(newline + 1, newestLineStart);
    buffer = buffer.slice(keepFrom);
  }
  state.liveOutputText = buffer;
  state.liveOutputOversizeChars = oversize;
  const oversizeRow = oversize > 0 ? `\n${liveOutputOversizeLine(oversize)}` : "";
  const decoded = decodeLiveOutput(state.liveOutputText);
  renderFormattedLiveOutput(decoded + oversizeRow, { liveTail: !finished });
  elements.detailLiveOutputRaw.hidden = decoded.length === 0;
  elements.detailLiveOutputRawContent.textContent = decoded;
}

function renderLiveOutput(payload) {
  const info = payload && typeof payload === "object" ? payload : {};
  const taskId = String(info.task_id || "");
  // A response for a task no longer selected/polled is stale -- drop it and
  // never let it restart or extend polling for the wrong task.
  if (!state.liveOutputTaskId || taskId !== state.liveOutputTaskId) {
    return;
  }
  if (info.ok === false) {
    // "Not there yet" is a transient state, not a terminal error: a task's
    // live-output file often does not exist until the worker starts streaming
    // (output_unavailable / no_process_log_record_for_task on a just-launched
    // task). Show an honest, neutral waiting message -- never the red "fail"
    // terminal error -- and re-arm the poll chain so streamed output appears
    // on its own, with no manual re-selection. The re-arm here is the second
    // terminal outcome of the chain: it must schedule the next poll exactly as
    // the success path does.
    const detail = info.reason ? ` (${String(info.reason)})` : "";
    elements.detailLiveOutputState.textContent = `Waiting for output${detail}...`;
    elements.detailLiveOutputState.className = "validation-label";
    scheduleNextLiveOutputPoll(taskId);
    return;
  }

  const liveness = String(info.liveness_state || info.state || "unknown");
  const exited = ["exited", "completed"].includes(liveness);
  // Finished only when the server has nothing more waiting and the process has ended.
  const finished = !info.truncated && (Number.isFinite(info.exit_code) || exited);
  // The chat names the runner when the payload carries it; otherwise each line's shape decides.
  const runner = firstText(info.runner, info.adapter, info.runtime_adapter);
  if (runner) state.liveOutputRunner = runner;
  appendLiveOutputText(String(info.output || ""), finished);
  if (Number.isFinite(info.next_cursor)) {
    state.liveOutputCursor = info.next_cursor;
  }

  const stderrTail = String(info.stderr_tail || "");
  elements.detailLiveOutputStderr.hidden = stderrTail.length === 0;
  if (stderrTail) {
    elements.detailLiveOutputStderr.textContent = decodeLiveOutput(stderrTail);
  }

  const activity = info.last_activity_at ? formatRelativeTime(info.last_activity_at) : "unknown";
  const exitSuffix = Number.isFinite(info.exit_code) ? ` | exit ${info.exit_code}` : "";
  elements.detailLiveOutputState.textContent =
    `${liveness} | last activity ${activity}${info.truncated ? " | truncated" : ""}${exitSuffix}`;
  elements.detailLiveOutputState.className = `validation-label ${exited ? "pass" : ""}`;

  // A truncated page means more output is already waiting: catch up quickly.
  scheduleNextLiveOutputPoll(taskId, info.truncated ? LIVE_OUTPUT_CATCHUP_POLL_MS : LIVE_OUTPUT_POLL_MS);
}

if (typeof globalThis !== "undefined") {
  globalThis.__AIWORKHUB_LIVE_OUTPUT_FORMATTING__ = {
    decodeLiveOutput,
    redactDisplayText,
    timelineEventsFromText,
    renderFormattedLiveOutput,
    appendLiveOutputText,
    startLiveOutputPolling,
    renderLiveOutput,
    scheduleNextLiveOutputPoll,
    requestTaskDetail,
    clearTaskDetail,
    applyTaskDetail,
    renderTaskDetail,
    noteHostMessage,
    hostSilenceBoundMs,
    TASK_DETAIL_WATCHDOG_MS,
  };
}

function clearTaskDetail() {
  cancelTaskDetailWatchdog();
  state.selectedTaskId = null;
  state.detailRequest += 1;
  persistState();
  elements.detailHeading.textContent = "No task selected";
  delete elements.detailHeading.dataset.title;
  elements.detailStatus.hidden = true;
  elements.detailLoading.hidden = true;
  elements.detailError.hidden = true;
  elements.detailContent.hidden = true;
  elements.detailEmpty.hidden = false;
  elements.detailAiInfraBlock.hidden = true;
  elements.detailAiInfra.replaceChildren();
  resetLiveOutputPanel();
  renderTaskTable();
}

function requestTaskDetail(taskId) {
  if (!TASK_ID_RE.test(taskId)) {
    showToast("Invalid task id");
    return;
  }
  state.selectedTaskId = taskId;
  state.detailRequest += 1;
  persistState();
  renderTaskTable();
  elements.detailHeading.textContent = taskId;
  delete elements.detailHeading.dataset.title;
  elements.detailStatus.hidden = true;
  elements.detailEmpty.hidden = true;
  elements.detailContent.hidden = true;
  elements.detailError.hidden = true;
  elements.detailLoading.hidden = false;
  armTaskDetailWatchdog(taskId, state.detailRequest);
  vscode.postMessage({ type: "selectTask", taskId });
  startLiveOutputPolling(taskId);
}

// NF-2026-02628: only a taskDetail reply clears Loading, and a webview orphaned
// by an extension-host restart gets none. The watchdog bound sits above the
// host's own 60 s TASK_DETAIL_REQUEST_TIMEOUT_MS so a live host always answers
// first (ok or ok:false). It is keyed by the request generation, so a watchdog
// from an earlier selection can never paint over a newer one even if its timer
// was not cancelled. It never clears the selection: a late reply still renders.
function cancelTaskDetailWatchdog() {
  if (taskDetailWatchdogTimer !== null) {
    window.clearTimeout(taskDetailWatchdogTimer);
    taskDetailWatchdogTimer = null;
  }
}

function armTaskDetailWatchdog(taskId, request) {
  cancelTaskDetailWatchdog();
  taskDetailWatchdogTimer = window.setTimeout(() => {
    taskDetailWatchdogTimer = null;
    if (state.selectedTaskId !== taskId || state.detailRequest !== request || elements.detailLoading.hidden) {
      return;
    }
    elements.detailLoading.hidden = true;
    elements.detailError.textContent =
      `No reply for task ${taskId} after ${Math.round(TASK_DETAIL_WATCHDOG_MS / 1000)} s: ${HOST_UNRESPONSIVE_HINT}`;
    elements.detailError.hidden = false;
  }, TASK_DETAIL_WATCHDOG_MS);
}

// Any host message proves a live listener. With auto refresh on, the host
// pushes at least one snapshot per refresh interval while the panel is visible
// (a hidden panel is refreshed on reveal, which clears the banner), so silence for
// HOST_SILENCE_REFRESH_MULTIPLE intervals means the data on screen is stale.
// With auto refresh off the host legitimately stays silent, so no banner.
// A one-shot timer re-armed per message: it never reschedules itself.
function hostSilenceBoundMs() {
  const interval = Number(elements.refreshInterval.value);
  // The <select> (built by extension.js, validated host-side) owns the choices;
  // an unreadable value falls back to its default option.
  const refreshMs = Number.isFinite(interval) && interval > 0 ? interval : DEFAULT_REFRESH_INTERVAL_MS;
  return refreshMs * HOST_SILENCE_REFRESH_MULTIPLE;
}

function showHostSilenceBanner() {
  hostSilenceTimer = null;
  if (hostSilenceBanner || !elements.autoRefresh.checked) {
    return;
  }
  hostSilenceBanner = {
    connectionClass: elements.connectionState.className,
    connectionLabel: elements.connectionLabel.textContent,
    alertHidden: elements.offlineAlert.hidden,
    alertTitle: elements.offlineAlertTitle.textContent,
    alertMessage: elements.offlineAlertMessage.textContent,
  };
  elements.offlineAlert.hidden = false;
  elements.offlineAlertTitle.textContent = "Dashboard disconnected - data is stale";
  const seconds = Math.round((Date.now() - lastHostMessageAt) / 1000);
  elements.offlineAlertMessage.textContent =
    `No update from the extension host for ${seconds} s: ${HOST_UNRESPONSIVE_HINT}`;
  setConnection("offline", "Disconnected");
}

function noteHostMessage() {
  lastHostMessageAt = Date.now();
  if (hostSilenceBanner) {
    // Restore what the shared alert showed before this watchdog took it over;
    // the message itself may then raise or clear a host alert.
    elements.offlineAlert.hidden = hostSilenceBanner.alertHidden;
    elements.offlineAlertTitle.textContent = hostSilenceBanner.alertTitle;
    elements.offlineAlertMessage.textContent = hostSilenceBanner.alertMessage;
    elements.connectionState.className = hostSilenceBanner.connectionClass;
    elements.connectionLabel.textContent = hostSilenceBanner.connectionLabel;
    hostSilenceBanner = null;
  }
  if (hostSilenceTimer !== null) {
    window.clearTimeout(hostSilenceTimer);
  }
  hostSilenceTimer = window.setTimeout(showHostSilenceBanner, hostSilenceBoundMs());
}

// Route a taskDetail reply, dropping any that lost its race. state.selectedTaskId
// is the identity of the current in-flight request: it advances on every
// requestTaskDetail and is cleared by clearTaskDetail -- for example when a
// snapshot from another window archives the selected task while its detail call
// is still outstanding. A reply whose task identity no longer matches the
// current selection (or that arrives with nothing selected) is stale, so it is
// dropped before it can render. That keeps a cleared panel cleared and stops the
// Archive/Restore controls -- bound from renderTaskDetail -- from ever pointing
// at a phantom task no longer in the snapshot. This mirrors renderLiveOutput's
// own liveOutputTaskId guard for the sibling poll reply.
function applyTaskDetail(payload) {
  const data = payload && typeof payload === "object" ? payload : {};
  const card = data.task && typeof data.task === "object" ? data.task : {};
  const replyTaskId = String(card.task_id || data.task_id || "");
  if (!state.selectedTaskId || (replyTaskId !== "" && replyTaskId !== state.selectedTaskId)) {
    return;
  }
  // The reply for the selected task arrived (possibly after the watchdog
  // already fired -- it still renders): the watchdog has nothing left to guard.
  cancelTaskDetailWatchdog();
  if (data.ok === false) {
    elements.detailLoading.hidden = true;
    elements.detailError.textContent = data.error || "Task detail unavailable";
    elements.detailError.hidden = false;
    return;
  }
  renderTaskDetail(card);
}

const FEATURE_LABELS = Object.freeze({
  source_graph: ["Source Graph", "Indexes and retrieves repository source structure. Disabling stops the repository daemon."],
  session_manager: ["Session Manager", "Preserves checkpoints and active development continuity."],
  ai_memory: ["AI Memory", "Stores and retrieves durable project lessons and decisions."],
  knowledge_base: ["Knowledge Base", "Provides authoritative repository facts and contracts."],
  context_graph: ["Manager Context Graph", "Manager-only append-only conversation ledger with deterministic graph projection and bounded retrieval. Worker sessions are excluded."],
});

// Identifies a settings-list control by the data it renders from (not by DOM
// node identity, which replaceChildren always destroys) so focus can follow
// the same logical control -- feature flag, provider, model route or
// language -- across a full settings re-render.
function settingsControlIdentity(element) {
  if (!element || !element.dataset) return null;
  if (element.dataset.settingsTab) return `tab:${element.dataset.settingsTab}`;
  if (element.dataset.modelProvider && (element.dataset.modelAdapter || element.dataset.modelName)) {
    return `model-route:${element.dataset.modelProvider}|${element.dataset.modelAdapter || ""}|${element.dataset.modelName || ""}`;
  }
  if (element.dataset.modelProvider) return `model-provider:${element.dataset.modelProvider}`;
  if (element.dataset.sourceGraphLanguage) return `sg-language:${element.dataset.sourceGraphLanguage}`;
  if (element.dataset.featureSetting) return `feature:${element.dataset.featureSetting}`;
  return null;
}

function settingsControlProvider(identity) {
  if (!identity) return null;
  if (identity.startsWith("model-provider:")) return identity.slice("model-provider:".length);
  if (identity.startsWith("model-route:")) return identity.slice("model-route:".length).split("|")[0];
  return null;
}

function settingsControlSection(identity) {
  if (!identity) return null;
  if (identity.startsWith("tab:")) return identity.slice("tab:".length);
  if (identity.startsWith("model-provider:") || identity.startsWith("model-route:")) return "models";
  if (identity.startsWith("sg-language:")) return "source-graph";
  if (identity.startsWith("feature:")) return "features";
  return null;
}

// Re-focuses the control matching `previousIdentity` in the freshly rendered
// settings list. When that exact row no longer exists (its provider or
// route was toggled away), falls back first to a surviving control under the
// same provider, then to that section's tab button, so focus always lands on
// a real, currently visible control instead of escaping the open dialog.
function restoreSettingsFocus(previousIdentity) {
  if (!previousIdentity) return;
  const controls = Array.from(elements.settingsList.querySelectorAll("input"));
  const exact = controls.find((control) => settingsControlIdentity(control) === previousIdentity);
  if (exact) {
    exact.focus();
    return;
  }
  const provider = settingsControlProvider(previousIdentity);
  if (provider) {
    const sibling = controls.find((control) => settingsControlProvider(settingsControlIdentity(control)) === provider);
    if (sibling) {
      sibling.focus();
      return;
    }
  }
  const section = settingsControlSection(previousIdentity);
  const tabButton = section
    ? Array.from(elements.settingsList.querySelectorAll("[data-settings-tab]")).find((button) => button.dataset.settingsTab === section)
    : null;
  if (tabButton) {
    tabButton.focus();
    return;
  }
  elements.settingsDialog.focus();
}

function settingsStateMessage(className, message) {
  const stateEl = createElement("div", className, message);
  stateEl.setAttribute("role", className.includes("error-state") ? "alert" : "status");
  return stateEl;
}

function settingsTabDefinitions() {
  return [
    ["features", "Features"],
    ["models", "Models"],
    ["source-graph", "Source Graph"],
    ["retention", "Retention"],
    ["telemetry", "Telemetry"],
  ];
}

function renderSettingsPlaceholder(message, className = "panel-state settings-state") {
  const fragment = document.createDocumentFragment();
  const tabs = createElement("div", "settings-tabs");
  const sections = {};
  for (const [id, label] of settingsTabDefinitions()) {
    const button = createElement("button", "settings-tab", label);
    button.type = "button";
    button.dataset.settingsTab = id;
    button.classList.toggle("is-active", state.settingsTab === id);
    button.setAttribute("aria-pressed", String(state.settingsTab === id));
    tabs.appendChild(button);
    const section = createElement("section", "settings-tab-panel");
    section.dataset.settingsPanel = id;
    section.hidden = state.settingsTab !== id;
    sections[id] = section;
  }
  const activeSection = sections[state.settingsTab] || sections.features;
  activeSection.appendChild(settingsStateMessage(className, message));
  fragment.appendChild(tabs);
  for (const section of Object.values(sections)) fragment.appendChild(section);
  elements.settingsList.replaceChildren(fragment);
}

function setSettingsPending(identity, pending, revision, kind) {
  state.settingsPendingIdentity = pending ? identity : null;
  state.settingsPendingRevision = pending ? Number(revision || 0) : 0;
  state.settingsPendingKind = pending ? String(kind || "") : "";
  elements.settingsList.setAttribute("aria-busy", String(Boolean(pending)));
}

// A route's model-policy family is normally its provider, but every OpenCode
// discovered route keeps the upstream provider prefix in its exact model
// identity (openai/gpt-4o, anthropic/claude-x) while its policy owner is
// always "opencode" (see model_settings.policy_route_identity). Grouping by
// effective adapter, not upstream provider, keeps every OpenCode route under
// one OpenCode parent regardless of which vendor it was discovered from.
const OPENCODE_ADAPTER_ID = "opencode_cli";
const OPENCODE_FAMILY = "opencode";

function modelFamilyOf(row) {
  if (String(row.adapter || "") === OPENCODE_ADAPTER_ID) return OPENCODE_FAMILY;
  return String(row.provider || "");
}

function modelFamilyLabel(family) {
  return family === OPENCODE_FAMILY ? "OpenCode" : family;
}

// Which host cut a family's unseen tail. A lower-bound total is only ever
// published by the source that fed that family, and the two bounded discovery
// sources have different owners and different remedies: the OpenCode family's
// tail was cut by the OpenCode host/producer above the backend, the copilot
// family's by the editor host the bridge talks to. One shared label named the
// editor's cap over OpenCode rows it had never been offered, which is the same
// misattribution the split "not loaded" clauses exist to prevent. A Map rather
// than an object literal so a family name arriving from the payload cannot
// reach Object.prototype and read back a label nobody wrote.
const UPSTREAM_HOST_BOUND_LABELS = new Map([
  [OPENCODE_FAMILY, "OpenCode host bound"],
  ["copilot", "editor host bound"],
]);

function upstreamHostBoundLabel(family) {
  // A family with no known producer above it still gets a true statement: the
  // bound is upstream of this view, and this view cannot say whose.
  return UPSTREAM_HOST_BOUND_LABELS.get(family) || "upstream host bound";
}

function isOpencodeOpenAIRoute(route, family) {
  return family === OPENCODE_FAMILY && String(route.model || "").toLowerCase().startsWith("openai/");
}

function settingsFamilyExpanded(family) {
  return (state.settingsCollapsedFamilies || {})[family] !== true;
}

function routeDiscoveredLabel(route) {
  if (route.discovered_from_opencode) return "opencode discovery";
  if (route.discovered_from_editor) return "editor discovery";
  // Checked before the inventory_only fallback below, which would otherwise
  // read "discovered" over a row nothing discovered. This row exists because
  // the owner named the route in models.json while every discovery list that
  // reached the server had already been truncated upstream, so the only true
  // thing to say about its origin is that it was declared.
  if (route.declared_only) return "declared, not discovered";
  // Both truncation flags are tested BEFORE inventory_only, and the order is
  // the correctness, not a tidy-up. A row the backend rebuilt from the owner's
  // declaration because a producer had already cut the discovery list is
  // inventory_only and carries no discovered_from_* evidence, so the fallback
  // below answered "discovered" for it -- precisely the claim the backend
  // declined to make when it published upstream_truncated rather than
  // declared_only. Neither "a host offers this" nor "no host offers this" was
  // measured here, so the label names the bound and stops.
  if (route.upstream_truncated) return "configured, origin unknown past the host bound";
  // A configured row that only reached this tree because the owner had named
  // it: the catalog did supply it and an ingestion bound refused it. The
  // payload used to send this row as declared_only, so the tree said discovery
  // never offered a route the catalog had listed. Plain "configured" would be
  // true but would hide that the source arrived short, which is the one thing
  // a reader needs to know about the counts beside it.
  if (route.source_truncated) return "configured, past the source bound";
  // Only reached by a row with no origin evidence of any kind, and "discovered"
  // is the strongest thing it may say -- every truncation case above has
  // already been answered by the bound that caused it.
  if (route.inventory_only) return "discovered";
  return "configured";
}

function routeAccessLabel(route) {
  if (route.availability_observed === true || route.access_observed === true) return "access observed";
  if (route.availability_observed === false || route.access_observed === false) return "access unverified";
  return "access unknown";
}

function routeLaunchableLabel(route) {
  const launchable = typeof route.launch_eligible === "boolean"
    ? route.launch_eligible
    : Boolean(route.effective_enabled) && Boolean(route.catalog_enabled);
  return launchable ? "launchable" : "not launchable";
}

function routeRoundTripLabel(route) {
  if (route.round_trip_observed === true) return "round-trip confirmed";
  if (route.round_trip_observed === false) return "round-trip failed";
  return "round-trip unknown";
}

// Cost is only ever reported when it is positively known: an absent or
// non-numeric cost field renders as "cost unknown", never "free" -- a listed
// but unpriced route must not read as a free one.
function routeCostLabel(route) {
  if (route.free === true) return "free";
  if (typeof route.estimated_cost_usd === "number") {
    return route.estimated_cost_usd === 0 ? "free" : `${formatMoney(route.estimated_cost_usd)}/task`;
  }
  if (typeof route.cost_usd_per_1k_tokens === "number") {
    return route.cost_usd_per_1k_tokens === 0 ? "free" : `${formatMoney(route.cost_usd_per_1k_tokens)}/1k tok`;
  }
  return "cost unknown";
}

function routeTruthSummary(route) {
  return [
    routeDiscoveredLabel(route),
    routeAccessLabel(route),
    routeLaunchableLabel(route),
    routeRoundTripLabel(route),
    routeCostLabel(route),
  ].join(" · ");
}

function renderSettings(payload, options = {}) {
  state.featureSettingsRequested = false;
  const policyRevision = (value) => {
    const policy = value && value.model_policy;
    if (!policy || policy.ok === false) return 0;
    return Number(policy.revision || 0);
  };
  const incomingRevision = policyRevision(payload);
  const shownRevision = policyRevision(state.featureSettings);
  // A late settings snapshot must not repaint toggles the owner already moved.
  if (shownRevision && incomingRevision && incomingRevision < shownRevision) return;
  if (
    state.settingsPendingKind === "model"
    && state.settingsPendingIdentity
    && incomingRevision
    && incomingRevision <= Number(state.settingsPendingRevision || 0)
  ) {
    return;
  }
  const preservePending = Boolean(options.preservePending && state.settingsPendingIdentity);
  const activeControl = elements.settingsList.contains(document.activeElement)
    ? document.activeElement
    : null;
  const previousIdentity = settingsControlIdentity(activeControl);
  const previousScrollTop = elements.settingsList.scrollTop;
  const previousDialogScrollTop = elements.settingsDialog.scrollTop;
  const previousPageScrollTop = document.scrollingElement ? document.scrollingElement.scrollTop : 0;
  if (!payload || payload.ok !== true || !payload.features) {
    const hasPendingPayload = Boolean(payload && payload.ok === true && !payload.features);
    const shouldPreservePending = hasPendingPayload && Boolean(state.settingsPendingIdentity);
    const message = payload && payload.error
      ? payload.error
      : payload && payload.ok === true
        ? "Loading repository feature settings"
        : "Settings unavailable";
    if (state.featureSettings && state.featureSettings.ok === true) {
      if (!shouldPreservePending) {
        setSettingsPending(null, false);
      }
      renderSettings(state.featureSettings, { preservePending: shouldPreservePending });
      elements.settingsSummary.textContent = message;
      return;
    }
    setSettingsPending(null, false);
    elements.settingsSummary.textContent = message;
    if (!state.featureSettings || !elements.settingsList.children.length) {
      renderSettingsPlaceholder(
        payload && payload.error ? "Repository settings could not be loaded" : message,
        payload && payload.error ? "panel-state error-state settings-state" : "panel-state settings-state",
      );
    }
    elements.settingsList.scrollTop = elements.settingsList.scrollHeight
      ? Math.min(previousScrollTop, elements.settingsList.scrollHeight)
      : previousScrollTop;
    elements.settingsDialog.scrollTop = previousDialogScrollTop;
    if (document.scrollingElement) {
      document.scrollingElement.scrollTop = previousPageScrollTop;
    }
    restoreSettingsFocus(previousIdentity);
    return;
  }
  state.featureSettings = payload;
  if (elements.managerChatModelInput) {
    populateManagerChatModelOptions();
  }
  if (!preservePending) {
    setSettingsPending(null, false);
  }
  elements.settingsSummary.textContent = `Repository-local · revision ${Number(payload.revision || 0)}`;
  const fragment = document.createDocumentFragment();
  const tabs = createElement("div", "settings-tabs");
  const sections = {};
  for (const [id, label] of settingsTabDefinitions()) {
    const button = createElement("button", "settings-tab", label);
    button.type = "button";
    button.dataset.settingsTab = id;
    button.classList.toggle("is-active", state.settingsTab === id);
    button.setAttribute("aria-pressed", String(state.settingsTab === id));
    tabs.appendChild(button);
    const section = createElement("section", "settings-tab-panel");
    section.dataset.settingsPanel = id;
    section.hidden = state.settingsTab !== id;
    sections[id] = section;
  }
  fragment.appendChild(tabs);
  for (const [key, [label, description]] of Object.entries(FEATURE_LABELS)) {
    const row = document.createElement("label");
    row.className = "settings-row";
    const copy = document.createElement("span");
    copy.className = "settings-copy";
    const title = document.createElement("strong");
    title.textContent = label;
    const detail = document.createElement("small");
    if (key === "context_graph" && payload.context_graph_runtime?.ok === true) {
      const runtime = payload.context_graph_runtime;
      const codexCapture = runtime.capture_adapters?.codex === "final_items" ? "Codex auto-capture" : "manual capture";
      detail.textContent = `${description} ${codexCapture} · ${Number(runtime.events || 0)} events · ${Number(runtime.nodes || 0)} nodes · ${Number(runtime.edges || 0)} edges.`;
    } else {
      detail.textContent = description;
    }
    copy.append(title, detail);
    const control = document.createElement("span");
    control.className = "switch-control";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.checked = Boolean(payload.features[key]);
    input.dataset.featureSetting = key;
    if (settingsControlIdentity(input) === state.settingsPendingIdentity) {
      input.disabled = true;
      input.dataset.settingsPending = "true";
    }
    input.setAttribute("aria-label", `${label} enabled`);
    const track = document.createElement("span");
    track.className = "switch-track";
    control.append(input, track);
    row.append(copy, control);
    sections[key === "source_graph" ? "source-graph" : "features"].append(row);
  }
  // The advisor is a per-project choice: extension.js attaches the bound
  // repository's own .aiworkhub/config/claude_advisor.json value to this
  // payload and writes only that file on an update (NF-2026-01075).
  const advisor = payload.claude_advisor;
  if (advisor && Array.isArray(advisor.options) && advisor.options.length) {
    const row = document.createElement("label");
    row.className = "settings-row";
    const copy = document.createElement("span");
    copy.className = "settings-copy";
    copy.append(
      createElement("strong", "", "Claude advisor"),
      createElement("small", "", "Claude Code advisor for this repository's claude_cli workers; skipped when weaker than the worker model or of the same tier."),
    );
    const select = document.createElement("select");
    select.dataset.claudeAdvisor = "true";
    select.setAttribute("aria-label", "Claude advisor model");
    for (const option of advisor.options) {
      const value = String(option);
      const item = document.createElement("option");
      item.value = value;
      item.textContent = value;
      select.appendChild(item);
    }
    select.value = String(advisor.model || "off");
    row.append(copy, select);
    sections.features.append(row);
  }
  // NF-2026-03156: the Manager Chat budget is a per-repository setting. extension.js
  // attaches the bound repository's own .aiworkhub/config/manager_chat.json values
  // (null when unset) and enforces the same bounds on update. Values are set through
  // .value / textContent only; an empty field means no limit / the built-in default.
  const managerChatBudgetSettings = payload.manager_chat && typeof payload.manager_chat === "object" ? payload.manager_chat : null;
  if (managerChatBudgetSettings && managerChatBudgetSettings.repository_bound === true) {
    const row = createElement("div", "settings-row");
    row.dataset.managerChatBudget = "true";
    const copy = createElement("span", "settings-copy");
    copy.append(createElement("strong", "", "Manager Chat budget"));
    const controls = createElement("span", "settings-controls");
    for (const [key, label, placeholder, help] of [
      ["session_limit_usd", "Session limit ($)", "no limit", "When it is reached the chat hands over to a new session. Empty: no limit."],
      ["day_limit_usd", "Day limit ($)", "no limit", "When it is reached the budget chip shows a warning and work continues in a rotated session. Empty: no limit."],
      ["rotate_at_tokens", "Rotation threshold (tokens)", "default", "A session hands over at this size. Empty: built-in default, 0: off."],
    ]) {
      const input = document.createElement("input");
      input.type = "text";
      input.setAttribute("inputmode", "decimal");
      input.setAttribute("autocomplete", "off");
      input.placeholder = placeholder;
      const stored = managerChatBudgetSettings[key];
      input.value = typeof stored === "number" ? String(stored) : "";
      input.dataset.managerChatSetting = key;
      input.setAttribute("aria-label", label);
      const field = createElement("label", "settings-field");
      field.append(createElement("span", "", label), input, createElement("small", "", help));
      controls.append(field);
    }
    row.append(copy, controls);
    sections.features.append(row);
    if (state.settingsFocusManagerChatBudget) window.setTimeout(focusManagerChatBudgetRow, 0);
  }
  // NF-2026-03005: the reviewer-launch and validation timeouts are a
  // per-repository setting. extension.js attaches the bound repository's own
  // .aiworkhub/config/timeouts.json values (defaults when unset) and enforces
  // the same bounds on update. Values are set through .value / textContent only.
  const timeouts = payload.timeouts && typeof payload.timeouts === "object" ? payload.timeouts : null;
  if (timeouts) {
    const row = createElement("div", "settings-row");
    row.dataset.timeoutSettings = "true";
    const copy = createElement("span", "settings-copy");
    copy.append(
      createElement("strong", "", "Timeouts"),
      createElement("small", "", "Seconds before a reviewer launch or the combined-tree validation is stopped; a timeout that fires while the host is overloaded is extended once."),
    );
    const controls = createElement("span", "settings-controls");
    for (const [key, label] of [["reviewer_launch_seconds", "Reviewer launch timeout (seconds)"], ["validation_seconds", "Validation timeout (seconds)"]]) {
      const input = document.createElement("input");
      input.type = "number";
      input.min = "10";
      input.max = "86400";
      input.step = "1";
      input.value = String(timeouts[key] ?? "");
      input.dataset.timeoutSetting = key;
      input.setAttribute("aria-label", label);
      const field = createElement("label", "settings-field");
      field.append(createElement("span", "", label), input);
      controls.append(field);
    }
    row.append(copy, controls);
    sections.features.append(row);
  }
  // NF-2026-02935: the Exchange server is a per-repository setting too, or one for
  // the whole computer. extension.js attaches the bound repository's label, whether
  // it shares this computer's server (`shared`), the url of the file in use and only
  // whether that file holds a token -- never the token -- and writes only those
  // files. Every value is set through .value, .checked or textContent, never parsed
  // as markup.
  const exchange = payload.exchange && typeof payload.exchange === "object" ? payload.exchange : null;
  if (exchange) {
    const bound = exchange.repository_bound === true;
    const fileError = typeof exchange.file_error === "string" ? exchange.file_error : "";
    const row = createElement("div", "settings-row");
    row.dataset.exchangeSettings = "true";
    const copy = createElement("span", "settings-copy");
    copy.append(
      createElement("strong", "", "Exchange server"),
      createElement("small", "", bound
        ? "Ticked, the URL and API key are kept once for this computer; unticked, this repository keeps its own in its git-ignored .aiworkhub/runtime/exchange/client.json. An empty URL turns the exchange off; an empty label uses hub- and the hub id."
        : "Initialize AIWorkHub in this repository to set its Exchange server: the label lives in the repository's own .aiworkhub, the URL and API key there or once for this computer."),
    );
    if (fileError) {
      copy.append(createElement("small", "", fileError.startsWith("machine_")
        ? `The Exchange file for this computer (.aiworkhub/exchange/client.json in your home folder) could not be read (${fileError}); nothing is saved until it is repaired.`
        : `client.json could not be read (${fileError}); nothing is saved until it is repaired.`));
    }
    const controls = createElement("span", "settings-copy");
    const urlInput = document.createElement("input");
    urlInput.type = "text";
    urlInput.dataset.exchangeUrl = "true";
    urlInput.value = String(exchange.server_url || "");
    urlInput.placeholder = "http://exchange-host:port";
    urlInput.spellcheck = false;
    urlInput.setAttribute("aria-label", "Exchange server URL");
    const labelInput = document.createElement("input");
    labelInput.type = "text";
    labelInput.dataset.exchangeLabel = "true";
    labelInput.value = String(exchange.label || "");
    labelInput.maxLength = 64;
    labelInput.placeholder = "Hub label (optional)";
    labelInput.setAttribute("aria-label", "Exchange hub label");
    // A real labelled checkbox: the label wraps the input, so its text names it.
    const sharedLabel = createElement("label", "");
    const sharedInput = document.createElement("input");
    sharedInput.type = "checkbox";
    sharedInput.dataset.exchangeShared = "true";
    sharedInput.checked = exchange.shared === true;
    sharedLabel.append(sharedInput, createElement("span", "", "Use this server for every repository on this computer"));
    const save = createElement("button", "secondary-button", "Save");
    save.type = "button";
    save.dataset.exchangeSave = "true";
    const tokenState = createElement("small", "", fileError
      ? "API key: unknown"
      : `API key: ${exchange.token_stored === true ? "stored" : "not stored"}`);
    const setToken = createElement("button", "secondary-button", "Set API key");
    setToken.type = "button";
    setToken.dataset.exchangeSetToken = "true";
    for (const control of [urlInput, labelInput, sharedInput, save, setToken]) control.disabled = !bound;
    controls.append(urlInput, labelInput, sharedLabel, save, tokenState, setToken);
    // NF-2026-02938: the client's own last hello+pull outcome ({ok, at, error}); nothing
    // is shown while no status exists.
    const syncStatus = exchange.sync && typeof exchange.sync === "object" ? exchange.sync : null;
    if (syncStatus && typeof syncStatus.ok === "boolean" && !fileError) {
      let syncText = `Not connected: ${String(syncStatus.error || "exchange_sync_failed")}`;
      if (syncStatus.ok) {
        const syncedAt = new Date(String(syncStatus.at || ""));
        syncText = Number.isNaN(syncedAt.getTime())
          ? "Connected"
          : `Connected \u00b7 last sync ${syncedAt.toLocaleString()}`;
      }
      const syncState = createElement("small", "", syncText);
      syncState.dataset.exchangeSync = syncStatus.ok ? "connected" : "disconnected";
      controls.append(syncState);
    }
    row.append(copy, controls);
    sections.features.append(row);
  }
  // NF-2026-02953: the workspace checkout is a per-repository setting too.
  // extension.js attaches the bound repository's own .aiworkhub/config/project.json
  // worker_checkout and validation_checkout values and writes only those two keys.
  // The selects hold fixed enum values, set through .value or textContent.
  const checkout = payload.workspace_checkout && typeof payload.workspace_checkout === "object"
    ? payload.workspace_checkout
    : null;
  if (checkout) {
    const bound = checkout.repository_bound === true;
    const fileError = typeof checkout.file_error === "string" ? checkout.file_error : "";
    const invalidKeys = Array.isArray(checkout.invalid_keys) ? checkout.invalid_keys.map(String) : [];
    const row = createElement("div", "settings-row");
    row.dataset.checkoutSettings = "true";
    const copy = createElement("span", "settings-copy");
    copy.append(
      createElement("strong", "", "Workspace checkout"),
      createElement("small", "", bound
        ? "How this repository's task trees are checked out, kept in its .aiworkhub/config/project.json. A sparse worker tree holds only the task's files; a full tree holds the whole repository."
        : "Initialize AIWorkHub in this repository to set its workspace checkout: the values live in the repository's own .aiworkhub/config/project.json."),
    );
    if (fileError) {
      copy.append(createElement("small", "", `project.json could not be read (${fileError}); nothing is saved until it is repaired.`));
    }
    if (invalidKeys.length) {
      copy.append(createElement("small", "", `project.json holds an unsupported value for ${invalidKeys.join(", ")}; Save replaces it.`));
    }
    const controls = createElement("span", "settings-copy");
    const selectOf = (dataKey, label, options, current) => {
      const select = document.createElement("select");
      select.dataset[dataKey] = "true";
      select.setAttribute("aria-label", label);
      for (const [value, text] of options) {
        const item = document.createElement("option");
        item.value = value;
        item.textContent = text;
        select.appendChild(item);
      }
      select.value = String(current);
      return select;
    };
    const workerSelect = selectOf("checkoutWorker", "Worker tree checkout", [
      ["", "Worker tree: repository default"],
      ["sparse", "Worker tree: sparse"],
      ["full", "Worker tree: full"],
    ], checkout.worker_checkout || "");
    const validationSelect = selectOf("checkoutValidation", "Validation and review trees checkout", [
      ["full", "Validation and review trees: full"],
      ["sparse", "Validation and review trees: sparse"],
    ], checkout.validation_checkout || "full");
    const save = createElement("button", "secondary-button", "Save");
    save.type = "button";
    save.dataset.checkoutSave = "true";
    for (const control of [workerSelect, validationSelect, save]) control.disabled = !bound || Boolean(fileError);
    controls.append(workerSelect, validationSelect, save);
    row.append(copy, controls);
    sections.features.append(row);
  }
  const modelPolicy = payload.model_policy && payload.model_policy.ok === true
    ? payload.model_policy
    : null;
  if (modelPolicy) {
    const heading = createElement("div", "settings-group-heading");
    heading.append(
      createElement("strong", "", `Repository model routes · revision ${Number(modelPolicy.revision || 0)}`),
      createElement("small", "", "Disable a provider for this repository, or refine an enabled provider with exact model switches. Disabled parent routes cannot be re-enabled by child switches."),
    );
    sections.models.appendChild(heading);
    const workers = Array.isArray(modelPolicy.catalog?.workers)
      ? modelPolicy.catalog.workers
      : [];
    // Per-provider total/returned/truncated truth from the bounded payload.
    const providerCounts = new Map(
      (Array.isArray(modelPolicy.catalog?.provider_counts) ? modelPolicy.catalog.provider_counts : [])
        .filter((entry) => entry && typeof entry === "object")
        .map((entry) => [String(entry.provider || ""), entry]),
    );
    // What the backend's ingestion caps cost each provider, keyed the same way
    // provider_counts and modelFamilyOf are. Keyed by vendor instead, an
    // xai/opencode_cli shortfall named a family this tree never draws, so the
    // loss was published and no row here could reach it.
    const ingestionLossMap = (entries) => new Map(
      (Array.isArray(entries) ? entries : [])
        .filter((entry) => entry && typeof entry === "object")
        .map((entry) => [String(entry.provider || ""), entry]),
    );
    const ingestionLoss = ingestionLossMap(modelPolicy.catalog?.source_ingestion_loss);
    // The OpenCode discovery probe is bounded separately from the configured
    // catalog, and until now it was cut by a head slice that reported nothing
    // at all -- a whole vendor could vanish from this tree with every published
    // number still adding up. Its loss arrives in the same canonical key space,
    // so the family label can name it beside the catalog's.
    const discoveryLoss = ingestionLossMap(modelPolicy.catalog?.opencode_source?.ingestion_loss);
    // The editor bridge is the third bounded source and was the last one still
    // cut silently: a Copilot host listing more identities than the cap lost
    // the tail, and the count printed beside it described the survivors. It
    // reports in the same key space, so the copilot family can name its own.
    const bridgeLoss = ingestionLossMap(modelPolicy.catalog?.editor_source?.ingestion_loss);
    const discoveredCount = Number(modelPolicy.catalog?.discovered_model_count || 0);
    heading.appendChild(createElement(
      "small",
      "",
      `${discoveredCount} live VS Code/Copilot model${discoveredCount === 1 ? "" : "s"} discovered`,
    ));
    // The compact bound is raised to a correctness floor, and that floor stops
    // at a hard ceiling. When the ceiling binds, routes the owner explicitly
    // configured are not in the row list below -- so there is no checkbox for
    // them, and the only visible symptom would be a tree that quietly stops
    // short. Only the render bound's refusals are claimed here: a route the
    // ingestion bound refused may still be drawn from its declaration, so
    // counting that one as missing would be a claim about the wrong bound.
    const refusedPins = numberValue(modelPolicy.catalog?.pinned_routes_refused);
    const declaredTruncated = Boolean(modelPolicy.catalog?.declared_leaves_truncated);
    if (refusedPins > 0 || declaredTruncated) {
      const declaredCount = numberValue(modelPolicy.catalog?.declared_leaf_count);
      const declaredLimit = numberValue(modelPolicy.catalog?.declared_leaf_limit);
      const notices = [
        refusedPins > 0
          ? `${refusedPins} configured route${refusedPins === 1 ? "" : "s"} past the ${numberValue(modelPolicy.catalog?.row_limit_ceiling)}-row ceiling are not shown`
          : "",
        // A leaf the read never reached is a decision this view never saw, which
        // is not the same failure as one it saw and could not fit.
        declaredTruncated
          ? `models.json declares ${declaredCount} routes, more than the ${declaredLimit} this view reads`
          : "",
      ].filter(Boolean);
      heading.appendChild(createElement(
        "small",
        "settings-model-warning",
        `${notices.join(" · ")} · edit .aiworkhub/config/models.json to narrow the declared set`,
      ));
    }
    // Two-level tree: each provider/effective-adapter family is a collapsible
    // parent, exact model routes are its indented children. OpenCode routes
    // group under one "opencode" family regardless of upstream provider
    // prefix (see modelFamilyOf), so an openai/* identity discovered through
    // OpenCode never appears as a peer of the real OpenAI provider.
    const families = [...new Set(workers.map((row) => modelFamilyOf(row)).filter(Boolean))].sort();
    for (const family of families) {
      const familyRows = workers.filter((row) => modelFamilyOf(row) === family);
      const configured = Object.prototype.hasOwnProperty.call(modelPolicy.providers || {}, family);
      const enabled = configured ? Boolean(modelPolicy.providers[family]) : true;
      const enabledRouteCount = familyRows.filter((row) => Boolean(row.effective_enabled)).length;
      // familyRows is only what the compact bound returned. Printing its
      // length alone reads as the whole provider, so when the backend reports
      // this provider as truncated the label says shown-of-total instead.
      const familyCounts = providerCounts.get(family);
      const familyTotal = familyCounts ? numberValue(familyCounts.total) : familyRows.length;
      // A producer above the backend can cut without reporting how much, and
      // then the total is a floor rather than a count. Printing it bare would
      // restate the defect this label exists to end -- "128 of 128 routes
      // shown" for a host that may be offering three hundred -- so the
      // lower-bound case says so in the number itself.
      const familyTotalIsFloor = Boolean(familyCounts && familyCounts.total_is_lower_bound);
      const familyTruncated = Boolean(familyCounts && familyCounts.truncated)
        && (familyTotal > familyRows.length || familyTotalIsFloor);
      const routeSummary = !familyTruncated
        ? `${familyRows.length} route${familyRows.length === 1 ? "" : "s"}`
        : familyTotalIsFloor
          ? `${familyRows.length} of at least ${familyTotal} routes shown`
          : `${familyRows.length} of ${familyTotal} routes shown`;
      // Two different populations, and the old label mixed them: it printed
      // enabledRouteCount -- the enabled rows among those the bound returned
      // -- against the provider-wide enabled_total, so "28 of 36 enabled"
      // named neither population and read as if 8 shown routes were off. Each
      // number is now stated against the population it was counted over, and
      // when an older payload omits enabled_total only the shown population
      // is claimed.
      const enabledTotalReported = familyCounts
        && familyCounts.enabled_total !== undefined
        && familyCounts.enabled_total !== null
        ? numberValue(familyCounts.enabled_total)
        : null;
      // enabled_total was counted over the rows that survived the backend's
      // ingestion cap, which is the whole provider only when nothing was
      // dropped before that. Calling a partial count "provider-wide" is the
      // same lie as printing 511 of 511 for a 600-row provider, so the
      // denominator the number is actually true against is the one printed.
      const enabledCountedOver = familyCounts
        && familyCounts.enabled_counted_over !== undefined
        && familyCounts.enabled_counted_over !== null
        ? numberValue(familyCounts.enabled_counted_over)
        : familyTotal;
      // "provider-wide" needs the provider's size to be known. When the total
      // is only a floor, a count that merely reaches it has still been counted
      // over part of the provider, so the weaker claim is the true one.
      const enabledScope = enabledCountedOver >= familyTotal && !familyTotalIsFloor
        ? `${enabledTotalReported} of ${familyTotal} enabled provider-wide`
        : `${enabledTotalReported} of ${enabledCountedOver} enabled among loaded routes`;
      const enabledSummary = !familyTruncated
        ? `${enabledRouteCount} enabled`
        : enabledTotalReported === null
          ? `${enabledRouteCount} of ${familyRows.length} shown enabled`
          : `${enabledRouteCount} of ${familyRows.length} shown enabled · ${enabledScope}`;
      // A provider whose rows were cut before they ever reached the render
      // bound says so in its own label. Without it the only visible symptom is
      // a routes-shown figure that silently stops adding up. The three
      // ingestion sources are named separately rather than summed, because
      // "not loaded" has a different remedy depending on which bound refused
      // the row -- and because the same route refused by two of them is one
      // missing row, so a summed figure would not even be a count of routes.
      //
      // Each clause is counted over the SAME deduped population as the
      // routes-shown denominator beside it: absent_routes, the rows no other
      // source supplied. An entry's raw `dropped` is a fact about that probe,
      // not about this tree -- a discovery bound that refused 90 identities of
      // which one was a route nothing else carried printed "90 not loaded"
      // against a 602-route total that was short by exactly one row, which is
      // two populations in one sentence and true of neither.
      const absentRoutes = (entry) => (
        entry && entry.absent_routes !== undefined && entry.absent_routes !== null
          ? numberValue(entry.absent_routes)
          : 0
      );
      // The subset of those absent routes the source's own PRODUCER refused
      // before this backend was offered anything. It has to be split back out
      // rather than printed inside the module's clause: a row the OpenCode
      // parser cut at its 64-identity ceiling was never shown to the discovery
      // bound at all, so "not loaded (discovery bound)" named a cap that never
      // saw the route and pointed the reader at the wrong limit to raise. The
      // backend charges each distinct absent route to one bound and marks the
      // producer's share, so the two are subtracted rather than summed and no
      // route is counted twice.
      const upstreamAbsentRoutes = (entry) => (
        entry
        && entry.upstream_absent_routes !== undefined
        && entry.upstream_absent_routes !== null
          ? numberValue(entry.upstream_absent_routes)
          : 0
      );
      const discoveryEntry = discoveryLoss.get(family);
      const bridgeEntry = bridgeLoss.get(family);
      const familyLoss = absentRoutes(ingestionLoss.get(family));
      const familyDiscoveryUpstreamLoss = upstreamAbsentRoutes(discoveryEntry);
      const familyDiscoveryLoss = Math.max(
        0,
        absentRoutes(discoveryEntry) - familyDiscoveryUpstreamLoss,
      );
      const familyBridgeUpstreamLoss = upstreamAbsentRoutes(bridgeEntry);
      const familyBridgeLoss = Math.max(
        0,
        absentRoutes(bridgeEntry) - familyBridgeUpstreamLoss,
      );
      const lossSummary = [
        familyLoss ? `${familyLoss} not loaded (catalog bound)` : "",
        familyDiscoveryLoss ? `${familyDiscoveryLoss} not loaded (discovery bound)` : "",
        familyDiscoveryUpstreamLoss
          ? `${familyDiscoveryUpstreamLoss} not loaded (OpenCode host bound)`
          : "",
        familyBridgeLoss ? `${familyBridgeLoss} not loaded (editor bound)` : "",
        familyBridgeUpstreamLoss
          ? `${familyBridgeUpstreamLoss} not loaded (editor host cap)`
          : "",
        // The last case has no number, and inventing one is exactly the
        // failure the clauses above exist to prevent. A producer cut its own
        // list before the backend saw it and reported no total, so what is
        // known is that there may be more and not how many.
        //
        // WHICH producer is read off the family rather than assumed. A floor on
        // the opencode family was cut by the OpenCode host above the backend,
        // and naming the editor host there pointed the reader at a cap that had
        // never seen the route -- the same misattribution the split loss
        // clauses above exist to end, restated in the clause that carries no
        // number to check it against.
        familyTotalIsFloor
          ? `more may not be loaded (${upstreamHostBoundLabel(family)})`
          : "",
      ].filter(Boolean).map((part) => ` · ${part}`).join("");
      const familyLabel = modelFamilyLabel(family);
      const familyId = `model-family-${family.replace(/[^a-z0-9]+/gi, "-").toLowerCase() || "family"}`;
      const expanded = settingsFamilyExpanded(family);

      const familyWrap = createElement("div", "settings-model-family");
      const row = document.createElement("div");
      row.className = "settings-row settings-model-provider";

      const toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "settings-model-family-toggle";
      toggle.dataset.modelFamilyToggle = family;
      toggle.setAttribute("aria-expanded", String(expanded));
      toggle.setAttribute("aria-controls", familyId);
      toggle.setAttribute("aria-label", `${familyLabel} routes, ${expanded ? "expanded" : "collapsed"}`);
      toggle.textContent = expanded ? "▾" : "▸";

      const copy = createElement("span", "settings-copy");
      copy.append(
        createElement("strong", "", familyLabel),
        createElement(
          "small",
          "",
          `${routeSummary} · ${enabledSummary}${lossSummary} · ${configured ? "repository override" : "enabled by default"}`,
        ),
      );

      const switchLabel = document.createElement("label");
      switchLabel.className = "switch-control-wrap";
      const control = createElement("span", "switch-control");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.checked = enabled;
      input.dataset.modelProvider = family;
      input.dataset.modelRevision = String(Number(modelPolicy.revision || 0));
      if (settingsControlIdentity(input) === state.settingsPendingIdentity) {
        input.disabled = true;
        input.dataset.settingsPending = "true";
      }
      input.setAttribute("aria-label", `${familyLabel} provider enabled`);
      control.append(input, createElement("span", "switch-track"));
      switchLabel.appendChild(control);

      row.append(toggle, copy, switchLabel);
      familyWrap.appendChild(row);

      const childrenWrap = document.createElement("div");
      childrenWrap.className = "settings-model-family-children";
      childrenWrap.id = familyId;
      childrenWrap.setAttribute("role", "group");
      childrenWrap.hidden = !expanded;

      for (const route of familyRows) {
        const routeRow = document.createElement("label");
        routeRow.className = "settings-row settings-model-route";
        const routeCopy = createElement("span", "settings-copy");
        routeCopy.append(
          createElement("strong", "", String(route.model || route.worker_id || "Model")),
          createElement(
            "small",
            "",
            // Same ordering rule as routeDiscoveredLabel, and for the same
            // defect: "discovered in VS Code" used to be the else-branch of
            // inventory_only, so a row the editor bridge never reported --
            // rebuilt from the declaration after a producer cut the list --
            // named a host that had said nothing about it. The two discovery
            // flags are now tested explicitly, the truncation cases answer for
            // themselves, and the bare inventory fallback claims no origin it
            // cannot evidence.
            route.declared_only
              ? `${String(route.adapter || "unknown adapter")} · declared in models.json · not offered by discovery`
              : route.discovered_from_opencode
                ? `${String(route.adapter || "unknown adapter")} · discovered by OpenCode · no task capability assigned`
                : route.discovered_from_editor
                  ? `${String(route.adapter || "unknown adapter")} · discovered in VS Code · no task capability assigned`
                  : route.upstream_truncated
                    ? `${String(route.adapter || "unknown adapter")} · configured route · the host's list was cut before this view read it`
                    : route.inventory_only
                      ? `${String(route.adapter || "unknown adapter")} · configured route · no source reported its origin`
                      : `${String(route.adapter || "unknown adapter")} · ${String(route.worker_id || "unidentified worker")}`,
          ),
          createElement("small", "settings-model-truth", routeTruthSummary(route)),
        );
        if (isOpencodeOpenAIRoute(route, family)) {
          routeCopy.appendChild(createElement(
            "small",
            "settings-model-warning",
            "May share OpenAI/Codex subscription budget · stays disabled until explicitly enabled",
          ));
        }
        // NF-2026-01355: a stored adapter false is a hard gate with no switch of
        // its own here; name it on the row whose toggle lifts it.
        if (((modelPolicy.adapters || {})[family] || {})[String(route.adapter || "")] === false) {
          routeCopy.appendChild(createElement(
            "small",
            "settings-model-warning",
            `${String(route.adapter)} adapter disabled · enabling this model lifts the adapter gate`,
          ));
        }
        const routeControl = createElement("span", "switch-control");
        const routeInput = document.createElement("input");
        routeInput.type = "checkbox";
        routeInput.checked = Boolean(route.effective_enabled);
        routeInput.disabled = !enabled || !Boolean(route.catalog_enabled);
        routeInput.dataset.modelProvider = family;
        routeInput.dataset.modelAdapter = String(route.adapter || "");
        routeInput.dataset.modelName = String(route.model || "");
        routeInput.dataset.modelRevision = String(Number(modelPolicy.revision || 0));
        if (settingsControlIdentity(routeInput) === state.settingsPendingIdentity) {
          routeInput.disabled = true;
          routeInput.dataset.settingsPending = "true";
        }
        routeInput.setAttribute("aria-label", `${String(route.model || "model")} enabled`);
        routeControl.append(routeInput, createElement("span", "switch-track"));
        routeRow.append(routeCopy, routeControl);
        childrenWrap.appendChild(routeRow);
      }

      familyWrap.appendChild(childrenWrap);
      sections.models.appendChild(familyWrap);
    }
    if (!workers.length) {
      sections.models.appendChild(createElement("div", "panel-state", "No configured model routes"));
    }
  } else {
    sections.models.appendChild(createElement(
      "div",
      "panel-state error-state",
      payload.model_policy?.error || "Model policy unavailable",
    ));
  }
  const policy = payload.source_graph_policy;
  if (policy && policy.ok === true && Array.isArray(policy.languages)) {
    const heading = document.createElement("div");
    heading.className = "settings-group-heading";
    const title = document.createElement("strong");
    title.textContent = `Source Graph languages · ${Number(policy.enabled_count || 0)}/${Number(policy.language_count || 0)} enabled`;
    const detail = document.createElement("small");
    detail.textContent = "Repository-local indexing families. Semantic capability is shown explicitly; file evidence records exact path, size and hash without fabricating symbols.";
    heading.append(title, detail);
    sections["source-graph"].append(heading);
    const grid = document.createElement("div");
    grid.className = "settings-language-grid";
    for (const language of policy.languages) {
      const row = document.createElement("label");
      row.className = "settings-row settings-language-row";
      const copy = document.createElement("span");
      copy.className = "settings-copy";
      const languageTitle = document.createElement("strong");
      languageTitle.textContent = String(language.label || language.id || "Language");
      const languageDetail = document.createElement("small");
      const extensions = Array.isArray(language.extensions) ? language.extensions.join(" ") : "";
      languageDetail.textContent = `${String(language.capability || "file_evidence").replaceAll("_", " ")} · ${extensions}`;
      copy.append(languageTitle, languageDetail);
      const control = document.createElement("span");
      control.className = "switch-control";
      const input = document.createElement("input");
      input.type = "checkbox";
      input.checked = Boolean(language.enabled);
      input.dataset.sourceGraphLanguage = String(language.id || "");
      input.dataset.sourceGraphRevision = String(Number(policy.revision || 0));
      if (settingsControlIdentity(input) === state.settingsPendingIdentity) {
        input.disabled = true;
        input.dataset.settingsPending = "true";
      }
      input.setAttribute("aria-label", `${languageTitle.textContent} indexing enabled`);
      const track = document.createElement("span");
      track.className = "switch-track";
      control.append(input, track);
      row.append(copy, control);
      grid.append(row);
    }
    sections["source-graph"].append(grid);
  }
  const retention = payload.retention_policy && typeof payload.retention_policy === "object"
    ? payload.retention_policy
    : {};
  const retentionOverview = createElement("div", "settings-metric-grid");
  for (const [label, value, detail] of [
    ["Worker logs", `${numberValue(retention.logs_days) || 7} days`, "Finished task output; active/review evidence remains protected"],
    ["Terminal worktrees", `${numberValue(retention.terminal_runs_days) || 30} days`, "Clean, pushed and repository-owned worktrees only"],
    ["Archived tasks", `${numberValue(retention.archived_tasks_days) || 90} days`, "Then eligible for seven-day undo quarantine; callbacks remain protected"],
    ["Graph generations", formatCount(retention.source_graph_generations || 3), "Latest immutable index generations retained"],
    ["Worktree ceiling", formatBytes(retention.worktree_max_bytes), "Repository-local storage warning threshold"],
  ]) {
    const card = createElement("div", "settings-metric-card");
    card.append(createElement("span", "usage-label", label), createElement("strong", "", value), createElement("small", "", detail));
    retentionOverview.appendChild(card);
  }
  sections.retention.append(retentionOverview, createElement(
    "div", "telemetry-note", "Cleanup is preview-first: quarantine, seven-day undo, then explicit permanent purge. Processing and Review tasks are never purge candidates.",
  ));

  const telemetry = state.snapshot && state.snapshot.source_graph_telemetry
    && typeof state.snapshot.source_graph_telemetry === "object"
    ? state.snapshot.source_graph_telemetry
    : {};
  const telemetryOverview = createElement("div", "settings-metric-grid");
  for (const [label, value, detail] of [
    ["Continuous live use", `${numberValue(telemetry.live_rate).toFixed(1)}%`, `${formatCount(telemetry.source_graph_live_tasks)}/${formatCount(telemetry.gated_tasks)} gated tasks`],
    ["Fresh use", `${numberValue(telemetry.fresh_rate).toFixed(1)}%`, `${formatCount(telemetry.source_graph_fresh_calls)} authenticated calls`],
    ["Zero-hit", formatCount(telemetry.source_graph_zero_hit_calls), "Visible misses; never silently counted as useful context"],
    ["Policy violations", formatCount(telemetry.policy_violations), `${formatCount(telemetry.raw_discovery_denials)} raw-discovery denials observed`],
  ]) {
    const card = createElement("div", "settings-metric-card");
    card.append(createElement("span", "usage-label", label), createElement("strong", "", value), createElement("small", "", detail));
    telemetryOverview.appendChild(card);
  }
  sections.telemetry.append(telemetryOverview, createElement(
    "div", "telemetry-note", "Only HMAC-verified worker MCP receipts are counted. Model prose, injected-only context and inferred token savings are reported separately.",
  ));
  for (const section of Object.values(sections)) fragment.appendChild(section);
  elements.settingsList.replaceChildren(fragment);
  elements.settingsList.scrollTop = elements.settingsList.scrollHeight
    ? Math.min(previousScrollTop, elements.settingsList.scrollHeight)
    : previousScrollTop;
  elements.settingsDialog.scrollTop = previousDialogScrollTop;
  if (document.scrollingElement) {
    document.scrollingElement.scrollTop = previousPageScrollTop;
  }
  restoreSettingsFocus(previousIdentity);
  if (!preservePending) {
    setSettingsPending(null, false);
  }
}

// ═══ HISTORY_PAGE_BEGIN ═══════════════════════════════════════════════════
// The History page: eight canonical-store series, rendered on their own
// surface rather than folded into the live KPI panel.
//
// WHY A SEPARATE PAGE. `kpi_analytics` is computed over the LIVE PROCESS
// REPORT -- it reports 37 observed runs and truncated: true. `history_series`
// reads the canonical store: 6,232 terminal events across 43 observed days.
// The two answer different questions ("what is happening now" vs "what has
// this system done"), and putting the second inside the first would make the
// live panel wait on a 2.9 s cold canonical read. This page renders only when
// it is opened, and the snapshot render never blocks on it.
//
// WHAT THE PAGE LEADS WITH. Every problematic metric is worth more than a
// successful one, because the problematic ones are what the system learns
// from. So the failure taxonomy, the transports that report no telemetry at
// all, the rejection depth and the coverage gaps get panels and room; the
// baseline outcome gets one number and a footer line. That is the same
// decision the KPI "Failure modes" panel already made, for the same reason.
//
// THE ONE RULE THAT OUTRANKS THE OTHERS: UNKNOWN IS NOT ZERO. The payload says
// so itself -- `absent_metrics_are_unknown_not_zero: true`, a null
// `cost_usd_total`, `measured: false` blocks with a reason, an
// `acceptance_rate` of null over an empty denominator, and day rows that
// simply do not exist for days the store has no events for. Nothing on this
// page plots an absent value at zero. A day with no row renders as a GAP
// column with a dashed axis segment under it; an unmeasured rate renders as
// the words "not measured"; an unknown share renders as a dashed, unfilled
// track. Solid fill means measured. That is the whole visual grammar.

// The same entity -> fill map the KPI panel uses, by slot id. It is declared
// again here rather than shared because the KPI map is function-scoped inside
// renderKpis(); `history-charts.test.js` parses BOTH declarations out of this
// file and fails if they ever disagree, so this is a checked mirror and not a
// second source of truth. Colour follows the ENTITY, never its rank: filtering
// the page to one population changes which series are drawn and never which
// fill any survivor wears.
const HISTORY_SLOT_STATES = [
  ["review_ready", ["review_ready"]],
  ["decided", ["cancelled", "scope_rejected"]],
  ["validation_failed", ["validation_failed"]],
  ["worker_failed", ["worker_failed"]],
  ["run_failed", [
    "launch_failed", "timed_out", "exited", "finalize_failed",
    "liveness_lost", "output_budget_exceeded", "token_budget_exceeded",
  ]],
  ["blocked", ["blocked"]],
  ["other", []],
];

const HISTORY_SLOT_OF_STATE = new Map();
for (const [slot, states] of HISTORY_SLOT_STATES) {
  for (const state of states) HISTORY_SLOT_OF_STATE.set(state, slot);
}

// An unrecognised substatus folds into a failure slot only when it says so in
// the naming convention the backend uses for every failure it emits; anything
// else takes the neutral slot rather than being guessed into an alarm colour.
function historySlotForState(name) {
  const key = String(name || "");
  return HISTORY_SLOT_OF_STATE.get(key) || (/_failed$/.test(key) ? "run_failed" : "other");
}

// Entities this page draws that are not terminal substatuses. `rejected` takes
// the DECISION colour, not the failure colour: a manager rejecting a card is a
// decision, exactly like `cancelled` and `scope_rejected`, and the palette
// already reserves red for the machine failing. Painting a review verdict red
// would say the run broke, which is not what happened.
const HISTORY_ENTITY_SLOT = new Map([
  ["accepted", "review_ready"],
  ["rejected", "decided"],
  ["evidence_measured", "review_ready"],
  ["nothing_measured", "other"],
  // verdict_absent is not a pass and not a failure -- the payload's own legend
  // says "unknown". It gets the unknown treatment, never a fill.
  ["verdict_absent", "unknown"],
]);

function historyEntityClass(entity) {
  const key = String(entity || "");
  if (HISTORY_ENTITY_SLOT.has(key)) return `entity-${HISTORY_ENTITY_SLOT.get(key)}`;
  return `entity-${historySlotForState(key)}`;
}

const HISTORY_POPULATIONS = ["work_card", "reviewer_child", "unknown_topic"];
const HISTORY_POPULATION_LABEL = {
  work_card: "Work cards",
  reviewer_child: "Reviewer children",
  unknown_topic: "Unknown topic",
};
// Mirrors history_series.MAX_DAY_BUCKETS. A span wider than this is bounded
// here rather than minting thousands of DOM columns.
const HISTORY_MAX_DAY_COLUMNS = 400;
const HISTORY_DAY_MS = 86400000;

const historyLabel = (name) => String(name || "unknown").replaceAll("_", " ");

// NF-2026-00675. The default snapshot is snapshot_mode "summary": the server
// keeps a bounded field set, names the rest in omitted_fields, and the
// extension then asks for the full shape. A field the server DELIBERATELY DID
// NOT SEND is not a field the server COULD NOT PRODUCE, and rendering the two
// identically makes a panel assert an unavailability nobody ever measured --
// this repository's own forbidden shape, on the operator-facing surface.
//
// "present" -> the payload carries it. "pending" -> this payload was never
// going to carry it and the full snapshot is still on its way. "absent" ->
// only when a full snapshot genuinely does not carry it.
//
// omitted_fields is honoured when it names the field but is never required:
// measured against the live server, history_series is missing from the summary
// AND missing from its own omitted_fields list, so a check that trusted only
// that list would call it "absent" and print exactly the wrong word.
// snapshot_mode is the authority.
function snapshotFieldState(snapshot, key) {
  if (!snapshot || typeof snapshot !== "object") return "pending";
  const value = snapshot[key];
  if (value !== undefined && value !== null) return "present";
  const mode = String(snapshot.snapshot_mode || "").trim().toLowerCase();
  if (mode === "summary") return "pending";
  if (asArray(snapshot.omitted_fields).map(String).includes(String(key))) return "pending";
  if (snapshot.full_snapshot_available === true) return "pending";
  return "absent";
}

// ── Small formatters. Each one has an unmeasured answer that is a WORD ──────
function historyRate(value) {
  return isMeasured(value) ? `${(Number(value) * 100).toFixed(1)}%` : NO_MEASUREMENT_LABEL;
}

function historyExactCount(value) {
  return isMeasured(value) ? new Intl.NumberFormat().format(Number(value)) : NO_MEASUREMENT_LABEL;
}

function historyDuration(seconds) {
  if (!isMeasured(seconds)) return NO_MEASUREMENT_LABEL;
  const total = Math.max(0, Math.round(Number(seconds)));
  if (total < 60) return `${total}s`;
  if (total < 3600) return `${Math.floor(total / 60)}m ${total % 60}s`;
  if (total < 86400) return `${Math.floor(total / 3600)}h ${Math.floor((total % 3600) / 60)}m`;
  return `${Math.floor(total / 86400)}d ${Math.floor((total % 86400) / 3600)}h`;
}

// ── Building blocks ────────────────────────────────────────────────────────
function historyPanel(title, note) {
  const panel = createElement("section", "history-panel");
  panel.appendChild(createElement("h3", "history-panel-title", title));
  if (note) panel.appendChild(createElement("p", "history-panel-note", note));
  return panel;
}

function historyStat(label, value, detail) {
  const tile = createElement("div", "history-stat");
  tile.appendChild(createElement("span", "history-stat-label", label));
  tile.appendChild(createElement("strong", "history-stat-value", value));
  if (detail) tile.appendChild(createElement("span", "history-stat-detail", detail));
  tile.title = `${label}: ${value}${detail ? ` · ${detail}` : ""}`;
  return tile;
}

function historyEmpty(panel, message) {
  panel.appendChild(createElement("div", "history-empty", message));
  return panel;
}

// Up to four series are direct-labelled as well as legended, so identity never
// has to travel through the colour channel at all.
function historyDirectLabels(parts) {
  const strip = createElement("div", "history-direct-labels");
  const total = parts.reduce((sum, part) => sum + Math.max(0, numberValue(part.count)), 0);
  for (const part of parts) {
    const count = Math.max(0, numberValue(part.count));
    const share = total ? Math.round((count / total) * 1000) / 10 : 0;
    strip.appendChild(createElement(
      "span",
      `history-direct-label ${historyEntityClass(part.entity)}`,
      `${part.label} ${share}%`,
    ));
  }
  return strip;
}

// One series needs no legend -- the panel title already names it. Two or more
// always get one, and up to four are direct-labelled as well, so identity is
// never carried by colour alone. The legend is the chart's table view: one row
// per ENTITY with its own name, count and share, so it survives greyscale, a
// colour-blind reader and a screen reader.
function historyLegend(entries) {
  const legend = createElement("div", "history-legend");
  const total = entries.reduce((sum, entry) => sum + Math.max(0, numberValue(entry.count)), 0);
  for (const entry of entries) {
    const count = numberValue(entry.count);
    const share = total ? Math.round((count / total) * 1000) / 10 : 0;
    const item = createElement("span", `history-legend-item ${historyEntityClass(entry.entity)}`);
    const swatch = createElement("i");
    swatch.setAttribute("aria-hidden", "true");
    item.append(
      swatch,
      createElement("span", "history-legend-name", entry.label),
      createElement("b", "", historyExactCount(count)),
      createElement("span", "history-legend-share", `${share}%`),
    );
    item.title = `${entry.label}: ${historyExactCount(count)} of ${historyExactCount(total)}`;
    item.setAttribute("aria-label", `${entry.label}: ${count}, ${share}%`);
    legend.appendChild(item);
  }
  return legend;
}

// A ranked row: label, figure, and a track that is FILLED when the value was
// measured and left DASHED AND EMPTY when it was not. The dashed empty track
// is the page's one way of drawing an unknown, and it is used identically for
// a missing day, an unmeasured rate and an uncovered population.
function historyBarRow(options) {
  const measured = options.measured !== false;
  const row = createElement("div", `history-row${measured ? "" : " is-unknown"}`);
  const heading = createElement("div", "history-row-heading");
  const figure = createElement("strong", "history-row-value", measured ? options.value : NO_MEASUREMENT_LABEL);
  if (options.unit) figure.append(createElement("span", "history-row-unit", options.unit));
  heading.append(createElement("span", "history-row-label", options.label), figure);
  const track = createElement("div", "history-row-track");
  if (measured) {
    const fill = createElement("span", `history-row-fill ${historyEntityClass(options.entity || "other")}`);
    const maximum = Math.max(0, numberValue(options.maximum));
    const magnitude = Math.max(0, numberValue(options.magnitude));
    fill.style.width = `${maximum ? Math.max(magnitude ? 2 : 0, Math.round((magnitude / maximum) * 100)) : 0}%`;
    track.appendChild(fill);
  }
  row.append(heading, track);
  row.title = `${options.label}: ${measured ? options.value : NO_MEASUREMENT_LABEL}${options.unit ? ` ${options.unit}` : ""}`;
  return row;
}

// A proportional composition strip. Segments are flex weights, never height or
// width percentages, so they can never sum past the strip no matter how many
// share it; an unknown part is drawn as a dashed empty segment, present in the
// composition and visibly not a measurement.
function historyCompositionBar(parts, ariaLabel) {
  const bar = createElement("div", "history-composition");
  bar.setAttribute("role", "img");
  bar.setAttribute("aria-label", ariaLabel);
  const total = parts.reduce((sum, part) => sum + Math.max(0, numberValue(part.count)), 0);
  for (const part of parts) {
    const count = Math.max(0, numberValue(part.count));
    if (!count) continue;
    const share = total ? Math.round((count / total) * 1000) / 10 : 0;
    const unknown = historyEntityClass(part.entity) === "entity-unknown";
    const segment = createElement("span", `history-composition-part ${historyEntityClass(part.entity)}${unknown ? " is-unknown" : ""}`);
    segment.style.flexGrow = String(count);
    segment.style.flexBasis = "0%";
    segment.title = `${part.label}: ${historyExactCount(count)} (${share}%)`;
    segment.setAttribute("aria-label", `${part.label}: ${count}, ${share}%`);
    bar.appendChild(segment);
  }
  return bar;
}

// Every calendar day in the observed span, so a day the canonical store holds
// no row for becomes a VISIBLE GAP rather than silently closing up and letting
// the neighbours touch. Closing the gap is the lie: it draws 43 days of
// continuous work over a span that has five days nobody measured.
function historyDayKeys(firstDay, lastDay) {
  const start = Date.parse(`${String(firstDay)}T00:00:00Z`);
  const end = Date.parse(`${String(lastDay)}T00:00:00Z`);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return [];
  const days = [];
  for (let at = start; at <= end && days.length < HISTORY_MAX_DAY_COLUMNS; at += HISTORY_DAY_MS) {
    days.push(new Date(at).toISOString().slice(0, 10));
  }
  return days;
}

function historySpan(rows, window_) {
  const observed = rows.map((row) => String(row.day || "")).filter(Boolean).sort();
  const first = (window_ && window_.first_day) || observed[0] || "";
  const last = (window_ && window_.last_day) || observed[observed.length - 1] || "";
  const keys = historyDayKeys(first, last);
  return keys.length ? keys : observed;
}

// A stacked column per day. Columns are keyed by DAY, not by array position:
// a day with no row gets a column whose axis segment is dashed and whose stack
// is empty, and whose accessible name says "not measured" -- never a zero-height
// bar, which in a column chart still reads as a measured zero.
function historyColumnChart(columns, ariaLabel) {
  const chart = createElement("div", "history-columns");
  chart.setAttribute("role", "img");
  chart.setAttribute("aria-label", ariaLabel);
  const maximum = Math.max(1, ...columns.map((column) => Math.max(0, numberValue(column.total))));
  for (const column of columns) {
    const measured = column.measured !== false;
    const cell = createElement("div", `history-column${measured ? "" : " is-gap"}`);
    if (measured) {
      // A measured zero is allowed to draw nothing -- but its axis segment
      // stays SOLID. The dashed segment under a gap column is what separates
      // "we measured no events that day" from "we have no row for that day".
      const total = Math.max(0, numberValue(column.total));
      const stack = createElement("div", "history-stack");
      stack.style.height = `${total ? Math.max(4, Math.round((total / maximum) * 100)) : 0}%`;
      const floor = total * 0.03;
      for (const segment of asArray(column.segments)) {
        const count = Math.max(0, numberValue(segment.count));
        if (!count) continue;
        const piece = createElement("span", `history-segment ${historyEntityClass(segment.entity)}`);
        piece.style.flexGrow = String(Math.max(count, floor));
        piece.style.flexBasis = "0%";
        piece.title = `${column.day}: ${historyExactCount(count)} ${segment.label}`;
        piece.setAttribute("aria-label", `${segment.label}: ${count} on ${column.day}`);
        stack.appendChild(piece);
      }
      cell.appendChild(stack);
      cell.title = `${column.day}: ${historyExactCount(total)} ${column.unit || "events"}`;
      cell.setAttribute("aria-label", `${column.day}: ${total} ${column.unit || "events"}`);
    } else {
      cell.appendChild(createElement("div", "history-stack"));
      cell.title = `${column.day}: ${NO_MEASUREMENT_LABEL}`;
      cell.setAttribute("aria-label", `${column.day}: ${NO_MEASUREMENT_LABEL}`);
    }
    cell.appendChild(createElement("span", "history-column-label", String(column.day || "").slice(5)));
    chart.appendChild(cell);
  }
  return chart;
}

// Accepted above the axis, rejected below it. Polarity is the honest encoding
// for a decision: the two are opposite outcomes of the same event, and a
// stacked column would make the day's height read as throughput instead.
// Both halves are the same unit and the same scale, so this is one chart, not
// two measures sharing an axis.
function historyDivergingChart(columns, ariaLabel) {
  const chart = createElement("div", "history-diverging");
  chart.setAttribute("role", "img");
  chart.setAttribute("aria-label", ariaLabel);
  const maximum = Math.max(1, ...columns.map((column) => Math.max(
    Math.abs(numberValue(column.up)),
    Math.abs(numberValue(column.down)),
  )));
  for (const column of columns) {
    const measured = column.measured !== false;
    const cell = createElement("div", `history-diverging-column${measured ? "" : " is-gap"}`);
    const upper = createElement("div", "history-diverging-up");
    const lower = createElement("div", "history-diverging-down");
    if (measured) {
      const up = Math.max(0, numberValue(column.up));
      const down = Math.max(0, numberValue(column.down));
      if (up) {
        const bar = createElement("span", `history-diverging-bar ${historyEntityClass("accepted")}`);
        bar.style.height = `${Math.max(3, Math.round((up / maximum) * 100))}%`;
        bar.title = `${column.day}: ${historyExactCount(up)} accepted`;
        bar.setAttribute("aria-label", `accepted: ${up} on ${column.day}`);
        upper.appendChild(bar);
      }
      if (down) {
        const bar = createElement("span", `history-diverging-bar ${historyEntityClass("rejected")}`);
        bar.style.height = `${Math.max(3, Math.round((down / maximum) * 100))}%`;
        bar.title = `${column.day}: ${historyExactCount(down)} rejected`;
        bar.setAttribute("aria-label", `rejected: ${down} on ${column.day}`);
        lower.appendChild(bar);
      }
      cell.title = `${column.day}: ${historyExactCount(up)} accepted, ${historyExactCount(down)} rejected`;
      cell.setAttribute("aria-label", `${column.day}: ${up} accepted, ${down} rejected`);
    } else {
      cell.title = `${column.day}: ${NO_MEASUREMENT_LABEL}`;
      cell.setAttribute("aria-label", `${column.day}: ${NO_MEASUREMENT_LABEL}`);
    }
    cell.append(upper, lower, createElement("span", "history-column-label", String(column.day || "").slice(5)));
    chart.appendChild(cell);
  }
  return chart;
}

// ── The panels ─────────────────────────────────────────────────────────────

// Series 1 + 3, composition. STAT TILES, not a chart: a share of a total is
// one number, and a chart with one point is a table that took a panel.
function historyOverviewPanel(series) {
  const panel = historyPanel("Measured history", "");
  const strip = createElement("div", "history-stat-strip");
  const window_ = (series && series.window) || {};
  const composition = (series && series.terminal_composition) || {};
  const decisions = (series && series.daily_decisions) || {};
  const totals = (decisions && decisions.totals) || {};
  const retry = (series && series.retry_economics) || {};
  const usage = (series && series.usage) || {};
  const cost = (usage && usage.cost_quality) || {};
  const risk = ((series && series.risk_tier_distribution) || {}).by_population || {};
  const latency = (series && series.latency) || {};
  const anomalies = (latency && latency.anomalies) || {};

  strip.appendChild(historyStat(
    "Observed days",
    historyExactCount(window_.observed_days),
    `${window_.first_day || "?"} to ${window_.last_day || "?"} · ${historyExactCount(window_.days)}-day window`,
  ));
  strip.appendChild(historyStat(
    "Terminal events",
    historyExactCount(composition.events),
    `${historyRate((composition.failures || {}).share)} did not reach ${composition.baseline ? historyLabel(composition.baseline.substatus) : "the baseline"}`,
  ));
  const work = totals.work_card || {};
  strip.appendChild(historyStat(
    "Work-card acceptance",
    historyRate(work.acceptance_rate),
    `${historyExactCount(work.accepted)} of ${historyExactCount(work.decided)} decided cards`,
  ));
  const child = totals.reviewer_child || {};
  strip.appendChild(historyStat(
    "Reviewer-child acceptance",
    historyRate(child.acceptance_rate),
    `${historyExactCount(child.accepted)} of ${historyExactCount(child.decided)} · never counted as work`,
  ));
  strip.appendChild(historyStat(
    "Retry share of tokens",
    historyRate((retry.retry_share || {}).of_tokens),
    `${historyRate((retry.retry_share || {}).of_records)} of usage records are retries`,
  ));
  // The cost total is UNKNOWN, not the observed sum. Printing the observed sum
  // as "total spend" would understate it by whatever the 79.7% of records that
  // carry no cost actually cost.
  strip.appendChild(historyStat(
    "Cost observed",
    isMeasured(cost.cost_usd_observed) ? formatMoney(cost.cost_usd_observed) : NO_MEASUREMENT_LABEL,
    `lower bound · ${historyRate(cost.coverage)} of records priced · total ${NO_MEASUREMENT_LABEL}`,
  ));
  const workRisk = risk.work_card || {};
  strip.appendChild(historyStat(
    "Risk-tier coverage",
    historyRate(workRisk.coverage),
    `${historyExactCount(workRisk.risk_tier_unknown)} work cards carry no tier`,
  ));
  strip.appendChild(historyStat(
    "Negative durations",
    historyExactCount(anomalies.negative_run),
    "run durations whose end precedes their start; never clamped",
  ));
  panel.appendChild(strip);
  return panel;
}

// Series 1, the taxonomy. A ranked bar per failure class, UNCAPPED and
// unfolded: a six-event class gets the same row, the same label and the same
// legibility as a sixteen-hundred-event one, because each one names a
// different thing to go and fix. One hue on purpose -- identity is carried by
// the row label, so spending the colour channel on it too would re-encode what
// the label and the bar length already say.
function historyFailurePanel(series, population) {
  const composition = (series && series.terminal_composition) || {};
  if (composition.measured === false) {
    return historyEmpty(historyPanel("Failure modes", ""), `Terminal composition ${NO_MEASUREMENT_LABEL}`);
  }
  const scoped = population === "all"
    ? { baseline: (composition.baseline || {}).events, failures: (composition.failures || {}).by_substatus || {} }
    : (composition.by_population || {})[population] || { baseline: 0, failures: {} };
  const entries = Object.keys(scoped.failures || {})
    .map((name) => ({ name, count: numberValue(scoped.failures[name]) }))
    .filter((entry) => entry.count > 0)
    .sort((left, right) => right.count - left.count || (left.name < right.name ? -1 : 1));
  const failureTotal = entries.reduce((sum, entry) => sum + entry.count, 0);
  const baseline = numberValue(scoped.baseline);
  const panel = historyPanel(
    "Failure modes",
    `${historyExactCount(failureTotal)} of ${historyExactCount(failureTotal + baseline)} terminal events did not reach ${historyLabel((composition.baseline || {}).substatus || "review_ready")}`,
  );
  if (!entries.length) {
    return historyEmpty(panel, "No failed terminal events in this population");
  }
  const maximum = Math.max(1, ...entries.map((entry) => entry.count));
  for (const entry of entries) {
    const share = failureTotal ? Math.round((entry.count / failureTotal) * 1000) / 10 : 0;
    const causes = ((composition.evidence_cause_by_substatus || {})[entry.name]) || {};
    const causeText = Object.keys(causes)
      .sort((left, right) => numberValue(causes[right]) - numberValue(causes[left]))
      .map((cause) => `${historyExactCount(causes[cause])} ${historyLabel(cause)}`)
      .join(", ");
    const row = historyBarRow({
      label: historyLabel(entry.name),
      value: historyExactCount(entry.count),
      unit: `${share}%`,
      magnitude: entry.count,
      maximum,
      entity: entry.name,
    });
    if (causeText) row.title = `${historyLabel(entry.name)}: ${historyExactCount(entry.count)} (${share}% of failures) · ${causeText}`;
    panel.appendChild(row);
  }
  // The baseline collapses to one quiet line. It is the largest slice and the
  // least informative -- what happens when nothing goes wrong -- and no
  // resolution is spent subdividing it.
  const footer = createElement("div", "history-footer");
  const swatch = createElement("i", historyEntityClass("review_ready"));
  swatch.setAttribute("aria-hidden", "true");
  footer.append(
    swatch,
    createElement("span", "", historyLabel((composition.baseline || {}).substatus || "review_ready")),
    createElement("b", "", historyExactCount(baseline)),
  );
  panel.appendChild(footer);
  return panel;
}

// Series 1, the coverage question underneath the taxonomy. Three named parts
// of one whole -- a composition, so one 100% strip with a legend, not three
// bars that invite a comparison between them. `verdict_absent` is the reason
// the panel exists: the payload's own legend calls it "unknown, not a pass and
// not a failure", so it is drawn as an unknown and never as a fill.
function historyEvidencePanel(series) {
  const composition = (series && series.terminal_composition) || {};
  const causes = composition.evidence_cause_by_substatus || {};
  const legend = composition.evidence_cause_legend || {};
  const names = Object.keys(legend).length
    ? Object.keys(legend)
    : ["evidence_measured", "nothing_measured", "verdict_absent"];
  const totals = new Map(names.map((name) => [name, 0]));
  for (const substatus of Object.keys(causes)) {
    for (const cause of Object.keys(causes[substatus] || {})) {
      totals.set(cause, numberValue(totals.get(cause)) + numberValue(causes[substatus][cause]));
    }
  }
  const parts = Array.from(totals.entries())
    .map(([entity, count]) => ({ entity, label: historyLabel(entity), count }))
    .filter((part) => part.count > 0);
  const panel = historyPanel(
    "Evidence verdict coverage",
    String(legend.verdict_absent || "no deterministic verdict was recorded on the event"),
  );
  if (!parts.length) return historyEmpty(panel, `Evidence verdicts ${NO_MEASUREMENT_LABEL}`);
  const total = parts.reduce((sum, part) => sum + part.count, 0);
  panel.appendChild(historyCompositionBar(
    parts,
    `Evidence verdict coverage across ${total} terminal events: ${parts.map((part) => part.label).join(", ")}`,
  ));
  panel.appendChild(historyDirectLabels(parts));
  panel.appendChild(historyLegend(parts.map((part) => ({
    entity: part.entity,
    label: part.label,
    count: part.count,
  }))));
  return panel;
}

// Series 3, the trend. Stacked columns over a CONTINUOUS day axis: the five
// days between 2026-07-23 and 2026-09-07 the store holds no row for are drawn
// as gaps with a dashed axis segment, because the payload declares that an
// absent metric is unknown and not zero, and a closed-up axis would claim 43
// consecutive days of measured work.
function historyDailyOutcomesPanel(series, population) {
  const daily = (series && series.daily_outcomes) || {};
  const panel = historyPanel(
    "Terminal outcomes by day",
    `${historyExactCount(daily.events)} events · ${historyExactCount(daily.day_count)} observed days${daily.truncated ? " · oldest days dropped" : ""}`,
  );
  if (daily.measured === false) return historyEmpty(panel, `Daily outcomes ${NO_MEASUREMENT_LABEL}`);
  const rows = asArray(daily.days);
  if (!rows.length) return historyEmpty(panel, "No terminal outcomes in this window");
  const byDay = new Map(rows.map((row) => [String(row.day || ""), row]));
  const populations = population === "all" ? HISTORY_POPULATIONS : [population];
  const totals = new Map();
  const columns = historySpan(rows, series && series.window).map((day) => {
    const row = byDay.get(day);
    if (!row) return { day, measured: false };
    const segments = [];
    let total = 0;
    for (const key of populations) {
      const baseline = numberValue((row.baseline || {})[key]);
      if (baseline > 0) {
        segments.push({ entity: "review_ready", label: historyLabel((series.baseline_substatus) || "review_ready"), count: baseline });
        totals.set("review_ready", numberValue(totals.get("review_ready")) + baseline);
        total += baseline;
      }
      const failures = (row.failures || {})[key] || {};
      for (const name of Object.keys(failures)) {
        const count = numberValue(failures[name]);
        if (count <= 0) continue;
        segments.push({ entity: name, label: historyLabel(name), count });
        totals.set(name, numberValue(totals.get(name)) + count);
        total += count;
      }
    }
    // Fills render in slot order so the pairs that touch inside a column are
    // the pairs the palette was validated on.
    const rank = HISTORY_SLOT_STATES.map(([slot]) => slot);
    segments.sort((left, right) => (
      rank.indexOf(historySlotForState(left.entity)) - rank.indexOf(historySlotForState(right.entity))
    ));
    return { day, measured: true, total, segments, unit: "terminal events" };
  });
  const observed = columns.filter((column) => column.measured).length;
  const missing = columns.length - observed;
  panel.appendChild(historyColumnChart(
    columns,
    `Terminal outcomes across ${observed} measured days and ${missing} days with no measurement`,
  ));
  if (missing) {
    panel.appendChild(createElement(
      "p",
      "history-panel-note history-gap-note",
      `${missing} day${missing === 1 ? "" : "s"} in this span carry no row and are drawn as gaps: ${NO_MEASUREMENT_LABEL}, not zero`,
    ));
  }
  const legendEntries = Array.from(totals.entries())
    .map(([entity, count]) => ({ entity, label: historyLabel(entity), count }))
    .sort((left, right) => right.count - left.count);
  if (legendEntries.length >= 2) panel.appendChild(historyLegend(legendEntries));
  return panel;
}

// Series 2. Diverging columns: accepted above the axis, rejected below. One
// vote per distinct card per day -- a card rejected 46 times in one day is one
// card, which is the counting unit the payload declares.
function historyDecisionsPanel(series, population) {
  const decisions = (series && series.daily_decisions) || {};
  const panel = historyPanel("Decisions by day", String(decisions.counting_note || ""));
  if (decisions.measured === false) return historyEmpty(panel, `Daily decisions ${NO_MEASUREMENT_LABEL}`);
  const rows = asArray(decisions.days);
  if (!rows.length) return historyEmpty(panel, "No decided cards in this window");
  const byDay = new Map(rows.map((row) => [String(row.day || ""), row]));
  const populations = population === "all" ? HISTORY_POPULATIONS : [population];
  let accepted = 0;
  let rejected = 0;
  const columns = historySpan(rows, series && series.window).map((day) => {
    const row = byDay.get(day);
    if (!row) return { day, measured: false };
    let up = 0;
    let down = 0;
    for (const key of populations) {
      up += numberValue((row[key] || {}).accepted);
      down += numberValue((row[key] || {}).rejected);
    }
    accepted += up;
    rejected += down;
    return { day, measured: true, up, down };
  });
  const missing = columns.filter((column) => column.measured === false).length;
  panel.appendChild(historyDivergingChart(
    columns,
    `Accepted above and rejected below the axis across ${columns.length - missing} measured days and ${missing} days with no measurement`,
  ));
  // Two series: direct-labelled AND legended, so identity never depends on
  // which side of the axis a reader is looking at.
  const axis = createElement("div", "history-axis-labels");
  axis.append(
    createElement("span", `history-axis-label ${historyEntityClass("accepted")}`, "accepted"),
    createElement("span", `history-axis-label ${historyEntityClass("rejected")}`, "rejected"),
  );
  panel.appendChild(axis);
  if (missing) {
    panel.appendChild(createElement(
      "p",
      "history-panel-note history-gap-note",
      `${missing} day${missing === 1 ? "" : "s"} in this span carry no decision and are drawn as gaps: ${NO_MEASUREMENT_LABEL}, not zero`,
    ));
  }
  panel.appendChild(historyLegend([
    { entity: "accepted", label: "accepted", count: accepted },
    { entity: "rejected", label: "rejected", count: rejected },
  ]));
  return panel;
}

// Series 6. One row per runner, ranked by decided cards, with the accepted and
// rejected halves as a single proportional strip so the ROW LENGTH is sample
// size and the SPLIT is the verdict. sample_count travels with every rate,
// because an acceptance rate over one decided card is not an acceptance rate.
function historyRunnerPanel(series, population) {
  const outcomes = (series && series.model_outcomes) || {};
  const scope = population === "all" ? "work_card" : population;
  const block = outcomes[scope] || {};
  const runners = asArray(block.runners);
  const panel = historyPanel(
    `Acceptance by runner · ${HISTORY_POPULATION_LABEL[scope] || scope}`,
    String(outcomes.sample_note || ""),
  );
  if (outcomes.measured === false) return historyEmpty(panel, `Model outcomes ${NO_MEASUREMENT_LABEL}`);
  if (!runners.length) return historyEmpty(panel, "No decided cards for this population");
  const maximum = Math.max(1, ...runners.map((runner) => numberValue(runner.decided)));
  for (const runner of runners) {
    const decided = numberValue(runner.decided);
    const acceptedCount = numberValue(runner.accepted);
    const rejectedCount = numberValue(runner.rejected);
    const row = createElement("div", "history-row");
    const heading = createElement("div", "history-row-heading");
    const figure = createElement("strong", "history-row-value", historyRate(runner.acceptance_rate));
    figure.append(createElement("span", "history-row-unit", `${historyExactCount(runner.sample_count)} sampled`));
    heading.append(createElement("span", "history-row-label", String(runner.runner || "unknown")), figure);
    const track = createElement("div", "history-row-track");
    const strip = createElement("div", "history-split");
    strip.style.width = `${Math.max(decided ? 2 : 0, Math.round((decided / maximum) * 100))}%`;
    for (const [entity, label, count] of [["accepted", "accepted", acceptedCount], ["rejected", "rejected", rejectedCount]]) {
      if (count <= 0) continue;
      const part = createElement("span", `history-split-part ${historyEntityClass(entity)}`);
      part.style.flexGrow = String(count);
      part.style.flexBasis = "0%";
      part.title = `${runner.runner}: ${historyExactCount(count)} ${label}`;
      part.setAttribute("aria-label", `${runner.runner}: ${count} ${label}`);
      strip.appendChild(part);
    }
    track.appendChild(strip);
    row.append(heading, track);
    row.title = `${runner.runner}: ${historyExactCount(acceptedCount)} accepted, ${historyExactCount(rejectedCount)} rejected, ${historyExactCount(decided)} decided · ${historyRate(runner.acceptance_rate)}`;
    panel.appendChild(row);
  }
  if (block.truncated) {
    panel.appendChild(createElement(
      "p",
      "history-panel-note",
      `${historyExactCount(block.runner_count)} runners decided cards; the rarest rows beyond the bound are not shown`,
    ));
  }
  panel.appendChild(historyLegend([
    { entity: "accepted", label: "accepted", count: runners.reduce((sum, runner) => sum + numberValue(runner.accepted), 0) },
    { entity: "rejected", label: "rejected", count: runners.reduce((sum, runner) => sum + numberValue(runner.rejected), 0) },
  ]));
  return panel;
}

// Series 5. Two measures at different scales -- how many cards sit at each
// rejection depth, and how many of them were ever accepted -- so they are two
// stacked rows per depth rather than one chart with two axes. Depth is the
// ordinal axis and every OBSERVED depth keeps its own row, including the long
// tail out to 50, because the tail is where the retry cost lives.
function historyRejectionDepthPanel(series, population) {
  const retry = (series && series.retry_economics) || {};
  const depth = (retry.rejection_depth || {}).by_population || {};
  const scope = population === "all" ? "work_card" : population;
  const buckets = depth[scope] || {};
  const keys = Object.keys(buckets)
    .map((key) => ({ key, depth: Number(key) }))
    .filter((entry) => Number.isFinite(entry.depth))
    .sort((left, right) => left.depth - right.depth);
  const panel = historyPanel(
    `Rejection depth · ${HISTORY_POPULATION_LABEL[scope] || scope}`,
    String((retry.rejection_depth || {}).note || ""),
  );
  if (retry.measured === false) return historyEmpty(panel, `Retry economics ${NO_MEASUREMENT_LABEL}`);
  if (!keys.length) return historyEmpty(panel, "No decided cards for this population");
  const maximum = Math.max(1, ...keys.map((entry) => numberValue(buckets[entry.key].cards)));
  for (const entry of keys) {
    const bucket = buckets[entry.key] || {};
    const cards = numberValue(bucket.cards);
    panel.appendChild(historyBarRow({
      label: entry.depth === 0 ? "0 rejections" : `${entry.depth} rejection${entry.depth === 1 ? "" : "s"}`,
      value: historyExactCount(cards),
      unit: "cards",
      magnitude: cards,
      maximum,
      entity: "rejected",
    }));
    panel.appendChild(historyBarRow({
      label: "eventually accepted",
      measured: isMeasured(bucket.eventual_acceptance_rate),
      value: historyRate(bucket.eventual_acceptance_rate),
      unit: `${historyExactCount(bucket.eventually_accepted)} of ${historyExactCount(cards)}`,
      magnitude: numberValue(bucket.eventual_acceptance_rate) * 100,
      maximum: 100,
      entity: "accepted",
    }));
  }
  return panel;
}

// Series 4, the trend. Tokens per day on the same continuous day axis. Two
// days in this span carry terminal events but no usage record at all, and
// those are gaps here even though the outcome chart has a column for them --
// which is exactly the point: the two series measure different things and a
// missing usage row is not a day of zero tokens.
function historyTokensByDayPanel(series) {
  const usage = (series && series.usage) || {};
  const panel = historyPanel(
    "Tokens by day",
    `${historyExactCount(usage.total_tokens)} tokens across ${historyExactCount(usage.records)} usage records`,
  );
  if (usage.measured === false) return historyEmpty(panel, `Usage ${NO_MEASUREMENT_LABEL}`);
  const rows = asArray(usage.by_day);
  if (!rows.length) return historyEmpty(panel, "No usage records in this window");
  const byDay = new Map(rows.map((row) => [String(row.day || ""), row]));
  const columns = historySpan(rows, series && series.window).map((day) => {
    const row = byDay.get(day);
    if (!row) return { day, measured: false };
    const tokens = numberValue(row.total_tokens);
    return {
      day,
      measured: true,
      total: tokens,
      unit: "tokens",
      segments: [{ entity: "other", label: "tokens", count: tokens }],
    };
  });
  const missing = columns.filter((column) => column.measured === false).length;
  // One series, so no legend: the panel title names it.
  panel.appendChild(historyColumnChart(
    columns,
    `Tokens per day across ${columns.length - missing} measured days and ${missing} days with no usage record`,
  ));
  if (missing) {
    panel.appendChild(createElement(
      "p",
      "history-panel-note history-gap-note",
      `${missing} day${missing === 1 ? "" : "s"} in this span carry no usage record and are drawn as gaps: ${NO_MEASUREMENT_LABEL}, not zero`,
    ));
  }
  return panel;
}

// Series 4, the problematic half. 39.9% of usage records arrived with no token
// telemetry at all, and four transports report none for every record they
// carry. Those records are counted here rather than dropped from the cost
// series, so the cost figures are lower bounds and say so.
function historyTelemetryPanel(series) {
  const usage = (series && series.usage) || {};
  const absence = usage.telemetry_absence || {};
  const adapters = asArray(absence.by_adapter);
  const panel = historyPanel(
    "Transports reporting no token telemetry",
    String(absence.note || ""),
  );
  if (usage.measured === false) return historyEmpty(panel, `Usage ${NO_MEASUREMENT_LABEL}`);
  if (!adapters.length) return historyEmpty(panel, "Every usage record carried token telemetry");
  const ranked = adapters
    .slice()
    .sort((left, right) => numberValue(right.zero_token_records) - numberValue(left.zero_token_records));
  const maximum = Math.max(1, ...ranked.map((entry) => numberValue(entry.zero_token_records)));
  for (const entry of ranked) {
    const zero = numberValue(entry.zero_token_records);
    panel.appendChild(historyBarRow({
      label: `${String(entry.provider || "unknown")} · ${String(entry.adapter_id || "unknown")}`,
      value: historyExactCount(zero),
      unit: `${historyRate(entry.zero_token_share)} of ${historyExactCount(entry.records)}`,
      magnitude: zero,
      maximum,
      entity: "validation_failed",
    }));
  }
  panel.appendChild(createElement(
    "p",
    "history-panel-note",
    `${historyExactCount(absence.zero_token_records)} of ${historyExactCount(usage.records)} records (${historyRate(absence.share_of_records)}) reported no tokens; their tokens and cost are ${NO_MEASUREMENT_LABEL}, never zero`,
  ));
  return panel;
}

// Series 4, by model. Ranked bars, one hue, identity in the label. Cost
// coverage rides on every row: a model whose transport never reported a price
// shows an unknown cost, not a free one.
function historyModelUsagePanel(series) {
  const usage = (series && series.usage) || {};
  const byModel = usage.by_model && typeof usage.by_model === "object" ? usage.by_model : {};
  const models = Object.keys(byModel)
    .map((name) => ({ name, ...(byModel[name] || {}) }))
    .sort((left, right) => numberValue(right.total_tokens) - numberValue(left.total_tokens));
  const panel = historyPanel("Tokens by model", "");
  if (usage.measured === false) return historyEmpty(panel, `Usage ${NO_MEASUREMENT_LABEL}`);
  if (!models.length) return historyEmpty(panel, "No usage records in this window");
  const maximum = Math.max(1, ...models.map((entry) => numberValue(entry.total_tokens)));
  for (const entry of models) {
    const tokens = numberValue(entry.total_tokens);
    const priced = numberValue(entry.cost_observed_records) > 0;
    panel.appendChild(historyBarRow({
      label: entry.name,
      value: formatCount(tokens),
      unit: priced
        ? `${formatMoney(entry.cost_usd_observed)}${entry.cost_is_lower_bound ? "+" : ""} · ${historyRate(entry.cost_coverage)} priced`
        : `cost ${NO_MEASUREMENT_LABEL}`,
      magnitude: tokens,
      maximum,
      entity: "other",
    }));
  }
  return panel;
}

// Series 7. A percentile block is four numbers, not a distribution, so this is
// a stat row per percentile scaled inside its own panel -- and queue latency
// and run latency get SEPARATE panels because their scales differ by two
// orders of magnitude (a 307,237 s queue maximum against a 5,404 s run
// maximum) and a shared axis would flatten one of them to nothing.
function historyLatencyPanel(series, population, kind, title) {
  const latency = (series && series.latency) || {};
  const block = latency[kind] || {};
  const scope = population === "all" ? "work_card" : population;
  const measured = (block.by_population || {})[scope] || {};
  const panel = historyPanel(
    `${title} · ${HISTORY_POPULATION_LABEL[scope] || scope}`,
    String(block.definition || ""),
  );
  if (latency.measured === false) return historyEmpty(panel, `Latency ${NO_MEASUREMENT_LABEL}`);
  if (measured.measured === false) {
    panel.appendChild(historyBarRow({
      label: "sample",
      measured: false,
      value: NO_MEASUREMENT_LABEL,
      unit: String(measured.reason || "no observed durations"),
      magnitude: 0,
      maximum: 1,
      entity: "other",
    }));
    return panel;
  }
  const maximum = Math.max(1, numberValue(measured.max_seconds));
  for (const [key, label] of [["p50_seconds", "p50"], ["p90_seconds", "p90"], ["p95_seconds", "p95"], ["max_seconds", "max"]]) {
    panel.appendChild(historyBarRow({
      label,
      measured: isMeasured(measured[key]),
      value: historyDuration(measured[key]),
      magnitude: numberValue(measured[key]),
      maximum,
      entity: "other",
    }));
  }
  panel.appendChild(createElement(
    "p",
    "history-panel-note",
    `${historyExactCount(measured.samples)} sampled durations${(latency.anomalies || {}).note ? ` · ${latency.anomalies.note}` : ""}`,
  ));
  return panel;
}

// Series 8. The story is coverage, not the tiers: risk_tier became a
// create-time field partway through, so 674 of 1,681 work cards carry none and
// 2,936 of 2,947 reviewer children carry none. Those cards are IN the
// composition as an explicit unknown band rather than excluded from the
// denominator, which is the only way the 59.9% coverage figure stays readable
// next to the tier counts.
function historyRiskPanel(series, population) {
  const risk = (series && series.risk_tier_distribution) || {};
  const scope = population === "all" ? "work_card" : population;
  const block = (risk.by_population || {})[scope] || {};
  const tiers = block.tiers && typeof block.tiers === "object" ? block.tiers : {};
  const panel = historyPanel(
    `Risk tier coverage · ${HISTORY_POPULATION_LABEL[scope] || scope}`,
    String(risk.coverage_note || ""),
  );
  if (risk.measured === false) return historyEmpty(panel, `Risk tiers ${NO_MEASUREMENT_LABEL}`);
  const unknown = numberValue(block.risk_tier_unknown);
  // Severity order, not count order: the axis of a risk tier is ordinal, and
  // sorting it by size would put the tier an operator cares most about
  // wherever this week's counts happen to place it.
  const ordered = ["critical", "high", "medium", "low"];
  const extra = Object.keys(tiers).filter((tier) => !ordered.includes(tier)).sort();
  const rows = [...ordered, ...extra]
    .filter((tier) => numberValue(tiers[tier]) > 0)
    .map((tier) => ({ entity: "other", label: tier, count: numberValue(tiers[tier]) }));
  if (!rows.length && !unknown) return historyEmpty(panel, "No cards in this population");
  // The cards with no tier are a MEASURED count of an UNKNOWN classification,
  // so the row carries its real number and the fill carries the unknown
  // treatment. Leaving them out of the panel would make the tier counts look
  // like the whole population.
  if (unknown > 0) rows.push({ entity: "verdict_absent", label: "no tier recorded", count: unknown });
  // One hue for the tiers: identity is the row label, and five same-sized
  // swatches would only re-encode what the labels already say. The unknown row
  // is the one that looks different, because it is the one that is different.
  const maximum = Math.max(1, ...rows.map((row) => row.count));
  for (const row of rows) {
    panel.appendChild(historyBarRow({
      label: row.label,
      value: historyExactCount(row.count),
      unit: "cards",
      magnitude: row.count,
      maximum,
      entity: row.entity,
    }));
  }
  panel.appendChild(createElement(
    "p",
    "history-panel-note",
    `${historyRate(block.coverage)} of ${historyExactCount(block.cards)} cards carry a tier; the rest are ${NO_MEASUREMENT_LABEL}, never defaulted into one`,
  ));
  return panel;
}

// ── The page ───────────────────────────────────────────────────────────────
function historyPopulation() {
  const chosen = elements.historyPopulation && elements.historyPopulation.value;
  return HISTORY_POPULATIONS.includes(String(chosen)) ? String(chosen) : "all";
}

function renderHistoryPage() {
  if (!elements.historyBody) return;
  const body = elements.historyBody;
  // "Not yet loaded" and "not there" are different sentences. The summary
  // snapshot never carries history_series, so a page that has not yet seen a
  // full snapshot says it is loading -- it never asserts an unavailability
  // nobody measured (NF-2026-00675).
  if (state.historyState === "pending") {
    body.replaceChildren(createElement(
      "div",
      "history-empty",
      "Loading the full snapshot. The history series is not carried by the fast summary snapshot.",
    ));
    return;
  }
  if (state.historyState === "absent") {
    body.replaceChildren(createElement(
      "div",
      "history-empty",
      "This snapshot carries no history series.",
    ));
    return;
  }
  const series = state.historySeries;
  if (!series || typeof series !== "object") {
    body.replaceChildren(createElement("div", "history-empty", "Loading the full snapshot."));
    return;
  }
  if (series.measured === false) {
    body.replaceChildren(createElement(
      "div",
      "history-empty",
      `History ${NO_MEASUREMENT_LABEL}: ${String(series.reason || "unknown")}. Unknown is not zero, so nothing is drawn.`,
    ));
    return;
  }
  const population = historyPopulation();
  const page = createElement("div", "history-page");
  page.appendChild(historyOverviewPanel(series));
  const grid = createElement("div", "history-grid");
  for (const panel of [
    historyFailurePanel(series, population),
    historyEvidencePanel(series),
    historyDailyOutcomesPanel(series, population),
    historyDecisionsPanel(series, population),
    historyRunnerPanel(series, population),
    historyRejectionDepthPanel(series, population),
    historyTokensByDayPanel(series),
    historyTelemetryPanel(series),
    historyModelUsagePanel(series),
    historyLatencyPanel(series, population, "queue_latency", "Queue latency"),
    historyLatencyPanel(series, population, "run_latency", "Run latency"),
    historyRiskPanel(series, population),
  ]) {
    grid.appendChild(panel);
  }
  page.appendChild(grid);
  const footer = createElement("div", "history-provenance");
  footer.append(
    createElement("p", "history-panel-note", String(series.population_note || "")),
    createElement("p", "history-panel-note", String(series.resolution_note || "")),
    createElement("p", "history-panel-note", `Excluded topics: ${asArray(series.excluded_topics).join(", ") || "none"} · read in ${historyExactCount((series.query_cost || {}).total_ms)} ms across ${historyExactCount((series.query_cost || {}).query_count)} canonical queries`),
  );
  page.appendChild(footer);
  body.replaceChildren(page);
}

// Called from BOTH snapshot paths, and cheap in both: it stores a reference,
// writes two strings into the header card and returns. The page itself is
// rendered only when it is open, so a 30-second refresh never pays for twelve
// panels nobody is looking at, and the snapshot render never waits on them.
function applyHistorySnapshot(snapshot) {
  const fieldState = snapshotFieldState(snapshot, "history_series");
  if (fieldState === "present") {
    state.historySeries = snapshot.history_series;
    state.historyState = "present";
  } else if (fieldState === "pending") {
    // A summary refresh must never blank a panel it was never carrying: keep
    // the last measured series and stay "present".
    state.historyState = state.historySeries ? "present" : "pending";
  } else {
    state.historyState = "absent";
  }
  updateHistoryHeader();
  if (elements.historyDialog && elements.historyDialog.open) renderHistoryPage();
}

function updateHistoryHeader() {
  if (!elements.headerHistoryValue || !elements.headerHistoryDetail) return;
  if (state.historyState === "pending") {
    elements.headerHistoryValue.textContent = "Loading";
    elements.headerHistoryDetail.textContent = "not carried by the summary snapshot";
    return;
  }
  if (state.historyState === "absent") {
    elements.headerHistoryValue.textContent = "No series";
    elements.headerHistoryDetail.textContent = "this snapshot carries none";
    return;
  }
  const series = state.historySeries || {};
  if (series.measured === false) {
    elements.headerHistoryValue.textContent = NO_MEASUREMENT_LABEL;
    elements.headerHistoryDetail.textContent = String(series.reason || "unknown");
    return;
  }
  const window_ = series.window || {};
  const events = (series.terminal_composition || {}).events;
  elements.headerHistoryValue.textContent = `${historyExactCount(window_.observed_days)} days`;
  elements.headerHistoryDetail.textContent = `${historyExactCount(events)} terminal events`;
}
// ═══ HISTORY_PAGE_END ═════════════════════════════════════════════════════

// ── Header signals ────────────────────────────────────────────────────────
// These read what the renderers above already wrote, after every snapshot or
// summary message -- by then the coding-foundation script, which loads before
// this one, has also updated its four tiles.

const ATTENTION_COUNTERS = new Set(["review", "blocked", "stale"]);
const COUNTER_METRICS = [
  "active", "pending", "processing", "review", "blocked", "stale",
  "accepted", "rejected", "archived", "superseded", "finished", "tokens",
];

// Zero recedes; Review / Blocked / Stale light up only when not zero. The
// exact count is the value's title (renderSummary writes it), not its compact
// text.
function markCounters() {
  for (const metric of COUNTER_METRICS) {
    const value = document.querySelector(`#metric-${metric}`);
    const item = value && value.parentElement;
    if (!item || !item.classList) continue;
    const count = numberValue(String(value.title || "").split(" ")[0]);
    item.classList.toggle("is-zero", count === 0);
    item.classList.toggle("is-attention", count > 0 && ATTENTION_COUNTERS.has(metric));
  }
}

const FOUNDATION_TILE_HEALTH = { pending: "loading", unavailable: "error", invalid: "error" };

// History keeps its state in `state`; the four coding-foundation tiles keep
// theirs in data-state. A measured zero ("0 skills") is neutral, not green.
function markDerivedTiles() {
  const series = state.historySeries || {};
  setTileHealth(elements.headerHistory, state.historyState === "pending"
    ? "loading"
    : state.historyState === "absent" || series.measured === false ? "neutral" : "ok");
  for (const id of ["development-rules", "skills", "tool-recipes", "semantic-edit-coverage"]) {
    const card = document.querySelector(`#header-${id}`);
    const value = document.querySelector(`#header-${id}-value`);
    if (!card || typeof card.getAttribute !== "function") continue;
    const cardState = String(card.getAttribute("data-state") || "pending");
    const zero = /^0\s/.test(String((value && value.textContent) || "").trim());
    setTileHealth(card, FOUNDATION_TILE_HEALTH[cardState] || (cardState === "measured" && !zero ? "ok" : "neutral"));
  }
}

// Fourteen tiles rarely divide the column count, so the last row would end in
// a hole. Widen the last row's tiles by whole columns, so the columns above
// still line up, until the row is full. A caption the two-line clamp had to
// shorten gets its full text as a tooltip. Layout only: no tile, value or
// order changes.
function syncInsightLayout() {
  const grid = document.querySelector(".header-insights");
  if (!grid || typeof window.getComputedStyle !== "function") return;
  const cards = Array.from(grid.children);
  for (const card of cards) card.style.removeProperty("--tile-span");
  const columns = window.getComputedStyle(grid).gridTemplateColumns
    .split(" ")
    .filter((track) => parseFloat(track) > 0).length;
  const tail = columns > 1 ? cards.length % columns : 0;
  cards.slice(cards.length - tail).forEach((card, index) => {
    card.style.setProperty("--tile-span", String(Math.floor(columns / tail) + (index < columns % tail ? 1 : 0)));
  });
  for (const card of cards) {
    const caption = card.lastElementChild;
    if (!caption) continue;
    if (caption.scrollHeight > caption.clientHeight + 1) caption.title = caption.textContent;
    else caption.removeAttribute("title");
  }
}

function renderHeaderSignals() {
  markCounters();
  markDerivedTiles();
  syncInsightLayout();
}

if (typeof ResizeObserver === "function") {
  const insightGrid = document.querySelector(".header-insights");
  let insightWidth = -1;
  if (insightGrid) {
    new ResizeObserver((entries) => {
      // Spans change the strip's height, never its width: re-run on width only.
      const width = Math.round(entries[0].contentRect.width);
      if (width === insightWidth) return;
      insightWidth = width;
      syncInsightLayout();
    }).observe(insightGrid);
  }
}
renderHeaderSignals();

// ── Manager chat: event-to-DOM mapping and the bounded after_seq poll loop
// while a session is active. Every event payload is untrusted model/tool
// output, so every string below is written through createElement's textContent
// assignment or document.createTextNode -- never innerHTML (see createElement).

function showManagerChatNotice(message) {
  if (!elements.managerChatNotice) return;
  if (!message) {
    elements.managerChatNotice.hidden = true;
    elements.managerChatNotice.textContent = "";
    return;
  }
  elements.managerChatNotice.hidden = false;
  elements.managerChatNotice.textContent = message;
}

function applyManagerChatComposerState() {
  // A running turn does not lock the composer. The owner can send again;
  // those sends render from status.send_queue and disappear when drained.
  // Typed refusals (no_manager_route_available, manager_session_already_active,
  // manager_turn_in_progress) still arrive as action replies and surface as notices.
  if (!elements.managerChatInput || !elements.managerChatSend) return;
  elements.managerChatInput.disabled = false;
  elements.managerChatSend.disabled = false;
}

function managerChatCatalogWorkers() {
  const modelPolicy = state.featureSettings && state.featureSettings.model_policy && state.featureSettings.model_policy.ok === true
    ? state.featureSettings.model_policy
    : null;
  return modelPolicy && Array.isArray(modelPolicy.catalog?.workers) ? modelPolicy.catalog.workers : [];
}

function managerChatEnabledModels(backendId) {
  return managerChatAvailableModels().filter((entry) => !backendId || entry.backendId === backendId);
}

function managerChatAvailableModels() {
  const models = [];
  const seen = new Set();
  for (const row of managerChatCatalogWorkers()) {
    const backendId = String(row && row.adapter || "");
    if (!row || !MANAGER_CHAT_BACKENDS.has(backendId) || !row.effective_enabled) continue;
    const model = String(row.model || row.worker_id || "");
    const key = backendId + "\0" + model;
    if (!model || seen.has(key)) continue;
    seen.add(key);
    models.push({ model, backendId, label: row.label ? String(row.label) : model });
  }
  return models;
}

function managerChatSelectedOption(select) {
  if (!select) return null;
  const picked = select.selectedOptions;
  if (picked && typeof picked.length === "number" && picked.length > 0 && picked[0]) return picked[0];
  const options = select.options || select.children;
  if (!options || typeof options.length !== "number") return null;
  const value = String(select.value || "");
  for (let index = 0; index < options.length; index += 1) {
    const option = options[index];
    if (option && option.value === value) return option;
  }
  return null;
}

function managerChatSelectedRoute() {
  const modelSelect = elements.managerChatModelInput;
  const selected = managerChatSelectedOption(modelSelect);
  const fromOption = selected && selected.dataset ? String(selected.dataset.backendId || "") : "";
  const model = String((selected && selected.value) || (modelSelect && modelSelect.value) || "").trim();
  const backendId = fromOption || String(elements.managerChatBackendSelect && elements.managerChatBackendSelect.value || "");
  return { backendId, model };
}

function populateManagerChatModelOptions() {
  const select = elements.managerChatModelInput;
  if (!select) return;
  const models = managerChatAvailableModels();
  if (models.length === 0) {
    const hint = createElement("option", "", "No enabled models — enable one in Settings");
    hint.value = "";
    hint.disabled = true;
    select.replaceChildren(hint);
    select.value = "";
  } else {
    const current = String(select.value || "");
    const stillThere = models.some((entry) => entry.model === current);
    const fragment = document.createDocumentFragment();
    if (!stillThere) {
      const placeholder = createElement("option", "", "Choose a model");
      placeholder.value = "";
      placeholder.disabled = true;
      fragment.appendChild(placeholder);
    }
    for (const entry of models) {
      const option = createElement("option", "", entry.label || entry.model);
      option.value = entry.model;
      if (!option.dataset) option.dataset = {};
      option.dataset.backendId = entry.backendId;
      fragment.appendChild(option);
    }
    select.replaceChildren(fragment);
    select.value = stillThere ? current : "";
    const chosen = managerChatSelectedOption(select);
    if (chosen && chosen.dataset && chosen.dataset.backendId && elements.managerChatBackendSelect) {
      elements.managerChatBackendSelect.value = chosen.dataset.backendId;
    }
  }
  applyManagerChatSessionUi();
}

function syncManagerChatPickerToSession() {
  // The picker mirrors the running route, so Send always carries what the
  // owner sees. A backend/model the catalog no longer lists is left alone
  // rather than clobbered -- the server refuses it by name on Send.
  const backendId = String(state.managerChatBackend || "");
  const model = String(state.managerChatModel || "");
  if (!backendId) return;
  const backendOptions = Array.from(elements.managerChatBackendSelect.children || [])
    .map((option) => option.value);
  if (elements.managerChatBackendSelect.value !== backendId && backendOptions.includes(backendId)) {
    elements.managerChatBackendSelect.value = backendId;
    populateManagerChatModelOptions();
  }
  if (!model) return;
  const modelOptions = Array.from(elements.managerChatModelInput.children || [])
    .map((option) => option.value);
  if (modelOptions.includes(model)) {
    elements.managerChatModelInput.value = model;
    state.managerChatModelByBackend[backendId] = model;
  }
}

function managerChatLiveActivity() {
  if (!state.managerChatRunning) return "";
  const events = Array.isArray(state.managerChatEvents) ? state.managerChatEvents : [];
  for (let index = events.length - 1; index >= 0; index -= 1) {
    const event = events[index];
    if (!event || event.type === "user_message" || event.type === "turn_end") continue;
    const payload = event.payload && typeof event.payload === "object" ? event.payload : {};
    if (event.type === "tool_call") return " · " + String(payload.name || "tool");
    if (event.type === "tool_result") return " · " + String(payload.name || "tool") + " done";
    if (event.type === "reasoning") return " · thinking";
    if (event.type === "assistant_text") return " · writing";
    if (event.type === "error") return " · error";
  }
  return " · waiting for stream";
}

function applyManagerChatSessionUi() {
  const hasSession = Boolean(state.managerChatSession);
  // The provider and model combos are the owner's choice. A status refresh
  // must not write them back to the session's last route, or a click in the
  // dropdown is undone before it can stick.
  const hasModelChoice = managerChatAvailableModels().length > 0;
  elements.managerChatBackendSelect.disabled = false;
  elements.managerChatModelInput.disabled = !hasModelChoice;
  if (elements.managerChatRotate) {
    elements.managerChatRotate.disabled = !hasSession || state.managerChatRunning;
  }
  // The submit button mirrors the Rotate… button so an open form shows it cannot send.
  // A running turn keeps the form open (the typed notes survive); a lost session closes it.
  if (elements.managerChatRotateSubmit) {
    elements.managerChatRotateSubmit.disabled = !hasSession || state.managerChatRunning;
  }
  if (!hasSession) closeManagerChatRotateForm();
  if (elements.managerChatClose) {
    elements.managerChatClose.disabled = !hasSession || state.managerChatRunning;
  }
  // The Stopping state outlives only the turn it was requested for.
  if (!state.managerChatRunning) state.managerChatStopping = false;
  if (elements.managerChatStop) {
    const stopping = Boolean(state.managerChatStopping);
    elements.managerChatStop.disabled = !state.managerChatRunning || stopping;
    elements.managerChatStop.textContent = stopping ? "Stopping…" : "Stop";
  }
  if (elements.managerChatNewSession) {
    elements.managerChatNewSession.disabled = state.managerChatRunning;
  }
  if (elements.managerChatRenameSession) {
    elements.managerChatRenameSession.disabled = !hasSession || state.managerChatRunning;
  }
  if (elements.managerChatDeleteSession) {
    const selected = String(elements.managerChatSessionSelect && elements.managerChatSessionSelect.value || "");
    elements.managerChatDeleteSession.disabled = state.managerChatRunning || (!hasSession && !selected);
  }
  const stale = Boolean(state.managerChatStale);
  if (elements.managerChatStatus && elements.managerChatStatus.classList) {
    elements.managerChatStatus.classList.toggle("is-live", state.managerChatRunning);
    elements.managerChatStatus.classList.toggle("is-stale", stale);
  }
  // A panel that cannot reach the server says so instead of showing a last-known Idle or Running.
  elements.managerChatStatusLabel.textContent = stale
    ? "Disconnected · retrying"
    : state.managerChatRunning ? "Running" + managerChatLiveActivity() : hasSession ? "Idle" : "No session";
  elements.managerChatSessionLine.hidden = false;
  const activeName = String(state.managerChatTitle || state.managerChatSession || "");
  elements.managerChatSessionId.textContent = hasSession ? activeName : "";
  elements.managerChatSessionBackend.textContent = hasSession
    ? (state.managerChatBackend || "") + " / " + (state.managerChatModel || "")
    : "";
  elements.managerChatSummary.textContent = hasSession
    ? (stale ? "Disconnected" : state.managerChatRunning ? "Running" : "Active") + " · " + activeName
    : stale ? "Disconnected" : "No session";
  applyManagerChatComposerState();
  managerConsoleUpdateStrip();
}

// NF-2026-02629: no webview poll (this manager chat poll, the live output poll) sends anything while
// the webview is hidden. A skipped poll is recorded under `flag`, and that poll's visibilitychange
// handler sends it once on the visible edge.
function webviewHidden() {
  return document.visibilityState === "hidden";
}

function suspendPollWhileHidden(flag) {
  if (!webviewHidden()) return false;
  state[flag] = true;
  return true;
}

function stopManagerChatPolling() {
  if (state.managerChatPollTimer !== null) {
    window.clearTimeout(state.managerChatPollTimer);
    state.managerChatPollTimer = null;
  }
}

function requestManagerChatEvents() {
  if (!state.managerChatSession || suspendPollWhileHidden("managerChatPollSuspended")) return;
  vscode.postMessage({ type: "managerLoopEvents", sessionId: state.managerChatSession, afterSeq: state.managerChatLastSeq });
}

// Poll backoff ceiling, the Stop button's re-arm wait, and the session_not_found backoff base.
const MANAGER_CHAT_MAX_BACKOFF_MS = 30000;
const MANAGER_CHAT_STOP_RETRY_MS = 10000;
const MANAGER_CHAT_NOT_FOUND_BASE_MS = 1000;
// NF-2026-03133: an idle panel's poll doubles from MANAGER_CHAT_POLL_MS per quiet events reply up to this cap.
const MANAGER_CHAT_IDLE_MAX_POLL_MS = 10000;
const MANAGER_CHAT_QUIET_REPLIES_CAP = 8;

// A successful events reply with no new event and no running turn: the next idle poll waits longer.
function managerChatPollQuiet() {
  state.managerChatQuietReplies = Math.min((state.managerChatQuietReplies || 0) + 1, MANAGER_CHAT_QUIET_REPLIES_CAP);
}

// Any sign of life (new event, running turn, action reply, session switch, visible edge) returns the idle poll to its fast delay.
function managerChatPollWake() {
  state.managerChatQuietReplies = 0;
}

// The next poll's delay: a running turn polls fast, an idle one slower (and slower still while quiet), and each consecutive failed reply doubles it.
function managerChatPollDelay() {
  const quiet = state.managerChatRunning ? 0 : state.managerChatQuietReplies || 0;
  const base = state.managerChatRunning
    ? 400
    : Math.min(MANAGER_CHAT_POLL_MS * Math.pow(2, quiet), MANAGER_CHAT_IDLE_MAX_POLL_MS);
  return Math.min(base * Math.pow(2, state.managerChatPollErrors || 0), MANAGER_CHAT_MAX_BACKOFF_MS);
}

function scheduleManagerChatPoll(overrideMs) {
  stopManagerChatPolling();
  const delay = overrideMs || managerChatPollDelay();
  state.managerChatPollTimer = window.setTimeout(() => {
    state.managerChatPollTimer = null;
    // A hidden panel posts no status or events and does not re-arm (NF-2026-02629).
    if (suspendPollWhileHidden("managerChatPollSuspended")) return;
    // Arms the one-failure-per-tick count (managerChatConnectionLost).
    state.managerChatTickFailureCounted = false;
    // Callback turns start and rotate the session server-side with nothing
    // posted to the panel, so every ~6s of polling also pulls status (one
    // read). Events still go out: a lost status reply never stops the chain.
    // A disconnected panel retries status on every tick, session or not.
    state.managerChatStatusAgeMs = (state.managerChatStatusAgeMs || 0) + delay;
    if (state.managerChatStale || (state.managerChatSession && state.managerChatStatusAgeMs >= 6000)) {
      state.managerChatStatusAgeMs = 0;
      vscode.postMessage({ type: "managerLoopStatus" });
    }
    if (state.managerChatSession) {
      requestManagerChatEvents();
      // Watchdog: a reply re-arms the normal cadence (replacing this timer); if none arrives this re-requests in 15 s.
      scheduleManagerChatPoll(15000);
    } else if (state.managerChatStale) {
      // A disconnected panel with no session has no events reply to re-arm it: the backoff delay
      // re-arms the status retry, and a good status (ending the stale state) lets the chain stop.
      scheduleManagerChatPoll();
    }
  }, delay);
}

// The visible edge runs the tick a hidden panel skipped, at once: the same status pull, events
// request and reply watchdog as any other tick, with no second timer armed beside it.
function resumeManagerChatPoll() {
  if (webviewHidden() || !state.managerChatPollSuspended) return;
  state.managerChatPollSuspended = false;
  managerChatPollWake();
  state.managerChatStatusAgeMs = 6000; // the hidden panel may have missed a server-side session rotation
  scheduleManagerChatPoll(1);
}
document.addEventListener("visibilitychange", resumeManagerChatPoll);

// One error path for a failed status or events reply and for manager_reply_superseded (an answer to
// a client this webview is no longer bound to): the panel cannot see the server, so it does not claim
// a live turn. Running and the Thinking timer clear, the header reads Disconnected, and the poll
// retries with backoff until a successful reply (managerChatConnectionRestored) ends the stale state.
function managerChatConnectionLost(error) {
  // A stale tick posts status and events at once; both failing is one failed attempt, not two, so
  // the backoff doubles once per tick. Outside a tick (flag never armed) every failure counts.
  if (state.managerChatTickFailureCounted !== true) {
    state.managerChatPollErrors = (state.managerChatPollErrors || 0) + 1;
    if (state.managerChatTickFailureCounted === false) state.managerChatTickFailureCounted = true;
  }
  state.managerChatStale = String(error || "unavailable");
  managerChatPollWake(); // a failed reply is not a quiet one: the failure back-off alone governs the delay
  state.managerChatRunning = false;
  state.managerChatRunningOptimistic = false;
  state.managerChatThinkingSince = 0;
  state.managerChatPollNoticeFromError = true;
  scheduleManagerChatPoll();
  const seconds = Math.max(1, Math.round(managerChatPollDelay() / 1000));
  showManagerChatNotice(`Disconnected (${state.managerChatStale}). Retrying in ${seconds}s.`);
  applyManagerChatSessionUi();
  managerConsoleScheduleRender();
}

function managerChatConnectionRestored() {
  state.managerChatPollErrors = 0;
  state.managerChatStale = "";
  if (!state.managerChatPollNoticeFromError) return;
  state.managerChatPollNoticeFromError = false;
  showManagerChatNotice(null);
  applyManagerChatSessionUi();
}

// session_not_found -> status -> events can repeat when status still names the gone session: the
// first miss pulls status at once, each further consecutive miss waits twice as long (capped).
function managerChatSessionNotFound() {
  stopManagerChatPolling();
  state.managerChatNotFoundStreak = (state.managerChatNotFoundStreak || 0) + 1;
  if (state.managerChatNotFoundStreak === 1) {
    vscode.postMessage({ type: "managerLoopStatus" });
    return;
  }
  const delay = Math.min(MANAGER_CHAT_NOT_FOUND_BASE_MS * Math.pow(2, state.managerChatNotFoundStreak - 2), MANAGER_CHAT_MAX_BACKOFF_MS);
  state.managerChatPollTimer = window.setTimeout(() => {
    state.managerChatPollTimer = null;
    if (suspendPollWhileHidden("managerChatPollSuspended")) return;
    vscode.postMessage({ type: "managerLoopStatus" });
  }, delay);
}

// An armed Stop that no terminal event or reply answers re-enables the button after a bounded wait,
// so the owner can stop again instead of facing "Stopping…" for the rest of the turn.
function managerChatArmStopRetry() {
  if (state.managerChatStopTimer) window.clearTimeout(state.managerChatStopTimer);
  state.managerChatStopTimer = window.setTimeout(() => {
    state.managerChatStopTimer = null;
    if (!state.managerChatStopping) return;
    state.managerChatStopping = false;
    applyManagerChatSessionUi();
  }, MANAGER_CHAT_STOP_RETRY_MS);
}

function managerChatQueueText(item) {
  if (typeof item === "string" || typeof item === "number") return String(item);
  if (!item || typeof item !== "object" || Array.isArray(item)) return "";
  const text = item.text !== undefined ? item.text : item.message;
  if (typeof text === "string" || typeof text === "number") return String(text);
  return "";
}

function ensureManagerChatQueueHost() {
  if (elements.managerChatQueue) return elements.managerChatQueue;
  const host = createElement("ol", "manager-chat-send-queue");
  host.id = "manager-chat-send-queue";
  host.hidden = true;
  host.setAttribute("aria-label", "Queued sends");
  const composer = elements.managerChatComposer;
  const parent = composer && composer.parentNode;
  if (parent && typeof parent.insertBefore === "function") {
    // The banner and the strip stay directly above the composer.
    const banner = elements.managerChatProviderBanner;
    parent.insertBefore(host, banner && banner.parentNode === parent ? banner : composer);
  }
  elements.managerChatQueue = host;
  return host;
}

function renderManagerChatSendQueue(payload) {
  if (payload) state.managerChatQueuePayload = payload; else payload = state.managerChatQueuePayload;
  const host = ensureManagerChatQueueHost();
  const rows = [];
  // Pending local sends render as "Sending" rows before server queued rows.
  for (const entry of asArray(state.managerChatPendingSends)) {
    const text = entry && entry.text ? String(entry.text) : "";
    if (!text) continue;
    const row = createElement("li", "manager-chat-queued-send");
    row.appendChild(createElement("span", "manager-chat-bubble-label", "Sending"));
    row.appendChild(document.createTextNode(text));
    rows.push(row);
  }
  const items = asArray(payload && payload.send_queue);
  for (const item of items) {
    const text = managerChatQueueText(item);
    if (!text) continue;
    const row = createElement("li", "manager-chat-queued-send");
    row.appendChild(createElement("span", "manager-chat-bubble-label", "Queued"));
    // Queue text is untrusted. textContent/createTextNode keeps hostile HTML literal.
    row.appendChild(document.createTextNode(text));
    const model = item && typeof item === "object" && !Array.isArray(item) ? item.model : "";
    if (typeof model === "string" && model) {
      const modelNode = createElement("span", "manager-chat-queued-model");
      modelNode.appendChild(document.createTextNode(model));
      row.appendChild(modelNode);
    }
    const images = item && typeof item === "object" && !Array.isArray(item) ? numberValue(item.images) : 0;
    if (images > 0) row.appendChild(createElement("span", "manager-chat-queued-images", managerChatImageCount(images)));
    rows.push(row);
  }
  managerConsoleUpdateStrip();
  if (rows.length === 0) {
    host.hidden = true;
    host.replaceChildren();
    return;
  }
  host.hidden = false;
  const fragment = document.createDocumentFragment();
  for (const row of rows) fragment.appendChild(row);
  host.replaceChildren(fragment);
}

function managerChatSessionLabel(row, activeId) {
  const id = String(row.session_id || "");
  const title = String(row.title || "").trim();
  const short = title || (id.length > 16 ? id.slice(0, 12) + "…" : id);
  const hint = String(row.model || "").trim();
  const mark = id && id === activeId ? "● " : "";
  return hint ? mark + short + " · " + hint : mark + short;
}

function renderManagerChatSessionPicker(payload) {
  const select = elements.managerChatSessionSelect;
  if (!select || typeof select.replaceChildren !== "function") return;
  const sessions = asArray(payload && payload.sessions);
  state.managerChatSessions = sessions;
  const current = state.managerChatSession || "";
  const fragment = document.createDocumentFragment();
  let matched = false;
  let saved = 0;
  if (!current) {
    const none = createElement("option", "", "No open session");
    none.value = "";
    fragment.appendChild(none);
  }
  for (const row of sessions) {
    if (!row || typeof row !== "object" || Array.isArray(row)) continue;
    const id = String(row.session_id || "");
    if (!id) continue;
    saved += 1;
    const option = createElement("option", "", managerChatSessionLabel(row, current));
    option.value = id;
    if (id === current) matched = true;
    fragment.appendChild(option);
  }
  if (saved === 0 && current) {
    const empty = createElement("option", "", "No saved sessions");
    empty.value = "";
    fragment.appendChild(empty);
  }
  state.managerChatSessionPickerSync = true;
  select.replaceChildren(fragment);
  select.value = matched ? current : "";
  state.managerChatSessionPickerSync = false;
}

function managerChatProviderBannerText(reason, retrySeconds) {
  if (reason === "provider_auth") return "Provider login expired. Run /login, then send again.";
  if (reason !== "provider_limit") return "";
  const seconds = numberValue(retrySeconds);
  if (seconds <= 0) return "Usage limit reached.";
  const at = new Date(Date.now() + seconds * 1000);
  return `Usage limit reached. Retry at ${String(at.getHours()).padStart(2, "0")}:${String(at.getMinutes()).padStart(2, "0")}`;
}

// The server classifies; the banner only words its answer. A wake parked for
// another cause (backoff) falls through to the failed turn's classification. A reached
// Manager Chat day limit is no banner: the header budget chip shows it.
function renderManagerChatProviderBanner(payload) {
  const banner = elements.managerChatProviderBanner;
  if (!banner) return;
  const wake = payload.wake && typeof payload.wake === "object" ? payload.wake : {};
  const text = managerChatProviderBannerText(wake.parked_reason, wake.retry_in_seconds)
    || managerChatProviderBannerText(payload.provider_failure, wake.retry_in_seconds);
  if (banner.textContent !== text) banner.textContent = text;
  banner.hidden = !text;
}

function renderManagerChatStatus(payload) {
  if (!payload || payload.ok === false) {
    const error = payload && payload.error ? String(payload.error) : "";
    managerChatConnectionLost(error || "status unavailable");
    return;
  }
  managerChatConnectionRestored();
  // NF-2026-03156: an older runtime sends no budget; the header then stays hidden and the
  // hairline keeps its own calculation.
  state.managerChatBudget = managerConsoleBudgetOf(payload.budget);
  state.managerChatLastStatus = payload;
  managerConsoleApplyBudget();
  managerConsoleApplyHairline();
  const session = payload.session && typeof payload.session === "object" ? payload.session : null;
  const nextSessionId = session ? String(session.session_id || "") || null : null;
  const previousSessionId = state.managerChatSession;
  // A reloaded webview binds nothing yet: the saved checkpoint names the session it was showing.
  const saved = state.managerChatCheckpoint;
  const savedSessionId = saved && typeof saved === "object" && typeof saved.session_id === "string" ? saved.session_id : null;
  const savedCheckpoint = managerChatCheckpointFor(previousSessionId || savedSessionId);
  const keptSessionId = previousSessionId || (savedCheckpoint && savedCheckpoint.events.length > 0 ? savedSessionId : null);
  // NF-2026-02522: a status naming no session while one is bound (a backend restart, a compaction
  // rotating the session) is not a reset. The binding and transcript stay, the poll keeps pulling
  // status (backing off through the usual error paths), and a notice says what happened.
  const unavailable = !nextSessionId && Boolean(keptSessionId);
  const sessionChanged = !unavailable && nextSessionId !== previousSessionId;
  if (!unavailable) {
    state.managerChatSession = nextSessionId;
    state.managerChatBackend = session ? String(session.backend_id || "") : null;
    state.managerChatModel = session ? String(session.model || "") : null;
    state.managerChatTitle = session ? String(session.title || "").trim() : "";
  }
  state.managerChatRunning = Boolean(payload.running);
  state.managerChatRunningOptimistic = false;
  state.managerChatStatusAgeMs = 0;
  // An idle server owns no Thinking timer; a later turn starts a fresh one.
  if (!state.managerChatRunning) state.managerChatThinkingSince = 0;
  applyManagerChatSessionUi();
  renderManagerChatSessionPicker(payload);
  // Latest successful status is authoritative: an empty or missing send_queue drains the list.
  renderManagerChatSendQueue(payload);
  renderManagerChatProviderBanner(payload);
  if (unavailable) {
    // An empty live view (a reload) renders the kept session's checkpoint through the adopt path,
    // which also resumes the cursor from its last_seq; a live transcript stays as it is.
    const live = managerChatSettledEvents(state.managerChatEvents, MANAGER_CHAT_CHECKPOINT_BYTES);
    if (live.length === 0 && savedCheckpoint && savedCheckpoint.events.length > 0) {
      managerChatAdoptSession(keptSessionId, { leaving: null });
      applyManagerChatSessionUi();
    }
    state.managerChatSessionUnavailable = true;
    showManagerChatNotice(MANAGER_CHAT_UNAVAILABLE_NOTICE);
    managerConsoleScheduleRender();
    scheduleManagerChatPoll();
    return;
  }
  if (state.managerChatSessionUnavailable) {
    state.managerChatSessionUnavailable = false;
    showManagerChatNotice(null);
  }
  if (!state.managerChatSession) {
    stopManagerChatPolling();
    managerChatAdoptSession(null);
    return;
  }
  if (sessionChanged) {
    // A reload that finds the backend on another session: render the saved session's checkpoint
    // first, so the switch below keeps it as a block with the notice instead of overwriting it.
    let leaving = previousSessionId;
    if (!previousSessionId && keptSessionId && keptSessionId !== nextSessionId) {
      managerChatAdoptSession(keptSessionId, { leaving: null });
      leaving = keptSessionId;
    }
    managerChatAdoptSession(nextSessionId, { leaving });
  }
  requestManagerChatEvents();
  scheduleManagerChatPoll();
}

function managerChatNewClientId() {
  state.managerChatLocalEchoCount = (state.managerChatLocalEchoCount || 0) + 1;
  return `local-${Date.now().toString(36)}-${state.managerChatLocalEchoCount}`;
}

// NF-2026-01977: a submitted message renders at once as a local user_message
// marked pending (seq 0, so the poll cursor never moves for it). The polled
// turn replaces it -- by client id when the backend echoes one, otherwise by
// the exact text of the oldest pending echo -- a refused send marks it failed,
// and a send the server dropped (queue_dropped, Stop) settles as not delivered.
function managerChatLocalEcho(text, images, clientId = managerChatNewClientId()) {
  const payload = { text, client_id: clientId, pending: true };
  if (images > 0) payload.images = images;
  // The session the echo was typed in; "" when this send is creating one.
  const session = state.managerChatSession || "";
  const echo = { seq: 0, type: "user_message", at: new Date().toISOString(), local: "pending", session, payload };
  state.managerChatEvents = asArray(state.managerChatEvents).concat([echo]);
  managerConsoleScheduleRender();
  return clientId;
}

// Pending echoes that belong to `sessionId`: typed in it, or typed while no
// session existed (that send is the one creating it). An echo from another
// session can never be answered here, so it is dropped on a session switch.
function managerChatPendingEchoes(sessionId) {
  const current = sessionId || "";
  return asArray(state.managerChatEvents).filter(
    (event) => event && event.local === "pending" && (!event.session || event.session === current),
  );
}

// NF-2026-02522: the manager console never silently empties. The bound session's settled events are
// checkpointed, and a transcript the panel moves out of the live log is kept as a block above it.
// Both live only in webview state (vscode.setState via persistState), never in a repository file,
// and each is bounded by MANAGER_CHAT_EVENT_LOG_LIMIT events and by UTF-8 bytes (oldest leave first).
const MANAGER_CHAT_CHECKPOINT_BYTES = 256 * 1024;
const MANAGER_CHAT_ARCHIVE_BYTES = 256 * 1024;
const MANAGER_CHAT_ARCHIVE_BLOCKS = 3;
// A checkpoint write is at most this frequent; a dirty one is written by the next reply after it.
const MANAGER_CHAT_CHECKPOINT_WRITE_MS = 1000;
const MANAGER_CHAT_UNAVAILABLE_NOTICE = "Manager session unavailable - transcript kept.";
const MANAGER_CHAT_SWITCH_NOTICE = "Manager session changed - previous transcript kept above.";
const MANAGER_CHAT_RESTART_NOTICE = "Manager log restarted - previous transcript kept above.";
const MANAGER_CHAT_NEW_SESSION_NOTICE = "Session cleared - previous transcript kept above.";

// Weakly keyed: an event no log holds any more takes its size with it.
const managerChatEventByteCache = new WeakMap();

// UTF-8 length of the event's JSON, which is what webview state stores (liveOutputUtf8 encodes).
function managerChatEventBytes(event) {
  const cached = managerChatEventByteCache.get(event);
  if (cached !== undefined) return cached;
  const bytes = liveOutputUtf8(JSON.stringify(event) || "").length;
  managerChatEventByteCache.set(event, bytes);
  return bytes;
}

// The newest settled (polled, never local) events of `events` within the event and byte caps, oldest first.
function managerChatSettledEvents(events, byteCap) {
  const list = asArray(events);
  const kept = [];
  let bytes = 0;
  for (let index = list.length - 1; index >= 0 && kept.length < MANAGER_CHAT_EVENT_LOG_LIMIT; index -= 1) {
    const event = list[index];
    if (!event || typeof event !== "object" || Array.isArray(event) || event.local || numberValue(event.seq) <= 0) continue;
    const size = managerChatEventBytes(event);
    // One event larger than the whole cap can never be kept; skip it rather than end the walk.
    if (size > byteCap) continue;
    bytes += size;
    if (bytes > byteCap) break;
    kept.push(event);
  }
  return kept.reverse();
}

// The saved checkpoint of `sessionId`, or null when there is none, it names another session, or it is malformed.
function managerChatCheckpointFor(sessionId) {
  const saved = state.managerChatCheckpoint;
  if (!sessionId || !saved || typeof saved !== "object" || Array.isArray(saved) || saved.session_id !== sessionId) return null;
  if (!Number.isInteger(saved.last_seq) || saved.last_seq < 0 || !Array.isArray(saved.events)) return null;
  const events = managerChatSettledEvents(saved.events, MANAGER_CHAT_CHECKPOINT_BYTES);
  const newest = events.reduce((max, event) => Math.max(max, numberValue(event.seq)), 0);
  return { session_id: sessionId, last_seq: Math.max(saved.last_seq, newest), events };
}

// Checkpoints the bound session's settled log and cursor, then persists it with the kept blocks.
function managerChatWriteCheckpoint() {
  state.managerChatCheckpointDirty = false;
  if (state.managerChatSession) {
    state.managerChatCheckpoint = {
      session_id: state.managerChatSession,
      last_seq: numberValue(state.managerChatLastSeq),
      events: managerChatSettledEvents(state.managerChatEvents, MANAGER_CHAT_CHECKPOINT_BYTES),
    };
  }
  persistState();
}

// Throttled checkpoint write: a page that moved the cursor marks it dirty; it is written at once when
// the last throttled write is MANAGER_CHAT_CHECKPOINT_WRITE_MS old, else by a later reply.
function managerChatMaybeWriteCheckpoint() {
  if (!state.managerChatCheckpointDirty) return;
  const now = Date.now();
  if (now - numberValue(state.managerChatCheckpointAt) < MANAGER_CHAT_CHECKPOINT_WRITE_MS) return;
  state.managerChatCheckpointAt = now;
  managerChatWriteCheckpoint();
}

// Webview state the manager console owns (persistState writes it next to the draft).
function managerChatPersistedState() {
  return {
    managerChatCheckpoint: state.managerChatCheckpoint || null,
    managerChatArchive: asArray(state.managerChatArchive),
  };
}

// Moves the settled events of `sessionId` out of the live log into a kept block (the newest
// MANAGER_CHAT_ARCHIVE_BLOCKS within MANAGER_CHAT_ARCHIVE_BYTES stay) and returns how many it kept.
// Pending echoes never move: they stay bound to the session they were typed in.
function managerChatKeepTranscript(sessionId, collapsed) {
  if (!sessionId) return 0;
  const events = managerChatSettledEvents(state.managerChatEvents, MANAGER_CHAT_ARCHIVE_BYTES);
  if (events.length === 0) return 0;
  const blocks = asArray(state.managerChatArchive).concat([{ session_id: sessionId, collapsed: Boolean(collapsed), events }]);
  const kept = [];
  let budget = MANAGER_CHAT_ARCHIVE_BYTES;
  for (let index = blocks.length - 1; index >= 0 && kept.length < MANAGER_CHAT_ARCHIVE_BLOCKS; index -= 1) {
    const block = blocks[index];
    if (!block || typeof block !== "object" || typeof block.session_id !== "string") continue;
    const blockEvents = managerChatSettledEvents(block.events, budget);
    if (blockEvents.length === 0) break;
    budget -= blockEvents.reduce((sum, event) => sum + managerChatEventBytes(event), 0);
    kept.push({ session_id: block.session_id, collapsed: Boolean(block.collapsed), events: blockEvents });
  }
  state.managerChatArchive = kept.reverse();
  state.managerChatArchiveCount = numberValue(state.managerChatArchiveCount) + 1;
  return events.length;
}

// Binds the panel to `sessionId`. Nothing visible goes silently: the settled transcript of the
// session being left (`options.leaving`, default the bound one) becomes a kept block with
// `options.notice`. A checkpoint saved for `sessionId` (a webview reload) renders at once and the
// cursor resumes from its last_seq; otherwise the cursor restarts at 0, which fetches the log again.
// `options.fresh` skips the checkpoint (the backend's log went backwards past its cursor). Only that
// session's pending echoes carry over, and every per-session marker resets with the log.
function managerChatAdoptSession(sessionId, options = {}) {
  const leaving = options.leaving !== undefined ? options.leaving : state.managerChatSession;
  const pending = sessionId ? managerChatPendingEchoes(sessionId) : [];
  const kept = managerChatKeepTranscript(leaving, options.collapse);
  // The left session's transcript now lives in its kept block; its checkpoint goes in the same step,
  // so adopting that session again later cannot render the transcript twice.
  const saved = state.managerChatCheckpoint;
  const dropped = Boolean(leaving) && Boolean(saved) && typeof saved === "object" && saved.session_id === leaving;
  if (dropped) state.managerChatCheckpoint = null;
  const checkpoint = options.fresh ? null : managerChatCheckpointFor(sessionId);
  const restored = checkpoint ? checkpoint.events : [];
  state.managerChatSession = sessionId || null;
  state.managerChatEvents = restored.concat(pending);
  state.managerChatLastSeq = checkpoint ? checkpoint.last_seq : 0;
  state.managerChatHighestSeenTurn = restored.reduce((max, event) => Math.max(max, numberValue(event.turn)), 0);
  // A checkpoint that does not start at seq 1 may hold only the tail of its first turn.
  const first = restored[0];
  state.managerChatTrimmedTurn = first && numberValue(first.seq) > 1 && Number.isInteger(first.turn) ? first.turn : 0;
  state.managerChatNotFoundStreak = 0;
  managerChatPollWake();
  managerConsoleReset();
  // Restored history was already announced before the reload.
  state.managerChatAnnouncedSeq = state.managerChatLastSeq;
  if (sessionId || kept > 0 || dropped) managerChatWriteCheckpoint();
  renderManagerChatEvents();
  // The unavailable marker belongs to the session just replaced; its notice goes with it.
  if (state.managerChatSessionUnavailable) showManagerChatNotice(null);
  state.managerChatSessionUnavailable = false;
  if (kept > 0) showManagerChatNotice(options.notice || MANAGER_CHAT_SWITCH_NOTICE);
}

// Whether a polled user_message answers `echo`: by client id when the backend echoes one, else by exact text.
function managerChatEchoAnswers(echo, payload) {
  return payload.client_id ? echo.payload.client_id === payload.client_id : echo.payload.text === payload.text;
}

function managerChatDroppedEcho(echo) {
  return Object.assign({}, echo, { local: "dropped", payload: Object.assign({}, echo.payload, { pending: false, dropped: true }) });
}

// Bounds the in-memory log to MANAGER_CHAT_EVENT_LOG_LIMIT: the oldest events leave, and the highest
// turn they touched is kept so no footer judges a turn whose first events are gone.
function managerChatTrimEvents(events) {
  const excess = events.length - MANAGER_CHAT_EVENT_LOG_LIMIT;
  if (excess <= 0) return;
  for (const event of events.splice(0, excess)) {
    if (event && Number.isInteger(event.turn)) state.managerChatTrimmedTurn = Math.max(numberValue(state.managerChatTrimmedTurn), event.turn);
  }
}

// Incremental by seq: local rows (echoes, their notes) only ever follow the last polled event, so the
// merge splices off that tail and appends the new page; the settled log before it is never copied.
function managerChatMergeEvents(incoming) {
  const events = asArray(state.managerChatEvents);
  const session = state.managerChatSession || "";
  let split = events.length;
  while (split > 0 && events[split - 1] && events[split - 1].local) split -= 1;
  const kept = [];
  let pending = [];
  for (const event of events.splice(split)) {
    if (event.local !== "pending") kept.push(event);
    else if (!event.session || event.session === session) pending.push(event);
  }
  for (const event of incoming) {
    if (!event) continue;
    const payload = event.payload && typeof event.payload === "object" ? event.payload : {};
    if (event.type === "user_message") {
      const index = pending.findIndex((echo) => managerChatEchoAnswers(echo, payload));
      if (index !== -1) {
        pending.splice(index, 1);
        continue;
      }
      // A send settled as dropped that the server ran after all: its own turn replaces the newest
      // marker it answers, whether that marker is still in the local tail or an earlier page already
      // settled it into the log (indices below split). Exactly one row goes.
      const isLate = (row) => Boolean(row) && row.local === "dropped" && managerChatEchoAnswers(row, payload);
      const late = kept.findLastIndex(isLate);
      if (late !== -1) kept.splice(late, 1);
      else {
        const settled = events.findLastIndex(isLate);
        if (settled !== -1) events.splice(settled, 1);
      }
    } else if (event.type === "queue_dropped") {
      // client_ids name exactly the dropped sends, regardless of time or count. Without them,
      // only echoes typed before the drop can be what it dropped: a history replay from cursor 0
      // never settles a send typed after it.
      const droppedIds = Array.isArray(payload.client_ids)
        ? payload.client_ids.filter((id) => typeof id === "string" && id)
        : [];
      let dropped;
      if (droppedIds.length) {
        dropped = pending.filter((echo) => droppedIds.includes(echo.payload.client_id));
      } else {
        const droppedAt = managerChatEventTime(event);
        const eligible = pending.filter((echo) => !droppedAt || managerChatEventTime(echo) <= droppedAt);
        dropped = eligible.slice(0, managerConsoleDroppedCount(payload));
      }
      pending = pending.filter((echo) => !dropped.includes(echo));
      kept.push(...dropped.map(managerChatDroppedEcho));
    } else if (event.type === "turn_stopped") {
      // A Stop drops what was queued before it; an echo typed after the stop still waits for its turn.
      const stoppedAt = managerChatEventTime(event);
      const dropped = pending.filter((echo) => !stoppedAt || managerChatEventTime(echo) <= stoppedAt);
      pending = pending.filter((echo) => !dropped.includes(echo));
      kept.push(...dropped.map(managerChatDroppedEcho));
    }
  }
  // Still-unanswered echoes stay last: they are the newest thing the owner typed.
  events.push(...kept, ...incoming, ...pending);
  managerChatTrimEvents(events);
  return events;
}

// The newest turn_end in `events` whose turn ended empty (managerConsoleTurnIsEmpty), or null.
function managerChatEmptyTurnEnd(events) {
  const ends = events.filter((event) => event && event.type === "turn_end");
  if (ends.length === 0) return null;
  const index = managerConsoleBuildIndex(asArray(state.managerChatEvents));
  const trimmed = numberValue(state.managerChatTrimmedTurn);
  for (let at = ends.length - 1; at >= 0; at -= 1) {
    if (managerConsoleTurnIsEmpty(ends[at], index, trimmed)) return ends[at];
  }
  return null;
}

function managerChatFailLocalEcho(clientId, error) {
  const events = asArray(state.managerChatEvents);
  const index = clientId
    ? events.findIndex((event) => event && event.local === "pending" && event.payload.client_id === clientId)
    : -1;
  if (index === -1) return;
  const echo = events[index];
  const failed = Object.assign({}, echo, {
    local: "failed",
    payload: Object.assign({}, echo.payload, { pending: false, failed: true, error }),
  });
  const note = { seq: 0, type: "error", at: echo.at, local: "failed", payload: { source: "send", error: `Not sent: ${error}`, client_id: clientId } };
  state.managerChatEvents = events.slice(0, index).concat([failed, note], events.slice(index + 1));
}

// An empty provider thinking block is counted on turn_end, never dropped
// silently: show the count as a one-line note just before the turn's footer.
function managerChatThinkingNoteText(payload) {
  const parts = [];
  const hidden = numberValue(payload && payload.reasoning_redacted);
  if (hidden > 0) parts.push(`${hidden} thinking block${hidden === 1 ? "" : "s"} hidden by the model`);
  const display = payload && payload.thinking_display;
  if (display && typeof display === "object" && display.state === "rejected") {
    parts.push("this CLI rejected --thinking-display");
  }
  return parts.join(" · ");
}

function managerChatWithThinkingNotes(events) {
  const out = [];
  for (const event of events) {
    const text = event && event.type === "turn_end" ? managerChatThinkingNoteText(event.payload) : "";
    if (text) out.push({ seq: 0, turn: event.turn, type: "reasoning", local: "note", payload: { text } });
    out.push(event);
  }
  return out;
}

function renderManagerChatEventsResponse(payload) {
  if (payload && payload.session_id && payload.session_id !== state.managerChatSession) return;
  if (!payload || payload.ok === false) {
    const error = payload && payload.error ? String(payload.error) : "";
    if (error === "session_not_found") {
      managerChatSessionNotFound();
      return;
    }
    managerChatConnectionLost(error || "events unavailable");
    return;
  }
  state.managerChatNotFoundStreak = 0;
  managerChatConnectionRestored();
  // Backend cursor went backwards (e.g. a rotation or compaction truncated the log): the transcript
  // so far is kept as a block above (NF-2026-02522), and the log is fetched again from 0 without the
  // checkpoint, whose cursor the backend no longer has.
  const backendLastSeq = numberValue(payload.last_seq);
  if (backendLastSeq > 0 && backendLastSeq < state.managerChatLastSeq) {
    managerChatAdoptSession(state.managerChatSession, { fresh: true, notice: MANAGER_CHAT_RESTART_NOTICE });
    requestManagerChatEvents();
    return;
  }
  // Two events requests can be in flight with the same after_seq (the status
  // reply and the poll timer); keep only events newer than the last one seen.
  // The cursor before this page: 0 means history is being replayed (adopt, reload, cursor reset).
  const priorSeq = state.managerChatLastSeq;
  const events = asArray(payload.events).filter((event) => numberValue(event.seq) > priorSeq);
  if (events.length > 0) {
    managerChatPollWake();
    state.managerChatEvents = managerChatMergeEvents(managerChatWithThinkingNotes(events));
    state.managerChatLastSeq = events.reduce((max, event) => Math.max(max, numberValue(event.seq)), state.managerChatLastSeq);
    state.managerChatCheckpointDirty = true;
    if (state.managerChatRunning) applyManagerChatSessionUi();
    // Failed turns carry `error` with no `turn_end`; a rotation ends the
    // session with `session_close`; a stopped turn carries `turn_stopped`.
    // Any of them stops the Thinking timer.
    const terminal = events.some((event) => event && MANAGER_CONSOLE_TERMINAL_TYPES.has(event.type));
    // A turn that ended with no output and no output tokens failed: it is never reported as a finished thought.
    // An empty turn that a newer turn_end in the same page superseded decides nothing.
    const emptyTurn = managerChatEmptyTurnEnd(events);
    const newestEnd = events.filter((event) => event && event.type === "turn_end").at(-1);
    const latestEmpty = Boolean(emptyTurn) && emptyTurn === newestEnd;
    if (terminal && state.managerChatThinkingSince) {
      state.managerChatLastThoughtMs = latestEmpty ? 0 : Date.now() - state.managerChatThinkingSince;
      state.managerChatThinkingSince = 0;
    }
    // The notice is live news only: never for replayed history or a page with more behind it.
    if (latestEmpty && priorSeq > 0 && !payload.has_more) {
      showManagerChatNotice(`Manager turn ${emptyTurn.turn} ended with no output.`);
    }
    // A finished turn still needs one status pull: running and send_queue
    // are authoritative only on status, and nothing else refreshes them
    // after a background turn ends. The composer stays enabled either way.
    // A closed session always pulls it: the server already runs (or will
    // open) the successor, and only status names it.
    const closed = events.some((event) => event && event.type === "session_close");
    if ((state.managerChatRunning && terminal) || closed) {
      state.managerChatRunning = false;
      applyManagerChatSessionUi();
      vscode.postMessage({ type: "managerLoopStatus" });
    }
    // When idle, a new non-terminal event with a turn above any seen pulls
    // one status to pick up the running flag for a callback-started turn.
    if (!state.managerChatRunning && !terminal) {
      const maxTurn = events.reduce((max, event) => Math.max(max, numberValue(event.turn)), 0);
      if (maxTurn > state.managerChatHighestSeenTurn) {
        state.managerChatHighestSeenTurn = maxTurn;
        vscode.postMessage({ type: "managerLoopStatus" });
      }
    } else if (terminal) {
      const maxTurn = events.reduce((max, event) => Math.max(max, numberValue(event.turn)), 0);
      if (maxTurn > state.managerChatHighestSeenTurn) state.managerChatHighestSeenTurn = maxTurn;
    }
  }
  managerChatMaybeWriteCheckpoint();
  state.managerChatPartial = managerConsolePartialIsCurrent(payload.partial) ? payload.partial : null;
  managerConsoleScheduleRender();
  if (payload.has_more) {
    requestManagerChatEvents();
    return;
  }
  // A quiet reply (no new event, no running turn) slows the next idle poll; anything else is a sign of life.
  if (events.length === 0 && !state.managerChatRunning) managerChatPollQuiet();
  else managerChatPollWake();
  if (state.managerChatSession) {
    scheduleManagerChatPoll();
  }
}

// Status is the authority on running and the send queue, so every action reply pulls it exactly once,
// a refusal included: the refusal itself never changes running, the status reply corrects it. The
// pull is never a resend, and it goes out first so the reply's own events request, if any, is the
// last thing posted.
function renderManagerChatAction(action, payload) {
  managerChatPollWake();
  vscode.postMessage({ type: "managerLoopStatus" });
  managerChatApplyActionReply(action, payload);
}

const MANAGER_CHAT_SESSION_ID_RE = /^mls-[0-9a-f]{32}$/i;

// What an action reply itself says about running: a boolean `running`, else a `state` string
// ("running" is the only live one), flat or on the nested session. null when it says nothing.
function managerChatReplyRunning(sources) {
  for (const source of sources) {
    if (!source) continue;
    if (typeof source.running === "boolean") return source.running;
    if (typeof source.state === "string" && source.state) return source.state.toLowerCase() === "running";
  }
  return null;
}

// An action reply names its session flat ({ ok, session_id, running }) or nested
// ({ ok, session: { session_id, state } }, the continue_session shape). Either binds the panel to it;
// running follows only what the reply says, never the mere fact that an action was answered.
// `adopt` carries the notice/collapse a kept transcript gets when the reply switches sessions.
function managerChatBindReply(payload, adopt = {}) {
  if (!payload || typeof payload !== "object") return false;
  const nested = payload.session && typeof payload.session === "object" && !Array.isArray(payload.session) ? payload.session : null;
  const sessionId = String(payload.session_id || (nested && nested.session_id) || "");
  if (!MANAGER_CHAT_SESSION_ID_RE.test(sessionId)) return false;
  if (state.managerChatSession !== sessionId) managerChatAdoptSession(sessionId, adopt);
  const running = managerChatReplyRunning([payload, nested]);
  if (running !== null) {
    state.managerChatRunning = running;
    state.managerChatRunningOptimistic = false;
    if (!running) state.managerChatThinkingSince = 0;
  }
  applyManagerChatSessionUi();
  managerChatPollWake();
  requestManagerChatEvents();
  scheduleManagerChatPoll();
  return true;
}

function managerChatApplyActionReply(action, payload) {
  const pendingEntry = action === "send" ? (state.managerChatPendingSends.length ? state.managerChatPendingSends.shift() : null) : null;
  if (action === "send") renderManagerChatSendQueue();
  const pendingText = pendingEntry ? pendingEntry.text : "";
  const pendingImages = pendingEntry ? asArray(pendingEntry.images) : [];
  if (payload && payload.ok === false) {
    if (action === "stop") {
      state.managerChatStopping = false;
      applyManagerChatSessionUi();
    }
    if (action === "send") {
      // A refusal answers this send only. A turn that was already live (a refused second send)
      // keeps running; only the optimistic Running this very send switched on is withdrawn.
      if (pendingEntry && pendingEntry.wasRunning === false && state.managerChatRunningOptimistic) {
        state.managerChatRunning = false;
        state.managerChatRunningOptimistic = false;
        state.managerChatThinkingSince = 0;
      }
      if (pendingEntry) {
        managerChatFailLocalEcho(pendingEntry.clientId, String(payload.error || "unknown"));
      }
      if (pendingText) {
        const existing = elements.managerChatInput && elements.managerChatInput.value;
        if (elements.managerChatInput) {
          elements.managerChatInput.value = existing ? existing + "\n" + pendingText : pendingText;
        }
      }
      if (pendingImages.length && asArray(state.managerChatImages).length === 0) {
        state.managerChatImages = pendingImages;
        renderManagerChatAttachments();
      }
      applyManagerChatSessionUi();
      managerConsoleScheduleRender();
    }
    // A reached day limit never refuses a send (the session rotates instead), so there is no
    // limit-specific refusal here: every other error keeps its plain notice below.
    showManagerChatNotice(
      payload.error === "manager_turn_in_progress"
        ? "A manager turn is already running."
        : `Manager error: ${payload.error || "unknown"}`,
    );
    return;
  }
  if (action === "stop") {
    // Running stays until the terminal event (turn_stopped / turn_end) arrives.
    // A reply that neither stopped nor armed a stop leaves nothing to wait for.
    if (payload && payload.stopped === false && payload.armed === false) {
      state.managerChatStopping = false;
      applyManagerChatSessionUi();
    }
    showManagerChatNotice(null);
    return;
  }
  if (action === "close") {
    resetManagerChatSession();
    return;
  }
  const archives = numberValue(state.managerChatArchiveCount);
  managerChatBindReply(payload, action === "new" ? { notice: MANAGER_CHAT_NEW_SESSION_NOTICE, collapse: true } : {});
  if (action === "rotate") requestManagerChatEvents();
  // A kept transcript's notice outlives the reply that moved it, and the New-session reply keeps
  // the reset notice even when its bind archives nothing new (NF-2026-02522).
  if (action === "new" || numberValue(state.managerChatArchiveCount) !== archives) return;
  showManagerChatNotice(null);
}

// ── Fixed-enum inbound message handling from the extension host ───────────
window.addEventListener("message", (event) => {
  const message = event.data;
  if (!message || typeof message !== "object") {
    return;
  }
  noteHostMessage();
  stopReadyRetry();
  switch (message.type) {
    case "snapshotSummary":
      renderSummaryProjection(message.payload);
      break;
    case "snapshot":
      if (applySnapshotMessage(message)) {
        refreshWaveMiniRoadmapOnTaskChange();
        // A rebind can drop a pending settings reply with no error at all; the
        // next live push proves the channel recovered, so a stuck request must
        // not survive it either.
        state.featureSettingsRequested = false;
      }
      break;
    case "taskDetail":
      applyTaskDetail(message.payload);
      break;
    case "offline":
      // The connection label and alert are repainted by a snapshot render, so
      // the next snapshot must render every panel, never a slice delta.
      snapshotRenderDirty = true;
      showOffline(message.reason);
      break;
    case "snapshotDelayed":
      snapshotRenderDirty = true;
      showSnapshotDelayed(message.reason);
      break;
    case "error":
      showToast(message.message || "Request failed");
      // A settings request that ends in a host-side error still ends it --
      // otherwise the Settings dialog can never retry after a cold MCP call.
      state.featureSettingsRequested = false;
      if (state.settingsPendingIdentity && /model_setting/.test(String(message.message || ""))) {
        setSettingsPending(null, false);
      }
      break;
    case "repositoryInfo": {
      const repoEl = document.querySelector("#repo-label");
      if (repoEl) {
        const repoName = String(message.repoName || message.label || "Unknown repository");
        const repoId = String(message.repoId || "repo unavailable");
        // Identity only -- the authoritative storage-ready verdict comes
        // from each snapshot's "storage" field (see renderStorageState),
        // never from this identity-only message.
        // Name first; the id shortened to its ends ("repo_be72…d4bd"),
        // which is how it is matched by eye, with the full id on hover.
        const shortId = repoId.length > 16 ? `${repoId.slice(0, 9)}…${repoId.slice(-4)}` : repoId;
        const idEl = createElement("span", "repo-id", shortId);
        idEl.title = repoId;
        repoEl.replaceChildren(createElement("span", "repo-name", repoName), document.createTextNode(" "), idEl);
      }
      renderRuntimeInfo({
        extensionVersion: message.extensionVersion,
        expectedMcpVersion: message.expectedMcpVersion,
        runtimeVersion: "checking",
        reloadRequired: false,
      });
      break;
    }
    case "runtimeInfo": {
      renderRuntimeInfo(message.payload);
      break;
    }
    case "systemLogs":
      renderSystemLogs(message.payload);
      break;
    case "notification":
      showToast(message.message || "Done");
      break;
    case "memory":
      renderMemory(message.payload);
      break;
    case "sessions":
      renderSessions(message.payload);
      break;
    case "kb":
      renderKb(message.payload);
      break;
    case "needfix":
      renderNeedfix(message.payload);
      break;
    case "needfixDetail":
      renderNeedfixDetail(message.payload);
      break;
    case "needfixAction":
      renderNeedfixAction(message.payload);
      break;
    case "roadmap":
      renderRoadmap(message.payload);
      break;
    case "waveMiniRoadmap":
      renderWaveMiniRoadmapList(message.payload, message.correlation);
      break;
    case "roadmapDetail":
      renderRoadmapDetail(message.payload);
      break;
    case "waveMiniRoadmapDetail":
      renderWaveMiniRoadmapDetail(message.payload, message.correlation);
      break;
    case "hubMail":
      renderHubMail(message.payload);
      break;
    case "hubMailDetail":
      renderHubMailDetail(message.payload);
      break;
    case "hubMailAction":
      renderHubMailAction(message.action, message.payload);
      break;
    case "settings":
      renderSettings(message.payload);
      break;
    case "liveOutput": {
      renderLiveOutput(message.payload);
      break;
    }
    case "managerLoopStatus":
      renderManagerChatStatus(message.payload);
      break;
    case "managerLoopEvents":
      renderManagerChatEventsResponse(message.payload);
      break;
    case "managerLoopAction":
      renderManagerChatAction(message.action, message.payload);
      break;
    case "managerChatReference":
      applyManagerChatReference(message.reference);
      break;
    default:
      break;
  }
});

// A fresh panel may not have user-mutated state yet. Persist immediately so a
// window reload can deserialize the panel with this state. VS Code does NOT
// always deserialize after an extension-host restart: when the host restarts
// without a window reload this webview survives in the renderer while the new
// host never calls deserializeWebviewPanel (measured in NF-2026-02628), so its
// messages reach no listener. The task-detail watchdog and the host-silence
// banner below make that state visible; extension.js recovers the tab on
// activation. Retry the ready handshake until the first host response so a
// listener registration race cannot leave the panel permanently on Connecting.
persistState();
signalReady();

elements.refreshButton.addEventListener("click", requestRefresh);
elements.offlineRetryButton.addEventListener("click", () => {
  vscode.postMessage({ type: "retry" });
});

// The sole initialization trigger in the UI: one click posts the fixed
// "initializeStorage" message; the extension host is the only thing that
// ever turns this into the one bounded aiworkhub_dashboard_initialize MCP
// tool call.
elements.initializeButton.addEventListener("click", () => {
  const actionLabel = elements.initializeButton.textContent;
  elements.initializeButton.disabled = true;
  elements.initializeButton.textContent = actionLabel === "Upgrade AIWorkHub storage"
    ? "Upgrading AIWorkHub storage"
    : "Initializing";
  vscode.postMessage({ type: "initializeStorage" });
  window.setTimeout(() => {
    elements.initializeButton.disabled = false;
    elements.initializeButton.textContent = actionLabel;
  }, 4000);
});

elements.autoRefresh.addEventListener("change", () => {
  vscode.postMessage({ type: "setAutoRefresh", enabled: Boolean(elements.autoRefresh.checked) });
  // The silence watchdog is dormant while auto refresh is off; enabling it
  // re-arms the bound so a host that never answers still raises the banner.
  if (elements.autoRefresh.checked && hostSilenceTimer === null && !hostSilenceBanner) {
    hostSilenceTimer = window.setTimeout(showHostSilenceBanner, hostSilenceBoundMs());
  }
});

elements.refreshInterval.addEventListener("change", () => {
  vscode.postMessage({ type: "setRefreshInterval", ms: Number(elements.refreshInterval.value) });
});

for (const button of elements.targetButtons) {
  button.addEventListener("click", () => {
    vscode.postMessage({ type: "selectCoordinatorTarget", provider: button.dataset.provider });
  });
}

elements.statusFilters.addEventListener("click", (event) => {
  const button = event.target.closest("[data-status]");
  if (!button) {
    return;
  }
  state.status = button.dataset.status;
  persistState();
  for (const item of elements.statusFilters.querySelectorAll("[data-status]")) {
    const active = item === button;
    item.classList.toggle("is-active", active);
    item.setAttribute("aria-pressed", String(active));
  }
  renderTaskTable();
});

elements.taskSearch.addEventListener("input", () => {
  state.search = elements.taskSearch.value;
  renderTaskTable();
});

elements.topicFilter.addEventListener("change", () => {
  state.topic = elements.topicFilter.value;
  renderTaskTable();
});

elements.runnerFilter.addEventListener("change", () => {
  state.runner = elements.runnerFilter.value;
  renderTaskTable();
});

elements.sortOrder.addEventListener("change", () => {
  state.sort = elements.sortOrder.value;
  persistState();
  renderTaskTable();
});

elements.returnSearch.addEventListener("input", () => {
  state.returnSearch = elements.returnSearch.value;
  state.returnPage = 0;
  if (state.snapshot) renderReturns(state.snapshot);
});

elements.returnTopic.addEventListener("change", () => {
  state.returnTopic = elements.returnTopic.value;
  state.returnPage = 0;
  if (state.snapshot) renderReturns(state.snapshot);
});

elements.returnRunner.addEventListener("change", () => {
  state.returnRunner = elements.returnRunner.value;
  state.returnPage = 0;
  if (state.snapshot) renderReturns(state.snapshot);
});

elements.returnPrevious.addEventListener("click", () => {
  state.returnPage = Math.max(0, state.returnPage - 1);
  if (state.snapshot) renderReturns(state.snapshot);
});

elements.returnNext.addEventListener("click", () => {
  state.returnPage += 1;
  if (state.snapshot) renderReturns(state.snapshot);
});

document.addEventListener("click", (event) => {
  if (elements.identityInfo && elements.identityInfo.open && !elements.identityInfo.contains(event.target)) {
    elements.identityInfo.open = false;
  }
  const target = event.target.closest("[data-task-id]");
  if (target && target.dataset.taskId) {
    if (target.closest("#plan-dag") && elements.operationsDialog.open) {
      elements.operationsDialog.close();
    }
    requestTaskDetail(String(target.dataset.taskId));
    if (target.closest("#plan-dag")) {
      window.setTimeout(() => elements.detailContent.closest(".detail-panel")?.scrollIntoView({ block: "start", behavior: "smooth" }), 0);
    }
  }
});

elements.planDag.addEventListener("click", (event) => {
  const scope = event.target.closest("[data-plan-scope]");
  if (!scope) return;
  state.planScope = scope.dataset.planScope === "all" ? "all" : "active";
  persistState();
  if (state.snapshot) renderPlanDag(state.snapshot);
});

elements.planDag.addEventListener("input", (event) => {
  const search = event.target.closest("[data-plan-search]");
  if (!search) return;
  state.planSearch = search.value;
  if (state.snapshot) {
    const selectionStart = search.selectionStart;
    renderPlanDag(state.snapshot);
    const replacement = elements.planDag.querySelector("[data-plan-search]");
    replacement?.focus();
    if (replacement && selectionStart !== null) replacement.setSelectionRange(selectionStart, selectionStart);
  }
});

const operationTabs = Array.from(document.querySelectorAll("[role='tab'][data-tab]"));

function activateOperationTab(tab, focus = false) {
  for (const candidate of operationTabs) {
    const active = candidate === tab;
    candidate.setAttribute("aria-selected", String(active));
    candidate.tabIndex = active ? 0 : -1;
    document.querySelector(`#panel-${candidate.dataset.tab}`).hidden = !active;
  }
  if (focus) {
    tab.focus();
  }
}

function openToolUseTelemetry() {
  const toolUseTab = operationTabs.find((tab) => tab.dataset.tab === "tool-use");
  if (!toolUseTab) return;
  if (!elements.operationsDialog.open) elements.operationsDialog.showModal();
  activateOperationTab(toolUseTab, true);
  document.querySelector("#panel-tool-use").scrollIntoView({ behavior: "smooth", block: "start" });
}

operationTabs.forEach((tab, index) => {
  tab.addEventListener("click", () => activateOperationTab(tab));
  tab.addEventListener("keydown", (event) => {
    let targetIndex = null;
    if (event.key === "ArrowRight") {
      targetIndex = (index + 1) % operationTabs.length;
    } else if (event.key === "ArrowLeft") {
      targetIndex = (index - 1 + operationTabs.length) % operationTabs.length;
    } else if (event.key === "Home") {
      targetIndex = 0;
    } else if (event.key === "End") {
      targetIndex = operationTabs.length - 1;
    }
    if (targetIndex !== null) {
      event.preventDefault();
      activateOperationTab(operationTabs[targetIndex], true);
    }
  });
});

elements.headerSourceGraph.addEventListener("click", openToolUseTelemetry);
elements.openToolUse.addEventListener("click", openToolUseTelemetry);

elements.headerStorage.addEventListener("click", () => {
  const storageTab = operationTabs.find((tab) => tab.dataset.tab === "storage");
  if (storageTab) {
    if (!elements.operationsDialog.open) elements.operationsDialog.showModal();
    activateOperationTab(storageTab, true);
    document.querySelector("#panel-storage").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
});
elements.storageCleanupPreview.addEventListener("click", () => {
  vscode.postMessage({ type: "requestStorageCleanup" });
});
elements.storageRegistrationPrune.addEventListener("click", () => {
  vscode.postMessage({ type: "requestStorageRegistrationPrune" });
});
elements.terminalLogCleanupPreview.addEventListener("click", () => {
  vscode.postMessage({ type: "requestTerminalLogCleanup" });
});
elements.taskCleanupPreview.addEventListener("click", () => {
  vscode.postMessage({ type: "requestTaskCleanup" });
});
elements.runtimeCleanupPreview.addEventListener("click", () => {
  vscode.postMessage({ type: "requestRuntimeCleanup" });
});
elements.storageList.addEventListener("click", (event) => {
  const restoreTasks = event.target.closest("[data-restore-task-batch]");
  if (restoreTasks) {
    vscode.postMessage({ type: "requestTaskQuarantineRestore", batchId: restoreTasks.dataset.restoreTaskBatch });
    return;
  }
  const purgeTasks = event.target.closest("[data-purge-task-batch]");
  if (purgeTasks) {
    vscode.postMessage({ type: "requestTaskQuarantinePurge", batchId: purgeTasks.dataset.purgeTaskBatch });
    return;
  }
  const restoreRuntimes = event.target.closest("[data-restore-runtime-batch]");
  if (restoreRuntimes) {
    vscode.postMessage({ type: "requestRuntimeRestore", batchId: restoreRuntimes.dataset.restoreRuntimeBatch });
    return;
  }
  const purgeRuntimes = event.target.closest("[data-purge-runtime-batch]");
  if (purgeRuntimes) {
    vscode.postMessage({ type: "requestRuntimePurge", batchId: purgeRuntimes.dataset.purgeRuntimeBatch });
    return;
  }
  const restoreLogs = event.target.closest("[data-restore-terminal-log-batch]");
  if (restoreLogs) {
    vscode.postMessage({ type: "requestTerminalLogRestore", batchId: restoreLogs.dataset.restoreTerminalLogBatch });
    return;
  }
  const purgeLogs = event.target.closest("[data-purge-terminal-log-batch]");
  if (purgeLogs) {
    vscode.postMessage({ type: "requestTerminalLogPurge", batchId: purgeLogs.dataset.purgeTerminalLogBatch });
    return;
  }
  const restore = event.target.closest("[data-restore-batch]");
  if (restore) {
    vscode.postMessage({ type: "requestStorageRestore", batchId: restore.dataset.restoreBatch });
    return;
  }
  const purge = event.target.closest("[data-purge-batch]");
  if (purge) {
    vscode.postMessage({ type: "requestStoragePurge", batchId: purge.dataset.purgeBatch });
  }
});

elements.detailArchiveTask.addEventListener("click", () => {
  const taskId = String(elements.detailArchiveTask.dataset.taskId || "");
  if (TASK_ID_RE.test(taskId)) vscode.postMessage({ type: "requestTaskArchive", taskId });
});

elements.detailRestartTask.addEventListener("click", () => {
  const taskId = String(elements.detailRestartTask.dataset.taskId || "");
  if (TASK_ID_RE.test(taskId)) vscode.postMessage({ type: "requestTaskRestart", taskId });
});

elements.detailRestoreTask.addEventListener("click", () => {
  const taskId = String(elements.detailRestoreTask.dataset.taskId || "");
  if (TASK_ID_RE.test(taskId)) vscode.postMessage({ type: "requestTaskRestore", taskId });
});

elements.systemLogCopy.addEventListener("click", () => {
  vscode.postMessage({ type: "copySystemLogs" });
});

elements.systemLogClear.addEventListener("click", () => {
  vscode.postMessage({ type: "clearSystemLogs" });
});

elements.openSystemLog.addEventListener("click", () => {
  elements.systemLogDialog.showModal();
});

elements.openAiMemory.addEventListener("click", () => {
  elements.aiMemoryDialog.showModal();
  elements.aiMemorySummary.textContent = "Loading repository memory";
  vscode.postMessage({ type: "requestMemory" });
});

elements.aiMemorySearch.addEventListener("input", renderMemoryEntries);

elements.openSessions.addEventListener("click", () => {
  elements.sessionsDialog.showModal();
  elements.sessionsSummary.textContent = "Loading repository sessions";
  vscode.postMessage({ type: "requestSessions" });
});

elements.sessionsSearch.addEventListener("input", renderSessionEntries);

elements.openKb.addEventListener("click", () => {
  elements.kbDialog.showModal();
  elements.kbSummary.textContent = "Loading repository knowledge";
  vscode.postMessage({ type: "requestKb" });
});

function openNeedfixDialog() {
  if (!elements.needfixDialog.open) elements.needfixDialog.showModal();
  elements.needfixSummary.textContent = "Loading NeedFix inbox";
  requestNeedfixList();
}

elements.openNeedfix.addEventListener("click", openNeedfixDialog);
elements.headerNeedfix.addEventListener("click", openNeedfixDialog);
elements.needfixRefresh.addEventListener("click", requestNeedfixList);
elements.needfixSearch.addEventListener("input", renderNeedfixList);
elements.needfixSort.addEventListener("change", renderNeedfixList);
for (const filter of [elements.needfixStatusFilter, elements.needfixKindFilter, elements.needfixSeverityFilter, elements.needfixIncludeArchived]) {
  filter.addEventListener("change", requestNeedfixList);
}

elements.needfixCaptureForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const title = String(elements.needfixTitle.value || "").trim();
  if (!title) return;
  vscode.postMessage({
    type: "needfixCapture",
    title,
    description: String(elements.needfixDescription.value || "").trim(),
    kind: elements.needfixKind.value,
    severity: elements.needfixSeverity.value,
    scope: String(elements.needfixScope.value || "").trim(),
    tags: String(elements.needfixTags.value || "").split(",").map((value) => value.trim()).filter(Boolean),
  });
  elements.needfixCaptureForm.reset();
  elements.needfixSeverity.value = "medium";
});

elements.needfixList.addEventListener("click", (event) => {
  const target = event.target.closest("[data-needfix-id]");
  if (target) vscode.postMessage({ type: "requestNeedfixDetail", needfixId: target.dataset.needfixId });
});

elements.needfixDetailPanel.addEventListener("click", (event) => {
  const target = event.target.closest("[data-needfix-action]");
  const item = state.needfixDetail;
  if (!target || !item) return;
  const action = target.dataset.needfixAction;
  const needfixId = String(item.id || "");
  if (action === "convertPreview") {
    const editor = document.getElementById("needfix-task-plan");
    let taskPlan;
    try {
      taskPlan = JSON.parse(String((editor && editor.value) || ""));
    } catch (_err) {
      showToast("Enter a valid task plan JSON object before preview.");
      return;
    }
    if (!taskPlan || Array.isArray(taskPlan) || typeof taskPlan !== "object") {
      showToast("Task plan must be a JSON object.");
      return;
    }
    vscode.postMessage({ type: "needfixConvertPreview", needfixId, taskPlan });
    return;
  }
  // VS Code webviews lack allow-modals, so the reason, canonical parent and
  // confirmation are all collected by the extension host, never here.
  if (action === "convertCommit") {
    if (state.needfixConversionPreview) {
      vscode.postMessage({
        type: "needfixConvertCommit",
        needfixId,
        taskPlan: state.needfixConversionPreview.task_plan,
        planDigest: state.needfixConversionPreview.plan_digest,
      });
    }
    return;
  }
  if (["archive", "restore", "purge"].includes(action)) {
    const type = { archive: "needfixArchive", restore: "needfixRestore", purge: "needfixPurge" }[action];
    vscode.postMessage({ type, needfixId, action });
    return;
  }
  vscode.postMessage({ type: "needfixTransition", needfixId, action });
});

function openRoadmapDialog() {
  if (!elements.roadmapDialog.open) elements.roadmapDialog.showModal();
  elements.roadmapSummary.textContent = "Loading repository Roadmap";
  requestRoadmapList();
}

elements.openRoadmap.addEventListener("click", openRoadmapDialog);
elements.headerRoadmap.addEventListener("click", openRoadmapDialog);
elements.roadmapRefresh.addEventListener("click", requestRoadmapList);
elements.roadmapSearch.addEventListener("input", renderRoadmapList);
elements.roadmapStatusFilter.addEventListener("change", requestRoadmapList);
elements.roadmapIncludeArchived.addEventListener("change", requestRoadmapList);
elements.roadmapList.addEventListener("click", (event) => {
  const target = event.target.closest("[data-roadmap-id]");
  if (target) vscode.postMessage({ type: "requestRoadmapDetail", roadmapId: target.dataset.roadmapId });
});

// WorkHub Mail: fetched when the dialog opens or on refresh, never on the periodic snapshot.
function openHubMailDialog() {
  if (!elements.mailDialog.open) elements.mailDialog.showModal();
  elements.mailSummary.textContent = "Loading WorkHub Mail";
  requestHubMail();
}

elements.headerMail.addEventListener("click", openHubMailDialog);
elements.mailRefresh.addEventListener("click", requestHubMail);
elements.mailIncludeArchived.addEventListener("change", requestHubMail);
elements.mailInboxList.addEventListener("click", (event) => {
  const target = event.target.closest("[data-mail-id]");
  if (target) vscode.postMessage({ type: "requestHubMailDetail", messageId: target.dataset.mailId });
});
elements.mailDiscover.addEventListener("click", () => requestHubMailPeers("discover"));
elements.mailPairManual.addEventListener("click", requestHubMailManualPair);
elements.mailFoundList.addEventListener("click", hubMailPeerButtonClick);
elements.mailRequestsList.addEventListener("click", hubMailPeerButtonClick);
elements.mailPeersList.addEventListener("click", hubMailPeerButtonClick);

function applyManagerChatCollapsed(collapsed) {
  state.managerChatCollapsed = Boolean(collapsed);
  const sidebar = elements.managerChatSidebar;
  const shell = elements.managerChatShell;
  const toggle = elements.managerChatCollapse;
  if (sidebar && sidebar.classList) sidebar.classList.toggle("is-collapsed", state.managerChatCollapsed);
  if (shell && shell.classList) shell.classList.toggle("is-collapsed", state.managerChatCollapsed);
  if (toggle && typeof toggle.setAttribute === "function") {
    toggle.setAttribute("aria-expanded", String(!state.managerChatCollapsed));
    toggle.textContent = state.managerChatCollapsed ? "Expand" : "Collapse";
  }
  if (typeof persistState === "function") persistState();
}

function toggleManagerChatSidebar() {
  applyManagerChatCollapsed(!state.managerChatCollapsed);
}

function resetManagerChatSession() {
  // The no-session switch: every per-session marker resets with the log (managerChatAdoptSession).
  // NF-2026-02522: the cleared transcript stays recoverable as a collapsed kept block, with a notice.
  managerChatAdoptSession(null, { notice: MANAGER_CHAT_NEW_SESSION_NOTICE, collapse: true });
  // The owner chose to leave; a later status must not clear a notice for an outage that is over.
  state.managerChatSessionUnavailable = false;
  state.managerChatRunning = false;
  state.managerChatRunningOptimistic = false;
  applyManagerChatSessionUi();
}

function startManagerChatSidebar() {
  applyManagerChatCollapsed(Boolean(state.managerChatCollapsed));
  if (typeof populateManagerChatModelOptions === "function") populateManagerChatModelOptions();
  if (!state.featureSettings && !state.featureSettingsRequested) {
    state.featureSettingsRequested = true;
    vscode.postMessage({ type: "requestSettings" });
  }
  // Opening the chat starts with no session attached. A restore reply
  // attaches the last saved conversation when one exists; it never creates one.
  resetManagerChatSession();
  vscode.postMessage({ type: "managerLoopStatus" });
  vscode.postMessage({ type: "managerLoopRestore" });
}

if (elements.managerChatLatest && typeof elements.managerChatLatest.addEventListener === "function") {
  elements.managerChatLatest.addEventListener("click", () => {
    const box = elements.managerChatTranscript;
    if (box) box.scrollTop = box.scrollHeight;
    elements.managerChatLatest.hidden = true;
  });
}

if (elements.managerChatCollapse && typeof elements.managerChatCollapse.addEventListener === "function") {
  elements.managerChatCollapse.addEventListener("click", toggleManagerChatSidebar);
}
elements.managerChatBackendSelect.addEventListener("change", () => {
  populateManagerChatModelOptions();
});

elements.managerChatModelInput.addEventListener("change", () => {
  const route = managerChatSelectedRoute();
  if (route.backendId && elements.managerChatBackendSelect) {
    elements.managerChatBackendSelect.value = route.backendId;
  }
  if (route.model && route.backendId) state.managerChatModelByBackend[route.backendId] = route.model;
  // The pick is the seat: pin the route on the open conversation so it becomes
  // the manager without waiting for a send.
  if (route.model && route.backendId && state.managerChatSession) {
    vscode.postMessage({
      type: "managerLoopContinue",
      sessionId: state.managerChatSession,
      backendId: route.backendId,
      model: route.model,
    });
  }
});

if (elements.managerChatSessionSelect && typeof elements.managerChatSessionSelect.addEventListener === "function") {
  elements.managerChatSessionSelect.addEventListener("change", () => {
    if (state.managerChatSessionPickerSync) return;
    const sessionId = String(elements.managerChatSessionSelect.value || "");
    if (!sessionId || sessionId === state.managerChatSession) return;
    vscode.postMessage({ type: "managerLoopContinue", sessionId });
  });
}

if (elements.managerChatRenameSession && typeof elements.managerChatRenameSession.addEventListener === "function") {
  elements.managerChatRenameSession.addEventListener("click", () => {
    if (elements.managerChatRenameSession.disabled || !state.managerChatSession) return;
    vscode.postMessage({ type: "managerLoopRename", sessionId: state.managerChatSession, currentTitle: state.managerChatTitle || "" });
  });
}

if (elements.managerChatDeleteSession && typeof elements.managerChatDeleteSession.addEventListener === "function") {
  elements.managerChatDeleteSession.addEventListener("click", () => {
    const selected = String(elements.managerChatSessionSelect && elements.managerChatSessionSelect.value || "");
    const sessionId = selected || state.managerChatSession || "";
    if (!sessionId) return;
    vscode.postMessage({ type: "managerLoopDelete", sessionId });
  });
}

if (elements.managerChatNewSession && typeof elements.managerChatNewSession.addEventListener === "function") {
  elements.managerChatNewSession.addEventListener("click", () => {
    if (elements.managerChatNewSession.disabled) return;
    vscode.postMessage({ type: "managerLoopNew" });
  });
}

// Rotate… opens a small form: plain-text keep and drop notes (maxlength 500), then
// posts {reason, keep, drop}. Cancel closes the form and posts nothing. Without the
// form in the page the click rotates with the reason alone, as before.
const MANAGER_CHAT_ROTATE_NOTE_MAX = 500;
function managerChatRotateNote(input) {
  return String((input && input.value) || "").replace(/\s+/g, " ").trim().slice(0, MANAGER_CHAT_ROTATE_NOTE_MAX);
}
function closeManagerChatRotateForm() {
  if (elements.managerChatRotateForm) elements.managerChatRotateForm.hidden = true;
  if (elements.managerChatRotateKeep) elements.managerChatRotateKeep.value = "";
  if (elements.managerChatRotateDrop) elements.managerChatRotateDrop.value = "";
}
if (elements.managerChatRotate && typeof elements.managerChatRotate.addEventListener === "function") {
  elements.managerChatRotate.addEventListener("click", () => {
    if (elements.managerChatRotate.disabled || !state.managerChatSession) return;
    if (!elements.managerChatRotateForm) {
      vscode.postMessage({ type: "managerLoopRotate", reason: "owner_requested" });
      return;
    }
    elements.managerChatRotateForm.hidden = false;
    if (elements.managerChatRotateKeep && typeof elements.managerChatRotateKeep.focus === "function") {
      elements.managerChatRotateKeep.focus();
    }
  });
}
if (elements.managerChatRotateForm && typeof elements.managerChatRotateForm.addEventListener === "function") {
  elements.managerChatRotateForm.addEventListener("submit", (event) => {
    if (event && typeof event.preventDefault === "function") event.preventDefault();
    if (elements.managerChatRotate && elements.managerChatRotate.disabled) return;
    if (!state.managerChatSession) return;
    const keep = managerChatRotateNote(elements.managerChatRotateKeep);
    const drop = managerChatRotateNote(elements.managerChatRotateDrop);
    vscode.postMessage({ type: "managerLoopRotate", reason: "owner_requested", keep, drop });
    closeManagerChatRotateForm();
  });
}
if (elements.managerChatRotateCancel && typeof elements.managerChatRotateCancel.addEventListener === "function") {
  elements.managerChatRotateCancel.addEventListener("click", closeManagerChatRotateForm);
}

if (elements.managerChatClose && typeof elements.managerChatClose.addEventListener === "function") {
  elements.managerChatClose.addEventListener("click", () => {
    if (elements.managerChatClose.disabled || !state.managerChatSession) return;
    vscode.postMessage({ type: "managerLoopClose" });
  });
}
// The overflow menu is a native <details>: an action or a click elsewhere closes it.
if (elements.managerChatMenu && typeof elements.managerChatMenu.addEventListener === "function") {
  elements.managerChatMenu.addEventListener("click", (event) => {
    if (event.target && event.target.tagName === "BUTTON") elements.managerChatMenu.open = false;
  });
  document.addEventListener("click", (event) => {
    if (elements.managerChatMenu.open && !elements.managerChatMenu.contains(event.target)) elements.managerChatMenu.open = false;
  });
}

if (elements.managerChatStop && typeof elements.managerChatStop.addEventListener === "function") {
  elements.managerChatStop.addEventListener("click", () => {
    if (elements.managerChatStop.disabled || state.managerChatStopping) return;
    // Show Stopping… at once; the terminal event or the reply clears it, and
    // if neither comes within MANAGER_CHAT_STOP_RETRY_MS the button re-arms.
    state.managerChatStopping = true;
    managerChatArmStopRetry();
    applyManagerChatSessionUi();
    vscode.postMessage({ type: "managerLoopStop" });
  });
}
// Owner image attachments (paste, drop, Attach). Mirrors the server limits in
// manager_loop_service, which re-checks every byte; the composer keeps only
// names and base64 and the chips show names, never the image.
const MANAGER_CHAT_IMAGE_TYPES = new Set(["image/png", "image/jpeg", "image/gif", "image/webp"]);
const MANAGER_CHAT_IMAGE_LIMIT = 4;
const MANAGER_CHAT_IMAGE_MAX_BYTES = 5 * 1024 * 1024;

function renderManagerChatAttachments() {
  const host = elements.managerChatAttachments;
  if (!host) return;
  const images = asArray(state.managerChatImages);
  host.hidden = images.length === 0;
  host.replaceChildren(
    ...images.map((image, index) => {
      const chip = createElement("li", "manager-chat-attachment", image.name);
      const remove = createElement("button", "manager-chat-attachment-remove", "×");
      remove.type = "button";
      remove.setAttribute("aria-label", `Remove ${image.name}`);
      remove.addEventListener("click", () => {
        state.managerChatImages = asArray(state.managerChatImages).filter((_, at) => at !== index);
        renderManagerChatAttachments();
      });
      chip.appendChild(remove);
      return chip;
    }),
  );
}

function attachManagerChatImages(files) {
  for (const file of Array.from(files || [])) {
    const name = String(file.name || "image").slice(0, 200);
    if (!MANAGER_CHAT_IMAGE_TYPES.has(file.type)) {
      showManagerChatNotice(`${name} is not an image the manager can read: attach PNG, JPEG, GIF or WebP.`);
      continue;
    }
    if (file.size > MANAGER_CHAT_IMAGE_MAX_BYTES) {
      showManagerChatNotice(`${name} is larger than 5 MiB.`);
      continue;
    }
    const reader = new FileReader();
    reader.onerror = () => showManagerChatNotice(`${name} could not be read.`);
    reader.onload = () => {
      if (asArray(state.managerChatImages).length >= MANAGER_CHAT_IMAGE_LIMIT) {
        showManagerChatNotice(`A message carries at most ${MANAGER_CHAT_IMAGE_LIMIT} images.`);
        return;
      }
      const dataUrl = String(reader.result || "");
      state.managerChatImages = [...asArray(state.managerChatImages), { name, data: dataUrl.slice(dataUrl.indexOf(",") + 1) }];
      renderManagerChatAttachments();
    };
    reader.readAsDataURL(file);
  }
}

if (elements.managerChatAttach && elements.managerChatFile) {
  elements.managerChatAttach.addEventListener("click", () => elements.managerChatFile.click());
  elements.managerChatFile.addEventListener("change", () => {
    attachManagerChatImages(elements.managerChatFile.files);
    elements.managerChatFile.value = "";
  });
}
// Input types that take typed text; a checkbox or a file chooser is not a
// place a paste can land, so it does not claim the paste.
const MANAGER_CHAT_NON_TEXT_INPUTS = new Set(["button", "checkbox", "color", "file", "image", "radio", "range", "reset", "submit"]);

function managerChatIsEditableTarget(target) {
  if (!target) return false;
  const tag = String(target.tagName || "").toUpperCase();
  if (tag === "TEXTAREA") return true;
  if (tag === "INPUT") return !MANAGER_CHAT_NON_TEXT_INPUTS.has(String(target.type || "text").toLowerCase());
  return Boolean(target.isContentEditable);
}

function managerChatPasteFiles(clipboard) {
  const files = Array.from(clipboard.files || []);
  if (files.length > 0) return files;
  // Some hosts leave `files` empty and expose the image only as an item.
  const found = [];
  for (const item of Array.from(clipboard.items || [])) {
    if (!item || item.kind !== "file" || typeof item.getAsFile !== "function") continue;
    const file = item.getAsFile();
    if (file) found.push(file);
  }
  return found;
}

function insertManagerChatPasteText(rawText) {
  // A textarea value holds only \n, so a CRLF clipboard would overshoot the caret.
  const text = String(rawText).replace(/\r\n?/g, "\n");
  const input = elements.managerChatInput;
  const value = String(input.value || "");
  const start = Number.isInteger(input.selectionStart) ? input.selectionStart : value.length;
  const end = Number.isInteger(input.selectionEnd) ? input.selectionEnd : start;
  input.value = value.slice(0, start) + text + value.slice(end);
  const caret = start + text.length;
  if (typeof input.setSelectionRange === "function") input.setSelectionRange(caret, caret);
  if (typeof input.focus === "function") input.focus();
  // A scripted value change fires no input event, so keep the draft here.
  state.managerChatDraft = input.value;
  state.managerChatHistoryIndex = -1;
  persistState();
}

// The composer listener and the document listener both see a paste that
// starts in the composer; each event is handled once.
const managerChatHandledPastes = new WeakSet();

function handleManagerChatPaste(event) {
  if (!event || managerChatHandledPastes.has(event)) return;
  managerChatHandledPastes.add(event);
  if (state.managerChatCollapsed) return;
  const target = event.target;
  const inComposer = target === elements.managerChatInput;
  if (!inComposer && managerChatIsEditableTarget(target)) return; // another field keeps its own paste
  const clipboard = event.clipboardData;
  if (!clipboard) return;
  const files = managerChatPasteFiles(clipboard);
  const text = typeof clipboard.getData === "function" ? String(clipboard.getData("text/plain") || "") : "";
  if (files.length === 0) {
    if (inComposer || !text) return; // the textarea pastes its own text
    event.preventDefault();
    insertManagerChatPasteText(text);
    return;
  }
  // Inside the textarea the browser still pastes the text; outside it we do.
  if (!(inComposer && text)) event.preventDefault();
  if (text && !inComposer) insertManagerChatPasteText(text);
  attachManagerChatImages(files);
}

elements.managerChatInput.addEventListener("paste", handleManagerChatPaste);
document.addEventListener("paste", handleManagerChatPaste);
elements.managerChatComposer.addEventListener("dragover", (event) => event.preventDefault());
elements.managerChatComposer.addEventListener("drop", (event) => {
  event.preventDefault();
  attachManagerChatImages(event.dataTransfer && event.dataTransfer.files);
});
elements.managerChatInput.addEventListener("keydown", (event) => {
  if (event.key === "ArrowUp" && (!elements.managerChatInput.value || state.managerChatHistoryIndex >= 0) && state.managerChatSentHistory.length) {
    event.preventDefault();
    if (state.managerChatHistoryIndex < 0) state.managerChatHistoryIndex = state.managerChatSentHistory.length;
    if (state.managerChatHistoryIndex > 0) {
      state.managerChatHistoryIndex -= 1;
      elements.managerChatInput.value = state.managerChatSentHistory[state.managerChatHistoryIndex];
    }
    return;
  }
  if (event.key === "ArrowDown" && state.managerChatHistoryIndex >= 0) {
    event.preventDefault();
    state.managerChatHistoryIndex += 1;
    if (state.managerChatHistoryIndex >= state.managerChatSentHistory.length) {
      state.managerChatHistoryIndex = -1;
      elements.managerChatInput.value = "";
    } else {
      elements.managerChatInput.value = state.managerChatSentHistory[state.managerChatHistoryIndex];
    }
    return;
  }
  if (event.key === "Escape") {
    if (event.isComposing || !elements.managerChatStop || elements.managerChatStop.disabled) return;
    event.preventDefault();
    elements.managerChatStop.click();
    return;
  }
  if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
  event.preventDefault();
  elements.managerChatComposer.requestSubmit();
});
elements.managerChatComposer.addEventListener("submit", (event) => {
  event.preventDefault();
  if (elements.managerChatSend.disabled) return;
  const text = String(elements.managerChatInput.value || "").trim();
  const route = managerChatSelectedRoute();
  const backendId = route.backendId;
  const model = route.model;
  const images = asArray(state.managerChatImages);
  if (!text) {
    if (images.length) showManagerChatNotice("Add a message to send with the attached images.");
    return;
  }
  if (text === "/new") {
    vscode.postMessage({ type: "managerLoopNew" });
    elements.managerChatInput.value = "";
    return;
  }
  if (!MANAGER_CHAT_BACKENDS.has(backendId) || !model) {
    showManagerChatNotice("Choose a model. This session continues on that model.");
    return;
  }
  // The echo's client id rides the send, so the polled turn that answers it is matched by id, not text.
  const clientId = managerChatNewClientId();
  const send = {
    type: "managerLoopSend",
    text,
    backendId,
    model,
    reasoning: String(elements.managerChatReasoningSelect && elements.managerChatReasoningSelect.value || ""),
    clientId,
  };
  if (images.length) send.images = images;
  vscode.postMessage(send);
  // FIFO: each send pushes; each send reply shifts the oldest. The echo shows
  // the turn at once; the poll that returns it replaces it (NF-2026-01977).
  managerChatLocalEcho(text, images.length, clientId);
  // Whether a turn was already live: a refusal of this send restores exactly that.
  state.managerChatPendingSends.push({ text, images, clientId, wasRunning: Boolean(state.managerChatRunning) });
  renderManagerChatSendQueue();
  state.managerChatSentHistory.push(text);
  if (state.managerChatSentHistory.length > 20) state.managerChatSentHistory.shift();
  state.managerChatHistoryIndex = -1;
  state.managerChatImages = [];
  renderManagerChatAttachments();
  elements.managerChatInput.value = "";
  state.managerChatDraft = "";
  persistState();
  // Optimistic Running label only. The composer stays enabled so the next
  // send can be queued; status.send_queue is what renders that queue.
  if (!state.managerChatRunning) state.managerChatRunningOptimistic = true;
  state.managerChatRunning = true;
  applyManagerChatSessionUi();
  // The send posted above at once; the poll that picks up its turn never waits for the idle timer (NF-2026-03133).
  managerChatPollWake();
  if (state.managerChatSession) scheduleManagerChatPoll();
});

// Scroll listener: show the "latest" button when scrolled away from the bottom.
if (elements.managerChatTranscript && typeof elements.managerChatTranscript.addEventListener === "function") {
  elements.managerChatTranscript.addEventListener("scroll", () => {
    const box = elements.managerChatTranscript;
    const atBottom = box.scrollHeight - box.scrollTop - (box.clientHeight || 0) < 24;
    if (elements.managerChatLatest) elements.managerChatLatest.hidden = atBottom;
  });
}

// Index of the typed "@" that waits for a picked reference; null when no pick is pending.
let managerChatPendingReferenceIndex = null;

// A real typed "@" at the start or after whitespace asks the host for one native quick pick.
// A paste, an IME composition, user@host and every other character never do.
function requestManagerChatReference(event) {
  if (!event || event.inputType !== "insertText" || event.data !== "@" || event.isComposing) return;
  const input = elements.managerChatInput;
  const value = String(input.value || "");
  const caret = input.selectionStart;
  if (!Number.isInteger(caret) || caret < 1 || value[caret - 1] !== "@") return;
  const index = caret - 1;
  if (index > 0 && !/\s/.test(value[index - 1])) return;
  managerChatPendingReferenceIndex = index; // one pending pick: a new trigger replaces the old index
  vscode.postMessage({ type: "managerChatPickReference" });
}

// The host answered: replace exactly the typed "@" with the reference and one space. A null
// reference (cancelled) keeps the text; an answer with no pending pick is ignored.
function applyManagerChatReference(reference) {
  const index = managerChatPendingReferenceIndex;
  managerChatPendingReferenceIndex = null;
  if (index === null) return;
  const input = elements.managerChatInput;
  if (typeof reference !== "string" || reference.length === 0) {
    if (typeof input.focus === "function") input.focus();
    return;
  }
  if (String(input.value || "")[index] === "@") {
    if (typeof input.setSelectionRange === "function") input.setSelectionRange(index, index + 1);
  } else if (typeof input.setSelectionRange === "function" && Number.isInteger(input.selectionEnd)) {
    input.setSelectionRange(input.selectionEnd, input.selectionEnd); // the text moved: insert at the caret
  }
  insertManagerChatPasteText(`${reference} `);
}

// Draft persistence: save the composer text on every input change.
if (elements.managerChatInput && typeof elements.managerChatInput.addEventListener === "function") {
  elements.managerChatInput.addEventListener("input", (event) => {
    state.managerChatDraft = elements.managerChatInput.value;
    // Typing ends history browsing.
    state.managerChatHistoryIndex = -1;
    persistState();
    requestManagerChatReference(event);
  });
  // Restore the draft saved by a previous webview lifecycle.
  if (state.managerChatDraft) elements.managerChatInput.value = state.managerChatDraft;
}

// The shipped markup starts the composer disabled. A sidebar must not wait
// for a dialog open before the owner can type, including during a turn.
applyManagerChatComposerState();
startManagerChatSidebar();

function closeIdentityInfoPopover() {
  if (elements.identityInfo && elements.identityInfo.open) elements.identityInfo.open = false;
}

function closeWaveMiniRoadmapPopover() {
  if (elements.waveMiniRoadmap && elements.waveMiniRoadmap.open) elements.waveMiniRoadmap.open = false;
}

elements.identityInfo.addEventListener("toggle", () => {
  if (elements.identityInfo.open) closeWaveMiniRoadmapPopover();
});

elements.waveMiniRoadmap.addEventListener("toggle", () => {
  if (elements.waveMiniRoadmap.open) {
    closeIdentityInfoPopover();
    requestWaveMiniRoadmap();
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    if (elements.identityInfo && elements.identityInfo.open) {
      elements.identityInfo.open = false;
    }
    if (elements.waveMiniRoadmap && elements.waveMiniRoadmap.open) {
      elements.waveMiniRoadmap.open = false;
    }
  }
});

elements.openOperations.addEventListener("click", () => {
  if (!elements.operationsDialog.open) elements.operationsDialog.showModal();
});

// The charts page renders on OPEN, never on snapshot arrival. Twelve panels
// over 43 days, 6,232 events and 6,511 usage records is real DOM work, and no
// 30-second dashboard refresh should pay for it while the page is shut.
function openHistoryDialog() {
  if (!elements.historyDialog) return;
  if (!elements.historyDialog.open) elements.historyDialog.showModal();
  renderHistoryPage();
}

if (elements.openHistory) elements.openHistory.addEventListener("click", openHistoryDialog);
if (elements.headerHistory) elements.headerHistory.addEventListener("click", openHistoryDialog);
// Changing the population changes WHICH series are drawn. It never changes
// which fill any survivor wears: every fill is keyed by the entity, so the
// chart does not repaint itself around whoever is left.
if (elements.historyPopulation) elements.historyPopulation.addEventListener("change", renderHistoryPage);

elements.openSettings.addEventListener("click", () => {
  elements.settingsDialog.showModal();
  elements.settingsSummary.textContent = "Loading repository feature settings";
  const hasSettingsShell = Boolean(elements.settingsList.querySelector("[data-settings-tab]"));
  if (!state.featureSettings && !hasSettingsShell) {
    renderSettingsPlaceholder("Loading repository feature settings");
  }
  if (!state.featureSettingsRequested) {
    state.featureSettingsRequested = true;
    vscode.postMessage({ type: "requestSettings" });
  }
});

// NF-2026-03156: the header spend text opens the settings on the Manager Chat
// budget row. A row that is not rendered yet takes the focus when the settings
// arrive (renderSettings consumes the flag).
function focusManagerChatBudgetRow() {
  const row = elements.settingsList && elements.settingsList.querySelector("[data-manager-chat-budget]");
  if (!row) return false;
  state.settingsFocusManagerChatBudget = false;
  if (typeof row.scrollIntoView === "function") row.scrollIntoView({ block: "nearest" });
  const input = row.querySelector("input");
  if (input && typeof input.focus === "function") input.focus();
  return true;
}

if (elements.managerChatBudget) {
  elements.managerChatBudget.addEventListener("click", () => {
    state.settingsFocusManagerChatBudget = true;
    elements.openSettings.click();
    focusManagerChatBudgetRow();
  });
}

elements.settingsList.addEventListener("change", (event) => {
  const modelInput = event.target.closest("[data-model-provider]");
  if (modelInput && state.featureSettings) {
    setSettingsPending(settingsControlIdentity(modelInput), true, modelInput.dataset.modelRevision, "model");
    modelInput.disabled = true;
    modelInput.dataset.settingsPending = "true";
    vscode.postMessage({
      type: "updateModelSetting",
      provider: modelInput.dataset.modelProvider,
      adapter: modelInput.dataset.modelAdapter || "",
      model: modelInput.dataset.modelName || "",
      enabled: Boolean(modelInput.checked),
      expectedRevision: Number(modelInput.dataset.modelRevision || 0),
    });
    return;
  }
  const languageInput = event.target.closest("[data-source-graph-language]");
  if (languageInput && state.featureSettings) {
    setSettingsPending(settingsControlIdentity(languageInput), true);
    languageInput.disabled = true;
    languageInput.dataset.settingsPending = "true";
    vscode.postMessage({
      type: "updateSourceGraphLanguage",
      language: languageInput.dataset.sourceGraphLanguage,
      enabled: Boolean(languageInput.checked),
      expectedRevision: Number(languageInput.dataset.sourceGraphRevision || 0),
    });
    return;
  }
  const advisorSelect = event.target.closest("[data-claude-advisor]");
  if (advisorSelect) {
    vscode.postMessage({ type: "updateClaudeAdvisorModel", model: String(advisorSelect.value || "") });
    return;
  }
  // NF-2026-03005: either timeout input posts BOTH current values; extension.js
  // refuses non-integers and out-of-range values itself.
  const timeoutInput = event.target.closest("[data-timeout-setting]");
  if (timeoutInput) {
    const timeoutValue = (key) => {
      const field = elements.settingsList.querySelector(`[data-timeout-setting="${key}"]`);
      return Number(field ? field.value : "");
    };
    vscode.postMessage({
      type: "updateTimeoutSettings",
      reviewer_launch_seconds: timeoutValue("reviewer_launch_seconds"),
      validation_seconds: timeoutValue("validation_seconds"),
    });
    return;
  }
  // NF-2026-03156: any Manager Chat budget input posts all three typed texts (""
  // removes a key); extension.js parses, validates and refuses on its own.
  const budgetInput = event.target.closest("[data-manager-chat-setting]");
  if (budgetInput) {
    const budgetText = (key) => {
      const field = elements.settingsList.querySelector(`[data-manager-chat-setting="${key}"]`);
      return String(field ? field.value : "").trim();
    };
    vscode.postMessage({
      type: "updateManagerChatSettings",
      session_limit_usd: budgetText("session_limit_usd"),
      day_limit_usd: budgetText("day_limit_usd"),
      rotate_at_tokens: budgetText("rotate_at_tokens"),
    });
    return;
  }
  const input = event.target.closest("[data-feature-setting]");
  if (!input || !state.featureSettings) return;
  setSettingsPending(settingsControlIdentity(input), true);
  input.disabled = true;
  input.dataset.settingsPending = "true";
  vscode.postMessage({
    type: "updateFeatureSetting",
    feature: input.dataset.featureSetting,
    enabled: Boolean(input.checked),
    expectedRevision: Number(state.featureSettings.revision || 0),
  });
});

elements.settingsList.addEventListener("click", (event) => {
  // NF-2026-02935: the Exchange server block posts only these two fixed
  // messages. extension.js validates them (`shared` must be a boolean) and writes the
  // bound repository's client.json and, when shared, this computer's; the token is
  // typed into VS Code's masked prompt, never here.
  const exchangeSave = event.target.closest("[data-exchange-save]");
  if (exchangeSave) {
    const row = exchangeSave.closest("[data-exchange-settings]");
    const urlInput = row ? row.querySelector("[data-exchange-url]") : null;
    const labelInput = row ? row.querySelector("[data-exchange-label]") : null;
    const sharedInput = row ? row.querySelector("[data-exchange-shared]") : null;
    if (urlInput && labelInput && sharedInput && !exchangeSave.disabled) {
      vscode.postMessage({
        type: "updateExchangeSettings",
        server_url: String(urlInput.value || "").trim(),
        label: String(labelInput.value || "").trim(),
        shared: sharedInput.checked === true,
      });
    }
    return;
  }
  if (event.target.closest("[data-exchange-set-token]")) {
    vscode.postMessage({ type: "exchangeSetToken" });
    return;
  }
  // NF-2026-02953: the Workspace checkout row posts one fixed message with its two
  // selects' values; extension.js validates them and writes the bound
  // repository's .aiworkhub/config/project.json.
  const checkoutSave = event.target.closest("[data-checkout-save]");
  if (checkoutSave) {
    const row = checkoutSave.closest("[data-checkout-settings]");
    const workerSelect = row ? row.querySelector("[data-checkout-worker]") : null;
    const validationSelect = row ? row.querySelector("[data-checkout-validation]") : null;
    if (workerSelect && validationSelect && !checkoutSave.disabled) {
      vscode.postMessage({
        type: "updateCheckoutSettings",
        worker_checkout: String(workerSelect.value || ""),
        validation_checkout: String(validationSelect.value || ""),
      });
    }
    return;
  }
  const familyToggle = event.target.closest("[data-model-family-toggle]");
  if (familyToggle) {
    const family = familyToggle.dataset.modelFamilyToggle || "";
    const next = familyToggle.getAttribute("aria-expanded") !== "true";
    if (!state.settingsCollapsedFamilies) state.settingsCollapsedFamilies = {};
    if (next) delete state.settingsCollapsedFamilies[family];
    else state.settingsCollapsedFamilies[family] = true;
    familyToggle.setAttribute("aria-expanded", String(next));
    familyToggle.setAttribute("aria-label", `${family === OPENCODE_FAMILY ? "OpenCode" : family} routes, ${next ? "expanded" : "collapsed"}`);
    familyToggle.textContent = next ? "▾" : "▸";
    const familyWrap = familyToggle.closest(".settings-model-family");
    const childrenWrap = familyWrap ? familyWrap.querySelector(".settings-model-family-children") : null;
    if (childrenWrap) childrenWrap.hidden = !next;
    return;
  }
  const tab = event.target.closest("[data-settings-tab]");
  if (!tab) return;
  state.settingsTab = tab.dataset.settingsTab || "features";
  for (const button of elements.settingsList.querySelectorAll("[data-settings-tab]")) {
    const active = button.dataset.settingsTab === state.settingsTab;
    button.classList.toggle("is-active", active);
    button.setAttribute("aria-pressed", String(active));
  }
  for (const panel of elements.settingsList.querySelectorAll("[data-settings-panel]")) {
    panel.hidden = panel.dataset.settingsPanel !== state.settingsTab;
  }
});

elements.kbSearch.addEventListener("input", renderKbEntries);

document.querySelectorAll("[data-close-dialog]").forEach((button) => {
  button.addEventListener("click", () => document.querySelector(`#${button.dataset.closeDialog}`).close());
});

// Restore the last-selected status filter button state (selection itself is
// restored below via vscode.getState()).
for (const item of elements.statusFilters.querySelectorAll("[data-status]")) {
  const active = item.dataset.status === state.status;
  item.classList.toggle("is-active", active);
  item.setAttribute("aria-pressed", String(active));
}
elements.sortOrder.value = state.sort;

if (state.selectedTaskId) {
  requestTaskDetail(state.selectedTaskId);
}
