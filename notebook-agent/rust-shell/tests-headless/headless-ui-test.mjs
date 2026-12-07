// B2-16/17 沙箱证据：headless 交互测试（node v24 内置 WebSocket + fetch，走 CDP）。
// 用法：node headless-ui-test.mjs
// 证据标注：后端以 window.__TAURI__ 桩代替（invoke 返回 canned 数据并记录调用），
// 验的是前端交互逻辑（引导条、tab 切换、审批弹窗、日志滚动、托盘小窗）；
// 真机接真实后端才是过。
//
// 断言：
//  ① 引导条 6 步渲染、当前步正确、点“再试一次”调 run_guide_step 且 DOM 步态变化
//  ② 设置页 4 个 tab 点一遍，只显一页
//  ③ 审批弹窗：桩返回一条 pending 审批，点“允许一次”调 approve 且弹窗关闭
//  ④ 日志区：桩返回 50 条，scrollHeight > clientHeight、可滚动；filter 生效
//  ⑤ 托盘小窗：状态文案、最近三条、连接码前 4 位、按钮调 invoke
//  ⑥ “截一张图”调 take_screenshot，stub 无真实截图时如实报原因

import { spawn } from 'node:child_process';
import { writeFileSync } from 'node:fs';

const CHROME = process.env.HEADLESS_CHROME
  || '/home/hatch/.cache/puppeteer/chrome-headless-shell/linux-127.0.6533.88/chrome-headless-shell-linux64/chrome-headless-shell';
// 注意：/opt/meta-chromium/chrome 是被管的 Muse 浏览器二进制，CLI headless 起不来
//（Hatch WebGL domain policy 报错）；改用 puppeteer 缓存的标准 headless-shell。
const UI_DIR = '/home/hatch/workspace/notebook-agent/rust-shell/crates/notebook-agent/ui';
const PORT = 9333;
const OUT = '/home/hatch/workspace/notebook-agent/rust-shell/tests-headless/headless-ui-result.json';

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---- __TAURI__ 桩：canned 数据 + 调用记录 ---------------------------------
const STUB_SCRIPT = `
window.__calls = [];
window.__listeners = {};
window.__canned = {
  guideState: { completed: false, current_step: 'first-task', reopen_count: 0, steps: {
    'tailscale': { status: 'done', title: '点一下，连接你的电脑' },
    'install': { status: 'done', title: '下载、双击、打开即用' },
    'roots': { status: 'done', title: '授权文件夹' },
    'first-task': { status: 'pending', title: '第一次真实任务' },
    'recovery': { status: 'pending', title: '断线了怎么办' },
    'done': { status: 'pending', title: '完成' } } },
  approvals: [{ id: 'abc12345', tool: 'PowerShell', target: 'run/roots/demo/旧文件.txt', tier: 3, client: 'muse', status: 'pending' }],
};
window.__stub = function (cmd, args) {
  if (cmd === 'get_status') return Promise.resolve({ connected: true, child_alive: true, child_status: 'running', child_status_label: '已连接', port: 18790, device: 'MY-PC',
    tailscale: { checked: true, installed: true, logged_in: true }, guide: window.__canned.guideState,
    token_display: 'aB3x…', pending_approvals: window.__canned.approvals.length });
  if (cmd === 'get_guide_status') return Promise.resolve({ steps: [
    { id: 'tailscale', title: '点一下，连接你的电脑', what: '点一下面的按钮，应用帮你装好连接、登上你的账号。', stuck: '' },
    { id: 'install', title: '下载、双击、打开即用', what: '下载，双击，打开即用；连接码在这一步复制。', stuck: '' },
    { id: 'roots', title: '授权文件夹', what: '选 Muse 能碰的文件夹。', stuck: '' },
    { id: 'first-task', title: '第一次真实任务', what: '这一步让 Muse 真做一次事：读一个 demo 文件，再截一张图，工作区里看得到结果，证明连上且能用。', stuck: '' },
    { id: 'recovery', title: '断线了怎么办', what: '断了先报原因再给下一步。', stuck: '' },
    { id: 'done', title: '完成', what: '引导走完了。', stuck: '' } ], state: window.__canned.guideState });
  if (cmd === 'get_logs_tail') {
    var rows = [];
    for (var i = 0; i < 50; i++) {
      var kind = i % 5 === 4 ? 'desktop' : 'file';
      rows.push({ seq: i + 1, ts: new Date(Date.now() - (50 - i) * 60000).toISOString(), kind: kind,
        method: 'GET', endpoint: kind === 'desktop' ? '/desktop/mcp' : '/agent/v1/read',
        path: kind === 'desktop' ? null : 'demo/file' + i + '.txt', tool: kind === 'desktop' ? 'Click' : null,
        target: kind === 'desktop' ? 'Click label=1 button=left clicks=1' : null, tier: kind === 'desktop' ? 2 : 1,
        result: i === 49 ? 'approval-blocked' : 'ok', duration_ms: 9 + (i % 7), code: 200 });
    }
    return Promise.resolve(rows);
  }
  if (cmd === 'get_pending_approvals') return Promise.resolve(window.__canned.approvals.slice());
  if (cmd === 'approve' || cmd === 'deny') {
    window.__canned.approvals = window.__canned.approvals.filter(function (a) { return a.id !== args.approvalId; });
    return Promise.resolve(true);
  }
  if (cmd === 'get_roots') return Promise.resolve({ demo: { path: 'run/roots/demo', search: false, read: true, write: true } });
  if (cmd === 'get_token_display') return Promise.resolve({ display: 'aB3x…', shown_qr_svg: null });
  if (cmd === 'take_screenshot') return Promise.resolve({ ok: false, reason: '子进程未返回图片（沙箱 stub 无真实截图；真机复核）' });
  if (cmd === 'run_guide_step') {
    if (args.stepId === 'first-task') {
      window.__canned.guideState.steps['first-task'].status = 'done';
      window.__canned.guideState.current_step = 'recovery';
    }
    return Promise.resolve({ ok: true, outcome: 'done' });
  }
  if (cmd === 'reconnect') return Promise.resolve({ ok: true, diagnosis: { kind: 'ok', reason: '', next: '' } });
  if (cmd === 'show_token_once') return Promise.resolve({ token: null, qr_svg: null });
  if (cmd === 'rotate_token') return Promise.resolve({ ok: true, display: 'zZ9q…' });
  if (cmd === 'regenerate_token') return Promise.resolve({ token: 'RgNw7kQ2mZ9xR4tY8vB6cD3fG5hJ1kL0pO9iU8yT6wQ', qr_svg: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10"/></svg>', child_warning: null });
  if (cmd === 'revoke_token') return Promise.resolve(null);
  if (cmd === 'set_roots') return Promise.resolve(args.roots);
  if (cmd === 'mark_log_viewed') return Promise.resolve(null);
  if (cmd === 'check_for_updates') return Promise.resolve({ configured: false, available: false, reason: '更新未配置：Minisign 公钥未填' });
  if (cmd === 'confirm_update_download' || cmd === 'dismiss_update' || cmd === 'restart_to_install' || cmd === 'reopen_guide') return Promise.resolve(null);
  if (cmd === 'open_settings' || cmd === 'show_workbench' || cmd === 'quit_app') return Promise.resolve(null);
  return Promise.reject(new Error('stub 未实现命令：' + cmd));
};
window.__TAURI__ = {
  core: { invoke: function (cmd, args) { window.__calls.push({ cmd: cmd, args: args || {} }); return window.__stub(cmd, args || {}); } },
  event: { listen: function (ev, fn) { (window.__listeners[ev] = window.__listeners[ev] || []).push(fn); return Promise.resolve(function () {}); } },
};
`;

// ---- CDP 最小客户端 --------------------------------------------------------
class Cdp {
  constructor(wsUrl) {
    this.ws = new WebSocket(wsUrl);
    this.nextId = 1;
    this.pending = new Map();
    this.ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error(JSON.stringify(msg.error)));
        else resolve(msg.result);
      }
    };
  }
  ready() { return new Promise((res, rej) => { this.ws.onopen = res; this.ws.onerror = rej; }); }
  send(method, params) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params: params || {} }));
      setTimeout(() => { if (this.pending.has(id)) { this.pending.delete(id); reject(new Error('CDP 超时：' + method)); } }, 15000);
    });
  }
  async eval(expr) {
    const r = await this.send('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true });
    if (r.exceptionDetails) throw new Error('页面 JS 异常：' + JSON.stringify(r.exceptionDetails));
    return r.result.value;
  }
}

const results = [];
function check(name, ok, detail) {
  results.push({ name, ok: !!ok, detail: detail || '' });
  console.log((ok ? 'PASS' : 'FAIL') + '  ' + name + (detail ? ' — ' + detail : ''));
}

async function main() {
  const chrome = spawn(CHROME, [
    '--headless=new', '--no-sandbox', '--disable-gpu',
    `--remote-debugging-port=${PORT}`,
    '--user-data-dir=/tmp/muse-headless-ui-test',
    'about:blank',
  ], { stdio: 'ignore' });
  try {
    // 等 CDP 端口起来
    let targets = null;
    for (let i = 0; i < 30; i++) {
      try {
        const r = await fetch(`http://127.0.0.1:${PORT}/json/version`);
        if (r.ok) break;
      } catch { /* 未起 */ }
      await sleep(500);
    }
    // 新开一个 page target
    const created = await (await fetch(`http://127.0.0.1:${PORT}/json/new?file://${UI_DIR}/index.html`, { method: 'PUT' })).json();
    const cdp = new Cdp(created.webSocketDebuggerUrl);
    await cdp.ready();
    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');
    // 页面加载前注入 __TAURI__ 桩
    await cdp.send('Page.addScriptToEvaluateOnNewDocument', { source: STUB_SCRIPT });
    await cdp.send('Page.navigate', { url: `file://${UI_DIR}/index.html` });
    await sleep(2500); // 首轮轮询（2s 间隔）跑完

    // ① 引导条
    const guide = await cdp.eval(`(() => {
      const steps = [...document.querySelectorAll('#guide-steps .guide-step')];
      const now = steps.findIndex(s => s.classList.contains('now'));
      return { count: steps.length, now, titles: steps.map(s => s.textContent.trim()) };
    })()`);
    check('① 引导条 6 步渲染', guide.count === 6, `count=${guide.count}`);
    check('① 当前步是第 4 步（first-task）', guide.now === 3, `now index=${guide.now}`);

    // 点“再试一次”→ run_guide_step('first-task')，DOM 步态变化
    await cdp.eval(`document.querySelector('#guide-action [data-act="first-task"]').click()`);
    await sleep(2500);
    const guideAfter = await cdp.eval(`(() => {
      const steps = [...document.querySelectorAll('#guide-steps .guide-step')];
      const calls = window.__calls.filter(c => c.cmd === 'run_guide_step');
      return { firstTaskDone: steps[3].classList.contains('done'), now: steps.findIndex(s => s.classList.contains('now')),
        calls: calls.map(c => c.args.stepId) };
    })()`);
    check('① 点“再试一次”调 run_guide_step(first-task)', guideAfter.calls.includes('first-task'), JSON.stringify(guideAfter.calls));
    check('① 点完 first-task 步变 done，当前步移到第 5 步', guideAfter.firstTaskDone && guideAfter.now === 4, `done=${guideAfter.firstTaskDone} now=${guideAfter.now}`);

    // ② 设置页 4 个 tab 点一遍，只显一页
    await cdp.eval(`document.getElementById('btn-open-settings').click()`);
    await sleep(500);
    let settingsVisible = await cdp.eval(`!document.getElementById('settings-view').classList.contains('view-hidden')`);
    check('② 点“设置”打开设置页', settingsVisible === true, '');
    for (const tab of ['connection', 'roots', 'token', 'logs']) {
      await cdp.eval(`document.querySelector('#settings-tabs .tab[data-tab="${tab}"]').click()`);
      await sleep(400);
      const visible = await cdp.eval(`[...document.querySelectorAll('#settings-view .set-panel.on')].map(p => p.getAttribute('data-panel'))`);
      check(`② tab ${tab} 只显一页`, visible.length === 1 && visible[0] === tab, JSON.stringify(visible));
    }
    const rootsRows = await cdp.eval(`document.querySelectorAll('#roots-list .root-row').length`);
    check('② 授权文件夹页有 root 行', rootsRows >= 1, `rows=${rootsRows}`);
    const tokenChip = await cdp.eval(`document.getElementById('token-chip').textContent.trim()`);
    check('② 连接码页只显前 4 位', tokenChip === 'aB3x…', tokenChip);
    await cdp.eval(`document.getElementById('btn-back-workbench').click()`);
    await sleep(300);

    // ③ 审批弹窗：初始有一条 pending，点“允许一次”调 approve 且弹窗关闭
    // （前面的轮询已把 pending 审批渲染出来；若已被点过则重新注入一条）
    await cdp.eval(`window.__canned.approvals = [{ id: 'abc12345', tool: 'PowerShell', target: 'run/roots/demo/旧文件.txt', tier: 3, client: 'muse', status: 'pending' }]`);
    await sleep(2500);
    const modalBefore = await cdp.eval(`!document.getElementById('approval-modal').classList.contains('view-hidden')`);
    check('③ 有 pending 审批时弹窗出现', modalBefore === true, '');
    await cdp.eval(`document.getElementById('btn-approve').click()`);
    await sleep(2500);
    const approveCalls = await cdp.eval(`window.__calls.filter(c => c.cmd === 'approve').map(c => c.args.approvalId)`);
    check('③ 点“允许一次”调 approve', approveCalls.includes('abc12345'), JSON.stringify(approveCalls));
    const modalAfter = await cdp.eval(`document.getElementById('approval-modal').classList.contains('view-hidden')`);
    check('③ 批完弹窗关闭', modalAfter === true, '');

    // ④ 日志区：50 条、可滚动、filter 生效
    const logInfo = await cdp.eval(`(() => {
      const el = document.getElementById('log-scroll');
      const rows = document.querySelectorAll('#log-list li').length;
      return { rows, scrollHeight: el.scrollHeight, clientHeight: el.clientHeight };
    })()`);
    check('④ 日志区渲染 50 条', logInfo.rows === 50, `rows=${logInfo.rows}`);
    check('④ 日志区可滚动（scrollHeight > clientHeight）', logInfo.scrollHeight > logInfo.clientHeight, `${logInfo.scrollHeight} > ${logInfo.clientHeight}`);
    await cdp.eval(`document.querySelector('#log-chips .chip[data-filter="desktop"]').click()`);
    await sleep(2500);
    const desktopRows = await cdp.eval(`document.querySelectorAll('#log-list li').length`);
    check('④ filter“桌面”只剩桌面条目', desktopRows === 10, `rows=${desktopRows}（50 条里每 5 条 1 条桌面）`);
    await cdp.eval(`document.querySelector('#log-chips .chip[data-filter="all"]').click()`);
    await sleep(2500);

    // ⑥ 截一张图
    await cdp.eval(`document.getElementById('btn-take-shot').click()`);
    await sleep(800);
    const shot = await cdp.eval(`({ calls: window.__calls.filter(c => c.cmd === 'take_screenshot').length,
      big: document.getElementById('ws-big').textContent })`);
    check('⑥ “截一张图”调 take_screenshot', shot.calls >= 1, `calls=${shot.calls}`);
    check('⑥ stub 无真实截图时如实报“截图没取到”', shot.big === '截图没取到', shot.big);

    // 错误条：后端桩在位时不应出现
    const errHidden = await cdp.eval(`document.getElementById('err-banner').classList.contains('view-hidden')`);
    check('⑦ 桩在位时无“未连接”错误条', errHidden === true, '');

    // ⑧ P1：丢码恢复——设置页“重新生成”完整显示一次新码（复制+扫码），吊销后不再说重装
    await cdp.eval(`document.getElementById('btn-open-settings').click()`);
    await sleep(500);
    await cdp.eval(`document.querySelector('#settings-tabs .tab[data-tab="token"]').click()`);
    await sleep(400);
    const regenLabel = await cdp.eval(`document.getElementById('btn-rotate-token').textContent.trim()`);
    check('⑧ 设置页按钮已改叫“重新生成”', regenLabel === '重新生成', regenLabel);
    await cdp.eval(`window.confirm = function () { return true; }`);
    await cdp.eval(`document.getElementById('btn-rotate-token').click()`);
    await sleep(800);
    const regen = await cdp.eval(`(() => ({
      calls: window.__calls.filter(c => c.cmd === 'regenerate_token').length,
      rotateCalls: window.__calls.filter(c => c.cmd === 'rotate_token').length,
      note: document.getElementById('token-note').textContent,
      qrShown: !document.getElementById('qr-wrap').classList.contains('view-hidden'),
      qrHasSvg: document.getElementById('qr-card').innerHTML.includes('svg'),
    }))()`);
    check('⑧ 点“重新生成”调 regenerate_token（不再调 rotate_token）', regen.calls >= 1 && regen.rotateCalls === 0, `regenerate=${regen.calls} rotate=${regen.rotateCalls}`);
    check('⑧ 重新生成后提示“新的连接码并复制”', regen.note.includes('新的连接码') && regen.note.includes('剪贴板'), regen.note);
    check('⑧ 重新生成后二维码当场显出来', regen.qrShown && regen.qrHasSvg, `shown=${regen.qrShown} svg=${regen.qrHasSvg}`);
    await cdp.eval(`document.getElementById('btn-revoke-token').click()`);
    await sleep(800);
    const revoke = await cdp.eval(`(() => ({
      calls: window.__calls.filter(c => c.cmd === 'revoke_token').length,
      note: document.getElementById('token-note').textContent,
    }))()`);
    check('⑧ 点“吊销”调 revoke_token', revoke.calls >= 1, `calls=${revoke.calls}`);
    check('⑧ 吊销后不再说“需要重新安装”，改指“重新生成”', !revoke.note.includes('重新安装') && revoke.note.includes('重新生成'), revoke.note);
    await cdp.eval(`document.getElementById('btn-copy-token').click()`);
    await sleep(800);
    const copyNote = await cdp.eval(`document.getElementById('token-note').textContent`);
    check('⑧ 已显示过一次时“复制”指去设置页重新生成', copyNote.includes('重新生成'), copyNote);
    await cdp.eval(`document.getElementById('btn-back-workbench').click()`);
    await sleep(300);

    // ⑤ 托盘小窗
    const tray = await (await fetch(`http://127.0.0.1:${PORT}/json/new?file://${UI_DIR}/tray.html`, { method: 'PUT' })).json();
    const cdp2 = new Cdp(tray.webSocketDebuggerUrl);
    await cdp2.ready();
    await cdp2.send('Page.enable');
    await cdp2.send('Runtime.enable');
    await cdp2.send('Page.addScriptToEvaluateOnNewDocument', { source: STUB_SCRIPT });
    await cdp2.send('Page.navigate', { url: `file://${UI_DIR}/tray.html` });
    await sleep(2500);
    const trayInfo = await cdp2.eval(`(() => ({
      state: document.getElementById('tray-state').textContent.trim(),
      logItems: document.querySelectorAll('#tray-log li').length,
      token: document.getElementById('tray-token').textContent.trim(),
    }))()`);
    check('⑤ 托盘小窗状态“已连接”', trayInfo.state === '已连接', trayInfo.state);
    check('⑤ 托盘小窗最近三条', trayInfo.logItems === 3, `items=${trayInfo.logItems}`);
    check('⑤ 托盘小窗连接码只显前 4 位', trayInfo.token.includes('aB3x…'), trayInfo.token);
    await cdp2.eval(`document.getElementById('btn-tray-settings').click()`);
    await sleep(500);
    const trayCalls = await cdp2.eval(`window.__calls.filter(c => c.cmd === 'open_settings').length`);
    check('⑤ 托盘“打开设置”调 open_settings', trayCalls >= 1, `calls=${trayCalls}`);

    const failed = results.filter((r) => !r.ok);
    writeFileSync(OUT, JSON.stringify({ passed: results.filter((r) => r.ok).length, failed: failed.length, results }, null, 2));
    console.log(`\n${results.filter((r) => r.ok).length}/${results.length} 通过；结果写进 ${OUT}`);
    process.exit(failed.length ? 1 : 0);
  } finally {
    chrome.kill();
  }
}

main().catch((e) => {
  console.error('测试脚本异常：', e);
  writeFileSync(OUT, JSON.stringify({ error: String(e), results }, null, 2));
  process.exit(1);
});
