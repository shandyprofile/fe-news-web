(function () {
  let localPollTimer = null;
  let localEventSource = null;
  let currentJobId = null;
  const processedFallbackJobs = new Set();

  function updateProgressBar(percentage) {
    const progressBar = document.getElementById("crawlProgress");
    if (!progressBar) return;
    const clamped = Math.max(0, Math.min(100, Number(percentage) || 0));
    progressBar.style.width = clamped + "%";
    progressBar.setAttribute("aria-valuenow", String(clamped));
    progressBar.textContent = clamped + "%";
  }

  function addLogs(logMessages) {
    if (!Array.isArray(logMessages)) return;
    const logs = $("#crawlLogs");
    logs.empty();
    for (let i = 0; i < logMessages.length; i += 1) {
      logs.append($("<div>").text(logMessages[i]));
    }
    if (logs[0]) {
      logs.scrollTop(logs[0].scrollHeight);
    }
  }

  function updateCrawlingButton(isDisabled, buttonHtml) {
    $("#btnCrawling").prop("disabled", isDisabled).html(buttonHtml);
  }

  function statusWaiting() {
    updateProgressBar(0);
    $("#crawlProgress").removeClass("bg-success bg-danger");
    $("#crawlStatus").text("Waiting to start...");
    $("#crawlLogs").empty();
  }

  function statusInProgress(stepLabel) {
    updateCrawlingButton(
      true,
      '<span class="spinner-border spinner-border-sm me-1"></span> Crawling in progress...'
    );
    $("#crawlProgress")
      .addClass("progress-bar-animated progress-bar-striped")
      .removeClass("bg-success bg-danger");
    const suffix = stepLabel ? ` (${stepLabel})` : "";
    $("#crawlStatus").text(`Crawling in progress${suffix}...`);
  }

  function statusCompleted(message) {
    updateCrawlingButton(false, '<i class="bi bi-robot"></i> Start Crawling');
    $("#crawlProgress")
      .removeClass("progress-bar-animated progress-bar-striped bg-danger")
      .addClass("bg-success");
    $("#crawlStatus").text(message || "Crawling completed.");
  }

  function statusFailed(message) {
    updateCrawlingButton(false, '<i class="bi bi-robot"></i> Start Crawling');
    $("#crawlProgress")
      .removeClass("progress-bar-animated progress-bar-striped bg-success")
      .addClass("bg-danger");
    $("#crawlStatus").text(message || "Crawling failed.");
  }

  function classifyImportedNews(createdIds, jobId) {
    if (!createdIds || !createdIds.length) {
      statusCompleted("Crawling completed.");
      return;
    }
    $("#crawlStatus").text("Classifying imported articles...");
    $.ajax({
      url: "/fe-news/classify",
      method: "POST",
      contentType: "application/json",
      headers: {
        "X-CSRF-Token": typeof getCsrfToken === "function" ? getCsrfToken() : "",
      },
      data: JSON.stringify({
        news_ids: createdIds,
        crawl_job_id: jobId || null,
      }),
      success() {
        statusCompleted("Crawling, import, and classification completed.");
      },
      error() {
        statusCompleted("Crawling and import completed, but AI classification failed.");
      },
    });
  }

  function importResults(result, jobId) {
    if (!result || !result.data) return;
    const items = Object.values(result.data)
      .flat()
      .map((item) => ({
        title: item.title || "",
        summary: item.summary || null,
        content: item.content || "",
        category: item.category || null,
        tags: item.tags || null,
        image_url: item.thumbnail || item.image_url || null,
        source_url: item.url || item.source_url || null,
      }))
      .filter((item) => item.title && item.content);
    if (!items.length) return;

    $("#crawlStatus").text("Importing crawled articles...");
    $.ajax({
      url: "/api/v1/news/crawler-import",
      method: "POST",
      contentType: "application/json",
      headers: {
        "X-CSRF-Token": typeof getCsrfToken === "function" ? getCsrfToken() : "",
      },
      data: JSON.stringify({ items, crawl_job_id: jobId || null }),
      success(res) {
        const createdIds = res && Array.isArray(res.created_ids) ? res.created_ids : [];
        classifyImportedNews(createdIds, jobId);
      },
      error() {
        statusFailed("Crawling finished, but importing articles failed.");
      },
    });
  }

  function applyJobSnapshot(job) {
    if (!job) return;
    currentJobId = job.id || currentJobId;
    updateProgressBar(job.progress_pct || 0);
    addLogs(job.progress_logs || []);

    const normalized = String(job.status || "").toLowerCase();
    const clsStatus = String(job.classification_status || "").toUpperCase();
    if (normalized === "completed") {
      if (clsStatus === "RUNNING") {
        updateCrawlingButton(
          true,
          '<span class="spinner-border spinner-border-sm me-1"></span> Classifying...'
        );
        $("#crawlProgress")
          .removeClass("bg-danger")
          .addClass("bg-success progress-bar-animated progress-bar-striped");
        $("#crawlStatus").text("Crawling completed (100%). Classifying articles with AI...");
        return;
      }

      let doneMsg = "Crawling completed.";
      if (clsStatus === "FAILED") {
        doneMsg = "Crawling and import completed (AI auto-classification skipped/failed).";
      } else if (clsStatus === "COMPLETED" && Array.isArray(job.imported_news_ids) && job.imported_news_ids.length > 0) {
        doneMsg = `Crawling and AI classification completed (${job.imported_news_ids.length} new article(s) imported).`;
      } else if (Array.isArray(job.imported_news_ids) && job.imported_news_ids.length > 0) {
        doneMsg = `Crawling completed (${job.imported_news_ids.length} new article(s) imported).`;
      }
      statusCompleted(doneMsg);

      // Fallback only when backend worker did not already run post-crawl processing.
      const hasBackendPostProcess =
        Boolean(job.classification_status) ||
        (Array.isArray(job.imported_news_ids) && job.imported_news_ids.length > 0);
      if (!hasBackendPostProcess && job.id && !processedFallbackJobs.has(job.id)) {
        processedFallbackJobs.add(job.id);
        importResults(job.result, job.id);
      }
    } else if (normalized === "failed" || normalized === "cancelled") {
      statusFailed(job.error_message || `Crawling ${normalized}.`);
    } else if (normalized) {
      statusInProgress(job.current_step || normalized);
    }
  }

  function stopLocalTransport() {
    if (localEventSource) {
      localEventSource.close();
      localEventSource = null;
    }
    if (localPollTimer) {
      clearInterval(localPollTimer);
      localPollTimer = null;
    }
  }

  function startLocalPolling(statusUrl) {
    stopLocalTransport();
    if (!statusUrl) return;
    localPollTimer = setInterval(() => {
      $.ajax({
        url: statusUrl,
        method: "GET",
        dataType: "json",
        success(job) {
          applyJobSnapshot(job);
          const normalized = String(job.status || "").toLowerCase();
          const clsStatus = String(job.classification_status || "").toUpperCase();
          if (
            (normalized === "completed" || normalized === "failed" || normalized === "cancelled") &&
            clsStatus !== "RUNNING"
          ) {
            stopLocalTransport();
          }
        },
        error() {
          stopLocalTransport();
        },
      });
    }, 1000);
  }

  function attachJobStream(jobId, eventsUrl, statusUrl) {
    const resolvedEventsUrl = eventsUrl || (jobId ? `/api/v1/crawl-jobs/${jobId}/events` : "");
    const resolvedStatusUrl = statusUrl || (jobId ? `/api/v1/crawl-jobs/${jobId}` : "");
    if (window.feCrawlMonitor) {
      window.feCrawlMonitor.connectJob(jobId, resolvedEventsUrl, resolvedStatusUrl);
      return;
    }

    stopLocalTransport();
    if (window.EventSource && resolvedEventsUrl) {
      const es = new EventSource(resolvedEventsUrl);
      localEventSource = es;
      es.onmessage = (event) => {
        try {
          const job = JSON.parse(event.data);
          applyJobSnapshot(job);
          const normalized = String(job.status || "").toLowerCase();
          const clsStatus = String(job.classification_status || "").toUpperCase();
          if (
            (normalized === "completed" || normalized === "failed" || normalized === "cancelled") &&
            clsStatus !== "RUNNING"
          ) {
            stopLocalTransport();
          }
        } catch (_err) {
          // Ignore malformed event frame.
        }
      };
      es.onerror = () => {
        if (localEventSource === es) {
          startLocalPolling(resolvedStatusUrl);
        }
      };
    } else {
      startLocalPolling(resolvedStatusUrl);
    }
  }

  let syncInitialized = false;
  function initCrawlDashboardSync() {
    if (syncInitialized) return;
    syncInitialized = true;
    if (window.feCrawlMonitor) {
      window.feCrawlMonitor.onJobUpdate((job) => {
        applyJobSnapshot(job);
      });
      window.feCrawlMonitor.onInitialSync(({ job }) => {
        if (job) {
          applyJobSnapshot(job);
        }
      });
      return;
    }

    $.ajax({
      url: "/api/v1/crawl-jobs/active",
      method: "GET",
      dataType: "json",
      success(payload) {
        if (payload && payload.job) {
          applyJobSnapshot(payload.job);
          if (payload.active) {
            attachJobStream(payload.job.id, payload.events_url, payload.status_url);
          }
        }
      },
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initCrawlDashboardSync);
  } else {
    initCrawlDashboardSync();
  }

  $("#btnCrawling").on("click", function () {
    statusWaiting();
    updateCrawlingButton(
      true,
      '<span class="spinner-border spinner-border-sm me-1"></span> Starting...'
    );
    $.ajax({
      url: "/api/v1/crawl-jobs",
      method: "POST",
      contentType: "application/json",
      headers: {
        "X-CSRF-Token": typeof getCsrfToken === "function" ? getCsrfToken() : "",
      },
      data: JSON.stringify({}),
      success(res) {
        currentJobId = (res && (res.job_id || res.id)) || null;
        statusInProgress("Starting");
        attachJobStream(currentJobId, res && res.events_url, res && res.status_url);
      },
      error(xhr) {
        const detail = xhr.responseJSON?.detail;
        // If another crawl job (or scheduled worker) is already active, seamlessly attach to it!
        if (xhr.status === 409) {
          if (detail && detail.active_job_id) {
            currentJobId = detail.active_job_id;
            statusInProgress("Running");
            attachJobStream(detail.active_job_id, detail.events_url, detail.status_url);
            return;
          }
          $.ajax({
            url: "/api/v1/crawl-jobs/active",
            method: "GET",
            dataType: "json",
            success(payload) {
              if (payload && payload.job) {
                applyJobSnapshot(payload.job);
                if (payload.active) {
                  attachJobStream(payload.job.id, payload.events_url, payload.status_url);
                }
                return;
              }
              statusFailed("Another crawl job is already active.");
            },
            error() {
              statusFailed("Another crawl job is already active.");
            },
          });
          return;
        }
        statusFailed();
        const detailMsg =
          typeof detail === "string"
            ? detail
            : detail?.error || detail?.message || null;
        const msg =
          detailMsg ||
          xhr.responseJSON?.error?.message ||
          (xhr.status
            ? `Request failed (HTTP ${xhr.status}).`
            : "Network error while contacting server.");
        $("#crawlStatus").text(msg);
      },
    });
  });
})();
