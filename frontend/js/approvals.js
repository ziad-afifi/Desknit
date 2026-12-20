/**
 * Layer-2 Pending Approvals modal controller and live top-bar badge.
 * Strictly builds dynamic DOM via createElement/textContent with zero unsafe HTML sinks.
 */

import { copyText } from "/js/clipboard.js";

const DEFAULT_SHORT_NAME_MAX = 40;

function formatTimestamp(isoString) {
  if (!isoString) return "";
  const date = new Date(isoString);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleString(undefined, {
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function deriveShortName(command) {
  const cleaned = String(command || "").trim().replace(/\s+/g, " ");
  if (!cleaned) return "Promoted Command";
  if (cleaned.length <= DEFAULT_SHORT_NAME_MAX) return cleaned;
  return `${cleaned.slice(0, DEFAULT_SHORT_NAME_MAX - 1)}…`;
}

function createBadge(text, className) {
  const badge = document.createElement("span");
  badge.className = className;
  badge.textContent = text;
  return badge;
}

function formatApprovalOutputForCopy(approval) {
  const args = approval.arguments || {};
  const summary = String(
    approval.summary ||
      (approval.tool_name === "propose_shell_command" ? args.command : "") ||
      approval.tool_name ||
      ""
  );
  const cwdValue = approval.cwd || args.cwd || "";
  const status = String(approval.status || "PENDING").toUpperCase();
  const hasRc = approval.returncode !== null && approval.returncode !== undefined;
  const statusLine = hasRc ? `status: ${status} (exit ${approval.returncode})` : `status: ${status}`;

  const lines = [`$ ${summary}`];
  if (cwdValue) {
    lines.push(`cwd: ${cwdValue}`);
  }
  lines.push(statusLine);
  lines.push("--- stdout ---");
  lines.push(String(approval.output || ""));
  if (approval.error) {
    lines.push("--- stderr ---");
    lines.push(String(approval.error));
  }
  return lines.join("\n");
}

export function createApprovalsController({
  apiRequest,
  showToast,
  openModal,
  closeModal,
  openActionModalWithPreset,
}) {
  const state = {
    approvals: [],
    filter: "PENDING",
    pendingCount: 0,
    loading: false,
    loadSeq: 0,
    modalOpen: false,
    executingIds: new Set(),
  };

  const el = {
    btnOpen: document.getElementById("btn-approvals"),
    badge: document.getElementById("approvals-badge"),
    modal: document.getElementById("approvals-modal"),
    btnFilterPending: document.getElementById("approvals-filter-pending"),
    btnFilterAll: document.getElementById("approvals-filter-all"),
    btnRefresh: document.getElementById("btn-approvals-refresh"),
    list: document.getElementById("approvals-list"),
  };

  function setPendingCount(count) {
    const normalized = Math.max(0, Number.isFinite(Number(count)) ? Number(count) : 0);
    state.pendingCount = normalized;
    if (el.badge) {
      el.badge.textContent = String(normalized);
      el.badge.classList.toggle("has-pending", normalized > 0);
    }
    if (el.btnOpen) {
      el.btnOpen.classList.toggle("has-pending", normalized > 0);
    }
  }

  function updateFilterTabs() {
    const isPending = state.filter === "PENDING";
    if (el.btnFilterPending) {
      el.btnFilterPending.classList.toggle("is-active", isPending);
      el.btnFilterPending.setAttribute("aria-selected", String(isPending));
    }
    if (el.btnFilterAll) {
      el.btnFilterAll.classList.toggle("is-active", !isPending);
      el.btnFilterAll.setAttribute("aria-selected", String(!isPending));
    }
  }

  function buildTargetText(approval) {
    const args = approval.arguments || {};
    if (approval.tool_name === "propose_shell_command" && args.command) {
      return String(args.command);
    }
    if (approval.tool_name === "delete_path" && args.path) {
      return String(args.path);
    }
    return String(approval.summary || approval.tool_name || "");
  }

  function buildOutputBlock(approval) {
    const stdoutText = String(approval.output || "");
    const stderrText = String(approval.error || "");
    if (!stdoutText && !stderrText) return null;

    const details = document.createElement("details");
    details.className = "approval-output-details";
    // Expand output for both FAILED and EXECUTED so exit-0 output is immediately visible.
    details.open = approval.status === "FAILED" || approval.status === "EXECUTED";

    const summary = document.createElement("summary");
    summary.textContent = stderrText && !stdoutText ? "Error output" : "Command output";
    details.appendChild(summary);

    const body = document.createElement("div");
    body.className = "approval-output-body";

    if (stdoutText) {
      const label = document.createElement("span");
      label.className = "approval-output-label";
      label.textContent = "stdout";
      body.appendChild(label);

      const pre = document.createElement("pre");
      pre.className = "approval-output-pre mono";
      pre.textContent = stdoutText;
      body.appendChild(pre);
    }

    if (stderrText) {
      const label = document.createElement("span");
      label.className = "approval-output-label approval-output-label-err";
      label.textContent = "stderr";
      body.appendChild(label);

      const pre = document.createElement("pre");
      pre.className = "approval-output-pre approval-output-pre-err mono";
      pre.textContent = stderrText;
      body.appendChild(pre);
    }

    details.appendChild(body);
    return details;
  }

  function buildApprovalCard(approval) {
    const card = document.createElement("article");
    card.className = `approval-card approval-status-${approval.status}`;
    card.dataset.approvalId = String(approval.id);

    const header = document.createElement("div");
    header.className = "approval-card-header";

    const badges = document.createElement("div");
    badges.className = "approval-badges";

    const toolEl = document.createElement("span");
    toolEl.className = "approval-tool mono";
    toolEl.textContent = `#${approval.id} · ${approval.tool_name}`;
    badges.appendChild(toolEl);

    const risk = String(approval.risk_level || "medium").toLowerCase();
    badges.appendChild(createBadge(risk, `approval-pill risk-${risk}`));

    const status = String(approval.status || "PENDING").toUpperCase();
    badges.appendChild(createBadge(status, `approval-pill ap-status-${status}`));

    const requester = String(approval.requester || "User");
    badges.appendChild(createBadge(requester, "approval-pill requester-pill"));

    if (approval.requires_sudo) {
      badges.appendChild(createBadge("sudo/elevated", "approval-pill elevated-pill"));
    }

    if (
      (status === "EXECUTED" || status === "FAILED") &&
      approval.returncode !== null &&
      approval.returncode !== undefined
    ) {
      const rc = Number(approval.returncode);
      badges.appendChild(
        createBadge(
          `exit ${rc}`,
          rc === 0 ? "approval-pill exit-ok" : "approval-pill exit-err"
        )
      );
    }

    header.appendChild(badges);

    const tsText = formatTimestamp(approval.created_at);
    if (tsText) {
      const tsEl = document.createElement("span");
      tsEl.className = "approval-ts mono";
      tsEl.textContent = tsText;
      header.appendChild(tsEl);
    }

    card.appendChild(header);

    const targetPre = document.createElement("pre");
    targetPre.className = "approval-target mono";
    targetPre.textContent = buildTargetText(approval);
    card.appendChild(targetPre);

    const args = approval.arguments || {};
    const cwdValue = approval.cwd || args.cwd || "";
    const venvBinValue =
      typeof args.venv_bin === "string" && args.venv_bin.trim() ? args.venv_bin.trim() : "";
    const reasonValue = approval.reason || args.reason || "";

    if (cwdValue || venvBinValue || reasonValue) {
      const meta = document.createElement("div");
      meta.className = "approval-meta";

      if (cwdValue) {
        const cwdRow = document.createElement("div");
        cwdRow.className = "approval-meta-row";
        const key = document.createElement("span");
        key.className = "approval-meta-key";
        key.textContent = "cwd:";
        const val = document.createElement("span");
        val.className = "approval-meta-val mono";
        val.textContent = String(cwdValue);
        cwdRow.appendChild(key);
        cwdRow.appendChild(val);
        meta.appendChild(cwdRow);
      }

      if (venvBinValue) {
        const venvRow = document.createElement("div");
        venvRow.className = "approval-meta-row";
        const key = document.createElement("span");
        key.className = "approval-meta-key";
        key.textContent = "venv:";
        const val = document.createElement("span");
        val.className = "approval-meta-val mono";
        val.textContent = venvBinValue;
        venvRow.appendChild(key);
        venvRow.appendChild(val);
        meta.appendChild(venvRow);
      }

      if (reasonValue) {
        const reasonRow = document.createElement("div");
        reasonRow.className = "approval-meta-row";
        const key = document.createElement("span");
        key.className = "approval-meta-key";
        key.textContent = "reason:";
        const val = document.createElement("span");
        val.className = "approval-meta-val";
        val.textContent = String(reasonValue);
        reasonRow.appendChild(key);
        reasonRow.appendChild(val);
        meta.appendChild(reasonRow);
      }

      card.appendChild(meta);
    }

    if (status === "EXECUTED" || status === "FAILED") {
      const outputBlock = buildOutputBlock(approval);
      if (outputBlock) {
        card.appendChild(outputBlock);
      }
    }

    const actions = document.createElement("div");
    actions.className = "approval-actions";

    const hasOutput = Boolean(approval.output || approval.error);
    if (hasOutput) {
      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "btn btn-sm btn-secondary";
      copyBtn.textContent = "Copy output";
      copyBtn.addEventListener("click", async () => {
        const ok = await copyText(formatApprovalOutputForCopy(approval));
        if (ok) {
          showToast("Output copied", "success");
        } else {
          showToast("Copy failed — select the text manually", "error");
        }
      });
      actions.appendChild(copyBtn);
    }

    if (status === "PENDING") {
      const isExecuting = state.executingIds.has(approval.id);

      const approveBtn = document.createElement("button");
      approveBtn.type = "button";
      approveBtn.className = "btn btn-sm btn-run";
      approveBtn.disabled = isExecuting;
      approveBtn.textContent = isExecuting ? "Executing…" : "Approve";
      approveBtn.addEventListener("click", () => handleApprove(approval.id));
      actions.appendChild(approveBtn);

      const rejectBtn = document.createElement("button");
      rejectBtn.type = "button";
      rejectBtn.className = "btn btn-sm btn-off";
      rejectBtn.disabled = isExecuting;
      rejectBtn.textContent = "Reject";
      rejectBtn.addEventListener("click", () => handleReject(approval.id));
      actions.appendChild(rejectBtn);
    } else if (
      approval.tool_name === "propose_shell_command" &&
      status === "EXECUTED" &&
      args.command &&
      typeof openActionModalWithPreset === "function"
    ) {
      const promoteBtn = document.createElement("button");
      promoteBtn.type = "button";
      promoteBtn.className = "btn btn-sm btn-secondary";
      promoteBtn.textContent = "+ Save to Quick Actions";
      promoteBtn.addEventListener("click", () => {
        closeApprovalsModal();
        openActionModalWithPreset({
          name: deriveShortName(args.command),
          category: "custom",
          start_cmd: String(args.command),
          stop_cmd: "",
          cwd: String(args.cwd || approval.cwd || ""),
          is_one_shot: true,
        });
      });
      actions.appendChild(promoteBtn);
    }

    if (actions.childNodes.length > 0) {
      card.appendChild(actions);
    }

    return card;
  }

  function renderList() {
    if (!el.list) return;
    el.list.replaceChildren();

    if (state.loading && state.approvals.length === 0) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "Loading approvals…";
      el.list.appendChild(empty);
      return;
    }

    if (state.approvals.length === 0) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent =
        state.filter === "PENDING"
          ? "No pending approvals right now."
          : "No approval requests recorded yet.";
      el.list.appendChild(empty);
      return;
    }

    const fragment = document.createDocumentFragment();
    for (const approval of state.approvals) {
      fragment.appendChild(buildApprovalCard(approval));
    }
    el.list.appendChild(fragment);
  }

  async function loadApprovals({ silent = false } = {}) {
    // Monotonic sequence prevents older in-flight responses from overwriting newer state.
    const seq = ++state.loadSeq;
    state.loading = true;
    if (!silent) renderList();

    try {
      const query =
        state.filter === "PENDING" ? "/api/approvals?status=PENDING" : "/api/approvals";
      const data = await apiRequest(query);
      if (seq !== state.loadSeq) return;
      state.approvals = Array.isArray(data?.approvals) ? data.approvals : [];
      if (data?.pending_count !== undefined) {
        setPendingCount(data.pending_count);
      }
    } catch (err) {
      if (seq !== state.loadSeq) return;
      if (!silent) {
        showToast(`Failed to load approvals: ${err.message}`, "error");
      }
    } finally {
      if (seq === state.loadSeq) {
        state.loading = false;
        renderList();
      }
    }
  }

  async function handleApprove(approvalId) {
    if (state.executingIds.has(approvalId)) return;
    state.executingIds.add(approvalId);
    renderList();

    try {
      const result = await apiRequest(`/api/approvals/${approvalId}/approve`, {
        method: "POST",
      });
      if (result?.pending_count !== undefined) {
        setPendingCount(result.pending_count);
      }
      const updated = result?.approval;
      if (updated?.status === "EXECUTED") {
        showToast(`Approval #${approvalId} executed (exit ${updated.returncode ?? 0})`, "success");
      } else if (updated?.status === "FAILED") {
        showToast(`Approval #${approvalId} failed (exit ${updated.returncode ?? 1})`, "error");
      } else {
        showToast(`Approval #${approvalId} processed`, "info");
      }

      if (state.filter === "PENDING" && updated) {
        // Keep the just-executed card visible until next refresh so user sees output immediately.
        const idx = state.approvals.findIndex((item) => item.id === approvalId);
        if (idx >= 0) {
          state.approvals[idx] = updated;
        }
      } else {
        await loadApprovals({ silent: true });
      }
    } catch (err) {
      showToast(`Approve failed: ${err.message}`, "error");
      await loadApprovals({ silent: true });
    } finally {
      state.executingIds.delete(approvalId);
      renderList();
    }
  }

  async function handleReject(approvalId) {
    if (state.executingIds.has(approvalId)) return;
    state.executingIds.add(approvalId);
    renderList();

    try {
      const result = await apiRequest(`/api/approvals/${approvalId}/reject`, {
        method: "POST",
      });
      if (result?.pending_count !== undefined) {
        setPendingCount(result.pending_count);
      }
      showToast(`Rejected approval #${approvalId}`, "info");
      await loadApprovals({ silent: true });
    } catch (err) {
      showToast(`Reject failed: ${err.message}`, "error");
      await loadApprovals({ silent: true });
    } finally {
      state.executingIds.delete(approvalId);
      renderList();
    }
  }

  function handleEvent(payload) {
    if (!payload) return;
    if (payload.pending_count !== undefined) {
      setPendingCount(payload.pending_count);
    }
    const isVisible = el.modal && !el.modal.classList.contains("hidden");
    if (!isVisible) return;

    const approval = payload.approval;
    if (approval && payload.type === "approval_created") {
      // Prepend immediately so the new card appears even if a just-executed card is showing,
      // then reconcile with the server via silent reload.
      state.approvals = [
        approval,
        ...state.approvals.filter((item) => item.id !== approval.id),
      ];
      renderList();
      loadApprovals({ silent: true });
      return;
    }
    if (approval && payload.type === "approval_updated") {
      const idx = state.approvals.findIndex((item) => item.id === approval.id);
      if (idx >= 0) {
        state.approvals[idx] = approval;
        renderList();
        return;
      }
    }
    loadApprovals({ silent: true });
  }

  function openApprovalsModal(options = {}) {
    if (options && (options.filter === "PENDING" || options.filter === "ALL")) {
      state.filter = options.filter;
    }
    state.modalOpen = true;
    updateFilterTabs();
    openModal(el.modal);
    loadApprovals();
  }

  function closeApprovalsModal() {
    state.modalOpen = false;
    closeModal(el.modal);
  }

  function bindEvents() {
    if (el.btnOpen) {
      el.btnOpen.addEventListener("click", () => openApprovalsModal());
    }
    if (el.btnFilterPending) {
      el.btnFilterPending.addEventListener("click", () => {
        state.filter = "PENDING";
        updateFilterTabs();
        loadApprovals();
      });
    }
    if (el.btnFilterAll) {
      el.btnFilterAll.addEventListener("click", () => {
        state.filter = "ALL";
        updateFilterTabs();
        loadApprovals();
      });
    }
    if (el.btnRefresh) {
      el.btnRefresh.addEventListener("click", async () => {
        el.btnRefresh.disabled = true;
        el.btnRefresh.textContent = "Refreshing…";
        try {
          await loadApprovals();
        } finally {
          el.btnRefresh.disabled = false;
          el.btnRefresh.textContent = "Refresh";
        }
      });
    }
  }

  async function init() {
    bindEvents();
    updateFilterTabs();
    try {
      const data = await apiRequest("/api/approvals?status=PENDING");
      if (data?.pending_count !== undefined) {
        setPendingCount(data.pending_count);
      }
    } catch {
      // Initial badge will also be synced from the /ws/status snapshot event.
    }
  }

  return {
    init,
    setPendingCount,
    handleEvent,
    loadApprovals,
    openApprovalsModal,
    closeApprovalsModal,
  };
}
