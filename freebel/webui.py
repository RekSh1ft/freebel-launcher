"""freebel.webui — Local HTTP API + HTML UI server for FREEBEL Launcher."""

import json
import mimetypes
import re
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import auth, cbl_updater, discord, games, gamesetup, gpus, launch, self_update, stats
from .config import CONTENT, DATA, GAMES, PFX, VERSION, WINEGDK_BUILD_REV, XODUS_REV
from .log import file_only, info, set_log_listener, set_progress_listener
from .util import load_settings, save_settings

_STATE_LOCK = threading.Lock()
_LOGIN_SESSION = auth.DeviceCodeLoginSession()
_DEFAULT_PROGRESS = {
    "active": False,
    "percent": 0.0,
    "label": "",
    "receivedBytes": 0,
    "totalBytes": 0,
}
_STATE: dict[str, Any] = {
    "native": True,
    "running": False,
    "stopping": False,
    "statusText": "Ready to play.",
    "logs": [],
    "progress": dict(_DEFAULT_PROGRESS),
    "activeGpu": "",
}

_FALLBACK_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>FREEBEL Launcher</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      position: relative;
      min-height: 100vh;
      background: #0D0F14;
      color: #F1F5F9;
      font-family: Inter, system-ui, -apple-system, sans-serif;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
    }
    .top-left-nav {
      position: absolute;
      top: 16px;
      left: 16px;
      z-index: 30;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .top-left-btn {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      background: #141720;
      color: #E2E8F0;
      border: 1px solid rgba(255,255,255,0.08);
      border-radius: 12px;
      padding: 8px 14px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
    }
    .top-left-btn:hover { background: #1B1F2A; color: #fff; }
    .stats-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
      gap: 10px;
    }
    .stat-card {
      background: #141720;
      border: 1px solid rgba(255,255,255,0.06);
      border-radius: 14px;
      padding: 16px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .stat-label { font-size: 11px; color: #94A3B8; }
    .stat-val { font-size: 20px; font-weight: 700; color: #F8FAFC; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    .stat-sub { font-size: 11px; color: #64748B; }
    .day-row { display: flex; align-items: center; gap: 10px; font-size: 12px; }
    .day-name { width: 34px; color: #94A3B8; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    .day-track { flex: 1; height: 8px; border-radius: 999px; background: #1B1F2A; overflow: hidden; }
    .day-fill { height: 100%; border-radius: 999px; background: #334155; }
    .day-fill.top { background: #43A047; }
    .day-time { width: 80px; text-align: right; color: #CBD5E1; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; }
    .import-card {
      background: #141720;
      border: 1px solid rgba(255,255,255,0.06);
      border-radius: 16px;
      padding: 28px;
      display: flex;
      flex-direction: column;
      gap: 18px;
    }
    .drop-zone {
      border: 2px dashed rgba(255,255,255,0.14);
      background: #0D0F14;
      border-radius: 14px;
      padding: 40px 24px;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 12px;
      text-align: center;
    }
    .drop-zone.drag { border-color: #43A047; background: rgba(67,160,71,0.12); }
    .folder-menu {
      margin-top: 8px;
      max-width: 340px;
      background: #141720;
      border: 1px solid rgba(255,255,255,0.08);
      border-radius: 12px;
      padding: 8px;
      display: none;
      flex-direction: column;
      gap: 4px;
    }
    .folder-menu.open { display: flex; }
    .folder-menu-title { padding: 6px 10px; font-size: 11px; color: #94A3B8; }
    .folder-menu button {
      border: 0;
      background: transparent;
      color: #E2E8F0;
      text-align: left;
      padding: 8px 10px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 500;
      cursor: pointer;
      display: flex;
      justify-content: space-between;
    }
    .folder-menu button:hover { background: #1B1F2A; color: #fff; }
    .shell { width: 100%; max-width: 960px; display: flex; flex-direction: column; gap: 12px; }
    .stage {
      height: 440px;
      width: 100%;
      background: #141720;
      border: 1px solid rgba(255,255,255,0.06);
      border-radius: 16px;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 32px;
    }
    .stage img { max-height: 250px; width: auto; object-fit: contain; user-select: none; }
    .status-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 4px 4px 0; font-size: 12px; color: #94A3B8; }
    .status-pct { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-variant-numeric: tabular-nums; color: #CBD5E1; }
    .prog-wrap { display: none; height: 6px; width: 100%; border-radius: 999px; background: #1B1F2A; overflow: hidden; }
    .prog-wrap.active { display: block; }
    .prog-fill { height: 100%; width: 0%; border-radius: 999px; background: #43A047; transition: width 0.25s ease; }
    .prog-fill.indet { width: 35%; animation: slideIndet 1.2s ease-in-out infinite; }
    @keyframes slideIndet { 0% { transform: translateX(-100%); } 100% { transform: translateX(300%); } }
    .bar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      background: #141720;
      border: 1px solid rgba(255,255,255,0.06);
      border-radius: 16px;
      padding: 12px 16px;
    }
    .group { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
    select.ver-select {
      min-width: 160px;
      background: #1B1F2A;
      color: #E2E8F0;
      border: 1px solid rgba(255,255,255,0.06);
      border-radius: 12px;
      padding: 10px 14px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12px;
      outline: none;
      cursor: pointer;
    }
    .seg {
      display: inline-flex;
      background: #10131A;
      border: 1px solid rgba(255,255,255,0.06);
      border-radius: 12px;
      padding: 4px;
    }
    .seg button {
      border: 0;
      background: transparent;
      color: #94A3B8;
      padding: 6px 16px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 500;
      cursor: pointer;
    }
    .seg button.active { background: #1D2F23; color: #4ADE80; }
    .link-btn {
      border: 0;
      background: transparent;
      color: #94A3B8;
      font-size: 12px;
      font-weight: 500;
      padding: 8px;
      cursor: pointer;
    }
    .link-btn:hover { color: #E2E8F0; }
    .gear-btn {
      height: 40px;
      padding: 0 14px;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      border-radius: 12px;
      border: 1px solid rgba(255,255,255,0.06);
      background: #1B1F2A;
      color: #E2E8F0;
      font-size: 12px;
      font-weight: 500;
      cursor: pointer;
    }
    .gear-btn:hover { background: #232837; color: #fff; }
    .play-btn {
      border: 0;
      border-radius: 12px;
      background: #43A047;
      color: #FFFFFF;
      padding: 10px 24px;
      font-size: 14px;
      font-weight: 700;
      letter-spacing: 0.03em;
      cursor: pointer;
    }
    .play-btn:hover { background: #4CAF50; }
    .play-btn.stop { background: #D97706; }
    .play-btn.stop:hover { background: #F59E0B; }
    .play-btn.stopping { background: #9F1239; }
    .play-btn:disabled { opacity: 0.6; cursor: wait; }
    .danger-btn {
      border: 0; border-radius: 8px; background: #DC2626;
      color: #FFFFFF; padding: 8px 16px; font-size: 12px; font-weight: 700; cursor: pointer;
    }
    .danger-btn:hover { background: #EF4444; }
    .modal-bg {
      position: fixed; inset: 0; background: rgba(0,0,0,0.7);
      display: none; align-items: center; justify-content: center; padding: 16px; z-index: 40;
    }
    .modal-bg.open { display: flex; }
    .modal {
      width: 100%; max-width: 460px; background: #141720;
      border: 1px solid rgba(255,255,255,0.08); border-radius: 16px; padding: 24px;
      display: flex; flex-direction: column; gap: 16px;
    }
    .modal-head { display: flex; align-items: center; justify-content: space-between; }
    .modal-head h2 { font-size: 16px; font-weight: 600; }
    .close-btn { border: 0; background: transparent; color: #94A3B8; font-size: 18px; cursor: pointer; }
    .box {
      background: #0D0F14; border-radius: 12px; padding: 14px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; color: #CBD5E1;
      line-height: 1.6; max-height: 200px; overflow-y: auto; white-space: pre-wrap;
    }
    label.opt { display: flex; align-items: center; justify-content: space-between; font-size: 13px; color: #E2E8F0; cursor: pointer; }
    label.opt input { width: 16px; height: 16px; accent-color: #43A047; }
    .done-btn {
      align-self: flex-end; border: 0; border-radius: 8px; background: #1B1F2A;
      color: #E2E8F0; padding: 8px 16px; font-size: 12px; cursor: pointer;
    }
  </style>
</head>
<body>
  <div class="top-left-nav">
    <button id="btnTopImport" type="button" class="top-left-btn">Import</button>
    <button id="btnTopStats" type="button" class="top-left-btn">Stats</button>
    <button id="btnTopBack" type="button" class="top-left-btn" style="display:none;">&#8592; Back</button>
  </div>

  <div id="homeShell" class="shell">
    <div id="updateBanner" style="display:none;align-items:center;justify-content:space-between;gap:12px;background:#141720;border:1px solid rgba(74,222,128,0.3);border-radius:12px;padding:10px 14px;font-size:12px;color:#E2E8F0;">
      <span id="updateBannerText">Launcher update ready.</span>
      <button id="btnBannerUpdate" type="button" class="play-btn" style="font-size:11px;padding:6px 12px;">Restart to Update</button>
    </div>
    <div id="gameUpdateBanner" style="display:none;align-items:center;justify-content:space-between;gap:12px;background:#141720;border:1px solid rgba(74,222,128,0.28);border-radius:12px;padding:10px 14px;font-size:12px;color:#E2E8F0;">
      <span id="gameUpdateBannerText">New Minecraft version available to download.</span>
      <button id="btnSelectNewGameVer" type="button" class="play-btn" style="font-size:11px;padding:6px 12px;">Select New Version</button>
    </div>
    <div class="stage">
      <img src="/assets/aistudio/Freebel_Launcher_Logo_46f09975.png" alt="FREEBEL Launcher" />
    </div>
    <div class="status-row">
      <div id="status">Ready to play.</div>
      <div id="statusPct" class="status-pct"></div>
    </div>
    <div id="progWrap" class="prog-wrap"><div id="progFill" class="prog-fill"></div></div>
    <div class="bar">
      <div class="group">
        <select id="versionSelect" class="ver-select"></select>
        <div class="seg">
          <button id="btnStable" type="button" class="active">Stable</button>
          <button id="btnPreview" type="button">Preview</button>
        </div>
      </div>
      <div class="group">
        <button id="btnDetails" type="button" class="link-btn">Details</button>
        <button id="btnSettings" type="button" class="gear-btn" aria-label="Settings"><span style="font-size:14px;">&#9881;</span><span>Settings</span></button>
        <button id="btnPlay" type="button" class="play-btn">&#9654; PLAY</button>
      </div>
    </div>
  </div>

  <div id="importShell" class="shell" style="display:none;max-width:680px;padding-top:32px;">
    <div class="import-card">
      <div>
        <h1 style="font-size:18px;font-weight:600;">Import into Minecraft</h1>
        <p style="font-size:12px;color:#94A3B8;margin-top:4px;">Import .mcpack, .mcaddon, .mcworld, .mctemplate, or .zip files directly into Minecraft Bedrock.</p>
      </div>
      <div id="dropZone" class="drop-zone">
        <div style="font-size:14px;font-weight:500;">Drag and drop files here</div>
        <div style="font-size:12px;color:#94A3B8;">or click the button below to choose files</div>
        <input id="importFileInput" type="file" multiple accept=".mcpack,.mcaddon,.mcworld,.mctemplate,.zip" style="display:none;" />
        <button id="btnPickImport" type="button" class="play-btn" style="font-size:12px;padding:10px 18px;">Select Files to Import</button>
      </div>
      <div id="importResult" class="box" style="display:none;max-height:140px;"></div>
    </div>
    <div>
      <button id="btnOpenFolders" type="button" class="done-btn" style="border:1px solid rgba(255,255,255,0.08);background:#141720;padding:10px 16px;">Open Folder in File Manager &#9662;</button>
      <div id="folderMenu" class="folder-menu">
        <div class="folder-menu-title">Select which one u want to open in file manager</div>
        <button type="button" onclick="openTargetFolder('content')"><span>Content Folder</span><span style="color:#64748B;">Content</span></button>
        <button type="button" onclick="openTargetFolder('install')"><span>Installation Folder</span><span style="color:#64748B;">minecraft</span></button>
        <button type="button" onclick="openTargetFolder('data')"><span>Data Folder (Worlds, mods etc)</span><span style="color:#64748B;">com.mojang</span></button>
      </div>
      <div id="folderNotice" style="font-size:11px;color:#94A3B8;margin-top:6px;font-family:monospace;"></div>
    </div>
  </div>

  <div id="statsShell" class="shell" style="display:none;max-width:760px;padding-top:32px;">
    <div style="display:flex;align-items:center;justify-content:space-between;">
      <div>
        <h1 style="font-size:18px;font-weight:600;">Your Playtime &amp; Stats</h1>
        <p id="statsSubtitle" style="font-size:12px;color:#94A3B8;margin-top:2px;">Tracked automatically every time you play Minecraft.</p>
      </div>
      <button id="btnResetStats" type="button" class="done-btn" style="font-size:11px;color:#94A3B8;">Reset Stats</button>
    </div>
    <div class="stats-grid">
      <div class="stat-card">
        <div class="stat-label">Total Playtime</div>
        <div id="stTotal" class="stat-val">0m</div>
        <div id="stSessions" class="stat-sub">0 sessions</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">Daily Average</div>
        <div id="stDailyAvg" class="stat-val">0m</div>
        <div id="stActiveDays" class="stat-sub">0 active days</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">Normally Play On</div>
        <div id="stNormalDays" class="stat-val" style="font-size:16px;">—</div>
        <div id="stStreak" class="stat-sub">0 day streak</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">When You Started</div>
        <div id="stStarted" class="stat-val" style="font-size:15px;">Not yet</div>
        <div id="stSince" class="stat-sub">—</div>
      </div>
    </div>
    <div class="import-card" style="padding:20px;gap:12px;">
      <div style="font-size:13px;font-weight:600;">Playtime by Day of Week</div>
      <div id="stWeekdayList" style="display:flex;flex-direction:column;gap:8px;"></div>
    </div>
    <div class="stats-grid">
      <div class="stat-card"><div class="stat-label">Average Session</div><div id="stAvgSession" class="stat-val" style="font-size:16px;">0m</div></div>
      <div class="stat-card"><div class="stat-label">Longest Session</div><div id="stLongest" class="stat-val" style="font-size:16px;">0m</div></div>
      <div class="stat-card"><div class="stat-label">Last Played</div><div id="stLastPlayed" class="stat-val" style="font-size:14px;">Never</div></div>
    </div>
    <pre id="stRecentBox" class="box" style="display:none;max-height:150px;"></pre>
  </div>

  <div id="detailsModal" class="modal-bg">
    <div class="modal">
      <div class="modal-head"><h2>Details</h2><button type="button" class="close-btn" onclick="closeModals()">&times;</button></div>
      <div id="detailsMeta" class="box">Minecraft: ~/.local/share/freebel-launcher/minecraft
Content: ~/.local/share/freebel-launcher/Content
Mods / Packs: ~/.local/share/freebel-launcher/com.mojang
Config: freebel/config.py (CBL_SERVER_URL &amp; DISCORD_APP_ID)</div>
      <pre id="logsBox" class="box" style="display:none;"></pre>
    </div>
  </div>

  <div id="settingsModal" class="modal-bg">
    <div class="modal" style="max-width:420px;">
      <div class="modal-head"><h2>Settings <span style="font-size:11px;color:#64748B;font-weight:400;">v1.2.2</span></h2><button type="button" class="close-btn" onclick="closeModals()">&times;</button></div>
      <div id="settingsNotice" class="box" style="display:none;color:#FBBF24;max-height:none;"></div>
      <label class="opt"><span>Discord Rich Presence</span><input id="optDiscord" type="checkbox" checked /></label>
      <label class="opt" style="gap:12px;">
        <span>Graphics Card</span>
        <select id="optGpu" class="ver-select" style="min-width:190px;padding:7px 10px;">
          <option value="auto">Auto (Prefer Discrete)</option>
        </select>
      </label>
      <label class="opt"><span>Fast Graphics (Disable Vibrant Visuals)</span><input id="optFastGfx" type="checkbox" checked /></label>
      <label class="opt"><span>MangoHud Performance Overlay</span><input id="optMangoHud" type="checkbox" /></label>
      <label class="opt"><span>Legacy Renderer (OpenGL)</span><input id="optRenderer" type="checkbox" /></label>
      <label class="opt"><span>Auto-Update Minecraft</span><input id="optAutoMc" type="checkbox" checked /></label>
      <label class="opt"><span>Auto-Update Launcher</span><input id="optAutoLauncher" type="checkbox" checked /></label>
      <div style="border-top:1px solid rgba(255,255,255,0.08);padding-top:10px;display:flex;flex-direction:column;gap:8px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;font-size:12px;">
          <span id="updateStatusMsg" style="color:#94A3B8;">Launcher v1.2.2</span>
          <button id="btnCheckUpdate" type="button" class="done-btn" style="background:#1B1F2A;color:#4ADE80;font-weight:600;">Check Updates</button>
        </div>
      </div>
      <div style="border-top:1px solid rgba(255,255,255,0.08);padding-top:12px;display:flex;flex-direction:column;gap:8px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;font-size:13px;">
          <span>Microsoft Account</span>
          <button id="btnAuthAction" type="button" class="done-btn" style="background:#43A047;color:#fff;font-weight:600;">Sign in</button>
        </div>
        <div id="authInfo" style="font-size:12px;color:#94A3B8;">Offline</div>
      </div>
      <button type="button" class="done-btn" onclick="closeModals()">Done</button>
    </div>
  </div>

  <div id="authPromptModal" class="modal-bg">
    <div class="modal" style="max-width:420px;">
      <div class="modal-head"><h2>Sign in to Xbox Live?</h2><button type="button" class="close-btn" onclick="closeModals()">&times;</button></div>
      <div style="font-size:13px;color:#CBD5E1;line-height:1.5;">
        Xbox Live uses a separate sign-in from the Microsoft Store downloader. Sign in to prevent <strong style="color:#fff;">Error Code: Llama (0x80070002)</strong> and enable Realms &amp; Multiplayer.
      </div>
      <div id="promptAuthBox" class="box" style="display:none;max-height:none;"></div>
      <div style="display:flex;justify-content:flex-end;gap:10px;">
        <button id="btnPlayOffline" type="button" class="done-btn">Play Offline</button>
        <button id="btnPromptSignIn" type="button" class="done-btn" style="background:#43A047;color:#fff;font-weight:600;">Sign in with Microsoft</button>
      </div>
    </div>
  </div>

  <div id="emergencyStopModal" class="modal-bg" style="z-index:60;">
    <div class="modal" style="max-width:400px;border-color:rgba(239,68,68,0.45);">
      <div class="modal-head"><h2 style="color:#F87171;">EMERGENCY STOP</h2><button type="button" class="close-btn" onclick="closeEmergencyModal()">&times;</button></div>
      <div style="font-size:13px;color:#CBD5E1;line-height:1.5;">
        Forcefully kill Minecraft and all running Wine/GDK processes immediately? Unsaved world progress may be lost.
      </div>
      <div style="display:flex;justify-content:flex-end;gap:10px;">
        <button id="btnEmergencyNo" type="button" class="done-btn">No</button>
        <button id="btnEmergencyYes" type="button" class="danger-btn">Yes</button>
      </div>
    </div>
  </div>

  <script>
    let state = { edition: 'release', selectedVersion: 'latest', installedEdition: '', installedVersion: '', gpu: 'auto', renderer: 'auto', fastGraphics: true, mangohud: false, autoUpdateGame: true, autoUpdateLauncher: true, release: [], preview: [], running: false, stopping: false, signedIn: false, manualOverrideKey: '' };
    const statusEl = document.getElementById('status');
    const verEl = document.getElementById('versionSelect');
    const btnStable = document.getElementById('btnStable');
    const btnPreview = document.getElementById('btnPreview');
    const btnPlay = document.getElementById('btnPlay');
    const logsBox = document.getElementById('logsBox');
    const detailsMeta = document.getElementById('detailsMeta');
    const settingsNotice = document.getElementById('settingsNotice');
    const optDiscord = document.getElementById('optDiscord');
    const optGpu = document.getElementById('optGpu');
    const optFastGfx = document.getElementById('optFastGfx');
    const optMangoHud = document.getElementById('optMangoHud');
    const optRenderer = document.getElementById('optRenderer');
    const optAutoMc = document.getElementById('optAutoMc');
    const optAutoLauncher = document.getElementById('optAutoLauncher');
    const updateStatusMsg = document.getElementById('updateStatusMsg');
    const btnCheckUpdate = document.getElementById('btnCheckUpdate');
    const updateBanner = document.getElementById('updateBanner');
    const updateBannerText = document.getElementById('updateBannerText');
    const btnBannerUpdate = document.getElementById('btnBannerUpdate');
    const gameUpdateBanner = document.getElementById('gameUpdateBanner');
    const gameUpdateBannerText = document.getElementById('gameUpdateBannerText');
    const btnSelectNewGameVer = document.getElementById('btnSelectNewGameVer');
    const btnAuthAction = document.getElementById('btnAuthAction');
    const authInfo = document.getElementById('authInfo');
    const authPromptModal = document.getElementById('authPromptModal');
    const promptAuthBox = document.getElementById('promptAuthBox');
    const btnPromptSignIn = document.getElementById('btnPromptSignIn');
    const btnPlayOffline = document.getElementById('btnPlayOffline');
    let authPollTimer = null;
    let launchAfterSignIn = false;

    function cmpVer(a, b) {
      const pa = String(a || '').replace(/^v/i, '').split('.').map(n => parseInt(n, 10) || 0);
      const pb = String(b || '').replace(/^v/i, '').split('.').map(n => parseInt(n, 10) || 0);
      const len = Math.max(pa.length, pb.length);
      for (let i = 0; i < len; i++) {
        const va = pa[i] || 0, vb = pb[i] || 0;
        if (va !== vb) return va - vb;
      }
      return 0;
    }

    const emergencyStopModal = document.getElementById('emergencyStopModal');
    const btnEmergencyYes = document.getElementById('btnEmergencyYes');
    const btnEmergencyNo = document.getElementById('btnEmergencyNo');

    function closeEmergencyModal() {
      emergencyStopModal.classList.remove('open');
    }
    function openEmergencyModal() {
      if (state.running) emergencyStopModal.classList.add('open');
    }
    function closeModals() {
      document.getElementById('detailsModal').classList.remove('open');
      document.getElementById('settingsModal').classList.remove('open');
      authPromptModal.classList.remove('open');
      closeEmergencyModal();
      launchAfterSignIn = false;
    }
    function getEditionRows() {
      return state.edition === 'preview' ? state.preview : state.release;
    }
    function getInstalledForEdition(rows) {
      const row = rows.find(r => r.installed);
      if (row) return row.version;
      if (state.installedVersion && (!state.installedEdition || state.installedEdition === state.edition)) return state.installedVersion;
      return '';
    }
    function renderVersions() {
      const rows = getEditionRows();
      const list = rows.map(r => r.version);
      const newest = list[0] || '';
      const installedVer = getInstalledForEdition(rows);
      const hasNewerThanInstalled = Boolean(newest && installedVer && cmpVer(newest, installedVer) > 0);
      const hasNewerThanSelected = Boolean(newest && state.selectedVersion && state.selectedVersion !== 'latest' && cmpVer(newest, state.selectedVersion) > 0);
      const hasNew = hasNewerThanInstalled || hasNewerThanSelected;

      const overrideKey = state.edition + ':' + newest;
      if (state.autoUpdateGame && newest && hasNew && state.manualOverrideKey !== overrideKey) {
        if (state.selectedVersion !== newest) {
          state.selectedVersion = newest;
          saveSettings();
        }
      }

      const latestLabel = newest ? ('Latest (' + newest + (hasNew ? ' · New' : '') + ')') : 'Latest (Auto)';
      const opts = [`<option value="latest">${latestLabel}</option>`].concat(rows.map(r => {
        const tags = [];
        if (hasNew && r.version === newest) tags.push('New');
        if (r.installed || (installedVer && r.version === installedVer)) tags.push('Installed');
        return `<option value="${r.version}">${r.version}${tags.length ? ' · ' + tags.join(', ') : ''}</option>`;
      }));
      verEl.innerHTML = opts.join('');
      if (state.selectedVersion && (state.selectedVersion === 'latest' || list.includes(state.selectedVersion))) verEl.value = state.selectedVersion;
      else { state.selectedVersion = newest || 'latest'; verEl.value = state.selectedVersion; }
      btnStable.classList.toggle('active', state.edition === 'release');
      btnPreview.classList.toggle('active', state.edition === 'preview');

      if (hasNew && newest) {
        const pickedIsNewest = state.selectedVersion === 'latest' || state.selectedVersion === newest;
        gameUpdateBanner.style.display = 'flex';
        gameUpdateBannerText.textContent = pickedIsNewest
          ? ('New Minecraft ' + (state.edition === 'preview' ? 'Preview ' : '') + newest + ' available to download (selected).')
          : ('New Minecraft ' + (state.edition === 'preview' ? 'Preview ' : '') + newest + ' available to download.');
        btnSelectNewGameVer.style.display = pickedIsNewest ? 'none' : 'inline-block';
        btnSelectNewGameVer.textContent = 'Select ' + newest;
      } else {
        gameUpdateBanner.style.display = 'none';
      }
    }
    async function saveSettings() {
      await fetch('/api/settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          edition: state.edition,
          selectedVersion: state.selectedVersion,
          discord_rpc_enabled: optDiscord.checked,
          gpu: optGpu.value || 'auto',
          fast_graphics: optFastGfx.checked,
          mangohud_enabled: optMangoHud.checked,
          renderer: optRenderer.checked ? 'opengl' : 'auto',
          auto_update_game: optAutoMc.checked,
          auto_update_launcher: optAutoLauncher.checked
        })
      }).catch(() => {});
    }
    function renderAuth(a) {
      state.signedIn = !!a.signedIn;
      if (a.signedIn) {
        btnAuthAction.textContent = 'Sign out';
        btnAuthAction.style.background = '#1B1F2A';
        authInfo.textContent = 'Signed in' + (a.gamertag ? ' as ' + a.gamertag : '') + (a.error ? ' (' + a.error + ')' : '');
        if (authPollTimer) { clearInterval(authPollTimer); authPollTimer = null; }
        if (launchAfterSignIn) {
          launchAfterSignIn = false;
          authPromptModal.classList.remove('open');
          startPlayPipeline();
        }
      } else if (a.state === 'pending' && a.userCode) {
        btnAuthAction.textContent = 'Waiting...';
        btnAuthAction.style.background = '#1B1F2A';
        const codeHtml = 'Open <a href="' + (a.verificationUri || 'https://www.microsoft.com/link') + '" target="_blank" style="color:#4ADE80">' + (a.verificationUri || 'https://www.microsoft.com/link') + '</a> and enter code <strong style="color:#fff;font-family:monospace;">' + a.userCode + '</strong>';
        authInfo.innerHTML = codeHtml;
        promptAuthBox.style.display = 'block';
        promptAuthBox.innerHTML = codeHtml;
      } else if (a.state === 'error' && a.error) {
        btnAuthAction.textContent = 'Sign in';
        btnAuthAction.style.background = '#43A047';
        authInfo.textContent = 'Error: ' + a.error;
        promptAuthBox.style.display = 'block';
        promptAuthBox.textContent = 'Error: ' + a.error;
        if (authPollTimer) { clearInterval(authPollTimer); authPollTimer = null; }
      } else {
        btnAuthAction.textContent = 'Sign in';
        btnAuthAction.style.background = '#43A047';
        authInfo.textContent = a.error ? ('Error: ' + a.error) : 'Offline (sign in for Realms & Marketplace)';
      }
    }
    async function refreshAuth() {
      try {
        const a = await (await fetch('/api/auth/status')).json();
        renderAuth(a);
      } catch {}
    }
    async function beginDeviceLogin() {
      const started = await (await fetch('/api/auth/login', { method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}' })).json();
      renderAuth(started);
      if (!authPollTimer) authPollTimer = setInterval(refreshAuth, 2000);
    }
    btnAuthAction.onclick = async () => {
      try {
        const cur = await (await fetch('/api/auth/status')).json();
        if (cur.signedIn) {
          const out = await (await fetch('/api/auth/logout', { method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}' })).json();
          renderAuth(out);
        } else {
          await beginDeviceLogin();
        }
      } catch {}
    };
    btnPromptSignIn.onclick = async () => {
      launchAfterSignIn = true;
      await beginDeviceLogin();
    };
    btnPlayOffline.onclick = () => {
      closeModals();
      startPlayPipeline();
    };
    btnStable.onclick = () => { state.edition = 'release'; state.selectedVersion = 'latest'; state.manualOverrideKey = ''; renderVersions(); saveSettings(); };
    btnPreview.onclick = () => { state.edition = 'preview'; state.selectedVersion = 'latest'; state.manualOverrideKey = ''; renderVersions(); saveSettings(); };
    verEl.onchange = () => {
      const rows = getEditionRows();
      const newest = rows[0] ? rows[0].version : '';
      state.selectedVersion = verEl.value;
      if (newest && verEl.value !== 'latest' && verEl.value !== newest) {
        state.manualOverrideKey = state.edition + ':' + newest;
      } else {
        state.manualOverrideKey = '';
      }
      renderVersions();
      saveSettings();
    };
    btnSelectNewGameVer.onclick = () => {
      const rows = getEditionRows();
      if (rows[0]) {
        state.manualOverrideKey = '';
        state.selectedVersion = rows[0].version;
        renderVersions();
        saveSettings();
      }
    };
    optDiscord.onchange = saveSettings;
    optGpu.onchange = saveSettings;
    optFastGfx.onchange = saveSettings;
    optMangoHud.onchange = saveSettings;
    optRenderer.onchange = saveSettings;
    optAutoMc.onchange = () => {
      state.autoUpdateGame = optAutoMc.checked;
      if (state.autoUpdateGame) state.manualOverrideKey = '';
      renderVersions();
      saveSettings();
    };
    optAutoLauncher.onchange = () => { state.autoUpdateLauncher = optAutoLauncher.checked; saveSettings(); };
    function renderUpdateUi(u) {
      if (!u) return;
      if (u.restartRequired) {
        updateBanner.style.display = 'flex';
        updateBannerText.textContent = u.message || ('Updated to v' + (u.latestVersion || 'latest') + ' — restart to apply.');
        btnBannerUpdate.textContent = 'Restart Now';
        btnBannerUpdate.onclick = () => fetch('/api/update/restart', { method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}' });
        btnCheckUpdate.textContent = 'Restart Now';
        btnCheckUpdate.onclick = () => fetch('/api/update/restart', { method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}' });
      } else if (u.updateAvailable) {
        updateBanner.style.display = 'flex';
        updateBannerText.textContent = 'Launcher update available: v' + (u.latestVersion || 'latest');
        btnBannerUpdate.textContent = 'Update Now';
        btnBannerUpdate.onclick = async () => { renderUpdateUi(await (await fetch('/api/update/apply', { method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}' })).json()); };
        btnCheckUpdate.textContent = 'Update Now';
        btnCheckUpdate.onclick = async () => { renderUpdateUi(await (await fetch('/api/update/apply', { method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}' })).json()); };
      } else {
        updateBanner.style.display = 'none';
        btnCheckUpdate.textContent = u.checking ? 'Checking...' : 'Check Updates';
      }
      updateStatusMsg.textContent = u.message || ('Launcher v' + (u.currentVersion || '1.2.2'));
    }
    btnCheckUpdate.onclick = async () => {
      updateStatusMsg.textContent = 'Checking for updates...';
      try {
        const res = await (await fetch('/api/update/check', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({ autoApply: optAutoLauncher.checked }) })).json();
        renderUpdateUi(res);
      } catch {}
    };
    document.getElementById('btnDetails').onclick = () => document.getElementById('detailsModal').classList.add('open');
    document.getElementById('btnSettings').onclick = () => { refreshAuth(); document.getElementById('settingsModal').classList.add('open'); };

    let activePage = 'home';
    const btnTopImport = document.getElementById('btnTopImport');
    const btnTopStats = document.getElementById('btnTopStats');
    const btnTopBack = document.getElementById('btnTopBack');
    const homeShell = document.getElementById('homeShell');
    const importShell = document.getElementById('importShell');
    const statsShell = document.getElementById('statsShell');
    const dropZone = document.getElementById('dropZone');
    const importFileInput = document.getElementById('importFileInput');
    const btnPickImport = document.getElementById('btnPickImport');
    const importResult = document.getElementById('importResult');
    const btnOpenFolders = document.getElementById('btnOpenFolders');
    const folderMenu = document.getElementById('folderMenu');
    const folderNotice = document.getElementById('folderNotice');

    function fmtDur(secs) {
      secs = Math.max(0, Math.round(secs || 0));
      const h = Math.floor(secs / 3600);
      const m = Math.floor((secs % 3600) / 60);
      const s = secs % 60;
      if (h > 0) return h + 'h ' + m + 'm';
      if (m > 0) return m + 'm ' + s + 's';
      return s + 's';
    }
    function fmtDateShort(iso) {
      if (!iso) return 'Not yet';
      try {
        return new Date(iso).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
      } catch { return iso.slice(0, 10); }
    }
    async function loadStats() {
      try {
        const st = await (await fetch('/api/stats')).json();
        document.getElementById('stTotal').textContent = fmtDur(st.totalSeconds);
        document.getElementById('stSessions').textContent = (st.sessionsCount || 0) + ' session' + (st.sessionsCount === 1 ? '' : 's');
        document.getElementById('stDailyAvg').textContent = fmtDur(st.dailyAverageSeconds);
        document.getElementById('stActiveDays').textContent = (st.activeDays || 0) + ' active day' + (st.activeDays === 1 ? '' : 's');
        document.getElementById('stNormalDays').textContent = (st.normalPlayDays && st.normalPlayDays.length) ? st.normalPlayDays.join(', ') : 'No data yet';
        document.getElementById('stStreak').textContent = (st.currentStreakDays || 0) + ' day streak (best ' + (st.bestStreakDays || 0) + ')';
        document.getElementById('stStarted').textContent = fmtDateShort(st.firstPlayedAt);
        document.getElementById('stSince').textContent = st.daysSinceStart ? ('Day ' + st.daysSinceStart + ' since start') : 'Play once to start';
        document.getElementById('stAvgSession').textContent = fmtDur(st.averageSessionSeconds);
        document.getElementById('stLongest').textContent = fmtDur(st.longestSessionSeconds);
        document.getElementById('stLastPlayed').textContent = st.currentlyPlaying ? 'Playing now' : (st.lastPlayedAt ? fmtDateShort(st.lastPlayedAt) : 'Never');

        const rows = st.weekdayBreakdown || [];
        const maxS = Math.max(1, ...rows.map(r => r.seconds || 0));
        document.getElementById('stWeekdayList').innerHTML = rows.map(r => {
          const pct = r.seconds > 0 ? Math.max(4, Math.round((r.seconds / maxS) * 100)) : 0;
          return `<div class="day-row"><span class="day-name">${r.day}</span><div class="day-track"><div class="day-fill ${r.isTop ? 'top' : ''}" style="width:${pct}%"></div></div><span class="day-time">${fmtDur(r.seconds)}</span></div>`;
        }).join('');

        const rec = st.recentSessions || [];
        const rBox = document.getElementById('stRecentBox');
        if (rec.length) {
          rBox.style.display = 'block';
          rBox.textContent = rec.map(x => `${fmtDateShort(x.startedAt)} · ${x.edition} ${x.version} · ${fmtDur(x.durationSeconds)}`).join('\\n');
        } else {
          rBox.style.display = 'none';
        }
      } catch {}
    }

    function setPage(p) {
      activePage = p;
      homeShell.style.display = p === 'home' ? 'flex' : 'none';
      importShell.style.display = p === 'import' ? 'flex' : 'none';
      statsShell.style.display = p === 'stats' ? 'flex' : 'none';
      btnTopImport.style.display = p === 'home' ? 'inline-flex' : 'none';
      btnTopStats.style.display = p === 'home' ? 'inline-flex' : 'none';
      btnTopBack.style.display = p === 'home' ? 'none' : 'inline-flex';
      folderMenu.classList.remove('open');
      if (p === 'stats') loadStats();
    }

    btnTopImport.onclick = () => setPage('import');
    btnTopStats.onclick = () => setPage('stats');
    btnTopBack.onclick = () => setPage('home');
    document.getElementById('btnResetStats').onclick = async () => {
      await fetch('/api/stats/reset', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}' });
      loadStats();
    };

    async function uploadImportFiles(files) {
      if (!files || !files.length) return;
      btnPickImport.disabled = true;
      btnPickImport.textContent = 'Importing...';
      const lines = [];
      for (const f of Array.from(files)) {
        try {
          const resp = await fetch('/api/mods/import', {
            method: 'POST',
            headers: { 'Content-Type': 'application/octet-stream', 'X-File-Name': encodeURIComponent(f.name) },
            body: f
          });
          const res = await resp.json();
          if (res.ok) {
            for (const it of (res.imported || [f.name])) lines.push('✓ Imported: ' + it);
          } else {
            lines.push('✗ ' + f.name + ': ' + (res.error || 'Failed'));
          }
        } catch (err) {
          lines.push('✗ ' + f.name + ': ' + err);
        }
      }
      importResult.style.display = 'block';
      importResult.textContent = lines.join('\\n');
      btnPickImport.disabled = false;
      btnPickImport.textContent = 'Select Files to Import';
    }

    btnPickImport.onclick = () => importFileInput.click();
    importFileInput.onchange = () => { uploadImportFiles(importFileInput.files); importFileInput.value = ''; };
    dropZone.ondragover = (e) => { e.preventDefault(); dropZone.classList.add('drag'); };
    dropZone.ondragleave = (e) => { e.preventDefault(); dropZone.classList.remove('drag'); };
    dropZone.ondrop = (e) => { e.preventDefault(); dropZone.classList.remove('drag'); uploadImportFiles(e.dataTransfer.files); };
    btnOpenFolders.onclick = () => folderMenu.classList.toggle('open');
    async function openTargetFolder(target) {
      folderMenu.classList.remove('open');
      try {
        const res = await (await fetch('/api/mods/open-folder', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ target })
        })).json();
        folderNotice.textContent = res.ok ? ('Opened: ' + (res.path || target)) : (res.error || 'Failed');
      } catch (e) { folderNotice.textContent = String(e); }
    }

    const statusPctEl = document.getElementById('statusPct');
    const progWrap = document.getElementById('progWrap');
    const progFill = document.getElementById('progFill');
    function fmtBytes(b) {
      if (!b) return '';
      if (b >= 1073741824) return (b / 1073741824).toFixed(2) + ' GB';
      return (b / 1048576).toFixed(1) + ' MB';
    }
    async function poll() {
      try {
        const d = await (await fetch('/api/status')).json();
        statusEl.textContent = d.statusText || 'Ready to play.';
        state.running = !!d.running;
        state.stopping = !!d.stopping;
        if (!state.running) closeEmergencyModal();
        btnPlay.disabled = false;
        btnPlay.classList.toggle('stop', state.running && !state.stopping);
        btnPlay.classList.toggle('stopping', state.running && state.stopping);
        btnPlay.innerHTML = state.running ? (state.stopping ? '&#9632; STOPPING...' : '&#9632; STOP') : '&#9654; PLAY';
        btnPlay.title = state.running ? 'Click to stop gracefully (press Shift for Emergency Stop)' : 'Play Minecraft Bedrock';
        const gpuTxt = d.activeGpu || 'Auto';
        const syncTxt = d.syncStatus || 'Unknown';
        const xboxTxt = (d.xboxAccount && d.xboxAccount.signedIn) ? (d.xboxAccount.gamertag || 'Signed in') : 'Offline';
        if (d.xboxAccount) state.signedIn = !!d.xboxAccount.signedIn;
        const perfWarn = d.gpuWarning || (syncTxt.startsWith('Slow') ? ('Wine Sync: ' + syncTxt) : '');
        if (perfWarn) {
          settingsNotice.style.display = 'block';
          settingsNotice.textContent = perfWarn;
        } else {
          settingsNotice.style.display = 'none';
        }
        detailsMeta.textContent =
          'FREEBEL Launcher v' + (d.version || '1.2.2') + '\\n' +
          'GPU: ' + gpuTxt + (d.gpuWarning ? '\\nGPU Warning: ' + d.gpuWarning : '') + '\\n' +
          'Sync: ' + syncTxt + '\\n' +
          'Discord RPC: ' + (d.discordStatus || 'Idle') + '\\n' +
          'Xbox Live: ' + xboxTxt + (d.xboxAccount && d.xboxAccount.error ? ' (' + d.xboxAccount.error + ')' : '') + '\\n' +
          'Minecraft: ~/.local/share/freebel-launcher/minecraft\\n' +
          'Content: ~/.local/share/freebel-launcher/Content';
        const p = d.progress || {};
        if (state.running || p.active) {
          progWrap.classList.add('active');
          if (p.percent > 0) {
            progFill.classList.remove('indet');
            progFill.style.width = Math.min(100, p.percent).toFixed(1) + '%';
            const sizeTxt = p.totalBytes ? ` (${fmtBytes(p.receivedBytes)} / ${fmtBytes(p.totalBytes)})` : (p.receivedBytes ? ` (${fmtBytes(p.receivedBytes)})` : '');
            statusPctEl.textContent = `${Math.round(p.percent)}%${sizeTxt}`;
          } else {
            progFill.classList.add('indet');
            progFill.style.width = '35%';
            statusPctEl.textContent = p.receivedBytes ? fmtBytes(p.receivedBytes) : '';
          }
        } else {
          progWrap.classList.remove('active');
          statusPctEl.textContent = '';
        }
        if (d.logs && d.logs.length) {
          logsBox.style.display = 'block';
          logsBox.textContent = d.logs.join('\\n');
        }
      } catch {}
    }
    async function startPlayPipeline() {
      if (state.running) return;
      state.running = true;
      state.stopping = false;
      btnPlay.disabled = false;
      btnPlay.classList.add('stop');
      btnPlay.classList.remove('stopping');
      btnPlay.innerHTML = '&#9632; STOP';
      await fetch('/api/play', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          edition: state.edition,
          version: verEl.value,
          discordEnabled: optDiscord.checked
        })
      });
    }
    async function triggerStop(force) {
      if (!state.running) return;
      state.stopping = true;
      btnPlay.classList.remove('stop');
      btnPlay.classList.add('stopping');
      btnPlay.innerHTML = '&#9632; STOPPING...';
      await fetch('/api/stop', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ force: !!force })
      }).catch(() => {});
    }
    btnEmergencyNo.onclick = closeEmergencyModal;
    btnEmergencyYes.onclick = async () => {
      closeEmergencyModal();
      await triggerStop(true);
    };
    window.addEventListener('keydown', (e) => {
      if (e.key === 'Shift' && !e.repeat && state.running && !emergencyStopModal.classList.contains('open')) {
        openEmergencyModal();
      } else if (e.key === 'Escape' && emergencyStopModal.classList.contains('open')) {
        closeEmergencyModal();
      }
    });
    btnPlay.onclick = async (e) => {
      if (state.running) {
        if (e && e.shiftKey) {
          openEmergencyModal();
          return;
        }
        await triggerStop(false);
        return;
      }
      await refreshAuth();
      if (!state.signedIn) {
        promptAuthBox.style.display = 'none';
        authPromptModal.classList.add('open');
        return;
      }
      await startPlayPipeline();
    };
    (async function init() {
      try {
        const s = await (await fetch('/api/settings')).json();
        state.edition = s.edition === 'preview' ? 'preview' : 'release';
        state.selectedVersion = s.selected_version || 'latest';
        state.gpu = s.gpu || 'auto';
        state.renderer = s.renderer || 'auto';
        state.fastGraphics = s.fast_graphics !== false;
        state.mangohud = Boolean(s.mangohud_enabled);
        state.autoUpdateGame = s.auto_update_game !== false;
        state.autoUpdateLauncher = s.auto_update_launcher !== false;
        optDiscord.checked = s.discord_rpc_enabled !== false;
        optFastGfx.checked = state.fastGraphics;
        optMangoHud.checked = state.mangohud;
        optRenderer.checked = state.renderer === 'opengl';
        optAutoMc.checked = state.autoUpdateGame;
        optAutoLauncher.checked = state.autoUpdateLauncher;
        state.installedVersion = s.installed_version || '';
        state.installedEdition = s.installed_edition || '';
      } catch {}
      try {
        const g = await (await fetch('/api/gpus')).json();
        const opts = ['<option value="auto">Auto (Prefer Discrete)</option>'].concat(
          (g.gpus || []).map(c => `<option value="${c.slot}">${c.name} (${c.driver || 'drm'})</option>`)
        );
        optGpu.innerHTML = opts.join('');
        optGpu.value = state.gpu || 'auto';
      } catch {}
      try {
        const v = await (await fetch('/api/bedrock/versions')).json();
        state.release = v.release || [];
        state.preview = v.preview || [];
        if (v.installedVersion) state.installedVersion = v.installedVersion;
        if (v.installedEdition) state.installedEdition = v.installedEdition;
      } catch {}
      renderVersions();
      refreshAuth();
      fetch('/api/update/status').then(r => r.json()).then(renderUpdateUi).catch(() => {});
      poll();
      setInterval(poll, 500);
      setInterval(() => fetch('/api/update/status').then(r => r.json()).then(renderUpdateUi).catch(() => {}), 5000);
    })();
  </script>
</body>
</html>
"""


def _append_log(msg: str) -> None:
    with _STATE_LOCK:
        _STATE["logs"].append(msg)
        if len(_STATE["logs"]) > 200:
            _STATE["logs"] = _STATE["logs"][-200:]
        if not _STATE["running"] or _STATE.get("stopping"):
            return
        if "CloudExperienceHost" in msg:
            _STATE["statusText"] = "Waiting for Microsoft sign-in in the opened window..."
        elif not msg.startswith(("ProtonFixes[", "fsync:", "HTML UI ", "Discord Rich Presence")):
            _STATE["statusText"] = msg


def _set_progress(progress: dict) -> None:
    with _STATE_LOCK:
        _STATE["progress"] = dict(progress)


def _set_gpu(label: str) -> None:
    with _STATE_LOCK:
        _STATE["activeGpu"] = label


def _set_status(text: str, running: bool | None = None) -> None:
    with _STATE_LOCK:
        _STATE["statusText"] = text
        if running is not None:
            _STATE["running"] = running
            if not running:
                _STATE["stopping"] = False
                _STATE["progress"] = dict(_DEFAULT_PROGRESS)


def _run_play_pipeline(payload: dict) -> None:
    try:
        edition = payload.get("edition") or "release"
        version = payload.get("version") or None
        s = load_settings()
        s["edition"] = edition
        if version:
            s["selected_version"] = version
        if "discordEnabled" in payload:
            s["discord_rpc_enabled"] = bool(payload["discordEnabled"])
        save_settings(s)

        if launch.is_stop_requested():
            _set_status("Ready to play.", running=False)
            return

        _set_status("Checking cbl.sh...", running=True)
        cbl_res = cbl_updater.check_and_update_cbl(auto_apply=False)
        _append_log(f"cbl.sh v{cbl_res.get('version')} (updated={cbl_res.get('updated')})")

        if launch.is_stop_requested():
            _set_status("Ready to play.", running=False)
            return

        _set_status(f"Checking Minecraft ({edition}) updates...", running=True)
        sync_res = gamesetup.startup_sync(
            edition_id=edition,
            on_line=_append_log,
            version=version,
            skip_cbl=True,
        )
        _append_log(
            f"Minecraft ready: {sync_res.get('edition')} {sync_res.get('version')} ({sync_res.get('license_mode')})"
        )

        if launch.is_stop_requested():
            _set_status("Ready to play.", running=False)
            return

        _set_status("Launching Minecraft...", running=True)
        started_at = time.monotonic()
        code = launch.launch_game(edition_id=edition, skip_update=True, skip_cbl=True, on_gpu=_set_gpu)
        elapsed = time.monotonic() - started_at
        _append_log(f"Minecraft exited with code {code} after {elapsed:.1f}s.")
        if launch.was_stopped_by_user():
            _set_status("Ready to play.", running=False)
        elif code != 0 or elapsed < 8.0:
            with _STATE_LOCK:
                tail = [
                    line for line in _STATE["logs"]
                    if not line.startswith("Minecraft exited with code")
                    and not line.startswith("ProtonFixes[")
                ]
                hint = tail[-1] if tail else "Open Details to inspect log."
            _set_status(f"Minecraft stopped early (code {code}): {hint}", running=False)
        else:
            _set_status("Ready to play.", running=False)
    except Exception as exc:
        if launch.was_stopped_by_user():
            _set_status("Ready to play.", running=False)
        else:
            _append_log(f"ERROR: {exc}")
            _set_status(f"Error: {exc}", running=False)


def _has_valid_ui(ui_dir: Path) -> bool:
    main_index = (ui_dir / "index.html").resolve()
    if not main_index.is_file():
        return False
    html_text = main_index.read_text(encoding="utf-8", errors="replace")
    script_refs = re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', html_text)
    css_refs = re.findall(r'<link[^>]+href=["\']([^"\']+\.css[^"\']*)["\']', html_text)
    if not script_refs:
        return False
    for ref in script_refs + css_refs:
        clean_ref = ref.split("?", 1)[0].lstrip("/.").lstrip("/")
        if not (ui_dir / clean_ref).is_file() and not (ui_dir / "assets" / Path(clean_ref).name).is_file():
            return False
    return True


def _ui_root() -> Path:
    pkg_root = Path(__file__).resolve().parent.parent
    candidates = [
        pkg_root / "ui",
        pkg_root / "dist",
        pkg_root.parent / "dist",
        DATA / "app" / "ui",
    ]
    for path in candidates:
        if _has_valid_ui(path):
            return path
    for path in candidates:
        if (path / "index.html").is_file():
            return path
    return pkg_root / "ui"


def _logo_fallback() -> Path | None:
    pkg_root = Path(__file__).resolve().parent.parent
    candidates = [
        pkg_root / "data" / "freebel-launcher.png",
        DATA / "app" / "data" / "freebel-launcher.png",
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "256x256" / "apps" / "freebel-launcher.png",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


_EXPLICIT_MIME_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".html": "text/html; charset=utf-8",
}


class _FreebelHandler(BaseHTTPRequestHandler):
    ui_dir: Path = _ui_root()

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_nocache_headers(self) -> None:
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header("Access-Control-Allow-Origin", "*")

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_nocache_headers()
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]

        if path == "/api/status":
            with _STATE_LOCK:
                snapshot = dict(_STATE)
                snapshot["logs"] = list(_STATE["logs"])
                snapshot["progress"] = dict(_STATE["progress"])
            s = load_settings()
            gpu_list = gpus.list_gpus()
            picked = gpus.chosen_gpu(s, gpu_list) or (gpu_list[0] if gpu_list else None)
            if not snapshot.get("activeGpu") and picked is not None:
                snapshot["activeGpu"] = f"{picked.name} ({picked.driver or 'drm'})"
            snapshot["gpuWarning"] = gpus.diagnose_gpu_driver(gpu_list, picked) or ""
            _nt_ok, nt_msg = launch.ntsync_status()
            snapshot["syncStatus"] = nt_msg
            snapshot["xboxAccount"] = {
                "signedIn": auth.msa_signed_in(),
                "gamertag": auth.msa_gamertag() or "",
                "error": auth.last_preauth_error(),
            }
            snapshot["cblVersion"] = cbl_updater.local_cbl_version()
            snapshot["discordStatus"] = discord.get_last_status() if s.get("discord_rpc_enabled", True) else "Disabled in Settings"
            snapshot["version"] = VERSION
            snapshot["installedVersion"] = s.get("installed_version", "")
            snapshot["minecraftDir"] = str(GAMES)
            snapshot["contentDir"] = str(CONTENT)
            try:
                from . import mods
                snapshot["modsDir"] = str(mods.ensure_mods_symlink())
            except Exception:
                snapshot["modsDir"] = str(DATA / "com.mojang")
            self._send_json(snapshot)
            return

        if path == "/api/settings":
            self._send_json(load_settings())
            return

        if path == "/api/gpus":
            s = load_settings()
            gpu_list = gpus.list_gpus()
            picked = gpus.chosen_gpu(s, gpu_list) or (gpu_list[0] if gpu_list else None)
            with _STATE_LOCK:
                active = _STATE.get("activeGpu") or (f"{picked.name} ({picked.driver or 'drm'})" if picked else "")
            self._send_json({
                "selected": s.get("gpu", "auto"),
                "active": active,
                "gpus": [
                    {
                        "slot": g.slot,
                        "name": g.name,
                        "driver": g.driver,
                        "bootVga": g.boot_vga,
                        "integrated": g.integrated,
                    }
                    for g in gpu_list
                ],
            })
            return

        if path == "/api/auth/status":
            self._send_json(_LOGIN_SESSION.snapshot())
            return

        if path == "/api/stats":
            self._send_json(stats.get_summary())
            return

        if path == "/api/update/status":
            self._send_json(self_update.get_status())
            return

        if path == "/api/bedrock/versions":
            s = load_settings()
            try:
                rel = games.list_versions("release")[:12]
            except Exception:
                rel = []
            try:
                prev = games.list_versions("preview")[:12]
            except Exception:
                prev = []
            self._send_json({
                "fetchedAt": 0,
                "winegdkRev": WINEGDK_BUILD_REV,
                "xodusRev": XODUS_REV,
                "installedEdition": s.get("installed_edition", ""),
                "installedVersion": s.get("installed_version", ""),
                "latestRelease": rel[0]["version"] if rel else "",
                "latestPreview": prev[0]["version"] if prev else "",
                "release": [
                    {
                        "version": v["version"],
                        "edition": "release",
                        "channel": "Release",
                        "sourceHost": "assets1.xboxlive.com",
                        "packageType": "MSIXVC (GDK)",
                        "trialSupported": True,
                        "installed": bool(v.get("installed")),
                    }
                    for v in rel
                ],
                "preview": [
                    {
                        "version": v["version"],
                        "edition": "preview",
                        "channel": "Preview",
                        "sourceHost": "assets1.xboxlive.com",
                        "packageType": "MSIXVC (GDK)",
                        "trialSupported": True,
                        "installed": bool(v.get("installed")),
                    }
                    for v in prev
                ],
                "source": "live" if rel else "fallback",
            })
            return

        # Direct fallback for logo asset
        if path.endswith("Freebel_Launcher_Logo_46f09975.png") or path.endswith("freebel-launcher.png"):
            ui_logo = (self.ui_dir / path.lstrip("/")).resolve()
            logo_file = ui_logo if ui_logo.is_file() else _logo_fallback()
            if logo_file and logo_file.is_file():
                content = logo_file.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(content)))
                self._send_nocache_headers()
                self.end_headers()
                self.wfile.write(content)
                return

        # Static asset files (.js, .css, .png, etc.)
        if path.startswith("/assets/") or Path(path).suffix in (".js", ".css", ".png", ".svg", ".ico", ".woff", ".woff2", ".json", ".map"):
            rel = path.lstrip("/")
            target = (self.ui_dir / rel).resolve()
            if not target.is_file():
                alt = (self.ui_dir / "assets" / Path(path).name).resolve()
                if alt.is_file():
                    target = alt
            if target.is_file() and str(target).startswith(str(self.ui_dir.resolve())):
                ext = target.suffix.lower()
                ctype = _EXPLICIT_MIME_TYPES.get(ext) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
                content = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(content)))
                self._send_nocache_headers()
                self.end_headers()
                self.wfile.write(content)
                return
            self.send_response(404)
            self.end_headers()
            return

        # Main HTML page: check if ui/index.html is intact and all its scripts/styles exist
        main_index = (self.ui_dir / "index.html").resolve()
        if _has_valid_ui(self.ui_dir):
            content = main_index.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self._send_nocache_headers()
            self.end_headers()
            self.wfile.write(content)
            return

        body = _FALLBACK_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_nocache_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        global _LOGIN_SESSION
        path = self.path.split("?", 1)[0]

        if path == "/api/mods/import":
            import base64
            from urllib.parse import unquote
            from . import mods

            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                self._send_json({"ok": False, "error": "Empty upload."}, status=400)
                return
            if length > 512 * 1024 * 1024:
                self._send_json({"ok": False, "error": "File too large (max 512 MB)."}, status=413)
                return

            raw = self.rfile.read(length)
            header_name = unquote(self.headers.get("X-File-Name") or "").strip()
            ctype = (self.headers.get("Content-Type") or "").lower()
            try:
                if "application/json" in ctype and not header_name:
                    data = json.loads(raw.decode("utf-8"))
                    if data.get("path"):
                        res = mods.import_pack(Path(data["path"]))
                    else:
                        fname = str(data.get("filename") or "pack.mcpack")
                        b64 = str(data.get("dataBase64") or "")
                        res = mods.import_pack_bytes(fname, base64.b64decode(b64))
                else:
                    fname = Path(header_name or "pack.mcpack").name
                    res = mods.import_pack_bytes(fname, raw)
                self._send_json(res)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
            return

        try:
            payload = self._read_json()
        except Exception:
            payload = {}

        if path == "/api/settings":
            s = load_settings()
            for key in (
                "edition",
                "selected_version",
                "discord_rpc_enabled",
                "discord_app_id",
                "gpu",
                "renderer",
                "fast_graphics",
                "mangohud_enabled",
                "auto_update_game",
                "auto_update_launcher",
            ):
                if key in payload:
                    s[key] = payload[key]
            if "selectedVersion" in payload:
                s["selected_version"] = payload["selectedVersion"]
            if "discordAppId" in payload:
                s["discord_app_id"] = str(payload["discordAppId"] or "").strip()
            save_settings(s)
            self._send_json({"ok": True, "settings": s})
            return

        if path == "/api/discord/test":
            s = load_settings()
            edition = str(payload.get("edition") or s.get("edition") or "release")
            ver = str(payload.get("version") or s.get("selected_version") or "latest")
            custom_id = str(payload.get("customAppId") if "customAppId" in payload else s.get("discord_app_id") or "").strip()
            res = discord.test_connection(edition_id=edition, custom_app_id=custom_id, version=ver)
            self._send_json(res)
            return

        if path == "/api/auth/login":
            self._send_json(_LOGIN_SESSION.start(restart=bool(payload.get("restart"))))
            return

        if path == "/api/auth/logout":
            auth.msa_logout(PFX)
            _LOGIN_SESSION = auth.DeviceCodeLoginSession()
            self._send_json(_LOGIN_SESSION.snapshot())
            return

        if path == "/api/play":
            with _STATE_LOCK:
                if _STATE["running"]:
                    self._send_json({"ok": True, "alreadyRunning": True})
                    return
                _STATE["running"] = True
                _STATE["stopping"] = False
                _STATE["logs"] = []
                _STATE["statusText"] = "Starting..."
                _STATE["progress"] = dict(_DEFAULT_PROGRESS)
            launch.reset_stop_state()
            threading.Thread(target=_run_play_pipeline, args=(payload,), daemon=True).start()
            self._send_json({"ok": True})
            return

        if path == "/api/stop":
            force = bool(payload.get("force"))
            with _STATE_LOCK:
                if _STATE["running"]:
                    _STATE["stopping"] = True
                    _STATE["statusText"] = (
                        "Emergency stopping Minecraft..." if force else "Stopping Minecraft..."
                    )
            res = launch.request_stop(force=force)
            self._send_json(res)
            return

        if path == "/api/mods/open-folder":
            try:
                from . import mods
                target = str(payload.get("target") or "data")
                opened, folder = mods.open_folder(target)
                self._send_json({"ok": True, "opened": opened, "path": str(folder), "target": target})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)
            return

        if path == "/api/stats/reset":
            self._send_json(stats.reset_stats())
            return

        if path == "/api/update/check":
            res = self_update.check_for_update()
            if payload.get("autoApply") and res.get("updateAvailable"):
                res = self_update.apply_update()
            self._send_json(res)
            return

        if path == "/api/update/apply":
            res = self_update.apply_update()
            self._send_json(res)
            return

        if path == "/api/update/restart":
            self._send_json({"ok": True, "restarting": True})
            threading.Timer(0.25, self_update.restart_launcher).start()
            return

        self._send_json({"ok": False, "error": "Unknown endpoint"}, status=404)


def start_server() -> tuple[ThreadingHTTPServer, int]:
    set_log_listener(_append_log)
    set_progress_listener(_set_progress)
    _FreebelHandler.ui_dir = _ui_root()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FreebelHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    threading.Thread(target=self_update.check_and_auto_update, daemon=True).start()
    file_only("INFO", f"HTML UI backend listening at http://127.0.0.1:{port} (ui={_FreebelHandler.ui_dir})")
    return server, port
