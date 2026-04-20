(function () {
  "use strict";

  const form = document.getElementById("compare-form");
  const inputA = document.getElementById("user-a");
  const inputB = document.getElementById("user-b");
  const deepCb = document.getElementById("deep");
  const btn = document.getElementById("compare-btn");
  const statusEl = document.getElementById("status");
  const resultsEl = document.getElementById("results");
  const summaryEl = document.getElementById("summary");
  const notesEl = document.getElementById("notes");
  const emptyState = document.getElementById("empty-state");

  const grids = {
    mutual: document.getElementById("grid-mutual"),
    a_to_b: document.getElementById("grid-a_to_b"),
    b_to_a: document.getElementById("grid-b_to_a"),
  };
  const counts = {
    mutual: document.getElementById("count-mutual"),
    a_to_b: document.getElementById("count-a_to_b"),
    b_to_a: document.getElementById("count-b_to_a"),
  };

  // Restore last-used usernames and deep flag.
  try {
    const saved = JSON.parse(localStorage.getItem("lbxdcc:last") || "{}");
    if (saved.a) inputA.value = saved.a;
    if (saved.b) inputB.value = saved.b;
    if (saved.deep) deepCb.checked = true;
  } catch (_) {}

  // Tab switching.
  document.querySelectorAll(".tab").forEach((btnEl) => {
    btnEl.addEventListener("click", () => {
      const target = btnEl.dataset.tab;
      document.querySelectorAll(".tab").forEach((t) =>
        t.classList.toggle("is-active", t === btnEl)
      );
      document.querySelectorAll(".panel").forEach((p) =>
        p.classList.toggle("is-active", p.id === `panel-${target}`)
      );
    });
  });

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const a = inputA.value.trim().toLowerCase();
    const b = inputB.value.trim().toLowerCase();
    if (!a || !b) return;
    if (a === b) {
      setStatus("Please enter two different usernames.", true);
      return;
    }
    const deep = !!deepCb.checked;
    try {
      localStorage.setItem("lbxdcc:last", JSON.stringify({ a, b, deep }));
    } catch (_) {}

    btn.disabled = true;
    btn.textContent = "Comparing…";
    resultsEl.hidden = true;
    emptyState.hidden = true;
    setStatus(
      deep
        ? `Deep scanning ${a} and ${b}… running a headless browser through both full /films/ pages. First run can take 1–3 minutes.`
        : `Scraping profiles for ${a} and ${b}… first compare can take 10–30s.`
    );

    try {
      const url = `/api/compare?a=${encodeURIComponent(a)}&b=${encodeURIComponent(b)}${deep ? "&deep=1" : ""}`;
      const resp = await fetch(url);
      const data = await resp.json();
      if (!resp.ok) {
        setStatus(data.error || `Request failed (${resp.status}).`, true);
        return;
      }
      render(data);
      statusEl.hidden = true;
    } catch (err) {
      setStatus("Network error. Is the server running?", true);
    } finally {
      btn.disabled = false;
      btn.textContent = "Compare";
    }
  });

  function setStatus(msg, isError) {
    statusEl.hidden = false;
    statusEl.textContent = msg;
    statusEl.classList.toggle("is-error", !!isError);
  }

  function render(data) {
    const a = data.user_a;
    const b = data.user_b;

    // Labels.
    document.getElementById("label-a").textContent = a;
    document.getElementById("label-a2").textContent = a;
    document.getElementById("label-b").textContent = b;
    document.getElementById("label-b2").textContent = b;
    document.getElementById("hint-a").textContent = a;
    document.getElementById("hint-a2").textContent = a;
    document.getElementById("hint-a3").textContent = a;
    document.getElementById("hint-b").textContent = b;
    document.getElementById("hint-b2").textContent = b;
    document.getElementById("hint-b3").textContent = b;

    // Summary.
    const c = data.counts;
    summaryEl.innerHTML =
      `<strong>${escapeHTML(a)}</strong>: ${c.watchlist_a} on watchlist · ${c.history_a} recent watched &nbsp;&middot;&nbsp; ` +
      `<strong>${escapeHTML(b)}</strong>: ${c.watchlist_b} on watchlist · ${c.history_b} recent watched ` +
      `<span class="muted">(in ${data.elapsed_seconds}s)</span>`;

    // Notes / caveats.
    const notes = Array.isArray(data.notes) ? data.notes : [];
    if (notes.length) {
      notesEl.innerHTML = "<ul>" +
        notes.map((n) => `<li>${escapeHTML(n)}</li>`).join("") +
        "</ul>";
      notesEl.hidden = false;
    } else {
      notesEl.hidden = true;
    }

    // Counts.
    counts.mutual.textContent = data.mutual.length;
    counts.a_to_b.textContent = data.a_to_b.length;
    counts.b_to_a.textContent = data.b_to_a.length;

    // Grids.
    renderGrid(grids.mutual, data.mutual, { showRating: false });
    renderGrid(grids.a_to_b, data.a_to_b, { showRating: true });
    renderGrid(grids.b_to_a, data.b_to_a, { showRating: true });

    resultsEl.hidden = false;
  }

  function renderGrid(container, films, opts) {
    container.innerHTML = "";
    if (!films.length) {
      const empty = document.createElement("div");
      empty.className = "empty-grid";
      empty.textContent = "Nothing here — try another pair of users.";
      container.appendChild(empty);
      return;
    }
    const frag = document.createDocumentFragment();
    for (const film of films) {
      frag.appendChild(makeCard(film, opts));
    }
    container.appendChild(frag);
  }

  function makeCard(film, opts) {
    const card = document.createElement("div");
    card.className = "card";

    const a = document.createElement("a");
    a.className = "poster-link";
    a.href = film.letterboxd_url;
    a.target = "_blank";
    a.rel = "noopener";
    a.title = `${film.name}${film.year ? ` (${film.year})` : ""} — open on Letterboxd`;

    if (film.poster) {
      const img = document.createElement("img");
      img.src = film.poster;
      img.alt = film.name;
      img.loading = "lazy";
      img.referrerPolicy = "no-referrer";
      img.onerror = () => {
        img.remove();
        const fb = document.createElement("div");
        fb.className = "fallback";
        fb.textContent = film.name;
        a.appendChild(fb);
      };
      a.appendChild(img);
    } else {
      const fb = document.createElement("div");
      fb.className = "fallback";
      fb.textContent = film.name;
      a.appendChild(fb);
    }
    card.appendChild(a);

    const meta = document.createElement("div");
    meta.className = "meta";
    const title = document.createElement("span");
    title.className = "title";
    title.textContent = film.name;
    title.title = film.name;
    meta.appendChild(title);

    const sub = document.createElement("div");
    sub.className = "sub";
    const year = document.createElement("span");
    year.textContent = film.year || "";
    sub.appendChild(year);

    if (opts.showRating && film.rating) {
      const stars = document.createElement("span");
      stars.className = "stars";
      stars.textContent = starsFromHalves(film.rating);
      stars.title = `${(film.rating / 2).toFixed(1)} / 5`;
      sub.appendChild(stars);
    }
    meta.appendChild(sub);
    card.appendChild(meta);
    return card;
  }

  function starsFromHalves(halves) {
    // halves is 1..10
    const full = Math.floor(halves / 2);
    const half = halves % 2;
    return "★".repeat(full) + (half ? "½" : "");
  }

  function escapeHTML(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }
})();
