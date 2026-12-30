"use strict";

// Image error events do not bubble; capture at document level for shared pages.
document.addEventListener("error", (event) => {
  const image = event.target;
  if (!(image instanceof HTMLImageElement)) return;
  const rawFlag = image.dataset.imageFallback;
  const fallback =
    image.dataset.fallbackSrc ||
    (rawFlag && rawFlag !== "true" ? rawFlag : "");
  if (!fallback || image.dataset.fallbackApplied === "true") return;

  image.dataset.fallbackApplied = "true";
  image.src = fallback;
}, true);
