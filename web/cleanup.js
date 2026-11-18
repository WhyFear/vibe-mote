import { t } from './i18n.js';
import { $, api, appendLog, appendResultLine, el, showPage, toast } from './ui.js';

/* ==================== 清理清单（逐项勾选，默认全不勾） ==================== */
var DEL_ITEMS = [];

// 清单文案来自后端（label / desc）；这里只负责"在不在 / 多大"这截尾巴 + 语言切换后重画
function renderDelItems() {
  var box = $('#delItems');
  if (!box) return;
  box.innerHTML = '';
  if (!DEL_ITEMS.length) {
    box.appendChild(el('div', 'hint', t('cleanup.loading')));
    return;
  }
  // ★ 重画之前先把当前勾选记下来：切语言会走 applyLang() → renderDelItems()，
  //   不保留的话用户勾好的项会被**静默清空**（按钮退回"未勾选"，他得重新勾一遍）。
  var wasChecked = {};
  DEL_ITEMS.forEach(function (it) {
    var old = document.getElementById('del_' + it.id);
    if (old && old.checked) wasChecked[it.id] = true;
  });
  DEL_ITEMS.forEach(function (it) {
    var lab = el('label', 'del-item');
    var cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.id = 'del_' + it.id;
    cb.checked = !!wasChecked[it.id];      // ← 默认不勾：没勾 = 不删；重画时保留已勾
    lab.appendChild(cb);
    // 名字后面缀上"现在在不在、多大"：不让用户对着一堆不存在的东西瞎勾。
    // 离线包上最容易误会 ——「删除依赖（.venv）」永远不存在，
    // 真正占地方的是 154MB 的 runtime。
    var pres = it.present || {};
    var tail = '';
    if (pres.exists === false) tail = t('cleanup.gone');
    else if (typeof pres.size_mb === 'number') tail = t('cleanup.size', pres.size_mb);
    var name = el('span', 'del-name', it.label + (it.admin ? '  🔒' : ''));
    if (tail) {
      var sz = el('span', 'del-size', tail);
      name.appendChild(sz);
    }
    lab.appendChild(name);
    lab.appendChild(el('span', 'del-desc', it.desc));
    box.appendChild(lab);
  });
  updateDelBtn();                          // 勾选被保留 → 按钮文案要跟着对
}

function loadDelItems() {
  return api('/api/uninstall-items').then(function (r) {
    // ★ 必须校验类型：r.items 不是数组时（后端换形状 / 桩数据）下面 forEach 会抛，
    //   整个清理清单就空着不动了。
    if (!r || !Array.isArray(r.items)) return false;
    DEL_ITEMS = r.items;
    renderDelItems();
    var box = $('#delItems');
    if (box && !box._delBound) {           // 只绑一次（重试时别再叠一层监听）
      box.addEventListener('change', updateDelBtn);
      box._delBound = true;
    }
    updateDelBtn();
    return true;
  });
}

function delPicked() {
  return DEL_ITEMS.filter(function (it) {
    var cb = document.getElementById('del_' + it.id);
    return cb && cb.checked;
  }).map(function (it) { return it.id; });
}

function updateDelBtn() {
  var n = delPicked().length;
  var b = $('#btnUninstall');
  if (!b) return;
  b.disabled = (n === 0);
  b.textContent = n ? t('cleanup.startN', n) : t('cleanup.start0');
}

function setDelItems(which) {
  DEL_ITEMS.forEach(function (it) {
    var cb = document.getElementById('del_' + it.id);
    if (!cb) return;
    if (which === 'all') cb.checked = true;
    else if (which === 'none') cb.checked = false;
    else cb.checked = !!it.recommend;
  });
  updateDelBtn();
}

/* ==================== 清理完成的提示 ====================
   难点：清理的最后一步就是**把客户端自己杀掉**，所以不能指望它还能回话。
   双保险：
     ① 后端在结束自己之前推一个 SSE 事件（能收到就用它）
     ② 前端记着"正在清理"，一旦发现状态取不到（客户端已死）也照样弹完成提示
==================================================================== */
var uninstallPending = false;

/* 清理完成的提示。三个地方都要留痕，因为**用户此刻被切到了「日志」页**：
     ① 顶部横幅（哪一页都看得见，还会自动滚到视野中间）
     ② 「清理 / 卸载」卡片里的结果区（回设置页还能看到，失败了就一直挂在那）
     ③ 日志页一行
   另外：只删 __pycache__ / 日志这类时客户端**不会退出**，不能说"已退出"吓人。 */
function showCleanupDone(msg, failed, killsClient) {
  uninstallPending = false;
  var fails = failed || [];
  var done = msg || t('cleanup.defaultDone');
  var tail = (killsClient === false) ? t('cleanup.tailKeep') : t('cleanup.tailKilled');
  var failLine = fails.length ? t('cleanup.failLine', fails.join(t('listSep'))) : '';
  var head = fails.length ? t('cleanup.headWarn', fails.length) : t('cleanup.headDone');

  var ub = $('#uninstallBox');
  if (ub) {
    ub.hidden = false;
    appendResultLine(ub, head, 'result-head');
    appendResultLine(ub, done + tail);
    if (fails.length) appendResultLine(ub, failLine.trim());
  }
  appendLog(t('cleanup.logDone', done));

  // ★ 每次都**重画**这条横幅（原来只在"还没有"的时候创建）。
  //   一次会话里跑两次清理时（第一次不含 kill/venv，客户端不退出），
  //   第二次的结果原来完全不会出现在横幅上 —— 上次成功、这次有失败项，
  //   顶部还挂着绿色的「✅ 清理完成」，是**在骗人**。
  var old = document.getElementById('cleanupDone');
  if (old && old.parentNode) old.parentNode.removeChild(old);
  var wrap = el('div', 'banner');
  wrap.id = 'cleanupDone';
  wrap.style.borderColor = fails.length ? 'var(--warn-6)' : 'var(--ok-6)';
  wrap.style.background = fails.length ? 'var(--warn-3)' : 'var(--ok-3)';
  var left = el('div');
  left.appendChild(el('strong', null, head));
  var sub = el('div', 'banner-sub');
  sub.style.color = fails.length ? 'var(--warn-12)' : 'var(--ok-12)';
  sub.textContent = done + tail + failLine;
  left.appendChild(sub);
  wrap.appendChild(left);
  var content = $('.content') || document.body;
  content.insertBefore(wrap, content.firstChild);
  // 用户此刻在「日志」页，顶部横幅会被日志工具栏挡住 —— 滚到它那里去
  if (wrap.scrollIntoView) wrap.scrollIntoView({ block: 'center' });
  toast(fails.length ? t('cleanup.toastWarn', fails.length) : t('cleanup.toastDone'));
}

function renderCleanupLanguage() {
  renderDelItems();
  updateDelBtn();
}

function bindCleanupUI(doAction) {
  $('#btnDelNone').addEventListener('click', function () { setDelItems('none'); });
  $('#btnDelRecommend').addEventListener('click', function () { setDelItems('rec'); });
  $('#btnDelAll').addEventListener('click', function () { setDelItems('all'); });

  $('#btnUninstall').addEventListener('click', function () {
    var picked = delPicked();
    if (!picked.length) { toast(t('toast.nothingPicked'), true); return; }
    var names = DEL_ITEMS.filter(function (it) {
      return picked.indexOf(it.id) >= 0;
    }).map(function (it) { return '· ' + it.label; });
    var hasAdmin = DEL_ITEMS.some(function (it) {
      return it.admin && picked.indexOf(it.id) >= 0;
    });
    // 只有勾了「结束客户端进程」或「删除依赖（.venv）」才会把界面一起关掉 ——
    // 只删 __pycache__/日志还说"客户端会退出"就是纯吓人，用户会以为卸了整个程序。
    var kills = picked.indexOf('kill') >= 0 || picked.indexOf('venv') >= 0;
    var msg = t('uninstall.confirmHead', picked.length) + '\n' + names.join('\n') +
      '\n\n' + t('uninstall.confirmKeep') +
      (hasAdmin ? '\n\n' + t('uninstall.confirmAdmin') : '') +
      '\n\n' + (kills ? t('uninstall.confirmKills') : t('uninstall.confirmNoKill'));
    if (!confirm(msg)) return;
    uninstallPending = true;                 // 记着"正在清理"，用于掉线时补完成提示
    var ub = $('#uninstallBox');
    if (ub) {
      ub.hidden = false;
      ub.innerHTML = '';
      appendResultLine(ub, t('cleanup.pendingHead', picked.length), 'result-head');
      appendResultLine(ub, kills ? t('cleanup.pendingKills') : t('cleanup.pendingKeep'));
    }
    doAction({ action: 'uninstall', items: picked }, ub, t('act.cleanup'))
      .then(function (r) {
        if (r && r.ok) { toast(r.msg || t('toast.cleanupStarted')); showPage('log'); }
        else {
          uninstallPending = false;
          if (r) toast(r.msg || t('toast.cleanupFail'), true);
        }
      });
  });
}

export { DEL_ITEMS, bindCleanupUI, loadDelItems, renderCleanupLanguage, showCleanupDone, uninstallPending };
