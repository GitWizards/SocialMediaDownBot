/* Social Media Downloader — JS sito pubblico (tema, incolla, riconoscimento piattaforma, loader) */
(() => {
  const root = document.documentElement;

  // ── Tema chiaro/scuro (rispetta la preferenza di sistema) ──
  const icon = document.getElementById("themeIcon");
  const setIcon = () => icon && (icon.className = root.dataset.bsTheme === "dark" ? "fa-solid fa-moon" : "fa-solid fa-sun");
  setIcon();
  document.getElementById("themeToggle")?.addEventListener("click", () => {
    root.dataset.bsTheme = root.dataset.bsTheme === "dark" ? "light" : "dark";
    try { localStorage.setItem("theme", root.dataset.bsTheme); } catch (e) {}
    setIcon();
  });

  // ── Form di ricerca ──
  const form = document.getElementById("searchForm");
  if (!form) return;
  const input = form.querySelector("input[name=url]");
  const ico = document.getElementById("platformIco");
  const btn = form.querySelector("button[type=submit]");
  const veil = document.getElementById("loadingVeil");
  const MAP = JSON.parse(document.getElementById("platformMap").textContent);

  const detect = (value) => {
    let host = "";
    try { host = new URL(value.trim()).hostname.toLowerCase(); } catch (e) { return null; }
    return MAP.find((p) => p.hosts.some((h) => host === h || host.endsWith("." + h) || (h.endsWith(".") && host.includes(h)))) || null;
  };

  const MAINT = JSON.parse(document.getElementById("maintMap")?.textContent || '{"keys":[]}');
  const warn = document.getElementById("maintWarn");
  const update = () => {
    const p = detect(input.value);
    if (warn) {
      const off = p && (MAINT.all || MAINT.keys.includes(p.key));
      warn.classList.toggle("d-none", !off);
      if (off) warn.querySelector("span").textContent = (MAINT.all ? MAINT.msg_all : MAINT.msg).replace("{platform}", p.name);
    }
    ico.innerHTML = `<i class="${p ? "fa-brands " + p.icon : "fa-solid fa-link"}"></i>`;
    ico.style.background = p ? p.color : "";
    input.setCustomValidity(input.value && !p ? form.dataset.invalid : "");
  };
  input.addEventListener("input", update);

  document.getElementById("pasteBtn")?.addEventListener("click", async () => {
    try {
      input.value = (await navigator.clipboard.readText()).trim();
      update();
      if (input.checkValidity()) form.requestSubmit();
    } catch (e) {
      input.focus();
      input.placeholder = form.dataset.pasteDenied;
    }
  });

  form.addEventListener("submit", (e) => {
    update();
    if (!input.checkValidity()) { e.preventDefault(); input.reportValidity(); return; }
    btn.disabled = true;
    veil?.classList.add("show");
  });
  // tornando indietro col browser il loader non deve restare visibile
  window.addEventListener("pageshow", () => { btn.disabled = false; veil?.classList.remove("show"); });
  update();
})();
