import {
  DEL_ITEMS, bindCleanupUI, loadDelItems, renderCleanupLanguage, showCleanupDone, uninstallPending
} from './cleanup.js';
import { LANG, currentLang, setLang, t } from './i18n.js';
import {
  PROFILES, applyConfig, bindMappingUI, buildPad, configLoaded, loadConfig,
  loadProfiles, onKeyEvent, renderMappingLanguage, setRemoteAddr
} from './mapping.js';
import {
  $, $$, api, appendLog, appendResultLine, applyTheme, bindLogUI, currentTheme,
  el, renderPageTitle, renderThemeNow, showPage, toast
} from './ui.js';

// 静态节点回填：textContent / innerHTML / placeholder / title
function applyStaticI18n() {
  $$('[data-i18n]').forEach(function (n) {
    var k = n.getAttribute('data-i18n');
    if (k) n.textContent = t(k);
  });
  $$('[data-i18n-html]').forEach(function (n) {
    var k = n.getAttribute('data-i18n-html');
    if (k) n.innerHTML = t(k);
  });
  $$('[data-i18n-placeholder]').forEach(function (n) {
    var k = n.getAttribute('data-i18n-placeholder');
    if (k) n.setAttribute('placeholder', t(k));
  });
  $$('[data-i18n-title]').forEach(function (n) {
    var k = n.getAttribute('data-i18n-title');
    if (k) n.setAttribute('title', t(k));
  });
}

// 换语言 = 回填静态节点 + 重渲染所有依赖语言的动态部分（不刷新页面就生效）
function applyLang() {
  document.documentElement.setAttribute('lang', LANG === 'zh' ? 'zh-CN' : 'en');
  document.title = t('appTitle');
  applyStaticI18n();

  var sel = $('#langSel');
  if (sel) sel.value = LANG;
  applyConn();
  renderPageTitle();
  renderMappingLanguage();
  renderThemeNow();
  renderCleanupLanguage();
  if (state || stateTried) renderState();   // 里面有依赖横幅 / 千问状态 / 设置页联动
  var le = $('.log-empty');
  if (le) le.textContent = t('log.empty');
}

// 告诉后端界面语言（它据此换自己发的中文/英文消息）；失败不影响界面
function notifyLang(lang) {
  api('/api/action', { method: 'POST', body: JSON.stringify({ action: 'set-lang', lang: lang }) });
}

function changeLang(lang) {
  setLang(lang, true);
  applyLang();
  notifyLang(LANG);
  toast(t(LANG === 'en' ? 'toast.langEn' : 'toast.langZh'));
}

/* ==================== 运行时状态 ==================== */
var state = null;          // /api/state
var stateTried = false;    // 是否至少读过一次状态（决定"无法连接"文案能不能显示）
var jobTimer = null;
var activeJob = null;

/* ==================== 状态渲染 ==================== */
// 连接状态：只记 key，换语言时按 key 重新取词（不然会停在旧语言）
var connKind = 'idle';
var connKey = 'conn.connecting';

function applyConn() {
  var c = $('#conn');
  if (c) c.className = 'conn ' + connKind;
  var tx = $('#connText');
  if (tx) tx.textContent = t(connKey);
}

function setConn(kind, key) {
  connKind = kind;
  connKey = key;
  applyConn();
}

function dot(cls) {
  var d = el('span', 'dot' + (cls ? ' ' + cls : ''));
  return d;
}

function srow(label, node) {
  var r = el('div', 'srow');
  r.appendChild(el('span', 'k', label));
  var v = el('span', 'v');
  if (typeof node === 'string') v.textContent = node; else v.appendChild(node);
  r.appendChild(v);
  return r;
}

function renderState() {
  var s = state;
  var rows = $('#stateRows');
  var heroPill = $('#heroPill'), heroText = $('#heroText'), heroMeta = $('#heroMeta');
  rows.innerHTML = '';

  if (!s) {
    heroPill.className = 'pill bad';
    heroPill.textContent = t('hero.noConn');
    heroText.textContent = t('hero.noConnText');
    heroMeta.textContent = t('hero.noConnMeta');
    rows.appendChild(srow(t('st.client'), t('row.clientDown')));
    rows.appendChild(srow(t('row.next'), t('row.nextStep')));
    setConn('off', 'conn.idle');
    renderDeps(null);
    renderSetup(null);
    renderCable(null);
    return;
  }

  var running = !!s.running;
  heroPill.className = 'pill ' + (running ? 'ok' : 'bad');
  heroPill.textContent = running ? t('st.running') : t('st.stopped');
  heroText.textContent = running ? t('hero.runningText') : t('hero.stoppedText');
  var meta = [];
  if (s.remote_addr) meta.push(t('hero.remote', s.remote_addr));
  if (s.versions && s.versions.python) meta.push('Python ' + s.versions.python);
  heroMeta.textContent = meta.length ? meta.join(' · ') : t('hero.noRemote');

  var voice = s.voice || {};
  var keys = s.keys || {};

  var v = el('span');
  v.appendChild(dot(voice.ready ? 'ok' : 'warn'));
  v.appendChild(el('span', null, voice.ready ? t('st.ready') : t('st.notReady')));
  if (voice.note) v.appendChild(el('span', 'sub', voice.note));
  rows.appendChild(srow(t('st.voice'), v));

  var kv = el('span');
  kv.appendChild(dot(keys.ready ? 'ok' : 'bad'));
  kv.appendChild(el('span', null, keys.ready ? t('st.ready') : t('st.notReady')));
  if (typeof keys.blocked_count === 'number') {
    kv.appendChild(el('span', 'sub', t('st.blocked', keys.blocked_count)));
  }
  if (keys.note) kv.appendChild(el('span', 'sub', keys.note));
  rows.appendChild(srow(t('st.keys'), kv));

  rows.appendChild(srow(t('st.client'), running ? t('st.running') : t('st.stopped')));
  rows.appendChild(srow(t('st.remoteAddr'), s.remote_addr || t('st.notSet')));

  var btv = el('span');
  var connected = !!(voice.connected);
  btv.appendChild(dot(running && connected ? 'ok' : (running ? 'warn' : 'bad')));
  btv.appendChild(el('span', null, connected ? t('st.connected') : t('st.disconnected')));
  rows.appendChild(srow(t('st.bt'), btv));

  rows.appendChild(srow(t('st.autostart'), s.autostart ? t('st.on') : t('st.off')));
  // Frida 残留 = UAC 会不会反复弹的根源。不显示的话，用户只会看到"又弹框了"。
  var fl = s.frida_leftovers;
  if (fl && (fl.services || fl.helpers) && !s.elevated) {
    var flv = el('span');
    flv.appendChild(dot('warn'));
    flv.appendChild(el('span', null, t('st.fridaVal', fl.services, fl.helpers)));
    var frow = srow(t('st.frida'), flv);
    frow.title = t('st.fridaTip');
    rows.appendChild(frow);
  }
  if (s.versions && s.versions.python) {
    // 顺带说清依赖是从哪来的：离线全量包跑的是自带 runtime，不是系统 Python / .venv
    rows.appendChild(srow('Python', s.versions.python +
      (s.versions.runtime ? t('st.runtime', s.versions.runtime) : '')));
  }

  renderDeps(s.deps);
  renderSetup(s);
  renderQwen(s);
  renderCable(s.cable);

  if (running) setConn('on', 'conn.connected');
  else setConn('idle', 'conn.idle');

  // 设置页少量联动
  var py = $('#pyVal');
  if (py) {
    py.textContent = (s.versions && s.versions.python)
      ? s.versions.python + (s.versions.runtime ? t('st.runtime', s.versions.runtime) : '')
      : '—';
  }
  var ver = $('#verVal');
  if (ver) ver.textContent = (s.versions && s.versions.app) ? ('v' + s.versions.app) : '—';
  var home = $('#homeVal');
  if (home) {
    home.textContent = s.home || '—';
    home.title = t('st.homeTip');
  }
  var asw = $('#autostart');
  if (asw && document.activeElement !== asw) asw.checked = !!s.autostart;
}

/* 千问「允许注入」这块的状态显示。
   规矩：**没装千问就别摆按钮**（点了没反应的按钮比不摆更糟，用户会以为程序坏了）；
   装了就明确告诉他现在是开还是关、以及"下次启动会自动打开"。 */
function renderQwen(s) {
  var hint = $('#qwenState'), btn = $('#btnQwen');
  if (!hint || !btn) return;
  var inst = s.qwen_installed !== false;      // 后端没给这个字段时按"装了"处理
  var on = !!s.qwen_flag;
  var optout = !!s.qwen_optout;
  hint.hidden = false;
  if (!inst) {
    hint.textContent = t('qwen.noIme');
    btn.hidden = true;
    return;
  }
  btn.hidden = false;
  if (on) {
    hint.textContent = t('qwen.on');
    btn.textContent = t('qwen.reopen');
  } else if (optout) {
    hint.textContent = t('qwen.optout');
    btn.textContent = t('qwen.open');
  } else {
    hint.textContent = t('qwen.off');
    btn.textContent = t('qwen.open');
  }
}

/* ==================== 首页「首次准备」清单 ====================
   用户的原话：把「虚拟声卡安装、开机自启动、一键优化、注入千问」都摆到首页来。
   这五件事原来散在「设置」页的四个卡片里 —— 新用户根本不知道要去找，于是
   "按了语音键没反应""方向键没反应""怎么又弹 UAC"全变成了猜谜。
   所以：固定顺序（必需的在前面）、每项一个按钮，且按钮跟设置页**走同一条路径**
   （直接复用 installDeps / installCableNow / doAction，不另写一套）。 */
function renderSetup(s) {
  var box = $('#setupRows');
  if (!box) return;
  var hint = $('#setupHint');
  box.innerHTML = '';
  if (!s) {
    box.appendChild(srow(t('setup.title'), t('row.loading')));
    if (hint) hint.textContent = '';
    return;
  }
  var deps = s.deps || {};
  var cable = s.cable || {};
  var done = 0;

  function add(name, must, ok, stateText, btnText, onclick, tip, tagText) {
    if (ok) done++;
    var k = el('span', 'k');
    k.appendChild(el('span', null, name));
    k.appendChild(el('span', 'setup-tag' + (must ? ' must' : ''),
                     tagText || (must ? t('setup.must') : t('setup.opt'))));
    var v = el('span', 'v');
    v.appendChild(dot(ok ? 'ok' : 'bad'));
    v.appendChild(el('span', null, stateText));
    if (btnText) {
      var b = el('button', 'btn sm');
      b.type = 'button';
      b.textContent = btnText;
      b.addEventListener('click', function () { onclick(b); });
      v.appendChild(b);
    }
    var row = el('div', 'srow');
    row.appendChild(k);
    row.appendChild(v);
    if (tip) row.title = tip;
    box.appendChild(row);
  }

  // ① 运行依赖。判定用 deps.ok（**基础依赖**）而不是"连 frida 一起齐" ——
  //    frida 是可选项，为它把一整行标红会把人逼着去下不需要的东西；
  //    缺它的时候只在文字里说一句（「按键映射还差 frida（可选）」）。
  //    标签特意写「语音必需」而不是笼统的「必需」—— 免得被读成"按键映射也必需"。
  var baseMiss = Array.isArray(deps.missing) ? deps.missing.length : 0;
  var keyMiss = Array.isArray(deps.missing_keys) ? deps.missing_keys.length : 0;
  add(t('setup.deps'), true, !!deps.ok,
      deps.ok ? (keyMiss ? t('setup.depsKeysBad') : t('setup.depsOk'))
              : t('setup.depsBad', baseMiss + keyMiss, baseMiss, keyMiss),
      t('setup.depsBtn'), function () {
        installDeps('install-all', t('setup.depsBtn'));
      }, null, t('setup.mustVoice'));

  // ② 虚拟声卡（语音的物理前提）。三种状态分开说，别把"注册表里有"当"能用"：
  //    设备禁用 / 只装了半边 / 卸载残留 / 刚装完没重启 —— 都会是 registered 但没有设备，
  //    这时该让人"重启一次或重装"，而不是显示"已装 ✓"然后语音一直没声音。
  var cableKnown = (typeof cable.installed === 'boolean'
                    || typeof cable.registered === 'boolean');
  var cableOk = !!cable.installed;
  var cableGhost = !cableOk && !!cable.registered;
  add(t('cable.row'), true, cableOk,
      !cableKnown ? t('cable.unknown')
                  : (cableOk ? t('setup.cableOk')
                             : (cableGhost ? t('setup.cableGhost') : t('setup.cableBad'))),
      cableOk ? null : t('setup.cableBtn'),
      function () { installCableNow(); },
      cableOk ? (cable.device || '') : '');

  // ③ 千问「允许注入」。没装千问就不摆按钮（点了没反应的按钮比不摆更糟）。
  if (s.qwen_installed === false) {
    add(t('setup.qwen'), false, false, t('setup.qwenNoIme'), null, null);
  } else {
    add(t('setup.qwen'), false, !!s.qwen_flag,
        s.qwen_flag ? t('setup.qwenOk')
                    : (s.qwen_optout ? t('setup.qwenOptout') : t('setup.qwenBad')),
        s.qwen_flag ? t('setup.qwenReopen') : t('setup.qwenBtn'),
        function () {
          doAction({ action: 'qwen-inject' }, $('#voiceResult'), t('act.qwenInject'))
            .then(function () { setTimeout(loadState, 900); });
        });
  }

  // ④ 开机自启
  add(t('setup.boot'), false, !!s.autostart,
      s.autostart ? t('setup.bootOk') : t('setup.bootBad'),
      s.autostart ? t('setup.bootOff') : t('setup.bootOn'),
      function () {
        doAction({ action: 'autostart', on: !s.autostart }).then(function (r) {
          if (r && r.ok) setTimeout(loadState, 500);
        });
      });

  // ⑤ 一键优化：做了之后 Frida 不再弹 UAC（开机自启走最高权限计划任务）
  add(t('setup.uac'), false, !!s.optimized,
      s.optimized ? t('setup.uacOk') : t('setup.uacBad'),
      s.optimized ? null : t('setup.uacBtn'),
      function () {
        doAction({ action: 'setup-elevated' }, $('#checkBox'), t('act.optimize'))
          .then(function (r) { if (r && r.ok) setTimeout(loadState, 2000); });
      });

  // 必需项是前 5 项（运行依赖/声卡/千问注入/自启/一键优化）；后面那行"按键映射依赖"
  // 是可选项、装不装都不影响"准备好的"判定，所以用 >= 5 而不是 == 5。
  if (hint) hint.textContent = (done >= 5) ? t('setup.allDone') : t('setup.hint');
}

function renderDeps(deps) {
  var box = $('#depsRows');
  var banner = $('#depBanner');
  var btn = $('#depBannerBtn'), btn2 = $('#depBannerBtn2');
  var title = $('#depBannerTitle');
  box.innerHTML = '';
  btn2.hidden = true;
  if (!deps) {
    box.appendChild(srow(t('row.deps'), t('dep.unknown')));
    banner.hidden = true;
    return;
  }
  var missing = Array.isArray(deps.missing) ? deps.missing : [];
  // 旧后端不给 cable_ok 时按"有"处理，别把横幅误报成缺虚拟声卡
  var cableOk = deps.cable_ok !== false;
  var v = el('span');
  v.appendChild(dot(deps.ok ? 'ok' : 'bad'));
  v.appendChild(el('span', null, deps.ok ? t('dep.ok') : t('dep.missing', missing.length)));
  box.appendChild(srow(t('dep.check'), v));

  // ★ 状态机：真缺 / 装好了没生效 / 只差可选的按键映射 / 齐全
  //   —— 新用户只会点横幅上那一个按钮，所以四种情况必须给不同的话和不同的按钮，
  //     不能让他自己去设置页翻第二个按钮（这正是"装了但方向键没反应"的来源）。
  if (deps.restart_needed) {
    box.appendChild(srow(t('dep.action'), t('dep.needRestart')));
    title.textContent = t('dep.restartTitle');
    $('#depBannerText').textContent = t('dep.restartText');
    btn.textContent = t('dep.restartBtn');
    btn.dataset.actb = 'restart-app';
    banner.hidden = false;
    return;
  }
  if (!deps.ok) {
    box.appendChild(srow(t('dep.missingLabel'), missing.join(t('listSep'))));
    title.textContent = t('dep.missingTitle');
    $('#depBannerText').textContent = t('dep.missingText', missing.join(t('listSep')));
    // ★ 蓝色主按钮（#depBannerBtn 自带 primary）必须给「全部安装」。
    //   主按钮不能放"只装语音依赖"：那样最推荐的动作用白按钮显示、
    //   可选动作反倒最显眼 —— 新用户会只装一半，然后发现方向键没反应。
    btn.textContent = t('dep.allBtn');
    btn.dataset.actb = 'install-all';
    btn2.hidden = false;
    btn2.textContent = t('dep.voiceOnlyBtn');
    btn2.dataset.actb = 'install-deps';
    banner.hidden = false;
    return;
  }
  if (!cableOk) {
    // Python 依赖好了，但虚拟声卡不在 —— 语音的物理前提，装它只要 1.3MB（包内带了），
    // 所以这里说清楚"这是最后一件必须做的事"。
    box.appendChild(srow(t('cable.row'), t('cable.missing')));
    title.textContent = t('dep.cableTitle');
    $('#depBannerText').textContent = t('dep.cableText');
    btn.textContent = t('dep.cableBtn');
    btn.dataset.actb = 'install-cable';
    banner.hidden = false;
    return;
  }
  if (deps.cable_ghost) {
    // 注册表里还有、但枚举不到可用设备（典型：刚卸完还没重启 / 驱动被禁用 / 只装了半边）。
    // ★ 这种状态**语音同样是坏的**，横幅不能沉默；但该说的不是"点安装"，
    //   而是"先重启一次"。以前这里不出横幅 —— 用户会以为一切正常，然后一直没声音。
    // ★★ 重启过还是这样、点安装器里的 Install Driver 也没反应，就是**残留挡住了重装**：
    //   这时候要多给一个「清除残留」按钮（清完重启再装），否则用户会卡死在这里。
    box.appendChild(srow(t('cable.row'), t('cable.ghost')));
    title.textContent = t('dep.cableGhostTitle');
    $('#depBannerText').textContent = t('dep.cableGhostText');
    btn.textContent = t('dep.cableGhostBtn');
    btn.dataset.actb = 'install-cable';
    btn2.textContent = t('dep.cableGhostBtn2');
    btn2.dataset.actb = 'clean-cable-residue';
    btn2.hidden = false;
    banner.hidden = false;
    return;
  }
  if (!deps.keys_ok) {
    // 基础依赖好了，只差可选的 frida —— 主动提醒，别让人以为"按键坏了"
    box.appendChild(srow(t('dep.keysLabel'), t('dep.keysRow')));
    title.textContent = t('dep.keysTitle');
    $('#depBannerText').textContent = t('dep.keysText');
    btn.textContent = t('dep.keysBtn');
    btn.dataset.actb = 'install-keys';
    banner.hidden = false;
    return;
  }
  banner.hidden = true;
}

/* ==================== SSE ==================== */
function connectSSE() {
  var es;
  try { es = new EventSource('/api/events'); } catch (e) { return; }
  es.onopen = function () {
    if (state && state.running) setConn('on', 'conn.connected');
    else setConn('idle', 'conn.idle');
  };
  es.onerror = function () {
    setConn('off', 'conn.down');
  };
  es.onmessage = function (e) {
    var m;
    try { m = JSON.parse(e.data); } catch (err) { return; }
    if (!m || !m.ev) return;
    if (m.ev === 'log') {
      appendLog(m.line || '');
    } else if (m.ev === 'uninstalled') {
      // 后端清理完、即将自我结束前推的事件
      showCleanupDone(m.msg, m.failed, m.kills_client);
    } else if (m.ev === 'key') {
      onKeyEvent(m.id, !!m.down);
    } else if (m.ev === 'state') {
      if (m.state) {
        state = m.state;
        renderState();
        // 若 state 里带了 config，也以后端为准
        // ★ 必须校验形状：`config` 不是对象时 normalizeConfig() 会把前端配置清成
        //   空默认值并把 configLoaded 置真 —— 之后用户点「保存设置」就会拿空配置
        //   覆盖后端（丢按键映射和蓝牙地址）。fetch 那条路径本来就有这个校验，
        //   SSE 这条漏了。（state_snapshot 目前并不带 config，所以这是个埋着的雷。）
        if (m.state.config && typeof m.state.config === 'object') {
          applyConfig(m.state.config);
        }
      }
    } else if (m.ev === 'job') {
      appendLog('[' + (m.job || 'task') + '] ' + (m.line || ''), 'job');
      if (m.done) appendLog('[' + (m.job || 'task') + '] ' + t('job.ended'), 'job');
    }
  };
}

/* ==================== 任务轮询 ==================== */
function startJob(jobId, box, title) {
  if (jobTimer) { clearInterval(jobTimer); jobTimer = null; }
  activeJob = jobId;
  box.hidden = false;
  box.innerHTML = '';
  var head = el('div', 'result-line result-head', (title || t('job.task')) + t('job.running'));
  box.appendChild(head);
  var seen = 0;
  var tick = function () {
    api('/api/job?id=' + encodeURIComponent(jobId)).then(function (r) {
      if (!r) return;
      var lines = Array.isArray(r.lines) ? r.lines : [];
      for (var i = seen; i < lines.length; i++) appendResultLine(box, lines[i]);
      seen = lines.length;
      if (r.done) {
        clearInterval(jobTimer);
        jobTimer = null;
        activeJob = null;
        head.textContent = (title || t('job.task')) + t('job.done');
        // 装完依赖后，把「下一步该干什么」直接说出来，别让用户自己猜
        api('/api/state').then(function (st) {
          state = (st && typeof st === 'object' && 'running' in st) ? st : state;
          stateTried = true;
          renderState();
          var d = (st && st.deps) || {};
          if (d.ok && d.restart_needed) {
            head.textContent += t('job.restartHint');
            toast(t('job.toastRestart'));
          } else if (d.ok && d.keys_ok) {
            toast(t('job.toastAllReady'));
          } else if (d.ok) {
            toast(t('job.toastVoiceReady'));
          } else {
            toast(t('job.toastDone'));
          }
        });
      }
    });
  };
  jobTimer = setInterval(tick, 800);
  tick();
}

/* ==================== 动作 ==================== */
function doAction(payload, box, title) {
  return api('/api/action', { method: 'POST', body: JSON.stringify(payload) }).then(function (r) {
    if (r && r.ok) {
      if (r.msg) toast(r.msg);
      if (r.job && box) startJob(r.job, box, title || t('act.installDeps'));
    } else {
      toast((r && r.msg) || t('toast.opFail'), true);
    }
    return r;
  });
}

function actionStart(kind) {
  var label = { start: t('act.start'), stop: t('act.stop'), restart: t('act.restart') }[kind] || kind;
  doAction({ action: kind }).then(function (r) {
    if (r && r.ok) setTimeout(loadState, 900);
    else toast(t('act.fail', label), true);
  });
}

/* ==================== 状态轮询 ==================== */
function loadState() {
  return api('/api/state').then(function (r) {
    state = (r && typeof r === 'object' && 'running' in r) ? r : null;
    stateTried = true;
    renderState();
    // 清理中却读不到状态 = 客户端已经被清理脚本结束了 → 弹完成提示
    if (!state && uninstallPending) showCleanupDone();
    return state;
  });
}

/* ==================== 虚拟声卡（语音的物理前提） ====================
   state.cable = { installed, device, bundled, url, home }
   ⚠ 后端可能还没有这个字段（老客户端 / 冒烟测试的桩数据）→ 按"未知"渲染，不能崩。
   铁律：这里不放任何外部资源，官网 / 下载只是普通链接，点不点、下不下都由用户决定。 */
function cableLink(href, text) {
  // ★ 只允许 http/https。这两个 href 是后端给的值（cable.home / cable.url），
  //   原样赋给 a.href 的话，后端一旦给了 `javascript:` / `data:` 就是一个
  //   "点一下执行脚本"的落点。白名单比黑名单靠谱，而且这里本来就只需要网页链接。
  var url = String(href || '');
  if (!/^https?:\/\//i.test(url)) return el('span', 'lnk', text);
  var a = el('a', 'lnk', text);
  a.href = url;
  a.target = '_blank';
  a.rel = 'noreferrer noopener';
  return a;
}

function setText(sel, text) {
  var n = $(sel);
  if (n) n.textContent = text || '';
}

function renderCable(c) {
  var rows = $('#cableRows'), btn = $('#btnInstallCable');
  if (!rows) return;
  var unknown = !c || typeof c.installed !== 'boolean';
  var installed = !unknown && !!c.installed;
  var bundled = !!(c && c.bundled);
  var device = (c && c.device) || 'CABLE Output (VB-Audio Virtual Cable)';
  var home = (c && c.home) || 'https://vb-audio.com/Cable/';
  var url = (c && c.url) || '';

  rows.innerHTML = '';
  var ghost = !installed && !!(c && c.registered);
  var v = el('span');
  v.appendChild(dot(unknown ? 'warn' : (installed ? 'ok' : (ghost ? 'warn' : 'bad'))));
  v.appendChild(el('span', null,
    unknown ? t('cable.unknown')
            : (installed ? t('cable.installed') : (ghost ? t('cable.ghost') : t('cable.missing')))));
  if (installed) v.appendChild(el('span', 'sub', device));
  rows.appendChild(srow(t('cable.row'), v));

  // 已装：按钮置灰（留着比藏起来更让人明白"这步已经过了"）
  if (btn) {
    btn.disabled = installed;
    btn.textContent = t('cable.btn');
  }
  setText('#cableHint', installed ? t('cable.inUse')
    : (unknown ? t('cable.unknownHint') : t('cable.noSound')));
  setText('#cableHow', installed ? ''
    : (unknown ? t('cable.howUnknown') : (bundled ? t('cable.bundled') : t('cable.download'))));
  setText('#cableUac', installed ? '' : t('cable.uac'));   // 点之前就把 UAC 说清楚
  setText('#cableNext', installed ? t('cable.nextInstalled') : t('cable.next'));

  // 手动下载入口：装不上 / 不想用按钮时的退路
  var manual = $('#cableManual');
  if (manual) {
    manual.innerHTML = '';
    if (!installed) {
      manual.appendChild(el('span', null, t('cable.manualPrefix')));
      manual.appendChild(cableLink(home, t('cable.linkHome')));
      if (url) {
        manual.appendChild(el('span', null, t('cable.manualOr')));
        manual.appendChild(cableLink(url, t('cable.linkDownload')));
      }
    }
  }
}

/* ==================== 设置页渲染 ==================== */
function renderScanResult(r) {
  var list = $('#scanList');
  var msg = $('#scanMsg');
  list.innerHTML = '';
  if (!r) { toast(t('toast.scanFail'), true); return; }
  var data = Array.isArray(r.data) ? r.data : null;
  if (!data || !data.length) {
    list.hidden = true;
    msg.hidden = false;
    msg.innerHTML = '';
    appendResultLine(msg, r.msg || t('toast.scanNone'));
    return;
  }
  msg.hidden = true;
  list.hidden = false;
  data.forEach(function (item) {
    var val, txt;
    if (typeof item === 'string') { val = item; txt = item; }
    else {
      val = item.addr || item.address || item.mac || item.id || item.value || JSON.stringify(item);
      txt = item.name || item.label || item.title || val;
    }
    var b = el('button', 'scan-item');
    b.type = 'button';
    b.appendChild(el('span', 'scan-name', String(txt)));
    b.appendChild(el('span', 'scan-addr', String(val)));
    b.addEventListener('click', function () {
      $('#remoteAddr').value = val;
      setRemoteAddr(val);
      toast(t('toast.filled', val));
    });
    list.appendChild(b);
  });
}

function renderGenericResult(box, r) {
  box.hidden = false;
  box.innerHTML = '';
  if (!r) { appendResultLine(box, t('toast.backendDown')); return; }
  if (r.msg) appendResultLine(box, r.msg, 'result-head');
  if (Array.isArray(r.data)) {
    r.data.forEach(function (x) {
      appendResultLine(box, typeof x === 'string' ? x : JSON.stringify(x));
    });
  } else if (r.data && typeof r.data === 'object') {
    Object.keys(r.data).forEach(function (k) {
      var v = r.data[k];
      appendResultLine(box, k + ': ' + (v && typeof v === 'object' ? JSON.stringify(v) : String(v)));
    });
  }
  if (!box.children.length) appendResultLine(box, t('toast.noContent'));
}

/* ==================== 安装类动作 ====================
   这两个原来是写在 bindUI 里的局部函数，现在提到外面：首页「首次准备」清单也要用
   （点清单上的「全部安装」必须跟点横幅上那个按钮**完全同一条路径**，
   否则两条路的进度输出、跳转行为迟早会走偏）。 */
// ★ 安装类动作统一走这里：**点下去就立刻切到「设置 → 诊断」并滚到那块**，
//   不能等接口响应回来才切 —— 而且切过去要滚到卡片，否则用户停在设置页顶部，
//   完全看不到下面的进度输出，就会以为"点了没反应"。
function gotoDiagnostics() {
  showPage('settings');
  setTimeout(function () {
    var box = $('#installBox2');
    var card = box && box.closest ? box.closest('.card') : null;
    var target = card || box;
    if (target && target.scrollIntoView) {
      target.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  }, 80);
}

function installDeps(action, title) {
  var act = action || 'install-deps';
  var box = $('#installBox2');
  if (box) {                       // 先占位，让"有反应"是即时的（接口回来前也不空着）
    box.hidden = false;
    box.innerHTML = '';
    appendResultLine(box, t('install.starting'), 'result-head');
  }
  gotoDiagnostics();               // 立刻切到「设置 → 诊断」并滚过去
  toast(t('install.started', title || t('act.installDeps')));
  doAction({ action: act }, box, title || t('act.installDeps'))
    .then(function (r) {
      // ⚠ api() 把任何失败吞成 null（.catch(()=>null)），所以这里必须先判 r 存在。
      //   原来写的是 `r.msg || …`，后端不可达时直接 TypeError，结果就是
      //   #installBox2 永远停在"正在启动安装，稍等…"，失败提示永不出现。
      if (!r || !r.ok) toast((r && r.msg) || t('install.startFail'), true);
    });
}

// 虚拟声卡安装：设置页那张卡的按钮和首页清单的按钮共用这一条路径。
function installCableNow() {
  var box = $('#cableBox');
  if (box) {
    box.hidden = false;
    box.innerHTML = '';
    appendResultLine(box, t('cable.starting'), 'result-head');
  }
  toast(t('install.started', t('act.installCable')));
  doAction({ action: 'install-cable' }, box, t('act.installCable'))
    .then(function (r) {
      // 失败时 doAction 已经弹过后端的话术，这里只兜底「后端没给话」的情况，避免两条 toast
      if (r && !r.ok && !r.msg) toast(t('cable.startFail'), true);
    });
}

function bindUI() {
  $$('#nav .nav-item').forEach(function (b) {
    b.addEventListener('click', function () { showPage(b.dataset.page); });
  });

  // 状态页动作
  $$('.hero-actions .btn').forEach(function (b) {
    b.addEventListener('click', function () { actionStart(b.dataset.act); });
  });

  // 横幅上的按钮：按当前状态决定它到底干哪件事（装语音 / 装全部 / 装按键 / 重启 / 清残留）
  function runBannerAction(el2) {
    var act = el2.dataset.actb || 'install-deps';
    if (act === 'restart-app') {
      gotoDiagnostics();
      doAction({ action: 'restart-app' }, $('#installBox2'), t('act.restartApp'))
        .then(function (r) { if (r && r.ok) toast(r.msg || t('toast.restarting')); });
      return;
    }
    if (act === 'clean-cable-residue') {
      // 「清除虚拟声卡残留」：走后端清理流程（只删白名单里那几处，需要管理员 → 一次 UAC）。
      // 清完必须**重启**再重装，所以这里把两句话都说清楚，别让用户白等。
      var box = $('#installBox2');
      box.hidden = false;
      box.innerHTML = '';
      appendResultLine(box, t('act.cleanCableResidue'), 'result-head');
      toast(t('cable.residueStarted'));
      doAction({ action: 'uninstall', items: ['cable_residue'] }, box,
               t('act.cleanCableResidue')).then(function (r) {
        if (r && r.ok) toast(t('cable.residueHint'));
      });
      return;
    }
    installDeps(act, el2.textContent || t('act.installDeps'));
  }
  $('#depBannerBtn').addEventListener('click', function () { runBannerAction(this); });
  $('#depBannerBtn2').addEventListener('click', function () { runBannerAction(this); });
  $('#btnInstall').addEventListener('click', function () {
    installDeps('install-deps', t('act.installBase'));
  });
  $('#btnInstallKeys').addEventListener('click', function () {
    // 装之前先把话说清楚：这一项会引入注入，且要一次管理员权限
    if (!confirm(t('act.installKeysConfirm'))) return;
    installDeps('install-keys', t('act.installKeys'));
  });
  // 虚拟声卡（VB-CABLE）：走和「安装基础依赖」一样的 job + 结果区 + toast；
  // 提权由后端去做（会弹一次 UAC，卡片里已经提前说明）。
  $('#btnInstallCable').addEventListener('click', installCableNow);
  $('#btnQwen').addEventListener('click', function () {
    doAction({ action: 'qwen-inject' }, $('#voiceResult'), t('act.qwenInject'));
  });
  $('#btnElevate').addEventListener('click', function () {
    doAction({ action: 'elevate' }, $('#checkBox'), t('set.elevate'));
  });
  $('#btnSetupElevated').addEventListener('click', function () {
    doAction({ action: 'setup-elevated' }, $('#checkBox'), t('act.optimize'));
  });
  $('#btnRestartApp').addEventListener('click', function () {
    doAction({ action: 'restart-app' }, $('#checkBox'), t('act.restartApp'))
      .then(function (r) { if (r && r.ok) toast(r.msg || t('toast.restarting')); });
  });
  $('#btnResetBt').addEventListener('click', function () {
    if (!confirm(t('act.resetBtConfirm'))) return;
    doAction({ action: 'reset-bt' }, $('#checkBox'), t('act.resetBt'))
      .then(function (r) { if (r && r.ok) toast(r.msg || t('act.resetBt')); });
  });
  $('#btnMicCheck').addEventListener('click', function () {
    doAction({ action: 'mic-selfcheck' }, $('#checkBox'), t('set.micCheck'))
      .then(function (r) { if (r && r.ok && r.msg) toast(r.msg); });
  });
  $('#btnKeysCheck').addEventListener('click', function () {
    doAction({ action: 'keys-selfcheck' }, $('#checkBox'), t('set.keysCheck'))
      .then(function (r) { if (r && r.ok && r.msg) toast(r.msg); });
  });
  $('#themeLight').addEventListener('change', function () {
    var theme = $('#themeLight').checked ? 'light' : 'dark';
    applyTheme(theme, true);
    toast(t(theme === 'light' ? 'toast.themeLight' : 'toast.themeDark'));
  });
  $('#langSel').addEventListener('change', function (e) {
    changeLang(e && e.target ? e.target.value : 'zh');
  });

  $('#btnTestVoice').addEventListener('click', function () {
    var box = $('#voiceResult');
    box.hidden = false;
    box.innerHTML = '';
    doAction({ action: 'test-voice' }).then(function (r) { renderGenericResult(box, r); });
  });

  $('#btnScan').addEventListener('click', function () {
    var box = $('#scanMsg');
    box.hidden = false;
    box.innerHTML = '';
    appendResultLine(box, t('toast.scanning'));
    doAction({ action: 'scan' }).then(function (r) {
      if (r && r.ok) renderScanResult(r);
      else { box.innerHTML = ''; appendResultLine(box, (r && r.msg) || t('toast.scanFailShort')); }
    });
  });
  $('#autostart').addEventListener('change', function (e) {
    var on = !!e.target.checked;
    doAction({ action: 'autostart', on: on }).then(function (r) {
      if (!r || !r.ok) {
        e.target.checked = !on;
        return;
      }
      if (state) state.autostart = on;
      setTimeout(loadState, 500);
    });
  });
  $('#btnCheck').addEventListener('click', function () {
    var box = $('#checkBox');
    box.hidden = false;
    box.innerHTML = '';
    appendResultLine(box, t('toast.checking'));
    doAction({ action: 'check' }).then(function (r) {
      if (r && r.ok) renderGenericResult(box, r);
      else { box.innerHTML = ''; appendResultLine(box, (r && r.msg) || t('toast.checkFail')); }
    });
  });

  bindCleanupUI(doAction);
  bindMappingUI(doAction, loadState);
  bindLogUI();

  // 端口显示
  $('#portVal').textContent = location.port || (location.protocol === 'https:' ? '443' : '8787');
}

function init() {
  // 语言：手动记过就用记的，否则按浏览器语言；检测不出来一律中文
  setLang(currentLang(), false);
  applyTheme(currentTheme(), false);
  applyLang();                 // 回填静态文案 + 重画依赖语言的部分
  notifyLang(LANG);            // 同时告诉后端（它据此换自己发的消息）
  buildPad();
  bindUI();
  loadConfig().then(function () { loadState(); });
  loadProfiles();
  loadDelItems();
  connectSSE();
  // ★ state 每 5 秒自动重试，但「配置 / 预设方案 / 清理清单」原来只在启动时拉一次 ——
  //   如果打开页面的那一刻客户端还没起来（或者刚被"重启整个客户端/一键优化"停掉），
  //   这三块就会**永远**停在空 / "正在读取…"（保存按钮也只会一直提示"尚未读取到配置"）。
  //   这里让它们跟着轮询一起补拉，各自成功一次就不再重复拉。
  setInterval(function () {
    if (!configLoaded) loadConfig();
    if (!PROFILES) loadProfiles();
    if (!DEL_ITEMS.length) loadDelItems();
  }, 5000);
  setInterval(loadState, 5000);
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
else init();
