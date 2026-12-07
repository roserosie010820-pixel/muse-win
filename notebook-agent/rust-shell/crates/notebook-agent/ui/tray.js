// 托盘小窗：状态 + 最近三条 + 连接码前 4 位 + 打开设置/工作台/退出。
// 与工作台同一份统一日志，不另起数据源。
(function () {
  'use strict';

  var TAURI = window.__TAURI__ || null;

  function invoke(cmd, args) {
    if (!TAURI || !TAURI.core || typeof TAURI.core.invoke !== 'function') {
      return Promise.reject(new Error('未连接：不在 Tauri 应用里'));
    }
    return TAURI.core.invoke(cmd, args || {});
  }

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function fmtTime(ts) {
    if (!ts) return '';
    var d = new Date(ts);
    if (isNaN(d.getTime())) return String(ts);
    function p(n) { return (n < 10 ? '0' : '') + n; }
    return p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
  }

  function logText(e) {
    if (e.kind === 'desktop') return (e.tool || '桌面') + (e.target ? ' ' + e.target : '');
    var m = (e.method || '') + ' ' + (e.endpoint || '');
    if (e.path) m += ' ' + e.path;
    return m;
  }

  function refresh() {
    invoke('get_status', {}).then(function (s) {
      // connected 是文件线；托盘状态看桌面子进程（三态区分原因）。
      $('tray-state').textContent = s.child_alive ? '已连接' : (s.child_status_label || '未连接');
      $('tray-token').textContent = s.token_display ? ('有效 · ' + s.token_display) : '—';
      var guide = s.guide || {};
      var step = guide.completed ? '引导已完成' : ('引导第 ' + (guide.current_step || '?') + ' 步');
      $('tray-line').innerHTML = s.child_alive
        ? '已连接，文件线和桌面线都通。<b>' + esc(step) + '</b>。'
        : '文件线通，' + esc(s.child_status_label || '桌面子进程未启动') + '。<b>' + esc(step) + '</b>。';
      return invoke('get_logs_tail', { limit: 3 });
    }).then(function (rows) {
      var list = $('tray-log');
      list.innerHTML = (rows || []).slice(-3).reverse().map(function (e) {
        var r = e.result === 'ok' ? '成功' : (e.result === 'approval-blocked' || e.result === 'denied' ? '被拒，需审批' : (e.result || ''));
        return '<li><span class="lt">' + esc(fmtTime(e.ts)) + '</span>' + esc(logText(e)) + '，' + esc(r) + '</li>';
      }).join('') || '<li>暂无日志</li>';
    }).catch(function (e) {
      $('tray-state').textContent = '未连接';
      $('tray-line').textContent = '未连接：' + (e && e.message ? e.message : String(e));
    });
  }

  document.addEventListener('DOMContentLoaded', function () {
    $('btn-tray-settings').addEventListener('click', function () {
      invoke('open_settings', { tab: 'connection' }).catch(function () {});
    });
    $('btn-tray-workbench').addEventListener('click', function () {
      invoke('show_workbench', {}).catch(function () {});
    });
    $('btn-tray-quit').addEventListener('click', function () {
      invoke('quit_app', {}).catch(function () {});
    });
    refresh();
    setInterval(refresh, 2000);
  });
})();
