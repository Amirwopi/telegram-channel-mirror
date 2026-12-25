/* ============================================================================
   Telegram Channel Mirror — Frontend Controller (Zero .env, Channel CRUD, 2FA, 24/7 Tracking)
   ============================================================================ */

(() => {
  "use strict";

  const state = {
    authenticated: false,
    user: null,
    csrfToken: "",
    activeTab: "overview",
    dashboard: null,
    dialogs: [],
    pickerTargetInputId: null,
    createDestMode: true,
    messagesPage: 1,
    messagesTotalPages: 1,
    logs: [],
    logAutoScroll: true,
    sse: null,
    pollTimer: null,
  };

  const TAB_META = {
    overview: ["داشبورد", "نمای کلی کلون‌ها، ویدیوها و وضعیت ترکینگ ۲۴/۷"],
    telegram: ["اکانت تلگرام (لاگین / 2FA)", "اتصال اکانت، کد ورود و رمز دومرحله‌ای مستقیماً داخل سایت"],
    channels: ["ساخت و مدیریت کانال", "ساخت کانال جدید با اسم دلخواه، ویرایش نام، لینک دعوت و بررسی سورس"],
    pairs: ["کلون‌ها و ترکینگ ۲۴/۷", "اتصال سورس به کانال کلون‌شده — آپدیت لحظه‌ای ویدیو و عکس"],
    messages: ["تاریخچه ویدیو و پیام", "گزارش دقیق ویدیوها، عکس‌ها، آلبوم‌ها و تلاش مجدد خطاها"],
    logs: ["لاگ زنده", "جریان لحظه‌ای رویدادها و خطاهای موتور ترکینگ"],
    settings: ["تنظیمات و امنیت", "محدودیت سرعت، بازه ترکینگ، تغییر رمز مدیر و نشست‌ها"],
  };

  const MEDIA_FILTER_FA = {
    video_photo: "ویدیو و عکس",
    zip_media: "استخراج ZIP ← ویدیو و عکس",
    all: "همه پیام‌ها",
    video_only: "فقط ویدیو",
    photo_only: "فقط عکس",
    media_only: "همه رسانه‌ها",
    text_only: "فقط متن",
  };

  const MSG_TYPE_FA = {
    video: "ویدیو",
    photo: "عکس",
    album: "آلبوم",
    zip_media: "ZIP → مدیا",
    zip: "ZIP",
    document: "فایل",
    text: "متن",
    service: "سرویس",
    message: "پیام",
  };

  // --------------------------------------------------------------------------
  // Safe DOM Helpers (strictly textContent-based, zero innerHTML XSS)
  // --------------------------------------------------------------------------

  const $ = (id) => document.getElementById(id);

  function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = String(v);
      else if (k.startsWith("on") && typeof v === "function") {
        node.addEventListener(k.slice(2).toLowerCase(), v);
      } else {
        node.setAttribute(k, String(v));
      }
    }
    const items = Array.isArray(children) ? children : [children];
    for (const child of items) {
      if (child === null || child === undefined) continue;
      node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
    }
    return node;
  }

  function clearNode(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function toast(message, type = "info") {
    const root = $("toast-root");
    const item = el("div", { class: `toast ${type}`, text: message });
    root.appendChild(item);
    setTimeout(() => {
      item.style.opacity = "0";
      setTimeout(() => item.remove(), 220);
    }, 3800);
  }

  async function copyText(text, label = "کپی شد") {
    try {
      if (navigator.clipboard) {
        await navigator.clipboard.writeText(String(text));
        toast(label, "success");
        return;
      }
    } catch {
      // Fallback below
    }
    const ta = el("textarea", { value: String(text) });
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
    toast(label, "success");
  }

  function formatTime(unixSeconds) {
    if (!unixSeconds) return "—";
    try {
      return new Intl.DateTimeFormat("fa-IR", {
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      }).format(new Date(unixSeconds * 1000));
    } catch {
      return new Date(unixSeconds * 1000).toLocaleString();
    }
  }

  function formatUptime(seconds) {
    const s = Math.max(0, Number(seconds) || 0);
    const h = String(Math.floor(s / 3600)).padStart(2, "0");
    const m = String(Math.floor((s % 3600) / 60)).padStart(2, "0");
    const sec = String(s % 60).padStart(2, "0");
    return `${h}:${m}:${sec}`;
  }

  function statusBadge(status) {
    if (status === "live") {
      return el("span", { class: "badge badge-success" }, [
        el("span", { class: "live-pulse" }),
        "ترکینگ زنده ۲۴/۷",
      ]);
    }
    const map = {
      syncing: ["در حال کلون آرشیو", "badge-info"],
      starting: ["در حال اتصال", "badge-info"],
      waiting_flood: ["صبر FloodWait", "badge-warning"],
      stopped: ["متوقف", "badge-neutral"],
      error: ["خطا (تلاش مجدد خودکار)", "badge-danger"],
      copied: ["کلون‌شده", "badge-success"],
      failed: ["ناموفق", "badge-danger"],
      skipped: ["ردشده", "badge-neutral"],
      authorized: ["متصل", "badge-success"],
      awaiting_code: ["منتظر کد ورود", "badge-warning"],
      awaiting_password: ["منتظر رمز 2FA", "badge-warning"],
      disconnected: ["قطع", "badge-neutral"],
    };
    const [label, cls] = map[status] || [status || "نامشخص", "badge-neutral"];
    return el("span", { class: `badge ${cls}`, text: label });
  }

  function msgTypeBadge(mtype) {
    const cls =
      mtype === "video" || mtype === "zip_media"
        ? "badge-teal"
        : mtype === "photo"
        ? "badge-info"
        : mtype === "album"
        ? "badge-success"
        : "badge-neutral";
    return el("span", { class: `badge ${cls}`, text: MSG_TYPE_FA[mtype] || mtype || "پیام" });
  }

  // --------------------------------------------------------------------------
  // API Client with automatic CSRF header & 401 handling
  // --------------------------------------------------------------------------

  async function api(path, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const headers = { ...(options.headers || {}) };
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    if (!["GET", "HEAD", "OPTIONS"].includes(method) && state.csrfToken) {
      headers["X-CSRF-Token"] = state.csrfToken;
    }

    const res = await fetch(path, {
      method,
      headers,
      credentials: "same-origin",
      body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
    });

    let data = null;
    try {
      data = await res.json();
    } catch {
      data = null;
    }

    if (res.status === 401 && !path.startsWith("/api/auth/login")) {
      handleSignedOut();
      throw new Error((data && data.detail) || "نشست کاربری منقضی شده است.");
    }

    if (!res.ok) {
      const detail =
        (data && (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail))) ||
        `خطای سرور (${res.status})`;
      throw new Error(detail);
    }
    return data;
  }

  // --------------------------------------------------------------------------
  // Theme & Navigation
  // --------------------------------------------------------------------------

  function initTheme() {
    const saved = localStorage.getItem("mirror_theme") || "dark";
    document.documentElement.setAttribute("data-theme", saved);
    updateThemeBtnLabel(saved);
  }

  function updateThemeBtnLabel(theme) {
    const btn = $("theme-toggle");
    if (btn) btn.textContent = theme === "dark" ? "پوسته روشن" : "پوسته تاریک";
  }

  function toggleTheme() {
    const current = document.documentElement.getAttribute("data-theme") || "dark";
    const next = current === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("mirror_theme", next);
    updateThemeBtnLabel(next);
  }

  function switchTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tab);
    });
    document.querySelectorAll(".tab-panel").forEach((sec) => {
      sec.classList.toggle("active", sec.id === `tab-${tab}`);
    });
    const [title, desc] = TAB_META[tab] || ["پنل مدیریت", ""];
    $("page-title").textContent = title;
    $("page-desc").textContent = desc;
    closeMobileSidebar();

    if (tab === "messages") loadMessages();
    if (tab === "logs") ensureLogsLoadedAndStream();
    if (tab === "settings") loadSessions();
  }

  function openMobileSidebar() {
    $("sidebar").classList.add("open");
    $("sidebar-backdrop").classList.remove("hidden");
  }

  function closeMobileSidebar() {
    $("sidebar").classList.remove("open");
    $("sidebar-backdrop").classList.add("hidden");
  }

  // --------------------------------------------------------------------------
  // Auth Bootstrap
  // --------------------------------------------------------------------------

  async function bootstrapAuth() {
    try {
      const info = await api("/api/auth/state");
      $("auth-version").textContent = `v${info.version || "2.0.0"}`;
      if (info.authenticated) {
        enterDashboard(info.user, info.csrf_token);
      } else {
        showAuthScreen(info.needs_setup);
      }
    } catch (err) {
      showAuthScreen(false);
      showAuthError(err.message);
    }
  }

  function showAuthScreen(needsSetup) {
    stopPollingAndStream();
    state.authenticated = false;
    state.user = null;
    state.csrfToken = "";
    $("app-shell").classList.add("hidden");
    $("auth-view").classList.remove("hidden");
    $("auth-error").classList.add("hidden");

    if (needsSetup) {
      $("auth-subtitle").textContent = "راه‌اندازی اولیه حساب مدیر سیستم";
      $("setup-form").classList.remove("hidden");
      $("login-form").classList.add("hidden");
    } else {
      $("auth-subtitle").textContent = "ورود امن به پنل مدیریت";
      $("login-form").classList.remove("hidden");
      $("setup-form").classList.add("hidden");
    }
  }

  function showAuthError(msg) {
    const box = $("auth-error");
    box.textContent = msg;
    box.classList.remove("hidden");
  }

  function handleSignedOut() {
    if (state.authenticated) showAuthScreen(false);
  }

  async function enterDashboard(user, csrfToken) {
    state.authenticated = true;
    state.user = user;
    state.csrfToken = csrfToken || "";

    $("auth-view").classList.add("hidden");
    $("app-shell").classList.remove("hidden");
    $("user-name").textContent = user.username;
    $("user-avatar").textContent = (user.username || "A").charAt(0).toUpperCase();

    await refreshDashboard(true);
    startPolling();
  }

  function startPolling() {
    if (state.pollTimer) clearInterval(state.pollTimer);
    state.pollTimer = setInterval(() => {
      if (state.authenticated && !document.hidden) {
        refreshDashboard(false);
      }
    }, 5000);
  }

  function stopPollingAndStream() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    if (state.sse) {
      state.sse.close();
      state.sse = null;
    }
  }

  // --------------------------------------------------------------------------
  // Dashboard Data Refresh & Rendering
  // --------------------------------------------------------------------------

  async function refreshDashboard(syncFormInputs = false) {
    try {
      const data = await api("/api/dashboard");
      state.dashboard = data;
      renderGlobalStatus(data);
      renderOverview(data);
      renderTelegramTab(data.telegram, syncFormInputs);
      renderManagedChannels(data.managed_channels || []);
      renderPairsTab(data.pairs || []);
      populateMessagePairFilter(data.pairs || []);
      if (syncFormInputs) {
        fillRuntimeSettingsForm(data.settings);
      }
    } catch (err) {
      if (syncFormInputs) toast(err.message, "error");
    }
  }

  function renderGlobalStatus(data) {
    const tg = data.telegram || {};
    const eng = data.engine || {};
    const rl = eng.rate_limit || {};

    const tgBadge = $("sidebar-tg-badge");
    tgBadge.className = `badge ${tg.authorized ? "badge-success" : tg.state === "error" ? "badge-danger" : "badge-warning"}`;
    tgBadge.textContent = tg.authorized
      ? "متصل"
      : tg.state === "awaiting_code"
      ? "منتظر کد"
      : tg.state === "awaiting_password"
      ? "منتظر 2FA"
      : "قطع";

    const engBadge = $("sidebar-engine-badge");
    engBadge.className = `badge ${eng.running ? "badge-teal" : "badge-neutral"}`;
    engBadge.textContent = eng.running ? "فعال ۲۴/۷" : "متوقف";

    $("nav-pairs-count").textContent = String((data.pairs || []).length);
    $("nav-channels-count").textContent = String((data.managed_channels || []).length);
    $("topbar-rate").textContent = `${rl.sent_last_minute || 0} / ${rl.max_per_minute || 20}`;

    const toggleBtn = $("btn-engine-toggle");
    if (eng.running) {
      toggleBtn.textContent = "توقف ترکینگ";
      toggleBtn.className = "btn btn-danger-soft";
    } else {
      toggleBtn.textContent = "شروع ترکینگ";
      toggleBtn.className = "btn btn-primary";
    }
  }

  function renderOverview(data) {
    const stats = data.stats || {};
    const eng = data.engine || {};
    const tg = data.telegram || {};

    $("kpi-copied").textContent = String(stats.copied_total || 0);
    $("kpi-24h").textContent = String(stats.copied_last_24h || 0);
    $("kpi-videos").textContent = String(stats.videos_total || 0);
    $("kpi-photos").textContent = String(stats.photos_total || 0);
    $("kpi-albums").textContent = String(stats.albums_total || 0);
    $("kpi-pairs").textContent = `${stats.pairs_enabled || 0} / ${stats.pairs_total || 0}`;
    $("kpi-workers").textContent = String(eng.active_workers || 0);
    $("kpi-managed").textContent = String(stats.managed_channels_total || 0);
    $("kpi-failed").textContent = String(stats.failed_total || 0);
    $("kpi-skipped").textContent = String(stats.skipped_total || 0);
    $("kpi-uptime").textContent = formatUptime(eng.uptime_seconds || 0);

    const acc = tg.account;
    $("kpi-account").textContent = acc
      ? `${acc.display_name}${acc.username ? ` (@${acc.username})` : ""}`
      : "ابتدا از بخش «اکانت تلگرام» وارد شوید";

    const tgTag = $("kpi-tg-tag");
    tgTag.className = `kpi-tag ${tg.authorized ? "tag-success" : "tag-danger"}`;
    tgTag.textContent = tg.authorized ? "آنلاین" : "آفلاین";

    const list = $("overview-pairs-list");
    clearNode(list);
    const pairs = data.pairs || [];
    if (!pairs.length) {
      list.appendChild(
        el("div", { class: "empty-cell", text: "هنوز هیچ کلونی ساخته نشده است. روی «+ کلون جدید» بزنید." })
      );
    } else {
      pairs.forEach((p) => {
        const rt = p.runtime || {};
        const st = p.stats || {};
        const row = el("div", { class: "overview-pair-row" }, [
          el("div", {}, [
            el("div", { class: "pair-name", text: p.name || `${p.source_ref} → ${p.destination_ref}` }),
            el("div", { class: "overview-pair-meta" }, [
              el("span", { class: "bidi-chip", text: p.source_title || p.source_ref }),
              el("span", { text: "←" }),
              el("span", { class: "bidi-chip", text: p.destination_title || p.destination_ref }),
              el("span", { text: "•" }),
              el("span", { text: `ویدیو: ${st.videos || 0} | عکس: ${st.photos || 0}` }),
            ]),
          ]),
          el("div", { class: "inline-controls" }, [
            statusBadge(rt.status || "stopped"),
            el("button", {
              class: "btn btn-ghost btn-xs",
              text: p.enabled ? "توقف" : "فعال‌سازی",
              onClick: () => togglePair(p.id),
            }),
          ]),
        ]);
        list.appendChild(row);
      });
    }

    const tbody = $("overview-recent-tbody");
    clearNode(tbody);
    const recent = data.recent_messages || [];
    if (!recent.length) {
      tbody.appendChild(
        el("tr", {}, el("td", { colspan: "5", class: "empty-cell", text: "هنوز پستی ثبت نشده است." }))
      );
    } else {
      recent.forEach((m) => {
        tbody.appendChild(
          el("tr", {}, [
            el("td", { text: m.pair_name || m.pair_key }),
            el("td", {}, msgTypeBadge(m.message_type)),
            el("td", {
              class: "mono",
              dir: "ltr",
              text: `${m.source_message_id} → ${m.destination_message_id ?? "—"}`,
            }),
            el("td", {}, statusBadge(m.status)),
            el("td", { class: "mono-muted", text: formatTime(m.processed_at) }),
          ])
        );
      });
    }
  }

  // --------------------------------------------------------------------------
  // Telegram Account Tab (In-Site Login + 2FA with Hint)
  // --------------------------------------------------------------------------

  function renderTelegramTab(tg, fillInputs) {
    if (!tg) return;
    const badge = $("tg-card-badge");
    const statusMap = {
      authorized: ["متصل و آماده", "badge-success"],
      awaiting_code: ["منتظر کد تایید", "badge-warning"],
      awaiting_password: ["منتظر رمز 2FA", "badge-warning"],
      error: ["خطا در اتصال", "badge-danger"],
      disconnected: ["قطع", "badge-neutral"],
    };
    const [label, cls] = statusMap[tg.state] || ["قطع", "badge-neutral"];
    badge.className = `badge ${cls}`;
    badge.textContent = label;

    const errBox = $("tg-error-banner");
    if (tg.last_error) {
      errBox.textContent = tg.last_error;
      errBox.classList.remove("hidden");
    } else {
      errBox.classList.add("hidden");
    }

    if (fillInputs) {
      if (tg.api_id) $("tg-api-id").value = tg.api_id;
      if (tg.phone) $("tg-phone").value = tg.phone;
      $("tg-api-hash").value = "";
    }
    $("tg-hash-hint").textContent = tg.has_api_hash ? `(ذخیره‌شده: ${tg.api_hash_masked})` : "(الزامی)";

    $("tg-connected-box").classList.toggle("hidden", !tg.authorized);
    $("tg-login-idle").classList.toggle(
      "hidden",
      tg.authorized || tg.state === "awaiting_code" || tg.state === "awaiting_password"
    );
    $("tg-otp-form").classList.toggle("hidden", tg.state !== "awaiting_code");
    $("tg-2fa-form").classList.toggle("hidden", tg.state !== "awaiting_password");

    if (tg.state === "awaiting_code") {
      $("tg-otp-info").textContent = `کد تایید ۵ رقمی به تلگرام شماره ${tg.pending_phone || tg.phone || ""} ارسال شد.`;
    }

    if (tg.state === "awaiting_password") {
      const hintNode = $("tg-2fa-hint");
      if (tg.password_hint) {
        hintNode.textContent = `راهنمای رمز (Hint): ${tg.password_hint}`;
        hintNode.classList.remove("hidden");
      } else {
        hintNode.classList.add("hidden");
      }
    }

    if (tg.authorized && tg.account) {
      $("tg-acc-name").textContent = tg.account.display_name || "کاربر تلگرام";
      const parts = [];
      if (tg.account.username) parts.push(`@${tg.account.username}`);
      if (tg.account.id) parts.push(`ID: ${tg.account.id}`);
      if (tg.account.phone) parts.push(tg.account.phone);
      $("tg-acc-meta").textContent = parts.join("  •  ");
    }
  }

  // --------------------------------------------------------------------------
  // Channels Creator & Manager Tab
  // --------------------------------------------------------------------------

  function renderManagedChannels(channels) {
    const tbody = $("managed-channels-tbody");
    clearNode(tbody);
    if (!channels.length) {
      tbody.appendChild(
        el("tr", {}, el("td", {
          colspan: "5",
          class: "empty-cell",
          text: "هنوز کانالی از داخل پنل نساخته‌اید. از فرم بالا با یک کلیک کانال مقصد بسازید.",
        }))
      );
      return;
    }

    channels.forEach((ch) => {
      const linkCell = el("td");
      if (ch.invite_link) {
        linkCell.appendChild(
          el("div", { class: "inline-controls" }, [
            el("a", {
              class: "invite-link mono",
              href: ch.invite_link,
              target: "_blank",
              rel: "noopener noreferrer",
              dir: "ltr",
              text: ch.invite_link,
            }),
            el("button", {
              class: "btn btn-ghost btn-xs",
              text: "کپی لینک",
              onClick: () => copyText(ch.invite_link, "لینک دعوت کپی شد."),
            }),
          ])
        );
      } else {
        linkCell.appendChild(
          el("button", {
            class: "btn btn-ghost btn-xs",
            text: "ساخت لینک دعوت",
            onClick: async () => {
              try {
                const res = await api(`/api/channels/${ch.peer_id}/invite`, { method: "POST" });
                toast("لینک دعوت ساخته شد.", "success");
                if (res.invite_link) copyText(res.invite_link, "لینک دعوت کپی شد.");
                await refreshDashboard(false);
              } catch (err) {
                toast(err.message, "error");
              }
            },
          })
        );
      }

      tbody.appendChild(
        el("tr", {}, [
          el("td", { class: "pair-name", text: ch.title }),
          el("td", { class: "mono", dir: "ltr", text: String(ch.peer_id) }),
          linkCell,
          el("td", { class: "preview-cell", text: ch.about || "—" }),
          el("td", {}, el("div", { class: "inline-controls" }, [
            el("button", {
              class: "btn btn-secondary btn-xs",
              text: "استفاده به‌عنوان مقصد",
              onClick: () => {
                switchTab("pairs");
                openPairModal(null, { destRef: String(ch.peer_id) });
              },
            }),
            el("button", {
              class: "btn btn-ghost btn-xs",
              text: "ویرایش",
              onClick: () => openEditChannelModal(ch),
            }),
            el("button", {
              class: "btn btn-ghost btn-xs",
              text: "کپی آیدی",
              onClick: () => copyText(ch.peer_id, `آیدی ${ch.peer_id} کپی شد.`),
            }),
            el("button", {
              class: "btn btn-danger-soft btn-xs",
              text: "حذف کانال",
              onClick: () => deleteManagedChannel(ch),
            }),
          ])),
        ])
      );
    });
  }

  function openEditChannelModal(ch) {
    $("edit-ch-peer-id").value = String(ch.peer_id);
    $("edit-ch-title").value = ch.title || "";
    $("edit-ch-about").value = ch.about || "";
    $("edit-channel-modal").classList.remove("hidden");
  }

  async function deleteManagedChannel(ch) {
    if (!confirm(`هشدار: کانال «${ch.title}» (${ch.peer_id}) به‌طور کامل از تلگرام حذف می‌شود! آیا مطمئن هستید؟`)) return;
    try {
      await api(`/api/channels/${ch.peer_id}`, { method: "DELETE" });
      toast("کانال با موفقیت حذف شد.", "success");
      await refreshDashboard(false);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function loadDialogs(showToast = true) {
    const btn = $("btn-load-dialogs");
    try {
      if (btn) {
        btn.disabled = true;
        btn.textContent = "در حال دریافت...";
      }
      const res = await api("/api/telegram/dialogs");
      state.dialogs = res.dialogs || [];
      renderDialogsTable();
      if (showToast) toast(`${state.dialogs.length} کانال و گروه دریافت شد.`, "success");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "دریافت لیست از تلگرام";
      }
    }
  }

  function renderDialogsTable() {
    const tbody = $("dialogs-tbody");
    clearNode(tbody);
    const q = ($("dialogs-search").value || "").trim().toLowerCase();
    const filtered = state.dialogs.filter(
      (d) =>
        !q ||
        (d.title || "").toLowerCase().includes(q) ||
        (d.ref || "").toLowerCase().includes(q) ||
        String(d.peer_id).includes(q)
    );

    if (!filtered.length) {
      tbody.appendChild(
        el("tr", {}, el("td", { colspan: "5", class: "empty-cell", text: "موردی یافت نشد." }))
      );
      return;
    }

    const typeFa = { channel: "کانال", supergroup: "سوپرگروه", group: "گروه" };
    filtered.forEach((d) => {
      tbody.appendChild(
        el("tr", {}, [
          el("td", { text: d.title || "—" }),
          el("td", {}, el("span", { class: "badge badge-neutral", text: typeFa[d.type] || d.type })),
          el("td", { class: "mono", dir: "ltr", text: `${d.peer_id}${d.username ? ` (${d.username})` : ""}` }),
          el("td", {}, el("span", {
            class: `badge ${d.can_post ? "badge-success" : "badge-neutral"}`,
            text: d.can_post ? "دارد" : "فقط خواندن",
          })),
          el("td", {}, el("div", { class: "inline-controls" }, [
            el("button", {
              class: "btn btn-primary btn-xs",
              text: "کلون از این کانال",
              onClick: () => {
                switchTab("pairs");
                openPairModal(null, {
                  sourceRef: d.username || String(d.peer_id),
                  suggestedTitle: `کلون ${d.title || ""}`.trim(),
                });
              },
            }),
            el("button", {
              class: "btn btn-ghost btn-xs",
              text: "کپی آیدی",
              onClick: () => copyText(d.peer_id, `آیدی ${d.peer_id} کپی شد.`),
            }),
          ])),
        ])
      );
    });
  }

  // --------------------------------------------------------------------------
  // Mirror Pairs Tab & Modals
  // --------------------------------------------------------------------------

  function setDestinationMode(createMode) {
    state.createDestMode = createMode;
    $("dest-mode-create").classList.toggle("active", createMode);
    $("dest-mode-existing").classList.toggle("active", !createMode);
    $("dest-create-box").classList.toggle("hidden", !createMode);
    $("dest-existing-box").classList.toggle("hidden", createMode);
    $("pair-new-ch-title").required = createMode;
    $("pair-dest").required = !createMode;
  }

  function renderPairsTab(pairs) {
    const grid = $("pairs-grid");
    clearNode(grid);
    if (!pairs.length) {
      grid.appendChild(
        el("div", {
          class: "card empty-cell",
          text: "هنوز کلونی تعریف نشده است. روی «+ افزودن کلون جدید» کلیک کنید تا کانال مقصد ساخته شود و ترکینگ ۲۴/۷ شروع شود.",
        })
      );
      return;
    }

    pairs.forEach((p) => {
      const rt = p.runtime || {};
      const stats = p.stats || {};
      const children = [
        el("div", { class: "pair-top" }, [
          el("div", {}, [
            el("div", { class: "pair-name", text: p.name || `کلون #${p.id}` }),
            el("div", {
              class: "mono-muted",
              text: `آخرین ID: ${p.last_message_id || 0}${rt.last_checked_at ? `  •  بررسی: ${formatTime(rt.last_checked_at)}` : ""}`,
            }),
          ]),
          statusBadge(rt.status || "stopped"),
        ]),
        el("div", { class: "pair-route" }, [
          el("div", { class: "route-end" }, [
            el("div", { class: "route-title", text: p.source_title || p.source_ref }),
            el("div", { class: "route-ref mono", text: p.source_ref }),
          ]),
          el("div", { class: "route-arrow", text: "←" }),
          el("div", { class: "route-end" }, [
            el("div", { class: "route-title", text: p.destination_title || p.destination_ref }),
            el("div", { class: "route-ref mono", text: p.destination_ref }),
          ]),
        ]),
        el("div", { class: "pair-tags" }, [
          el("span", { class: `badge ${p.enabled ? "badge-teal" : "badge-neutral"}`, text: p.enabled ? "ترکینگ فعال" : "غیرفعال" }),
          el("span", { class: "badge badge-info", text: MEDIA_FILTER_FA[p.media_filter] || p.media_filter }),
          el("span", { class: "badge badge-neutral", text: p.mode === "forward" ? "فوروارد" : "کپی بدون برچسب" }),
          p.group_albums ? el("span", { class: "badge badge-neutral", text: "آلبوم یکپارچه" }) : null,
        ]),
        el("div", { class: "pair-stats-row" }, [
          el("div", {}, [
            el("div", { class: "mini-stat-label", text: "ویدیو" }),
            el("div", { class: "mini-stat-val mono", text: String(stats.videos || 0) }),
          ]),
          el("div", {}, [
            el("div", { class: "mini-stat-label", text: "عکس" }),
            el("div", { class: "mini-stat-val mono", text: String(stats.photos || 0) }),
          ]),
          el("div", {}, [
            el("div", { class: "mini-stat-label", text: "کل کلون" }),
            el("div", { class: "mini-stat-val mono", text: String(stats.copied || 0) }),
          ]),
          el("div", {}, [
            el("div", { class: "mini-stat-label", text: "ناموفق" }),
            el("div", { class: "mini-stat-val mono", text: String(stats.failed || 0) }),
          ]),
        ]),
      ];

      if (rt.status === "syncing" && rt.sync_target_id > 0) {
        const pct = Math.min(100, Math.round(((rt.sync_current_id || 0) / rt.sync_target_id) * 100));
        children.push(
          el("div", { class: "pair-progress" }, [
            el("div", { class: "inline-between mono-muted" }, [
              el("span", { text: `در حال کلون آرشیو تا پست #${rt.sync_target_id}` }),
              el("span", { text: `${pct}%` }),
            ]),
            el("div", { class: "progress-track" }, el("div", { class: "progress-fill", style: `width:${pct}%` })),
          ])
        );
      }

      if (rt.flood_wait_remaining > 0) {
        children.push(
          el("div", {
            class: "alert alert-warning",
            text: `محدودیت موقت تلگرام (FloodWait): ${rt.flood_wait_remaining} ثانیه باقی‌مانده.`,
          })
        );
      }

      if (rt.last_error) {
        children.push(el("div", { class: "alert alert-danger", text: rt.last_error }));
      }

      const actions = [
        el("button", {
          class: `btn btn-xs ${p.enabled ? "btn-secondary" : "btn-primary"}`,
          text: p.enabled ? "توقف" : "شروع ترکینگ",
          onClick: () => togglePair(p.id),
        }),
        el("button", {
          class: "btn btn-ghost btn-xs",
          text: "بروزرسانی الان",
          onClick: () => triggerPairSync(p.id),
        }),
      ];

      if ((stats.failed || 0) > 0) {
        actions.push(
          el("button", {
            class: "btn btn-ghost btn-xs",
            text: `تلاش مجدد (${stats.failed})`,
            onClick: () => retryPairFailed(p.id),
          })
        );
      }

      actions.push(
        el("button", {
          class: "btn btn-ghost btn-xs",
          text: "نشانگر",
          onClick: () => openCursorModal(p),
        }),
        el("button", {
          class: "btn btn-ghost btn-xs",
          text: "ویرایش",
          onClick: () => openPairModal(p),
        }),
        el("button", {
          class: "btn btn-danger-soft btn-xs",
          text: "حذف",
          onClick: () => deletePair(p),
        })
      );

      children.push(el("div", { class: "pair-actions" }, actions));
      grid.appendChild(el("article", { class: "pair-card" }, children));
    });
  }

  function addReplaceRuleRow(find = "", replace = "") {
    const container = $("replace-rules-list");
    const findInput = el("input", { type: "text", placeholder: "متن مبدا (Find)", value: find });
    const repInput = el("input", { type: "text", placeholder: "متن جایگزین (Replace)", value: replace });
    const row = el("div", { class: "replace-row" }, [
      findInput,
      repInput,
      el("button", {
        type: "button",
        class: "icon-btn",
        text: "✕",
        onClick: () => row.remove(),
      }),
    ]);
    container.appendChild(row);
  }

  function openPairModal(pair = null, presets = {}) {
    const isEdit = Boolean(pair);
    $("pair-modal-title").textContent = isEdit ? `ویرایش کلون #${pair.id}` : "افزودن کلون و ترکینگ جدید";
    $("pair-id").value = isEdit ? String(pair.id) : "";
    $("pair-name").value = isEdit ? pair.name || "" : "";
    $("pair-source").value = isEdit ? pair.source_ref || "" : (presets.sourceRef || "");
    $("pair-dest").value = isEdit ? pair.destination_ref || "" : (presets.destRef || "");
    $("pair-new-ch-title").value = presets.suggestedTitle || "";
    $("pair-new-ch-about").value = "";
    $("pair-mode").value = isEdit ? pair.mode || "copy" : "copy";
    $("pair-media-filter").value = isEdit ? pair.media_filter || "video_photo" : "video_photo";
    $("pair-start-id").value = isEdit ? String(pair.start_from_id || 0) : "0";
    $("pair-enabled").checked = isEdit ? Boolean(pair.enabled) : true;
    $("pair-sync-history").checked = isEdit ? Boolean(pair.sync_history) : true;
    $("pair-group-albums").checked = isEdit ? Boolean(pair.group_albums) : true;
    $("pair-include-kw").value = isEdit ? pair.include_keywords || "" : "";
    $("pair-exclude-kw").value = isEdit ? pair.exclude_keywords || "" : "";
    $("pair-prefix").value = isEdit ? pair.text_prefix || "" : "";
    $("pair-suffix").value = isEdit ? pair.text_suffix || "" : "";

    // Show destination creator switch only when creating new pair
    $("dest-mode-switch-wrap").classList.toggle("hidden", isEdit);
    if (isEdit || presets.destRef) {
      setDestinationMode(false);
    } else {
      setDestinationMode(true);
    }

    const repList = $("replace-rules-list");
    clearNode(repList);
    if (pair && Array.isArray(pair.replace_rules)) {
      pair.replace_rules.forEach((r) => addReplaceRuleRow(r.find || "", r.replace || ""));
    }
    $("pair-modal").classList.remove("hidden");
  }

  function openCursorModal(pair) {
    $("cursor-pair-id").value = String(pair.id);
    $("cursor-last-id").value = String(pair.last_message_id || 0);
    $("cursor-clear-history").checked = false;
    $("cursor-modal").classList.remove("hidden");
  }

  async function openDialogPicker(targetInputId) {
    state.pickerTargetInputId = targetInputId;
    $("picker-search").value = "";
    $("picker-modal").classList.remove("hidden");
    const list = $("picker-list");
    clearNode(list);
    if (!state.dialogs.length) {
      list.appendChild(el("div", { class: "empty-cell", text: "در حال دریافت لیست کانال‌ها از تلگرام..." }));
      await loadDialogs(false);
    }
    renderPickerList();
  }

  function renderPickerList() {
    const list = $("picker-list");
    clearNode(list);
    const q = ($("picker-search").value || "").trim().toLowerCase();
    // Combine managed channels + dialogs uniquely
    const seen = new Set();
    const combined = [];
    for (const ch of (state.dashboard?.managed_channels || [])) {
      seen.add(String(ch.peer_id));
      combined.push({ peer_id: ch.peer_id, title: ch.title, ref: String(ch.peer_id), username: "", can_post: true, managed: true });
    }
    for (const d of state.dialogs) {
      if (!seen.has(String(d.peer_id))) {
        combined.push(d);
      }
    }

    const filtered = combined.filter(
      (d) =>
        !q ||
        (d.title || "").toLowerCase().includes(q) ||
        (d.ref || "").toLowerCase().includes(q) ||
        String(d.peer_id).includes(q)
    );
    if (!filtered.length) {
      list.appendChild(el("div", { class: "empty-cell", text: "کانالی یافت نشد. مطمئن شوید اکانت تلگرام متصل است." }));
      return;
    }
    filtered.forEach((d) => {
      list.appendChild(
        el("button", {
          type: "button",
          class: "picker-item",
          onClick: () => {
            if (state.pickerTargetInputId) {
              $(state.pickerTargetInputId).value = String(d.peer_id);
            }
            $("picker-modal").classList.add("hidden");
          },
        }, [
          el("div", {}, [
            el("div", { class: "pair-name", text: d.title || d.ref }),
            el("div", { class: "mono-muted", text: `${d.peer_id}${d.username ? `  •  ${d.username}` : ""}` }),
          ]),
          el("span", {
            class: `badge ${d.managed ? "badge-teal" : d.can_post ? "badge-success" : "badge-neutral"}`,
            text: d.managed ? "ساخته‌شده در پنل" : d.can_post ? "مجاز به ارسال" : "فقط خواندن",
          }),
        ])
      );
    });
  }

  async function togglePair(pairId) {
    try {
      await api(`/api/pairs/${pairId}/toggle`, { method: "POST" });
      toast("وضعیت ترکینگ بروزرسانی شد.", "success");
      await refreshDashboard(false);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function triggerPairSync(pairId) {
    try {
      await api(`/api/pairs/${pairId}/sync`, { method: "POST" });
      toast("بررسی و همگام‌سازی فوری آغاز شد.", "success");
      await refreshDashboard(false);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function retryPairFailed(pairId) {
    try {
      toast("در حال تلاش مجدد برای موارد ناموفق...", "info");
      const res = await api(`/api/pairs/${pairId}/retry-failed`, { method: "POST" });
      toast(`نتیجه: ${res.succeeded} موفق، ${res.still_failed} ناموفق (از ${res.attempted}).`, "success");
      await refreshDashboard(false);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function deletePair(pair) {
    if (!confirm(`آیا از حذف قانون «${pair.name || pair.source_ref}» مطمئن هستید؟`)) return;
    try {
      await api(`/api/pairs/${pair.id}`, { method: "DELETE" });
      toast("قانون حذف شد.", "success");
      await refreshDashboard(false);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // --------------------------------------------------------------------------
  // Messages History Tab
  // --------------------------------------------------------------------------

  function populateMessagePairFilter(pairs) {
    const sel = $("msg-filter-pair");
    const current = sel.value;
    clearNode(sel);
    sel.appendChild(el("option", { value: "", text: "همه قوانین" }));
    pairs.forEach((p) => {
      sel.appendChild(el("option", { value: String(p.id), text: p.name || `#${p.id}` }));
    });
    sel.value = current;
  }

  async function loadMessages(page = state.messagesPage) {
    const params = new URLSearchParams({ page: String(page), page_size: "40" });
    const pairId = $("msg-filter-pair").value;
    const statusVal = $("msg-filter-status").value;
    const searchVal = $("msg-filter-search").value.trim();
    if (pairId) params.set("pair_id", pairId);
    if (statusVal && statusVal !== "all") params.set("status", statusVal);
    if (searchVal) params.set("search", searchVal);

    try {
      const data = await api(`/api/messages?${params.toString()}`);
      state.messagesPage = data.page;
      state.messagesTotalPages = data.total_pages;
      $("msg-page-info").textContent = `صفحه ${data.page} از ${data.total_pages} (کل: ${data.total})`;
      $("msg-prev").disabled = data.page <= 1;
      $("msg-next").disabled = data.page >= data.total_pages;

      const tbody = $("messages-tbody");
      clearNode(tbody);
      if (!data.items.length) {
        tbody.appendChild(
          el("tr", {}, el("td", { colspan: "7", class: "empty-cell", text: "پیامی با این فیلتر یافت نشد." }))
        );
        return;
      }

      data.items.forEach((m) => {
        const previewNodes = [document.createTextNode(m.preview || "—")];
        if (m.error) {
          previewNodes.push(el("span", { class: "error-subtext", text: m.error }));
        }

        const actionCell = el("td");
        if (m.status === "failed" && m.pair_id) {
          actionCell.appendChild(
            el("button", {
              class: "btn btn-ghost btn-xs",
              text: "تلاش مجدد",
              onClick: async () => {
                try {
                  const res = await api("/api/messages/retry", {
                    method: "POST",
                    body: { pair_id: m.pair_id, source_message_id: m.source_message_id },
                  });
                  toast(`وضعیت پیام #${m.source_message_id}: ${res.status}`, res.status === "copied" ? "success" : "warning");
                  await loadMessages(state.messagesPage);
                } catch (err) {
                  toast(err.message, "error");
                }
              },
            })
          );
        } else {
          actionCell.textContent = "—";
        }

        tbody.appendChild(
          el("tr", {}, [
            el("td", { text: m.pair_name || m.pair_key }),
            el("td", {
              class: "mono",
              dir: "ltr",
              text: `${m.source_message_id} → ${m.destination_message_id ?? "—"}`,
            }),
            el("td", {}, msgTypeBadge(m.message_type)),
            el("td", { class: "preview-cell" }, previewNodes),
            el("td", {}, statusBadge(m.status)),
            el("td", { class: "mono-muted", text: formatTime(m.processed_at) }),
            actionCell,
          ])
        );
      });
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // --------------------------------------------------------------------------
  // Live Logs (SSE)
  // --------------------------------------------------------------------------

  async function ensureLogsLoadedAndStream() {
    if (!state.logs.length) {
      try {
        const res = await api("/api/logs?limit=300");
        state.logs = res.entries || [];
        renderLogs();
      } catch (err) {
        toast(err.message, "error");
      }
    }
    if (!state.sse) connectLogStream();
  }

  function connectLogStream() {
    if (state.sse) state.sse.close();
    const badge = $("sse-status-badge");
    badge.className = "badge badge-warning";
    badge.textContent = "در حال اتصال...";

    const source = new EventSource("/api/logs/stream", { withCredentials: true });
    state.sse = source;

    source.addEventListener("connected", () => {
      badge.className = "badge badge-success";
      badge.textContent = "متصل (زنده)";
    });

    source.addEventListener("log", (ev) => {
      try {
        const entry = JSON.parse(ev.data);
        state.logs.push(entry);
        if (state.logs.length > 1000) state.logs.shift();
        appendSingleLogIfMatches(entry);
      } catch {
        // Ignore malformed SSE payload
      }
    });

    source.onerror = () => {
      badge.className = "badge badge-danger";
      badge.textContent = "قطع (تلاش مجدد...)";
    };
  }

  function logMatchesFilter(entry) {
    const lvl = $("log-level-filter").value;
    const q = ($("log-search").value || "").trim().toLowerCase();
    if (lvl !== "ALL" && entry.level !== lvl) return false;
    if (q && !`${entry.logger} ${entry.message}`.toLowerCase().includes(q)) return false;
    return true;
  }

  function buildLogLine(entry) {
    const dt = new Date((entry.timestamp || 0) * 1000);
    const ts = dt.toTimeString().slice(0, 8);
    return el("div", { class: "log-line" }, [
      el("span", { class: "log-ts", text: ts }),
      el("span", { class: `log-lvl log-lvl-${entry.level}`, text: entry.level }),
      el("span", { class: "log-logger", text: `[${entry.logger}]` }),
      el("span", { class: "log-msg", text: entry.message }),
    ]);
  }

  function appendSingleLogIfMatches(entry) {
    if (!logMatchesFilter(entry)) return;
    const term = $("log-terminal");
    term.appendChild(buildLogLine(entry));
    if (term.childElementCount > 1000) term.removeChild(term.firstChild);
    if (state.logAutoScroll) term.scrollTop = term.scrollHeight;
  }

  function renderLogs() {
    const term = $("log-terminal");
    clearNode(term);
    state.logs.forEach((e) => {
      if (logMatchesFilter(e)) term.appendChild(buildLogLine(e));
    });
    if (state.logAutoScroll) term.scrollTop = term.scrollHeight;
  }

  // --------------------------------------------------------------------------
  // Settings & Sessions
  // --------------------------------------------------------------------------

  function fillRuntimeSettingsForm(settings) {
    if (!settings) return;
    $("set-min-interval").value = String(settings.min_interval_seconds ?? 3);
    $("set-max-per-min").value = String(settings.max_messages_per_minute ?? 20);
    $("set-track-interval").value = String(settings.track_interval_seconds ?? 45);
    $("set-log-level").value = settings.log_level || "INFO";
    $("set-auto-start").checked = Boolean(settings.auto_start_mirror);
  }

  async function loadSessions() {
    try {
      const res = await api("/api/auth/sessions");
      const tbody = $("sessions-tbody");
      clearNode(tbody);
      const sessions = res.sessions || [];
      if (!sessions.length) {
        tbody.appendChild(el("tr", {}, el("td", { colspan: "5", class: "empty-cell", text: "نشستی یافت نشد." })));
        return;
      }
      sessions.forEach((s) => {
        const actionCell = el("td");
        if (s.is_current) {
          actionCell.appendChild(el("span", { class: "badge badge-teal", text: "نشست فعلی" }));
        } else {
          actionCell.appendChild(
            el("button", {
              class: "btn btn-danger-soft btn-xs",
              text: "لغو نشست",
              onClick: async () => {
                try {
                  await api(`/api/auth/sessions/${encodeURIComponent(s.id)}`, { method: "DELETE" });
                  toast("نشست لغو شد.", "success");
                  await loadSessions();
                } catch (err) {
                  toast(err.message, "error");
                }
              },
            })
          );
        }
        tbody.appendChild(
          el("tr", {}, [
            el("td", { class: "mono", text: s.id }),
            el("td", { class: "mono", dir: "ltr", text: s.ip_address || "—" }),
            el("td", { class: "preview-cell", text: s.user_agent || "—" }),
            el("td", { class: "mono-muted", text: formatTime(s.last_seen_at) }),
            actionCell,
          ])
        );
      });
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // --------------------------------------------------------------------------
  // Event Bindings
  // --------------------------------------------------------------------------

  function bindEvents() {
    document.querySelectorAll(".toggle-pw").forEach((btn) => {
      btn.addEventListener("click", () => {
        const input = $(btn.dataset.target);
        if (!input) return;
        input.type = input.type === "password" ? "text" : "password";
      });
    });

    // Web Panel Auth
    $("login-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      $("auth-error").classList.add("hidden");
      const btn = $("login-submit");
      btn.disabled = true;
      try {
        const res = await api("/api/auth/login", {
          method: "POST",
          body: {
            username: $("login-username").value.trim(),
            password: $("login-password").value,
          },
        });
        $("login-password").value = "";
        toast("خوش آمدید!", "success");
        await enterDashboard(res.user, res.csrf_token);
      } catch (err) {
        showAuthError(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    $("setup-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      $("auth-error").classList.add("hidden");
      const pw = $("setup-password").value;
      if (pw !== $("setup-password-confirm").value) {
        showAuthError("رمز عبور و تکرار آن یکسان نیستند.");
        return;
      }
      const btn = $("setup-submit");
      btn.disabled = true;
      try {
        const res = await api("/api/auth/setup", {
          method: "POST",
          body: { username: $("setup-username").value.trim(), password: pw },
        });
        toast("حساب مدیر با موفقیت ساخته شد.", "success");
        await enterDashboard(res.user, res.csrf_token);
      } catch (err) {
        showAuthError(err.message);
      } finally {
        btn.disabled = false;
      }
    });

    $("logout-btn").addEventListener("click", async () => {
      try {
        await api("/api/auth/logout", { method: "POST" });
      } catch {
        // Proceed to local sign-out
      }
      showAuthScreen(false);
      toast("از پنل خارج شدید.", "info");
    });

    // Navigation & Theme
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });
    $("theme-toggle").addEventListener("click", toggleTheme);
    $("sidebar-open").addEventListener("click", openMobileSidebar);
    $("sidebar-close").addEventListener("click", closeMobileSidebar);
    $("sidebar-backdrop").addEventListener("click", closeMobileSidebar);

    // Topbar actions
    $("btn-refresh").addEventListener("click", () => refreshDashboard(true));
    $("btn-check-now").addEventListener("click", async () => {
      try {
        const res = await api("/api/engine/check-now", { method: "POST" });
        const r = res.result || {};
        toast(`بررسی انجام شد (${r.checked || 0} کانال بررسی، ${r.caught_up || 0} بروزرسانی جدید).`, "success");
        await refreshDashboard(false);
      } catch (err) {
        toast(err.message, "error");
      }
    });
    $("btn-engine-toggle").addEventListener("click", async () => {
      const running = Boolean(state.dashboard?.engine?.running);
      try {
        await api(running ? "/api/engine/stop" : "/api/engine/start", { method: "POST" });
        toast(running ? "ترکینگ ۲۴/۷ متوقف شد." : "ترکینگ ۲۴/۷ فعال شد!", "success");
        await refreshDashboard(false);
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("overview-add-pair").addEventListener("click", () => {
      switchTab("pairs");
      openPairModal(null);
    });
    $("overview-view-messages").addEventListener("click", () => switchTab("messages"));

    // Telegram Login (API + Phone + OTP + 2FA)
    $("tg-config-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      try {
        const res = await api("/api/telegram/config", {
          method: "PUT",
          body: {
            api_id: Number($("tg-api-id").value),
            api_hash: $("tg-api-hash").value.trim() || null,
            phone: $("tg-phone").value.trim(),
          },
        });
        renderTelegramTab(res.telegram, true);
        toast("اطلاعات API ذخیره شد.", "success");
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("btn-tg-connect").addEventListener("click", async () => {
      try {
        const res = await api("/api/telegram/connect", { method: "POST" });
        renderTelegramTab(res.telegram, false);
        toast(res.telegram.authorized ? "اتصال به اکانت تلگرام برقرار است." : "نیاز به ورود با کد تایید دارید.", res.telegram.authorized ? "success" : "warning");
        await refreshDashboard(false);
      } catch (err) {
        toast(err.message, "error");
      }
    });

    const sendCodeAction = async () => {
      const apiIdVal = Number($("tg-api-id").value) || null;
      const apiHashVal = $("tg-api-hash").value.trim() || null;
      const phoneVal = $("tg-phone").value.trim() || null;
      try {
        const res = await api("/api/telegram/send-code", {
          method: "POST",
          body: { api_id: apiIdVal, api_hash: apiHashVal, phone: phoneVal },
        });
        renderTelegramTab(res.telegram, false);
        if (res.telegram.authorized) {
          toast("اکانت شما از قبل متصل است!", "success");
          await refreshDashboard(false);
        } else {
          toast("کد ورود به تلگرام شما ارسال شد.", "success");
          $("tg-otp-code").focus();
        }
      } catch (err) {
        toast(err.message, "error");
      }
    };
    $("btn-tg-send-code").addEventListener("click", sendCodeAction);
    $("btn-tg-resend-code").addEventListener("click", sendCodeAction);

    const resetTgLogin = async () => {
      try {
        const res = await api("/api/telegram/reset-login", { method: "POST" });
        renderTelegramTab(res.telegram, false);
        toast("فرآیند ورود بازنشانی شد.", "info");
      } catch (err) {
        toast(err.message, "error");
      }
    };
    $("btn-tg-reset-login-1").addEventListener("click", resetTgLogin);
    $("btn-tg-reset-login-2").addEventListener("click", resetTgLogin);

    $("tg-otp-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      try {
        const res = await api("/api/telegram/verify-code", {
          method: "POST",
          body: { code: $("tg-otp-code").value.trim() },
        });
        $("tg-otp-code").value = "";
        renderTelegramTab(res.telegram, false);
        if (res.telegram.authorized) {
          toast("ورود به اکانت تلگرام با موفقیت انجام شد!", "success");
          await refreshDashboard(false);
        } else if (res.telegram.state === "awaiting_password") {
          toast("این اکانت رمز دومرحله‌ای (2FA) دارد؛ پسورد را وارد کنید.", "warning");
          $("tg-2fa-password").focus();
        }
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("tg-2fa-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      try {
        const res = await api("/api/telegram/verify-password", {
          method: "POST",
          body: { password: $("tg-2fa-password").value },
        });
        $("tg-2fa-password").value = "";
        renderTelegramTab(res.telegram, false);
        toast("ورود دومرحله‌ای (2FA) با موفقیت انجام شد!", "success");
        await refreshDashboard(false);
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("btn-tg-disconnect").addEventListener("click", async () => {
      try {
        await api("/api/telegram/disconnect", { method: "POST" });
        toast("اتصال تلگرام موقتاً قطع شد.", "info");
        await refreshDashboard(false);
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("btn-tg-logout").addEventListener("click", async () => {
      if (!confirm("با خروج از اکانت تلگرام، نشست فعلی باطل می‌شود و برای استفاده مجدد باید دوباره لاگین کنید. ادامه می‌دهید؟")) return;
      try {
        await api("/api/telegram/logout", { method: "POST" });
        state.dialogs = [];
        renderDialogsTable();
        toast("خروج کامل از اکانت تلگرام انجام شد.", "warning");
        await refreshDashboard(false);
      } catch (err) {
        toast(err.message, "error");
      }
    });

    // Channel Creator & Inspector & Manager
    $("create-channel-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const btn = $("btn-create-channel");
      btn.disabled = true;
      try {
        const res = await api("/api/channels/create", {
          method: "POST",
          body: {
            title: $("ch-create-title").value.trim(),
            about: $("ch-create-about").value.trim(),
          },
        });
        $("ch-create-title").value = "";
        $("ch-create-about").value = "";
        toast(`کانال «${res.channel.title}» با آیدی ${res.channel.peer_id} ساخته شد!`, "success");
        await refreshDashboard(false);
      } catch (err) {
        toast(err.message, "error");
      } finally {
        btn.disabled = false;
      }
    });

    $("inspect-channel-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const btn = $("btn-inspect-channel");
      btn.disabled = true;
      try {
        const res = await api("/api/channels/inspect", {
          method: "POST",
          body: { ref: $("ch-inspect-ref").value.trim() },
        });
        const ch = res.channel;
        const box = $("inspect-result");
        clearNode(box);
        box.appendChild(
          el("div", { class: "inline-between" }, [
            el("div", {}, [
              el("div", { class: "pair-name", text: ch.title }),
              el("div", { class: "mono-muted", dir: "ltr", text: `${ch.peer_id}${ch.username ? ` • ${ch.username}` : ""} • آخرین پیام: #${ch.latest_message_id}` }),
            ]),
            el("button", {
              type: "button",
              class: "btn btn-primary btn-xs",
              text: "ساخت کلون از این سورس",
              onClick: () => {
                switchTab("pairs");
                openPairModal(null, {
                  sourceRef: ch.username || String(ch.peer_id),
                  suggestedTitle: `کلون ${ch.title}`,
                });
              },
            }),
          ])
        );
        box.classList.remove("hidden");
        toast("کانال سورس قابل دسترسی است!", "success");
      } catch (err) {
        toast(err.message, "error");
      } finally {
        btn.disabled = false;
      }
    });

    $("edit-channel-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const peerId = $("edit-ch-peer-id").value;
      try {
        await api(`/api/channels/${peerId}`, {
          method: "PUT",
          body: {
            title: $("edit-ch-title").value.trim(),
            about: $("edit-ch-about").value.trim(),
          },
        });
        $("edit-channel-modal").classList.add("hidden");
        toast("تغییرات کانال در تلگرام اعمال شد.", "success");
        await refreshDashboard(false);
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("btn-load-dialogs").addEventListener("click", () => loadDialogs(true));
    $("dialogs-search").addEventListener("input", renderDialogsTable);

    // Pair Modal & Form
    $("btn-new-pair").addEventListener("click", () => openPairModal(null));
    $("dest-mode-create").addEventListener("click", () => setDestinationMode(true));
    $("dest-mode-existing").addEventListener("click", () => setDestinationMode(false));
    $("btn-add-replace-rule").addEventListener("click", () => addReplaceRuleRow());
    document.querySelectorAll(".pick-dialog-btn").forEach((btn) => {
      btn.addEventListener("click", () => openDialogPicker(btn.dataset.target));
    });
    $("picker-search").addEventListener("input", renderPickerList);

    $("pair-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const replaceRules = [];
      document.querySelectorAll("#replace-rules-list .replace-row").forEach((row) => {
        const inputs = row.querySelectorAll("input");
        const find = inputs[0]?.value || "";
        const replace = inputs[1]?.value || "";
        if (find) replaceRules.push({ find, replace });
      });

      const editId = $("pair-id").value;
      const payload = {
        name: $("pair-name").value.trim(),
        source_ref: $("pair-source").value.trim(),
        mode: $("pair-mode").value,
        media_filter: $("pair-media-filter").value,
        start_from_id: Number($("pair-start-id").value) || 0,
        enabled: $("pair-enabled").checked,
        sync_history: $("pair-sync-history").checked,
        group_albums: $("pair-group-albums").checked,
        include_keywords: $("pair-include-kw").value.trim(),
        exclude_keywords: $("pair-exclude-kw").value.trim(),
        text_prefix: $("pair-prefix").value,
        text_suffix: $("pair-suffix").value,
        replace_rules: replaceRules,
      };

      if (!editId && state.createDestMode) {
        payload.create_destination_channel = true;
        payload.new_channel_title = $("pair-new-ch-title").value.trim();
        payload.new_channel_about = $("pair-new-ch-about").value.trim();
      } else {
        payload.create_destination_channel = false;
        payload.destination_ref = $("pair-dest").value.trim();
      }

      const btn = $("pair-submit-btn");
      btn.disabled = true;
      try {
        if (editId) {
          await api(`/api/pairs/${editId}`, { method: "PUT", body: payload });
          toast("قانون کلون بروزرسانی شد.", "success");
        } else {
          const res = await api("/api/pairs", { method: "POST", body: payload });
          if (res.created_channel) {
            toast(`کانال «${res.created_channel.title}» ساخته شد و ترکینگ ۲۴/۷ شروع شد!`, "success");
          } else {
            toast("کلون جدید اضافه شد و ترکینگ فعال است.", "success");
          }
        }
        $("pair-modal").classList.add("hidden");
        await refreshDashboard(false);
      } catch (err) {
        toast(err.message, "error");
      } finally {
        btn.disabled = false;
      }
    });

    // Cursor Modal
    $("cursor-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const pairId = $("cursor-pair-id").value;
      try {
        await api(`/api/pairs/${pairId}/reset-cursor`, {
          method: "POST",
          body: {
            last_message_id: Number($("cursor-last-id").value) || 0,
            clear_history: $("cursor-clear-history").checked,
          },
        });
        $("cursor-modal").classList.add("hidden");
        toast("نشانگر با موفقیت تنظیم شد.", "success");
        await refreshDashboard(false);
      } catch (err) {
        toast(err.message, "error");
      }
    });

    // Modal closing
    document.querySelectorAll(".modal-close").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = $(btn.dataset.close);
        if (target) target.classList.add("hidden");
      });
    });
    document.querySelectorAll(".modal-overlay").forEach((overlay) => {
      overlay.addEventListener("click", (ev) => {
        if (ev.target === overlay) overlay.classList.add("hidden");
      });
    });

    // Message filters & pagination
    $("btn-msg-search").addEventListener("click", () => loadMessages(1));
    $("msg-filter-pair").addEventListener("change", () => loadMessages(1));
    $("msg-filter-status").addEventListener("change", () => loadMessages(1));
    $("msg-filter-search").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") loadMessages(1);
    });
    $("msg-prev").addEventListener("click", () => {
      if (state.messagesPage > 1) loadMessages(state.messagesPage - 1);
    });
    $("msg-next").addEventListener("click", () => {
      if (state.messagesPage < state.messagesTotalPages) loadMessages(state.messagesPage + 1);
    });

    // Logs controls
    $("log-level-filter").addEventListener("change", renderLogs);
    $("log-search").addEventListener("input", renderLogs);
    $("btn-log-autoscroll").addEventListener("click", () => {
      state.logAutoScroll = !state.logAutoScroll;
      $("btn-log-autoscroll").textContent = `اسکرول خودکار: ${state.logAutoScroll ? "روشن" : "خاموش"}`;
    });
    $("btn-log-clear").addEventListener("click", async () => {
      try {
        await api("/api/logs", { method: "DELETE" });
        state.logs = [];
        renderLogs();
        toast("بافر لاگ پاک شد.", "info");
      } catch (err) {
        toast(err.message, "error");
      }
    });
    $("btn-log-download").addEventListener("click", () => {
      const content = state.logs
        .map((e) => `${new Date((e.timestamp || 0) * 1000).toISOString()} | ${e.level} | ${e.logger} | ${e.message}`)
        .join("\n");
      const blob = new Blob([content], { type: "text/plain;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = el("a", { href: url, download: `mirror-logs-${Date.now()}.txt` });
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    });

    // Settings Form
    $("settings-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      try {
        const res = await api("/api/settings", {
          method: "PUT",
          body: {
            min_interval_seconds: Number($("set-min-interval").value),
            max_messages_per_minute: Number($("set-max-per-min").value),
            track_interval_seconds: Number($("set-track-interval").value),
            log_level: $("set-log-level").value,
            auto_start_mirror: $("set-auto-start").checked,
          },
        });
        fillRuntimeSettingsForm(res.settings);
        toast("تنظیمات ذخیره و بلافاصله اعمال شد.", "success");
        await refreshDashboard(false);
      } catch (err) {
        toast(err.message, "error");
      }
    });

    // Credentials Form
    $("credentials-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const newUsername = $("cred-new-user").value.trim() || null;
      const newPassword = $("cred-new-pw").value || null;
      if (!newUsername && !newPassword) {
        toast("نام کاربری جدید یا رمز عبور جدید را وارد کنید.", "warning");
        return;
      }
      try {
        const res = await api("/api/auth/credentials", {
          method: "POST",
          body: {
            current_password: $("cred-current-pw").value,
            new_username: newUsername,
            new_password: newPassword,
            revoke_other_sessions: $("cred-revoke-others").checked,
          },
        });
        state.user = res.user;
        state.csrfToken = res.csrf_token;
        $("user-name").textContent = res.user.username;
        $("user-avatar").textContent = (res.user.username || "A").charAt(0).toUpperCase();
        $("cred-current-pw").value = "";
        $("cred-new-user").value = "";
        $("cred-new-pw").value = "";
        toast("اطلاعات ورود با موفقیت بروزرسانی شد.", "success");
        await loadSessions();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("btn-revoke-others").addEventListener("click", async () => {
      try {
        const res = await api("/api/auth/sessions/revoke-others", { method: "POST" });
        toast(`${res.revoked} نشست دیگر لغو شد.`, "success");
        await loadSessions();
      } catch (err) {
        toast(err.message, "error");
      }
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    initTheme();
    bindEvents();
    bootstrapAuth();
  });
})();
