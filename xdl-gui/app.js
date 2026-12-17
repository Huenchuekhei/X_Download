"use strict";

const DEFAULTS = {
  output: "/opt/X_Download/downloads",
  cookies: "/opt/X_Download/data/cookies.txt",
  cookiesSource: "file",
  cookiesBrowser: "chrome",
  proxyMode: "off",
  proxyAddr: "socks5h://127.0.0.1:7890",
  limit: 0,
  concurrency: 2,
  mediaOnly: true,
  maxRetries: 3,
  autoRetry: false,
  incremental: true,
  stopAfterSkips: 20,
  mediaType: "all",
  durationFilterEnabled: false,
  maxVideoDuration: 60,
  layout: "per-user",
  cloudSyncEnabled: false,
  cloudSyncDeleteLocal: true,
  cloudSyncTarget: "gdrive:X_Download",
  cloudSyncProfile: "balanced",
  diskReserveGb: 3,
  diskReservePercent: 10,
};

const MEDIA_PAGE_SIZE = 240;
const MAX_LOCAL_LOGS = 2000;
const RING_C_SM = 2 * Math.PI * 14; // 87.9646
const RING_C_LG = 2 * Math.PI * 36; // 226.1947

const CLOUD_FAIL_REASONS = {
  rate_limit: { label: "Google 限流", hint: "Google Drive API 触发限流，建议重试或配置个人专属 OAuth Client ID" },
  quota: { label: "空间不足", hint: "Google Drive 空间已满，请释放云盘配额后重试" },
  auth: { label: "授权失效", hint: "Google Drive OAuth 凭据失效，请重新运行 setup_gdrive.sh 授权" },
  network: { label: "网络超时", hint: "服务器至 Google 网络连接中断或超时，重试通常可恢复" },
  not_found: { label: "路径不存在", hint: "本地文件或云端目标目录不存在" },
  other: { label: "同步失败", hint: "点击查看详情或重试" },
};

const REASONS = {
  timeout: { label: "连接超时", hint: "CDN 响应超时，重试通常能成功", retryable: true },
  network: { label: "网络中断", hint: "网络异常，检查连通性后重试", retryable: true },
  forbidden: { label: "权限受限", hint: "账号受年龄或隐私限制，需更新 Cookie", retryable: true },
  notfound: { label: "文件已删除", hint: "源文件已不存在，重试无效", retryable: false },
  disk_full: { label: "磁盘空间不足", hint: "本地磁盘空间不足，云盘同步释放空间后可重试（不消耗重试次数）", retryable: true },
  account_suspended: { label: "账号已停用", hint: "该 X 账号已被停用，重试无效", retryable: false },
  account_not_found: { label: "账号不存在或不可见", hint: "该 X 账号不存在或已注销改名，重试无效", retryable: false },
  config_error: { label: "本地配置错误", hint: "Cookie 文件缺失或本地路径配置异常，请检查设置后重试", retryable: true },
};

const STATUS_LABEL = {
  waiting: "等待中",
  active: "下载中",
  done: "已完成",
  failed: "失败",
  paused: "已暂停",
  paused_disk_full: "磁盘暂停",
};

const LOG_LVL_LABEL = {
  cmd: "CMD",
  ok: "成功",
  skip: "跳过",
  warn: "警告",
  error: "错误",
  info: "信息",
};

const SORT_TIME_BADGE = {
  created: "按创建时间",
  modified: "按修改时间",
  tweet: "按推文时间",
  size: "按创建时间",
};

const ICON_TWEET = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M14 4h6v6"/><path d="M20 4l-8.5 8.5"/><path d="M18 14v4a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4"/></svg>';
const ICON_LOGS = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>';
const ICON_ZIP = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>';
const ICON_DRIVE = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l7 12-3.5 6h-7L5 15 12 3z"/><path d="M5 15h14"/></svg>';
const ICON_TRASH = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>';
const ICON_FOLDER = '<svg class="folder-icon-svg" viewBox="0 0 24 24" width="22" height="22" aria-hidden="true"><path d="M3 6a2 2 0 0 1 2-2h4.2l2 2H19a2 2 0 0 1 2 2v1H3V6z" fill="#0b57d0" opacity="0.82"/><rect x="3" y="8" width="18" height="11" rx="2" fill="#448aff" opacity="0.92"/></svg>';
const ICON_VIDEO_PLACEHOLDER = '<svg viewBox="0 0 24 24" width="28" height="28" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2"/><polygon points="10 9.5 16 12 10 14.5 10 9.5" fill="currentColor" stroke="none"/></svg>';
const ICON_IMAGE_PLACEHOLDER = '<svg viewBox="0 0 24 24" width="28" height="28" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/></svg>';
const ICON_COPY = '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>';
const ICON_CHECK = '<polyline points="20 6 9 17 4 12"/>';

const state = {
  nav: "home", // home | videos | downloads | settings
  theme: document.documentElement.dataset.theme === "dark" ? "dark" : "light",

  // Home (Folders & Drill-Down)
  folders: [],
  foldersLoaded: false,
  foldersLoading: false,
  homeSortBy: "updated",
  homeSortDir: "desc",
  homeViewMode: "grid",
  homeSearch: "",
  activeFolder: null,
  folderRows: [],
  folderTotal: 0,
  folderHasMore: false,
  folderLoading: false,
  folderKind: "all",
  folderDateRange: "all",
  folderSortBy: "created",
  folderSortDir: "desc",
  folderSearch: "",

  // Videos View
  videosRows: [],
  videosTotal: 0,
  videosHasMore: false,
  videosLoaded: false,
  videosLoading: false,
  videosSortBy: "created",
  videosSortDir: "desc",
  videosDateRange: "all",
  videosUser: "",
  videosStorage: "all",
  videosViewMode: "grid",
  videosSearch: "",

  // Downloads & Settings
  inputMode: "accounts",
  queue: [],
  filter: "all",
  search: "",
  selected: new Set(),
  running: false,
  paused: false,
  diskPaused: false,
  diskPauseReason: "",
  busy: false,
  elapsedBase: 0,
  round: 1,
  roundSummary: null,
  settings: { ...DEFAULTS },
  env: {},
  workerNodes: null,
  sortKey: null,
  sortDir: 1,
  view: "accounts", // accounts | logs | failed
  failures: [],
  failedFilter: "all",
  failedSearch: "",
  failedSelected: new Set(),
  failedSortKey: null,
  failedSortDir: 1,
  failedSource: "download", // download | cloud
  cloudFailedFilter: "all",
  cloudFailedSearch: "",
  logs: [],
  logSeq: 0,
  logLevel: "all",
  logUser: "",
  logSearch: "",
  logUnread: false,
  cmdHistory: [],
  cmdHistIdx: -1,
  cmdDraft: "",
};

const $ = (id) => document.getElementById(id);

const els = {
  globalSearch: $("global-search"),
  btnGlobalSearchClear: $("btn-global-search-clear"),
  quickForm: $("quick-form"),
  cmdInput: $("cmd-input"),
  pasteInput: $("paste-input"),
  parseStats: $("parse-stats"),
  queueList: $("queue-list"),
  queueEmpty: $("queue-empty"),
  queueCount: $("queue-count"),
  search: $("queue-search"),
  selectAll: $("select-all"),
  btnStart: $("btn-start"),
  btnStartLabel: $("btn-start-label"),
  btnStopRun: $("btn-stop-run"),
  btnDeleteSelected: $("btn-delete-selected"),
  overallFill: $("overall-fill"),
  overallPct: $("overall-pct"),
  sbStats: $("sb-stats"),
  sbFilter: $("sb-filter"),
  sbTime: $("sb-time"),
  sbNote: $("sb-note"),
  toasts: $("toasts"),
  fileInput: $("file-input"),
  cookiesUploadInput: $("cookies-upload-input"),
  setOutput: $("set-output"),
  setCookies: $("set-cookies"),
  setCookiesBrowser: $("set-cookies-browser"),
  setProxyMode: $("set-proxy-mode"),
  setProxyAddr: $("set-proxy-addr"),
  setLimit: $("set-limit"),
  setConcurrency: $("set-concurrency"),
  setMediaOnly: $("set-media-only"),
  setIncremental: $("set-incremental"),
  setStopAfterSkips: $("set-stop-after-skips"),
  setMaxRetries: $("set-max-retries"),
  setDiskReserveGb: $("set-disk-reserve-gb"),
  setDiskReservePct: $("set-disk-reserve-pct"),
  setAutoRetry: $("set-auto-retry"),
  setDurationEnabled: $("set-duration-enabled"),
  durMin: $("dur-min"),
  durSec: $("dur-sec"),
  durSlider: $("dur-slider"),
  durTotalBadge: $("dur-total-badge"),
  durationControls: $("duration-controls"),
  filterPanel: $("filter-panel"),
  filterStatusTag: $("filter-status-tag"),
  filterRuleSummary: $("filter-rule-summary"),
  setCloudEnabled: $("set-cloud-enabled"),
  setCloudDeleteLocal: $("set-cloud-delete-local"),
  setCloudTarget: $("set-cloud-target"),
  cloudStatusTag: $("cloud-status-tag"),
  cloudSetupGuide: $("cloud-setup-guide"),
  cloudSyncSummary: $("cloud-sync-summary"),
  cmdPreview: $("cmd-preview-text"),
  closeModal: $("close-modal"),
  trafficModal: $("traffic-modal"),
  mediaModal: $("media-modal"),
  trashModal: $("trash-modal"),
  drawer: $("drawer"),
  drawerBackdrop: $("drawer-backdrop"),
  drawerTitle: $("drawer-title"),
  drawerBody: $("drawer-body"),
  logTerminal: $("log-terminal"),
  logEmpty: $("log-empty"),
  logUserFilter: $("log-user-filter"),
  logSearch: $("log-search"),
  logAutoscroll: $("log-autoscroll"),
  logCounter: $("log-counter"),
  failedList: $("failed-list"),
  failedEmpty: $("failed-empty"),
  failedCount: $("failed-count"),
  failedSearch: $("failed-search"),
  failedSelectAll: $("failed-select-all"),
  btnFailedRetry: $("btn-failed-retry"),
  btnFailedRetryLabel: $("btn-failed-retry-label"),
  btnFailedRetrySelected: $("btn-failed-retry-selected"),
  btnFailedDiscard: $("btn-failed-discard"),
  roundbar: $("roundbar"),
  rbTitle: $("rb-title"),
  rbDetail: $("rb-detail"),
  btnRoundRetry: $("btn-round-retry"),
  btnRoundRetryLabel: $("btn-round-retry-label"),
};

let pollTimer = null;
let pollBusy = false;
let envTimer = null;
let drawerId = null;
let drawerMode = "none"; // none | account | failure | cloud-sync
let drawerHistory = null;
let drawerHistoryOpen = false;
let currentMediaPreview = null;
let pendingTrashRow = null;
let dragId = null;
let quitReturnFocus = null;
let trafficReturnFocus = null;
let mediaReturnFocus = null;
let trashReturnFocus = null;
let drawerReturnFocus = null;

/* ---------- Theme Management ---------- */

function applyTheme(theme) {
  const next = theme === "dark" ? "dark" : "light";
  state.theme = next;
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem("xdl_theme", next); } catch {}
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", next === "dark" ? "#131416" : "#f8fafd");
  const btn = $("btn-theme-toggle");
  if (btn) {
    btn.title = next === "dark" ? "切换到浅色主题" : "切换到深色主题";
    btn.setAttribute("aria-label", btn.title);
  }
}

/* ---------- API Helpers ---------- */

async function api(path, body) {
  const response = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    credentials: "same-origin",
    headers: body === undefined ? {} : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data = null;
  try { data = await response.json(); } catch {}
  if (response.status === 401) {
    stopPolling();
    if (envTimer) { clearTimeout(envTimer); envTimer = null; }
    if (!window.location.pathname.startsWith("/login")) {
      window.location.replace("/login?expired=1");
    }
    throw new Error((data && data.error) || "登录状态已失效，请重新登录");
  }
  if (!response.ok || (data && data.ok === false)) {
    throw new Error((data && data.error) || `请求失败 (${response.status})`);
  }
  return data;
}

async function postState(path, body) {
  try {
    const data = await api(path, body || {});
    if (data && data.state) applyServerState(data.state);
    return data;
  } catch (error) {
    toast(error.message || "操作失败", "bad");
    return null;
  }
}

function stopPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = null;
}

function startPolling() {
  if (pollTimer) return;
  pollTimer = setInterval(refreshFromServer, 800);
  refreshFromServer();
}

async function refreshFromServer() {
  if (pollBusy) return;
  pollBusy = true;
  try {
    const prevStoreMedia = Number(state.env?.store?.media || 0);
    const wasThumbBackfilling = Boolean(state.env?.thumbs?.backfilling);
    const data = await api("/api/state");
    const wasSyncing = Boolean(state.env?.cloudSync?.syncing);
    const wasRunning = state.running;
    applyServerState(data);
    if (data && (data.logSeq > state.logSeq || (state.nav === "downloads" && state.view === "logs"))) {
      await fetchLogs();
    }
    const nowSyncing = Boolean(data?.env?.cloudSync?.syncing);
    const nowThumbBackfilling = Boolean(data?.env?.thumbs?.backfilling);
    const nowStoreMedia = Number(data?.env?.store?.media || 0);
    if (
      (wasSyncing && !nowSyncing)
      || (wasThumbBackfilling && !nowThumbBackfilling)
      || (wasRunning && !data.running)
      || nowStoreMedia !== prevStoreMedia
    ) {
      refreshActiveMediaViews();
    }
    if (wasSyncing && !nowSyncing) {
      const last = data?.env?.cloudSync?.lastSync;
      if (last && last.status === "ok") toast(last.summary || "Google Drive 同步已完成", "ok");
      else if (last && last.status === "partial") toast(last.summary || "Google Drive 部分文件同步失败，请查看失败明细", "warn");
      else if (last && last.status === "cancelled") toast(last.summary || "已停止 Google Drive 同步", "warn");
      else if (last && last.status === "error") toast(last.summary || last.error || "Google Drive 同步失败", "bad");
    }
    if (wasThumbBackfilling && !nowThumbBackfilling) {
      toast("本地微缩略图缓存已补全", "ok");
    }
  } catch {
    stopPolling();
  } finally {
    pollBusy = false;
  }
}

function refreshActiveMediaViews() {
  loadFolders(true);
  if (state.activeFolder) loadFolderMedia(true);
  if (state.nav === "videos" || state.videosLoaded) loadVideos(true);
}

function scheduleEnvRefresh() {
  const ready = Boolean(state.env && state.env.store && state.env.store.ready);
  const syncing = Boolean(state.env && state.env.cloudSync && state.env.cloudSync.syncing);
  if (ready && !syncing) {
    if (envTimer) { clearTimeout(envTimer); envTimer = null; }
    return;
  }
  if (envTimer) return;
  envTimer = setTimeout(async () => {
    envTimer = null;
    try {
      const data = await api("/api/state");
      if (data) applyServerState(data);
    } catch {
      scheduleEnvRefresh();
    }
  }, 1500);
}

function applyServerState(data) {
  if (!data) return;
  const prevLogSeq = state.logSeq;
  state.queue = Array.isArray(data.queue) ? data.queue : [];
  state.failures = Array.isArray(data.failures) ? data.failures : [];
  state.round = Number(data.round) || 1;
  state.running = Boolean(data.running) && !data.paused && !data.diskPaused;
  state.paused = Boolean(data.paused);
  state.diskPaused = Boolean(data.diskPaused);
  state.diskPauseReason = String(data.diskPauseReason || "");
  state.busy = Boolean(data.busy);
  state.roundSummary = data.roundSummary || null;
  state.elapsedBase = Number(data.elapsedMs) || 0;
  state.env = data.env || {};
  state.workerNodes = data.workerNodes || null;

  document.body.classList.toggle("is-cloud", Boolean(state.env.cloudMode));
  const authEnabled = Boolean(state.env.auth && state.env.auth.enabled);
  document.body.classList.toggle("is-auth", authEnabled);
  if (authEnabled && state.env.auth.username) {
    if ($("auth-username-text")) $("auth-username-text").textContent = state.env.auth.username;
    if ($("auth-panel-user")) $("auth-panel-user").textContent = state.env.auth.username;
    if ($("auth-new-user")) $("auth-new-user").placeholder = `当前：${state.env.auth.username}（留空不变）`;
  }
  if (Array.isArray(data.cmdHistory)) state.cmdHistory = data.cmdHistory;
  if (data.settings) {
    state.settings = { ...DEFAULTS, ...data.settings };
    syncSettingsInputs();
  }

  state.selected = new Set([...state.selected].filter((id) => state.queue.some((item) => !item.centralQueue && item.id === id)));
  state.failedSelected = new Set(
    [...state.failedSelected].filter((id) => state.failures.some((f) => f.id === id && f.status !== "done"))
  );

  render();
  renderEnvChips();
  renderDiskBackpressureUI();
  renderWorkerNodesUI();
  renderCloudSyncUI();
  renderTrafficRing(state.env.traffic);
  renderSidebarStorage();
  renderClock();
  scheduleEnvRefresh();
  if (drawerMode === "cloud-sync" && !els.drawer.classList.contains("hidden")) {
    refreshCloudSyncDrawer();
  }

  if (Number(data.logSeq) > prevLogSeq && !(state.nav === "downloads" && state.view === "logs")) {
    state.logUnread = true;
  }
  if (Number(data.logSeq) > state.logSeq) fetchLogs();

  const syncing = Boolean(state.env?.cloudSync?.syncing);
  const thumbBackfilling = Boolean(state.env?.thumbs?.backfilling);
  if (data.running || data.busy || data.diskPaused || syncing || thumbBackfilling || (data.paused && data.activeCount > 0)) startPolling();
  else stopPolling();
}

/* ---------- Formatting & Helpers ---------- */

function escapeHtml(text) {
  return String(text == null ? "" : text)
    .replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
}

function clampInt(value, min, max, fallback) {
  if (!Number.isFinite(value)) return fallback;
  return Math.min(max, Math.max(min, Math.round(value)));
}

function formatDuration(seconds) {
  const secs = Math.max(0, Math.round(Number(seconds) || 0));
  if (secs <= 0) return "不限";
  if (secs < 3600) {
    const m = Math.floor(secs / 60);
    const s = secs % 60;
    return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }
  const h = Math.floor(secs / 3600);
  const m = Math.floor((secs % 3600) / 60);
  const s = secs % 60;
  return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function formatDurationMs(ms) {
  const val = Number(ms) || 0;
  if (val <= 0) return "";
  return formatDuration(Math.round(val / 1000));
}

function effectiveMaxDuration(settings = state.settings) {
  if (settings.mediaType === "images" || !settings.durationFilterEnabled) return 0;
  return clampInt(Number(settings.maxVideoDuration), 5, 7200, 60);
}

function describeFilter(settings = state.settings) {
  const kind = settings.mediaType || "all";
  const maxDur = effectiveMaxDuration(settings);
  if (kind === "images") return "仅图片";
  if (kind === "videos" && maxDur > 0) return `仅视频 · ≤ ${formatDuration(maxDur)}`;
  if (kind === "videos") return "仅视频";
  if (maxDur > 0) return `视频 ≤ ${formatDuration(maxDur)}`;
  return "";
}

function formatBytes(bytes) {
  const value = Number(bytes) || 0;
  if (value <= 0) return "0 B";
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`;
  return `${(value / 1024 / 1024 / 1024).toFixed(2)} GB`;
}

function formatSpeed(bps) {
  const value = Number(bps) || 0;
  if (value <= 0) return "—";
  return `${formatBytes(value)}/s`;
}

function formatEta(sec) {
  if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return "计算中";
  const s = Math.max(0, Math.round(Number(sec)));
  if (s < 60) return `${s}秒`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  if (m < 60) return `${m}分${String(rem).padStart(2, "0")}秒`;
  const h = Math.floor(m / 60);
  return `${h}小时${String(m % 60).padStart(2, "0")}分`;
}

function formatWhen(stamp) {
  if (!stamp) return "—";
  return String(stamp).replace("T", " ").slice(0, 16);
}

function shortWhen(stamp) {
  const text = formatWhen(stamp);
  return text === "—" ? "—" : text.slice(5);
}

function isVideoRow(row) {
  if (!row) return false;
  if (String(row.mimeType || "").startsWith("video/")) return true;
  return /\.(mp4|webm|m4v|mov)$/i.test(String(row.filename || ""));
}

function mediaStreamUrl(row) {
  if (!row) return "";
  if (row.streamUrl) return row.streamUrl;
  if (row.key) return `/api/media/file?key=${encodeURIComponent(row.key)}`;
  return `/api/media/file?user=${encodeURIComponent(row.username || "")}&filename=${encodeURIComponent(row.filename || "")}`;
}

function mediaDownloadUrl(row) {
  if (!row) return "";
  if (row.downloadUrl) return row.downloadUrl;
  if (row.key) return `/api/media/file?key=${encodeURIComponent(row.key)}&download=1`;
  return `/api/media/file?user=${encodeURIComponent(row.username || "")}&filename=${encodeURIComponent(row.filename || "")}&download=1`;
}

function rowTimestamp(row, sortBy) {
  if (!row) return "";
  if (sortBy === "modified") return row.modifiedAt || row.downloadedAt || "";
  if (sortBy === "tweet") return row.tweetAt || row.downloadedAt || "";
  return row.createdAt || row.downloadedAt || "";
}

function findMediaRowByKeyOrFile(key, user, filename) {
  const pools = [state.folderRows, state.videosRows];
  for (const list of pools) {
    const found = list.find((r) => (key && r.key === key) || (r.username === user && r.filename === filename));
    if (found) return found;
  }
  return null;
}

/* ---------- Navigation & Global Search ---------- */

const mqTablet = window.matchMedia("(min-width: 640px) and (max-width: 1023px)");

function syncOverlayScrollLock() {
  const overlays = [els.mediaModal, els.trafficModal, els.trashModal, els.closeModal, els.drawer];
  const anyOpen = overlays.some((el) => el && !el.classList.contains("hidden"))
    || document.body.classList.contains("sidebar-open");
  document.body.classList.toggle("modal-open", anyOpen);
}

function syncSidebarInert() {
  const sidebar = $("app-sidebar");
  if (!sidebar) return;
  sidebar.inert = mqTablet.matches && !document.body.classList.contains("sidebar-open");
}

function openSidebarDrawer() {
  if (!mqTablet.matches) return;
  document.body.classList.add("sidebar-open");
  $("sidebar-backdrop")?.classList.remove("hidden");
  $("btn-sidebar-toggle")?.setAttribute("aria-expanded", "true");
  syncSidebarInert();
  syncOverlayScrollLock();
  $("btn-sidebar-close")?.focus();
}

function closeSidebarDrawer() {
  const wasOpen = document.body.classList.contains("sidebar-open");
  document.body.classList.remove("sidebar-open");
  $("sidebar-backdrop")?.classList.add("hidden");
  $("btn-sidebar-toggle")?.setAttribute("aria-expanded", "false");
  syncSidebarInert();
  syncOverlayScrollLock();
  if (wasOpen && mqTablet.matches) $("btn-sidebar-toggle")?.focus();
}

function syncGlobalSearchForContext() {
  if (!els.globalSearch) return;
  let val = "";
  let placeholder = "在云盘中搜索博主、视频或任务 ( / )";
  if (state.nav === "home") {
    if (state.activeFolder) {
      val = state.folderSearch;
      placeholder = `在 @${state.activeFolder} 中搜索文件 ( / )`;
    } else {
      val = state.homeSearch;
      placeholder = "搜索博主文件夹 @username ( / )";
    }
  } else if (state.nav === "videos") {
    val = state.videosSearch;
    placeholder = "搜索视频文件名或 @博主 ( / )";
  } else if (state.nav === "downloads") {
    if (state.view === "logs") {
      val = state.logSearch;
      placeholder = "搜索实时日志关键字 ( / )";
    } else if (state.view === "failed") {
      val = state.failedSearch;
      placeholder = "搜索失败队列文件 ( / )";
    } else {
      val = state.search;
      placeholder = "搜索下载队列博主 ( / )";
    }
  } else {
    placeholder = "搜索设置或按 / 快速搜索 ( / )";
  }
  els.globalSearch.value = val;
  els.globalSearch.placeholder = placeholder;
  els.btnGlobalSearchClear?.classList.toggle("hidden", !val);
}

function setNav(nav) {
  const target = ["home", "videos", "downloads", "settings"].includes(nav) ? nav : "home";
  state.nav = target;
  document.body.dataset.nav = target;
  document.body.dataset.mobileTab = target;

  ["home", "videos", "downloads", "settings"].forEach((k) => {
    $(`section-${k}`)?.classList.toggle("hidden", k !== target);
  });

  document.querySelectorAll(".nav-pill[data-nav]").forEach((btn) => {
    const active = btn.dataset.nav === target;
    btn.classList.toggle("active", active);
    if (active) btn.setAttribute("aria-current", "page");
    else btn.removeAttribute("aria-current");
  });

  document.querySelectorAll(".mob-btn[data-nav]").forEach((btn) => {
    const active = btn.dataset.nav === target;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-pressed", String(active));
  });

  closeSidebarDrawer();
  syncGlobalSearchForContext();

  if (target === "home") {
    if (!state.foldersLoaded) loadFolders(true);
    if (state.activeFolder) loadFolderMedia(true);
  } else if (target === "videos") {
    if (!state.videosLoaded) loadVideos(true);
  } else if (target === "downloads") {
    if (state.view === "logs") {
      state.logUnread = false;
      fetchLogs().then(renderLogs);
    }
    render();
  }
}

function updateNavBadges() {
  const homeBadge = $("nav-badge-home");
  if (homeBadge) homeBadge.textContent = String(state.folders.length || 0);

  const videosTotal = Number(state.videosTotal || state.env?.store?.videos || 0);
  const videosBadge = $("nav-badge-videos");
  if (videosBadge) videosBadge.textContent = String(videosTotal);

  const mobVideosBadge = $("mob-videos-badge");
  if (mobVideosBadge) {
    mobVideosBadge.textContent = videosTotal > 999 ? "999+" : String(videosTotal);
    mobVideosBadge.classList.toggle("hidden", videosTotal === 0);
  }

  const dlBadge = $("nav-badge-downloads");
  if (dlBadge) dlBadge.textContent = String(state.queue.length);

  const qBadge = $("mob-queue-badge");
  if (qBadge) {
    qBadge.textContent = String(state.queue.length);
    qBadge.classList.toggle("hidden", state.queue.length === 0);
  }

  const hasFilterOrCloud = Boolean(describeFilter(state.settings)) || Boolean(state.settings.cloudSyncEnabled);
  $("nav-badge-settings")?.classList.toggle("hidden", !hasFilterOrCloud);
  $("mob-filter-dot")?.classList.toggle("hidden", !hasFilterOrCloud);
}

/* ---------- Flexus Server Traffic Ring & Calibration Modal ---------- */

function renderTrafficRing(trafficData) {
  const t = trafficData || {};
  const quotaGb = Number(t.quotaGb ?? state.settings.trafficQuotaGb) || 1024;
  const quotaBytes = Number(t.quotaBytes) || quotaGb * 1024 * 1024 * 1024;
  const usedBytes = Number(t.usedBytes) || 0;
  const pct = Number.isFinite(Number(t.percent))
    ? Number(t.percent)
    : (quotaBytes > 0 ? Math.round((usedBytes * 1000) / quotaBytes) / 10 : 0);
  const clamped = Math.max(0, Math.min(100, pct));
  const level = pct >= 90 ? "bad" : pct >= 70 ? "warn" : "ok";

  const smArc = $("traffic-ring-arc");
  if (smArc) {
    smArc.style.strokeDashoffset = String(RING_C_SM * (1 - clamped / 100));
    smArc.dataset.level = level;
  }
  const smPct = $("traffic-ring-pct");
  if (smPct) smPct.textContent = `${Math.round(pct)}%`;

  const lgArc = $("traffic-modal-arc");
  if (lgArc) {
    lgArc.style.strokeDashoffset = String(RING_C_LG * (1 - clamped / 100));
    lgArc.dataset.level = level;
  }
  const lgPct = $("traffic-modal-pct");
  if (lgPct) lgPct.textContent = `${pct.toFixed(1)}%`;

  const usageText = `${formatBytes(usedBytes)} / ${quotaGb} GB (${pct.toFixed(1)}%)`;
  const periodText = t.periodStart && t.nextReset ? `${t.periodStart} ~ ${t.nextReset}` : "当前自然月周期";
  if ($("traffic-modal-usage")) $("traffic-modal-usage").textContent = usageText;
  if ($("traffic-modal-period")) $("traffic-modal-period").textContent = `计费周期：${periodText}`;
  if ($("traffic-modal-source")) {
    $("traffic-modal-source").textContent = t.source === "proc_net_dev"
      ? `采集源：Linux 网卡实时采集${t.iface ? ` (${t.iface})` : ""}`
      : "采集源：代理流量统计";
  }
  if ($("traffic-modal-tx")) $("traffic-modal-tx").textContent = formatBytes(t.txBytes);
  if ($("traffic-modal-rx")) $("traffic-modal-rx").textContent = formatBytes(t.rxBytes);
  if ($("traffic-modal-stream")) $("traffic-modal-stream").textContent = formatBytes(t.appStreamBytes);

  if ($("settings-traffic-summary")) $("settings-traffic-summary").textContent = usageText;
  if ($("settings-traffic-period")) $("settings-traffic-period").textContent = `周期：${periodText}`;
}

async function openTrafficModal() {
  if (els.trafficModal?.classList.contains("hidden")) trafficReturnFocus = document.activeElement;
  let t = state.env?.traffic || {};
  try {
    const res = await api("/api/traffic");
    if (res && res.traffic) {
      t = res.traffic;
      if (!state.env) state.env = {};
      state.env.traffic = t;
    }
  } catch {}
  renderTrafficRing(t);
  if ($("traffic-quota-gb")) $("traffic-quota-gb").value = String(t.quotaGb ?? state.settings.trafficQuotaGb ?? 1024);
  if ($("traffic-calibrated-gb")) $("traffic-calibrated-gb").value = "";
  if ($("traffic-direction")) $("traffic-direction").value = t.direction || state.settings.trafficDirection || "outbound";
  if ($("traffic-reset-day")) $("traffic-reset-day").value = String(t.resetDay ?? state.settings.trafficResetDay ?? 1);
  els.trafficModal?.classList.remove("hidden");
  syncOverlayScrollLock();
  $("traffic-modal-close")?.focus();
}

function closeTrafficModal() {
  const wasOpen = !els.trafficModal?.classList.contains("hidden");
  const ret = trafficReturnFocus;
  trafficReturnFocus = null;
  els.trafficModal?.classList.add("hidden");
  syncOverlayScrollLock();
  if (wasOpen) restoreFocus(ret);
}

/* ---------- Sidebar Storage & Cloud Refresh ---------- */

function renderSidebarStorage() {
  const cs = state.env?.cloudSync || {};
  const quota = cs.quota || {};
  const total = Number(quota.total ?? quota.limit) || 0;
  const used = Number(quota.used ?? quota.usage ?? cs.verifiedBytes) || 0;
  const driveFill = $("sidebar-drive-fill");
  const driveLabel = $("sidebar-drive-label");
  const driveLink = $("sidebar-drive-link");

  if (driveLink) {
    const url = String(cs.folderUrl || "");
    driveLink.classList.toggle("hidden", !url);
    if (url) driveLink.href = url;
  }
  if (driveFill && driveLabel) {
    if (total > 0) {
      const pct = Math.min(100, Math.round((used / total) * 100));
      driveFill.style.width = `${pct}%`;
      driveLabel.textContent = `${formatBytes(used)} / ${formatBytes(total)}`;
    } else if (Number(cs.verifiedCount || 0) > 0 || Number(cs.verifiedBytes || 0) > 0) {
      driveFill.style.width = "18%";
      driveLabel.textContent = `已同步 ${cs.verifiedCount || 0} 项 · ${formatBytes(cs.verifiedBytes || 0)}`;
    } else if (cs.targetConfigured) {
      driveFill.style.width = "0%";
      driveLabel.textContent = "已连接，点击刷新核对配额";
    } else {
      driveFill.style.width = "0%";
      driveLabel.textContent = "Google Drive 未授权";
    }
  }

  const st = state.env?.storage || {};
  const diskFill = $("sidebar-disk-fill");
  const diskLabel = $("sidebar-disk-label");
  if (diskFill && diskLabel) {
    if (st.totalBytes > 0) {
      const pct = Math.min(100, Math.round(((st.totalBytes - st.freeBytes) / st.totalBytes) * 100));
      diskFill.style.width = `${pct}%`;
      diskLabel.textContent = `余 ${formatBytes(st.freeBytes)} / ${formatBytes(st.totalBytes)}`;
    } else {
      diskFill.style.width = "0%";
      diskLabel.textContent = "—";
    }
  }
}

async function triggerCloudRefresh() {
  const btns = ["btn-sidebar-refresh-cloud", "btn-top-sync-refresh", "btn-home-refresh", "btn-videos-refresh"]
    .map((id) => $(id))
    .filter(Boolean);
  btns.forEach((b) => { b.disabled = true; });
  try {
    let res = null;
    try {
      res = await api("/api/cloud-sync/refresh", {});
    } catch (err) {
      if (String(err.message || "").includes("404")) {
        res = await api("/api/cloud-sync/run", {});
      } else {
        throw err;
      }
    }
    if (res && res.state) applyServerState(res.state);
    startPolling();
    toast("正在刷新 Google Drive 云端索引与配额…", "ok");
    await refreshActiveMediaViews();
  } catch (error) {
    toast(error.message || "刷新云盘失败", "bad");
  } finally {
    btns.forEach((b) => { b.disabled = false; });
  }
}

/* ---------- Shared Media Card & List Rendering ---------- */

function mediaCardHtml(row, sortBy = "created") {
  const user = row.username || "";
  const filename = row.filename || "";
  const tweetId = row.tweetId || "";
  const key = row.key || "";
  const isVideo = isVideoRow(row);
  const localOk = Boolean(row.localExists);
  const cloudUrl = row.cloudUrl || "";
  const cloudFileId = row.cloudFileId || "";
  const thumbUrl = row.thumbUrl || "";
  const durStr = isVideo ? formatDurationMs(row.durationMs) : "";
  const activeTime = shortWhen(rowTimestamp(row, sortBy));

  let mediaHtml = "";
  if (thumbUrl) {
    mediaHtml = `<img src="${escapeHtml(thumbUrl)}" alt="${escapeHtml(filename)}" loading="lazy" decoding="async">`;
  } else if (localOk && !isVideo) {
    mediaHtml = `<img src="${escapeHtml(mediaStreamUrl(row))}" alt="${escapeHtml(filename)}" loading="lazy" decoding="async">`;
  } else {
    mediaHtml = `<div class="mcard-placeholder">${isVideo ? ICON_VIDEO_PLACEHOLDER : ICON_IMAGE_PLACEHOLDER}<span>${isVideo ? "视频" : "图片"}</span></div>`;
  }

  const playOverlay = isVideo
    ? '<span class="mcard-play-overlay" aria-hidden="true"><svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor"><polygon points="8 5 19 12 8 19 8 5"/></svg></span>'
    : "";
  const storageBadge = localOk
    ? '<span class="mcard-badge is-local">本地</span>'
    : (cloudFileId || cloudUrl ? '<span class="mcard-badge is-cloud">云端</span>' : "");
  const durationBadge = durStr ? `<span class="mcard-duration">${escapeHtml(durStr)}</span>` : "";

  return `<article class="mcard" data-key="${escapeHtml(key)}" data-user="${escapeHtml(user)}" data-file="${escapeHtml(filename)}">
    <button class="mcard-thumb" data-mact="play" type="button" aria-label="${isVideo ? "播放" : "预览"} ${escapeHtml(filename)}">
      ${mediaHtml}
      ${playOverlay}
      ${storageBadge}
      ${durationBadge}
    </button>
    <div class="mcard-body">
      <div class="mcard-top-row">
        <button class="mcard-user" data-mact="open-folder" type="button" title="打开 @${escapeHtml(user)} 文件夹">@${escapeHtml(user)}</button>
        <span class="mono">${formatBytes(row.size)}</span>
      </div>
      <div class="mcard-name" title="${escapeHtml(filename)}">${escapeHtml(filename)}</div>
      <div class="mcard-meta">
        <span>${escapeHtml(activeTime)}</span>
        <span>${isVideo ? "视频" : "图片"}</span>
      </div>
      <div class="mcard-foot">
        <button class="linkbtn" data-mact="play" type="button">${isVideo ? "播放" : "预览"}</button>
        <div class="mcard-foot-icons">
          ${tweetId ? `<button class="iconbtn" data-mact="tweet" type="button" title="打开原推文" aria-label="打开原推文">${ICON_TWEET}</button>` : ""}
          ${cloudUrl ? `<a class="iconbtn" href="${escapeHtml(cloudUrl)}" target="_blank" rel="noopener noreferrer" title="在 Google Drive 打开" aria-label="在 Google Drive 打开">${ICON_DRIVE}</a>` : ""}
          ${cloudFileId ? `<button class="iconbtn danger" data-mact="trash" type="button" title="移入 Drive 回收站" aria-label="移入 Drive 回收站 ${escapeHtml(filename)}">${ICON_TRASH}</button>` : ""}
        </div>
      </div>
    </div>
  </article>`;
}

function mediaListRowHtml(row) {
  const user = row.username || "";
  const filename = row.filename || "";
  const tweetId = row.tweetId || "";
  const key = row.key || "";
  const isVideo = isVideoRow(row);
  const localOk = Boolean(row.localExists);
  const cloudUrl = row.cloudUrl || "";
  const cloudFileId = row.cloudFileId || "";
  const thumbUrl = row.thumbUrl || "";
  const sourceLabel = localOk && cloudFileId ? "本地+云端" : (localOk ? "本地" : (cloudFileId || cloudUrl ? "云端" : "归档"));

  const thumbInner = thumbUrl
    ? `<img src="${escapeHtml(thumbUrl)}" alt="" loading="lazy" decoding="async">`
    : (isVideo ? ICON_VIDEO_PLACEHOLDER : ICON_IMAGE_PLACEHOLDER);

  return `<div class="vrow" data-key="${escapeHtml(key)}" data-user="${escapeHtml(user)}" data-file="${escapeHtml(filename)}">
    <button class="vrow-thumb-btn" data-mact="play" type="button" aria-label="播放 ${escapeHtml(filename)}">${thumbInner}</button>
    <button class="vrow-name" data-mact="play" type="button" title="${escapeHtml(filename)}">${escapeHtml(filename)}</button>
    <button class="vrow-user" data-mact="open-folder" type="button" title="查看 @${escapeHtml(user)}">@${escapeHtml(user)}</button>
    <span class="vrow-time mono">${escapeHtml(shortWhen(row.createdAt || row.downloadedAt))}</span>
    <span class="vrow-time mono">${escapeHtml(shortWhen(row.modifiedAt || row.downloadedAt))}</span>
    <span class="vrow-size mono">${formatBytes(row.size)}</span>
    <span class="tag">${sourceLabel}</span>
    <span class="vrow-ops">
      ${tweetId ? `<button class="iconbtn" data-mact="tweet" type="button" title="打开原推文" aria-label="打开原推文">${ICON_TWEET}</button>` : ""}
      ${cloudUrl ? `<a class="iconbtn" href="${escapeHtml(cloudUrl)}" target="_blank" rel="noopener noreferrer" title="在 Google Drive 打开" aria-label="在 Google Drive 打开">${ICON_DRIVE}</a>` : ""}
      ${cloudFileId ? `<button class="iconbtn danger" data-mact="trash" type="button" title="移入 Drive 回收站" aria-label="移入 Drive 回收站">${ICON_TRASH}</button>` : ""}
    </span>
  </div>`;
}

function mediaListTableHtml(rows, nameHeader = "文件名称") {
  return `<div class="media-table">
    <div class="vhead">
      <span>封面</span>
      <span>${escapeHtml(nameHeader)}</span>
      <span>博主</span>
      <span>创建时间</span>
      <span>修改时间</span>
      <span>大小</span>
      <span>来源</span>
      <span style="text-align:right">操作</span>
    </div>
    ${rows.map(mediaListRowHtml).join("")}
  </div>`;
}

/* ---------- View 1: 主页 (Folders & In-Page Drill-Down) ---------- */

async function loadFolders(force = false) {
  if (state.foldersLoaded && !force && !state.foldersLoading) return;
  if (state.foldersLoading) return;
  state.foldersLoading = true;
  try {
    const params = new URLSearchParams({
      sortBy: state.homeSortBy,
      sortDir: state.homeSortDir,
    });
    if (state.homeSearch.trim()) params.set("q", state.homeSearch.trim());
    const data = await api(`/api/folders?${params.toString()}`);
    state.folders = Array.isArray(data.folders) ? data.folders : [];
    state.foldersLoaded = true;
    renderFolders();
    syncVideosUserSelect();
    updateNavBadges();
  } catch (error) {
    if (!String(error.message || "").includes("404")) {
      toast(error.message || "加载博主文件夹失败", "bad");
    }
  } finally {
    state.foldersLoading = false;
  }
}

function renderFolders() {
  const container = $("home-folders-container");
  if (!container) return;
  const kw = state.homeSearch.trim().toLowerCase();
  const list = kw
    ? state.folders.filter((f) => String(f.username || "").toLowerCase().includes(kw))
    : state.folders;

  const totalMedia = list.reduce((acc, f) => acc + (Number(f.totalCount) || 0), 0);
  const totalBytes = list.reduce((acc, f) => acc + (Number(f.totalBytes) || 0), 0);
  if ($("home-summary")) {
    $("home-summary").textContent = `${list.length} 位博主 · ${totalMedia} 个媒体 · ${formatBytes(totalBytes)}`;
  }

  $("home-empty")?.classList.toggle("hidden", list.length > 0);
  if (!list.length) {
    container.innerHTML = "";
    return;
  }

  if (state.homeViewMode === "list") {
    container.className = "folders-table";
    container.innerHTML = `
      <div class="folder-thead">
        <span>博主文件夹</span>
        <span>视频 · 图片</span>
        <span>占用空间</span>
        <span>最近更新</span>
        <span style="text-align:right">操作</span>
      </div>
      ${list.map((f) => {
        const u = f.username || "";
        return `<div class="folder-trow" data-folder-user="${escapeHtml(u)}" tabindex="0" role="button" aria-label="打开 @${escapeHtml(u)} 文件夹">
          <span class="folder-tname">${ICON_FOLDER}<span>@${escapeHtml(u)}</span></span>
          <span class="mono">${f.videoCount || 0} 视频 · ${f.imageCount || 0} 图片</span>
          <span class="mono">${formatBytes(f.totalBytes)}</span>
          <span class="mono">${escapeHtml(shortWhen(f.latestAt))}</span>
          <span class="folder-tops">
            <button class="btn ghost btn-sm" data-fact="update-user" data-user="${escapeHtml(u)}" type="button">更新</button>
            ${f.cloudFolderUrl ? `<a class="iconbtn" href="${escapeHtml(f.cloudFolderUrl)}" target="_blank" rel="noopener noreferrer" title="在 Google Drive 打开" aria-label="在 Drive 打开 @${escapeHtml(u)}">${ICON_DRIVE}</a>` : ""}
          </span>
        </div>`;
      }).join("")}
    `;
  } else {
    container.className = "folders-grid";
    container.innerHTML = list.map((f) => {
      const u = f.username || "";
      const thumbs = Array.isArray(f.coverThumbs) ? f.coverThumbs.filter(Boolean).slice(0, 3) : [];
      const coversHtml = thumbs.length > 0
        ? `<div class="folder-covers">${[0, 1, 2].map((idx) => thumbs[idx]
          ? `<img src="${escapeHtml(thumbs[idx])}" alt="" loading="lazy" decoding="async">`
          : '<span class="folder-cover-slot"></span>').join("")}</div>`
        : "";
      return `<article class="folder-card" data-folder-user="${escapeHtml(u)}" tabindex="0" role="button" aria-label="打开 @${escapeHtml(u)} 文件夹">
        <div class="folder-card-top">
          <div class="folder-title-wrap">
            ${ICON_FOLDER}
            <span class="folder-name">@${escapeHtml(u)}</span>
          </div>
          <div class="folder-hover-ops">
            <button class="iconbtn" data-fact="update-user" data-user="${escapeHtml(u)}" type="button" title="更新抓取 @${escapeHtml(u)}" aria-label="更新抓取 @${escapeHtml(u)}">
              <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/></svg>
            </button>
            ${f.cloudFolderUrl ? `<a class="iconbtn" href="${escapeHtml(f.cloudFolderUrl)}" target="_blank" rel="noopener noreferrer" title="在 Google Drive 打开" aria-label="在 Drive 打开 @${escapeHtml(u)}">${ICON_DRIVE}</a>` : ""}
          </div>
        </div>
        ${coversHtml}
        <div class="folder-card-meta">
          <span>${f.videoCount || 0} 视频 · ${f.imageCount || 0} 图片</span>
          <span class="mono">${formatBytes(f.totalBytes)}</span>
        </div>
        <div class="folder-card-meta">
          <span>${f.localCount > 0 ? `本地 ${f.localCount}` : "云端归档"}</span>
          <span class="mono">${escapeHtml(shortWhen(f.latestAt))}</span>
        </div>
      </article>`;
    }).join("");
  }
}

function openFolder(username) {
  if (!username) return;
  state.activeFolder = username;
  state.folderSearch = "";
  $("home-root-pane")?.classList.add("hidden");
  $("home-folder-pane")?.classList.remove("hidden");
  if ($("folder-title")) $("folder-title").textContent = `@${username}`;
  syncFolderHeaderActions();
  syncGlobalSearchForContext();
  if (state.nav !== "home") setNav("home");
  else loadFolderMedia(true);
}

function closeFolder() {
  state.activeFolder = null;
  state.folderRows = [];
  $("home-folder-pane")?.classList.add("hidden");
  $("home-root-pane")?.classList.remove("hidden");
  syncGlobalSearchForContext();
  loadFolders(true);
}

function syncFolderHeaderActions() {
  const user = state.activeFolder;
  if (!user) return;
  const folder = state.folders.find((f) => String(f.username || "").toLowerCase() === user.toLowerCase()) || {};
  const cs = state.env?.cloudSync || {};
  const driveUrl = folder.cloudFolderUrl || (cs.userFolders && cs.userFolders[user.toLowerCase()]) || "";
  const localCount = Number(folder.localCount ?? state.folderRows.filter((r) => r.localExists).length) || 0;
  const totalCount = Number(state.folderTotal || folder.totalCount || state.folderRows.length) || 0;

  if ($("folder-stats")) {
    $("folder-stats").textContent = `${totalCount} 个文件${folder.totalBytes ? ` · ${formatBytes(folder.totalBytes)}` : ""}`;
  }
  const driveBtn = $("btn-folder-drive");
  if (driveBtn) {
    driveBtn.classList.toggle("hidden", !driveUrl);
    if (driveUrl) driveBtn.href = driveUrl;
  }
  const zipBtn = $("btn-folder-zip");
  if (zipBtn) {
    zipBtn.classList.toggle("hidden", localCount <= 0);
    zipBtn.href = `/api/media/zip?user=${encodeURIComponent(user)}`;
    zipBtn.download = `${user}_media.zip`;
  }
  const cleanBtn = $("btn-folder-clean");
  if (cleanBtn) cleanBtn.classList.toggle("hidden", localCount <= 0);
}

async function loadFolderMedia(reset = true) {
  if (!state.activeFolder) return;
  if (state.folderLoading) return;
  state.folderLoading = true;
  const offset = reset ? 0 : state.folderRows.length;
  try {
    const params = new URLSearchParams({
      user: state.activeFolder,
      sortBy: state.folderSortBy,
      sortDir: state.folderSortDir,
      dateRange: state.folderDateRange,
      limit: String(MEDIA_PAGE_SIZE),
      offset: String(offset),
    });
    if (state.folderKind !== "all") params.set("kind", state.folderKind);
    if (state.folderSearch.trim()) params.set("q", state.folderSearch.trim());
    const data = await api(`/api/completed?${params.toString()}`);
    const rows = Array.isArray(data.rows) ? data.rows : [];
    if (reset) {
      state.folderRows = rows;
    } else {
      const seen = new Set(state.folderRows.map((r) => r.key || `${r.username}/${r.filename}`));
      state.folderRows = state.folderRows.concat(rows.filter((r) => !seen.has(r.key || `${r.username}/${r.filename}`)));
    }
    state.folderTotal = Number(data.filteredTotal ?? data.total ?? state.folderRows.length);
    state.folderHasMore = Boolean(data.hasMore);
    syncFolderHeaderActions();
    renderFolderMedia();
  } catch (error) {
    toast(error.message || "加载博主媒体失败", "bad");
  } finally {
    state.folderLoading = false;
  }
}

function renderFolderMedia() {
  const container = $("home-media-container");
  if (!container) return;
  const rows = state.folderRows;
  $("home-media-empty")?.classList.toggle("hidden", rows.length > 0);
  if (!rows.length) {
    container.innerHTML = "";
  } else if (state.homeViewMode === "list") {
    container.className = "";
    container.innerHTML = mediaListTableHtml(rows, "文件名称");
  } else {
    container.className = "media-grid";
    container.innerHTML = rows.map((r) => mediaCardHtml(r, state.folderSortBy)).join("");
  }

  const moreRow = $("home-more");
  if (moreRow) {
    const showMore = state.folderHasMore && rows.length > 0;
    moreRow.classList.toggle("hidden", !showMore);
    if ($("home-more-note")) {
      $("home-more-note").textContent = `已显示 ${rows.length} / 共 ${state.folderTotal} 条`;
    }
  }
}

/* ---------- View 2: 视频 ---------- */

function syncVideosUserSelect() {
  const sel = $("videos-user-filter");
  if (!sel) return;
  const current = state.videosUser;
  const users = state.folders.map((f) => f.username).filter(Boolean).sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()));
  const html = ['<option value="">全部博主</option>']
    .concat(users.map((u) => `<option value="${escapeHtml(u)}">@${escapeHtml(u)}</option>`))
    .join("");
  if (sel.innerHTML !== html) sel.innerHTML = html;
  sel.value = users.includes(current) ? current : "";
}

async function loadVideos(reset = true) {
  if (state.videosLoading) return;
  state.videosLoading = true;
  const offset = reset ? 0 : state.videosRows.length;
  try {
    const params = new URLSearchParams({
      kind: "videos",
      sortBy: state.videosSortBy,
      sortDir: state.videosSortDir,
      dateRange: state.videosDateRange,
      limit: String(MEDIA_PAGE_SIZE),
      offset: String(offset),
    });
    if (state.videosUser) params.set("user", state.videosUser);
    if (state.videosStorage !== "all") params.set("storage", state.videosStorage);
    if (state.videosSearch.trim()) params.set("q", state.videosSearch.trim());
    const data = await api(`/api/completed?${params.toString()}`);
    const rows = Array.isArray(data.rows) ? data.rows : [];
    if (reset) {
      state.videosRows = rows;
    } else {
      const seen = new Set(state.videosRows.map((r) => r.key || `${r.username}/${r.filename}`));
      state.videosRows = state.videosRows.concat(rows.filter((r) => !seen.has(r.key || `${r.username}/${r.filename}`)));
    }
    state.videosTotal = Number(data.filteredTotal ?? data.totals?.videos ?? state.videosRows.length);
    state.videosHasMore = Boolean(data.hasMore);
    state.videosLoaded = true;
    renderVideos();
    updateNavBadges();
  } catch (error) {
    toast(error.message || "加载视频列表失败", "bad");
  } finally {
    state.videosLoading = false;
  }
}

function renderVideos() {
  const container = $("videos-list");
  if (!container) return;
  const rows = state.videosRows;

  if ($("videos-summary")) $("videos-summary").textContent = `${state.videosTotal} 个视频`;
  if ($("videos-time-badge")) $("videos-time-badge").textContent = SORT_TIME_BADGE[state.videosSortBy] || "按创建时间";
  if ($("videos-sort-dir-label")) $("videos-sort-dir-label").textContent = state.videosSortDir === "asc" ? "升序 ↑" : "降序 ↓";

  $("videos-empty")?.classList.toggle("hidden", rows.length > 0);
  if (!rows.length) {
    container.innerHTML = "";
  } else if (state.videosViewMode === "list") {
    container.className = "";
    container.innerHTML = mediaListTableHtml(rows, "视频名称");
  } else {
    container.className = "media-grid";
    container.innerHTML = rows.map((r) => mediaCardHtml(r, state.videosSortBy)).join("");
  }

  const moreRow = $("videos-more");
  if (moreRow) {
    const showMore = state.videosHasMore && rows.length > 0;
    moreRow.classList.toggle("hidden", !showMore);
    if ($("videos-more-note")) {
      $("videos-more-note").textContent = `已显示 ${rows.length} / 共 ${state.videosTotal} 条`;
    }
  }
}

/* ---------- Lightbox Media Player & Trash Modal ---------- */

function openMediaModal(row, sourceList) {
  if (!row) return;
  if (els.mediaModal.classList.contains("hidden")) mediaReturnFocus = document.activeElement;
  const list = Array.isArray(sourceList) && sourceList.length
    ? sourceList
    : (state.nav === "home" && state.activeFolder ? state.folderRows : state.videosRows);
  const idx = list.findIndex((r) => (row.key && r.key === row.key) || (r.username === row.username && r.filename === row.filename));
  currentMediaPreview = { row, idx, list };

  const user = row.username || "";
  const filename = row.filename || "";
  const tweetId = row.tweetId || "";
  const streamUrl = mediaStreamUrl(row);
  const durText = formatDurationMs(row.durationMs);
  const stampText = formatWhen(rowTimestamp(row, state.nav === "videos" ? state.videosSortBy : state.folderSortBy));
  const storageText = row.localExists && row.cloudFileId ? "本地 + Google Drive" : (row.localExists ? "服务器本地" : "Google Drive 云端");

  $("media-modal-title").textContent = filename || "媒体预览";
  $("media-modal-sub").textContent = [
    user ? `@${user}` : "",
    row.size ? formatBytes(row.size) : "",
    durText ? `时长 ${durText}` : "",
    stampText !== "—" ? stampText : "",
    storageText,
  ].filter(Boolean).join(" · ");

  const stage = $("media-stage");
  if (isVideoRow(row)) {
    stage.innerHTML = `<video src="${escapeHtml(streamUrl)}" controls playsinline autoplay preload="metadata"></video>`;
  } else {
    stage.innerHTML = `<img src="${escapeHtml(streamUrl)}" alt="${escapeHtml(filename)}">`;
  }

  $("media-modal-tweet").disabled = !tweetId;
  const driveBtn = $("media-modal-drive");
  if (row.cloudUrl) {
    driveBtn.href = row.cloudUrl;
    driveBtn.classList.remove("hidden");
  } else {
    driveBtn.classList.add("hidden");
  }
  $("media-modal-delete")?.classList.toggle("hidden", !row.localExists);
  $("media-modal-trash")?.classList.toggle("hidden", !row.cloudFileId);

  const dlBtn = $("media-modal-download");
  dlBtn.href = mediaDownloadUrl(row);
  dlBtn.download = filename || "media";

  $("media-modal-prev").disabled = idx <= 0;
  $("media-modal-next").disabled = idx < 0 || idx >= list.length - 1;

  els.mediaModal.classList.remove("hidden");
  syncOverlayScrollLock();
  $("media-modal-close").focus();
}

function stepMediaModal(delta) {
  if (!currentMediaPreview || !currentMediaPreview.list.length) return;
  const nextIdx = currentMediaPreview.idx + delta;
  if (nextIdx < 0 || nextIdx >= currentMediaPreview.list.length) return;
  openMediaModal(currentMediaPreview.list[nextIdx], currentMediaPreview.list);
}

function closeMediaModal() {
  const wasOpen = !els.mediaModal.classList.contains("hidden");
  const returnFocus = mediaReturnFocus;
  mediaReturnFocus = null;
  const video = $("media-stage").querySelector("video");
  if (video) { try { video.pause(); video.src = ""; } catch {} }
  $("media-stage").innerHTML = "";
  currentMediaPreview = null;
  els.mediaModal.classList.add("hidden");
  syncOverlayScrollLock();
  if (wasOpen) restoreFocus(returnFocus);
}

function openTrashModal(row) {
  if (!row || !row.cloudFileId) return;
  if (els.trashModal?.classList.contains("hidden")) trashReturnFocus = document.activeElement;
  pendingTrashRow = row;
  if ($("trash-modal-filename")) $("trash-modal-filename").textContent = row.filename || row.key || "";
  const localWrap = $("trash-local-wrap");
  const localChk = $("trash-delete-local");
  if (localWrap && localChk) {
    localWrap.classList.toggle("hidden", !row.localExists);
    localChk.checked = Boolean(row.localExists);
  }
  els.trashModal?.classList.remove("hidden");
  syncOverlayScrollLock();
  $("btn-trash-cancel")?.focus();
}

function closeTrashModal() {
  const wasOpen = !els.trashModal?.classList.contains("hidden");
  const ret = trashReturnFocus;
  trashReturnFocus = null;
  pendingTrashRow = null;
  els.trashModal?.classList.add("hidden");
  syncOverlayScrollLock();
  if (wasOpen) restoreFocus(ret);
}

/* ---------- Parsing & Quick Import (Downloads) ---------- */

function extractUsername(token) {
  const raw = token.trim().replace(/^@+/, "");
  if (!raw) return null;
  const urlMatch = raw.match(/^(?:https?:\/\/)?(?:www\.)?(?:x\.com|twitter\.com)\/([A-Za-z0-9_]{1,15})(?:[\/?#].*)?$/i);
  if (urlMatch) return urlMatch[1];
  if (/^[A-Za-z0-9_]{1,15}$/.test(raw)) return raw;
  return null;
}

function parseText(text) {
  const tokens = text.split(/[\s,，;；]+/).filter(Boolean);
  const valid = [];
  let invalid = 0;
  const seen = new Set();
  let duplicatesInText = 0;
  for (const token of tokens) {
    const user = extractUsername(token);
    if (!user) { invalid += 1; continue; }
    const key = user.toLowerCase();
    if (seen.has(key)) { duplicatesInText += 1; continue; }
    seen.add(key);
    valid.push(user);
  }
  return { valid, invalid, duplicatesInText };
}

async function addToQueue(users) {
  if (!users.length) return { added: 0, skipped: 0 };
  const data = await postState("/api/add", { users });
  if (!data) return { added: 0, skipped: 0 };
  return { added: data.added || 0, skipped: data.skipped || 0 };
}

function showParseStats(result, added, skipped, sourceLabel) {
  const parts = [`<span class="ps-new">新增 <b>${added}</b></span>`];
  const dupTotal = result.duplicatesInText + skipped;
  if (dupTotal > 0) parts.push(`<span class="ps-dup">重复 <b>${dupTotal}</b></span>`);
  if (result.invalid > 0) parts.push(`<span class="ps-bad">无效 <b>${result.invalid}</b></span>`);
  if (sourceLabel) parts.push(`<span>来源：${sourceLabel}</span>`);
  els.parseStats.innerHTML = parts.join("");
  els.parseStats.classList.remove("hidden");
}

async function handleQuickImport(andStart) {
  const text = els.pasteInput.value;
  if (!text.trim()) {
    toast("请输入或粘贴 @用户名 / X 主页链接", "warn");
    els.pasteInput.focus();
    return;
  }
  const result = parseText(text);
  if (!result.valid.length) {
    showParseStats(result, 0, 0, "输入");
    toast("未识别到有效的 X 用户名或链接", "warn");
    return;
  }
  const { added, skipped } = await addToQueue(result.valid);
  showParseStats(result, added, skipped, "快速导入");
  if (added > 0 || andStart) {
    els.pasteInput.value = "";
    autoGrowPaste();
    if (andStart) await startRun();
    else toast(`已加入 ${added} 个账号到队列`, "ok");
  } else {
    toast("账号已在队列中", "warn");
  }
}

function autoGrowPaste() {
  const el = els.pasteInput;
  if (!el) return;
  el.style.height = "";
  if (el.value) el.style.height = `${Math.min(el.scrollHeight, 120)}px`;
}

function handleFile(file) {
  if (!file) return;
  if (!/\.txt$/i.test(file.name)) {
    toast("只支持 .txt 文件", "bad");
    return;
  }
  const reader = new FileReader();
  reader.onload = async () => {
    const result = parseText(String(reader.result));
    const { added, skipped } = await addToQueue(result.valid);
    showParseStats(result, added, skipped, escapeHtml(file.name));
    toast(added > 0 ? `已从 ${file.name} 加入 ${added} 个账号` : "没有新增账号", added > 0 ? "ok" : "warn");
  };
  reader.onerror = () => toast("读取文件失败", "bad");
  reader.readAsText(file, "utf-8");
}

function switchInputMode(mode) {
  state.inputMode = mode === "cmd" ? "cmd" : "accounts";
  const isCmd = state.inputMode === "cmd";
  $("mode-accounts").classList.toggle("active", !isCmd);
  $("mode-cmd").classList.toggle("active", isCmd);
  $("mode-accounts").setAttribute("aria-selected", String(!isCmd));
  $("mode-cmd").setAttribute("aria-selected", String(isCmd));
  $("input-accounts-box").classList.toggle("hidden", isCmd);
  $("input-cmd-box").classList.toggle("hidden", !isCmd);
  if (isCmd) els.cmdInput.focus();
  else els.pasteInput.focus();
}

async function executeCommand(rawCmd) {
  const cmd = String(rawCmd || "").trim();
  if (!cmd) {
    toast("请输入 xdl 命令", "warn");
    els.cmdInput.focus();
    return;
  }
  try {
    const data = await api("/api/command", { command: cmd });
    if (data && data.state) applyServerState(data.state);
    await fetchLogs();
    els.cmdInput.value = "";
    state.cmdHistIdx = -1;
    state.cmdDraft = "";
    if (data.action === "help" || data.action === "status") setView("logs");
    toast(data.message || "命令已执行", "ok");
  } catch (error) {
    await fetchLogs();
    toast(error.message || "命令执行失败", "bad");
  }
}

/* ---------- Logs ---------- */

async function fetchLogs() {
  try {
    const data = await api(`/api/logs?since=${state.logSeq}&limit=500`);
    if (!data || !Array.isArray(data.entries)) return;
    if (data.entries.length > 0) {
      state.logs = state.logs.concat(data.entries);
      if (state.logs.length > MAX_LOCAL_LOGS) state.logs = state.logs.slice(-MAX_LOCAL_LOGS);
      state.logSeq = Number(data.lastSeq) || state.logSeq;
      if (state.nav === "downloads" && state.view === "logs") renderLogs();
    } else if (Number(data.lastSeq) > state.logSeq) {
      state.logSeq = Number(data.lastSeq);
    }
  } catch {}
}

function syncLogUserOptions() {
  const select = els.logUserFilter;
  if (!select) return;
  const current = state.logUser;
  const users = new Set();
  state.queue.forEach((item) => users.add(item.user));
  state.logs.forEach((entry) => { if (entry.user) users.add(entry.user); });
  const sorted = [...users].sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()));
  const options = ['<option value="">全部账号</option>'].concat(
    sorted.map((u) => `<option value="${escapeHtml(u)}">@${escapeHtml(u)}</option>`)
  );
  const html = options.join("");
  if (select.innerHTML !== html) select.innerHTML = html;
  select.value = sorted.some((u) => u.toLowerCase() === current.toLowerCase()) ? current : "";
}

function visibleLogs() {
  const q = state.logSearch.trim().toLowerCase();
  const user = state.logUser.trim().toLowerCase();
  const lvl = state.logLevel;
  return state.logs.filter((entry) => {
    if (lvl !== "all" && entry.level !== lvl) return false;
    if (user && String(entry.user || "").toLowerCase() !== user) return false;
    if (q && !String(entry.text || "").toLowerCase().includes(q) && !String(entry.user || "").toLowerCase().includes(q)) return false;
    return true;
  });
}

function renderLogs() {
  syncLogUserOptions();
  const rows = visibleLogs();
  els.logCounter.textContent = `${rows.length} 条日志`;
  els.logEmpty.classList.toggle("hidden", rows.length > 0);
  els.logTerminal.querySelectorAll(".log-line").forEach((el) => el.remove());

  if (!rows.length) return;
  const frag = document.createDocumentFragment();
  rows.forEach((entry) => {
    const row = document.createElement("div");
    row.className = "log-line";
    row.innerHTML = `
      <span class="log-ts">${escapeHtml(entry.ts || "--:--:--")}</span>
      <span class="log-lvl lvl-${escapeHtml(entry.level)}">${LOG_LVL_LABEL[entry.level] || "信息"}</span>
      ${entry.user ? `<span class="log-user">@${escapeHtml(entry.user)}</span>` : '<span class="log-user"></span>'}
      <span class="log-text">${escapeHtml(entry.text || "")}</span>
    `;
    frag.appendChild(row);
  });
  els.logTerminal.appendChild(frag);
  if (els.logAutoscroll.checked) els.logTerminal.scrollTop = els.logTerminal.scrollHeight;
}

/* ---------- Queue Rendering ---------- */

function visibleItems() {
  const query = state.search.trim().toLowerCase();
  const items = state.queue.filter((item) => {
    if (state.filter === "waiting") {
      if (item.status !== "waiting" && item.status !== "paused" && item.status !== "paused_disk_full") return false;
    } else if (state.filter !== "all" && item.status !== state.filter) {
      return false;
    }
    if (query && !item.user.toLowerCase().includes(query) && !String(item.tweetId || "").toLowerCase().includes(query)) return false;
    return true;
  });
  if (state.sortKey) {
    const key = state.sortKey;
    const dir = state.sortDir;
    items.sort((a, b) => {
      if (key === "user") return dir * a.user.toLowerCase().localeCompare(b.user.toLowerCase());
      return dir * ((a[key] || 0) - (b[key] || 0));
    });
  }
  return items;
}

function failuresFor(item) {
  return state.failures.filter((f) => f.ownerId === item.id && f.status !== "done");
}

function filesCellHtml(item) {
  const total = Number(item.downloadedTotal ?? item.files) || 0;
  const added = Number(item.newFiles) || 0;
  const skipped = Number(item.skippedFiles) || 0;
  const failCount = failuresFor(item).length;
  if (!total && !added && !skipped && !failCount) return '<span class="qskip">—</span>';
  const bits = [];
  if (added > 0) bits.push(`<span class="qnew">+${added} 新增</span>`);
  if (skipped > 0) bits.push(`<span class="qskip">${skipped} 跳过</span>`);
  if (!added && !skipped) bits.push('<span class="qskip">0 新增</span>');
  if (failCount > 0) bits.push(`<span class="fbadge">${failCount}</span>`);
  return bits.join("");
}

function formatNodeLabel(node) {
  const raw = String(node || "").trim().toLowerCase();
  if (!raw) return "";
  if (raw.startsWith("altare")) return "Altare";
  if (raw === "flexus" || raw === "sg1" || raw === "hk-flexus") return "Flexus";
  if (raw.startsWith("box")) return "Box";
  return String(node).trim();
}

function itemMetaText(item) {
  const total = Number(item.downloadedTotal ?? item.files) || 0;
  const parts = [];
  if (item.centralQueue || item.taskKind === "tweet") {
    if (item.tweetId) parts.push(`ID ${item.tweetId}`);
    const nodeLabel = formatNodeLabel(item.assignedNode);
    if (nodeLabel) parts.push(`节点 ${nodeLabel}`);
    if (item.queueStatus === "FAILED_RETRYABLE") {
      const retries = Number(item.retryCount || 0);
      const maxR = Number(item.maxRetries || 0);
      parts.push(maxR > 0 ? `重试中 ${retries}/${maxR}` : "等待重试");
    }
    if (total > 0) parts.push(`${total} 个媒体`);
    if (item.lastRunAt) parts.push(shortWhen(item.lastRunAt));
    return parts.join(" · ") || (item.status === "waiting" ? "待调度" : "—");
  }
  if (total > 0) parts.push(`${total} 个媒体`);
  if (item.lastRunAt) parts.push(String(item.lastRunAt).slice(5, 16));
  return parts.join(" · ") || (item.status === "waiting" ? "待抓取" : "—");
}

function itemFilterPillHtml(item) {
  const label = item.filterSummary || "";
  return label ? `<span class="q-filter-pill">${escapeHtml(label)}</span>` : "";
}

function itemKindPillHtml(item) {
  if (item.taskKind === "tweet") {
    return '<span class="q-kind-pill q-kind-single">单条推文</span>';
  }
  return '<span class="q-kind-pill q-kind-monitor">博主监控</span>';
}

function rowHtml(item) {
  const isCentral = Boolean(item.centralQueue);
  const checked = !isCentral && state.selected.has(item.id) ? "checked" : "";
  const pct = Math.round(item.progress || 0);
  const fillClass = item.status === "done" ? "done" : item.status === "failed" ? "failed" : "";
  const statusText = (item.status === "failed" || item.status === "paused_disk_full") && item.error
    ? `<span class="st st-${item.status}" title="${escapeHtml(item.error)}">${STATUS_LABEL[item.status] || item.status}</span>`
    : `<span class="st st-${item.status}">${STATUS_LABEL[item.status] || item.status}</span>`;
  const driveLink = item.driveUrl
    ? `<a class="iconbtn q-drive-link" href="${escapeHtml(item.driveUrl)}" target="_blank" rel="noopener noreferrer" title="打开 Google Drive 链接" aria-label="打开 Google Drive 链接">Drive</a>`
    : "";
  const zipBtn = isCentral
    ? ""
    : `<button class="iconbtn" data-act="zip" data-id="${item.id}" type="button" title="打包 ZIP 下载" aria-label="打包下载 ${escapeHtml(item.user)}">${ICON_ZIP}</button>`;
  const retryBtn = item.status === "failed"
    ? `<button class="iconbtn" data-act="retry" data-id="${item.id}" type="button" title="重试" aria-label="重试 ${escapeHtml(item.user)}">
         <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M20 11a8 8 0 1 0-2.3 6.3"/><path d="M20 4v7h-7"/></svg>
       </button>`
    : "";
  const removeBtn = isCentral
    ? ""
    : `<button class="iconbtn danger" data-act="remove" data-id="${item.id}" type="button" title="移除" aria-label="移除 ${escapeHtml(item.user)}">
         <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>
       </button>`;
  const gripHtml = isCentral
    ? '<span class="qcell q-grip is-locked" aria-hidden="true"></span>'
    : `<span class="qcell q-grip" title="拖拽调整顺序" aria-hidden="true">
         <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><path d="M9 6h.01M15 6h.01M9 12h.01M15 12h.01M9 18h.01M15 18h.01"/></svg>
       </span>`;
  const checkHtml = isCentral
    ? '<label class="qcell q-check"><input class="m-check" type="checkbox" disabled title="单条推文由中央队列调度" aria-label="单条推文不可批量删除"></label>'
    : `<label class="qcell q-check"><input class="m-check" type="checkbox" data-act="select" data-id="${item.id}" ${checked} aria-label="选择 ${escapeHtml(item.user)}"></label>`;
  const initial = (item.user || "?").slice(0, 1);
  return `<div class="qrow${item.status === "active" ? " is-active" : ""}" data-id="${item.id}" draggable="${isCentral ? "false" : "true"}">
    ${gripHtml}
    ${checkHtml}
    <button class="qcell q-user" data-act="detail" data-id="${item.id}" type="button" title="查看 @${escapeHtml(item.user)} 详情">
      <span class="avatar" aria-hidden="true">${escapeHtml(initial)}</span>
      <span class="q-who">
        <span class="q-name"><span class="at">@</span>${escapeHtml(item.user)}</span>
        <span class="q-subline"><span class="q-meta">${escapeHtml(itemMetaText(item))}</span>${itemKindPillHtml(item)}${itemFilterPillHtml(item)}</span>
      </span>
    </button>
    <span class="qcell q-status">${statusText}</span>
    <span class="qcell q-progress"><span class="track"><span class="fill ${fillClass}" style="transform:scaleX(${pct / 100})"></span></span><span class="pct">${pct}%</span></span>
    <span class="qcell q-files">${filesCellHtml(item)}</span>
    <span class="qcell q-ops">
      ${driveLink}
      ${zipBtn}
      <button class="iconbtn" data-act="logs" data-id="${item.id}" type="button" title="查看日志" aria-label="查看 ${escapeHtml(item.user)} 日志">${ICON_LOGS}</button>
      ${retryBtn}
      ${removeBtn}
    </span>
  </div>`;
}

function reconcileRows(items) {
  const existing = new Map();
  els.queueList.querySelectorAll(".qrow").forEach((row) => existing.set(Number(row.dataset.id), row));
  const wanted = new Set(items.map((item) => item.id));
  existing.forEach((row, id) => { if (!wanted.has(id)) row.remove(); });

  items.forEach((item, index) => {
    let row = existing.get(item.id);
    if (!row) {
      const holder = document.createElement("div");
      holder.innerHTML = rowHtml(item);
      row = holder.firstElementChild;
    } else {
      row = patchRow(row, item);
    }
    const atPosition = els.queueList.children[index];
    if (atPosition !== row) els.queueList.insertBefore(row, atPosition || null);
  });
}

function patchRow(row, item) {
  const pct = Math.round(item.progress || 0);
  const fill = row.querySelector(".fill");
  fill.style.transform = `scaleX(${pct / 100})`;
  fill.className = "fill" + (item.status === "done" ? " done" : item.status === "failed" ? " failed" : "");
  row.querySelector(".pct").textContent = `${pct}%`;
  row.classList.toggle("is-active", item.status === "active");

  const statusCell = row.querySelector(".q-status");
  const statusHtml = (item.status === "failed" || item.status === "paused_disk_full") && item.error
    ? `<span class="st st-${item.status}" title="${escapeHtml(item.error)}">${STATUS_LABEL[item.status] || item.status}</span>`
    : `<span class="st st-${item.status}">${STATUS_LABEL[item.status] || item.status}</span>`;
  if (statusCell.innerHTML !== statusHtml) statusCell.innerHTML = statusHtml;

  const filesCell = row.querySelector(".q-files");
  const filesHtml = filesCellHtml(item);
  if (filesCell.innerHTML !== filesHtml) filesCell.innerHTML = filesHtml;

  const subline = row.querySelector(".q-subline");
  const wantSub = `<span class="q-meta">${escapeHtml(itemMetaText(item))}</span>${itemKindPillHtml(item)}${itemFilterPillHtml(item)}`;
  if (subline && subline.innerHTML !== wantSub) subline.innerHTML = wantSub;

  const selChk = row.querySelector("input[data-act=select]");
  if (selChk) selChk.checked = state.selected.has(item.id);
  const hasRetry = Boolean(row.querySelector("[data-act=retry]"));
  const driveLinkEl = row.querySelector(".q-drive-link");
  const hasDriveLink = Boolean(driveLinkEl);
  const wantDriveUrl = String(item.driveUrl || "");
  if (
    (item.status === "failed") !== hasRetry
    || hasDriveLink !== Boolean(wantDriveUrl)
    || (hasDriveLink && (driveLinkEl.getAttribute("href") || "") !== wantDriveUrl)
  ) {
    const holder = document.createElement("div");
    holder.innerHTML = rowHtml(item);
    const fresh = holder.firstElementChild;
    row.replaceWith(fresh);
    if (drawerId === item.id) refreshDrawer(item);
    return fresh;
  }
  if (drawerId === item.id) refreshDrawer(item);
  return row;
}

function render() {
  const items = visibleItems();
  reconcileRows(items);
  els.queueEmpty.classList.toggle("hidden", state.queue.length > 0);
  els.queueCount.textContent = String(state.queue.length);

  const counts = { all: state.queue.length, waiting: 0, active: 0, done: 0, failed: 0 };
  for (const item of state.queue) {
    if (item.status === "paused" || item.status === "paused_disk_full") counts.waiting += 1;
    else if (counts[item.status] !== undefined) counts[item.status] += 1;
  }
  $("c-all").textContent = counts.all;
  $("c-waiting").textContent = counts.waiting;
  $("c-active").textContent = counts.active;
  $("c-done").textContent = counts.done;
  $("c-failed").textContent = counts.failed;

  els.btnDeleteSelected.disabled = state.selected.size === 0;
  const selectableIds = items.filter((item) => !item.centralQueue).map((item) => item.id);
  els.selectAll.checked = selectableIds.length > 0 && selectableIds.every((id) => state.selected.has(id));

  [["user", "sort-user-arrow"], ["progress", "sort-progress-arrow"], ["files", "sort-files-arrow"]].forEach(([key, id]) => {
    $(id).textContent = state.sortKey === key ? (state.sortDir === 1 ? "▲" : "▼") : "";
  });

  const startable = state.queue.some((item) => !item.centralQueue && (item.status === "waiting" || item.status === "paused" || item.status === "paused_disk_full"));
  els.btnStart.disabled = !state.running && !startable;
  els.btnStart.classList.toggle("primary", !state.running);
  els.btnStart.classList.toggle("ghost", state.running);
  els.btnStart.classList.toggle("btn-is-running", state.running);
  els.btnStartLabel.textContent = state.running ? "暂停下载" : (state.diskPaused ? "恢复下载" : "开始下载");
  $("btn-start-icon").innerHTML = state.running
    ? '<path d="M9 5v14M15 5v14"/>'
    : '<path d="M8 5.5l11 6.5-11 6.5z"/>';
  els.btnStopRun.disabled = !state.running && !state.busy && !state.paused && !state.diskPaused;

  $("round-tag").textContent = `第 ${state.round} 轮`;
  $("log-live-dot").classList.toggle("hidden", !state.running && !state.env?.cloudSync?.syncing);

  renderStatusbar(counts);
  renderCmdPreview();
  renderFailed();
  renderRoundbar();
  updateNavBadges();
}

function renderStatusbar(counts) {
  const total = state.queue.length;
  const settled = (item) => item.status === "done" || item.status === "failed";
  const sum = state.queue.reduce((acc, item) => acc + (settled(item) ? 100 : (item.progress || 0)), 0);
  const pct = total === 0 ? 0 : Math.round(sum / total);
  els.overallFill.style.transform = `scaleX(${pct / 100})`;
  els.overallPct.textContent = `${pct}%`;

  const files = state.queue.reduce((acc, item) => acc + (Number(item.downloadedTotal ?? item.files) || 0), 0);
  const pending = pendingFailures().length;
  const parts = [`完成 ${counts.done}/${total}`, `${files} 个媒体`];
  if (pending > 0) parts.push(`失败 ${pending}`);
  els.sbStats.textContent = parts.join(" · ");

  const filt = describeFilter(state.settings);
  if (els.sbFilter) els.sbFilter.textContent = filt ? `筛选: ${filt}` : "筛选: 不限";

  const cloudSync = state.env?.cloudSync || {};
  if (els.sbNote) {
    els.sbNote.textContent = state.settings.cloudSyncEnabled && cloudSync.targetConfigured
      ? `Google Drive 自动同步已启用 (${state.settings.cloudSyncTarget})`
      : "Flexus 云端直连 · X.com & Google Drive";
  }
}

function renderClock() {
  const sec = Math.floor((state.elapsedBase || 0) / 1000);
  const mm = String(Math.floor(sec / 60)).padStart(2, "0");
  const ss = String(sec % 60).padStart(2, "0");
  els.sbTime.textContent = `已用 ${mm}:${ss}`;
}

/* ---------- Failures & Rounds ---------- */

function pendingFailures() {
  return state.failures.filter((f) => f.status === "failed" || f.status === "queued");
}

function retryableFailures() {
  const max = state.settings.maxRetries;
  return state.failures.filter((f) => {
    const info = REASONS[f.reason] || REASONS.network;
    return f.status === "failed" && info.retryable && f.tries < max;
  });
}

function isExhausted(failure) {
  const info = REASONS[failure.reason] || REASONS.network;
  if (failure.reason === "disk_full") return false;
  return !info.retryable || failure.tries >= state.settings.maxRetries;
}

function renderRoundbar() {
  const summary = state.roundSummary;
  if (!summary) {
    els.roundbar.classList.add("hidden");
    return;
  }
  const pendingCount = pendingFailures().length;
  const retryableCount = retryableFailures().length;
  const clean = pendingCount === 0;
  els.roundbar.classList.remove("hidden");
  els.roundbar.classList.toggle("is-clean", clean);
  els.rbTitle.textContent = clean ? `第 ${summary.round} 轮结束，全部成功` : `第 ${summary.round} 轮结束，${pendingCount} 项失败`;
  const parts = [`新增 ${summary.okFiles} 个`];
  if (Number(summary.skippedFiles) > 0) parts.push(`跳过 ${summary.skippedFiles} 个`);
  parts.push(`完成账号 ${summary.okAccounts}`);
  els.rbDetail.textContent = parts.join(" · ");
  els.btnRoundRetry.disabled = retryableCount === 0;
  els.btnRoundRetryLabel.textContent = retryableCount > 0 ? `重试 ${retryableCount} 个` : "无重试项";
  $("btn-round-review").classList.toggle("hidden", clean);
}

function visibleFailures() {
  const query = state.failedSearch.trim().toLowerCase();
  const items = state.failures.filter((failure) => {
    if (failure.status === "done") return false;
    if (state.failedFilter === "exhausted") {
      if (!isExhausted(failure)) return false;
    } else if (state.failedFilter === "account_unavailable") {
      if (failure.reason !== "account_suspended" && failure.reason !== "account_not_found" && failure.reason !== "notfound") return false;
    } else if (state.failedFilter !== "all" && failure.reason !== state.failedFilter) {
      return false;
    }
    if (query && !failure.name.toLowerCase().includes(query) && !failure.user.toLowerCase().includes(query) && !String(failure.note || "").toLowerCase().includes(query)) return false;
    return true;
  });
  if (state.failedSortKey) {
    const key = state.failedSortKey;
    const dir = state.failedSortDir;
    items.sort((a, b) => {
      if (key === "file") return dir * a.name.localeCompare(b.name);
      if (key === "reason") return dir * (REASONS[a.reason]?.label || "").localeCompare(REASONS[b.reason]?.label || "");
      return dir * (a.tries - b.tries);
    });
  }
  return items;
}

function failureStateHtml(failure) {
  const info = REASONS[failure.reason] || REASONS.network;
  if (failure.status === "queued") return '<span class="st st-active">重试中</span>';
  if (!info.retryable) return '<span class="st st-failed">不可重试</span>';
  if (failure.tries >= state.settings.maxRetries) return '<span class="st st-failed">已达上限</span>';
  return '<span class="st st-waiting">待重试</span>';
}

function failureRowHtml(failure) {
  const checked = state.failedSelected.has(failure.id) ? "checked" : "";
  const reason = REASONS[failure.reason] || REASONS.network;
  const exhausted = isExhausted(failure);
  const retryDisabled = exhausted || failure.status === "queued" ? "disabled" : "";
  return `<div class="frow" data-fid="${failure.id}">
    <label class="fcell f-check"><input class="m-check" type="checkbox" data-fact="select" data-fid="${failure.id}" ${checked} aria-label="选择 ${escapeHtml(failure.name)}"></label>
    <button class="fcell f-file" data-fact="detail" data-fid="${failure.id}" type="button">
      <span class="f-name">${escapeHtml(failure.name)}</span>
      <span class="f-owner">@${escapeHtml(failure.user)} · ${escapeHtml(failure.size)}</span>
    </button>
    <span class="fcell f-reason"><span class="reason reason-${escapeHtml(failure.reason)}">${reason.label}</span></span>
    <span class="fcell f-tries${exhausted ? " at-limit" : ""}">${failure.tries}/${state.settings.maxRetries}</span>
    <span class="fcell f-state">${failureStateHtml(failure)}</span>
    <span class="fcell f-ops">
      <button class="iconbtn" data-fact="retry" data-fid="${failure.id}" type="button" ${retryDisabled} title="重试" aria-label="重试 ${escapeHtml(failure.name)}">
        <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M20 11a8 8 0 1 0-2.3 6.3"/><path d="M20 4v7h-7"/></svg>
      </button>
      <button class="iconbtn danger" data-fact="discard" data-fid="${failure.id}" type="button" title="放弃" aria-label="放弃 ${escapeHtml(failure.name)}">
        <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>
      </button>
    </span>
  </div>`;
}

function setFailedSource(source) {
  state.failedSource = source === "cloud" ? "cloud" : "download";
  const isCloud = state.failedSource === "cloud";
  $("failed-tab-download")?.classList.toggle("active", !isCloud);
  $("failed-tab-cloud")?.classList.toggle("active", isCloud);
  $("failed-tab-download")?.setAttribute("aria-selected", String(!isCloud));
  $("failed-tab-cloud")?.setAttribute("aria-selected", String(isCloud));
  $("failed-download-pane")?.classList.toggle("hidden", isCloud);
  $("failed-cloud-pane")?.classList.toggle("hidden", !isCloud);
  renderFailed();
}

function visibleCloudFailures() {
  const raw = Array.isArray(state.env?.cloudSync?.failures) ? state.env.cloudSync.failures : [];
  const q = state.cloudFailedSearch.trim().toLowerCase();
  return raw.filter((f) => {
    if (state.cloudFailedFilter !== "all" && f.reason !== state.cloudFailedFilter) return false;
    if (q) {
      const hay = `${f.filename || ""} ${f.user || ""} ${f.error || ""}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

function cloudFailureRowHtml(f) {
  const info = CLOUD_FAIL_REASONS[f.reason] || CLOUD_FAIL_REASONS.other;
  const syncing = Boolean(state.env?.cloudSync?.syncing);
  const owner = f.user ? `@${f.user}` : "平铺目录";
  const meta = [owner, f.size > 0 ? formatBytes(f.size) : "", f.failedAt ? shortWhen(f.failedAt) : ""].filter(Boolean).join(" · ");
  const retryDis = syncing ? "disabled" : "";
  return `<div class="cfrow" data-cfid="${f.id}">
    <div class="cf-main">
      <span class="f-name" title="${escapeHtml(f.relPath || f.filename)}">${escapeHtml(f.filename)}</span>
      <span class="f-owner">${escapeHtml(meta)}</span>
    </div>
    <span class="fcell f-reason"><span class="reason reason-${escapeHtml(f.reason || "other")}">${escapeHtml(f.reasonLabel || info.label)}</span></span>
    <span class="fcell f-tries">${Number(f.tries || 1)} 次</span>
    <span class="cf-err" title="${escapeHtml(f.error || "")}">${escapeHtml(f.error || info.hint)}</span>
    <span class="cf-ops">
      <button class="btn ghost btn-sm" data-cfact="retry" data-cfid="${f.id}" type="button" ${retryDis}>重试</button>
      <button class="iconbtn danger" data-cfact="clear" data-cfid="${f.id}" type="button" title="忽略" aria-label="忽略 ${escapeHtml(f.filename)}">
        <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>
      </button>
    </span>
  </div>`;
}

function renderCloudFailures() {
  const all = Array.isArray(state.env?.cloudSync?.failures) ? state.env.cloudSync.failures : [];
  const counts = { all: all.length, rate_limit: 0, network: 0, quota: 0, auth: 0, other: 0 };
  all.forEach((f) => {
    const r = f.reason || "other";
    if (counts[r] !== undefined) counts[r] += 1;
    else counts.other += 1;
  });
  Object.entries(counts).forEach(([k, v]) => {
    const el = $(`cf-${k}`);
    if (el) el.textContent = String(v);
  });

  const list = $("cloud-failed-list");
  const empty = $("cloud-failed-empty");
  const visible = visibleCloudFailures();
  if (list) list.innerHTML = visible.map(cloudFailureRowHtml).join("");
  if (empty) empty.classList.toggle("hidden", all.length > 0 && visible.length > 0);
  if (empty && all.length > 0 && visible.length === 0) {
    empty.classList.remove("hidden");
  }

  const syncing = Boolean(state.env?.cloudSync?.syncing);
  if ($("btn-cloud-failed-retry-all")) $("btn-cloud-failed-retry-all").disabled = syncing || all.length === 0;
  if ($("btn-cloud-failed-clear")) $("btn-cloud-failed-clear").disabled = all.length === 0;
}

function renderFailed() {
  const items = visibleFailures();
  els.failedList.innerHTML = items.map(failureRowHtml).join("");
  const pending = pendingFailures();
  const cloudAll = Array.isArray(state.env?.cloudSync?.failures) ? state.env.cloudSync.failures : [];
  const totalCombined = pending.length + cloudAll.length;

  els.failedEmpty.classList.toggle("hidden", pending.length > 0);
  if ($("failed-tab-dl-count")) $("failed-tab-dl-count").textContent = String(pending.length);
  if ($("failed-tab-cloud-count")) $("failed-tab-cloud-count").textContent = String(cloudAll.length);
  els.failedCount.textContent = String(totalCombined);
  els.failedCount.classList.toggle("count-zero", totalCombined === 0);

  const byReason = {
    all: pending.length,
    disk_full: 0,
    account_unavailable: 0,
    config_error: 0,
    timeout: 0,
    network: 0,
    forbidden: 0,
    exhausted: 0,
  };
  pending.forEach((f) => {
    if (f.reason === "account_suspended" || f.reason === "account_not_found" || f.reason === "notfound") {
      byReason.account_unavailable += 1;
    } else if (byReason[f.reason] !== undefined) {
      byReason[f.reason] += 1;
    }
    if (isExhausted(f)) byReason.exhausted += 1;
  });
  $("f-all").textContent = byReason.all;
  if ($("f-disk_full")) $("f-disk_full").textContent = byReason.disk_full;
  if ($("f-account_unavailable")) $("f-account_unavailable").textContent = byReason.account_unavailable;
  if ($("f-config_error")) $("f-config_error").textContent = byReason.config_error;
  $("f-timeout").textContent = byReason.timeout;
  $("f-network").textContent = byReason.network;
  $("f-forbidden").textContent = byReason.forbidden;
  $("f-exhausted").textContent = byReason.exhausted;

  [["file", "fsort-file-arrow"], ["reason", "fsort-reason-arrow"], ["tries", "fsort-tries-arrow"]].forEach(([key, id]) => {
    const el = $(id);
    if (el) el.textContent = state.failedSortKey === key ? (state.failedSortDir === 1 ? "▲" : "▼") : "";
  });

  const retryable = retryableFailures();
  els.btnFailedRetry.disabled = retryable.length === 0;
  els.btnFailedRetryLabel.textContent = retryable.length > 0 ? `重试全部（${retryable.length}）` : "没有可重试项";
  els.btnFailedRetrySelected.disabled = state.failedSelected.size === 0;
  els.btnFailedDiscard.disabled = state.failedSelected.size === 0;
  const visibleIds = items.map((f) => f.id);
  els.failedSelectAll.checked = visibleIds.length > 0 && visibleIds.every((id) => state.failedSelected.has(id));

  renderCloudFailures();
}

async function retryFailures(ids, auto) {
  if (drawerId !== null) closeDrawer();
  const targets = state.failures.filter((f) => ids.includes(f.id) && f.status === "failed");
  const usable = targets.filter((f) => !isExhausted(f));
  if (!usable.length) {
    toast("所选文件已达重试上限或不可重试", "warn");
    return;
  }
  const data = await postState("/api/retry", { ids: usable.map((f) => f.id) });
  if (!data) return;
  state.failedSelected.clear();
  startPolling();
  if (!auto) toast(`已重新排队 ${data.queued || 0} 个文件`, "ok");
}

function setView(view) {
  state.view = ["accounts", "logs", "failed"].includes(view) ? view : "accounts";
  document.body.dataset.view = state.view;
  const map = { accounts: "view-accounts", logs: "view-logs", failed: "view-failed" };
  Object.entries(map).forEach(([key, id]) => {
    const on = key === state.view;
    $(id)?.classList.toggle("active", on);
    $(id)?.setAttribute("aria-selected", String(on));
    if ($(id)) $(id).tabIndex = on ? 0 : -1;
  });
  $("accounts-view")?.classList.toggle("hidden", state.view !== "accounts");
  $("logs-view")?.classList.toggle("hidden", state.view !== "logs");
  $("failed-view")?.classList.toggle("hidden", state.view !== "failed");

  if (state.view === "logs") {
    state.logUnread = false;
    fetchLogs().then(renderLogs);
  }
  syncGlobalSearchForContext();
  render();
}

/* ---------- Settings, Duration Filter & Cloud Sync UI ---------- */

function syncDurationUI() {
  const s = state.settings;
  const mediaType = s.mediaType || "all";
  const isImagesOnly = mediaType === "images";
  const enabled = Boolean(s.durationFilterEnabled) && !isImagesOnly;
  const totalSec = clampInt(Number(s.maxVideoDuration), 5, 7200, 60);
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;

  document.querySelectorAll(".seg-btn[data-media-type]").forEach((btn) => {
    const active = btn.dataset.mediaType === mediaType;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-pressed", String(active));
  });

  els.setDurationEnabled.checked = Boolean(s.durationFilterEnabled);
  els.setDurationEnabled.disabled = isImagesOnly;
  els.durationControls.classList.toggle("is-disabled", !enabled);
  els.durationControls.querySelectorAll("button, input").forEach((c) => { c.disabled = !enabled; });

  if (document.activeElement !== els.durMin) els.durMin.value = String(mins);
  if (document.activeElement !== els.durSec) els.durSec.value = String(secs);
  if (document.activeElement !== els.durSlider) els.durSlider.value = String(Math.min(600, totalSec));
  els.durTotalBadge.textContent = `= ${totalSec} 秒 · --max-duration ${totalSec}`;

  document.querySelectorAll(".preset-btn[data-duration-preset]").forEach((btn) => {
    const active = enabled && Number(btn.dataset.durationPreset) === totalSec;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-pressed", String(active));
  });

  const summaryLabel = describeFilter(s);
  const hasAny = Boolean(summaryLabel);
  els.filterStatusTag.textContent = summaryLabel || "不限";
  els.filterStatusTag.classList.toggle("tag-accent", hasAny);

  const ruleBox = els.filterRuleSummary;
  ruleBox.classList.toggle("is-active", hasAny);
  if (isImagesOnly) ruleBox.textContent = "仅下载图片，视频将跳过且不写入已下载档案";
  else if (mediaType === "videos" && enabled) ruleBox.textContent = `仅下载 ≤ ${formatDuration(totalSec)} 的视频，超时视频不写入档案`;
  else if (mediaType === "videos") ruleBox.textContent = "仅下载视频，不限制单条视频时长";
  else if (enabled) ruleBox.textContent = `下载全部图片 + 时长 ≤ ${formatDuration(totalSec)} 的视频`;
  else ruleBox.textContent = "未启用过滤：抓取账号全部图片与全部时长视频";

  document.querySelectorAll(".cmd-chip[data-quick-preset]").forEach((btn) => {
    const p = btn.dataset.quickPreset;
    const isOn = (p === "short-video" && mediaType === "videos" && enabled && totalSec === 60)
      || (p === "videos" && mediaType === "videos" && !enabled)
      || (p === "images" && mediaType === "images");
    btn.classList.toggle("active", isOn);
    btn.setAttribute("aria-pressed", String(isOn));
  });
}

function syncSettingsInputs() {
  const s = state.settings;
  if (document.activeElement !== els.setOutput) els.setOutput.value = s.output || DEFAULTS.output;
  if (document.activeElement !== els.setCookies) els.setCookies.value = s.cookies || DEFAULTS.cookies;
  els.setCookiesBrowser.value = s.cookiesBrowser || "chrome";
  const isBrowser = s.cookiesSource === "browser" && !state.env?.cloudMode;
  $("cookies-file-box").classList.toggle("hidden", isBrowser);
  $("cookies-browser-box").classList.toggle("hidden", !isBrowser);

  els.setProxyMode.value = s.proxyMode || "off";
  if (document.activeElement !== els.setProxyAddr) els.setProxyAddr.value = s.proxyAddr || DEFAULTS.proxyAddr;
  els.setProxyAddr.classList.toggle("hidden", s.proxyMode !== "manual");

  els.setIncremental.checked = s.incremental !== false;
  if (document.activeElement !== els.setStopAfterSkips) els.setStopAfterSkips.value = s.stopAfterSkips ?? 20;
  els.setStopAfterSkips.disabled = !els.setIncremental.checked;

  if (document.activeElement !== els.setLimit) els.setLimit.value = s.limit ?? 0;
  if (document.activeElement !== els.setConcurrency) els.setConcurrency.value = s.concurrency ?? 2;
  els.setMediaOnly.checked = s.mediaOnly !== false;
  if (document.activeElement !== els.setMaxRetries) els.setMaxRetries.value = s.maxRetries ?? 3;
  if (els.setDiskReserveGb && document.activeElement !== els.setDiskReserveGb) {
    els.setDiskReserveGb.value = s.diskReserveGb ?? 3;
  }
  if (els.setDiskReservePct && document.activeElement !== els.setDiskReservePct) {
    els.setDiskReservePct.value = s.diskReservePercent ?? 10;
  }
  els.setAutoRetry.checked = Boolean(s.autoRetry);

  els.setCloudEnabled.checked = Boolean(s.cloudSyncEnabled);
  els.setCloudDeleteLocal.checked = s.cloudSyncDeleteLocal !== false;
  if (document.activeElement !== els.setCloudTarget) els.setCloudTarget.value = s.cloudSyncTarget || "gdrive:X_Download";
  const activeProf = s.cloudSyncProfile || "balanced";
  document.querySelectorAll("[data-cloud-profile]").forEach((btn) => {
    const on = btn.dataset.cloudProfile === activeProf;
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-pressed", String(on));
  });

  const per = s.layout !== "flat";
  $("layout-per-user").classList.toggle("active", per);
  $("layout-flat").classList.toggle("active", !per);
  $("layout-per-user").setAttribute("aria-pressed", String(per));
  $("layout-flat").setAttribute("aria-pressed", String(!per));

  syncDurationUI();
  renderCmdPreview();
}

function readSettingsFromInputs() {
  const minVal = clampInt(Number(els.durMin.value), 0, 120, 1);
  const secVal = clampInt(Number(els.durSec.value), 0, 59, 0);
  const totalDur = clampInt(minVal * 60 + secVal, 5, 7200, 60);

  state.settings = {
    ...state.settings,
    output: els.setOutput.value.trim() || DEFAULTS.output,
    cookies: els.setCookies.value.trim() || DEFAULTS.cookies,
    cookiesBrowser: els.setCookiesBrowser.value || "chrome",
    proxyMode: els.setProxyMode.value,
    proxyAddr: els.setProxyAddr.value.trim() || DEFAULTS.proxyAddr,
    limit: clampInt(Number(els.setLimit.value), 0, 10000, 0),
    concurrency: clampInt(Number(els.setConcurrency.value), 1, 5, 2),
    mediaOnly: els.setMediaOnly.checked,
    maxRetries: clampInt(Number(els.setMaxRetries.value), 1, 5, 3),
    diskReserveGb: els.setDiskReserveGb ? clampInt(Number(els.setDiskReserveGb.value), 3, 500, 3) : (state.settings.diskReserveGb ?? 3),
    diskReservePercent: els.setDiskReservePct ? clampInt(Number(els.setDiskReservePct.value), 10, 50, 10) : (state.settings.diskReservePercent ?? 10),
    autoRetry: els.setAutoRetry.checked,
    incremental: els.setIncremental.checked,
    stopAfterSkips: clampInt(Number(els.setStopAfterSkips.value), 0, 500, 20),
    durationFilterEnabled: els.setDurationEnabled.checked,
    maxVideoDuration: totalDur,
    cloudSyncEnabled: els.setCloudEnabled.checked,
    cloudSyncDeleteLocal: els.setCloudDeleteLocal.checked,
    cloudSyncTarget: els.setCloudTarget.value.trim() || "gdrive:X_Download",
  };
}

async function commitSettings(patch) {
  if (patch) state.settings = { ...state.settings, ...patch };
  syncSettingsInputs();
  renderEnvChips();
  render();
  await postState("/api/settings", state.settings);
}

function renderCmdPreview() {
  const s = state.settings;
  const lines = ["xdl <用户名>"];
  if (!state.env?.cloudMode) {
    lines.push(`  -o "${s.output}"`);
    lines.push(`  --cookies "${s.cookies}"`);
  }
  if (s.proxyMode === "manual") lines.push(`  --proxy ${s.proxyAddr}`);
  if (s.proxyMode === "off") lines.push("  --no-proxy");
  if (s.limit > 0) lines.push(`  --limit ${s.limit}`);
  if (s.mediaOnly) lines.push("  --media-only");
  if (s.mediaType === "videos") lines.push("  --videos-only");
  else if (s.mediaType === "images") lines.push("  --images-only");
  const maxDur = effectiveMaxDuration(s);
  if (maxDur > 0) lines.push(`  --max-duration ${maxDur}`);
  if (!s.incremental) lines.push("  --full");
  else if (s.stopAfterSkips > 0) lines.push(`  --stop-after-skips ${s.stopAfterSkips}`);
  els.cmdPreview.textContent = lines.join(" \\\n");
}

function renderEnvChips() {
  const env = state.env || {};

  const ckChip = $("env-cookies");
  if (ckChip) {
    ckChip.querySelector(".dot").className = "dot " + (env.cookiesFound ? "dot-ok" : "dot-bad");
    $("env-cookies-text").textContent = env.cookiesFound ? "Cookie 已配置" : "未配置 Cookie";
  }
  const ckTag = $("cookie-status-tag");
  if (ckTag) {
    ckTag.textContent = env.cookiesFound ? "已就绪" : "未配置";
    ckTag.className = "tag " + (env.cookiesFound ? "tag-ok" : "tag-bad");
  }

  const proxy = $("env-proxy");
  if (proxy) {
    const mode = state.settings.proxyMode;
    let proxyText = env.cloudMode ? "香港直连" : "直连模式";
    let proxyClass = "dot-ok";
    if (mode === "manual") { proxyText = "手动代理"; proxyClass = "dot-ok"; }
    else if (mode === "auto") {
      proxyText = env.proxyOnline ? "代理在线" : "直连模式";
      proxyClass = env.proxyOnline ? "dot-ok" : "dot-warn";
    }
    proxy.querySelector(".dot").className = "dot " + proxyClass;
    $("env-proxy-text").textContent = proxyText;
  }

  const cs = env.cloudSync || {};
  const prog = cs.progress || {};
  const failedCount = Number(cs.failedCount || 0);
  const pct = Math.round(Number(prog.percent || 0));
  const cloudChip = $("env-cloud");
  if (cloudChip) {
    const cloudDot = cloudChip.querySelector(".dot");
    if (cs.syncing) {
      cloudDot.className = "dot dot-cloud";
      if (prog.phase === "uploading") {
        const spd = prog.speedBps > 0 ? ` · ${formatSpeed(prog.speedBps)}` : "";
        $("env-cloud-text").textContent = `同步 ${pct}%${spd}`;
      } else {
        $("env-cloud-text").textContent = prog.phaseLabel || "云盘同步中…";
      }
    } else if (failedCount > 0) {
      cloudDot.className = "dot dot-bad";
      $("env-cloud-text").textContent = `云盘失败 ${failedCount} 项`;
    } else if (!cs.targetConfigured) {
      cloudDot.className = "dot dot-warn";
      $("env-cloud-text").textContent = "Drive 未授权";
    } else if (state.settings.cloudSyncEnabled) {
      cloudDot.className = "dot dot-cloud";
      $("env-cloud-text").textContent = "Drive 自动同步";
    } else {
      cloudDot.className = "dot dot-ok";
      $("env-cloud-text").textContent = "Drive 已连接";
    }
  }

  if (els.cloudStatusTag) {
    if (cs.syncing) { els.cloudStatusTag.textContent = `同步中 ${pct}%`; els.cloudStatusTag.className = "tag tag-accent"; }
    else if (failedCount > 0) { els.cloudStatusTag.textContent = `失败 ${failedCount} 项`; els.cloudStatusTag.className = "tag tag-bad"; }
    else if (!cs.targetConfigured) { els.cloudStatusTag.textContent = "待授权"; els.cloudStatusTag.className = "tag tag-warn"; }
    else if (state.settings.cloudSyncEnabled) { els.cloudStatusTag.textContent = "自动同步中"; els.cloudStatusTag.className = "tag tag-ok"; }
    else { els.cloudStatusTag.textContent = "已连接 (未开启)"; els.cloudStatusTag.className = "tag"; }
  }

  els.cloudSetupGuide?.classList.toggle("hidden", Boolean(cs.targetConfigured));
  if ($("btn-cloud-run")) $("btn-cloud-run").disabled = Boolean(cs.syncing);
  const openDriveBtn = $("btn-cloud-open-drive");
  if (openDriveBtn) {
    const folderUrl = String(cs.folderUrl || "");
    openDriveBtn.classList.toggle("hidden", !folderUrl);
    if (folderUrl) openDriveBtn.href = folderUrl;
  }

  const verifiedCount = Number(cs.verifiedCount || 0);
  const verifiedBytes = Number(cs.verifiedBytes || 0);
  const verifiedTail = verifiedCount > 0 ? ` · 云端档案共 ${verifiedCount} 个 (${formatBytes(verifiedBytes)})` : "";
  const last = cs.lastSync || {};
  if (els.cloudSyncSummary) {
    if (cs.syncing) {
      const liveParts = [prog.phaseLabel || "正在同步至 Google Drive"];
      if (prog.totalFiles > 0) liveParts.push(`${prog.doneFiles || 0}/${prog.totalFiles} 文件`);
      if (prog.speedBps > 0) liveParts.push(formatSpeed(prog.speedBps));
      els.cloudSyncSummary.textContent = liveParts.join(" · ");
      els.cloudSyncSummary.classList.add("is-active");
    } else if (last.at && last.summary) {
      const baseSummary = `${last.at} · ${last.summary}`;
      els.cloudSyncSummary.textContent = verifiedCount > 0 && !String(last.summary).includes("核对")
        ? `${baseSummary}${verifiedTail}`
        : (verifiedCount > 0 && verifiedBytes > 0 ? `${baseSummary}（共 ${formatBytes(verifiedBytes)}）` : baseSummary);
      els.cloudSyncSummary.classList.toggle("is-active", last.status === "ok");
    } else if (cs.targetConfigured) {
      const baseText = state.settings.cloudSyncEnabled
        ? `每次下载完成后自动同步至 ${state.settings.cloudSyncTarget}`
        : "Google Drive 已连接，打开上方开关即可自动同步并释放空间";
      els.cloudSyncSummary.textContent = `${baseText}${verifiedTail}`;
      els.cloudSyncSummary.classList.toggle("is-active", Boolean(state.settings.cloudSyncEnabled));
    } else {
      els.cloudSyncSummary.textContent = "完成服务器 rclone 授权后即可开启“自动同步到云盘”";
      els.cloudSyncSummary.classList.remove("is-active");
    }
  }

  const st = env.storage || {};
  if (st.totalBytes > 0) {
    const freeStr = formatBytes(st.freeBytes);
    const usedPct = Math.min(100, Math.round(((st.totalBytes - st.freeBytes) / st.totalBytes) * 100));
    if ($("env-storage-text")) $("env-storage-text").textContent = `余 ${freeStr}`;
    if ($("storage-free-label")) $("storage-free-label").textContent = `${freeStr} 可用 / ${formatBytes(st.totalBytes)}`;
    if ($("storage-fill")) $("storage-fill").style.transform = `scaleX(${usedPct / 100})`;
    if ($("storage-detail-label")) $("storage-detail-label").textContent = st.outputDir || "/opt/X_Download/downloads";
  }
  if ($("storage-usage-line")) {
    const pBytes = Number(st.pendingUploadBytes || 0);
    const pFiles = Number(st.pendingUploadFiles || 0);
    const aBytes = Number(st.activeDownloadBytes || 0);
    const aFiles = Number(st.activeDownloadFiles || 0);
    const resBytes = Number(st.reserveBytes || 0);
    $("storage-usage-line").textContent = `待上传 ${formatBytes(pBytes)} (${pFiles} 文件) · 下载中 ${formatBytes(aBytes)} (${aFiles} 文件)` + (resBytes > 0 ? ` · 预留 ${formatBytes(resBytes)}` : "");
  }

  const store = env.store || {};
  if ($("store-badge")) $("store-badge").textContent = store.ready ? `${Number(store.media) || 0} 归档` : "扫描中…";

  const thumbs = env.thumbs || {};
  const thumbBtn = $("btn-backfill-thumbs");
  if (thumbBtn) {
    const missingThumbs = Number(thumbs.missing || 0);
    const thumbBusy = Boolean(thumbs.backfilling);
    const showThumbBtn = thumbBusy || (missingThumbs > 0 && Boolean(thumbs.ffmpeg));
    thumbBtn.classList.toggle("hidden", !showThumbBtn);
    thumbBtn.disabled = thumbBusy;
    thumbBtn.textContent = thumbBusy ? "生成缩略图中…" : `补全缩略图 (${missingThumbs})`;
  }

  const filterChip = $("env-filter");
  const filtText = describeFilter(state.settings);
  if (filterChip) {
    if (filtText) {
      $("env-filter-text").textContent = filtText;
      filterChip.classList.remove("hidden");
    } else {
      filterChip.classList.add("hidden");
    }
  }

  if ($("server-url-text")) $("server-url-text").textContent = window.location.host || "XDL";
}

function renderDiskBackpressureUI() {
  const st = state.env?.storage || {};
  const cs = state.env?.cloudSync || {};
  const freeBytes = Number(st.freeBytes || 0);
  const totalBytes = Number(st.totalBytes || 0);
  const reserveBytes = Number(st.reserveBytes || 0);
  const pendingBytes = Number(st.pendingUploadBytes || 0);
  const pendingFiles = Number(st.pendingUploadFiles || 0);
  const activeBytes = Number(st.activeDownloadBytes || 0);
  const activeFiles = Number(st.activeDownloadFiles || 0);
  const partFiles = Number(st.activePartFiles || 0);

  if ($("dm-free")) {
    if (totalBytes > 0) {
      const reserveTxt = reserveBytes > 0 ? ` · 预留 ${formatBytes(reserveBytes)}` : "";
      $("dm-free").textContent = `${formatBytes(freeBytes)} / ${formatBytes(totalBytes)}${reserveTxt}`;
    } else {
      $("dm-free").textContent = "—";
    }
    $("dm-free").classList.toggle("is-low", Boolean(st.lowSpace || state.diskPaused));
  }
  if ($("dm-pending")) {
    $("dm-pending").textContent = `${formatBytes(pendingBytes)} (${pendingFiles} 文件)`;
  }
  if ($("dm-active")) {
    const partHint = partFiles > 0 ? ` · ${partFiles} .part` : "";
    $("dm-active").textContent = `${formatBytes(activeBytes)} (${activeFiles} 文件${partHint})`;
  }

  const banner = $("disk-pause-banner");
  if (banner) {
    const show = Boolean(state.diskPaused || st.diskPaused);
    banner.classList.toggle("hidden", !show);
    if (show) {
      const reason = state.diskPauseReason || st.diskPauseReason || "磁盘可用空间低于安全预留阈值";
      if ($("dpb-title")) $("dpb-title").textContent = reason;
      if ($("dpb-meta")) {
        $("dpb-meta").textContent = totalBytes > 0
          ? `剩余 ${formatBytes(freeBytes)} / 预留 ${formatBytes(reserveBytes)}`
          : "";
      }
      if ($("dpb-sub")) {
        const cond = st.autoResumeCondition || `剩余空间 ≥ ${formatBytes(Number(st.resumeBytes || reserveBytes))}`;
        $("dpb-sub").textContent = `自动恢复条件：${cond}（已保留 .part 断点，不消耗重试次数）`;
      }
      if ($("btn-dpb-sync")) $("btn-dpb-sync").disabled = Boolean(cs.syncing);
    }
  }
}

function formatRelativeHeartbeat(raw) {
  if (raw === null || raw === undefined || raw === "") return "—";
  let ms = NaN;
  const text = String(raw).trim();
  if (!text) return "—";
  if (/^\d+(?:\.\d+)?$/.test(text)) {
    const num = Number(text);
    ms = num > 1e12 ? num : num * 1000;
  } else {
    ms = Date.parse(text);
  }
  if (!Number.isFinite(ms) || ms <= 0) return "—";
  const diffSec = Math.max(0, Math.floor((Date.now() - ms) / 1000));
  if (diffSec < 10) return "刚刚";
  if (diffSec < 60) return `${diffSec}秒前`;
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}分钟前`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}小时前`;
  return `${Math.floor(diffSec / 86400)}天前`;
}

function renderWorkerNodesUI() {
  const wn = state.workerNodes || {};
  const nodes = wn.nodes || {};
  const flex = nodes.flexus || {};
  const alt = nodes.altare || {};
  const altEnabled = Boolean(wn.altareEnabled ?? alt.enabled);
  const altPaused = Boolean(wn.altarePaused ?? alt.dispatchPaused);

  const flexOnline = flex.online !== false;
  if ($("node-flexus-dot")) {
    $("node-flexus-dot").className = flexOnline ? "dot dot-ok" : "dot dot-bad";
  }
  if ($("node-flexus-status")) {
    $("node-flexus-status").textContent = flexOnline ? "在线" : "离线";
    $("node-flexus-status").className = flexOnline ? "tag tag-ok wn-badge" : "tag tag-bad wn-badge";
  }
  if ($("node-flexus-hb")) {
    $("node-flexus-hb").textContent = `心跳 ${formatRelativeHeartbeat(flex.lastHeartbeatAt)}`;
  }
  if ($("node-flexus-sync")) {
    $("node-flexus-sync").classList.toggle("hidden", !Boolean(wn.syncInProgress));
  }
  const flexCounts = flex.counts || {};
  if ($("node-flexus-pending")) $("node-flexus-pending").textContent = String(Number(flexCounts.pending || 0));
  if ($("node-flexus-running")) $("node-flexus-running").textContent = String(Number(flexCounts.running || 0));
  if ($("node-flexus-completed")) $("node-flexus-completed").textContent = String(Number(flexCounts.completed || 0));
  if ($("node-flexus-failed")) $("node-flexus-failed").textContent = String(Number(flexCounts.failed || 0));

  const altOnline = Boolean(altEnabled && alt.online);
  if ($("node-altare-dot")) {
    let dotCls = "dot";
    if (altEnabled) {
      if (!altOnline) dotCls = "dot dot-bad";
      else if (altPaused) dotCls = "dot dot-warn";
      else dotCls = "dot dot-ok";
    }
    $("node-altare-dot").className = dotCls;
  }
  if ($("node-altare-status")) {
    const badge = $("node-altare-status");
    if (!altEnabled) {
      badge.textContent = "未启用";
      badge.className = "tag wn-badge";
    } else if (!altOnline) {
      badge.textContent = "离线";
      badge.className = "tag tag-bad wn-badge";
    } else if (altPaused) {
      badge.textContent = "已暂停派单";
      badge.className = "tag tag-warn wn-badge";
    } else {
      badge.textContent = "在线";
      badge.className = "tag tag-ok wn-badge";
    }
    badge.title = alt.lastError ? `最近错误: ${alt.lastError}` : "";
  }
  if ($("node-altare-hb")) {
    $("node-altare-hb").textContent = `心跳 ${formatRelativeHeartbeat(alt.lastHeartbeatAt)}`;
  }
  const altCounts = alt.counts || {};
  if ($("node-altare-pending")) $("node-altare-pending").textContent = String(Number(altCounts.pending || 0));
  if ($("node-altare-running")) $("node-altare-running").textContent = String(Number(altCounts.running || 0));
  if ($("node-altare-completed")) $("node-altare-completed").textContent = String(Number(altCounts.completed || 0));
  if ($("node-altare-failed")) $("node-altare-failed").textContent = String(Number(altCounts.failed || 0));

  const pauseBtn = $("btn-altare-pause-toggle");
  if (pauseBtn) {
    pauseBtn.disabled = !altEnabled || pauseBtn.dataset.busy === "1";
    pauseBtn.textContent = altPaused ? "恢复 Altare 派单" : "暂停 Altare 派单";
    pauseBtn.classList.toggle("is-paused", altPaused);
    pauseBtn.title = altEnabled
      ? (altPaused ? "恢复向 Altare 派发新任务（不影响运行中 batch）" : "暂停向 Altare 派发新任务（不影响运行中 batch）")
      : "Altare 节点未启用（不影响运行中 batch）";
  }

  const disabledStrip = $("disabled-accounts-strip");
  if (disabledStrip) {
    const disabledList = Array.isArray(wn.disabledAccounts) ? wn.disabledAccounts : [];
    disabledStrip.textContent = "";
    disabledStrip.classList.toggle("hidden", disabledList.length === 0);
    if (disabledList.length > 0) {
      const label = document.createElement("span");
      label.className = "da-label";
      label.textContent = `已自动停用 (${disabledList.length}):`;
      disabledStrip.appendChild(label);

      const listEl = document.createElement("div");
      listEl.className = "da-list";
      for (const acct of disabledList) {
        const uname = String(acct.username || "").trim();
        if (!uname) continue;
        const pill = document.createElement("span");
        pill.className = "da-pill";
        const reason = String(acct.disabledReason || acct.lastProbeError || "").trim();
        const failCount = Number(acct.consecutiveProbeFailures || 0);
        pill.title = reason ? `${reason} (连续失败 ${failCount} 次)` : `连续失败 ${failCount} 次`;

        const nameSpan = document.createElement("span");
        nameSpan.className = "mono";
        nameSpan.textContent = `@${uname}`;
        pill.appendChild(nameSpan);

        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn ghost btn-sm da-enable-btn";
        btn.textContent = "重新启用";
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          try {
            const res = await postState("/api/accounts/enable", { username: uname });
            if (res && res.ok !== false) {
              toast(`已重新启用 @${uname}`, "ok");
            }
          } finally {
            btn.disabled = false;
          }
        });
        pill.appendChild(btn);
        listEl.appendChild(pill);
      }
      disabledStrip.appendChild(listEl);
    }
  }
}

function renderCloudSyncUI() {
  const cs = state.env?.cloudSync || {};
  const prog = cs.progress || {};
  const syncing = Boolean(cs.syncing);
  const failedCount = Number(cs.failedCount || 0);
  const last = cs.lastSync || {};
  const pct = Math.max(0, Math.min(100, Number(prog.percent) || 0));
  const pctInt = Math.round(pct);
  const phaseMap = {
    scanning: "扫描中",
    thumbs: "缩略图",
    uploading: "上传中",
    reconciling: "核对中",
  };
  const phaseText = phaseMap[prog.phase] || "同步中";

  const metaParts = [];
  if (prog.totalFiles > 0) metaParts.push(`${prog.doneFiles || 0}/${prog.totalFiles} 文件`);
  if (prog.totalBytes > 0) metaParts.push(`${formatBytes(prog.bytes || 0)}/${formatBytes(prog.totalBytes)}`);
  else if (prog.reconcileTotal > 0) metaParts.push(`目录 ${prog.reconcileDone || 0}/${prog.reconcileTotal}`);
  if (prog.speedBps > 0) metaParts.push(formatSpeed(prog.speedBps));
  if (prog.etaSec !== null && prog.etaSec !== undefined && prog.phase === "uploading") {
    metaParts.push(`剩余 ${formatEta(prog.etaSec)}`);
  }
  const metaLine = metaParts.join(" · ");

  const activeFiles = Array.isArray(prog.activeTransfers) ? prog.activeTransfers : [];
  let subLine = "";
  if (activeFiles.length > 0) {
    subLine = `正在上传：${activeFiles.slice(0, 2).map((t) => `${t.name} (${Math.round(t.percent || 0)}%)`).join("、")}${activeFiles.length > 2 ? ` 等 ${activeFiles.length} 个` : ""}`;
  } else if (prog.scope || cs.target) {
    subLine = [prog.scope, cs.target].filter(Boolean).join(" → ");
  }

  // 1. Sidebar live widget
  const sbLive = $("sidebar-sync-live");
  if (sbLive) {
    sbLive.classList.toggle("hidden", !syncing && failedCount === 0);
    if (syncing) {
      sbLive.classList.remove("is-error");
      if ($("sidebar-sync-text")) {
        $("sidebar-sync-text").textContent = prog.phase === "uploading"
          ? `同步中 ${pctInt}%`
          : (prog.phaseLabel || `${phaseText}…`);
      }
      if ($("sidebar-sync-speed")) {
        $("sidebar-sync-speed").textContent = prog.speedBps > 0
          ? formatSpeed(prog.speedBps)
          : (prog.totalFiles > 0 ? `${prog.doneFiles || 0}/${prog.totalFiles}` : "");
      }
      if ($("sidebar-sync-fill")) {
        $("sidebar-sync-fill").style.width = `${Math.max(4, pct)}%`;
      }
    } else if (failedCount > 0) {
      sbLive.classList.add("is-error");
      if ($("sidebar-sync-text")) $("sidebar-sync-text").textContent = `云盘失败 ${failedCount} 项`;
      if ($("sidebar-sync-speed")) $("sidebar-sync-speed").textContent = "查看 →";
    }
  }

  // 2. Downloads view live cloud sync bar
  const bar = $("cloud-sync-bar");
  if (bar) {
    bar.classList.toggle("hidden", !syncing && failedCount === 0);
    if (syncing) {
      bar.classList.remove("is-error");
      if ($("csb-phase")) $("csb-phase").textContent = phaseText;
      if ($("csb-title")) $("csb-title").textContent = prog.phaseLabel || "正在同步至 Google Drive";
      if ($("csb-meta")) $("csb-meta").textContent = metaLine;
      $("csb-track-row")?.classList.remove("hidden");
      if ($("csb-fill")) $("csb-fill").style.width = `${pct}%`;
      if ($("csb-pct")) $("csb-pct").textContent = `${pctInt}%`;
      $("csb-progressbar")?.setAttribute("aria-valuenow", String(pctInt));
      if ($("csb-sub")) $("csb-sub").textContent = subLine;
      $("btn-csb-cancel")?.classList.remove("hidden");
      $("btn-csb-retry")?.classList.add("hidden");
    } else if (failedCount > 0) {
      bar.classList.add("is-error");
      const first = (cs.failures || [])[0] || {};
      if ($("csb-phase")) $("csb-phase").textContent = "同步异常";
      if ($("csb-title")) $("csb-title").textContent = `Google Drive 有 ${failedCount} 个文件上传失败`;
      if ($("csb-meta")) $("csb-meta").textContent = last.at || "";
      $("csb-track-row")?.classList.add("hidden");
      if ($("csb-sub")) {
        const reasonLbl = first.reasonLabel || (CLOUD_FAIL_REASONS[first.reason]?.label) || "同步失败";
        $("csb-sub").textContent = first.filename ? `${first.filename} (${reasonLbl})：${first.error || ""}` : (last.error || "");
      }
      $("btn-csb-cancel")?.classList.add("hidden");
      $("btn-csb-retry")?.classList.remove("hidden");
    }
  }

  // 3. Settings card: speed profile hint, OAuth tip, live box & failure box
  const prof = cs.profile || {};
  if ($("cloud-profile-hint") && prof.transfers) {
    const baseHint = `${prof.transfers} 并发 · ${prof.drive_chunk_size || "32M"} 分片 · ${prof.buffer_size || "8M"} 缓冲`;
    const limitHint = Number(prof.cgroupLimitMb || 0) > 0
      ? ` · 限额 ${prof.cgroupLimitMb}M${prof.memoryCapped ? " (已保护)" : ""}`
      : (prof.memoryCapped ? " (低内存保护)" : "");
    $("cloud-profile-hint").textContent = baseHint + limitHint;
  }

  const cidTip = $("cloud-clientid-tip");
  if (cidTip) {
    const showTip = Boolean(cs.targetConfigured && cs.isDrive);
    cidTip.classList.toggle("hidden", !showTip);
    if (showTip) {
      const hasCid = Boolean(cs.hasCustomClientId);
      cidTip.classList.toggle("is-ok", hasCid);
      cidTip.querySelector(".code-copy-row")?.classList.toggle("hidden", hasCid);
      if ($("cloud-clientid-text")) {
        if (hasCid) {
          $("cloud-clientid-text").textContent = "✅ 已配置个人专属 OAuth Client ID（独立配额高速通道）";
        } else if (Number(last.rateLimitHits || 0) > 0) {
          $("cloud-clientid-text").textContent = `⚠️ 最近同步触发 ${last.rateLimitHits} 次 Google 限流！强烈建议运行下方命令配置免费个人 OAuth Client ID 提速：`;
        } else {
          $("cloud-clientid-text").textContent = "💡 当前使用 rclone 共享 Client ID，多文件上传易受公共限流。建议配置个人免费 OAuth Client ID 提速：";
        }
      }
    }
  }

  const liveBox = $("cloud-live-box");
  if (liveBox) {
    liveBox.classList.toggle("hidden", !syncing);
    if (syncing) {
      if ($("cloud-live-phase")) $("cloud-live-phase").textContent = phaseText;
      if ($("cloud-live-title")) $("cloud-live-title").textContent = `${pctInt}% · ${prog.phaseLabel || "同步中"}`;
      if ($("cloud-live-meta")) $("cloud-live-meta").textContent = metaLine;
      if ($("cloud-live-fill")) $("cloud-live-fill").style.width = `${pct}%`;
      if ($("cloud-live-sub")) $("cloud-live-sub").textContent = subLine;
    }
  }

  const failBox = $("cloud-fail-box");
  if (failBox) {
    failBox.classList.toggle("hidden", syncing || failedCount === 0);
    if (!syncing && failedCount > 0) {
      const first = (cs.failures || [])[0] || {};
      if ($("cloud-fail-title")) $("cloud-fail-title").textContent = `有 ${failedCount} 个文件上传失败`;
      if ($("cloud-fail-sub")) $("cloud-fail-sub").textContent = first.filename ? `示例：${first.filename} · ${first.reasonLabel || "失败"}` : "";
    }
  }
}

/* ---------- Drawers ---------- */

function drawerCountText(item) {
  const total = Number(item.downloadedTotal ?? item.files) || 0;
  if (item.centralQueue) {
    return `本次归档 ${total} 个媒体`;
  }
  const tweets = drawerHistory && drawerHistory.summary ? Number(drawerHistory.summary.tweets) : null;
  let text = `累计 ${total} 个媒体`;
  if (tweets !== null) text += ` · ${tweets} 条推文`;
  return text;
}

function centralCompletedFileRowHtml(file, fallbackDriveUrl = "") {
  const name = String(file.filename || file.name || file.file_id || "媒体文件");
  const link = String(file.web_view_link || file.drive_url || file.cloudUrl || file.url || fallbackDriveUrl || "").trim();
  const size = Number(file.size_bytes ?? file.size) || 0;
  const sizeText = size > 0 ? formatBytes(size) : "";
  const meta = [file.mime_type || "", link ? "Google Drive" : "已归档"].filter(Boolean).join(" · ");
  return `<li class="media-row">
    <span class="media-main">
      <span class="media-name">${escapeHtml(name)}</span>
      <span class="media-meta">${escapeHtml(meta)}${sizeText ? ` · ${escapeHtml(sizeText)}` : ""}</span>
    </span>
    ${link ? `<a class="linkbtn" href="${escapeHtml(link)}" target="_blank" rel="noopener noreferrer">Drive ↗</a>` : `<span class="fsize">${escapeHtml(sizeText || "—")}</span>`}
  </li>`;
}

function mediaRowHtml(file) {
  const name = String(file.filename || "媒体文件");
  const key = String(file.key || "");
  const tweet = String(file.tweetId || "");
  const when = String(file.downloadedAt || "").slice(0, 16);
  const cloudUrl = file.cloudUrl || "";
  const cloudFileId = file.cloudFileId || "";
  const localOk = Boolean(file.localExists);
  const tag = cloudUrl && !localOk ? "Google Drive" : (localOk ? "本地可播" : "已归档");
  const meta = [when, tag].filter(Boolean).join(" · ");
  return `<li><button class="media-row" type="button" data-drawer-act="preview-media" data-key="${escapeHtml(key)}" data-file="${escapeHtml(name)}" data-tweet="${escapeHtml(tweet)}" data-size="${Number(file.size) || 0}" data-cloud-url="${escapeHtml(cloudUrl)}" data-cloud-id="${escapeHtml(cloudFileId)}" data-local="${localOk ? "1" : "0"}">
    <span class="media-main"><span class="media-name">${escapeHtml(name)}</span><span class="media-meta">${escapeHtml(meta)}</span></span>
    <span class="fsize">${formatBytes(file.size)}</span>
  </button></li>`;
}

function centralDrawerStateKey(item) {
  return [
    item.status || "",
    item.queueStatus || "",
    item.assignedNode || "",
    item.driveUrl || "",
    Array.isArray(item.completedFiles) ? item.completedFiles.length : 0,
    item.error || "",
  ].join("|");
}

function refreshDrawer(item) {
  const body = els.drawerBody;
  if (item.centralQueue) {
    const nextKey = centralDrawerStateKey(item);
    if (body.dataset.centralKey !== nextKey) {
      renderDrawer(item);
      return;
    }
  }
  const statusValue = body.querySelector("[data-drawer-status]");
  const progressValue = body.querySelector("[data-drawer-progress]");
  const countsValue = body.querySelector("[data-drawer-counts]");
  if (statusValue) statusValue.textContent = (item.status === "failed" || item.status === "paused_disk_full") && item.error ? `${STATUS_LABEL[item.status] || item.status} · ${item.error}` : (STATUS_LABEL[item.status] || item.status);
  if (progressValue) progressValue.textContent = `${Math.round(item.progress || 0)}%`;
  if (countsValue) countsValue.textContent = drawerCountText(item);
}

function renderDrawer(item) {
  const isCentral = Boolean(item.centralQueue);
  const isTweet = item.taskKind === "tweet";
  const url = (isTweet && item.targetUrl)
    ? item.targetUrl
    : `https://x.com/${item.user}${state.settings.mediaOnly ? "/media" : ""}`;
  const statusLine = (item.status === "failed" || item.status === "paused_disk_full") && item.error ? `${STATUS_LABEL[item.status] || item.status} · ${escapeHtml(item.error)}` : (STATUS_LABEL[item.status] || item.status);

  if (isCentral) {
    els.drawerBody.dataset.centralKey = centralDrawerStateKey(item);
    const nodeLabel = formatNodeLabel(item.assignedNode);
    const completedFiles = Array.isArray(item.completedFiles) ? item.completedFiles : [];
    const nodeRow = nodeLabel ? `<dt>执行节点</dt><dd>${escapeHtml(nodeLabel)}</dd>` : "";
    const driveRow = item.driveUrl
      ? `<dt>Drive 链接</dt><dd><a class="linkbtn" href="${escapeHtml(item.driveUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(item.driveUrl)}</a></dd>`
      : "";
    const tweetIdRow = item.tweetId
      ? `<dt>推文 ID</dt><dd class="mono">${escapeHtml(item.tweetId)}</dd>`
      : "";
    els.drawerBody.innerHTML = `
      <dl class="kv">
        <dt>任务类型</dt><dd>单条推文（非监控）</dd>
        <dt>状态</dt><dd data-drawer-status>${statusLine}</dd>
        <dt>进度</dt><dd data-drawer-progress>${Math.round(item.progress || 0)}%</dd>
        ${tweetIdRow}
        ${nodeRow}
        ${driveRow}
        <dt>归档统计</dt><dd data-drawer-counts>${drawerCountText(item)}</dd>
        <dt>目标页面</dt><dd><a class="linkbtn" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(url)}</a></dd>
      </dl>
      <div class="drawer-section-head">
        <p class="drawer-section-title">云端归档文件</p>
      </div>
      ${completedFiles.length > 0 ? `<ul class="filelist">${completedFiles.map((f) => centralCompletedFileRowHtml(f, item.driveUrl)).join("")}</ul>` : '<p class="drawer-note">暂无云端归档文件记录。</p>'}
      <div class="drawer-actions">
        ${item.driveUrl ? `<a class="btn primary btn-sm" href="${escapeHtml(item.driveUrl)}" target="_blank" rel="noopener noreferrer">打开 Drive ↗</a>` : ""}
        <button class="btn ghost btn-sm" data-drawer-act="view-logs" type="button">查看日志</button>
        ${item.status === "failed" ? '<button class="btn primary btn-sm" data-drawer-act="retry" type="button">重试任务</button>' : ""}
      </div>`;
    return;
  }

  delete els.drawerBody.dataset.centralKey;
  const media = drawerHistoryOpen ? ((drawerHistory && drawerHistory.history) || []) : (Array.isArray(item.recentMedia) ? item.recentMedia : []);
  const filt = item.filterSummary || describeFilter(state.settings) || "不限";
  const scopeRow = isTweet ? `<dt>任务范围</dt><dd>单条推文${item.tweetId ? ` (${escapeHtml(item.tweetId)})` : ""}</dd>` : "";
  const nodeRow = item.assignedNode ? `<dt>执行节点</dt><dd>${escapeHtml(formatNodeLabel(item.assignedNode))}</dd>` : "";
  const driveRow = item.driveUrl
    ? `<dt>Drive 链接</dt><dd><a class="linkbtn" href="${escapeHtml(item.driveUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(item.driveUrl)}</a></dd>`
    : "";

  els.drawerBody.innerHTML = `
    <dl class="kv">
      <dt>状态</dt><dd data-drawer-status>${statusLine}</dd>
      <dt>进度</dt><dd data-drawer-progress>${Math.round(item.progress || 0)}%</dd>
      ${scopeRow}
      ${nodeRow}
      ${driveRow}
      <dt>筛选规则</dt><dd>${escapeHtml(filt)}</dd>
      <dt>归档统计</dt><dd data-drawer-counts>${drawerCountText(item)}</dd>
      <dt>目标页面</dt><dd><a class="linkbtn" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(url)}</a></dd>
    </dl>
    <div class="drawer-section-head">
      <p class="drawer-section-title">${drawerHistoryOpen ? "最近 50 条记录" : "最近下载的媒体"}</p>
      <button class="linkbtn" type="button" data-drawer-act="history-toggle">${drawerHistoryOpen ? "收起" : "查看全部"}</button>
    </div>
    ${media.length > 0 ? `<ul class="filelist">${media.map(mediaRowHtml).join("")}</ul>` : '<p class="drawer-note">暂无媒体记录。</p>'}
    <div class="drawer-actions">
      <button class="btn ghost btn-sm" data-drawer-act="open-folder" type="button">打开文件夹</button>
      <button class="btn ghost btn-sm" data-drawer-act="view-logs" type="button">查看日志</button>
      <a class="btn ghost btn-sm" href="/api/media/zip?user=${encodeURIComponent(item.user)}" download="${escapeHtml(item.user)}_media.zip">打包 ZIP</a>
      <button class="btn ghost btn-sm" data-drawer-act="cloud-sync" type="button">同步到云盘</button>
      ${item.status === "failed" ? '<button class="btn primary btn-sm" data-drawer-act="retry" type="button">重试账号</button>' : ""}
      <button class="btn danger-ghost btn-sm" data-drawer-act="remove" type="button">移出队列</button>
    </div>`;
}

function openDrawer(id) {
  const item = state.queue.find((entry) => entry.id === id);
  if (!item) return;
  if (els.drawer.classList.contains("hidden")) drawerReturnFocus = document.activeElement;
  drawerMode = "account";
  drawerId = id;
  drawerHistory = null;
  drawerHistoryOpen = false;
  els.drawerTitle.textContent = item.centralQueue
    ? `@${item.user} · 单条推文（非监控）`
    : (item.taskKind === "tweet" ? `@${item.user} · 单条推文` : `@${item.user}`);
  renderDrawer(item);
  els.drawer.classList.remove("hidden");
  els.drawerBackdrop.classList.remove("hidden");
  syncOverlayScrollLock();
  $("drawer-close").focus();
  if (item.centralQueue) return;
  api(`/api/history?user=${encodeURIComponent(item.user)}&limit=50`)
    .then((data) => {
      if (drawerMode !== "account" || drawerId !== id || !data) return;
      drawerHistory = data;
      const current = state.queue.find((entry) => entry.id === id);
      if (current) renderDrawer(current);
    })
    .catch(() => {});
}

function openFailureDrawer(failure) {
  if (els.drawer.classList.contains("hidden")) drawerReturnFocus = document.activeElement;
  drawerMode = "failure";
  drawerId = null;
  const reason = REASONS[failure.reason] || REASONS.network;
  const exhausted = isExhausted(failure);
  els.drawerTitle.textContent = failure.name.length > 28 ? `${failure.name.slice(0, 26)}…` : failure.name;
  els.drawerBody.innerHTML = `
    <dl class="kv">
      <dt>博主</dt><dd>@${escapeHtml(failure.user)}</dd>
      <dt>文件名</dt><dd class="mono">${escapeHtml(failure.name)}</dd>
      <dt>失败原因</dt><dd>${reason.label}</dd>
      <dt>错误信息</dt><dd>${escapeHtml(failure.note || "未记录")}</dd>
      <dt>已重试</dt><dd>${failure.tries} / ${state.settings.maxRetries} 次</dd>
    </dl>
    <p class="drawer-note">${escapeHtml(reason.hint)}</p>
    <div class="drawer-actions">
      <button class="btn primary btn-sm" data-fdrawer-act="retry" data-fid="${failure.id}" type="button" ${exhausted || failure.status === "queued" ? "disabled" : ""}>重试此文件</button>
      <button class="btn danger-ghost btn-sm" data-fdrawer-act="discard" data-fid="${failure.id}" type="button">放弃</button>
    </div>`;
  els.drawer.classList.remove("hidden");
  els.drawerBackdrop.classList.remove("hidden");
  syncOverlayScrollLock();
  $("drawer-close").focus();
}

function refreshCloudSyncDrawer() {
  const cs = state.env?.cloudSync || {};
  const prog = cs.progress || {};
  const syncing = Boolean(cs.syncing);
  const failures = Array.isArray(cs.failures) ? cs.failures : [];
  const last = cs.lastSync || {};
  const prof = cs.profile || {};
  const activeTransfers = Array.isArray(prog.activeTransfers) ? prog.activeTransfers : [];
  const pct = Math.max(0, Math.min(100, Number(prog.percent) || 0));
  const prevScroll = els.drawerBody.scrollTop;

  const statusText = syncing
    ? (prog.phaseLabel || "同步中…")
    : (last.summary || (failures.length ? `有 ${failures.length} 个文件待处理` : "空闲"));
  const fileStat = syncing
    ? (prog.totalFiles > 0 ? `${prog.doneFiles || 0} / ${prog.totalFiles} 个 · ${formatBytes(prog.bytes || 0)} / ${formatBytes(prog.totalBytes || 0)}` : "核对中…")
    : (last.at ? `${last.at} · 上传 ${last.uploaded || 0} 个` : "—");
  const speedText = syncing
    ? (prog.speedBps > 0 ? `${formatSpeed(prog.speedBps)} · ETA ${formatEta(prog.etaSec)}` : "测速中…")
    : (last.avgSpeedBps > 0 ? `均速 ${formatSpeed(last.avgSpeedBps)}` : "—");
  const profText = prof.label
    ? `${prof.label} (${prof.transfers} 并发 · ${prof.drive_chunk_size} 分片 · ${prof.buffer_size || "8M"} 缓冲${prof.cgroupLimitMb ? ` · 限额 ${prof.cgroupLimitMb}M` : ""}${prof.memoryCapped ? " · 已保护降级" : ""})`
    : "均衡";
  const oauthText = cs.isDrive
    ? (cs.hasCustomClientId ? "专属 Client ID (高速)" : "共享 Client ID (建议升级)")
    : (cs.targetRemote || "rclone");

  const activeHtml = syncing && activeTransfers.length > 0
    ? `<div class="drawer-section-head"><p class="drawer-section-title">正在上传 (${activeTransfers.length})</p></div>
       <div class="cloud-transfer-list">${activeTransfers.map((t) => {
         const tp = Math.round(Number(t.percent || 0));
         const meta = [formatBytes(t.bytes || 0) + (t.size > 0 ? "/" + formatBytes(t.size) : ""), t.speedBps > 0 ? formatSpeed(t.speedBps) : ""].filter(Boolean).join(" · ");
         return `<div class="cloud-transfer-item">
           <div class="cti-head"><span class="cti-name" title="${escapeHtml(t.relPath || t.name)}">${escapeHtml(t.name)}</span><span class="cti-meta">${tp}%${meta ? " · " + escapeHtml(meta) : ""}</span></div>
           <div class="cloud-mini-track"><div class="cloud-mini-fill" style="width:${tp}%"></div></div>
         </div>`;
       }).join("")}</div>`
    : "";

  const liveProgressHtml = syncing
    ? `<div class="csb-track-row"><div class="csb-track"><div class="csb-fill" style="width:${pct}%"></div></div><span class="csb-pct mono">${Math.round(pct)}%</span></div>`
    : "";

  const oauthTipHtml = (cs.isDrive && !cs.hasCustomClientId)
    ? `<div class="cloud-tip-banner"><p>当前使用 rclone 共享 OAuth Client ID，若遇限流或偏慢，可在服务器运行 <code class="mono">bash /opt/X_Download/setup_gdrive.sh --upgrade-client-id</code> 解除限制。</p></div>`
    : "";

  const failHtml = failures.length > 0
    ? `<div class="drawer-section-head">
         <p class="drawer-section-title">同步失败明细 (${failures.length})</p>
         <button class="linkbtn" type="button" data-csdrawer-act="open-failed-tab">在列表查看</button>
       </div>
       <div class="cloud-transfer-list">${failures.slice(0, 60).map((f) => {
         const info = CLOUD_FAIL_REASONS[f.reason] || CLOUD_FAIL_REASONS.other;
         return `<div class="cloud-drawer-fail">
           <div class="cdf-head">
             <span class="cdf-name">${escapeHtml(f.filename)}</span>
             <span class="reason reason-${escapeHtml(f.reason || "other")}">${escapeHtml(f.reasonLabel || info.label)}</span>
           </div>
           <div class="cdf-err">${escapeHtml(f.error || info.hint)}</div>
           <div class="cdf-foot">
             <span>${escapeHtml([f.user ? "@" + f.user : "", f.size > 0 ? formatBytes(f.size) : "", `已试 ${f.tries || 1} 次`].filter(Boolean).join(" · "))}</span>
             <span>
               <button class="linkbtn" type="button" data-csdrawer-act="retry-one" data-cfid="${f.id}" ${syncing ? "disabled" : ""}>重试</button>
               <button class="linkbtn" type="button" data-csdrawer-act="clear-one" data-cfid="${f.id}">忽略</button>
             </span>
           </div>
         </div>`;
       }).join("")}</div>`
    : '<p class="drawer-note">当前没有 Google Drive 上传失败记录。</p>';

  els.drawerBody.innerHTML = `
    <dl class="kv">
      <dt>当前状态</dt><dd>${escapeHtml(statusText)}</dd>
      <dt>文件进度</dt><dd class="mono">${escapeHtml(fileStat)}</dd>
      <dt>传输速率</dt><dd class="mono">${escapeHtml(speedText)}</dd>
      <dt>速率档位</dt><dd>${escapeHtml(profText)}</dd>
      <dt>OAuth 通道</dt><dd>${escapeHtml(oauthText)}</dd>
      <dt>目标目录</dt><dd class="mono">${escapeHtml(cs.target || state.settings.cloudSyncTarget || "gdrive:X_Download")}</dd>
    </dl>
    ${liveProgressHtml}
    <div class="drawer-actions">
      ${syncing
        ? '<button class="btn danger-ghost btn-sm" data-csdrawer-act="cancel" type="button">停止同步</button>'
        : '<button class="btn primary btn-sm" data-csdrawer-act="sync-now" type="button">同步并核对云盘</button>'}
      ${failures.length > 0 ? `<button class="btn ghost btn-sm" data-csdrawer-act="retry-all" type="button" ${syncing ? "disabled" : ""}>重试全部失败 (${failures.length})</button>` : ""}
      ${failures.length > 0 ? '<button class="btn danger-ghost btn-sm" data-csdrawer-act="clear-all" type="button">清空失败</button>' : ""}
      <button class="btn ghost btn-sm" data-csdrawer-act="go-settings" type="button">云盘设置</button>
    </div>
    ${oauthTipHtml}
    ${activeHtml}
    ${failHtml}`;
  els.drawerBody.scrollTop = prevScroll;
}

function openCloudSyncDrawer() {
  if (els.drawer.classList.contains("hidden")) drawerReturnFocus = document.activeElement;
  drawerMode = "cloud-sync";
  drawerId = null;
  els.drawerTitle.textContent = "Google Drive 同步详情";
  refreshCloudSyncDrawer();
  els.drawer.classList.remove("hidden");
  els.drawerBackdrop.classList.remove("hidden");
  syncOverlayScrollLock();
  $("drawer-close").focus();
}

function closeDrawer() {
  const wasOpen = !els.drawer.classList.contains("hidden");
  const returnFocus = drawerReturnFocus;
  drawerReturnFocus = null;
  drawerMode = "none";
  drawerId = null;
  els.drawer.classList.add("hidden");
  els.drawerBackdrop.classList.add("hidden");
  syncOverlayScrollLock();
  if (wasOpen) restoreFocus(returnFocus);
}

/* ---------- Modals & Toasts ---------- */

function openQuitModal() {
  if (els.closeModal.classList.contains("hidden")) quitReturnFocus = document.activeElement;
  els.closeModal.classList.remove("hidden");
  syncOverlayScrollLock();
  $("btn-modal-cancel").focus();
}

function closeQuitModal() {
  const wasOpen = !els.closeModal.classList.contains("hidden");
  const returnFocus = quitReturnFocus;
  quitReturnFocus = null;
  els.closeModal.classList.add("hidden");
  syncOverlayScrollLock();
  if (wasOpen) restoreFocus(returnFocus);
}

window.__xdlQuitPrompt = function () { openQuitModal(); return false; };

function toast(message, kind) {
  const el = document.createElement("div");
  el.className = `toast${kind ? " " + kind : ""}`;
  el.textContent = message;
  els.toasts.appendChild(el);
  setTimeout(() => el.remove(), 3600);
  return el;
}

/* ---------- Drag Reorder ---------- */

function bindDragReorder() {
  els.queueList.addEventListener("dragstart", (event) => {
    const row = event.target.closest(".qrow");
    if (!row || row.getAttribute("draggable") !== "true") {
      event.preventDefault();
      return;
    }
    dragId = Number(row.dataset.id);
    row.classList.add("dragging");
    event.dataTransfer.effectAllowed = "move";
  });
  els.queueList.addEventListener("dragover", (event) => {
    if (dragId === null) return;
    event.preventDefault();
    const row = event.target.closest(".qrow");
    els.queueList.querySelectorAll(".drop-above, .drop-below").forEach((el) => el.classList.remove("drop-above", "drop-below"));
    if (!row || Number(row.dataset.id) === dragId) return;
    const rect = row.getBoundingClientRect();
    row.classList.add(event.clientY < rect.top + rect.height / 2 ? "drop-above" : "drop-below");
  });
  els.queueList.addEventListener("drop", (event) => {
    if (dragId === null) return;
    event.preventDefault();
    const row = event.target.closest(".qrow");
    if (row) {
      const targetId = Number(row.dataset.id);
      if (targetId !== dragId) {
        const rect = row.getBoundingClientRect();
        const before = event.clientY < rect.top + rect.height / 2;
        const from = state.queue.findIndex((entry) => entry.id === dragId);
        const [moved] = state.queue.splice(from, 1);
        let to = state.queue.findIndex((entry) => entry.id === targetId);
        if (!before) to += 1;
        state.queue.splice(to, 0, moved);
        state.sortKey = null;
        render();
        postState("/api/reorder", { ids: state.queue.filter((entry) => !entry.centralQueue).map((entry) => entry.id) });
      }
    }
    cleanupDrag();
  });
  els.queueList.addEventListener("dragend", cleanupDrag);
}

function cleanupDrag() {
  dragId = null;
  els.queueList.querySelectorAll(".dragging, .drop-above, .drop-below").forEach((el) => el.classList.remove("dragging", "drop-above", "drop-below"));
}

/* ---------- Actions ---------- */

async function startRun() {
  const data = await postState("/api/start");
  if (!data) return;
  startPolling();
  toast(`第 ${state.round} 轮开始下载`, "ok");
}

async function pauseRun() {
  const data = await postState("/api/pause");
  if (!data) return;
  startPolling();
  toast("已暂停，当前任务完成后停止调度", "warn");
}

async function stopRun() {
  const data = await postState("/api/stop");
  if (!data) return;
  await fetchLogs();
  toast("已停止进行中的任务", "warn");
}

function downloadTextFile(filename, content, mime = "text/plain;charset=utf-8") {
  const blob = new Blob([content], { type: mime });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function handleMediaContainerClick(event, listProvider) {
  const actEl = event.target.closest("[data-mact]");
  if (!actEl) return;
  const card = actEl.closest("[data-file]");
  if (!card) return;
  const key = card.dataset.key || "";
  const user = card.dataset.user || "";
  const filename = card.dataset.file || "";
  const list = listProvider();
  const row = list.find((r) => (key && r.key === key) || (r.username === user && r.filename === filename));
  if (!row) return;
  const act = actEl.dataset.mact;
  if (act === "play") {
    openMediaModal(row, list);
  } else if (act === "open-folder") {
    openFolder(row.username);
  } else if (act === "tweet" && row.tweetId) {
    window.open(`https://x.com/${encodeURIComponent(row.username)}/status/${encodeURIComponent(row.tweetId)}`, "_blank", "noopener");
  } else if (act === "trash" && row.cloudFileId) {
    openTrashModal(row);
  }
}

/* ---------- Event Binding ---------- */

function bindEvents() {
  // Theme & Sidebar & Primary Navigation
  $("btn-theme-toggle")?.addEventListener("click", () => applyTheme(state.theme === "dark" ? "light" : "dark"));
  $("btn-sidebar-toggle")?.addEventListener("click", openSidebarDrawer);
  $("btn-sidebar-close")?.addEventListener("click", closeSidebarDrawer);
  $("sidebar-backdrop")?.addEventListener("click", closeSidebarDrawer);

  $("btn-new-download")?.addEventListener("click", () => {
    setNav("downloads");
    setView("accounts");
    switchInputMode("accounts");
    setTimeout(() => els.pasteInput?.focus(), 40);
  });

  document.querySelectorAll("[data-nav]").forEach((btn) => {
    btn.addEventListener("click", () => setNav(btn.dataset.nav));
  });

  // Cloud Refresh buttons
  $("btn-sidebar-refresh-cloud")?.addEventListener("click", triggerCloudRefresh);
  $("btn-top-sync-refresh")?.addEventListener("click", triggerCloudRefresh);
  $("btn-home-refresh")?.addEventListener("click", triggerCloudRefresh);
  $("btn-videos-refresh")?.addEventListener("click", triggerCloudRefresh);

  // Global Top Search Bar
  let searchTimer = null;
  els.globalSearch?.addEventListener("input", () => {
    const val = els.globalSearch.value || "";
    els.btnGlobalSearchClear?.classList.toggle("hidden", !val);
    clearTimeout(searchTimer);
    if (state.nav === "home") {
      if (state.activeFolder) {
        state.folderSearch = val;
        searchTimer = setTimeout(() => loadFolderMedia(true), 240);
      } else {
        state.homeSearch = val;
        renderFolders();
        searchTimer = setTimeout(() => loadFolders(true), 280);
      }
    } else if (state.nav === "videos") {
      state.videosSearch = val;
      searchTimer = setTimeout(() => loadVideos(true), 240);
    } else if (state.nav === "downloads") {
      if (state.view === "logs") {
        state.logSearch = val;
        if (els.logSearch) els.logSearch.value = val;
        renderLogs();
      } else if (state.view === "failed") {
        state.failedSearch = val;
        if (els.failedSearch) els.failedSearch.value = val;
        renderFailed();
      } else {
        state.search = val;
        if (els.search) els.search.value = val;
        render();
      }
    }
  });
  els.btnGlobalSearchClear?.addEventListener("click", () => {
    if (!els.globalSearch) return;
    els.globalSearch.value = "";
    els.globalSearch.dispatchEvent(new Event("input"));
    els.globalSearch.focus();
  });

  // Flexus Traffic Ring & Modal
  $("traffic-ring-btn")?.addEventListener("click", openTrafficModal);
  $("btn-settings-traffic")?.addEventListener("click", openTrafficModal);
  $("traffic-modal-close")?.addEventListener("click", closeTrafficModal);
  els.trafficModal?.addEventListener("click", (e) => { if (e.target === els.trafficModal) closeTrafficModal(); });

  $("traffic-config-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      quotaGb: Number($("traffic-quota-gb").value) || 1024,
      direction: $("traffic-direction").value || "outbound",
      resetDay: clampInt(Number($("traffic-reset-day").value), 1, 28, 1),
    };
    const calRaw = $("traffic-calibrated-gb").value.trim();
    if (calRaw !== "" && Number.isFinite(Number(calRaw))) {
      payload.calibratedUsedGb = Math.max(0, Number(calRaw));
    }
    const btn = $("btn-traffic-save");
    btn.disabled = true;
    try {
      const res = await api("/api/traffic/config", payload);
      if (res?.state) applyServerState(res.state);
      if (res?.traffic) {
        if (!state.env) state.env = {};
        state.env.traffic = res.traffic;
        renderTrafficRing(res.traffic);
      }
      toast("流量配额与校准已保存", "ok");
      closeTrafficModal();
    } catch (error) {
      toast(error.message || "保存流量配置失败", "bad");
    } finally {
      btn.disabled = false;
    }
  });

  $("btn-traffic-reset")?.addEventListener("click", async () => {
    const btn = $("btn-traffic-reset");
    btn.disabled = true;
    try {
      const res = await api("/api/traffic/config", { resetCycle: true });
      if (res?.state) applyServerState(res.state);
      if (res?.traffic) {
        if (!state.env) state.env = {};
        state.env.traffic = res.traffic;
        renderTrafficRing(res.traffic);
      }
      toast("已重置本月流量计数", "ok");
    } catch (error) {
      toast(error.message || "重置失败", "bad");
    } finally {
      btn.disabled = false;
    }
  });

  // View 1: Home (Folders & Drill-Down)
  $("home-sort-by")?.addEventListener("change", (e) => {
    state.homeSortBy = e.target.value || "updated";
    loadFolders(true);
  });
  $("home-sort-dir")?.addEventListener("click", () => {
    state.homeSortDir = state.homeSortDir === "desc" ? "asc" : "desc";
    if ($("home-sort-dir-icon")) $("home-sort-dir-icon").textContent = state.homeSortDir === "asc" ? "↑" : "↓";
    loadFolders(true);
  });

  function setHomeViewMode(mode) {
    state.homeViewMode = mode === "list" ? "list" : "grid";
    const isGrid = state.homeViewMode === "grid";
    [["home-mode-grid", "home-mode-list"], ["home-media-mode-grid", "home-media-mode-list"]].forEach(([gId, lId]) => {
      $(gId)?.classList.toggle("active", isGrid);
      $(lId)?.classList.toggle("active", !isGrid);
      $(gId)?.setAttribute("aria-pressed", String(isGrid));
      $(lId)?.setAttribute("aria-pressed", String(!isGrid));
    });
    if (state.activeFolder) renderFolderMedia();
    else renderFolders();
  }
  $("home-mode-grid")?.addEventListener("click", () => setHomeViewMode("grid"));
  $("home-mode-list")?.addEventListener("click", () => setHomeViewMode("list"));
  $("home-media-mode-grid")?.addEventListener("click", () => setHomeViewMode("grid"));
  $("home-media-mode-list")?.addEventListener("click", () => setHomeViewMode("list"));

  $("home-folders-container")?.addEventListener("click", async (event) => {
    const updBtn = event.target.closest("[data-fact='update-user']");
    if (updBtn) {
      event.stopPropagation();
      const user = updBtn.dataset.user;
      if (!user) return;
      await addToQueue([user]);
      await startRun();
      return;
    }
    if (event.target.closest("a")) return;
    const card = event.target.closest("[data-folder-user]");
    if (card) openFolder(card.dataset.folderUser);
  });
  $("home-folders-container")?.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    const card = event.target.closest("[data-folder-user]");
    if (card && event.target === card) {
      event.preventDefault();
      openFolder(card.dataset.folderUser);
    }
  });

  $("btn-folder-back")?.addEventListener("click", closeFolder);
  $("btn-folder-update")?.addEventListener("click", async () => {
    if (!state.activeFolder) return;
    await addToQueue([state.activeFolder]);
    await startRun();
  });
  $("btn-folder-clean")?.addEventListener("click", async () => {
    if (!state.activeFolder) return;
    const user = state.activeFolder;
    const res = await postState("/api/media/delete", { user });
    if (res) {
      toast(`已清理 @${user} 的本地缓存文件`, "ok");
      refreshActiveMediaViews();
    }
  });

  document.querySelectorAll("[data-home-kind]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.folderKind = btn.dataset.homeKind || "all";
      document.querySelectorAll("[data-home-kind]").forEach((o) => {
        const on = o === btn;
        o.classList.toggle("active", on);
        o.setAttribute("aria-pressed", String(on));
      });
      loadFolderMedia(true);
    });
  });
  document.querySelectorAll("[data-home-date]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.folderDateRange = btn.dataset.homeDate || "all";
      document.querySelectorAll("[data-home-date]").forEach((o) => {
        const on = o === btn;
        o.classList.toggle("active", on);
        o.setAttribute("aria-pressed", String(on));
      });
      loadFolderMedia(true);
    });
  });
  $("home-media-sort-by")?.addEventListener("change", (e) => {
    state.folderSortBy = e.target.value || "created";
    loadFolderMedia(true);
  });
  $("home-media-sort-dir")?.addEventListener("click", () => {
    state.folderSortDir = state.folderSortDir === "desc" ? "asc" : "desc";
    if ($("home-media-sort-dir-icon")) $("home-media-sort-dir-icon").textContent = state.folderSortDir === "asc" ? "↑" : "↓";
    loadFolderMedia(true);
  });
  $("btn-home-more")?.addEventListener("click", () => loadFolderMedia(false));
  $("home-media-container")?.addEventListener("click", (e) => handleMediaContainerClick(e, () => state.folderRows));

  // View 2: Videos
  document.querySelectorAll("[data-videos-sort]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.videosSortBy = btn.dataset.videosSort || "created";
      document.querySelectorAll("[data-videos-sort]").forEach((o) => {
        const on = o === btn;
        o.classList.toggle("active", on);
        o.setAttribute("aria-pressed", String(on));
      });
      loadVideos(true);
    });
  });
  $("videos-sort-dir")?.addEventListener("click", () => {
    state.videosSortDir = state.videosSortDir === "desc" ? "asc" : "desc";
    loadVideos(true);
  });
  document.querySelectorAll("[data-videos-date]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.videosDateRange = btn.dataset.videosDate || "all";
      document.querySelectorAll("[data-videos-date]").forEach((o) => {
        const on = o === btn;
        o.classList.toggle("active", on);
        o.setAttribute("aria-pressed", String(on));
      });
      loadVideos(true);
    });
  });
  $("videos-user-filter")?.addEventListener("change", (e) => {
    state.videosUser = e.target.value || "";
    loadVideos(true);
  });
  document.querySelectorAll("[data-videos-storage]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.videosStorage = btn.dataset.videosStorage || "all";
      document.querySelectorAll("[data-videos-storage]").forEach((o) => {
        const on = o === btn;
        o.classList.toggle("active", on);
        o.setAttribute("aria-pressed", String(on));
      });
      loadVideos(true);
    });
  });
  $("videos-mode-grid")?.addEventListener("click", () => {
    state.videosViewMode = "grid";
    $("videos-mode-grid").classList.add("active");
    $("videos-mode-list").classList.remove("active");
    $("videos-mode-grid").setAttribute("aria-pressed", "true");
    $("videos-mode-list").setAttribute("aria-pressed", "false");
    renderVideos();
  });
  $("videos-mode-list")?.addEventListener("click", () => {
    state.videosViewMode = "list";
    $("videos-mode-list").classList.add("active");
    $("videos-mode-grid").classList.remove("active");
    $("videos-mode-list").setAttribute("aria-pressed", "true");
    $("videos-mode-grid").setAttribute("aria-pressed", "false");
    renderVideos();
  });
  $("btn-videos-more")?.addEventListener("click", () => loadVideos(false));
  $("videos-list")?.addEventListener("click", (e) => handleMediaContainerClick(e, () => state.videosRows));
  $("btn-backfill-thumbs")?.addEventListener("click", async () => {
    const res = await postState("/api/thumbs/backfill", {});
    if (res) {
      startPolling();
      toast("正在后台补全本地微缩略图缓存…", "ok");
    }
  });

  // Env Chips -> Settings Jump
  function jumpToSetting(selector) {
    setNav("settings");
    const target = document.querySelector(selector);
    if (target) setTimeout(() => target.scrollIntoView({ behavior: "smooth", block: "nearest" }), 60);
  }
  $("env-cookies")?.addEventListener("click", () => jumpToSetting("#cookie-panel"));
  $("env-cloud")?.addEventListener("click", () => {
    const cs = state.env?.cloudSync || {};
    if (cs.syncing || Number(cs.failedCount || 0) > 0) openCloudSyncDrawer();
    else jumpToSetting("#cloud-panel");
  });
  $("env-filter")?.addEventListener("click", () => jumpToSetting("#filter-panel"));

  $("server-url-chip")?.addEventListener("click", async () => {
    const text = window.location.origin;
    try { await navigator.clipboard.writeText(text); toast(`已复制访问地址：${text}`, "ok"); }
    catch { toast(`访问地址：${text}`, "ok"); }
  });
  $("btn-open-root")?.addEventListener("click", () => postState("/api/open", { kind: "dir" }));
  $("btn-stop-service")?.addEventListener("click", openQuitModal);

  // Account & Session Security
  async function performLogout(endpoint) {
    try { stopPolling(); await api(endpoint, {}); } catch {}
    window.location.replace("/login?logged_out=1");
  }
  $("btn-logout")?.addEventListener("click", () => performLogout("/api/auth/logout"));
  $("btn-panel-logout")?.addEventListener("click", () => performLogout("/api/auth/logout"));

  let logoutAllArmTimer = null;
  $("btn-logout-all")?.addEventListener("click", () => {
    const btn = $("btn-logout-all");
    if (!btn.classList.contains("confirming")) {
      btn.classList.add("confirming");
      btn.textContent = "再次点击确认注销全部";
      clearTimeout(logoutAllArmTimer);
      logoutAllArmTimer = setTimeout(() => {
        btn.classList.remove("confirming");
        btn.textContent = "注销全部设备";
      }, 4000);
      return;
    }
    clearTimeout(logoutAllArmTimer);
    performLogout("/api/auth/logout-all");
  });

  const EYE_OPEN_SVG = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>';
  const EYE_OFF_SVG = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17.94 17.94A10.94 10.94 0 0 1 12 20c-7 0-11-8-11-8a21.77 21.77 0 0 1 5.06-6.94"/><path d="M9.9 4.24A10.94 10.94 0 0 1 12 4c7 0 11 8 11 8a21.78 21.78 0 0 1-3.17 4.73"/><line x1="1" y1="1" x2="23" y2="23"/></svg>';
  document.querySelectorAll(".pw-toggle[data-pw-target]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = $(btn.dataset.pwTarget);
      if (!target) return;
      const show = target.type === "password";
      target.type = show ? "text" : "password";
      btn.setAttribute("aria-pressed", show ? "true" : "false");
      btn.setAttribute("aria-label", show ? "隐藏密码" : "显示密码");
      btn.innerHTML = show ? EYE_OFF_SVG : EYE_OPEN_SVG;
    });
  });

  $("auth-change-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const currentPassword = $("auth-current-pw").value;
    const newUsername = $("auth-new-user").value.trim();
    const newPassword = $("auth-new-pw").value;
    const confirmPassword = $("auth-confirm-pw").value;
    if (!currentPassword) { toast("请先输入当前密码", "warn"); $("auth-current-pw").focus(); return; }
    if (newPassword.length < 6) { toast("新密码至少需要 6 位字符", "warn"); $("auth-new-pw").focus(); return; }
    if (newPassword !== confirmPassword) { toast("两次输入的新密码不一致", "warn"); $("auth-confirm-pw").focus(); return; }
    const btn = $("btn-change-password");
    btn.disabled = true;
    try {
      const res = await postState("/api/auth/change-password", { currentPassword, newUsername, newPassword });
      if (res) {
        $("auth-current-pw").value = "";
        $("auth-new-user").value = "";
        $("auth-new-pw").value = "";
        $("auth-confirm-pw").value = "";
        toast(res.message || "凭据已更新", "ok");
      }
    } finally {
      btn.disabled = false;
    }
  });

  // Unified Quick Input
  $("mode-accounts").addEventListener("click", () => switchInputMode("accounts"));
  $("mode-cmd").addEventListener("click", () => switchInputMode("cmd"));
  els.quickForm.addEventListener("submit", (event) => {
    event.preventDefault();
    if (state.inputMode === "cmd") executeCommand(els.cmdInput.value);
    else handleQuickImport(true);
  });
  $("btn-add-only").addEventListener("click", () => handleQuickImport(false));
  $("btn-import-txt").addEventListener("click", () => els.fileInput.click());
  els.fileInput.addEventListener("change", () => {
    handleFile(els.fileInput.files[0]);
    els.fileInput.value = "";
  });
  els.pasteInput.addEventListener("input", autoGrowPaste);
  els.pasteInput.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
      event.preventDefault();
      handleQuickImport(true);
    }
  });

  els.cmdInput.addEventListener("keydown", (event) => {
    if (event.key === "ArrowUp") {
      if (!state.cmdHistory.length) return;
      event.preventDefault();
      if (state.cmdHistIdx === -1) {
        state.cmdDraft = els.cmdInput.value;
        state.cmdHistIdx = state.cmdHistory.length - 1;
      } else if (state.cmdHistIdx > 0) state.cmdHistIdx -= 1;
      els.cmdInput.value = state.cmdHistory[state.cmdHistIdx] || "";
    } else if (event.key === "ArrowDown") {
      if (state.cmdHistIdx === -1) return;
      event.preventDefault();
      if (state.cmdHistIdx < state.cmdHistory.length - 1) {
        state.cmdHistIdx += 1;
        els.cmdInput.value = state.cmdHistory[state.cmdHistIdx] || "";
      } else {
        state.cmdHistIdx = -1;
        els.cmdInput.value = state.cmdDraft;
      }
    }
  });

  document.querySelectorAll(".cmd-chip[data-cmd]").forEach((btn) => {
    btn.addEventListener("click", () => {
      switchInputMode("cmd");
      els.cmdInput.value = btn.dataset.cmd || "";
      executeCommand(els.cmdInput.value);
    });
  });

  document.querySelectorAll(".cmd-chip[data-quick-preset]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const p = btn.dataset.quickPreset;
      if (p === "short-video") {
        await commitSettings({ mediaType: "videos", durationFilterEnabled: true, maxVideoDuration: 60 });
        toast("已套用：仅视频 ≤ 01:00", "ok");
      } else if (p === "videos") {
        await commitSettings({ mediaType: "videos", durationFilterEnabled: false });
        toast("已套用：仅视频", "ok");
      } else if (p === "images") {
        await commitSettings({ mediaType: "images", durationFilterEnabled: false });
        toast("已套用：仅图片", "ok");
      }
    });
  });

  // Downloads Subtabs
  $("view-accounts")?.addEventListener("click", () => setView("accounts"));
  $("view-logs")?.addEventListener("click", () => setView("logs"));
  $("view-failed")?.addEventListener("click", () => setView("failed"));

  // Queue Filters & Actions
  document.querySelectorAll(".chip[data-filter]").forEach((chip) => {
    chip.addEventListener("click", () => {
      state.filter = chip.dataset.filter;
      document.querySelectorAll(".chip[data-filter]").forEach((o) => {
        const active = o === chip;
        o.classList.toggle("active", active);
        o.setAttribute("aria-pressed", String(active));
      });
      render();
    });
  });
  els.search.addEventListener("input", () => { state.search = els.search.value; render(); });

  [["sort-user", "user"], ["sort-progress", "progress"], ["sort-files", "files"]].forEach(([id, key]) => {
    $(id).addEventListener("click", () => {
      if (state.sortKey === key) {
        if (state.sortDir === 1) state.sortDir = -1;
        else { state.sortKey = null; state.sortDir = 1; }
      } else { state.sortKey = key; state.sortDir = 1; }
      render();
    });
  });

  els.selectAll.addEventListener("change", () => {
    const items = visibleItems().filter((item) => !item.centralQueue);
    if (els.selectAll.checked) items.forEach((item) => state.selected.add(item.id));
    else items.forEach((item) => state.selected.delete(item.id));
    render();
  });

  els.queueList.addEventListener("click", (event) => {
    const target = event.target.closest("[data-act]");
    if (!target) return;
    const id = Number(target.dataset.id);
    const item = state.queue.find((entry) => entry.id === id);
    if (!item) return;
    const act = target.dataset.act;
    if (act === "select") {
      if (target.checked) state.selected.add(id);
      else state.selected.delete(id);
      render();
    } else if (act === "remove") {
      state.selected.delete(id);
      postState("/api/remove", { ids: [id] }).then((data) => { if (data) toast(`已移除 @${item.user}`, "ok"); });
    } else if (act === "retry") {
      postState("/api/retry-account", { id: item.id, user: item.user }).then((data) => {
        if (data) toast(`@${item.user} 已重新排队`, "ok");
        startPolling();
      });
    } else if (act === "logs") {
      state.logUser = item.user;
      setView("logs");
    } else if (act === "zip") {
      const a = document.createElement("a");
      a.href = `/api/media/zip?user=${encodeURIComponent(item.user)}`;
      a.download = `${item.user}_media.zip`;
      document.body.appendChild(a);
      a.click();
      a.remove();
    } else if (act === "detail") {
      openDrawer(id);
    }
  });

  els.btnStart.addEventListener("click", () => (state.running ? pauseRun() : startRun()));
  els.btnStopRun.addEventListener("click", stopRun);
  $("btn-dpb-sync")?.addEventListener("click", async () => {
    const res = await postState("/api/cloud-sync/run", {});
    if (res) {
      startPolling();
      toast("已触发云盘同步释放本地空间…", "ok");
    }
  });
  $("btn-dpb-resume")?.addEventListener("click", async () => {
    try {
      const res = await api("/api/disk/resume", {});
      if (res?.state) applyServerState(res.state);
      startPolling();
      toast(res?.resumed ? "磁盘空间充足，已恢复队列" : (res?.error || "已触发检查"), res?.resumed ? "ok" : "warn");
    } catch (error) {
      toast(error.message || "空间仍低于安全阈值，已触发云盘同步", "warn");
      await refreshFromServer();
      startPolling();
    }
  });
  $("btn-altare-pause-toggle")?.addEventListener("click", async () => {
    const btn = $("btn-altare-pause-toggle");
    if (!btn || btn.disabled) return;
    const currentlyPaused = Boolean(
      state.workerNodes?.altarePaused ?? state.workerNodes?.nodes?.altare?.dispatchPaused
    );
    const nextPaused = !currentlyPaused;
    btn.dataset.busy = "1";
    btn.disabled = true;
    try {
      const res = await postState("/api/nodes/altare/pause", { paused: nextPaused });
      if (res) {
        if (!res.state) {
          state.workerNodes = res;
          renderWorkerNodesUI();
        }
        toast(
          nextPaused
            ? "已暂停 Altare 新任务派单（不影响运行中 batch）"
            : "已恢复 Altare 任务派单",
          nextPaused ? "warn" : "ok"
        );
      }
    } finally {
      delete btn.dataset.busy;
      renderWorkerNodesUI();
    }
  });
  $("btn-nodes-ping")?.addEventListener("click", async () => {
    const btn = $("btn-nodes-ping");
    if (!btn || btn.disabled) return;
    btn.disabled = true;
    const prevLabel = btn.textContent;
    btn.textContent = "检测中…";
    try {
      const res = await api("/api/nodes?ping=1");
      if (res) {
        state.workerNodes = res;
        renderWorkerNodesUI();
        if (!res.altareEnabled) {
          toast("Altare 节点未启用", "info");
        } else if (res.nodes?.altare?.online) {
          toast("Altare 节点在线", "ok");
        } else {
          const err = res.nodes?.altare?.lastError;
          toast(err ? `Altare 节点离线: ${err}` : "Altare 节点离线", "warn");
        }
      }
    } catch (error) {
      toast(error.message || "检测节点状态失败", "bad");
    } finally {
      btn.disabled = false;
      btn.textContent = prevLabel;
    }
  });
  $("btn-retry-all").addEventListener("click", () => {
    const r = retryableFailures();
    if (!r.length) { toast("没有可重试的失败文件", "warn"); return; }
    retryFailures(r.map((f) => f.id));
  });
  $("btn-clear-done").addEventListener("click", () => {
    if (!state.queue.some((i) => !i.centralQueue && i.status === "done")) { toast("没有可清除的已完成本地任务", "warn"); return; }
    postState("/api/clear-done").then((data) => { if (data) toast("已清除完成的账号", "ok"); });
  });
  els.btnDeleteSelected.addEventListener("click", () => {
    const ids = [...state.selected].filter((id) => id > 0);
    if (ids.length) postState("/api/remove", { ids }).then((data) => { if (data) toast(`已移除 ${ids.length} 个账号`, "ok"); });
  });

  // Logs Toolbar
  document.querySelectorAll(".chip[data-log-level]").forEach((chip) => {
    chip.addEventListener("click", () => {
      state.logLevel = chip.dataset.logLevel || "all";
      document.querySelectorAll(".chip[data-log-level]").forEach((o) => {
        const active = o === chip;
        o.classList.toggle("active", active);
        o.setAttribute("aria-pressed", String(active));
      });
      renderLogs();
    });
  });
  els.logUserFilter.addEventListener("change", () => { state.logUser = els.logUserFilter.value || ""; renderLogs(); });
  els.logSearch.addEventListener("input", () => { state.logSearch = els.logSearch.value || ""; renderLogs(); });
  $("btn-log-copy").addEventListener("click", async () => {
    const text = visibleLogs().map((e) => `[${e.ts}] [${e.level}] ${e.user ? "@" + e.user + " " : ""}${e.text}`).join("\n");
    if (!text) { toast("没有日志可复制", "warn"); return; }
    try { await navigator.clipboard.writeText(text); toast("日志已复制", "ok"); }
    catch { toast("复制失败", "bad"); }
  });
  $("btn-log-export").addEventListener("click", () => {
    const text = visibleLogs().map((e) => `[${e.ts}] [${e.level}] ${e.user ? "@" + e.user + " " : ""}${e.text}`).join("\n");
    if (!text) { toast("没有日志可导出", "warn"); return; }
    downloadTextFile(`xdl-logs-${Date.now()}.log`, text);
  });
  $("btn-log-clear").addEventListener("click", async () => {
    state.logs = [];
    await postState("/api/logs/clear");
    await fetchLogs();
    renderLogs();
  });

  // Roundbar & Failed
  $("btn-round-retry").addEventListener("click", () => {
    const r = retryableFailures();
    if (r.length) retryFailures(r.map((f) => f.id));
  });
  $("btn-round-review").addEventListener("click", () => setView("failed"));
  $("btn-round-dismiss").addEventListener("click", () => { state.roundSummary = null; renderRoundbar(); });

  els.btnFailedRetry.addEventListener("click", () => {
    const r = retryableFailures();
    if (!r.length) { toast("没有可重试的失败文件", "warn"); return; }
    retryFailures(r.map((f) => f.id));
  });
  els.btnFailedRetrySelected.addEventListener("click", () => retryFailures([...state.failedSelected]));
  els.btnFailedDiscard.addEventListener("click", () => {
    const ids = [...state.failedSelected];
    if (!ids.length) return;
    state.failedSelected.clear();
    postState("/api/discard", { ids }).then((data) => { if (data) toast(`已放弃 ${ids.length} 项`, "ok"); });
  });
  $("btn-failed-export").addEventListener("click", () => {
    const pending = pendingFailures();
    if (!pending.length) { toast("没有失败项可导出", "warn"); return; }
    const lines = pending.map((f) => `${f.user}\t${f.name}\t${f.reason}\t${f.note || ""}`);
    downloadTextFile(`xdl-failed-${Date.now()}.txt`, lines.join("\n"));
  });
  els.failedSearch.addEventListener("input", () => { state.failedSearch = els.failedSearch.value; renderFailed(); });

  document.querySelectorAll(".chip[data-reason]").forEach((chip) => {
    chip.addEventListener("click", () => {
      state.failedFilter = chip.dataset.reason;
      document.querySelectorAll(".chip[data-reason]").forEach((o) => {
        const active = o === chip;
        o.classList.toggle("active", active);
        o.setAttribute("aria-pressed", String(active));
      });
      renderFailed();
    });
  });

  [["fsort-file", "file"], ["fsort-reason", "reason"], ["fsort-tries", "tries"]].forEach(([id, key]) => {
    $(id)?.addEventListener("click", () => {
      if (state.failedSortKey === key) {
        if (state.failedSortDir === 1) state.failedSortDir = -1;
        else { state.failedSortKey = null; state.failedSortDir = 1; }
      } else { state.failedSortKey = key; state.failedSortDir = 1; }
      renderFailed();
    });
  });

  els.failedSelectAll.addEventListener("change", () => {
    const items = visibleFailures();
    if (els.failedSelectAll.checked) items.forEach((f) => state.failedSelected.add(f.id));
    else items.forEach((f) => state.failedSelected.delete(f.id));
    renderFailed();
  });

  els.failedList.addEventListener("click", (event) => {
    const target = event.target.closest("[data-fact]");
    if (!target) return;
    const id = Number(target.dataset.fid);
    const failure = state.failures.find((f) => f.id === id);
    if (!failure) return;
    const act = target.dataset.fact;
    if (act === "select") {
      if (target.checked) state.failedSelected.add(id);
      else state.failedSelected.delete(id);
      renderFailed();
    } else if (act === "retry") retryFailures([id]);
    else if (act === "discard") {
      state.failedSelected.delete(id);
      postState("/api/discard", { ids: [id] });
    } else if (act === "detail") openFailureDrawer(failure);
  });

  // Cloud Sync (Settings, Sidebar, Live Banner & Cloud Failures)
  async function triggerCloudRetry(ids) {
    const res = await postState("/api/cloud-sync/retry", ids ? { ids } : {});
    if (res) {
      startPolling();
      toast(ids && ids.length ? "已触发失败文件定向重传…" : "正在重传全部失败的 Google Drive 文件…", "ok");
    }
  }
  async function triggerCloudCancel() {
    const res = await postState("/api/cloud-sync/cancel", {});
    if (res) toast("已请求停止 Google Drive 同步", "warn");
  }
  async function triggerCloudFailuresClear(payload) {
    const res = await postState("/api/cloud-sync/failures/clear", payload);
    if (res) toast("已清理云盘失败记录", "ok");
  }

  $("failed-tab-download")?.addEventListener("click", () => setFailedSource("download"));
  $("failed-tab-cloud")?.addEventListener("click", () => setFailedSource("cloud"));
  document.querySelectorAll(".chip[data-cloud-reason]").forEach((chip) => {
    chip.addEventListener("click", () => {
      state.cloudFailedFilter = chip.dataset.cloudReason || "all";
      document.querySelectorAll(".chip[data-cloud-reason]").forEach((o) => {
        const active = o === chip;
        o.classList.toggle("active", active);
        o.setAttribute("aria-pressed", String(active));
      });
      renderCloudFailures();
    });
  });
  $("cloud-failed-search")?.addEventListener("input", () => {
    state.cloudFailedSearch = $("cloud-failed-search").value || "";
    renderCloudFailures();
  });
  $("btn-cloud-failed-retry-all")?.addEventListener("click", () => triggerCloudRetry(null));
  $("btn-cloud-failed-drawer")?.addEventListener("click", openCloudSyncDrawer);
  $("btn-cloud-failed-clear")?.addEventListener("click", () => triggerCloudFailuresClear({ all: true }));
  $("cloud-failed-list")?.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-cfact]");
    if (!btn) return;
    const id = Number(btn.dataset.cfid);
    if (btn.dataset.cfact === "retry") triggerCloudRetry([id]);
    else if (btn.dataset.cfact === "clear") triggerCloudFailuresClear({ ids: [id] });
  });

  $("sidebar-sync-live")?.addEventListener("click", openCloudSyncDrawer);
  $("btn-csb-detail")?.addEventListener("click", openCloudSyncDrawer);
  $("btn-cloud-live-detail")?.addEventListener("click", openCloudSyncDrawer);
  $("btn-cloud-fail-detail")?.addEventListener("click", openCloudSyncDrawer);
  $("btn-csb-cancel")?.addEventListener("click", triggerCloudCancel);
  $("btn-cloud-live-cancel")?.addEventListener("click", triggerCloudCancel);
  $("btn-csb-retry")?.addEventListener("click", () => triggerCloudRetry(null));
  $("btn-cloud-fail-retry")?.addEventListener("click", () => triggerCloudRetry(null));
  document.querySelectorAll("[data-cloud-profile]").forEach((btn) => {
    btn.addEventListener("click", () => commitSettings({ cloudSyncProfile: btn.dataset.cloudProfile }));
  });
  $("btn-copy-upgrade-cmd")?.addEventListener("click", () => {
    copyTextWithToast($("cloud-upgrade-cmd")?.textContent.trim(), "已复制专属 OAuth 加速命令");
  });

  $("btn-copy-setup-cmd").addEventListener("click", async () => {
    const cmd = $("cloud-setup-cmd").textContent.trim();
    try { await navigator.clipboard.writeText(cmd); toast("已复制授权命令", "ok"); }
    catch { toast(cmd, "info"); }
  });

  $("btn-cloud-test").addEventListener("click", async () => {
    const btn = $("btn-cloud-test");
    btn.disabled = true;
    btn.textContent = "测试中…";
    try {
      const data = await api("/api/cloud-sync/test", {});
      let msg = data.message || "Google Drive 连接正常";
      if (data.quota && data.quota.free) msg += `（云盘剩余 ${formatBytes(data.quota.free)}）`;
      toast(msg, "ok");
      await refreshFromServer();
    } catch (error) {
      toast(error.message || "Google Drive 连接失败", "bad");
    } finally {
      btn.disabled = false;
      btn.textContent = "测试连接";
    }
  });

  $("btn-cloud-run").addEventListener("click", async () => {
    const res = await postState("/api/cloud-sync/run", {});
    if (res) {
      startPolling();
      toast("正在同步并核对 Google Drive 文件…", "ok");
    }
  });

  // Cookie Dual-Tab Import
  $("ck-tab-token").addEventListener("click", () => {
    $("ck-tab-token").classList.add("active");
    $("ck-tab-file").classList.remove("active");
    $("ck-tab-token").setAttribute("aria-selected", "true");
    $("ck-tab-file").setAttribute("aria-selected", "false");
    $("ck-pane-token").classList.remove("hidden");
    $("ck-pane-file").classList.add("hidden");
  });
  $("ck-tab-file").addEventListener("click", () => {
    $("ck-tab-file").classList.add("active");
    $("ck-tab-token").classList.remove("active");
    $("ck-tab-file").setAttribute("aria-selected", "true");
    $("ck-tab-token").setAttribute("aria-selected", "false");
    $("ck-pane-file").classList.remove("hidden");
    $("ck-pane-token").classList.add("hidden");
  });

  $("btn-save-tokens").addEventListener("click", async () => {
    const authToken = $("ck-auth-token").value.trim();
    const ct0 = $("ck-ct0").value.trim();
    if (!authToken || !ct0) { toast("请同时填写 auth_token 和 ct0", "warn"); return; }
    const res = await postState("/api/upload-cookies", { authToken, ct0 });
    if (res) {
      $("ck-auth-token").value = "";
      $("ck-ct0").value = "";
      toast("Token 已加密生成并保存为服务器 cookies.txt", "ok");
    }
  });

  $("btn-upload-cookies").addEventListener("click", () => els.cookiesUploadInput.click());
  els.cookiesUploadInput.addEventListener("change", () => {
    const file = els.cookiesUploadInput.files[0];
    els.cookiesUploadInput.value = "";
    if (!file) return;
    const reader = new FileReader();
    reader.onload = async () => {
      const data = await postState("/api/upload-cookies", {
        filename: file.name,
        content: String(reader.result || ""),
      });
      if (data) toast("cookies.txt 已上传并保存", "ok");
    };
    reader.readAsText(file, "utf-8");
  });

  // Media & Duration Filters
  document.querySelectorAll(".seg-btn[data-media-type]").forEach((btn) => {
    btn.addEventListener("click", () => commitSettings({ mediaType: btn.dataset.mediaType }));
  });
  els.setDurationEnabled.addEventListener("change", () => commitSettings({ durationFilterEnabled: els.setDurationEnabled.checked }));
  document.querySelectorAll(".preset-btn[data-duration-preset]").forEach((btn) => {
    btn.addEventListener("click", () => commitSettings({ durationFilterEnabled: true, maxVideoDuration: Number(btn.dataset.durationPreset) || 60 }));
  });
  document.querySelectorAll("[data-dur-step]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const field = btn.dataset.durField;
      const step = Number(btn.dataset.durStep) || 0;
      const current = clampInt(Number(state.settings.maxVideoDuration), 5, 7200, 60);
      const next = clampInt(current + (field === "min" ? step * 60 : step), 5, 7200, 60);
      commitSettings({ durationFilterEnabled: true, maxVideoDuration: next });
    });
  });
  [els.durMin, els.durSec].forEach((input) => {
    input.addEventListener("change", () => {
      let mins = Math.max(0, Math.round(Number(els.durMin.value) || 0));
      let secs = Math.max(0, Math.round(Number(els.durSec.value) || 0));
      if (secs >= 60) { mins += Math.floor(secs / 60); secs %= 60; }
      commitSettings({ durationFilterEnabled: true, maxVideoDuration: clampInt(mins * 60 + secs, 5, 7200, 60) });
    });
  });
  els.durSlider.addEventListener("input", () => {
    state.settings.durationFilterEnabled = true;
    state.settings.maxVideoDuration = clampInt(Number(els.durSlider.value), 5, 600, 60);
    syncDurationUI();
    renderCmdPreview();
  });
  els.durSlider.addEventListener("change", () => {
    commitSettings({ durationFilterEnabled: true, maxVideoDuration: clampInt(Number(els.durSlider.value), 5, 600, 60) });
  });
  $("btn-preset-short-video").addEventListener("click", async () => {
    await commitSettings({ mediaType: "videos", durationFilterEnabled: true, maxVideoDuration: 60 });
    toast("已套用：仅下载 ≤ 01:00 视频", "ok");
  });

  // General Settings
  [
    els.setOutput, els.setCookies, els.setCookiesBrowser, els.setProxyMode, els.setProxyAddr,
    els.setLimit, els.setConcurrency, els.setMediaOnly, els.setMaxRetries,
    els.setDiskReserveGb, els.setDiskReservePct,
    els.setAutoRetry, els.setIncremental, els.setStopAfterSkips,
    els.setCloudEnabled, els.setCloudDeleteLocal, els.setCloudTarget,
  ].filter(Boolean).forEach((input) => {
    input.addEventListener("change", () => {
      readSettingsFromInputs();
      commitSettings();
    });
  });

  document.querySelectorAll(".stepper button[data-for]").forEach((button) => {
    button.addEventListener("click", () => {
      const input = $(button.dataset.for);
      const step = Number(button.dataset.step);
      const min = Number(input.min || 0);
      const max = Number(input.max || 99999);
      input.value = String(clampInt(Number(input.value) + step, min, max, min));
      readSettingsFromInputs();
      commitSettings();
    });
  });

  $("layout-per-user").addEventListener("click", () => commitSettings({ layout: "per-user" }));
  $("layout-flat").addEventListener("click", () => commitSettings({ layout: "flat" }));
  $("btn-backfill").addEventListener("click", async () => {
    const res = await postState("/api/backfill", {});
    if (res) {
      toast(`已扫描并更新档案 (${res.media || 0} 条)`, "ok");
      refreshActiveMediaViews();
    }
  });

  $("btn-copy-cmd").addEventListener("click", async () => {
    const text = els.cmdPreview.textContent.replace(/ \\\n\s+/g, " ");
    try {
      await navigator.clipboard.writeText(text);
      $("copy-cmd-icon").innerHTML = ICON_CHECK;
      $("copy-cmd-label").textContent = "已复制";
      setTimeout(() => {
        $("copy-cmd-icon").innerHTML = ICON_COPY;
        $("copy-cmd-label").textContent = "复制命令";
      }, 1500);
      toast("命令已复制", "ok");
    } catch { toast("复制失败", "bad"); }
  });
  $("btn-fill-cmd").addEventListener("click", () => {
    setNav("downloads");
    switchInputMode("cmd");
    els.cmdInput.value = els.cmdPreview.textContent.replace(/ \\\n\s+/g, " ").replace("<用户名>", "NASA");
    els.cmdInput.focus();
  });
  $("btn-reset-settings").addEventListener("click", async () => {
    await commitSettings({ ...DEFAULTS });
    toast("已恢复默认参数", "ok");
  });

  // Modals & Drawers
  $("btn-modal-cancel").addEventListener("click", closeQuitModal);
  $("btn-modal-ok").addEventListener("click", async () => {
    await postState("/api/quit");
    closeQuitModal();
    stopPolling();
  });
  els.closeModal.addEventListener("click", (e) => { if (e.target === els.closeModal) closeQuitModal(); });

  $("media-modal-close").addEventListener("click", closeMediaModal);
  $("media-modal-prev").addEventListener("click", () => stepMediaModal(-1));
  $("media-modal-next").addEventListener("click", () => stepMediaModal(1));
  els.mediaModal.addEventListener("click", (e) => { if (e.target === els.mediaModal) closeMediaModal(); });
  $("media-modal-tweet").addEventListener("click", () => {
    const row = currentMediaPreview?.row;
    if (row && row.tweetId) {
      window.open(`https://x.com/${encodeURIComponent(row.username)}/status/${encodeURIComponent(row.tweetId)}`, "_blank", "noopener");
    }
  });
  $("media-modal-delete").addEventListener("click", async () => {
    const row = currentMediaPreview?.row;
    if (!row) return;
    const res = await postState("/api/media/delete", { user: row.username, filename: row.filename });
    if (res) {
      toast(`已清理本地缓存 ${row.filename}`, "ok");
      closeMediaModal();
      refreshActiveMediaViews();
    }
  });
  $("media-modal-trash")?.addEventListener("click", () => {
    const row = currentMediaPreview?.row;
    if (row && row.cloudFileId) openTrashModal(row);
  });

  // Trash Confirmation Modal
  $("btn-trash-cancel")?.addEventListener("click", closeTrashModal);
  els.trashModal?.addEventListener("click", (e) => { if (e.target === els.trashModal) closeTrashModal(); });
  $("btn-trash-confirm")?.addEventListener("click", async () => {
    const row = pendingTrashRow;
    if (!row) return;
    const btn = $("btn-trash-confirm");
    btn.disabled = true;
    btn.textContent = "处理中…";
    try {
      const res = await api("/api/media/trash", {
        key: row.key,
        user: row.username,
        filename: row.filename,
        deleteLocal: Boolean($("trash-delete-local")?.checked),
      });
      if (res?.state) applyServerState(res.state);
      toast(`已将 ${row.filename} 移入 Google Drive 回收站`, "ok");
      if (currentMediaPreview?.row?.key === row.key) closeMediaModal();
      closeTrashModal();
      refreshActiveMediaViews();
    } catch (error) {
      toast(error.message || "移入回收站失败", "bad");
    } finally {
      btn.disabled = false;
      btn.textContent = "确认移入回收站";
    }
  });

  $("drawer-close").addEventListener("click", closeDrawer);
  els.drawerBackdrop.addEventListener("click", closeDrawer);
  els.drawerBody.addEventListener("click", async (event) => {
    const csBtn = event.target.closest("[data-csdrawer-act]");
    if (csBtn) {
      const act = csBtn.dataset.csdrawerAct;
      const cfid = Number(csBtn.dataset.cfid);
      if (act === "cancel") {
        const res = await postState("/api/cloud-sync/cancel", {});
        if (res) toast("已请求停止 Google Drive 同步", "warn");
      } else if (act === "sync-now") {
        const res = await postState("/api/cloud-sync/run", {});
        if (res) { startPolling(); toast("正在同步并核对 Google Drive 文件…", "ok"); }
      } else if (act === "retry-one" && cfid) {
        const res = await postState("/api/cloud-sync/retry", { ids: [cfid] });
        if (res) { startPolling(); toast("已触发该文件重传…", "ok"); }
      } else if (act === "retry-all") {
        const res = await postState("/api/cloud-sync/retry", {});
        if (res) { startPolling(); toast("正在重传全部失败文件…", "ok"); }
      } else if (act === "clear-one" && cfid) {
        const res = await postState("/api/cloud-sync/failures/clear", { ids: [cfid] });
        if (res) toast("已忽略该条失败记录", "ok");
      } else if (act === "clear-all") {
        const res = await postState("/api/cloud-sync/failures/clear", { all: true });
        if (res) toast("已清空云盘失败记录", "ok");
      } else if (act === "go-settings") {
        closeDrawer();
        setNav("settings");
        setTimeout(() => $("cloud-panel")?.scrollIntoView({ behavior: "smooth", block: "nearest" }), 60);
      } else if (act === "open-failed-tab") {
        closeDrawer();
        setNav("downloads");
        setView("failed");
        setFailedSource("cloud");
      }
      return;
    }

    const fBtn = event.target.closest("[data-fdrawer-act]");
    if (fBtn) {
      const id = Number(fBtn.dataset.fid);
      const act = fBtn.dataset.fdrawerAct;
      if (act === "retry") { closeDrawer(); retryFailures([id]); }
      else if (act === "discard") { closeDrawer(); postState("/api/discard", { ids: [id] }); }
      return;
    }

    const button = event.target.closest("[data-drawer-act]");
    if (!button || drawerId === null) return;
    const item = state.queue.find((entry) => entry.id === drawerId);
    if (!item) return;
    const act = button.dataset.drawerAct;
    if (act === "preview-media") {
      const row = findMediaRowByKeyOrFile(button.dataset.key, item.user, button.dataset.file) || {
        key: button.dataset.key || "",
        username: item.user,
        filename: button.dataset.file,
        tweetId: button.dataset.tweet || "",
        size: Number(button.dataset.size) || 0,
        cloudUrl: button.dataset.cloudUrl || "",
        cloudFileId: button.dataset.cloudId || "",
        localExists: button.dataset.local === "1",
      };
      openMediaModal(row, [row]);
    } else if (act === "open-folder") {
      closeDrawer();
      openFolder(item.user);
    } else if (act === "view-logs") {
      closeDrawer();
      state.logUser = item.user;
      setNav("downloads");
      setView("logs");
    } else if (act === "cloud-sync") {
      const res = await postState("/api/cloud-sync/run", { user: item.user });
      if (res) { startPolling(); toast(`已触发 @${item.user} 同步至 Google Drive`, "ok"); }
    } else if (act === "history-toggle") {
      drawerHistoryOpen = !drawerHistoryOpen;
      renderDrawer(item);
    } else if (act === "retry") {
      closeDrawer();
      postState("/api/retry-account", { id: item.id, user: item.user }).then(() => startPolling());
    } else if (act === "remove") {
      state.selected.delete(item.id);
      closeDrawer();
      postState("/api/remove", { ids: [item.id] });
    }
  });

  document.addEventListener("keydown", (event) => {
    const topOverlay = getTopOverlay();
    if (event.key === "Tab" && topOverlay) {
      trapOverlayFocus(event, topOverlay);
      return;
    }
    if (!els.mediaModal.classList.contains("hidden") && els.trashModal?.classList.contains("hidden")) {
      if (event.key === "ArrowLeft") { event.preventDefault(); stepMediaModal(-1); return; }
      if (event.key === "ArrowRight") { event.preventDefault(); stepMediaModal(1); return; }
    }
    if (event.key === "/" && !topOverlay) {
      const tag = (document.activeElement?.tagName || "").toUpperCase();
      const editable = document.activeElement?.isContentEditable;
      if (tag !== "INPUT" && tag !== "TEXTAREA" && tag !== "SELECT" && !editable) {
        event.preventDefault();
        els.globalSearch?.focus();
        els.globalSearch?.select();
        return;
      }
    }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      setNav("downloads");
      switchInputMode("cmd");
      els.cmdInput.select();
    } else if (event.key === "Escape") {
      if (!els.trashModal?.classList.contains("hidden")) closeTrashModal();
      else if (!els.mediaModal.classList.contains("hidden")) closeMediaModal();
      else if (!els.trafficModal?.classList.contains("hidden")) closeTrafficModal();
      else if (!els.closeModal.classList.contains("hidden")) closeQuitModal();
      else if (!els.drawer.classList.contains("hidden")) closeDrawer();
      else if (document.body.classList.contains("sidebar-open")) closeSidebarDrawer();
    }
  });

  mqTablet.addEventListener("change", () => {
    if (!mqTablet.matches && document.body.classList.contains("sidebar-open")) {
      closeSidebarDrawer();
    } else {
      syncSidebarInert();
    }
  });

  bindDragReorder();
}

function getTopOverlay() {
  if (!els.trashModal?.classList.contains("hidden")) return els.trashModal.querySelector(".modal");
  if (!els.mediaModal.classList.contains("hidden")) return els.mediaModal.querySelector(".modal");
  if (!els.trafficModal?.classList.contains("hidden")) return els.trafficModal.querySelector(".modal");
  if (!els.closeModal.classList.contains("hidden")) return els.closeModal.querySelector(".modal");
  if (!els.drawer.classList.contains("hidden")) return els.drawer;
  if (document.body.classList.contains("sidebar-open")) return $("app-sidebar");
  return null;
}

function trapOverlayFocus(event, overlay) {
  const focusable = [...overlay.querySelectorAll(
    'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), video[controls], [tabindex]:not([tabindex="-1"])'
  )].filter((element) => element.getClientRects().length > 0);
  if (!focusable.length) { event.preventDefault(); return; }
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  const active = document.activeElement;
  if (event.shiftKey && (active === first || !overlay.contains(active))) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && (active === last || !overlay.contains(active))) {
    event.preventDefault();
    first.focus();
  }
}

function restoreFocus(element) {
  if (element && element.isConnected) element.focus();
}

/* ---------- iOS Shortcut Setup Card ---------- */

function legacyCopyText(text) {
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.top = "0";
  ta.style.left = "-9999px";
  ta.style.fontSize = "16px";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.focus();
  ta.select();
  try { ta.setSelectionRange(0, text.length); } catch {}
  let ok = false;
  try { ok = document.execCommand("copy"); } catch {}
  document.body.removeChild(ta);
  return ok;
}

function copyTextWithToast(text, okMsg) {
  if (!text) { toast("暂无可复制内容", "warn"); return; }
  if (navigator.clipboard && navigator.clipboard.writeText && window.isSecureContext) {
    navigator.clipboard.writeText(text)
      .then(() => toast(okMsg || "已复制", "ok"))
      .catch(() => {
        if (legacyCopyText(text)) toast(okMsg || "已复制", "ok");
        else toast(text, "info");
      });
  } else if (legacyCopyText(text)) {
    toast(okMsg || "已复制", "ok");
  } else {
    toast(text, "info");
  }
}

function normalizeShortcutOrigin(raw) {
  return String(raw || "").trim().replace(/\/+$/, "");
}

function applyShortcutConfig(data) {
  if (!data) return;
  const origin = normalizeShortcutOrigin(window.location.origin);
  const dlBtn = $("btn-download-shortcut");
  if (dlBtn) {
    const notReady = data.shortcutFileReady === false;
    dlBtn.href = data.downloadPath || "/shortcut/XDL.shortcut";
    dlBtn.classList.toggle("is-disabled", notReady);
    dlBtn.setAttribute("aria-disabled", notReady ? "true" : "false");
    dlBtn.textContent = notReady ? "安装包尚未构建（见下方手动步骤）" : "一键获取 XDL 快捷指令（.shortcut）";
  }
  const httpHint = $("shortcut-http-hint");
  if (httpHint) {
    const isHttp = window.location.protocol === "http:";
    httpHint.textContent = isHttp
      ? "当前站点通过 HTTP 访问，请直接点击「复制服务器地址」或仅填写纯 IP（快捷指令会自动补 http://），切勿手动改成 https://，否则 iOS 会报「协议错误」。"
      : "";
    httpHint.classList.toggle("hidden", !isHttp);
  }
  if ($("shortcut-single-url")) $("shortcut-single-url").textContent = `${origin}${data.singlePath || "/api/shortcut/single"}`;
  if ($("shortcut-inspect-url")) $("shortcut-inspect-url").textContent = `${origin}${data.inspectPath || "/api/shortcut/inspect"}`;
  if ($("shortcut-submit-url")) $("shortcut-submit-url").textContent = `${origin}${data.submitPath || "/api/shortcut/submit"}`;
  const authOn = data.authRequired !== false;
  $("shortcut-token-wrap")?.classList.toggle("hidden", !authOn);
  $("shortcut-noauth-note")?.classList.toggle("hidden", authOn);
  if ($("shortcut-token-input")) $("shortcut-token-input").value = data.token || "";
  const tag = $("shortcut-status-tag");
  if (tag) {
    tag.textContent = authOn ? "已就绪" : "免 Token";
    tag.className = "tag tag-ok";
  }
}

async function loadShortcutConfig() {
  try {
    const data = await api("/api/shortcut/config");
    applyShortcutConfig(data);
  } catch {
    applyShortcutConfig({
      authRequired: true,
      token: "",
      singlePath: "/api/shortcut/single",
      inspectPath: "/api/shortcut/inspect",
      submitPath: "/api/shortcut/submit",
      installPath: "/shortcut",
      downloadPath: "/shortcut/XDL.shortcut",
    });
  }
}

async function runShortcutInspectTest() {
  const input = $("shortcut-test-url");
  const out = $("shortcut-test-result");
  const btn = $("btn-shortcut-test");
  if (!input || !out || !btn) return;
  const url = input.value.trim();
  if (!url) { toast("请先粘贴 X 推文或主页链接", "warn"); input.focus(); return; }
  btn.disabled = true;
  btn.textContent = "识别中…";
  out.classList.remove("hidden", "is-active");
  out.textContent = "正在通过服务器探测链接结构…";
  try {
    const res = await api("/api/shortcut/inspect", { url });
    out.classList.add("is-active");
    if (res.isQuote === "yes" && Array.isArray(res.scopeOptions) && res.scopeOptions.length) {
      out.textContent = `${res.summary || "引用转发"} · 将弹窗选择：${res.scopeOptions.join(" / ")}`;
    } else {
      out.textContent = `${res.summary || `@${res.targetUser}`} · 将跳过范围菜单，直接弹出视频时长选项`;
    }
  } catch (error) {
    out.classList.remove("is-active");
    out.textContent = error.message || "识别失败";
  } finally {
    btn.disabled = false;
    btn.textContent = "识别";
  }
}

function bindShortcutEvents() {
  const panel = $("shortcut-panel");
  if (!panel) return;
  $("btn-copy-shortcut-token")?.addEventListener("click", () => {
    const token = ($("shortcut-token-input")?.value || "").trim();
    copyTextWithToast(token, "Shortcut API Token 已复制");
  });
  $("btn-copy-shortcut-link")?.addEventListener("click", () => {
    const origin = normalizeShortcutOrigin(window.location.origin);
    copyTextWithToast(`${origin}/shortcut`, "一键安装链接已复制，在 iPhone Safari 打开即可");
  });
  $("btn-copy-shortcut-origin")?.addEventListener("click", () => {
    copyTextWithToast(normalizeShortcutOrigin(window.location.origin), "服务器地址已复制");
  });

  let rotateArmTimer = null;
  $("btn-rotate-shortcut-token")?.addEventListener("click", async () => {
    const btn = $("btn-rotate-shortcut-token");
    if (!btn.classList.contains("confirming")) {
      btn.classList.add("confirming");
      btn.textContent = "再次点击确认重置";
      clearTimeout(rotateArmTimer);
      rotateArmTimer = setTimeout(() => {
        btn.classList.remove("confirming");
        btn.textContent = "重置 Token";
      }, 4000);
      return;
    }
    clearTimeout(rotateArmTimer);
    btn.classList.remove("confirming");
    btn.textContent = "重置中…";
    btn.disabled = true;
    try {
      const res = await api("/api/shortcut/token/rotate", {});
      applyShortcutConfig({
        authRequired: res.authRequired,
        token: res.token,
        singlePath: "/api/shortcut/single",
        inspectPath: "/api/shortcut/inspect",
        submitPath: "/api/shortcut/submit",
      });
      toast("已生成新 Token，请在 iPhone 快捷指令中同步更新", "ok");
    } catch (error) {
      toast(error.message || "重置 Token 失败", "bad");
    } finally {
      btn.disabled = false;
      btn.textContent = "重置 Token";
    }
  });

  panel.addEventListener("click", (event) => {
    const copyBtn = event.target.closest("[data-copy-target], [data-copy-text]");
    if (!copyBtn) return;
    const text = copyBtn.dataset.copyTarget
      ? ($(copyBtn.dataset.copyTarget)?.textContent || "").trim()
      : (copyBtn.dataset.copyText || "");
    copyTextWithToast(text, `已复制：${text}`);
  });
  $("btn-shortcut-test")?.addEventListener("click", runShortcutInspectTest);
  $("shortcut-test-url")?.addEventListener("keydown", (event) => {
    if (event.key === "Enter") { event.preventDefault(); runShortcutInspectTest(); }
  });
}

/* ---------- Init ---------- */

async function init() {
  applyTheme(state.theme);
  bindEvents();
  bindShortcutEvents();
  syncSettingsInputs();
  syncSidebarInert();
  setNav("home");
  setView("accounts");
  try {
    const data = await api("/api/state");
    applyServerState(data);
    await Promise.allSettled([fetchLogs(), loadFolders(true), loadShortcutConfig()]);
    const syncing = Boolean(data?.env?.cloudSync?.syncing);
    if (data.running || data.busy || data.paused || data.diskPaused || syncing) startPolling();
  } catch {
    toast("无法连接 XDL 后端服务", "bad");
  }
}

init();
