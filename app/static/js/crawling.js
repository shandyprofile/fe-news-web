(function () {
  let pollTimer = null;
  let currentJobId = null;

  function updateProgressBar(percentage) {
    const progressBar = document.getElementById("crawlProgress");
    if (!progressBar) return;
    progressBar.style.width = percentage + "%";
    progressBar.setAttribute("aria-valuenow", String(percentage));
    progressBar.textContent = percentage + "%";
  }

  function addLogs(logMessages) {
    if (!logMessages) return;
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
    $("#crawlStatus").text("Waiting to start...");
    $("#crawlLogs").empty();
  }

  function statusInProgress() {
    $("#crawlProgress").addClass("progress-bar-animated progress-bar-striped").removeClass("bg-success bg-danger");
    $("#crawlStatus").text("Crawling in progress...");
  }

  function statusCompleted() {
    updateCrawlingButton(false, '<i class="bi bi-robot"></i> Start Crawling');
    $("#crawlProgress").removeClass("progress-bar-animated progress-bar-striped").addClass("bg-success");
    $("#crawlStatus").text("Crawling completed.");
  }

  function statusFailed() {
    updateCrawlingButton(false, '<i class="bi bi-robot"></i> Start Crawling');
    $("#crawlProgress").removeClass("progress-bar-animated progress-bar-striped").addClass("bg-danger");
    $("#crawlStatus").text("Crawling failed.");
  }

  function classifyImportedNews(createdIds, jobId) {
    if (!createdIds || !createdIds.length) {
      location.reload();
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
        $("#crawlStatus").text("Crawling, import, and classification completed.");
        location.reload();
      },
      error() {
        $("#crawlStatus").text("Crawling and import completed, but AI classification failed.");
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
        image_url: item.thumbnail || null,
        source_url: item.url || null,
      }));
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
        statusFailed();
      },
    });
  }

  function startPolling(statusUrl) {
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(() => {
      $.ajax({
        url: statusUrl,
        method: "GET",
        dataType: "json",
        success(job) {
          const pct = job.progress_pct || 0;
          updateProgressBar(pct);
          addLogs(job.progress_logs || []);
          const normalized = String(job.status || "").toLowerCase();
          if (normalized === "completed") {
            clearInterval(pollTimer);
            pollTimer = null;
            statusCompleted();
            importResults(job.result, currentJobId);
          } else if (normalized === "failed" || normalized === "cancelled") {
            clearInterval(pollTimer);
            pollTimer = null;
            statusFailed();
          }
        },
        error() {
          clearInterval(pollTimer);
          pollTimer = null;
          statusFailed();
        },
      });
    }, 500);
  }

  $("#btnCrawling").on("click", function () {
    statusWaiting();
    updateCrawlingButton(true, '<span class="spinner-border spinner-border-sm me-1"></span> Starting...');
    $.ajax({
      url: "/api/v1/crawl-jobs",
      method: "POST",
      contentType: "application/json",
      headers: {
        "X-CSRF-Token": typeof getCsrfToken === "function" ? getCsrfToken() : "",
      },
      data: JSON.stringify({}),
      success(res) {
        statusInProgress();
        currentJobId = (res && (res.job_id || res.id)) || null;
        if (res && res.status_url) {
          startPolling(res.status_url);
        }
      },
      error(xhr) {
        statusFailed();
        const detail = xhr.responseJSON?.detail;
        const detailMsg =
          typeof detail === "string"
            ? detail
            : detail?.error || detail?.message || null;
        const msg =
          detailMsg ||
          xhr.responseJSON?.error?.message ||
          (xhr.status ? `Request failed (HTTP ${xhr.status}).` : "Network error while contacting server.");
        $("#crawlStatus").text(msg);
      },
    });
  });
})();
