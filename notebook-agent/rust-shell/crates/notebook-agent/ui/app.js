// NotebookAgent 工作台：真实 Tauri 命令接线，无示例数据。
// 后端不在（非 Tauri 环境）时显“未连接”错误条，不拿假数据充数。
(function () {
  'use strict';

  var TAURI = window.__TAURI__ || null;

  function invoke(cmd, args) {
    if (!TAURI || !TAURI.core || typeof TAURI.core.invoke !== 'function') {
      return Promise.reject(new Error('未连接：不在 Tauri 应用里（沙箱预览须先注入 window.__TAURI__ 桩）'));
    }
    return TAURI.core.invoke(cmd, args || {});
  }

  function listen(event, fn) {
    if (TAURI && TAURI.event && typeof TAURI.event.listen === 'function') {
      TAURI.event.listen(event, fn);
    }
  }

  function $(id) { return document.getElementById(id); }
  function show(el) { el.classList.remove('view-hidden'); }
  function hide(el) { el.classList.add('view-hidden'); }

  var errBanner = $('err-banner');
  function showError(msg) {
    errBanner.innerHTML = '<b>未连接：</b>' + esc(msg) + '（服务没起或后端不在，稍后再试）';
    show(errBanner);
  }
  function clearError() { hide(errBanner); errBanner.textContent = ''; }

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

  // ---------------- 状态 ----------------
  var logFilter = 'all';
  var rootsDraft = null; // {alias: {path, search, read, write}}
  var firstTaskRunning = false;
  var lastGuideState = null;

  function renderStatus(s) {
    $('conn-state').textContent = s.connected ? '已连接' : '未连接';
    $('conn-state').className = s.connected ? 'ok' : '';
    $('device-name').textContent = s.device || '—';
    var ts = s.tailscale || {};
    $('tailscale-state').textContent = ts.checked
      ? (ts.logged_in ? '已连接' : '未登录')
      : '未探测';
    $('guide-step-label').textContent = guideStepLabel(s.guide);
    $('token-display').textContent = s.token_display || '—';
    $('token-valid').textContent = s.token_display ? '有效' : '';
    $('kv-tailscale').textContent = ts.checked
      ? (ts.logged_in ? '已连接' : '未登录')
      : '未探测';
    $('kv-entry').textContent = '127.0.0.1:' + s.port + '（只绑本机，不对外）';
    // connected 是文件线；桌面子进程另看 child_status_label（三态区分原因）。
    $('kv-service').textContent = s.child_alive
      ? '入口在，桌面子进程在'
      : '入口在，' + (s.child_status_label || '桌面子进程未启动');
    $('token-chip').textContent = s.token_display || '—';
  }

  function guideStepLabel(guide) {
    if (!guide || !guide.steps) return '—';
    if (guide.completed) return '已完成';
    var total = Object.keys(guide.steps).length;
    var idx = STEP_ORDER.indexOf(guide.current_step || '');
    return '第 ' + (idx >= 0 ? idx + 1 : 1) + ' 步 / 共 ' + total + ' 步';
  }

  // ---------------- 引导 ----------------
  var STEP_ORDER = ['tailscale', 'install', 'roots', 'first-task', 'recovery', 'done'];

  function renderGuide(g) {
    if (!g || !g.state) return;
    lastGuideState = g.state;
    var defs = g.steps || null; // get_guide_status 的 steps 字段就是 STEP_DEFS
    var wrap = $('guide-steps');
    var html = '';
    // 当前步以状态机的 current_step 为准；没有时取第一个没 done 的。
    var currentId = (g.state && g.state.current_step) || null;
    if (!currentId) {
      STEP_ORDER.forEach(function (id) {
        var st = (g.state.steps && g.state.steps[id]) || {};
        if (!currentId && st.status !== 'done') currentId = id;
      });
    }
    STEP_ORDER.forEach(function (id, i) {
      var st = (g.state.steps && g.state.steps[id]) || {};
      var title = defTitle(id, defs);
      var cls = 'guide-step';
      var mark = String(i + 1);
      if (st.status === 'done') { cls += ' done'; mark = '✓'; }
      else if (id === currentId) { cls += ' now'; }
      html += '<span class="' + cls + '"><span class="n">' + mark + '</span>' + esc(title) + '</span>';
      if (i < STEP_ORDER.length - 1) html += '<span class="arrow">›</span>';
    });
    wrap.innerHTML = html;
    var hint = $('guide-hint');
    var action = $('guide-action');
    if (!currentId) {
      hint.innerHTML = '引导走完了，设置页可重开。';
      action.innerHTML = '';
    } else {
      hint.innerHTML = esc(defWhat(currentId, defs) || '');
      var cur = (g.state.steps && g.state.steps[currentId]) || {};
      action.innerHTML = guideActionHtml(currentId, cur.status || '');
      bindGuideAction(currentId);
    }
    // 任务卡
    var ft = (g.state && g.state.steps && g.state.steps['first-task']) || {};
    var items = document.querySelectorAll('#task-check li');
    if (ft.status === 'done') {
      items.forEach(function (li) { li.className = 'done'; li.querySelector('.mark').textContent = '✓'; });
      show($('ws-demo'));
      $('ws-file-line').textContent = '通';
      $('ws-desk-line').textContent = '通';
      $('ws-task-step').textContent = '2 步里第 2 步';
      $('task-meta').textContent = '引导第 4 步 · 已走通';
    } else if (firstTaskRunning) {
      items[0].className = 'done'; items[0].querySelector('.mark').textContent = '✓';
      items[1].className = 'now'; items[1].querySelector('.mark').textContent = '●';
    }
  }

  function defTitle(id, defs) {
    var fallback = { 'tailscale': '点一下，连接你的电脑', 'install': '下载、双击、打开即用', 'roots': '授权文件夹', 'first-task': '第一次真实任务', 'recovery': '断线了怎么办', 'done': '完成' };
    if (defs) {
      for (var i = 0; i < defs.length; i++) if (defs[i].id === id) return defs[i].title;
    }
    return fallback[id] || id;
  }
  function defWhat(id, defs) {
    if (defs) {
      for (var i = 0; i < defs.length; i++) if (defs[i].id === id) return defs[i].what;
    }
    return '';
  }

  // 每步一个按钮。第 1 步：没失败是“点一下，连接你的电脑”，失败后同一个按钮变
  // “再试一次”重试；第 2 步：单个“复制连接码”按钮（复制成功才记这一步完成，
  // 扫码在设置页）。“先用文件线”按钮已删（老大 2026-12-07 新令，不留跳过按钮）。
  function guideActionHtml(id, status) {
    if (id === 'tailscale') {
      var label = status === 'blocked' ? '再试一次' : '点一下，连接你的电脑';
      return '<button class="btn primary" data-act="tailscale" type="button">' + label + '</button>';
    }
    if (id === 'install') return '<button class="btn primary" data-act="install-copy" type="button">复制连接码</button>';
    if (id === 'roots') return '<button class="btn primary" data-act="roots" type="button">打开授权设置</button>';
    if (id === 'first-task') return '<button class="btn primary" data-act="first-task" type="button">再试一次</button>';
    if (id === 'recovery') return '<button class="btn primary" data-act="reconnect" type="button">一键重连</button>';
    return '';
  }

  function bindGuideAction(id) {
    document.querySelectorAll('#guide-action [data-act]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var act = btn.getAttribute('data-act');
        if (act === 'roots') { openSettings('roots'); return; }
        if (act === 'reconnect') { doReconnect(); return; }
        // 第 2 步的配对动作：复制连接码，复制成功才记这一步完成；
        // 已完整显示过一次时不记完成，提示去设置页重新生成。
        if (act === 'install-copy') {
          copyTokenOnce($('guide-hint')).then(function (copied) {
            if (copied) invoke('run_guide_step', { stepId: 'install' }).then(function () { refreshAll(); }).catch(showError);
          }).catch(showError);
          return;
        }
        if (act === 'first-task') firstTaskRunning = true;
        invoke('run_guide_step', { stepId: act }).then(function () { refreshAll(); }).catch(showError);
      });
    });
  }

  // 复制连接码 / 扫码（设置页与引导第 2 步共用）：show_token_once 只完整显示一次。
  // 返回 Promise<boolean>：复制成功 true，已完整显示过一次 false。
  function copyTokenOnce(noteEl) {
    return invoke('show_token_once', {}).then(function (r) {
      if (r.token) {
        if (navigator.clipboard) navigator.clipboard.writeText(r.token).catch(function () {});
        if (noteEl) noteEl.textContent = '已复制，贴进 Muse 的安全卡一次就连上。';
        return true;
      }
      if (noteEl) noteEl.textContent = '已完整显示过一次，去设置页重新生成一个新的连接码。';
      return false;
    }).catch(function (e) { showError(e); return false; });
  }
  function showQrOnce() {
    invoke('show_token_once', {}).then(function (r) {
      if (r.qr_svg) {
        openSettings('token');
        show($('qr-wrap'));
        $('qr-card').innerHTML = r.qr_svg;
      } else {
        $('token-note').textContent = '二维码只完整显示一次，已显示过，不再重复显示。';
      }
    }).catch(showError);
  }

  // ---------------- 日志 ----------------
  function logLabel(e) {
    if (e.result === 'approval-blocked' || e.result === 'denied') return { cls: 'lk block', text: '被拒' };
    if (e.kind === 'desktop') return { cls: 'lk desk', text: '桌面' };
    return { cls: 'lk file', text: '文件' };
  }

  function logText(e) {
    if (e.kind === 'desktop') {
      return (e.tool || '桌面') + (e.target ? ' ' + e.target : '');
    }
    var m = (e.method || '') + ' ' + (e.endpoint || '');
    if (e.path) m += ' ' + e.path;
    return m;
  }

  function logDetail(e) {
    var parts = [];
    if (e.result) parts.push(e.result === 'ok' ? '成功' : e.result);
    if (e.tier) parts.push('tier' + e.tier);
    if (e.duration_ms != null) parts.push(e.duration_ms + 'ms');
    if (e.code != null && e.code !== 200) parts.push('HTTP ' + e.code);
    if (e.error) parts.push(e.error);
    return parts.join('，');
  }

  function renderLogs(rows) {
    var list = $('log-list');
    var scroll = $('log-scroll');
    var atBottom = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 40;
    var filtered = rows.filter(function (e) {
      if (logFilter === 'all') return true;
      if (logFilter === 'file') return e.kind === 'file';
      if (logFilter === 'desktop') return e.kind === 'desktop';
      if (logFilter === 'denied') return e.result === 'approval-blocked' || e.result === 'denied';
      return true;
    });
    var html = filtered.slice(-200).map(function (e) {
      var lab = logLabel(e);
      return '<li><span class="lt">' + esc(fmtTime(e.ts)) + '</span>' +
        '<span class="' + lab.cls + '">' + lab.text + '</span>' +
        '<span class="lm"><span class="r">' + esc(logText(e)) + '</span>' +
        '<span class="d">' + esc(logDetail(e) ? '，' + logDetail(e) : '') + '</span></span></li>';
    }).join('');
    list.innerHTML = html || '<li><span class="lm"><span class="d">暂无日志</span></span></li>';
    if (atBottom) scroll.scrollTop = scroll.scrollHeight;
    // 设置页日志 tab（同源）
    var mini = $('settings-log');
    if (mini) {
      mini.innerHTML = filtered.slice(-50).map(function (e) {
        return '<div>' + esc(fmtTime(e.ts)) + ' ' + esc(logText(e)) + '，' + esc(logDetail(e) || '成功') + '</div>';
      }).join('') || '<div>暂无日志</div>';
    }
  }

  // ---------------- 审批 ----------------
  function renderApprovals(list) {
    var q = $('approval-queue');
    var modal = $('approval-modal');
    if (!list || list.length === 0) {
      q.innerHTML = '';
      hide(modal);
      return;
    }
    var first = list[0];
    q.innerHTML = list.map(function (a) {
      return '<div class="approval"><span class="a-tag">需本地审批 · tier' + (a.tier || 3) + '</span>' +
        '<p class="a-title">' + esc(a.tool || '') + '</p>' +
        '<p class="a-target">目标：' + esc(a.target || '') + '</p>' +
        '<p class="a-note">点“允许一次”才执行；超时没人点按拒绝算；批准只在本地点，Muse 不能自己批自己。</p>' +
        '<div class="a-btns"><button class="btn primary" type="button" data-approve="' + esc(a.id) + '">允许一次</button>' +
        '<button class="btn danger" type="button" data-deny="' + esc(a.id) + '">拒绝</button></div></div>';
    }).join('');
    q.querySelectorAll('[data-approve]').forEach(function (b) {
      b.addEventListener('click', function () { decide(b.getAttribute('data-approve'), true); });
    });
    q.querySelectorAll('[data-deny]').forEach(function (b) {
      b.addEventListener('click', function () { decide(b.getAttribute('data-deny'), false); });
    });
    $('appr-title').textContent = (first.tool || '') + ' · ' + (first.tier === 3 ? '破坏性操作' : '需审批操作');
    $('appr-tag').textContent = '需本地审批，tier' + (first.tier || 3);
    $('appr-target').textContent = '目标：' + (first.target || '') + ' · 调用方：Muse';
    show(modal);
  }

  function decide(id, allow) {
    invoke(allow ? 'approve' : 'deny', { approvalId: id })
      .then(function () { refreshAll(); })
      .catch(showError);
  }

  // ---------------- 设置 ----------------
  function openSettings(tab) {
    hide($('workbench'));
    show($('settings-view'));
    switchTab(tab || 'connection');
    if (tab === 'roots') loadRoots();
    if (tab === 'token') refreshToken();
    if (tab === 'logs') {
      invoke('get_logs_tail', { limit: 200 }).then(function (rows) {
        invoke('mark_log_viewed', { scope: 'settings', count: rows.length }).catch(function () {});
      }).catch(function () {});
    }
  }

  function closeSettings() {
    hide($('settings-view'));
    show($('workbench'));
  }

  function switchTab(tab) {
    document.querySelectorAll('#settings-tabs .tab').forEach(function (t) {
      t.classList.toggle('on', t.getAttribute('data-tab') === tab);
    });
    document.querySelectorAll('#settings-view .set-panel').forEach(function (p) {
      p.classList.toggle('on', p.getAttribute('data-panel') === tab);
    });
  }

  function loadRoots() {
    invoke('get_roots', {}).then(function (roots) {
      rootsDraft = roots || {};
      renderRootsDraft();
    }).catch(showError);
  }

  function renderRootsDraft() {
    var wrap = $('roots-list');
    var keys = Object.keys(rootsDraft || {});
    if (keys.length === 0) { wrap.innerHTML = '<p class="set-note">暂无授权文件夹。</p>'; return; }
    wrap.innerHTML = keys.map(function (alias) {
      var r = rootsDraft[alias];
      var perms = [];
      if (r.read) perms.push('读');
      if (r.write) perms.push('写');
      if (r.search) perms.push('搜索');
      return '<div class="root-row"><span class="path">' + esc(r.path || alias) + '</span>' +
        '<span class="perm">' + perms.join(' · ') + '</span>' +
        '<button class="btn small" type="button" data-remove-root="' + esc(alias) + '">移除</button></div>';
    }).join('');
    wrap.querySelectorAll('[data-remove-root]').forEach(function (b) {
      b.addEventListener('click', function () {
        delete rootsDraft[b.getAttribute('data-remove-root')];
        renderRootsDraft();
      });
    });
  }

  function refreshToken() {
    invoke('get_token_display', {}).then(function (t) {
      $('token-chip').textContent = t.display || '—';
      if (t.shown_qr_svg) {
        show($('qr-wrap'));
        $('qr-card').innerHTML = t.shown_qr_svg;
      }
    }).catch(showError);
  }

  function doReconnect() {
    invoke('reconnect', {}).then(function (r) {
      var d = r && r.diagnosis;
      $('diag-note').textContent = d
        ? ('原因：' + (d.reason || '') + ' 下一步：' + (d.next || ''))
        : '已重连。';
      refreshAll();
    }).catch(showError);
  }

  // ---------------- 更新 ----------------
  function showUpdateModal(version, notes) {
    $('update-title').textContent = '有新版本 ' + version;
    $('update-notes').textContent = notes || '';
    $('update-progress').textContent = '';
    show($('btn-update-download'));
    show($('btn-update-dismiss'));
    show($('update-modal'));
  }

  function hideUpdateModal() { hide($('update-modal')); }

  // ---------------- 轮询 ----------------
  function refreshAll() {
    invoke('get_status', {}).then(function (s) {
      clearError();
      renderStatus(s);
      return invoke('get_guide_status', {});
    }).then(function (g) {
      renderGuide(g);
      return invoke('get_logs_tail', { limit: 200 });
    }).then(function (rows) {
      renderLogs(rows || []);
      return invoke('get_pending_approvals', {});
    }).then(function (list) {
      renderApprovals(list || []);
    }).catch(function (e) {
      showError(e && e.message ? e.message : String(e));
    });
  }

  // ---------------- 接线 ----------------
  document.addEventListener('DOMContentLoaded', function () {
    $('btn-open-settings').addEventListener('click', function () { openSettings('connection'); });
    $('btn-back-workbench').addEventListener('click', closeSettings);
    document.querySelectorAll('#settings-tabs .tab').forEach(function (t) {
      t.addEventListener('click', function () {
        var tab = t.getAttribute('data-tab');
        switchTab(tab);
        if (tab === 'roots') loadRoots();
        if (tab === 'token') refreshToken();
        if (tab === 'logs') {
          invoke('get_logs_tail', { limit: 200 }).then(function (rows) {
            invoke('mark_log_viewed', { scope: 'settings', count: rows.length }).catch(function () {});
          }).catch(function () {});
        }
      });
    });
    document.querySelectorAll('#log-chips .chip').forEach(function (c) {
      c.addEventListener('click', function () {
        document.querySelectorAll('#log-chips .chip').forEach(function (x) { x.classList.remove('on'); });
        c.classList.add('on');
        logFilter = c.getAttribute('data-filter');
        invoke('get_logs_tail', { limit: 200 }).then(function (rows) { renderLogs(rows || []); }).catch(showError);
      });
    });

    $('btn-take-shot').addEventListener('click', takeShot);
    $('btn-retry-shot').addEventListener('click', takeShot);
    $('btn-run-first-task').addEventListener('click', function () {
      firstTaskRunning = true;
      invoke('run_guide_step', { stepId: 'first-task' }).then(function () { refreshAll(); }).catch(showError);
    });
    $('btn-reconnect').addEventListener('click', doReconnect);
    $('btn-reopen-guide').addEventListener('click', function () {
      invoke('reopen_guide', {}).then(function () { closeSettings(); refreshAll(); }).catch(showError);
    });

    $('btn-add-root').addEventListener('click', function () {
      var p = $('new-root-path').value.trim();
      if (!p) { $('roots-note').textContent = '先填文件夹路径。'; return; }
      if (!rootsDraft) rootsDraft = {};
      var alias = p.replace(/[/\\]+$/, '').split(/[/\\]/).pop() || ('root-' + (Object.keys(rootsDraft).length + 1));
      rootsDraft[alias] = { path: p, search: false, read: true, write: true };
      $('new-root-path').value = '';
      renderRootsDraft();
    });
    $('btn-save-roots').addEventListener('click', function () {
      invoke('set_roots', { roots: rootsDraft || {} }).then(function () {
        $('roots-note').textContent = '已保存，服务正在重启（稍等几秒再看状态）。';
        setTimeout(refreshAll, 3000);
      }).catch(showError);
    });

    $('btn-copy-token').addEventListener('click', function () {
      copyTokenOnce($('token-note'));
    });
    $('btn-show-qr').addEventListener('click', function () {
      showQrOnce();
    });
    // 设置页“重新生成”（显式动作，P1）：轮换 → 清旗标 → 新码完整显示一次。
    // 一次调用里同时拿到明文 + 二维码：明文复制到剪贴板，二维码当场显出来；
    // 之后再点复制/扫码就是“已显示过”，丢了再点一次重新生成。
    $('btn-rotate-token').addEventListener('click', function () {
      if (!window.confirm('重新生成后旧连接码立即失效，子进程跟着重启；新连接码只完整显示这一次，记得复制。确定重新生成？')) return;
      invoke('regenerate_token', {}).then(function (r) {
        if (r.token) {
          if (navigator.clipboard) navigator.clipboard.writeText(r.token).catch(function () {});
          $('token-note').textContent = '已生成新的连接码并复制到剪贴板，贴进 Muse 的安全卡一次就连上。'
            + (r.child_warning ? '注意：' + r.child_warning : '');
          if (r.qr_svg) {
            show($('qr-wrap'));
            $('qr-card').innerHTML = r.qr_svg;
          }
        } else {
          $('token-note').textContent = '新的连接码已显示过一次，丢了再点一次重新生成。';
        }
        refreshToken();
      }).catch(showError);
    });
    $('btn-revoke-token').addEventListener('click', function () {
      if (!window.confirm('吊销后连接码立即失效，Muse 再也连不上。确定吊销？')) return;
      invoke('revoke_token', {}).then(function () {
        $('token-note').textContent = '已吊销。点“重新生成”拿一个新的连接码，贴给 Muse 就连上。';
        refreshToken();
      }).catch(showError);
    });

    $('btn-export-log').addEventListener('click', function () {
      invoke('get_logs_tail', { limit: 1000 }).then(function (rows) {
        var blob = new Blob([JSON.stringify(rows || [], null, 2)], { type: 'application/json' });
        var a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = 'muse-win-audit.json';
        a.click();
        setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
      }).catch(showError);
    });

    $('btn-check-update').addEventListener('click', function () {
      $('kv-update').textContent = '正在检查…';
      invoke('check_for_updates', {}).then(function (r) {
        if (!r.configured) {
          $('kv-update').textContent = '未配置：' + (r.reason || '公钥未填');
        } else if (r.available) {
          $('kv-update').textContent = '有新版 ' + r.version;
          showUpdateModal(r.version, r.notes);
        } else {
          $('kv-update').textContent = '已是最新';
        }
      }).catch(showError);
    });
    // 设置页更新区的按钮与更新弹窗里的按钮是两套，动作相同，都绑上。
    function startDownload() {
      $('update-progress').textContent = '正在下载并安装…（服务已先停掉，装完退出并由安装器重启）';
      invoke('confirm_update_download', {}).then(function () {
        $('update-progress').textContent = '已装完，点“重启”回到新版。';
        hide($('btn-update-download'));
        hide($('btn-download-update'));
        show($('btn-restart-update'));
        show($('btn-update-restart'));
      }).catch(showError);
    }
    function dismissUpdate() {
      invoke('dismiss_update', {}).then(function () {
        hideUpdateModal();
        $('kv-update').textContent = '已驳回，下次检查再提示';
      }).catch(showError);
    }
    $('btn-download-update').addEventListener('click', startDownload);
    $('btn-dismiss-update').addEventListener('click', dismissUpdate);
    $('btn-update-download').addEventListener('click', startDownload);
    $('btn-update-dismiss').addEventListener('click', dismissUpdate);
    $('btn-update-restart').addEventListener('click', function () {
      invoke('restart_to_install', {}).catch(showError);
    });
    $('btn-restart-update').addEventListener('click', function () {
      invoke('restart_to_install', {}).catch(showError);
    });

    $('btn-approve').addEventListener('click', function () {
      var id = currentApprovalId();
      if (id) decide(id, true);
    });
    $('btn-deny').addEventListener('click', function () {
      var id = currentApprovalId();
      if (id) decide(id, false);
    });

    listen('open-settings', function (e) {
      openSettings(e && e.payload ? e.payload : 'connection');
    });
    listen('update-available', function (e) {
      var p = (e && e.payload) || {};
      showUpdateModal(p.version || '', p.notes || '');
    });

    // 工作区根目录 chips（真实 roots 列表）
    invoke('get_roots', {}).then(function (roots) {
      var names = Object.keys(roots || {});
      $('ws-roots').innerHTML = names.map(function (n) {
        return '<span>' + esc(roots[n].path || n) + '</span>';
      }).join('');
    }).catch(function () {});

    refreshAll();
    setInterval(refreshAll, 2000);
  });

  function currentApprovalId() {
    var b = document.querySelector('#approval-queue [data-approve]');
    return b ? b.getAttribute('data-approve') : null;
  }

  function takeShot() {
    $('ws-big').textContent = '截图正在取…';
    invoke('take_screenshot', {}).then(function (r) {
      if (r.ok && r.image) {
        var img = $('ws-shot');
        img.src = r.image;
        show(img);
        $('ws-big').textContent = '截图已取到';
        $('ws-small').textContent = '实时画面：真机截图。';
        show($('ws-shot-note'));
        $('ws-shot-note').textContent = 'Screenshot · tier1 只读';
      } else {
        $('ws-big').textContent = '截图没取到';
        $('ws-small').textContent = r.reason || '子进程未返回图片。';
      }
    }).catch(showError);
  }
})();
