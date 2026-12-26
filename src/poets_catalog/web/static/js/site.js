// 渐进增强：没有这个文件，搜索、翻页和阅读仍然可用。
(() => {
  const $ = (selector) => document.querySelector(selector);
  const search = $("#q");
  const isList = (url) => {
    if (!url) return false;
    const target = new URL(url);
    return target.origin === location.origin && ["/", "/search"].includes(target.pathname);
  };
  // 从某一页列表进来的，返回链接指向那一页。
  const back = $("[data-back]");
  if (back && isList(document.referrer)) back.href = document.referrer;

  // 超过 150 毫秒还没打开才显示进度，避免快速页面闪烁。
  const bar = $("#load-bar");
  let timer;
  const loading = () => {
    clearTimeout(timer);
    timer = setTimeout(() => (bar.hidden = false), 150);
  };
  addEventListener("pageshow", () => {
    clearTimeout(timer);
    bar.hidden = true;
  });
  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[href]");
    if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if (link.hasAttribute("data-focus-search") && search) {
      event.preventDefault();
      search.focus();
      return;
    }
    // 上一条记录就是列表时直接后退，回到原来的位置；否则按链接打开。
    if (link.hasAttribute("data-back") && window.navigation?.canGoBack) {
      const previous = navigation.entries()[navigation.currentEntry.index - 1];
      if (isList(previous?.url)) {
        event.preventDefault();
        history.back();
        return;
      }
    }
    const samePage = link.pathname === location.pathname && link.search === location.search;
    if (link.origin === location.origin && !link.target && !samePage) loading();
  });
  document.addEventListener("submit", (event) => {
    if (!event.defaultPrevented) loading();
  });

  // 按 / 直接检索。
  document.addEventListener("keydown", (event) => {
    if (event.key !== "/" || event.isComposing || event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.target.closest("input, select, textarea, [contenteditable]")) return;
    event.preventDefault();
    if (search) {
      search.focus();
      search.select();
    } else {
      location.href = "/#q";
    }
  });
  if (search && location.hash === "#q") search.focus();

  const top = $("#to-top");
  let queued = false;
  addEventListener("scroll", () => {
    if (queued) return;
    queued = true;
    requestAnimationFrame(() => {
      queued = false;
      top.hidden = scrollY < innerHeight * 1.5;
    });
  }, { passive: true });
  top.addEventListener("click", () => scrollTo({ top: 0 }));

  const tools = $(".reading-tools");
  if (!tools) return;
  tools.hidden = false;
  const sheet = $(".reading-sheet");
  const clamp = (value) => Math.min(1.6, Math.max(0.8, value || 1));
  let scale = 1;
  try {
    scale = clamp(Number(localStorage.getItem("reading-scale")));
  } catch {}
  const apply = () => sheet.style.setProperty("--reading-scale", scale);
  apply();
  tools.addEventListener("click", async (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.dataset.font) {
      scale = clamp(Math.round((scale + Number(button.dataset.font) * 0.1) * 10) / 10);
      apply();
      try {
        localStorage.setItem("reading-scale", scale);
      } catch {}
      return;
    }
    const lines = [...sheet.querySelectorAll(".poem-body p")].map((line) => line.textContent);
    const text = [sheet.querySelector("h1").textContent, sheet.querySelector(".reading-author").textContent, "", ...lines].join("\n");
    try {
      await navigator.clipboard.writeText(text);
      button.textContent = "已复制";
    } catch {
      button.textContent = "复制失败，请长按选择";
    }
    setTimeout(() => (button.textContent = "复制全文"), 1800);
  });
})();
