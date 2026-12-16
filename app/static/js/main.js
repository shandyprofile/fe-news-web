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

  // Sidebar mobile toggle
  const sidebar = document.getElementById("adminSidebar");
  document.querySelectorAll("[data-sidebar-toggle]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.body.classList.toggle("sidebar-open");
      if (sidebar) {
        const expanded = document.body.classList.contains("sidebar-open");
        btn.setAttribute("aria-expanded", expanded ? "true" : "false");
      }
    });
  });
  document.querySelectorAll("[data-sidebar-close]").forEach((el) => {
    el.addEventListener("click", () => {
      document.body.classList.remove("sidebar-open");
    });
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
          }),
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) {
          throw new Error(payload.detail || payload.error || "Auto-classification failed.");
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
});
