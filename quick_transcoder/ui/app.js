const state = {
  data: null,
  pollTimer: null,
  profilesLoaded: false,
};

function fmtBytes(bytes) {
  if (!bytes || bytes <= 0) return "0 MB";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let val = bytes;
  let idx = 0;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val >= 100 || idx <= 1 ? val.toFixed(0) : val.toFixed(1)} ${units[idx]}`;
}

function fmtDuration(sec) {
  if (!sec || sec <= 0) return "";
  const total = Math.round(sec);
  const mins = Math.floor(total / 60);
  const rem = total % 60;
  if (mins >= 60) {
    const hrs = Math.floor(mins / 60);
    return `${hrs}h ${mins % 60}m`;
  }
  return mins > 0 ? `${mins}m ${rem}s` : `${rem}s`;
}

function escapeHtml(str) {
  return String(str || "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

async function apiPost(url, body = {}) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    let detail = `Request failed (${res.status})`;
    try {
      const err = await res.json();
      if (err.detail) detail = err.detail;
    } catch (_) {}
    throw new Error(detail);
  }
  return res.json();
}

async function refreshState() {
  try {
    const res = await fetch("/api/state", { cache: "no-store" });
    if (!res.ok) return;
    const data = await res.json();
    state.data = data;
    renderAll(data);
    scheduleNextPoll(data.summary?.is_running || data.summary?.pending > 0);
  } catch (_) {
    scheduleNextPoll(false);
  }
}

function scheduleNextPoll(fast) {
  if (state.pollTimer) clearTimeout(state.pollTimer);
  state.pollTimer = setTimeout(refreshState, fast ? 450 : 1400);
}

function suitabilityBadge(meta) {
  if (!meta || !meta.suitability) {
    return `<span class="badge badge-muted">Inspecting...</span>`;
  }
  const map = {
    high_savings: "badge-emerald",
    moderate_savings: "badge-amber",
    already_hevc: "badge-blue",
    already_compact: "badge-rose",
  };
  const cls = map[meta.suitability] || "badge-muted";
  return `<span class="badge ${cls}" title="${escapeHtml(meta.explanation)}">${escapeHtml(meta.suitability_label)}</span>`;
}

function statusBadge(item) {
  const map = {
    probing: ["badge-muted", "Probing"],
    ready: ["badge-cyan", "Ready"],
    pending: ["badge-muted", "Queued"],
    transcoding: ["badge-cyan", "Transcoding"],
    paused: ["badge-amber", "Paused"],
    completed: ["badge-emerald", "Done"],
    already_optimal: ["badge-blue", "Kept Original (<3% diff)"],
    failed: ["badge-rose", "Failed"],
    cancelled: ["badge-muted", "Cancelled"],
  };
  const [cls, label] = map[item.status] || ["badge-muted", item.status];
  return `<span class="badge ${cls}">${label}</span>`;
}

function renderAll(data) {
  const { items, summary, settings, profiles, shell_status, lifetime, ffmpeg_ready } = data;

  // Populate presets once
  const presetSelect = document.getElementById("presetSelect");
  if (!state.profilesLoaded && profiles) {
    presetSelect.innerHTML = Object.entries(profiles)
      .filter(([key]) => !key.startsWith("vt_"))
      .map(([key, prof]) => `<option value="${escapeHtml(key)}">${escapeHtml(prof.name)}</option>`)
      .join("");
    state.profilesLoaded = true;
  }
  if (presetSelect.value !== settings.preset) {
    presetSelect.value = settings.preset;
  }

  // Performance mode segmented buttons
  document.querySelectorAll("#perfSegmented button").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.perf === settings.perf_mode);
  });

  // Output destination controls
  const outSelect = document.getElementById("outputModeSelect");
  const btnPickOut = document.getElementById("btnPickOutputDir");
  const outHint = document.getElementById("customOutputHint");
  outSelect.value = settings.output_mode;
  const isCustomOut = settings.output_mode === "custom_folder";
  btnPickOut.classList.toggle("hidden", !isCustomOut);
  outHint.classList.toggle("hidden", !isCustomOut || !settings.output_dir);
  if (settings.output_dir) {
    outHint.textContent = settings.output_dir;
    outHint.title = settings.output_dir;
  }

  // Trash originals mode selector
  const trashMode = settings.trash_mode || (settings.trash_originals ? "after_queue" : "keep");
  const trashSelect = document.getElementById("trashModeSelect");
  const trashWarn = document.getElementById("trashWarningBanner");
  const trashWarnText = document.getElementById("trashWarningText");
  if (trashSelect.value !== trashMode) {
    trashSelect.value = trashMode;
  }
  trashSelect.classList.toggle("select-amber", trashMode !== "keep");

  const showTrashWarn =
    trashMode !== "keep" || Boolean(summary.any_trash_after_queue) || Boolean(summary.any_trash_per_file);
  trashWarn.classList.toggle("hidden", !showTrashWarn);
  if (showTrashWarn) {
    if (trashMode === "after_queue" || (summary.any_trash_after_queue && !summary.any_trash_per_file)) {
      trashWarnText.textContent =
        "After-Queue Cleanup Active: Verified originals (>= 3% savings & matching duration) will move to the Windows Recycle Bin together once the entire queue finishes. Cancelled, bloated, or failed encodes keep originals untouched.";
    } else {
      trashWarnText.textContent =
        "Per-File Cleanup Active: Each verified original (>= 3% savings & matching duration) will move to the Windows Recycle Bin as soon as its encode completes. Bloated or failed encodes keep originals untouched.";
    }
  }

  // FFmpeg alert
  document.getElementById("ffmpegMissingBanner").classList.toggle("hidden", Boolean(ffmpeg_ready));

  // Lifetime stats & shell dot
  document.getElementById("lifetimeSavedText").textContent = fmtBytes(lifetime?.total_saved_bytes || 0);
  const dot = document.getElementById("shellBadgeDot");
  dot.classList.toggle("on", Boolean(shell_status?.installed));
  dot.classList.toggle("off", !shell_status?.installed);

  // Batch summary
  document.getElementById("metricCount").textContent = String(summary.total);
  document.getElementById("metricOrigSize").textContent = fmtBytes(summary.total_orig_bytes);
  const hasActual = summary.actual_saved_bytes > 0;
  document.getElementById("metricSavedLabel").textContent = hasActual ? "Reclaimed" : "Est. Savings";
  document.getElementById("metricSavedSize").textContent = fmtBytes(
    hasActual ? summary.actual_saved_bytes : summary.est_saved_bytes
  );

  const pct = summary.overall_progress || 0;
  document.getElementById("overallPctText").textContent = `${pct.toFixed(0)}%`;
  document.getElementById("overallProgressFill").style.width = `${pct}%`;

  let statusText = "Idle";
  if (summary.is_paused) statusText = "Paused";
  else if (summary.is_running) statusText = "Encoding with H.265...";
  else if (summary.total > 0 && summary.pending === 0) statusText = "Batch Finished";
  else if (summary.pending > 0) statusText = "Ready to Start";
  document.getElementById("overallStatusText").textContent = statusText;

  // Buttons state
  const startBtn = document.getElementById("btnStart");
  const pauseResumeBtn = document.getElementById("btnPauseResume");
  const clearDoneBtn = document.getElementById("btnClearDone");
  const clearAllBtn = document.getElementById("btnClearAll");
  const trashCompletedBtn = document.getElementById("btnTrashCompleted");

  const hasPending = items.some((it) => it.status === "ready" || it.status === "probing" || it.status === "pending");
  const hasDone = items.some((it) => ["completed", "already_optimal", "failed", "cancelled"].includes(it.status));

  startBtn.disabled = !hasPending || summary.is_running;
  startBtn.classList.toggle("hidden", summary.is_running);

  pauseResumeBtn.classList.toggle("hidden", !summary.is_running && !summary.is_paused);
  pauseResumeBtn.textContent = summary.is_paused ? "Resume" : "Pause";

  const untrashedCount = summary.untrashed_completed_count || 0;
  const untrashedBytes = summary.untrashed_completed_orig_bytes || 0;
  const showPostQueueTrash = !summary.is_running && !summary.is_paused && untrashedCount > 0;
  trashCompletedBtn.classList.toggle("hidden", !showPostQueueTrash);
  if (showPostQueueTrash) {
    trashCompletedBtn.textContent = `Recycle Originals (${untrashedCount})`;
    trashCompletedBtn.title = `Move ${untrashedCount} verified original video(s) (${fmtBytes(untrashedBytes)}) to the Windows Recycle Bin`;
  }

  clearDoneBtn.disabled = !hasDone;
  clearAllBtn.disabled = summary.total === 0;

  // Modal fields
  document.getElementById("chkRememberTrashInstant").checked = Boolean(settings.remember_trash_for_instant);
  document.getElementById("chkSendTo").checked = Boolean(settings.add_to_sendto);
  document.getElementById("chkStartMenu").checked = Boolean(settings.add_to_start_menu ?? true);
  document.getElementById("chkRaiseExplorerLimit").checked = Boolean(settings.raise_explorer_limit ?? true);
  const badge = document.getElementById("modalShellStatusBadge");
  if (shell_status?.installed) {
    badge.className = "badge badge-emerald";
    badge.textContent = "Installed";
  } else {
    badge.className = "badge badge-amber";
    badge.textContent = "Not Installed";
  }
  document.getElementById("modalShellMeta").textContent =
    `${shell_status?.registered_extensions || 0}/${shell_status?.total_extensions || 0} video types, Folder menu: ${shell_status?.directory_registered ? "Yes" : "No"}, Send to: ${shell_status?.sendto_installed ? "Yes" : "No"}, Start Menu: ${shell_status?.start_menu_installed ? "Yes" : "No"}, Multi-select limit: ${shell_status?.explorer_invoke_limit || 15}`;

  // Queue list
  const emptyEl = document.getElementById("emptyState");
  const listEl = document.getElementById("queueList");
  emptyEl.classList.toggle("hidden", items.length > 0);
  listEl.classList.toggle("hidden", items.length === 0);

  listEl.innerHTML = items.map(renderJobCard).join("");
}

function renderJobCard(item) {
  const meta = item.probe_meta || {};
  const cardCls = [
    "job-card",
    item.status === "transcoding" ? "active" : "",
    item.status === "completed" ? "completed" : "",
    item.status === "failed" ? "failed" : "",
  ]
    .filter(Boolean)
    .join(" ");

  const resStr = meta.res_label ? `${meta.res_label} ${meta.codec || ""}`.trim() : "";
  const durStr = fmtDuration(meta.duration_sec);
  const metaParts = [
    fmtBytes(item.original_size),
    resStr,
    meta.bitrate_formatted && meta.bitrate_formatted !== "N/A" ? meta.bitrate_formatted : "",
    durStr,
    item.profile_name,
  ].filter(Boolean);

  let rightActions = "";
  if (item.status === "transcoding") {
    rightActions += `<button class="mini-btn" onclick="jobAction('pause_job', ${item.id})">Pause</button>`;
    rightActions += `<button class="mini-btn" onclick="jobAction('cancel_job', ${item.id})">Cancel</button>`;
  } else if (item.status === "paused") {
    rightActions += `<button class="mini-btn" onclick="jobAction('resume_job', ${item.id})">Resume</button>`;
    rightActions += `<button class="mini-btn" onclick="jobAction('cancel_job', ${item.id})">Cancel</button>`;
  } else if (item.status === "failed" || item.status === "cancelled") {
    rightActions += `<button class="mini-btn" onclick="jobAction('retry_job', ${item.id})">Retry</button>`;
    rightActions += `<button class="mini-btn" onclick="jobAction('remove_job', ${item.id})">Remove</button>`;
  } else if (item.status === "completed") {
    if (!item.trashed_original && item.saved_bytes > 0) {
      rightActions += `<button class="mini-btn mini-btn-amber" onclick="jobAction('trash_job_original', ${item.id})" title="Move verified original to Windows Recycle Bin">Recycle Original</button>`;
    }
    rightActions += `<button class="mini-btn" onclick="revealPath('${encodeURIComponent(item.output_path)}')">Open Folder</button>`;
    rightActions += `<button class="mini-btn" onclick="jobAction('remove_job', ${item.id})">Dismiss</button>`;
  } else {
    rightActions += `<button class="mini-btn" onclick="jobAction('remove_job', ${item.id})">Remove</button>`;
  }

  let rightMetric = "";
  if (item.status === "completed") {
    const pct = item.original_size > 0 ? Math.round((item.saved_bytes / item.original_size) * 100) : 0;
    rightMetric = `Saved ${fmtBytes(item.saved_bytes)} (${pct}%)`;
  } else if (item.status === "transcoding") {
    const parts = [`${(item.progress || 0).toFixed(1)}%`];
    if (item.speed) parts.push(item.speed);
    if (item.fps > 0) parts.push(`${item.fps.toFixed(0)} fps`);
    rightMetric = parts.join(" | ");
  } else if (item.status === "already_optimal") {
    rightMetric = "100% (Kept Original)";
  } else {
    rightMetric = `${(item.progress || 0).toFixed(0)}%`;
  }

  const trashedPill = item.trashed_original
    ? `<span class="badge badge-amber">Original in Recycle Bin</span>`
    : "";

  const prevPill = item.previously_transcoded
    ? `<span class="badge badge-muted" title="${escapeHtml(item.previous_note)}">Seen in History</span>`
    : "";

  return `
    <div class="${cardCls}">
      <div class="job-top">
        <div class="job-title-wrap">
          <div class="job-filename-row">
            <span class="job-filename">${escapeHtml(item.filename)}</span>
            ${statusBadge(item)}
            ${suitabilityBadge(meta)}
            ${trashedPill}
            ${prevPill}
          </div>
          <div class="job-meta-line">${metaParts.map(escapeHtml).join(" &bull; ")}</div>
        </div>
        <div class="job-controls">${rightActions}</div>
      </div>

      <div class="job-progress-row">
        <div class="progress-track">
          <div class="progress-fill" style="width: ${Math.min(100, item.progress || 0)}%"></div>
        </div>
        <div class="job-stats-text">${escapeHtml(rightMetric)}</div>
      </div>

      ${item.error_msg ? `<div class="job-note ${item.status === "failed" ? "error" : ""}">${escapeHtml(item.error_msg)}</div>` : ""}
    </div>
  `;
}

window.jobAction = async (action, itemId) => {
  await apiPost("/api/control", { action, item_id: itemId });
  await refreshState();
};

window.revealPath = async (encoded) => {
  await apiPost("/api/open_location", { path: decodeURIComponent(encoded) });
};

function setupEvents() {
  document.getElementById("presetSelect").addEventListener("change", async (e) => {
    await apiPost("/api/settings", { preset: e.target.value });
    await refreshState();
  });

  document.querySelectorAll("#perfSegmented button").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await apiPost("/api/settings", { perf_mode: btn.dataset.perf });
      await refreshState();
    });
  });

  document.getElementById("outputModeSelect").addEventListener("change", async (e) => {
    const mode = e.target.value;
    if (mode === "custom_folder" && !state.data?.settings?.output_dir) {
      await apiPost("/api/pick_folder", { mode: "output" });
    } else {
      await apiPost("/api/settings", { output_mode: mode });
    }
    await refreshState();
  });

  document.getElementById("btnPickOutputDir").addEventListener("click", async () => {
    await apiPost("/api/pick_folder", { mode: "output" });
    await refreshState();
  });

  document.getElementById("trashModeSelect").addEventListener("change", async (e) => {
    await apiPost("/api/settings", { trash_mode: e.target.value });
    await refreshState();
  });

  document.getElementById("btnTrashCompleted").addEventListener("click", async () => {
    const btn = document.getElementById("btnTrashCompleted");
    btn.disabled = true;
    try {
      await apiPost("/api/control", { action: "trash_completed_originals" });
    } finally {
      btn.disabled = false;
    }
    await refreshState();
  });

  document.getElementById("btnAddFiles").addEventListener("click", async () => {
    await apiPost("/api/pick_files", {});
    await refreshState();
  });
  document.getElementById("btnEmptyAddFiles").addEventListener("click", async () => {
    await apiPost("/api/pick_files", {});
    await refreshState();
  });
  document.getElementById("btnAddFolder").addEventListener("click", async () => {
    await apiPost("/api/pick_folder", { mode: "ingest" });
    await refreshState();
  });

  document.getElementById("btnStart").addEventListener("click", async () => {
    await apiPost("/api/control", { action: "start" });
    await refreshState();
  });
  document.getElementById("btnPauseResume").addEventListener("click", async () => {
    const paused = Boolean(state.data?.summary?.is_paused);
    await apiPost("/api/control", { action: paused ? "resume" : "pause" });
    await refreshState();
  });
  document.getElementById("btnClearDone").addEventListener("click", async () => {
    await apiPost("/api/control", { action: "clear_finished" });
    await refreshState();
  });
  document.getElementById("btnClearAll").addEventListener("click", async () => {
    await apiPost("/api/control", { action: "clear_all" });
    await refreshState();
  });

  // Modal controls
  const backdrop = document.getElementById("shellModalBackdrop");
  const openModal = () => backdrop.classList.remove("hidden");
  const closeModal = () => backdrop.classList.add("hidden");

  document.getElementById("btnShellModal").addEventListener("click", openModal);
  document.getElementById("btnEmptyOpenShell").addEventListener("click", openModal);
  document.getElementById("btnCloseShellModal").addEventListener("click", closeModal);
  backdrop.addEventListener("click", (e) => {
    if (e.target === backdrop) closeModal();
  });

  document.getElementById("btnInstallShell").addEventListener("click", async () => {
    const includeSendTo = document.getElementById("chkSendTo").checked;
    const includeStartMenu = document.getElementById("chkStartMenu").checked;
    const raiseExplorerLimit = document.getElementById("chkRaiseExplorerLimit").checked;
    await apiPost("/api/shell/install", {
      include_sendto: includeSendTo,
      include_start_menu: includeStartMenu,
      raise_explorer_limit: raiseExplorerLimit,
    });
    await refreshState();
  });

  document.getElementById("btnUninstallShell").addEventListener("click", async () => {
    await apiPost("/api/shell/uninstall", {});
    await refreshState();
  });

  document.getElementById("chkRememberTrashInstant").addEventListener("change", async (e) => {
    await apiPost("/api/settings", { remember_trash_for_instant: e.target.checked });
    await refreshState();
  });
}

setupEvents();
refreshState();
