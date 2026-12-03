(function () {
  const dataEl = document.getElementById("fe-news-bootstrap");
  if (!dataEl) return;

  const bootstrap = JSON.parse(dataEl.textContent || "{}");
  const categoryList = bootstrap.categoryList || [];
  const uncategorizedNews = bootstrap.uncategorizedNews || [];
  const defaultImageUrl = bootstrap.defaultImageUrl || "/static/images/fe_new_default.png";

  const allNewsList = [
    ...categoryList.flatMap((category) => category.news || []),
    ...uncategorizedNews,
  ];
  const archiveList = [...uncategorizedNews];

  let categorySortables = [];
  let archiveSortable = null;

  function safeImageUrl(rawUrl) {
    if (typeof rawUrl !== "string") return defaultImageUrl;
    const trimmed = rawUrl.trim();
    if (!trimmed) return defaultImageUrl;
    if (trimmed.startsWith("/") && !trimmed.startsWith("//")) return trimmed;
    if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) return trimmed;
    return defaultImageUrl;
  }

  function createNewsCard(item) {
    const card = $("<div>").addClass("card news-card mb-3 position-relative").attr("data-id", item.id);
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

    body.append($("<h4>").addClass("card-title fw-bold w-85").text(item.title || ""));
    body.append($("<p>").addClass("card-text").text(item.summary || ""));

    if (item.source_url) {
      body.append(
        $("<a>").attr({ href: item.source_url, target: "_blank", rel: "noopener noreferrer" }).text("(+) Xem chi tiết")
      );
    }

    contentCol.append(body);
    row.append(imageCol, contentCol);
    card.append(row);

    $("<i>")
      .addClass("bi bi-trash delete-btn")
      .attr("title", "Remove")
      .on("click", () => removeDraftItem(item.id))
      .appendTo(card);

    $("<i>")
      .addClass("bi bi-pencil-square detail-btn")
      .attr("title", "Details")
      .on("click", () => {
        location.href = "/fe-news/edit-new/" + item.id;
      })
      .appendTo(card);

    return card;
  }

  function createCategorySection(category) {
    const section = $("<div>").addClass("mb-4 board-column category-item").attr("data-id", category.id);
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

  function renderStoreArchive() {
    const archive = $("#archiveList");
    archive.empty();
    archiveList.forEach((item) => {
      const card = $("<div>").addClass("card store-card mb-3 position-relative").attr("data-id", item.id);
      const body = $("<div>").addClass("card-body");
      $("<h4>").addClass("card-title fw-bold").text(item.title || "").appendTo(body);
      $("<p>").addClass("card-text").text(item.summary || "").appendTo(body);
      $("<i>")
        .addClass("bi bi-plus add-btn")
        .attr("title", "Add to Draft")
        .on("click", () => addDraftItem(item.id))
        .appendTo(card);
      card.append(body);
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

  function addDraftItem(id) {
    removeFromArchive(id);
    renderAll();
  }

  function removeDraftItem(id) {
    const item = allNewsList.find((news) => news.id === id);
    if (!item) return;
    updateNewsCategory(id, null);
    addToArchive(item);
    renderAll();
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
        onEnd: function () {
          const sortOrders = [];
          $("#draftList .category-item").each(function (index) {
            sortOrders.push({ id: $(this).data("id"), sort_order: index + 1 });
          });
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
            const categoryId = $(evt.to).data("category-id");
            updateNewsCategory(newsId, categoryId);
            removeFromArchive(newsId);
            renderAll();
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
    $(".category-list").each(function () {
      const categoryId = $(this).data("category-id");
      $(this)
        .find(".news-card")
        .each(function () {
          updateNewsCategory(Number($(this).data("id")), categoryId);
        });
    });

    const selected = allNewsList
      .filter((item) => item.category_id != null)
      .map((item) => {
        const cat = categoryList.find((c) => c.id === Number(item.category_id));
        return { id: item.id, category: cat ? cat.category : null };
      });

    $.ajax({
      url: "/fe-news/create-by-news-list",
      method: "POST",
      contentType: "application/json",
      data: JSON.stringify({ newsList: selected }),
      success: function () {
        location.href = "/fe-news";
      },
      error: function () {
        alert("Save failed.");
      },
    });
  }

  function classifyNews() {
    const $btn = $("#btnClassifyNews");
    const originalHtml = $btn.html();
    $btn.prop("disabled", true).text("Classifying...");
    $.ajax({
      url: "/fe-news/classify",
      method: "POST",
      contentType: "application/json",
      data: JSON.stringify({}),
      success: function () {
        location.href = "/fe-news";
      },
      error: function (xhr) {
        const msg =
          (xhr.responseJSON && (xhr.responseJSON.detail || xhr.responseJSON.error)) ||
          "Auto-classification failed.";
        alert(msg);
      },
      complete: function () {
        $btn.prop("disabled", false).html(originalHtml);
      },
    });
  }

  $("#btnSaveNews").on("click", saveNews);
  $("#btnClassifyNews").on("click", classifyNews);
  renderAll();
})();
