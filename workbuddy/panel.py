# -*- coding: utf-8 -*-
"""Local HTTP settings panel for WorkBuddy (loopback web service)."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from aiohttp import web

from .auth import (
    credential_for_region,
    ensure_fresh_credential,
    load_credentials,
    save_vault_credential,
)
from .models import WorkBuddyCredential, region_of
from .runtime import get_state, save_settings
from .tools import run_checkin

logger = logging.getLogger("qwenpaw.plugins.qwenpaw-connect-workbuddy")

_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 17890


def _panel_token(data_dir: Path) -> str:
    path = Path(data_dir) / "panel-token"
    try:
        token = path.read_text(encoding="utf-8").strip()
        if len(token) >= 32:
            return token
    except Exception:
        pass
    token = secrets.token_hex(24)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        import os

        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token)
    except Exception:
        pass
    return token


INDEX_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>WorkBuddy 设置面板</title>
<style>
:root{--bg:#0f1419;--card:#171e26;--line:#2a3644;--text:#e6edf3;--muted:#9aa7b4;--accent:#3b82f6;--ok:#22c55e;--warn:#f59e0b;--danger:#ef4444}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
header{padding:16px 24px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:16px;flex-wrap:wrap}
h1{font-size:18px;margin:0}main{max-width:1100px;margin:0 auto;padding:20px 24px 60px}
.tabs{display:flex;gap:8px;margin:0 0 16px}.tabs button{background:transparent;border:1px solid var(--line);color:var(--muted);padding:6px 14px;border-radius:6px;cursor:pointer}
.tabs button.active{border-color:var(--accent);color:var(--text);background:#1d2d44}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:16px}
.row{display:flex;gap:12px;align-items:center;flex-wrap:wrap}.muted{color:var(--muted)}
button.primary{background:var(--accent);border:0;color:#fff;padding:7px 14px;border-radius:6px;cursor:pointer}
button.ghost{background:transparent;border:1px solid var(--line);color:var(--text);padding:6px 12px;border-radius:6px;cursor:pointer}
button.danger{border-color:var(--danger);color:var(--danger)}
input,select,textarea{background:#0d131a;color:var(--text);border:1px solid var(--line);border-radius:6px;padding:7px 9px}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:500}.pill{display:inline-block;padding:1px 8px;border-radius:999px;font-size:12px;border:1px solid var(--line);margin-right:4px}
.ok{color:var(--ok)}.warn{color:var(--warn)}.danger{color:var(--danger)}.hidden{display:none}
code{background:#0d131a;padding:1px 5px;border-radius:4px}
</style>
</head>
<body>
<header>
  <h1>WorkBuddy 设置面板</h1>
  <span id="version" class="muted"></span>
  <span id="conn" class="pill">连接中…</span>
</header>
<main>
  <div class="tabs" id="tabs">
    <button data-tab="accounts" class="active">账号</button>
    <button data-tab="models">模型</button>
    <button data-tab="credits">积分</button>
    <button data-tab="settings">设置</button>
  </div>

  <section id="tab-accounts">
    <div class="card">
      <div class="row">
        <strong>区域</strong>
        <select id="accounts-region"><option value="cn">国内版</option><option value="global">国际版</option></select>
        <button class="ghost" id="accounts-refresh">刷新</button>
        <span id="accounts-msg" class="muted"></span>
      </div>
      <div style="overflow:auto;margin-top:12px"><table id="accounts-table"><thead><tr>
        <th>账号</th><th>账号 ID</th><th>来源</th><th>状态</th><th>有效期</th><th>操作</th>
      </tr></thead><tbody></tbody></table></div>
      <div class="row" style="margin-top:12px">
        <button class="primary" id="checkin-btn">批量签到 / 查看状态</button>
      </div>
      <div id="checkin-result" class="muted" style="white-space:pre-wrap;margin-top:8px"></div>
    </div>
    <div class="card">
      <strong>添加账号（access_token）</strong>
      <div class="row" style="margin-top:10px">
        <select id="add-region"><option value="cn">国内版</option><option value="global">国际版</option></select>
        <input id="add-token" type="password" placeholder="access_token" style="min-width:260px">
        <input id="add-refresh" type="password" placeholder="refresh_token（可选）" style="min-width:220px">
        <input id="add-uid" placeholder="uid" style="width:120px">
        <input id="add-uin" placeholder="uin" style="width:120px">
        <input id="add-nickname" placeholder="昵称（可选）" style="width:150px">
        <button class="primary" id="add-btn">添加</button>
      </div>
      <div id="add-result" class="muted" style="margin-top:8px"></div>
    </div>
  </section>

  <section id="tab-models" class="hidden">
    <div class="card">
      <div class="row">
        <strong>区域</strong>
        <select id="models-region"><option value="cn">国内版</option><option value="global">国际版</option></select>
        <button class="ghost" id="models-refresh">刷新目录</button>
        <span id="models-msg" class="muted"></span>
      </div>
      <div style="overflow:auto;margin-top:12px"><table id="models-table"><thead><tr>
        <th>模型</th><th>ID</th><th>倍率</th><th>图片</th><th>工具</th><th>推理档位</th><th>操作</th>
      </tr></thead><tbody></tbody></table></div>
    </div>
  </section>

  <section id="tab-credits" class="hidden">
    <div class="card">
      <div class="row">
        <strong>区域</strong>
        <select id="credits-region"><option value="cn">国内版</option><option value="global">国际版</option></select>
        <button class="primary" id="credits-btn">查询积分（只读）</button>
        <span id="credits-msg" class="muted"></span>
      </div>
      <div style="overflow:auto;margin-top:12px"><table id="credits-table"><thead><tr>
        <th>账号</th><th>剩余积分</th><th>最近到期</th><th>备注</th>
      </tr></thead><tbody></tbody></table></div>
    </div>
  </section>

  <section id="tab-settings" class="hidden">
    <div class="card">
      <div class="row"><label><input type="checkbox" id="set-pool"> 启用账号池（失败自动换号）</label></div>
      <div class="row" style="margin-top:8px"><label><input type="checkbox" id="set-auto-checkin"> 启动时自动签到</label></div>
      <div class="row" style="margin-top:12px">
        <strong>国内版账号</strong>
        <select id="set-account-cn"><option value="">自动选择</option></select>
      </div>
      <div class="row" style="margin-top:8px">
        <strong>国际版账号</strong>
        <select id="set-account-global"><option value="">自动选择</option></select>
      </div>
      <div class="row" style="margin-top:14px">
        <button class="primary" id="settings-save">保存设置</button>
        <span id="settings-msg" class="muted"></span>
      </div>
      <p class="muted" style="margin-top:14px">设置保存在插件数据目录的 <code>settings.json</code>，会覆盖 QwenPaw 插件配置中的同名字段；修改账号选择后新的请求立即生效。</p>
    </div>
    <div class="card">
      <strong>状态信息</strong>
      <pre id="status-json" class="muted" style="white-space:pre-wrap;margin-top:8px"></pre>
    </div>
  </section>
</main>
<script>
const TOKEN = new URLSearchParams(location.search).get("token") || "";
async function api(path, options={}) {
  const headers = Object.assign({"X-WorkBuddy-Panel-Token": TOKEN}, options.headers || {});
  if (options.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
  const res = await fetch(path, Object.assign({}, options, {headers}));
  const text = await res.text();
  let data = null; try { data = JSON.parse(text); } catch(e) { data = {error:text}; }
  if (!res.ok) throw new Error((data && (data.error || data.message)) || ("HTTP " + res.status));
  return data;
}
function el(id){ return document.getElementById(id); }
function cell(text, cls){ const td=document.createElement("td"); if(cls) td.className=cls; td.textContent=text==null?"":String(text); return td; }
function clear(tbody){ while(tbody.firstChild) tbody.removeChild(tbody.firstChild); }
function fmtTime(ms){ if(!ms) return "—"; const d=new Date(ms); return isNaN(d) ? "—" : d.toLocaleString(); }

document.querySelectorAll("#tabs button").forEach(btn => btn.addEventListener("click", () => {
  document.querySelectorAll("#tabs button").forEach(b=>b.classList.toggle("active", b===btn));
  ["accounts","models","credits","settings"].forEach(t => el("tab-"+t).classList.toggle("hidden", t!==btn.dataset.tab));
  if(btn.dataset.tab==="settings") loadSettings();
}));

async function loadAccounts(){
  const region = el("accounts-region").value;
  el("accounts-msg").textContent = "加载中…";
  try {
    const data = await api("/api/accounts?region=" + encodeURIComponent(region));
    const tbody = el("accounts-table").querySelector("tbody"); clear(tbody);
    (data.accounts||[]).forEach(acc => {
      const tr = document.createElement("tr");
      tr.appendChild(cell(acc.label));
      tr.appendChild(cell(acc.account_id));
      tr.appendChild(cell(acc.source + (acc.live ? " / live" : "")));
      tr.appendChild(cell(acc.selected ? "当前使用" : (acc.enterprise ? "企业版" : "可用"), acc.selected ? "ok" : ""));
      tr.appendChild(cell(fmtTime(acc.expires_at_ms)));
      const td = document.createElement("td");
      const btn = document.createElement("button");
      btn.className = "ghost"; btn.textContent = acc.selected ? "已选择" : "设为当前";
      btn.disabled = !!acc.selected;
      btn.addEventListener("click", async () => {
        try { await api("/api/select", {method:"POST", body: JSON.stringify({region, account_id: acc.account_id})}); loadAccounts(); }
        catch(e){ el("accounts-msg").textContent = e.message; }
      });
      td.appendChild(btn); tr.appendChild(td); tbody.appendChild(tr);
    });
    if(!(data.accounts||[]).length) { const tr=document.createElement("tr"); const td=cell("未发现该区域账号"); td.colSpan=6; tr.appendChild(td); tbody.appendChild(tr); }
    el("accounts-msg").textContent = "当前账号：" + (data.selected_account_id || "自动");
  } catch(e) { el("accounts-msg").textContent = "加载失败：" + e.message; }
}

el("accounts-region").addEventListener("change", loadAccounts);
el("accounts-refresh").addEventListener("click", loadAccounts);
el("checkin-btn").addEventListener("click", async () => {
  const region = el("accounts-region").value;
  el("checkin-result").textContent = "执行中…";
  try { const data = await api("/api/checkin", {method:"POST", body: JSON.stringify({region})}); el("checkin-result").textContent = data.message || ""; }
  catch(e){ el("checkin-result").textContent = "失败：" + e.message; }
});
el("add-btn").addEventListener("click", async () => {
  const payload = {region: el("add-region").value, access_token: el("add-token").value.trim(),
    refresh_token: el("add-refresh").value.trim(), uid: el("add-uid").value.trim(),
    uin: el("add-uin").value.trim(), nickname: el("add-nickname").value.trim()};
  if(!payload.access_token){ el("add-result").textContent = "请填写 access_token"; return; }
  try { const data = await api("/api/accounts/add", {method:"POST", body: JSON.stringify(payload)});
    el("add-result").textContent = "已添加：" + (data.label || data.account_id || "ok");
    el("add-token").value = ""; el("add-refresh").value = ""; loadAccounts();
  } catch(e){ el("add-result").textContent = "失败：" + e.message; }
});

async function loadModels(force){
  const region = el("models-region").value;
  el("models-msg").textContent = "加载中…";
  try {
    const data = await api("/api/models?region=" + encodeURIComponent(region) + (force ? "&refresh=1" : ""));
    const tbody = el("models-table").querySelector("tbody"); clear(tbody);
    (data.models||[]).forEach(m => {
      const tr = document.createElement("tr");
      tr.appendChild(cell(m.name));
      tr.appendChild(cell(m.id));
      tr.appendChild(cell(m.credit_multiplier == null ? "—" : "x" + Number(m.credit_multiplier).toFixed(2)));
      tr.appendChild(cell(m.supports_image ? "是" : "否"));
      tr.appendChild(cell(m.supports_tool_call === false ? "否" : "是"));
      tr.appendChild(cell(m.reasoning && m.reasoning.supported_efforts ? m.reasoning.supported_efforts.join("/") : "—"));
      const td = document.createElement("td");
      const btn = document.createElement("button");
      btn.className = "ghost"; btn.textContent = "测试";
      btn.addEventListener("click", async () => {
        btn.disabled = true; el("models-msg").textContent = "正在探测 " + m.id + "（约 25k 输入，会扣少量积分）…";
        try {
          const result = await api("/api/probe", {method:"POST", body: JSON.stringify({region, model: m.id})});
          el("models-msg").textContent = m.id + "：" + result.outcome + (result.message ? " - " + result.message : "") + (result.reset_at_ms ? "（恢复时间 " + fmtTime(result.reset_at_ms) + "）" : "");
        } catch(e) { el("models-msg").textContent = "探测失败：" + e.message; }
        btn.disabled = false;
      });
      td.appendChild(btn); tr.appendChild(td); tbody.appendChild(tr);
    });
    el("models-msg").textContent = "共 " + (data.models||[]).length + " 个模型";
  } catch(e) { el("models-msg").textContent = "加载失败：" + e.message; }
}
el("models-region").addEventListener("change", ()=>loadModels(false));
el("models-refresh").addEventListener("click", ()=>loadModels(true));

el("credits-btn").addEventListener("click", async () => {
  const region = el("credits-region").value;
  el("credits-msg").textContent = "查询中…";
  try {
    const data = await api("/api/credits?region=" + encodeURIComponent(region));
    const tbody = el("credits-table").querySelector("tbody"); clear(tbody);
    (data.accounts||[]).forEach(row => {
      const tr = document.createElement("tr");
      tr.appendChild(cell(row.label + " (" + row.account_id + ")"));
      tr.appendChild(cell(row.total == null ? "—" : Number(row.total).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2})));
      tr.appendChild(cell(fmtTime(row.nearest_expiry_ms)));
      tr.appendChild(cell(row.error || (row.enterprise ? "企业积分" : "")));
      tbody.appendChild(tr);
    });
    el("credits-msg").textContent = "查询完成";
  } catch(e) { el("credits-msg").textContent = "查询失败：" + e.message; }
});

async function loadSettings(){
  try {
    const data = await api("/api/settings");
    el("set-pool").checked = !!data.pool_enabled;
    el("set-auto-checkin").checked = !!data.auto_checkin;
    const fill = (select, accounts) => {
      const current = select.value;
      while(select.firstChild) select.removeChild(select.firstChild);
      const auto = document.createElement("option"); auto.value=""; auto.textContent="自动选择"; select.appendChild(auto);
      accounts.forEach(a => { const opt=document.createElement("option"); opt.value=a.account_id; opt.textContent=a.label + " (" + a.account_id + ")"; select.appendChild(opt); });
      select.value = current;
    };
    fill(el("set-account-cn"), data.accounts_cn || []);
    fill(el("set-account-global"), data.accounts_global || []);
    el("set-account-cn").value = data.account_id || "";
    el("set-account-global").value = data.global_account_id || "";
    const status = await api("/api/status");
    el("status-json").textContent = JSON.stringify(status, null, 2);
  } catch(e) { el("settings-msg").textContent = "加载设置失败：" + e.message; }
}
el("settings-save").addEventListener("click", async () => {
  const payload = {
    pool_enabled: el("set-pool").checked,
    auto_checkin: el("set-auto-checkin").checked,
    account_id: el("set-account-cn").value || null,
    global_account_id: el("set-account-global").value || null,
  };
  try { await api("/api/settings", {method:"POST", body: JSON.stringify(payload)}); el("settings-msg").textContent = "已保存"; }
  catch(e){ el("settings-msg").textContent = "保存失败：" + e.message; }
});

async function init(){
  try { const s = await api("/api/status"); el("version").textContent = "v" + (s.version || ""); el("conn").textContent = "已连接"; el("conn").className = "pill ok"; }
  catch(e) { el("conn").textContent = "连接失败"; el("conn").className = "pill danger"; }
  loadAccounts(); loadModels(false);
}
init();
</script>
</body>
</html>
"""


class WorkBuddyPanelServer:
    """Runs the local settings web service in a dedicated daemon thread."""

    def __init__(self, plugin_id: str = "qwenpaw-connect-workbuddy"):
        self.plugin_id = plugin_id
        self.host = _DEFAULT_HOST
        self.port: Optional[int] = None
        self.token = ""
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._ready = threading.Event()
        self._error: Optional[BaseException] = None
        self._started = False

    def start(self) -> None:
        if self._started and self.port:
            return
        state = get_state()
        self.token = _panel_token(state.data_dir)
        configured_host = state.config.get("panel_host")
        self.host = configured_host.strip() if isinstance(configured_host, str) and configured_host.strip() else _DEFAULT_HOST
        configured_port = state.config.get("panel_port")
        try:
            desired_port = int(configured_port) if configured_port is not None else _DEFAULT_PORT
        except (TypeError, ValueError):
            desired_port = _DEFAULT_PORT
        self._ready.clear()
        self._error = None
        self._thread = threading.Thread(
            target=self._thread_main,
            args=(desired_port,),
            name=f"{self.plugin_id}-panel",
            daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(10.0):
            raise RuntimeError("WorkBuddy settings panel did not start in time")
        if self._error is not None:
            raise self._error
        self._started = True

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        loop = self._loop
        event = self._stop_event
        if loop is not None and event is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self._thread = None
        self._loop = None
        self.port = None

    def panel_url(self) -> str:
        if not self.port:
            return ""
        host = "127.0.0.1" if self.host in ("0.0.0.0", "::") else self.host
        return f"http://{host}:{self.port}/?token={quote(self.token, safe='')}"

    def _thread_main(self, desired_port: int) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._serve(desired_port))
        except BaseException as exc:  # pragma: no cover - defensive
            self._error = exc
            self._ready.set()
        finally:
            try:
                loop.close()
            except Exception:
                pass

    async def _serve(self, desired_port: int) -> None:
        app = web.Application(middlewares=[self._auth_middleware])
        app.router.add_get("/healthz", self._health)
        app.router.add_get("/", self._index)
        app.router.add_get("/api/status", self._status)
        app.router.add_get("/api/accounts", self._accounts)
        app.router.add_get("/api/models", self._models)
        app.router.add_get("/api/credits", self._credits)
        app.router.add_get("/api/settings", self._get_settings)
        app.router.add_post("/api/select", self._select)
        app.router.add_post("/api/settings", self._set_settings)
        app.router.add_post("/api/checkin", self._checkin)
        app.router.add_post("/api/accounts/add", self._add_account)
        app.router.add_post("/api/probe", self._probe)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = None
        last_error: Optional[BaseException] = None
        for port in ([desired_port, 0] if desired_port else [0]):
            try:
                site = web.TCPSite(runner, self.host, port)
                await site.start()
                break
            except Exception as exc:
                last_error = exc
                site = None
        if site is None:
            await runner.cleanup()
            raise RuntimeError(f"WorkBuddy settings panel failed to bind: {last_error}")
        server = getattr(site, "_server", None)
        sockets = getattr(server, "sockets", None) or []
        if not sockets:
            await runner.cleanup()
            raise RuntimeError("WorkBuddy settings panel could not determine listening port")
        self.port = int(sockets[0].getsockname()[1])
        self._stop_event = asyncio.Event()
        self._ready.set()
        try:
            await self._stop_event.wait()
        finally:
            await runner.cleanup()

    @web.middleware
    async def _auth_middleware(self, request: web.Request, handler):
        if request.path == "/healthz":
            return await handler(request)
        presented = request.headers.get("X-WorkBuddy-Panel-Token") or request.query.get("token") or ""
        if not presented or not secrets.compare_digest(presented, self.token):
            return web.json_response({"error": "unauthorized: missing or invalid panel token"}, status=401)
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except Exception as exc:
            logger.warning("workbuddy panel handler failed: %s", exc)
            return web.json_response({"error": str(exc)}, status=500)

    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def _index(self, request: web.Request) -> web.Response:
        return web.Response(text=INDEX_HTML, content_type="text/html", charset="utf-8")

    async def _status(self, request: web.Request) -> web.Response:
        from . import __version__

        state = get_state()
        regions = {}
        for region in ("cn", "global"):
            try:
                selected, all_credentials = credential_for_region(
                    region, state.data_dir, state.config
                )
                regions[region] = {
                    "accounts": len(all_credentials),
                    "selected_account_id": selected.account_id if selected else None,
                    "selected_label": selected.label if selected else None,
                }
            except Exception as exc:
                regions[region] = {"accounts": 0, "error": str(exc)}
        return web.json_response(
            {
                "version": __version__,
                "plugin_id": state.plugin_id,
                "data_dir": str(state.data_dir),
                "regions": regions,
                "shim_running": state.shim is not None and bool(getattr(state.shim, "port", None)),
                "panel": {"host": self.host, "port": self.port},
                "config": {
                    "pool_enabled": bool(state.config.get("pool_enabled", False)),
                    "auto_checkin": bool(state.config.get("auto_checkin", False)),
                    "account_id": state.config.get("account_id"),
                    "global_account_id": state.config.get("global_account_id"),
                    "wire_profile": state.config.get("wire_profile") or "balanced",
                },
                "time": int(time.time() * 1000),
            }
        )

    async def _accounts(self, request: web.Request) -> web.Response:
        region = request.query.get("region", "cn")
        if region not in ("cn", "global"):
            return web.json_response({"error": "unknown region"}, status=400)
        state = get_state()
        selected, all_credentials = credential_for_region(
            region, state.data_dir, state.config
        )
        return web.json_response(
            {
                "region": region,
                "selected_account_id": selected.account_id if selected else None,
                "accounts": [
                    {
                        "account_id": credential.account_id,
                        "label": credential.label,
                        "source": credential.source,
                        "live": credential.is_live,
                        "enterprise": credential.is_enterprise,
                        "expires_at_ms": credential.expires_at_ms or None,
                        "refreshed_at_ms": credential.refreshed_at_ms,
                        "selected": bool(selected and selected.account_id == credential.account_id),
                    }
                    for credential in all_credentials
                ],
            }
        )

    async def _models(self, request: web.Request) -> web.Response:
        region = request.query.get("region", "cn")
        refresh = request.query.get("refresh") in ("1", "true", "yes")
        if region not in ("cn", "global"):
            return web.json_response({"error": "unknown region"}, status=400)
        state = get_state()
        cached = state.catalogs.get(region)
        if cached is not None and not refresh:
            models = cached
        else:
            selected, _all = credential_for_region(region, state.data_dir, state.config)
            if selected is None:
                return web.json_response({"error": "未找到该区域登录凭据"}, status=400)
            client = state.client()
            credential = await ensure_fresh_credential(
                selected, state.data_dir, cn_base=client.cn_base
            )
            catalog = await client.fetch_catalog(credential, timeout=20.0)
            models = catalog.models
            state.catalogs[region] = models
        return web.json_response(
            {
                "region": region,
                "models": [
                    {
                        "id": model.id,
                        "name": model.display_name(),
                        "credit_multiplier": model.credit_multiplier,
                        "supports_image": model.supports_images,
                        "supports_tool_call": model.supports_tool_call,
                        "reasoning": (
                            {
                                "supported_efforts": model.reasoning.supported_efforts,
                                "default_effort": model.reasoning.default_effort,
                                "can_disable_thinking": model.reasoning.can_disable_thinking,
                            }
                            if model.reasoning
                            else None
                        ),
                    }
                    for model in models
                ],
            }
        )

    async def _credits(self, request: web.Request) -> web.Response:
        region = request.query.get("region", "cn")
        if region not in ("cn", "global"):
            return web.json_response({"error": "unknown region"}, status=400)
        state = get_state()
        _selected, credentials = credential_for_region(
            region, state.data_dir, state.config
        )
        client = state.client()
        salt = state.salt()
        rows: List[Dict[str, Any]] = []

        async def _one(credential: WorkBuddyCredential) -> Dict[str, Any]:
            base = {
                "account_id": credential.account_id,
                "label": credential.label,
                "enterprise": credential.is_enterprise,
            }
            try:
                credits = await client.fetch_credits(
                    credential, device_salt=salt, timeout=15.0
                )
                base.update(
                    {
                        "total": credits.total,
                        "nearest_expiry_ms": credits.nearest_expiry_ms,
                        "expiring_soon": credits.expiring_soon,
                    }
                )
            except Exception as exc:
                base["error"] = str(exc)
            return base

        rows = await asyncio.gather(*[_one(credential) for credential in credentials])
        return web.json_response({"region": region, "accounts": list(rows)})

    async def _get_settings(self, request: web.Request) -> web.Response:
        state = get_state()
        cn_accounts, _ = load_credentials(state.data_dir, state.config, region="cn")
        global_accounts, _ = load_credentials(state.data_dir, state.config, region="global")
        return web.json_response(
            {
                "pool_enabled": bool(state.config.get("pool_enabled", False)),
                "auto_checkin": bool(state.config.get("auto_checkin", False)),
                "account_id": state.config.get("account_id") or "",
                "global_account_id": state.config.get("global_account_id") or "",
                "accounts_cn": [
                    {"account_id": credential.account_id, "label": credential.label}
                    for credential in cn_accounts
                ],
                "accounts_global": [
                    {"account_id": credential.account_id, "label": credential.label}
                    for credential in global_accounts
                ],
            }
        )

    async def _apply_settings(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        state = get_state()
        allowed = {
            "account_id",
            "global_account_id",
            "pool_enabled",
            "auto_checkin",
            "wire_profile",
            "private_data",
        }
        clean: Dict[str, Any] = {}
        for key, value in patch.items():
            if key not in allowed:
                continue
            if key in ("account_id", "global_account_id"):
                if value in (None, "", "auto"):
                    clean[key] = None
                elif isinstance(value, str):
                    clean[key] = value.strip()
            elif key in ("pool_enabled", "auto_checkin"):
                if isinstance(value, bool):
                    clean[key] = value
            elif key in ("wire_profile", "private_data"):
                if isinstance(value, (str, bool)):
                    clean[key] = value
        saved = save_settings(state.data_dir, clean)
        for key, value in clean.items():
            if value is None:
                state.config.pop(key, None)
            else:
                state.config[key] = value
        return saved

    async def _select(self, request: web.Request) -> web.Response:
        body = await request.json()
        region = str(body.get("region") or "cn")
        if region not in ("cn", "global"):
            return web.json_response({"error": "unknown region"}, status=400)
        account_id = str(body.get("account_id") or "").strip()
        if not account_id:
            return web.json_response({"error": "missing account_id"}, status=400)
        key = "account_id" if region == "cn" else "global_account_id"
        await self._apply_settings({key: account_id})
        return web.json_response({"ok": True, "region": region, "account_id": account_id})

    async def _set_settings(self, request: web.Request) -> web.Response:
        body = await request.json()
        if not isinstance(body, dict):
            return web.json_response({"error": "invalid body"}, status=400)
        saved = await self._apply_settings(body)
        return web.json_response({"ok": True, "settings": saved})

    async def _probe(self, request: web.Request) -> web.Response:
        from .probe import DEFAULT_PROBE_INPUT_TOKENS, probe_model, resolve_probe_input_tokens

        body = await request.json()
        region = str(body.get("region") or "cn")
        model_id = str(body.get("model") or "").strip()
        if region not in ("cn", "global") or not model_id:
            return web.json_response({"error": "invalid region or model"}, status=400)
        state = get_state()
        selected, _all = credential_for_region(region, state.data_dir, state.config)
        if selected is None:
            return web.json_response({"error": "未找到该区域登录凭据"}, status=400)
        client = state.client()
        credential = await ensure_fresh_credential(
            selected, state.data_dir, cn_base=client.cn_base
        )
        input_tokens = resolve_probe_input_tokens(
            body.get("input_tokens", state.config.get("probe_input_tokens", DEFAULT_PROBE_INPUT_TOKENS))
        )
        result = await probe_model(
            credential,
            model_id,
            device_salt=state.salt(),
            input_tokens=input_tokens,
        )
        result["region"] = region
        return web.json_response(result)

    async def _checkin(self, request: web.Request) -> web.Response:
        body = await request.json()
        region = str(body.get("region") or "")
        if region not in ("cn", "global", ""):
            return web.json_response({"error": "unknown region"}, status=400)
        message = await run_checkin(region)
        return web.json_response({"ok": True, "message": message})

    async def _add_account(self, request: web.Request) -> web.Response:
        body = await request.json()
        if not isinstance(body, dict):
            return web.json_response({"error": "invalid body"}, status=400)
        access_token = str(body.get("access_token") or "").strip()
        if not access_token:
            return web.json_response({"error": "access_token 不能为空"}, status=400)
        region = str(body.get("region") or "cn")
        default_domain = "www.workbuddy.ai" if region == "global" else "www.workbuddy.cn"
        domain = str(body.get("domain") or default_domain).strip()
        now_ms = int(time.time() * 1000)
        credential = WorkBuddyCredential(
            access_token=access_token,
            refresh_token=str(body.get("refresh_token") or "").strip(),
            domain=domain,
            uid=str(body.get("uid") or "").strip(),
            uin=(str(body.get("uin") or "").strip() or None),
            nickname=(str(body.get("nickname") or "").strip() or None),
            enterprise_id=(str(body.get("enterprise_id") or "").strip() or None),
            source="vault",
            refreshed_at_ms=now_ms,
        )
        if not credential.uid and not credential.uin and not credential.nickname:
            return web.json_response(
                {"error": "至少需要 uid / uin / nickname 之一作为账号标识"}, status=400
            )
        state = get_state()
        save_vault_credential(state.data_dir, credential)
        return web.json_response(
            {
                "ok": True,
                "account_id": credential.account_id,
                "label": credential.label,
                "region": credential.region,
            }
        )
