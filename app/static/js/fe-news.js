(function () {
  const dataEl = document.getElementById("fe-news-bootstrap");
  if (!dataEl) return;

  const bootstrap = JSON.parse(dataEl.textContent || "{}");
  const categoryList = bootstrap.categoryList || [];
  const uncategorizedNews = bootstrap.uncategorizedNews || [];
  const defaultImageUrl = bootstrap.defaultImageUrl || "/static/images/fe_new_default.png";
  const timeSchedule = (bootstrap.timeSchedule || "15:00").trim() || "15:00";

  const allNewsList = [
    ...categoryList.flatMap((category) => category.news || []),
    ...uncategorizedNews,
  ];
  const archiveList = [...uncategorizedNews];

  let categorySortables = [];
  let archiveSortable = null;

  function formatCreatedAt(raw) {
    if (!raw) return "-";
    return String(raw).replace("T", " ").slice(0, 19);
  }

  function isFeaturedCategory(category) {
    const name = (category && category.category ? String(category.category) : "").trim().toLowerCase();
    return name === "tiêu điểm" || name === "tieu diem";
  }

  function getTodayLocalDateStr() {
    const now = new Date();
    const y = now.getFullYear();
    const m = String(now.getMonth() + 1).padStart(2, "0");
    const d = String(now.getDate()).padStart(2, "0");
    return `${y}-${m}-${d}`;
  }

  function parseScheduleTime(scheduleStr) {
    const match = /^([01]?\d|2[0-3]):([0-5]\d)$/.exec(scheduleStr);
    if (!match) return { hours: 15, minutes: 0, label: "15:00" };
    const hours = Number(match[1]);
    const minutes = Number(match[2]);
    return {
      hours,
      minutes,
      label: `${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}`,
    };
  }

  function getScheduleWindow(dateStr) {
    if (!dateStr) return null;
    const parts = dateStr.split("-").map(Number);
    if (parts.length !== 3 || parts.some(Number.isNaN)) return null;
    const { hours, minutes, label } = parseScheduleTime(timeSchedule);
    const end = new Date(parts[0], parts[1] - 1, parts[2], hours, minutes, 0, 0);
    const start = new Date(end.getTime() - 24 * 60 * 60 * 1000);
    return { start, end, label };
  }

  function parseItemDate(raw) {
    if (!raw) return null;
    const str = String(raw).trim();
    const match = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?/.exec(str);
    if (match) {
      return new Date(
        Number(match[1]),
        Number(match[2]) - 1,
        Number(match[3]),
        Number(match[4]),
        Number(match[5]),
        Number(match[6] || 0),
        0
      );
    }
    const parsed = new Date(str);
    return Number.isNaN(parsed.getTime()) ? null : parsed;
  }

  function formatDisplayDate(dt) {
    const d = String(dt.getDate()).padStart(2, "0");
    const m = String(dt.getMonth() + 1).padStart(2, "0");
    const y = dt.getFullYear();
    return `${d}/${m}/${y}`;
  }

  function safeImageUrl(rawUrl) {
    if (typeof rawUrl !== "string") return defaultImageUrl;
    const trimmed = rawUrl.trim();
    if (!trimmed) return defaultImageUrl;
    if (trimmed.startsWith("/") && !trimmed.startsWith("//")) return trimmed;
    if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) return trimmed;
    return defaultImageUrl;
  }

  function createNewsCard(item) {
    const card = $("<div>").addClass("card news-card mb-3").attr("data-id", item.id);

    const actions = $("<div>").addClass("d-flex align-items-center gap-2");
    $("<i>")
      .addClass("bi bi-pencil-square card-action-btn detail-btn")
      .attr("title", "Details")
      .on("click", () => {
        location.href = "/fe-news/edit-new/" + item.id;
      })
      .appendTo(actions);

    $("<i>")
      .addClass("bi bi-trash card-action-btn delete-btn")
      .attr("title", "Remove")
      .on("click", () => removeDraftItem(item.id))
      .appendTo(actions);

    const cardHeader = $("<div>")
      .addClass("d-flex justify-content-between align-items-center px-3 py-2 border-bottom bg-light-subtle")
      .append($("<small>").addClass("text-muted").text(formatCreatedAt(item.created_at)))
      .append(actions);

    const row = $("<div>").addClass("row g-0");
    const image = $("<img>")
      .addClass("img-fluid rounded-start news-image")
      .attr("src", safeImageUrl(item.image_url))
      .attr("data-image-fallback", "true")
      .attr("data-fallback-src", defaultImageUrl)
      .on("error", function () {
        if (this.dataset.fallbackApplied === "true") return;
        this.dataset.fallbackApplied = "true";
        this.src = defaultImageUrl;
      });

    const imageCol = $("<div>").addClass("col-md-4 news-image-container").append(image);
    const contentCol = $("<div>").addClass("col-md-8");
    const body = $("<div>").addClass("card-body");

    body.append($("<h4>").addClass("card-title fw-bold").text(item.title || ""));
    body.append($("<p>").addClass("card-text").text(item.summary || ""));

    if (item.source_url) {
      body.append(
        $("<a>").attr({ href: item.source_url, target: "_blank", rel: "noopener noreferrer" }).text("(+) Xem chi tiết")
      );
    }

    contentCol.append(body);
    row.append(imageCol, contentCol);
    card.append(cardHeader, row);

    return card;
  }

  function isPinnedCategory(category) {
    return (category && Number(category.id) === 1) || isFeaturedCategory(category);
  }

  function createCategorySection(category) {
    const pinned = isPinnedCategory(category);
    const section = $("<div>")
      .addClass("mb-4 board-column category-item" + (pinned ? " is-pinned-category" : ""))
      .attr("data-id", category.id);
    section.append($("<h4>").addClass("border-bottom pb-2 mb-3").text(category.category));
    section.append($("<div>").addClass("category-list").attr("data-category-id", category.id));
    return section;
  }

  function syncCategoryList() {
    categoryList.forEach((category) => {
      category.news = [];
    });
    allNewsList.forEach((news) => {
      if (news.category_id == null) return;
      const category = categoryList.find((c) => c.id === Number(news.category_id));
      if (category) category.news.push(news);
    });
  }

  function renderNews() {
    syncCategoryList();
    const draftList = $("#draftList");
    draftList.empty();
    categoryList.forEach((category) => {
      const section = createCategorySection(category);
      const list = section.find(".category-list");
      category.news
        .filter((news) => news.status === "draft")
        .forEach((news) => list.append(createNewsCard(news)));
      draftList.append(section);
    });
  }

  function getVisibleArchiveState() {
    const dateInput = document.getElementById("archiveDateFilter");
    const selectedDate = dateInput ? dateInput.value : "";
    const windowRange = getScheduleWindow(selectedDate);
    const items = windowRange
      ? archiveList.filter((item) => {
        const dt = parseItemDate(item.created_at);
        return dt !== null && dt >= windowRange.start && dt <= windowRange.end;
      })
      : archiveList;
    return { windowRange, items };
  }

  function renderStoreArchive() {
    const archive = $("#archiveList");
    const descEl = document.getElementById("archiveDateFilterDesc");
    const { windowRange, items: filteredArchive } = getVisibleArchiveState();

    if (descEl) {
      if (windowRange) {
        descEl.textContent =
          `From ${windowRange.label} day ${formatDisplayDate(windowRange.start)} ` +
          `to ${windowRange.label} day ${formatDisplayDate(windowRange.end)}`;
      } else {
        descEl.textContent = `Displaying all stored articles.`;
      }
    }

    archive.empty();
    if (!filteredArchive.length) {
      archive.append(
        $("<p>").addClass("text-muted small text-center py-3 mb-0").text("No stored articles found in this time range.")
      );
      return;
    }

    filteredArchive.forEach((item) => {
      const card = $("<div>").addClass("card store-card mb-3").attr("data-id", item.id);
      const addBtn = $("<i>")
        .addClass("bi bi-plus card-action-btn add-btn")
        .attr("title", "Add to Draft")
        .on("click", () => addDraftItem(item.id));
      const cardHeader = $("<div>")
        .addClass("d-flex justify-content-between align-items-center px-3 py-2 border-bottom bg-light-subtle")
        .append($("<small>").addClass("text-muted").text(formatCreatedAt(item.created_at)))
        .append(addBtn);

      const body = $("<div>").addClass("card-body");
      $("<h4>").addClass("card-title fw-bold").text(item.title || "").appendTo(body);
      $("<p>").addClass("card-text").text(item.summary || "").appendTo(body);
      card.append(cardHeader, body);
      archive.append(card);
    });
  }

  function updateNewsCategory(newsId, categoryId) {
    const item = allNewsList.find((news) => news.id === newsId);
    if (!item) return;
    item.category_id = categoryId == null || categoryId === "" ? null : Number(categoryId);
  }

  function removeFromArchive(newsId) {
    const index = archiveList.findIndex((news) => news.id === newsId);
    if (index !== -1) archiveList.splice(index, 1);
  }

  function addToArchive(item) {
    if (!archiveList.some((news) => news.id === item.id)) archiveList.push(item);
  }

  function collectOrderedPlacedIds() {
    return allNewsList
      .filter((item) => item.status === "draft" && item.category_id != null)
      .map((item) => item.id);
  }

  function persistDraftBoardState(changedIds) {
    const uniqueIds = Array.from(new Set(changedIds || []));
    const assignments = uniqueIds
      .map((nid) => allNewsList.find((n) => n.id === Number(nid)))
      .filter(Boolean)
      .map((item) => ({
        id: item.id,
        category_id: item.category_id == null ? null : Number(item.category_id),
      }));

    $.ajax({
      url: "/fe-news/sync-draft-board",
      method: "POST",
      contentType: "application/json",
      data: JSON.stringify({
        assignments,
        ordered_ids: collectOrderedPlacedIds(),
      }),
    });
  }

  function syncStateFromDom(addedNewsId, targetCategoryId) {
    const changedIds = [];
    if (addedNewsId != null) {
      changedIds.push(Number(addedNewsId));
    }

    const targetCategory =
      targetCategoryId != null
        ? categoryList.find((c) => c.id === Number(targetCategoryId))
        : null;

    if (addedNewsId != null && isFeaturedCategory(targetCategory)) {
      $(`.category-list[data-category-id="${targetCategoryId}"]`)
        .find(".news-card, .store-card")
        .each(function () {
          const cardId = Number($(this).attr("data-id"));
          if (cardId !== Number(addedNewsId)) {
            $(this).remove();
            const evicted = allNewsList.find((n) => n.id === cardId);
            if (evicted) {
              evicted.category_id = null;
              addToArchive(evicted);
              changedIds.push(cardId);
            }
          }
        });
    }

    const orderedPlaced = [];
    const placedIds = new Set();
    $("#draftList .category-item").each(function () {
      const listEl = $(this).find(".category-list");
      const catId = Number(listEl.attr("data-category-id"));
      listEl.find(".news-card, .store-card").each(function () {
        const nid = Number($(this).attr("data-id"));
        const item = allNewsList.find((n) => n.id === nid);
        if (!item || placedIds.has(nid)) return;
        if (Number(item.category_id) !== catId) {
          changedIds.push(nid);
        }
        item.category_id = catId;
        removeFromArchive(nid);
        orderedPlaced.push(item);
        placedIds.add(nid);
      });
    });

    const remaining = allNewsList.filter((n) => !placedIds.has(n.id));
    allNewsList.splice(0, allNewsList.length, ...orderedPlaced, ...remaining);
    persistDraftBoardState(changedIds);
  }

  function addDraftItem(id) {
    const item = allNewsList.find((news) => news.id === id);
    if (!item || !categoryList.length) return;
    const defaultCat =
      categoryList.find((c) => !isFeaturedCategory(c)) || categoryList[0];
    const changedIds = [id];

    if (isFeaturedCategory(defaultCat)) {
      allNewsList
        .filter(
          (news) =>
            news.id !== id &&
            news.status === "draft" &&
            Number(news.category_id) === Number(defaultCat.id)
        )
        .forEach((oldItem) => {
          updateNewsCategory(oldItem.id, null);
          addToArchive(oldItem);
          changedIds.push(oldItem.id);
        });
    }

    updateNewsCategory(id, defaultCat.id);
    removeFromArchive(id);
    const idx = allNewsList.findIndex((n) => n.id === id);
    if (idx !== -1) {
      allNewsList.splice(idx, 1);
      allNewsList.push(item);
    }
    renderAll();
    persistDraftBoardState(changedIds);
  }

  function removeDraftItem(id) {
    const item = allNewsList.find((news) => news.id === id);
    if (!item) return;
    updateNewsCategory(id, null);
    addToArchive(item);
    renderAll();
    persistDraftBoardState([id]);
  }

  function destroySortables() {
    categorySortables.forEach((s) => s.destroy());
    categorySortables = [];
    if (archiveSortable) {
      archiveSortable.destroy();
      archiveSortable = null;
    }
  }

  function initSortable() {
    destroySortables();
    const group = { name: "draft-news", pull: true, put: true };

    $("#draftList").each(function () {
      new Sortable(this, {
        group: "category-item",
        animation: 150,
        ghostClass: "sortable-ghost",
        chosenClass: "sortable-chosen",
        dragClass: "sortable-drag",
        onMove: function (evt) {
          if (evt.dragged && evt.dragged.classList.contains("is-pinned-category")) {
            return false;
          }
          if (evt.related && evt.related.classList.contains("is-pinned-category") && !evt.willInsertAfter) {
            return false;
          }
          return true;
        },
        onEnd: function () {
          const orderedCatIds = [];
          const sortOrders = [];
          $("#draftList .category-item").each(function (index) {
            const cid = Number($(this).data("id"));
            orderedCatIds.push(cid);
            sortOrders.push({ id: cid, sort_order: index + 1 });
          });
          categoryList.sort(
            (a, b) => orderedCatIds.indexOf(Number(a.id)) - orderedCatIds.indexOf(Number(b.id))
          );
          $.ajax({
            url: "/categories-filter/reorder",
            method: "POST",
            contentType: "application/json",
            data: JSON.stringify({ categories: sortOrders }),
          });
        },
      });
    });

    $(".category-list").each(function () {
      categorySortables.push(
        new Sortable(this, {
          group,
          animation: 150,
          ghostClass: "sortable-ghost",
          chosenClass: "sortable-chosen",
          dragClass: "sortable-drag",
          onAdd: function (evt) {
            const newsId = Number($(evt.item).data("id"));
            const categoryId = Number($(evt.to).data("category-id"));
            syncStateFromDom(newsId, categoryId);
            renderAll();
          },
          onUpdate: function () {
            syncStateFromDom(null, null);
          },
        })
      );
    });

    const archiveElement = document.getElementById("archiveList");
    if (archiveElement) {
      archiveSortable = new Sortable(archiveElement, {
        group,
        animation: 150,
        ghostClass: "sortable-ghost",
        chosenClass: "sortable-chosen",
        dragClass: "sortable-drag",
        onAdd: function (evt) {
          const newsId = Number($(evt.item).data("id"));
          const item = allNewsList.find((news) => news.id === newsId);
          if (!item) return;
          updateNewsCategory(newsId, null);
          addToArchive(item);
          renderAll();
          persistDraftBoardState([newsId]);
        },
      });
    }
  }

  function renderAll() {
    renderNews();
    renderStoreArchive();
    initSortable();
  }

  function saveNews() {
    const selected = [];
    $("#draftList .category-item").each(function () {
      const listEl = $(this).find(".category-list");
      const categoryId = Number(listEl.attr("data-category-id"));
      const cat = categoryList.find((c) => c.id === categoryId);
      listEl.find(".news-card").each(function () {
        const newsId = Number($(this).attr("data-id"));
        if (!Number.isNaN(newsId)) {
          updateNewsCategory(newsId, categoryId);
          selected.push({
            id: newsId,
            category_id: Number.isNaN(categoryId) ? null : categoryId,
            category: cat ? cat.category : null,
            sort_order: selected.length + 1,
          });
        }
      });
    });

    if (!selected.length) {
      alert("Please place at least one article into a category before creating a newsletter.");
      return;
    }

    const $btn = $("#btnSaveNews");
    const originalHtml = $btn.html();
    $btn.prop("disabled", true).text("Creating...");

    $.ajax({
      url: "/fe-news/create-by-news-list",
      method: "POST",
      contentType: "application/json",
      data: JSON.stringify({ newsList: selected }),
      success: function () {
        location.href = "/fe-news";
      },
      error: function () {
        $btn.prop("disabled", false).html(originalHtml);
        alert("Create Newsletter failed.");
      },
    });
  }

  function extractAjaxErrorMessage(xhr, fallback) {
    const body = xhr && xhr.responseJSON;
    if (body) {
      if (typeof body.detail === "string" && body.detail.trim()) return body.detail;
      if (typeof body.error === "string" && body.error.trim()) return body.error;
      if (body.error && typeof body.error.message === "string" && body.error.message.trim()) {
        return body.error.message;
      }
    }
    return fallback;
  }

  function classifyNews() {
    const { items: visibleArchive } = getVisibleArchiveState();
    if (!visibleArchive.length) {
      alert("No stored articles in the current filter to classify.");
      return;
    }

    const $btn = $("#btnClassifyNews");
    const originalHtml = $btn.html();
    $btn.prop("disabled", true).text("Classifying...");
    $.ajax({
      url: "/fe-news/classify",
      method: "POST",
      contentType: "application/json",
      data: JSON.stringify({
        news_ids: visibleArchive.map((item) => item.id),
        preserve_existing_featured: true,
      }),
      success: function () {
        location.href = "/fe-news";
      },
      error: function (xhr) {
        alert(extractAjaxErrorMessage(xhr, "Auto-classification failed."));
      },
      complete: function () {
        $btn.prop("disabled", false).html(originalHtml);
      },
    });
  }

  const archiveDateInput = document.getElementById("archiveDateFilter");
  if (archiveDateInput) {
    if (!archiveDateInput.value) {
      archiveDateInput.value = getTodayLocalDateStr();
    }
    archiveDateInput.addEventListener("change", () => {
      renderStoreArchive();
    });
  }

  $("#btnSaveNews").on("click", saveNews);
  $("#btnClassifyNews").on("click", classifyNews);
  renderAll();
})();
