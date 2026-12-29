"use strict";

// Without JavaScript, the header, first example, full command list and guides
// stay readable. Only show interactive controls after wiring them up.
(() => {
  function header() {
    const bar = document.querySelector(".site-header");
    const toggle = bar?.querySelector(".menu-toggle");
    const nav = bar?.querySelector(".site-nav");
    if (!toggle || !nav) return;

    function setOpen(open) {
      bar.classList.toggle("open", open);
      toggle.setAttribute("aria-expanded", String(open));
      toggle.setAttribute("aria-label", open ? "Close menu" : "Open menu");
    }

    toggle.addEventListener("click", () => {
      const open = !bar.classList.contains("open");
      setOpen(open);
      // The links come before the toggle in the desktop reading order.
      if (open) nav.querySelector("a")?.focus({ preventScroll: true });
    });
    nav.addEventListener("click", (event) => {
      const link = event.target.closest("a");
      if (!link) return;
      const wasOpen = bar.classList.contains("open");
      setOpen(false);
      // Closing the mobile menu hides its focused link. For an in-page
      // destination, transfer keyboard/screen-reader focus to the section,
      // letting the browser handle history and scrolling normally.
      if (wasOpen && link.origin === location.origin && link.pathname === location.pathname && link.hash) {
        const target = document.getElementById(link.hash.slice(1));
        if (target) {
          if (!target.hasAttribute("tabindex")) target.setAttribute("tabindex", "-1");
          target.focus({ preventScroll: true });
        }
      }
    });
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !bar.classList.contains("open")) return;
      setOpen(false);
      toggle.focus();
    });
    const closeOutside = (event) => {
      if (bar.classList.contains("open") && !bar.contains(event.target)) setOpen(false);
    };
    document.addEventListener("click", closeOutside);
    document.addEventListener("focusin", closeOutside);
    const compact = window.matchMedia("(max-width: 64em)");
    listenMedia(compact, () => setOpen(false));
  }

  function listenMedia(query, callback) {
    if (query.addEventListener) query.addEventListener("change", callback);
    else if (query.addListener) query.addListener(callback);
  }

  function copyButton(button) {
    const status = document.getElementById(button.dataset.copyStatus || "copy-status");
    const initial = Array.from(status.childNodes);
    const label = button.textContent;
    let revision = 0;
    let timer;

    function reset() {
      window.clearTimeout(timer);
      button.textContent = label;
      status.replaceChildren(...initial);
    }

    button.addEventListener("click", async () => {
      const target = document.getElementById(button.dataset.copyTarget);
      if (!target) return;
      const attempt = ++revision;
      reset();
      try {
        await navigator.clipboard.writeText(target.textContent.trim());
        if (revision !== attempt) return;
        button.textContent = "Copied";
        status.textContent = button.dataset.copySuccess || "Copied. Read the script before running it.";
      } catch {
        if (revision !== attempt) return;
        const selection = window.getSelection();
        if (selection) {
          const range = document.createRange();
          range.selectNodeContents(target);
          selection.removeAllRanges();
          selection.addRange(range);
        }
        status.textContent = "Copy the selected text manually.";
      }
      timer = window.setTimeout(reset, 3500);
    });

    return (id) => {
      // Don't announce the previous example if a clipboard request resolves late.
      revision++;
      reset();
      button.dataset.copyTarget = id;
    };
  }

  function examples() {
    const demo = document.querySelector(".demo");
    if (!demo) return;
    const tabs = Array.from(demo.querySelectorAll("[role=tab]"));
    const setCopyTarget = copyButton(demo.querySelector("[data-copy-target]"));

    function select(tab) {
      for (const other of tabs) {
        const selected = other === tab;
        other.setAttribute("aria-selected", String(selected));
        other.tabIndex = selected ? 0 : -1;
        const panel = document.getElementById(other.getAttribute("aria-controls"));
        panel.hidden = !selected;
        if (selected) setCopyTarget(panel.querySelector('[id^="prompt-"]').id);
      }
    }

    tabs.forEach((tab, index) => {
      tab.addEventListener("click", () => select(tab));
      tab.addEventListener("keydown", (event) => {
        const next = {
          ArrowRight: (index + 1) % tabs.length,
          ArrowLeft: (index + tabs.length - 1) % tabs.length,
          Home: 0,
          End: tabs.length - 1,
        }[event.key];
        if (!Number.isInteger(next)) return;
        event.preventDefault();
        select(tabs[next]);
        tabs[next].focus();
      });
    });
  }

  function commandSearch() {
    const search = document.querySelector(".command-search");
    if (!search) return;
    const input = document.getElementById("command-query");
    const count = document.getElementById("command-count");
    const empty = document.querySelector(".no-commands");
    const commands = Array.from(document.querySelectorAll("#commands li"), (row) => ({
      row,
      text: (row.textContent + " " + row.dataset.keywords).toLowerCase(),
    }));

    function filter() {
      const terms = input.value.trim().toLowerCase().split(/\s+/);
      let matches = 0;
      for (const { row, text } of commands) {
        row.hidden = !terms.every((term) => text.includes(term));
        if (!row.hidden) matches++;
      }
      empty.hidden = matches !== 0;
      count.textContent = matches === 1 ? "1 command" : matches + " commands";
    }

    input.addEventListener("input", filter);
    empty.querySelector("button").addEventListener("click", () => {
      input.value = "";
      filter();
      input.focus();
    });
    filter();
    search.hidden = false;
  }

  function toc() {
    const box = document.querySelector(".toc");
    if (!box) return;
    const narrow = window.matchMedia("(max-width: 900px)");
    const sync = () => { box.open = !narrow.matches; };
    sync();
    listenMedia(narrow, sync);

    const links = Array.from(box.querySelectorAll('a[href^="#"]'));
    links.forEach((link) => link.addEventListener("click", () => {
      if (narrow.matches) box.open = false;
    }));
    const sections = links.map((link) => document.getElementById(link.hash.slice(1))).filter(Boolean);
    if (!sections.length || !("IntersectionObserver" in window)) return;

    const observer = new IntersectionObserver(() => {
      const passed = sections.filter((section) => section.getBoundingClientRect().top <= 136);
      const current = passed.at(-1) || sections[0];
      for (const link of links) {
        if (link.hash.slice(1) === current.id) link.setAttribute("aria-current", "true");
        else link.removeAttribute("aria-current");
      }
    }, { rootMargin: "-136px 0px 0px" });
    sections.forEach((section) => observer.observe(section));
  }

  function start() {
    header();
    examples();
    commandSearch();
    document.querySelectorAll(".codeblock [data-copy-target]").forEach(copyButton);
    toc();
    document.documentElement.classList.add("js");
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
