/**
 * QwenPaw Connect WorkBuddy — native Console frontend extension.
 *
 * Ports the two DSH-side surfaces that QwenPaw can express through its public
 * plugin frontend API:
 *   - a sidebar/settings page (menu entry + overview / account switch / settings)
 *   - a credits capsule inside the composer prefix and the sidebar footer
 *
 * The bundle is intentionally plain ES module JavaScript using the host's
 * shared React (`window.QwenPaw.host.React`) — no React/antd imports are
 * bundled and no build step is required.
 */

(function () {
  const host = window.QwenPaw && window.QwenPaw.host;
  const api = window.QwenPaw;
  if (!host || !host.React || !api) {
    return;
  }

  const pluginId = "qwenpaw-connect-workbuddy";
  const React = host.React;
  const h = React.createElement;
  const { useState, useEffect, useCallback } = React;
  const REGIONS = ["cn", "global"];

  // ---------------------------------------------------------------- texts

  const TEXTS = {
    zh: {
      title: "WorkBuddy",
      subtitle: "账号、积分与模型目录（移植自 dsh-connect-workbuddy）",
      refresh: "刷新积分",
      refreshing: "刷新中…",
      openPanel: "打开本地设置面板",
      panelNote: "本地设置面板 URL 带访问令牌，请勿外传。",
      cn: "国内版",
      global: "国际版",
      notLoggedIn: "未登录",
      noLoginHint:
        "未找到登录凭据。请在 WorkBuddy 桌面端登录，或在本地设置面板 / 插件配置里添加账号。",
      accountsCount: (n) => `${n} 个账号`,
      currentAccount: "当前账号",
      switchAccount: "切换账号",
      auto: "自动选择",
      credits: "剩余积分",
      loading: "加载中…",
      queryFailed: "查询失败",
      expiry: "最近到期",
      expiringSoon: (n) => `3 天内到期 ${n}`,
      enterprise: "企业积分",
      settings: "设置",
      poolEnabled: "启用账号池（请求失败时自动切换同区账号）",
      autoCheckin: "启动时自动签到",
      saveSettings: "保存设置",
      saving: "保存中…",
      saved: "已保存",
      failed: "操作失败",
      settingsNote:
        "保存到插件数据目录 settings.json，并立即覆盖 QwenPaw 插件配置中的同名字段。",
      status: "状态",
      panel: "设置面板",
      shim: "本地 Shim",
      running: "运行中",
      stopped: "未运行",
      updated: "数据时间",
      offline: "WorkBuddy 未连接",
      loadingShort: "WorkBuddy 加载中…",
      clickToRefresh: "点击刷新积分（只读）",
      accountNotFound: "未找到该区域登录凭据",
    },
    en: {
      title: "WorkBuddy",
      subtitle: "Accounts, credits and model catalog (ported from dsh-connect-workbuddy)",
      refresh: "Refresh credits",
      refreshing: "Refreshing…",
      openPanel: "Open local settings panel",
      panelNote: "The local panel URL carries an access token — do not share it.",
      cn: "China",
      global: "Global",
      notLoggedIn: "Not signed in",
      noLoginHint:
        "No credentials found. Sign in via the WorkBuddy desktop app, or add an account in the local panel / plugin config.",
      accountsCount: (n) => `${n} account(s)`,
      currentAccount: "Current account",
      switchAccount: "Switch account",
      auto: "Automatic",
      credits: "Credits left",
      loading: "Loading…",
      queryFailed: "Query failed",
      expiry: "Nearest expiry",
      expiringSoon: (n) => `${n} expiring within 3 days`,
      enterprise: "Enterprise credits",
      settings: "Settings",
      poolEnabled: "Enable account pool (rotate accounts on retryable failures)",
      autoCheckin: "Automatic daily check-in on startup",
      saveSettings: "Save settings",
      saving: "Saving…",
      saved: "Saved",
      failed: "Action failed",
      settingsNote:
        "Saved to the plugin data directory and overrides same-named plugin config fields immediately.",
      status: "Status",
      panel: "Settings panel",
      shim: "Local shim",
      running: "running",
      stopped: "stopped",
      updated: "Snapshot time",
      offline: "WorkBuddy unavailable",
      loadingShort: "Loading WorkBuddy…",
      clickToRefresh: "Click to refresh credits (read-only)",
      accountNotFound: "No credentials found for this region",
    },
  };

  function textFor(locale) {
    const raw = String(locale || "zh").toLowerCase();
    return raw.startsWith("zh") ? TEXTS.zh : TEXTS.en;
  }

  function useText() {
    let locale = "zh";
    try {
      if (typeof host.useLocale === "function") {
        locale = host.useLocale();
      } else if (typeof document !== "undefined") {
        locale = document.documentElement.lang || "zh";
      }
    } catch (error) {
      /* fall back to Chinese */
    }
    return textFor(locale);
  }

  // --------------------------------------------------------------- store

  const store = {
    data: null,
    error: null,
    loading: false,
    inflight: null,
    listeners: new Set(),
  };
  let requestSeq = 0;

  function emit() {
    for (const listener of Array.from(store.listeners)) {
      try {
        listener();
      } catch (error) {
        console.warn("[qwenpaw-connect-workbuddy] listener failed:", error);
      }
    }
  }

  async function fetchSummary(force) {
    if (typeof host.fetch !== "function") {
      store.error = "host.fetch unavailable";
      emit();
      return;
    }
    if (store.inflight && !force) {
      return store.inflight;
    }
    const seq = ++requestSeq;
    store.loading = true;
    emit();
    const work = (async () => {
      try {
        const url = "/api/workbuddy/summary" + (force ? "?refresh=1" : "");
        const response = await host.fetch(url, { method: "GET" });
        if (!response.ok) {
          throw new Error("HTTP " + response.status);
        }
        const payload = await response.json();
        if (seq === requestSeq) {
          store.data = payload;
          store.error = null;
        }
      } catch (error) {
        if (seq === requestSeq) {
          store.error = error && error.message ? error.message : String(error);
        }
      } finally {
        if (seq === requestSeq) {
          store.loading = false;
          store.inflight = null;
          emit();
        }
      }
    })();
    store.inflight = work;
    return work;
  }

  function useSummary() {
    const [, setTick] = useState(0);
    useEffect(() => {
      const onChange = () => setTick((value) => value + 1);
      store.listeners.add(onChange);
      if (!store.data && !store.inflight) {
        fetchSummary(false);
      }
      const timer = window.setInterval(() => {
        if (document.visibilityState !== "hidden") {
          fetchSummary(false);
        }
      }, 300000);
      return () => {
        store.listeners.delete(onChange);
        window.clearInterval(timer);
      };
    }, []);
    return store;
  }

  // -------------------------------------------------------------- helpers

  function formatNumber(value) {
    const number = Number(value);
    if (!Number.isFinite(number)) {
      return null;
    }
    return number.toLocaleString(undefined, {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
  }

  function formatTime(ms) {
    if (!ms) {
      return "—";
    }
    const date = new Date(ms);
    return Number.isNaN(date.getTime()) ? "—" : date.toLocaleString();
  }

  function regionName(region, t) {
    return region === "cn" ? t.cn : t.global;
  }

  function errorMessage(error) {
    return error && error.message ? error.message : String(error);
  }

  // --------------------------------------------------------------- styles

  const css = {
    capsule: {
      display: "inline-flex",
      alignItems: "center",
      gap: "6px",
      padding: "2px 10px",
      margin: "0 2px",
      border: "1px solid var(--app-border, rgba(128,128,128,0.28))",
      borderRadius: "999px",
      background: "var(--app-surface, transparent)",
      color: "var(--app-text-secondary, inherit)",
      font: "inherit",
      fontSize: "12px",
      lineHeight: "20px",
      cursor: "pointer",
      whiteSpace: "nowrap",
      maxWidth: "100%",
      overflow: "hidden",
      textOverflow: "ellipsis",
    },
    sidebarCapsule: {
      display: "flex",
      flexDirection: "column",
      alignItems: "stretch",
      gap: "4px",
      width: "calc(100% - 16px)",
      margin: "6px 8px",
      padding: "8px 10px",
      border: "1px solid var(--app-border, rgba(128,128,128,0.28))",
      borderRadius: "10px",
      background: "var(--app-surface, transparent)",
      color: "var(--app-text-secondary, inherit)",
      font: "inherit",
      fontSize: "12px",
      lineHeight: "18px",
      cursor: "pointer",
      textAlign: "left",
    },
    capsuleTitle: {
      fontWeight: 600,
      color: "var(--app-text, inherit)",
    },
    capsuleRow: {
      display: "flex",
      alignItems: "center",
      justifyContent: "space-between",
      gap: "8px",
    },
    page: {
      maxWidth: "980px",
      margin: "0 auto",
      padding: "20px 24px 48px",
      color: "var(--app-text, inherit)",
    },
    pageHeader: {
      display: "flex",
      alignItems: "center",
      justifyContent: "space-between",
      gap: "12px",
      flexWrap: "wrap",
      marginBottom: "16px",
    },
    pageTitle: {
      margin: 0,
      fontSize: "20px",
      fontWeight: 600,
      display: "flex",
      alignItems: "center",
      gap: "8px",
    },
    muted: {
      color: "var(--app-text-secondary, #8c8c8c)",
      fontSize: "12px",
    },
    card: {
      border: "1px solid var(--app-border, rgba(128,128,128,0.25))",
      borderRadius: "10px",
      padding: "16px",
      marginBottom: "16px",
      background: "var(--app-surface, transparent)",
    },
    cardTitle: {
      fontWeight: 600,
      marginBottom: "10px",
      fontSize: "14px",
    },
    regionGrid: {
      display: "grid",
      gridTemplateColumns: "repeat(auto-fit, minmax(300px, 1fr))",
      gap: "16px",
    },
    regionHeader: {
      display: "flex",
      alignItems: "center",
      justifyContent: "space-between",
      marginBottom: "10px",
    },
    regionRow: {
      display: "flex",
      alignItems: "center",
      justifyContent: "space-between",
      gap: "12px",
      marginTop: "6px",
    },
    label: {
      color: "var(--app-text-secondary, #8c8c8c)",
      fontSize: "12px",
      whiteSpace: "nowrap",
    },
    value: {
      fontSize: "13px",
      textAlign: "right",
      overflow: "hidden",
      textOverflow: "ellipsis",
      whiteSpace: "nowrap",
      maxWidth: "260px",
    },
    creditValue: {
      fontSize: "16px",
      fontWeight: 600,
    },
    pill: {
      display: "inline-block",
      padding: "1px 8px",
      borderRadius: "999px",
      border: "1px solid var(--app-border, rgba(128,128,128,0.28))",
      fontSize: "11px",
      color: "var(--app-text-secondary, #8c8c8c)",
      whiteSpace: "nowrap",
    },
    button: {
      border: "1px solid var(--app-border, rgba(128,128,128,0.3))",
      borderRadius: "6px",
      background: "var(--app-surface, transparent)",
      color: "var(--app-text, inherit)",
      padding: "5px 12px",
      fontSize: "12px",
      cursor: "pointer",
    },
    buttonPrimary: {
      border: "1px solid var(--app-accent, #1677ff)",
      borderRadius: "6px",
      background: "var(--app-accent, #1677ff)",
      color: "#fff",
      padding: "5px 12px",
      fontSize: "12px",
      cursor: "pointer",
    },
    select: {
      border: "1px solid var(--app-border, rgba(128,128,128,0.3))",
      borderRadius: "6px",
      background: "var(--app-surface, transparent)",
      color: "var(--app-text, inherit)",
      padding: "4px 8px",
      fontSize: "12px",
      maxWidth: "260px",
    },
    checkRow: {
      display: "flex",
      alignItems: "center",
      gap: "8px",
      marginBottom: "8px",
      fontSize: "13px",
    },
    row: {
      display: "flex",
      alignItems: "center",
      gap: "10px",
      flexWrap: "wrap",
      marginTop: "10px",
    },
    notice: {
      fontSize: "12px",
      color: "var(--app-text-secondary, #8c8c8c)",
      margin: "4px 0 12px",
      minHeight: "18px",
    },
    code: {
      fontSize: "11px",
      wordBreak: "break-all",
    },
  };

  // -------------------------------------------------------------- capsule

  function CreditsCapsule({ variant }) {
    const summary = useSummary();
    const t = useText();
    const data = summary.data;
    const sidebar = variant === "sidebar";

    if (!data) {
      if (!sidebar) {
        return null;
      }
      if (summary.error) {
        return h(
          "div",
          { style: css.sidebarCapsule, title: summary.error },
          h("span", { style: css.capsuleTitle }, "💳 " + t.title),
          h("span", null, t.offline)
        );
      }
      return h(
        "div",
        { style: css.sidebarCapsule },
        h("span", { style: css.capsuleTitle }, "💳 " + t.title),
        h("span", null, t.loadingShort)
      );
    }

    const regions = data.regions || {};
    const parts = [];
    for (const region of REGIONS) {
      const info = regions[region];
      if (!info || !info.logged_in) {
        continue;
      }
      const total = info.credits ? formatNumber(info.credits.total) : null;
      parts.push({
        region,
        label: regionName(region, t),
        total,
        info,
        error: info.error,
      });
    }
    if (parts.length === 0) {
      return null;
    }

    const tooltipLines = [t.clickToRefresh];
    for (const part of parts) {
      const account = part.info.selected;
      const accountText = account
        ? `${account.label || account.account_id} (${String(account.account_id || "").slice(0, 8)}…)`
        : "";
      const valueText =
        part.total !== null
          ? `${part.total}`
          : part.error || t.queryFailed;
      tooltipLines.push(
        `${part.label}: ${valueText}${accountText ? " · " + accountText : ""}`
      );
      if (part.info.credits && part.info.credits.nearest_expiry_ms) {
        tooltipLines.push(
          `  ${t.expiry}: ${formatTime(part.info.credits.nearest_expiry_ms)}`
        );
      }
    }
    if (data.time) {
      tooltipLines.push(`  ${t.updated}: ${formatTime(data.time)}`);
    }
    const tooltip = tooltipLines.join("\n");
    const onRefresh = (event) => {
      if (event) {
        event.preventDefault();
        event.stopPropagation();
      }
      fetchSummary(true);
    };

    if (sidebar) {
      return h(
        "button",
        {
          type: "button",
          style: css.sidebarCapsule,
          title: tooltip,
          onClick: onRefresh,
        },
        h(
          "span",
          {
            style: {
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: "8px",
            },
          },
          h("span", { style: css.capsuleTitle }, "💳 " + t.title),
          h("span", null, summary.loading ? "…" : "↻")
        ),
        ...parts.map((part) =>
          h(
            "span",
            { key: part.region, style: css.capsuleRow },
            h("span", null, part.label),
            h(
              "span",
              { style: { color: "var(--app-text, inherit)", fontWeight: 500 } },
              part.total !== null ? part.total : "—"
            )
          )
        )
      );
    }

    return h(
      "button",
      {
        type: "button",
        style: css.capsule,
        title: tooltip,
        onClick: onRefresh,
      },
      h("span", null, "💳"),
      h("span", { style: css.capsuleTitle }, "WorkBuddy"),
      ...parts.map((part) =>
        h(
          "span",
          { key: part.region, style: { marginLeft: "2px" } },
          `${part.label} ${part.total !== null ? part.total : "—"}`
        )
      ),
      h("span", { style: { opacity: summary.loading ? 0.45 : 0.75 } }, "↻")
    );
  }

  // ----------------------------------------------------------------- page

  function Card({ title, children }) {
    return h(
      "section",
      { style: css.card },
      title ? h("div", { style: css.cardTitle }, title) : null,
      children
    );
  }

  function WorkBuddyPage() {
    const summary = useSummary();
    const t = useText();
    const data = summary.data;
    const [accounts, setAccounts] = useState({ cn: [], global: [] });
    const [busy, setBusy] = useState(null);
    const [notice, setNotice] = useState("");
    const [settings, setSettings] = useState(null);

    const loadAccounts = useCallback(async () => {
      const next = { cn: [], global: [] };
      for (const region of REGIONS) {
        try {
          const response = await host.fetch(
            "/api/workbuddy/accounts?region=" + encodeURIComponent(region)
          );
          if (response.ok) {
            const payload = await response.json();
            next[region] = Array.isArray(payload.accounts) ? payload.accounts : [];
          }
        } catch (error) {
          next[region] = [];
        }
      }
      setAccounts(next);
    }, []);

    useEffect(() => {
      loadAccounts();
    }, [loadAccounts]);

    useEffect(() => {
      if (!data) {
        return;
      }
      setSettings((current) => {
        if (current) {
          return current;
        }
        const config = data.config || {};
        return {
          pool_enabled: !!config.pool_enabled,
          auto_checkin: !!config.auto_checkin,
        };
      });
    }, [data]);

    const refreshAll = useCallback(async () => {
      setBusy("refresh");
      setNotice(t.refreshing);
      await fetchSummary(true);
      await loadAccounts();
      setBusy(null);
      setNotice("");
    }, [loadAccounts, t]);

    const selectAccount = useCallback(
      async (region, accountId) => {
        setBusy("select:" + region);
        try {
          const response = await host.fetch("/api/workbuddy/select", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ region, account_id: accountId || "" }),
          });
          if (!response.ok) {
            const detail = await response.text();
            throw new Error("HTTP " + response.status + " " + detail);
          }
          setNotice(t.saved);
          await fetchSummary(true);
          await loadAccounts();
        } catch (error) {
          setNotice(t.failed + ": " + errorMessage(error));
        } finally {
          setBusy(null);
        }
      },
      [loadAccounts, t]
    );

    const saveSettings = useCallback(async () => {
      if (!settings) {
        return;
      }
      setBusy("settings");
      setNotice(t.saving);
      try {
        const response = await host.fetch("/api/workbuddy/settings", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(settings),
        });
        if (!response.ok) {
          const detail = await response.text();
          throw new Error("HTTP " + response.status + " " + detail);
        }
        setNotice(t.saved);
        await fetchSummary(false);
      } catch (error) {
        setNotice(t.failed + ": " + errorMessage(error));
      } finally {
        setBusy(null);
      }
    }, [settings, t]);

    const openPanel = useCallback(() => {
      const url = data && data.panel_url;
      if (!url) {
        return;
      }
      if (typeof host.openExternalLink === "function") {
        host.openExternalLink(url);
      } else {
        window.open(url, "_blank", "noopener,noreferrer");
      }
    }, [data]);

    const renderRegion = (region) => {
      const info = data && data.regions ? data.regions[region] : null;
      const list = accounts[region] || [];
      const selected = info && info.selected ? info.selected : null;
      const credits = info && info.credits ? info.credits : null;
      const loggedIn = !!(info && info.logged_in);
      const title = regionName(region, t);
      return h(
        "div",
        { key: region, style: css.card },
        h(
          "div",
          { style: css.regionHeader },
          h("strong", null, title),
          loggedIn
            ? h("span", { style: css.pill }, t.accountsCount(info.accounts || list.length))
            : h("span", { style: css.pill }, t.notLoggedIn)
        ),
        loggedIn
          ? h(
              React.Fragment,
              null,
              h(
                "div",
                { style: css.regionRow },
                h("span", { style: css.label }, t.currentAccount),
                h(
                  "span",
                  { style: css.value, title: selected ? selected.account_id : "" },
                  selected
                    ? `${selected.label || selected.account_id} (${String(
                        selected.account_id || ""
                      ).slice(0, 8)}…)`
                    : "—"
                )
              ),
              h(
                "div",
                { style: css.regionRow },
                h("span", { style: css.label }, t.credits),
                h(
                  "span",
                  { style: css.creditValue, title: t.clickToRefresh },
                  credits
                    ? formatNumber(credits.total) || credits.total_text || "—"
                    : summary.loading
                    ? t.loading
                    : info.error || t.queryFailed
                )
              ),
              credits && credits.nearest_expiry_ms
                ? h(
                    "div",
                    { style: { ...css.muted, marginTop: "2px" } },
                    `${t.expiry}: ${formatTime(credits.nearest_expiry_ms)}` +
                      (credits.expiring_soon > 0
                        ? ` · ${t.expiringSoon(
                            formatNumber(credits.expiring_soon)
                          )}`
                        : "")
                  )
                : null,
              h(
                "div",
                { style: css.regionRow },
                h("span", { style: css.label }, t.switchAccount),
                h(
                  "select",
                  {
                    style: css.select,
                    value: selected ? selected.account_id : "",
                    disabled: busy !== null || list.length === 0,
                    onChange: (event) =>
                      selectAccount(region, event.target.value),
                  },
                  h("option", { value: "" }, t.auto),
                  ...list.map((account) =>
                    h(
                      "option",
                      { key: account.account_id, value: account.account_id },
                      `${account.label || account.account_id} (${String(
                        account.account_id || ""
                      ).slice(0, 8)}…)`
                    )
                  )
                )
              )
            )
          : h(
              "div",
              { style: css.muted },
              info && info.error ? info.error : t.noLoginHint
            )
      );
    };

    const panelUrl = data && data.panel_url;
    const statusRows = [
      [t.panel, data ? (data.panel_running ? t.running : t.stopped) : "—"],
      [t.shim, data ? (data.shim_running ? t.running : t.stopped) : "—"],
      [t.updated, data && data.time ? formatTime(data.time) : "—"],
    ];

    return h(
      "div",
      { style: css.page },
      h(
        "div",
        { style: css.pageHeader },
        h(
          "div",
          null,
          h(
            "h2",
            { style: css.pageTitle },
            "💳 " + t.title,
            data && data.version
              ? h("span", { style: css.pill }, "v" + data.version)
              : null
          ),
          h("div", { style: css.muted }, t.subtitle)
        ),
        h(
          "div",
          { style: { display: "flex", gap: "8px", flexWrap: "wrap" } },
          h(
            "button",
            {
              type: "button",
              style: css.button,
              disabled: busy !== null || summary.loading,
              onClick: refreshAll,
            },
            summary.loading ? t.refreshing : t.refresh
          ),
          panelUrl
            ? h(
                "button",
                {
                  type: "button",
                  style: css.button,
                  onClick: openPanel,
                },
                t.openPanel
              )
            : null
        )
      ),
      h("div", { style: css.notice }, notice || summary.error || ""),
      h(
        "div",
        { style: css.regionGrid },
        renderRegion("cn"),
        renderRegion("global")
      ),
      h(
        Card,
        { title: t.settings },
        settings
          ? h(
              React.Fragment,
              null,
              h(
                "label",
                { style: css.checkRow },
                h("input", {
                  type: "checkbox",
                  checked: !!settings.pool_enabled,
                  onChange: (event) =>
                    setSettings({
                      ...settings,
                      pool_enabled: event.target.checked,
                    }),
                }),
                h("span", null, t.poolEnabled)
              ),
              h(
                "label",
                { style: css.checkRow },
                h("input", {
                  type: "checkbox",
                  checked: !!settings.auto_checkin,
                  onChange: (event) =>
                    setSettings({
                      ...settings,
                      auto_checkin: event.target.checked,
                    }),
                }),
                h("span", null, t.autoCheckin)
              ),
              h(
                "div",
                { style: css.row },
                h(
                  "button",
                  {
                    type: "button",
                    style: css.buttonPrimary,
                    disabled: busy !== null,
                    onClick: saveSettings,
                  },
                  busy === "settings" ? t.saving : t.saveSettings
                ),
                h("span", { style: css.muted }, t.settingsNote)
              )
            )
          : h("div", { style: css.muted }, t.loading)
      ),
      h(
        Card,
        { title: t.status },
        ...statusRows.map(([label, value]) =>
          h(
            "div",
            { key: label, style: css.regionRow },
            h("span", { style: css.label }, label),
            h("span", { style: css.value }, value)
          )
        ),
        panelUrl
          ? h(
              "div",
              { style: { ...css.muted, marginTop: "10px" } },
              t.panelNote
            )
          : null
      )
    );
  }

  // ----------------------------------------------------------- registration

  function register() {
    try {
      if (api.chat && typeof api.chat.disposeAll === "function") {
        api.chat.disposeAll(pluginId);
      }
    } catch (error) {
      console.warn("[qwenpaw-connect-workbuddy] chat disposeAll failed:", error);
    }

    try {
      if (typeof api.registerRoutes === "function") {
        api.registerRoutes(pluginId, [
          {
            path: "/workbuddy",
            label: (locale) => textFor(locale).title,
            title: (locale) =>
              String(locale || "").toLowerCase().startsWith("zh")
                ? "WorkBuddy 设置"
                : "WorkBuddy Settings",
            icon: "💳",
            priority: 20,
            component: WorkBuddyPage,
          },
        ]);
      } else if (api.route && api.menu) {
        const routeId = pluginId + ".home";
        api.route.add(pluginId, {
          id: routeId,
          path: "/workbuddy",
          component: WorkBuddyPage,
        });
        api.menu.add(pluginId, {
          id: routeId + ".menu",
          label: "WorkBuddy",
          icon: "💳",
          route: routeId,
        });
      }
    } catch (error) {
      console.warn("[qwenpaw-connect-workbuddy] route registration failed:", error);
    }

    try {
      if (api.chat && api.chat.sender && typeof api.chat.sender.addPrefix === "function") {
        api.chat.sender.addPrefix(
          pluginId,
          h(CreditsCapsule, { variant: "sender" }),
          { id: pluginId + ".credits", order: 20 }
        );
      }
    } catch (error) {
      console.warn("[qwenpaw-connect-workbuddy] sender capsule failed:", error);
    }

    try {
      if (api.slot && typeof api.slot.fill === "function") {
        api.slot.fill(
          pluginId,
          "sider.bottom",
          () => h(CreditsCapsule, { variant: "sidebar" }),
          { id: pluginId + ".sidebarCredits", order: 20 }
        );
      }
    } catch (error) {
      console.warn("[qwenpaw-connect-workbuddy] sidebar capsule failed:", error);
    }
  }

  register();
})();
