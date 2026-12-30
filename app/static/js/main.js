/* Shared UI interactions, table search, sidebar toggle, and CSRF helper. */

function getCookie(name) {
  const prefix = name + "=";
  const parts = document.cookie.split(";");
  for (let i = 0; i < parts.length; i += 1) {
    const part = parts[i].trim();
    if (part.startsWith(prefix)) {
      return decodeURIComponent(part.slice(prefix.length));
    }
  }
  return "";
}

function getCsrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  return (meta && meta.getAttribute("content")) || getCookie("news_csrf");
}

function countWords(text) {
  const trimmed = (text || "").trim();
  return trimmed ? trimmed.split(/\s+/).length : 0;
}

document.addEventListener("DOMContentLoaded", () => {
  // Attach CSRF header automatically for same-origin jQuery AJAX mutations.
  if (window.jQuery) {
    window.jQuery.ajaxSetup({
      beforeSend(xhr, settings) {
        const method = (settings.type || settings.method || "GET").toUpperCase();
        if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
          const token = getCsrfToken();
          if (token) {
            xhr.setRequestHeader("X-CSRF-Token", token);
          }
        }
      },
    });
  }

  // Sidebar toggle: desktop (>= 992px) toggles `sidebar-mini`, mobile (< 992px) toggles `sidebar-open`
  const desktopQuery = window.matchMedia("(min-width: 992px)");
  const SIDEBAR_MINI_KEY = "fe_news_sidebar_mini";
  const toggleButtons = document.querySelectorAll("[data-sidebar-toggle]");

  const syncSidebarAria = () => {
    const expanded = desktopQuery.matches
      ? !document.body.classList.contains("sidebar-mini")
      : document.body.classList.contains("sidebar-open");
    toggleButtons.forEach((btn) => {
      btn.setAttribute("aria-expanded", expanded ? "true" : "false");
    });
  };

  try {
    if (desktopQuery.matches && localStorage.getItem(SIDEBAR_MINI_KEY) === "1") {
      document.body.classList.add("sidebar-mini");
    }
  } catch (_err) {
    // Ignore storage access errors in restricted modes.
  }
  syncSidebarAria();

  toggleButtons.forEach((btn) => {
    btn.addEventListener("click", () => {
      if (desktopQuery.matches) {
        document.body.classList.remove("sidebar-open");
        const isMini = document.body.classList.toggle("sidebar-mini");
        try {
          localStorage.setItem(SIDEBAR_MINI_KEY, isMini ? "1" : "0");
        } catch (_err) {
          // Ignore storage write errors.
        }
      } else {
        document.body.classList.toggle("sidebar-open");
      }
      syncSidebarAria();
    });
  });

  document.querySelectorAll("[data-sidebar-close]").forEach((el) => {
    el.addEventListener("click", () => {
      document.body.classList.remove("sidebar-open");
      syncSidebarAria();
    });
  });

  desktopQuery.addEventListener("change", (evt) => {
    if (evt.matches) {
      document.body.classList.remove("sidebar-open");
    }
    syncSidebarAria();
  });

  // Table search filtering
  document.querySelectorAll("[data-table-search]").forEach((input) => {
    const tableId = input.getAttribute("data-table-search");
    const table = tableId ? document.getElementById(tableId) : null;
    if (!table) return;
    input.addEventListener("input", () => {
      const term = input.value.trim().toLowerCase();
      table.querySelectorAll("tbody tr").forEach((row) => {
        const text = row.textContent.toLowerCase();
        row.style.display = !term || text.includes(term) ? "" : "none";
      });
    });
  });

  // Word counter and max-word validation for manual news fields
  document.querySelectorAll("[data-max-words]").forEach((field) => {
    const maxWords = parseInt(field.getAttribute("data-max-words") || "0", 10);
    if (!maxWords) return;
    const counterId = field.getAttribute("data-word-counter");
    const feedbackId = field.getAttribute("data-word-feedback");
    const counterEl = counterId ? document.getElementById(counterId) : null;
    const feedbackEl = feedbackId ? document.getElementById(feedbackId) : null;
    const requiredMsg = feedbackEl ? feedbackEl.textContent : "This field is required.";

    const syncWordCount = () => {
      const words = countWords(field.value);
      const exceeded = words > maxWords;
      if (counterEl) {
        counterEl.textContent = `${words} / ${maxWords} words`;
        counterEl.classList.toggle("text-danger", exceeded);
        counterEl.classList.toggle("fw-semibold", exceeded);
        counterEl.classList.toggle("text-muted", !exceeded);
      }
      if (exceeded) {
        const msg = `Maximum ${maxWords} words allowed (currently ${words} words).`;
        field.setCustomValidity(msg);
        if (feedbackEl) {
          feedbackEl.textContent = msg;
        }
      } else {
        field.setCustomValidity("");
        if (feedbackEl) {
          feedbackEl.textContent = field.hasAttribute("required") && !field.value.trim()
            ? requiredMsg
            : `Must not exceed ${maxWords} words.`;
        }
      }
    };

    syncWordCount();
    field.addEventListener("input", syncWordCount);
    field.addEventListener("change", syncWordCount);
  });

  // Bootstrap client-side form validation
  document.querySelectorAll(".needs-validation").forEach((form) => {
    form.addEventListener("submit", (event) => {
      if (!form.checkValidity()) {
        event.preventDefault();
        event.stopPropagation();
      }
      form.classList.add("was-validated");
    });
  });

  // Manual news auto-classify button (only active on manual-news form)
  const titleField = document.getElementById("title-new");
  const categorySelect = document.getElementById("category_id");
  const manualClassifyBtn = document.getElementById("btnClassifyNews");
  if (titleField && categorySelect && manualClassifyBtn) {
    manualClassifyBtn.addEventListener("click", async () => {
      const title = titleField.value.trim();
      const summaryField = document.getElementById("summary-new");
      const contentField = document.getElementById("content-new");
      if (!title) {
        alert("Please enter a title before auto-classifying.");
        return;
      }
      const originalHtml = manualClassifyBtn.innerHTML;
      manualClassifyBtn.disabled = true;
      manualClassifyBtn.textContent = "Classifying...";
      try {
        const csrfMeta = document.querySelector('meta[name="csrf-token"]');
        const csrfToken = (csrfMeta && csrfMeta.getAttribute("content")) || getCookie("news_csrf") || "";
        const rawNewsId = manualClassifyBtn.getAttribute("data-news-id") || "";
        const parsedNewsId = rawNewsId ? parseInt(rawNewsId, 10) : NaN;
        const response = await fetch("/manual-news/get-classify", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-CSRF-Token": csrfToken,
          },
          body: JSON.stringify({
            title,
            summary: summaryField ? summaryField.value : "",
            content: contentField ? contentField.value : "",
            news_id: Number.isInteger(parsedNewsId) ? parsedNewsId : null,
          }),
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) {
          const errMsg =
            (typeof payload.detail === "string" && payload.detail) ||
            (typeof payload.error === "string" && payload.error) ||
            (payload.error && typeof payload.error.message === "string" && payload.error.message) ||
            "Auto-classification failed.";
          throw new Error(errMsg);
        }
        if (payload.category_id != null) {
          categorySelect.value = String(payload.category_id);
        }
      } catch (err) {
        alert(err instanceof Error ? err.message : "Auto-classification failed.");
      } finally {
        manualClassifyBtn.disabled = false;
        manualClassifyBtn.innerHTML = originalHtml;
      }
    });
  }

  // Admin-only live crawl monitor (single persistent SSE stream — zero polling requests)
  const navCrawlingLink = document.getElementById("navCrawlingLink");
  const navCrawlingBadge = document.getElementById("navCrawlingBadge");
  if (navCrawlingLink) {
    const TERMINAL_STATUSES = new Set(["completed", "failed", "cancelled"]);
    let globalSource = null;
    let fallbackPollTimer = null;
    let latestJobSnapshot = null;
    let initialSyncDone = false;
    let initialActiveFlag = false;
    const jobListeners = [];
    const syncListeners = [];

    const isActiveJob = (job) => {
      if (!job) return false;
      const normalized = String(job.status || "").toLowerCase();
      const clsStatus = String(job.classification_status || "").toUpperCase();
      if (clsStatus === "RUNNING") return true;
      return Boolean(normalized) && !TERMINAL_STATUSES.has(normalized);
    };

    const updateSidebarCrawlState = (active, pct) => {
      navCrawlingLink.classList.toggle("is-crawling", active);
      if (!navCrawlingBadge) return;
      if (active) {
        const clamped = Math.max(0, Math.min(100, Number(pct) || 0));
        navCrawlingBadge.textContent = `${clamped}%`;
        navCrawlingBadge.classList.remove("d-none");
      } else {
        navCrawlingBadge.textContent = "";
        navCrawlingBadge.classList.add("d-none");
      }
    };

    const stopFallbackPolling = () => {
      if (fallbackPollTimer) {
        clearInterval(fallbackPollTimer);
        fallbackPollTimer = null;
      }
    };

    const closeAllTransports = () => {
      if (globalSource) {
        globalSource.close();
        globalSource = null;
      }
      stopFallbackPolling();
    };

    const notifySyncOnce = (isActive, job, rawPayload) => {
      if (initialSyncDone) return;
      initialSyncDone = true;
      syncListeners.splice(0).forEach((fn) => {
        try {
          fn({ active: isActive, job, raw: rawPayload });
        } catch (_err) {
          // Ignore listener exception.
        }
      });
    };

    const emitJobUpdate = (job) => {
      if (!job) return;
      latestJobSnapshot = job;
      const running = isActiveJob(job);
      initialActiveFlag = running;
      updateSidebarCrawlState(running, job.progress_pct);
      jobListeners.forEach((fn) => {
        try {
          fn(job);
        } catch (_err) {
          // Ignore subscriber errors so other listeners continue receiving updates.
        }
      });
      if (!running) {
        stopFallbackPolling();
      }
    };

    const startFallbackPolling = (statusUrl) => {
      if (!statusUrl) return;
      stopFallbackPolling();
      const pollOnce = async () => {
        try {
          const resp = await fetch(statusUrl, {
            method: "GET",
            headers: { Accept: "application/json" },
          });
          if (!resp.ok) {
            stopFallbackPolling();
            return;
          }
          const job = await resp.json();
          emitJobUpdate(job);
        } catch (_err) {
          // Transient network failure; keep polling quietly until next tick.
        }
      };
      pollOnce();
      fallbackPollTimer = setInterval(pollOnce, 1000);
    };

    const ensureGlobalStream = () => {
      if (!window.EventSource) return false;
      if (globalSource && globalSource.readyState !== EventSource.CLOSED) {
        return true;
      }
      const es = new EventSource("/api/v1/crawl-jobs/events");
      globalSource = es;
      es.onmessage = (event) => {
        try {
          const payload = JSON.parse(event.data);
          const job = payload && payload.job ? payload.job : null;
          const isActive = Boolean((payload && payload.active) || isActiveJob(job));
          initialActiveFlag = isActive;
          latestJobSnapshot = job;
          updateSidebarCrawlState(isActive, job ? job.progress_pct : 0);

          if (!initialSyncDone) {
            notifySyncOnce(isActive, job, payload);
          } else if (job) {
            emitJobUpdate(job);
          }
        } catch (_err) {
          // Ignore malformed keep-alive or partial payload.
        }
      };
      es.onerror = () => {
        // When readyState is CONNECTING, native EventSource auto-reconnects seamlessly.
        // Only tear down when permanently CLOSED (e.g., 401/403 after sign-out).
        if (es.readyState === EventSource.CLOSED) {
          if (globalSource === es) {
            globalSource = null;
          }
          notifySyncOnce(false, null, null);
        }
      };
      return true;
    };

    const connectJobStream = (jobId, _eventsUrl, statusUrl) => {
      updateSidebarCrawlState(
        true,
        latestJobSnapshot?.id === jobId ? latestJobSnapshot.progress_pct : 0
      );
      if (ensureGlobalStream()) {
        return;
      }
      const resolvedStatusUrl = statusUrl || (jobId ? `/api/v1/crawl-jobs/${jobId}` : "");
      if (resolvedStatusUrl) {
        startFallbackPolling(resolvedStatusUrl);
      }
    };

    window.addEventListener("pagehide", closeAllTransports);

    window.feCrawlMonitor = {
      onInitialSync(fn) {
        if (typeof fn !== "function") return;
        if (initialSyncDone) {
          fn({ active: initialActiveFlag, job: latestJobSnapshot });
        } else {
          syncListeners.push(fn);
        }
      },
      onJobUpdate(fn) {
        if (typeof fn === "function") {
          jobListeners.push(fn);
        }
      },
      notifyJobSnapshot: emitJobUpdate,
      connectJob: connectJobStream,
      stop: closeAllTransports,
    };

    if (!ensureGlobalStream()) {
      fetch("/api/v1/crawl-jobs/active", {
        method: "GET",
        headers: { Accept: "application/json" },
      })
        .then((resp) => (resp.ok ? resp.json() : null))
        .then((payload) => {
          const job = payload && payload.job ? payload.job : null;
          const isActive = Boolean(payload && payload.active && job);
          initialActiveFlag = isActive;
          latestJobSnapshot = job;
          updateSidebarCrawlState(isActive, job ? job.progress_pct : 0);
          notifySyncOnce(isActive, job, payload);
          if (isActive && job) {
            startFallbackPolling(payload.status_url || `/api/v1/crawl-jobs/${job.id}`);
          }
        })
        .catch(() => {
          notifySyncOnce(false, null, null);
        });
    }
  }
});
