import { t } from './i18n.js';

var $ = function (s, r) { return (r || document).querySelector(s); };
var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };
var el = function (tag, cls, text) {
  var n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
};

/* ==================== Toast ==================== */
function toast(msg, isBad) {
  var wrap = $('#toastWrap');
  var t = el('div', 'toast' + (isBad ? ' bad' : ''), msg || '');
  wrap.appendChild(t);
  setTimeout(function () {
    t.style.transition = 'opacity .25s';
    t.style.opacity = '0';
    setTimeout(function () { if (t.parentNode) t.parentNode.removeChild(t); }, 260);
  }, isBad ? 4200 : 2400);
}

/* ==================== HTTP ==================== */
function api(path, opts) {
  var o = Object.assign({ headers: { 'Content-Type': 'application/json' } }, opts || {});
  return fetch(path, o).then(function (r) { return r.json(); }).catch(function () { return null; });
}

var PAGE_TITLE_KEY = {
  status: 'page.status', keys: 'page.keys', voice: 'page.voice',
  settings: 'page.settings', log: 'page.log'
};
var currentPage = 'status';

/* ==================== 页面切换 ==================== */
function renderPageTitle() {
  $('#pageTitle').textContent = t(PAGE_TITLE_KEY[currentPage] || currentPage);
}

function showPage(name) {
  currentPage = name;
  $$('.page').forEach(function (p) { p.hidden = (p.id !== 'page-' + name); });
  $$('#nav .nav-item').forEach(function (b) { b.classList.toggle('active', b.dataset.page === name); });
  renderPageTitle();
}

/* ==================== 主题：深浅切换 ====================
   优先级：地址栏参数 > 本机记忆 > 默认（浅色 DeepSeek 风）。
   ⚠ 存储键带版本号（-v2）：换过默认主题后必须换键，否则旧浏览器里存的
     老偏好会静默盖掉新默认值 —— 表现就是"外观怎么变了、不是那版啊"。
   这里只记"外观偏好"，跟后端配置无关 —— 配置永远以后端为准。 */
var THEME_KEY = 'vibe-mote-theme-v2';
var THEME = 'light';

function currentTheme() {
  var m = /[?&]theme=([a-z]+)/i.exec(location.search);
  if (m) return m[1].toLowerCase() === 'dark' ? 'dark' : 'light';
  try {
    var s = localStorage.getItem(THEME_KEY);
    if (s === 'light' || s === 'dark') return s;
  } catch (e) { /* 隐私模式下读不到，忽略 */ }
  return 'light';
}

// 只重画"当前：浅色/深色"那行（换语言时也要跟着变）
function renderThemeNow() {
  var now = $('#themeNow');
  if (now) now.textContent = t(THEME === 'light' ? 'set.themeNowLight' : 'set.themeNowDark');
}

function applyTheme(theme, remember) {
  THEME = (theme === 'dark') ? 'dark' : 'light';
  if (THEME === 'dark') document.documentElement.setAttribute('data-theme', 'dark');
  else document.documentElement.removeAttribute('data-theme');
  var box = $('#themeLight');
  if (box) box.checked = (THEME === 'light');
  renderThemeNow();
  if (remember) {
    try { localStorage.setItem(THEME_KEY, THEME); } catch (e) { /* 忽略 */ }
  }
}

var logPaused = false;

/* ==================== 日志 ==================== */
function appendLog(line, cls) {
  var box = $('#logBox');
  var emptyNode = $('.log-empty', box);
  if (emptyNode) box.removeChild(emptyNode);
  var d = el('div', 'log-line' + (cls ? ' ' + cls : ''), line);
  box.appendChild(d);
  while (box.children.length > 500) box.removeChild(box.firstChild);
  if (!logPaused) box.scrollTop = box.scrollHeight;
}

function appendResultLine(box, line, cls) {
  var d = el('div', 'result-line' + (cls ? ' ' + cls : ''), line);
  box.appendChild(d);
  box.scrollTop = box.scrollHeight;
}

function bindLogUI() {
  // 日志页
  $('#pauseScroll').addEventListener('change', function (e) {
    logPaused = !!e.target.checked;
  });
  $('#btnClearLog').addEventListener('click', function () {
    var box = $('#logBox');
    box.innerHTML = '';
    box.appendChild(el('div', 'log-line log-empty', t('log.cleared')));
  });
}

export {
  $, $$, api, appendLog, appendResultLine, applyTheme, bindLogUI, currentTheme,
  el, renderPageTitle, renderThemeNow, showPage, toast
};
