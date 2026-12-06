// Tribunal AI landing page: top bar, install tabs, copy buttons, and the release list / download links from the GitHub API.
// Everything from the API goes in as text (textContent), never as HTML, as in the console.
(function () {
  "use strict";
  var REPO = "01-june-0/tribunal-ai";
  var RELEASES = "https://github.com/" + REPO + "/releases";
  var EN = document.documentElement.lang === "en";
  var TEXT = EN
    ? { copy: "Copy", copied: "Copied", fresh: "New ", notes: "Release notes →", none: "See what's new" }
    : { copy: "복사", copied: "복사됨", fresh: "새 버전 ", notes: "릴리스 노트 →", none: "바뀐 점 보기" };

  var top = document.getElementById("top");
  function onScroll() { top.classList.toggle("solid", window.scrollY > 40); }
  window.addEventListener("scroll", onScroll, { passive: true });
  onScroll();

  // install tabs: macOS · Linux / Windows; the hero buttons pick one
  var tabs = Array.prototype.slice.call(document.querySelectorAll('.tabs [role="tab"]'));
  function pick(id, focus) {
    tabs.forEach(function (t) {
      var on = t.id === id;
      t.setAttribute("aria-selected", on ? "true" : "false");
      t.tabIndex = on ? 0 : -1;
      document.getElementById(t.getAttribute("aria-controls")).hidden = !on;
      if (on && focus) t.focus();
    });
  }
  tabs.forEach(function (t, i) {
    t.addEventListener("click", function () { pick(t.id); });
    t.addEventListener("keydown", function (e) {
      var step = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
      if (!step) return;
      e.preventDefault();
      pick(tabs[(i + step + tabs.length) % tabs.length].id, true);
    });
  });
  Array.prototype.forEach.call(document.querySelectorAll("[data-os]"), function (a) {
    a.addEventListener("click", function () { pick(a.getAttribute("data-os") === "win" ? "tab-win" : "tab-mac"); });
  });
  if (/Windows/i.test(navigator.userAgent)) pick("tab-win");

  // copy buttons
  Array.prototype.forEach.call(document.querySelectorAll(".copy"), function (b) {
    b.addEventListener("click", function () {
      var text = b.parentNode.querySelector("code").textContent;
      var done = function () { b.textContent = TEXT.copied; setTimeout(function () { b.textContent = TEXT.copy; }, 1600); };
      if (navigator.clipboard) navigator.clipboard.writeText(text).then(done, function () {});
    });
  });

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  // The first three bullets of the release notes. The notes are Korean first; an "## English" heading, when there is
  // one, starts the English part and the next heading of the same or a higher level ends it (subheadings stay inside).
  // The Korean page reads the bullets outside it, the English page only those inside it.
  function bullets(body) {
    var out = [], english = 0;                  // the level of the "English" heading while inside its part, else 0
    String(body || "").split(/\r?\n/).forEach(function (line) {
      var h = /^\s*(#+)\s*(.*?)\s*#*\s*$/.exec(line);
      if (h && /^English$/i.test(h[2])) { english = h[1].length; return; }
      if (h && english && h[1].length <= english) english = 0;
      var m = /^\s*[-*]\s+(.*\S)/.exec(line);
      if (m && !!english === EN && out.length < 3) out.push(m[1].replace(/[`*_]/g, "").replace(/\[([^\]]*)\]\([^)]*\)/g, "$1"));
    });
    return out;
  }
  var MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  function day(iso) {
    var d = new Date(iso);
    if (isNaN(d)) return "";
    return EN ? MONTHS[d.getMonth()] + " " + d.getDate() : (d.getMonth() + 1) + "월 " + d.getDate() + "일";
  }
  function size(n) { return n >= 1048576 ? Math.round(n / 1048576) + "MB" : Math.max(1, Math.round(n / 1024)) + "KB"; }
  function safeUrl(u) { return typeof u === "string" && u.indexOf("https://github.com/" + REPO + "/") === 0 ? u : RELEASES; }

  fetch("https://api.github.com/repos/" + REPO + "/releases?per_page=6", { headers: { Accept: "application/vnd.github+json" } })
    .then(function (r) { return r.ok ? r.json() : []; })
    .then(function (list) {
      list = (Array.isArray(list) ? list : []).filter(function (r) { return r && !r.draft && !r.prerelease; });
      if (!list.length) return;
      var latest = list[0];
      var version = String(latest.tag_name || "").replace(/^v/, "");

      // What the page itself says about a version (its card written in this language), kept for a release whose notes
      // have nothing in this language (older notes are Korean only).
      var box = document.getElementById("news-list");
      var written = {};
      Array.prototype.forEach.call(box.querySelectorAll(".rel"), function (card) {
        var b = card.querySelector(".v b");
        if (b) written[b.textContent.trim()] = Array.prototype.map.call(card.querySelectorAll("li"), function (li) { return li.textContent; });
      });
      function highlights(r) {
        var found = bullets(r.body);
        return found.length ? found : written[String(r.tag_name || "").replace(/^v/, "")] || [];
      }

      // the badge in the hero: short forms of the highlights, each cut at its first ":", "(" or ","
      var notes = highlights(latest);
      document.getElementById("badge-v").textContent = TEXT.fresh + version;
      var badge = document.getElementById("badge-t");
      if (notes.length) badge.textContent = notes.map(function (s) { return s.split(/[:：(,]/)[0].trim(); }).join(" · ");
      else if (!written[version]) badge.textContent = TEXT.none;
      document.getElementById("badge").href = safeUrl(latest.html_url);

      // the news cards
      box.textContent = "";
      list.slice(0, 3).forEach(function (r) {
        var card = el("div", "rel");
        var v = el("div", "v");
        v.appendChild(el("b", null, String(r.tag_name || "").replace(/^v/, "")));
        v.appendChild(el("span", null, day(r.published_at)));
        card.appendChild(v);
        var ul = el("ul");
        highlights(r).forEach(function (s) { ul.appendChild(el("li", null, s)); });
        card.appendChild(ul);
        var more = el("a", "more", TEXT.notes);
        more.href = safeUrl(r.html_url);
        card.appendChild(more);
        box.appendChild(card);
      });

      // download links: the file names carry the version, so they come from the latest release
      Array.prototype.forEach.call(document.querySelectorAll("#dl a[data-suffix]"), function (a) {
        var suffix = a.getAttribute("data-suffix");
        (latest.assets || []).forEach(function (asset) {
          if (asset && typeof asset.name === "string" && asset.name.slice(-suffix.length - 1) === "-" + suffix) {
            a.href = safeUrl(asset.browser_download_url);
            a.querySelector("span").textContent = suffix.split(".").pop() + " · " + size(asset.size || 0);
          }
        });
      });
    })
    .catch(function () {});

  // the star count, shown once it is worth showing (a "0" next to the button helps no one)
  fetch("https://api.github.com/repos/" + REPO, { headers: { Accept: "application/vnd.github+json" } })
    .then(function (r) { return r.ok ? r.json() : null; })
    .then(function (repo) {
      var n = repo && typeof repo.stargazers_count === "number" ? repo.stargazers_count : 0;
      if (n < 10) return;
      var count = n.toLocaleString(EN ? "en-US" : "ko-KR");
      Array.prototype.forEach.call(document.querySelectorAll("[data-stars]"), function (e) {
        e.textContent = count;
        e.hidden = false;
        // read aloud as "Star on GitHub, 1,234 stars", not "Star on GitHub1,234"
        var link = e.parentNode, label = link.textContent.slice(0, -count.length).trim();
        link.setAttribute("aria-label", label + (EN ? ", " + count + " stars" : ", 별 " + count + "개"));
      });
    })
    .catch(function () {});
})();
