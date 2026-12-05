/* 世界资料库引导页
 *
 * 跟宿主的 ui-api 打交道：POST /ui-api/runs 起一次调用，轮询到终态，
 * 再 GET /export 取业务数据（跟 qqbetter_auto_reply 的 callPlugin 一个路子，
 * 只是这里用轮询代替 SSE，少一个文件、少一种出错姿势）。
 */
(function () {
  'use strict';

  // 面板嵌在宿主的 iframe 里，浏览器默认会"恢复上次滚动位置"。
  // 上次用户可能停在列表底部，重开面板就落在中间，看着像顶部（标题、开始按钮）
  // 整块不见了 —— 0.12.3 之前就有人以为是页面丢失。关掉恢复，一律从头看。
  if (typeof history !== 'undefined' && 'scrollRestoration' in history) {
    try { history.scrollRestoration = 'manual'; } catch (e) { /* 忽略 */ }
  }

  // 插件 id 固定，别从 URL 猜——宿主给的页面路径不一定带 /plugin/<id>/
  var pluginId = 'hoi4_advisor';
  // 宿主的面板接口挂在 <origin>/runs 这一组全局路由上（跟 qqbetter_auto_reply 同一个），
  // 靠 body 里的 plugin_id 区分是谁。之前自己拼 /plugin/<id>/ui-api/runs 就是那个 404。
  var RUNS = '/runs';

  var S = {
    game: null,       // {dir, version, mods}
    saves: [],        // 开始页列出来的存档
    save: '',         // 选中的存档路径
    selectedSave: -1,
    startup: null,    // 启动进度
    ready: false,     // 闸门：四步全绿才 true
    options: [],      // preview 出来的候选世界
    selected: 0,
    build: null,
    worlds: [],
    current: '',
    modsAll: [],      // 全量 mod 清单（含启动器没启用的），给勾选用
    skipped: [],      // 启用了但读不进来的 mod（要如实显示）
    parsed: null,     // 选中存档的解析结果（玩家/日期/师数/编制）
    dirSummary: '',   // 存档目录的构成，显示在列表标题上
    ddOpen: false,    // 存档下拉展不展开
    filter: '',       // 下拉里的过滤词
    parsing: false,   // 正在解析（防止连点两次）
    reached: 0,       // 走到过最远的一步：步骤条的圆点只让回到走过的步骤
    worldOk: false,   // 当前世界读好了没有：没有就锁着存档区（先世界、后存档）
    savesLoaded: false  // 存档列表至少列过一次：世界解锁时别用空列表去覆盖"正在列" 
  };

  // ── 小工具 ────────────────────────────
  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function num(n) { return (n == null ? 0 : n).toLocaleString('zh-CN'); }

  // 宿主把面板放进 sandboxed iframe，alert / confirm / prompt 全被浏览器吞掉，
  // 点了就像没反应。统一用页面内的提示条代替。
  function toast(msg, kind) {
    var el = $('toast');
    if (!el) return;
    el.textContent = msg;
    el.className = 'toast show' + (kind === 'err' ? ' err' : '');
    clearTimeout(toast._t);
    toast._t = setTimeout(function () { el.className = 'toast'; },
                          kind === 'err' ? 6000 : 3200);
  }

  async function call(entry, args) {
    var resp = await fetch(RUNS, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ plugin_id: pluginId, entry_id: entry, args: args || {} })
    });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    var j = await resp.json();
    var rid = j.run_id || j.id;
    if (!rid) throw new Error('没拿到 run_id');
    for (var i = 0; i < 300; i++) {
      await sleep(400);
      var p = await fetch(RUNS + '/' + rid);
      if (!p.ok) continue;
      var rec = await p.json();
      if (['succeeded', 'failed', 'canceled', 'timeout'].indexOf(rec.status) < 0) continue;
      if (rec.status !== 'succeeded') throw new Error('调用失败：' + rec.status);
      var exp = await fetch(RUNS + '/' + rid + '/export');
      if (!exp.ok) return {};
      var payload = await exp.json();
      var items = payload.items || [];
      var item = items.filter(function (x) { return x.type === 'json' && x.json; })[0] || items[0];
      var raw = (item && item.json) || {};
      // 剥掉宿主的 {success, data} 壳
      while (raw && raw.data && typeof raw.data === 'object' &&
             ('success' in raw.data || 'error' in raw.data)) raw = raw.data;
      if (raw && raw.success && raw.data && typeof raw.data === 'object') raw = raw.data;
      return raw || {};
    }
    throw new Error('等太久了');
  }

  // ── 步骤切换 ──────────────────────────
  //
  // 0.12.6：以前只有 go() 能切页，而 go() 只在"下一步"里被调 —— 进了第 1 步
  // 就再也回不到「开始」。现在记住走到过最远的一步（S.reached），步骤条的圆点
  // 可以点回走过的任意一步（见 bindSteps）。没走过的点不响应，免得跳过
  // 「找到游戏 → 选世界 → 读取」的门槛，进到一个空页面。
  function go(n) {
    if (n >= 0 && n <= 4) S.reached = Math.max(S.reached || 0, n);
    ['s0', 's1', 's2', 's3', 's4', 's5', 's6'].forEach(function (id) {
      var el = $(id);
      if (el) el.classList.toggle('hidden', Number(id.slice(1)) !== n);
    });
    var dots = document.querySelectorAll('.step-dot');
    for (var i = 0; i < dots.length; i++) {
      var s = Number(dots[i].dataset.s);
      dots[i].classList.toggle('on', s === n);
      dots[i].classList.toggle('done', s < n);
      dots[i].classList.toggle('reach', s <= (S.reached || 0));
      if (s === n) dots[i].setAttribute('aria-current', 'step');
      else dots[i].removeAttribute('aria-current');
    }
    $('steps').classList.toggle('hidden', n === 5 || n === 6);
    // 0.15.2：记住当前视图——面板重开不再被弹回选世界向导（用户修过一次
    // 被构建覆盖的那个跳回 bug，这次把它做进源码树，构建不会再丢）。
    try { localStorage.setItem('hoi4_view', String(n)); } catch (e) {}
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  // 步骤条的圆点：点走过的任意一步就回去
  function bindSteps() {
    var dots = document.querySelectorAll('.step-dot');
    for (var i = 0; i < dots.length; i++) {
      (function (dot) {
        dot.onclick = function () {
          var s = Number(dot.dataset.s);
          if (!(s <= (S.reached || 0))) {
            toast('还没走到这一步，先按上面的按钮往下走');
            return;
          }
          go(s);
          if (s === 0 && !S.saves.length) loadSaves();   // 第一次没扫出来，回来时再试一次
        };
      })(dots[i]);
    }
  }

  // ── 第 1 步 ───────────────────────────
  function renderGame(g) {
    S.game = g;
    // 开始页那一行也要写（以前只有第 1 步的 rows 被写，s0 那行一直挂着"正在找…"）
    var g0 = $('s0-game');
    if (g0) {
      g0.innerHTML = g
        ? ('<span class="mono">' + esc(g.dir) + '</span>' +
           (g.version ? ' <span class="chip ok">' + esc(g.version) + '</span>' : ''))
        : '<span style="color:#b45309">没找到（下一步可以手动指定目录）</span>';
    }
    var dir = $('s1-game'), ver = $('s1-ver'), mods = $('s1-mods'), note = $('s1-note');
    if (!g) {
      dir.textContent = '没找到';
      ver.textContent = '—';
      mods.textContent = '—';
      note.className = 'note warn';
      note.innerHTML = '没找到游戏目录。点「手动指定目录」，选到 <span class="mono">Hearts of Iron IV</span> 那一层（里面有 <span class="mono">hoi4.exe</span>）。';
      $('s1-next').disabled = true;
      return;
    }
    dir.innerHTML = '<span class="mono">' + esc(g.dir) + '</span>';
    ver.textContent = g.version || '未知';
    var ms = g.mods || [];
    if (!ms.length) {
      mods.innerHTML = '<span class="chip off">没有启用任何 mod</span>';
    } else {
      mods.innerHTML = ms.map(function (m) {
        return '<span class="chip ok">' + esc(m.name) +
               (m.version ? ' ' + esc(m.version) : '') + '</span>';
      }).join('');
    }
    note.className = 'note';
    note.textContent = '找到 ' + (ms.length ? ms.length + ' 个启用的 mod' : '原版环境') + '，可以往下走了。';
    $('s1-next').disabled = false;
  }

  async function loadSnapshot(gameDir, stay) {
    var r = await call('world_snapshot', gameDir ? { game_dir: gameDir } : {});
    var game = (r.game && r.game.game_dirs && r.game.game_dirs[0]) || null;
    renderGame(game);
    S.worlds = r.worlds || [];
    S.current = r.current || '';
    S.skipped = r.skipped || [];      // 启用了但读不进来的 mod
    renderWorldGate();                // 世界闸门：存档区锁不锁由它决定
    // 只有"已经定了用哪份世界"才自动进管理页。有资料库但没指定 current 的
    // （比如刚加了第二份世界）留在开始页，让他先选一份。
    if (S.current && S.worlds.length && !gameDir && !stay) {
      renderWorlds();
      go(5);          // 已经有资料库，直接进管理页
    }
  }

  async function loadPreview() {
    if (!S.game) return;
    $('s2-list').innerHTML = '<div class="note">正在清点省和州…</div>';
    try {
      var r = await call('world_preview', { game_dir: S.game.dir });
      S.options = r.options || [];
      S.modsAll = r.all_mods || [];
      S.skipped = r.skipped || [];
      S.selected = Math.max(0, S.options.length - 1);   // 默认选「带 mod」那份
      renderOptions();
      renderModPicker();
    } catch (e) {
      $('s2-list').innerHTML = '<div class="note err">清点失败：' + esc(e.message) + '</div>';
    }
  }

  // 全量 mod 勾选：想读启动器里没启用的 mod（给 TFR 单独建一份数据）用这里
  function renderModPicker() {
    var wrap = $('s2-pickwrap'), box = $('s2-mods'), note = $('s2-picknote');
    if (!wrap || !box) return;
    if (!S.modsAll.length) { wrap.classList.add('hidden'); return; }
    wrap.classList.remove('hidden');
    box.innerHTML = S.modsAll.map(function (m, i) {
      return '<label class="opt" style="display:flex;gap:8px;align-items:center">' +
        '<input type="checkbox" data-mi="' + i + '"' + (m.enabled ? ' checked' : '') + '>' +
        '<span>' + esc(m.name) + (m.enabled ? ' <b>（启动器里已启用）</b>' : '') +
        '</span></label>';
    }).join('');
    var bits = [];
    if (S.skipped.length) {
      bits.push('⚠ 有 ' + S.skipped.length + ' 个启用的 mod 读不进来：' +
        S.skipped.map(function (s) { return esc(s.name) + '（' + esc(s.reason) + '）'; }).join('；'));
    }
    note.innerHTML = bits.join('<br>');
    note.className = bits.length ? 'note err' : 'note hidden';
  }

  function pickedModNames() {
    var out = [];
    document.querySelectorAll('#s2-mods input[data-mi]').forEach(function (el) {
      if (el.checked) {
        var m = S.modsAll[parseInt(el.getAttribute('data-mi'), 10)];
        if (m) out.push(m.name);
      }
    });
    return out;
  }

  function renderOptions() {
    var box = $('s2-list');
    if (!S.options.length) {
      box.innerHTML = '<div class="note err">这个目录下没有能读的世界。</div>';
      $('s2-build').disabled = true;
      return;
    }
    $('s2-build').disabled = false;
    box.innerHTML = S.options.map(function (o, i) {
      var isMod = (o.mods || []).length > 0;
      return '<div class="opt' + (i === S.selected ? ' sel' : '') + '" data-i="' + i + '">' +
        '<div><div class="t">' + esc(o.label) + '</div>' +
        '<div class="m">' + (isMod ? esc((o.mod_names || []).join('、')) : '不带任何 mod 的原始地图') +
        (o.error ? '<br><span style="color:#ef4444">' + esc(o.error) + '</span>' : '') +
        '</div></div>' +
        '<div class="n">' +
          '<b>' + num(o.provinces) + '</b>省' +
          '<b>' + num(o.states) + '</b>州' +
        '</div></div>';
    }).join('');
    Array.prototype.forEach.call(box.querySelectorAll('.opt'), function (el) {
      el.onclick = function () {
        S.selected = Number(el.dataset.i);
        renderOptions();
      };
    });
  }

  // ── 第 3 步：进度 ─────────────────────
  function applyProgress(b) {
    if (!b) return;
    S.build = b;
    var pct = Math.max(0, Math.min(100, Number(b.percent) || 0));
    $('s3-fill').style.width = pct + '%';
    $('s3-pct').textContent = pct.toFixed(0) + '%';
    $('s3-phase').textContent = b.phase || (b.running ? '读取中…' : '准备中…');
    if (b.error) {
      $('s3-log').className = 'note err';
      $('s3-log').textContent = '出错了：' + b.error;
    } else if (!b.running && b.ok) {
      $('s3-log').className = 'note';
      $('s3-log').textContent = '读好了。';
    }
  }

  async function pollBuild() {
    for (var i = 0; i < 900; i++) {           // 最长约 6 分钟
      await sleep(500);
      var b = null;
      try { b = await call('world_progress'); } catch (e) { continue; }
      applyProgress(b);
      if (!b.running) {
        if (b.ok) {
          showDone(b);
          return;
        }
        $('s3-log').className = 'note err';
        $('s3-log').textContent = '出错了：' + (b.error || '未知原因');
        $('s3-back').disabled = false;
        return;
      }
    }
    $('s3-log').className = 'note err';
    $('s3-log').textContent = '等太久了，可能卡住了。';
    $('s3-back').disabled = false;
  }

  function showDone(b) {
    var r = b.result || {};
    $('s4-name').innerHTML = '<span class="mono">' + esc(b.world_id || '') + '</span>';
    $('s4-size').textContent = num(r.provinces) + ' 个省 / ' + num(r.states) +
                               ' 个州 / ' + num(r.countries) + ' 个国家';
    $('s4-time').textContent = (r.build_seconds || 0) + ' 秒';
    var warns = b.warnings || [];
    var wn = $('s4-warn');
    if (warns.length) {
      wn.classList.remove('hidden');
      wn.innerHTML = '<b>说明：</b><ul><li>' + warns.map(esc).join('</li><li>') + '</li></ul>';
    } else {
      wn.classList.add('hidden');
    }
    go(4);
    loadSnapshot(undefined, true);   // 只刷新数据，别把完成页顶掉
  }

  // ── 管理页 ────────────────────────────
  function renderWorlds() {
    var box = $('s5-list');
    if (!S.worlds.length) {
      box.innerHTML = '<div class="note">还没有任何资料库。点「再读一个世界」开始。</div>';
      return;
    }
    box.innerHTML = S.worlds.map(function (w) {
      return '<div class="wrow"><div>' +
        '<div class="t"><span class="dot' + (w.current ? ' on' : '') + '"></span>' + esc(w.label) + '</div>' +
        '<div class="m">' + num(w.provinces) + ' 省 · ' + num(w.states) + ' 州 · ' +
        num(w.countries) + ' 国名 · 邻接 ' + num(w.adjacency || 0) + ' 省 · 游戏 ' +
        esc(w.game_version || '?') + ' · 生成于 ' + esc(w.built_at || '?') +
        (w.stale ? ' · <b style="color:#d97706">⚠ 文件改过，建议重建</b>' : '') +
        '</div></div>' +
        '<div class="btns">' +
          (w.current ? '<span class="chip ok">当前使用中</span>'
                     : '<button data-sw="' + esc(w.id) + '">切到这个</button>') +
          (w.current ? '' : '<button class="danger" data-del="' + esc(w.id) + '">删除</button>') +
        '</div></div>';
    }).join('');

    Array.prototype.forEach.call(box.querySelectorAll('[data-sw]'), function (b) {
      b.onclick = async function () {
        b.disabled = true;
        try {
          await call('world_switch', { world_id: b.dataset.sw });
          await loadSnapshot();
        } catch (e) { toast('切换失败：' + e.message, 'err'); }
        b.disabled = false;
      };
    });
    Array.prototype.forEach.call(box.querySelectorAll('[data-del]'), function (b) {
      b.onclick = async function () {
        // confirm() 同样被 iframe 吞掉，改成「再点一次才真删」
        if (b.dataset.armed !== '1') {
          if (S.armedDel && S.armedDel !== b) {
            S.armedDel.dataset.armed = '';
            S.armedDel.textContent = '删除';
          }
          b.dataset.armed = '1';
          b.textContent = '再点一次删除';
          S.armedDel = b;
          toast('再点一次就真的删掉这份资料库（随时可以重读）');
          return;
        }
        b.dataset.armed = '';
        b.textContent = '删除';
        S.armedDel = null;
        b.disabled = true;
        try {
          await call('world_delete', { world_id: b.dataset.del });
          await loadSnapshot();
        } catch (e) { toast('删除失败：' + e.message, 'err'); }
        b.disabled = false;
      };
    });
  }

  // ── 事件绑定 ──────────────────────────
  // ── 游戏视图（0.15.2）：接管师表 + 画前线 ─────────
  async function loadGameView() {
    var info = $('s6-info');
    var err = $('s6-err');
    var box = $('s6-table');
    if (info) info.textContent = '读取中…';
    if (err) { err.className = 'note hidden'; err.textContent = ''; }
    var r = await call('game_view', {});
    if (!r.connected) {
      if (info) info.textContent = '游戏没连上';
      if (err) { err.className = 'note err'; err.textContent = r.error || ''; }
      if (box) box.innerHTML = '';
      return;
    }
    if (info) {
      info.textContent = '已连接（玩家 ' + (r.player || '—') +
        '，接管 ' + (r.roster_count || 0) + ' 师）';
    }
    if (r.error && err) {
      err.className = 'note warn';
      err.textContent = r.error;
    }
    var rows = (r.units || []).map(function (u) {
      return '<tr><td style="padding:4px 8px">' + esc(u.name || '—') +
        '</td><td style="padding:4px 8px">' + esc(u.army || '—') +
        '</td><td style="padding:4px 8px" class="mono">省' +
        esc(String(u.prov)) + '</td></tr>';
    });
    if (box) {
      box.innerHTML = rows.length
        ? '<table style="width:100%;border-collapse:collapse">' +
          '<thead><tr><th align="left" style="padding:4px 8px">师</th>' +
          '<th align="left" style="padding:4px 8px">集团军</th>' +
          '<th align="left" style="padding:4px 8px">位置</th></tr></thead>' +
          '<tbody>' + rows.join('') + '</tbody></table>'
        : '<div class="note">接管表是空的——对猫娘说「接管第X集团军」把师并进来。</div>';
    }
    loadRecentLog().catch(function () {});
  }

  async function loadRecentLog() {
    var box = $('s6-log');
    if (!box) return;
    try {
      var r = await call('recent_log', { tail: 40 });
      box.textContent = (r.lines || []).join('\n') || '（暂无日志）';
      box.scrollTop = box.scrollHeight;
    } catch (e) { /* 轮询失败静默，下一轮再试 */ }
  }

  // ── 就绪进度（0.16.8）：顶部徽标 + 游戏面板进度块，2 秒轮询 ──
  // 五步（游戏连接/存档解析/玩家国家/全服版图/前线结构）全绿之前，
  // 画线按钮是灰的——免得猫娘在数据没加载完时调工具报「没段/超时」。
  var READY = { ready: false, percent: 0, summary: '', steps: [] };
  function renderReady(r) {
    if (r && typeof r === 'object') READY = r;
    var pct = Math.max(0, Math.min(100, Number(READY.percent || 0)));
    var ok = !!READY.ready;
    var txt = ok ? '● 就绪，可以用了' : ('● 加载中 ' + pct + '%');
    var badge = $('ready-badge');
    if (badge) { badge.textContent = txt; badge.className = 'ready-badge ' + (ok ? 'ok' : 'off'); }
    // 0.16.14：标题旁的版本号读真实插件版本（readiness 回传），不再是模板里写死的旧号
    var bt = $('build-tag');
    if (bt && rd && rd.version) bt.textContent = 'v' + rd.version;
    var fill = $('ready-fill'), bar = $('ready-bar');
    if (fill) fill.style.width = pct + '%';
    if (bar) bar.title = READY.summary || '';
    var draw = $('s6-draw');
    if (draw) {
      draw.disabled = !ok;
      draw.title = ok ? '' : (READY.summary || '还在加载');
      draw.textContent = ok ? '画前线（自动编排）' : ('画前线（等加载 ' + pct + '%）');
    }
  }
  async function loadReadiness() {
    try { renderReady(await call('readiness', {})); }
    catch (e) { /* 轮询失败静默，下一轮再试 */ }
  }

  function bind() {
    $('s1-rescan').onclick = function () { go(1); loadSnapshot().catch(function (e) { toast(e.message, 'err'); }); };
    $('s1-manual').onclick = function () {
      // 不能用 prompt()：面板在 sandboxed iframe 里，浏览器直接吞掉弹窗，看着就像"没反应"
      var row = $('s1-manrow');
      if (!row) return;
      row.classList.remove('hidden');
      var inp = $('s1-maninput');
      if (inp) { inp.value = S.game ? S.game.dir : ''; inp.focus(); inp.select(); }
    };
    $('s1-manok').onclick = function () {
      var inp = $('s1-maninput');
      var p = inp ? inp.value.trim() : '';
      if (!p) return;
      $('s1-manrow').classList.add('hidden');
      loadSnapshot(p).catch(function (e) { toast('读取失败：' + e.message, 'err'); });
    };
    $('s1-mancancel').onclick = function () {
      $('s1-manrow').classList.add('hidden');
    };
    $('s1-next').onclick = function () {
      if (!S.game) return;
      go(2);
      loadPreview();
    };
    $('s2-back').onclick = function () { go(1); };
    var startBuild = async function (payload) {
      $('s3-fill').style.width = '0%';
      $('s3-pct').textContent = '0%';
      $('s3-phase').textContent = '准备中…';
      $('s3-log').className = 'note';
      $('s3-log').textContent = '读地图是这次最慢的一步，扫完就快了。';
      $('s3-back').disabled = true;
      await call('world_build', payload);
      go(3);
      pollBuild();
    };
    if ($('s2-pickbuild')) {
      $('s2-pickbuild').onclick = async function () {
        var names = pickedModNames();
        $('s2-pickbuild').disabled = true;
        try {
          // 一个都不勾就是读原版——这也是一种合法选择，别拦
          await startBuild({ game_dir: S.game.dir, mod_names: names });
        } catch (e) {
          toast('启动失败：' + e.message, 'err');
        }
        $('s2-pickbuild').disabled = false;
      };
    }
    $('s2-build').onclick = async function () {
      var opt = S.options[S.selected];
      if (!opt) return;
      if (opt.error) { toast('这份读不了：' + opt.error, 'err'); return; }
      $('s2-build').disabled = true;
      try {
        var mods = (opt.mods || []).map(function (_, i) { return i + 1; });
        await startBuild({ game_dir: S.game.dir, mod_indexes: mods });
      } catch (e) {
        toast('启动失败：' + e.message, 'err');
      }
      $('s2-build').disabled = false;
    };
    $('s3-back').onclick = function () { go(2); };
    // 读完世界：回开始页接着选存档（这是新的顺序：世界 → 存档 → 启动）
    $('s4-done').onclick = function () {
      loadSnapshot(undefined, true).then(function () {
        renderWorldGate();
        go(0);
        toast('世界读好了。现在选这局的存档，再「开始启动」');
      }).catch(function (e) { toast('刷新状态失败：' + e.message, 'err'); go(0); });
    };
    $('s4-manage').onclick = function () { loadSnapshot().then(function () { renderWorlds(); go(5); }); };
    $('s5-add').onclick = function () { go(1); };
    $('s5-resave').onclick = function () { go(0); loadSaves(); };
    // 「回到引导」= 回开始页（那里现在是世界 + 存档 + 启动一条龙），不是去第 1 步
    $('s5-back').onclick = function () { renderWorldGate(); go(0); };

    // ── 游戏视图（0.15.2）──
    $('nav-game').onclick = function () {
      go(6);
      loadGameView().catch(function (e) { toast(e.message, 'err'); });
    };
    $('s6-refresh').onclick = function () {
      loadGameView().catch(function (e) { toast(e.message, 'err'); });
    };
    $('s6-back').onclick = function () { go(0); loadSaves(); };
    // 日志窗口：游戏视图可见时每 3 秒轮询一次
    setInterval(function () {
      var s6 = $('s6');
      if (s6 && !s6.classList.contains('hidden')) {
        loadRecentLog().catch(function () {});
      }
    }, 3000);
    // 就绪进度：顶部徽标任何视图都看得见，2 秒一刷
    renderReady(READY);
    loadReadiness().catch(function () {});
    setInterval(function () { loadReadiness().catch(function () {}); }, 2000);
    $('s6-draw').onclick = async function () {
      if (!READY.ready) { toast(READY.summary || '还在加载，等进度条走完再画', 'err'); return; }
      var t = (($('s6-target') || {}).value || '').trim();
      if (!t) { toast('填目标国名，比如「波兰」', 'err'); return; }
      var btn = $('s6-draw');
      btn.disabled = true;
      try {
        var r0 = await call('draw_front', { target: t });
        if (!r0.started) {
          toast(r0.error || '启动失败', 'err');
          btn.disabled = false;
          return;
        }
        // 后台编排（0.15.5）：轮询进度，完成刷师表
        for (var i = 0; i < 300; i++) {
          await sleep(1000);
          var st = await call('draw_front_status', {});
          if (st.progress) { toast(st.progress); }
          if (!st.running) {
            btn.disabled = false;
            if (st.error) { toast(st.error, 'err'); }
            else {
              toast('编排完成：' + (((st.result || {}).drawn) || 0) + ' 条前线已画');
            }
            loadGameView().catch(function () {});
            return;
          }
        }
        btn.disabled = false;
        toast('编排等太久了（后台还在跑，稍后刷新看结果）', 'err');
      } catch (e) {
        btn.disabled = false;
        toast(e.message, 'err');
      }
    };
    // 第 1 步以前没有"上一步"，只能一路往前，回不到选存档 —— 补一个
    if ($('s1-back')) $('s1-back').onclick = function () { go(0); };
    bindSteps();
  }

  // ── 第 0 步：世界 → 存档 → 启动 ──────────
  //
  // 三条纪律（前两条是被用户直接指着鼻子骂出来的）：
  //   1) 存档一百多份，全平铺在页面上根本找不到自己要的那份 → 收进下拉，
  //      顺带能打字过滤（名字 / 玩家 / 年份都算）
  //   2) 选中 ≠ 解析。解析一份 100 MB 的档要二三十秒，不能"手指一碰就开始闷头读"，
  //      要留一个明确的「解析这份存档」按键，用户按下去才动手
  //   3) 顺序不能反：先把世界读好（= 先定 mod），再选存档启动 —— 0.12.7 改的
  // ── 世界闸门：没读世界就不让选存档（0.12.7） ──────────
  //
  // 用户原话：「界面应该先做解析世界，解析完世界才能选存档启动，这样才符合
  // 先选 mod 再开游戏的正常操作顺序」。所以开始页的顺序改成
  // 世界 → 存档 → 启动，世界那一块没就绪时，存档区整块锁住。
  //
  // "世界就绪"的判据是「有一份被设为当前的世界」（S.worlds 里 current=true），
  // 不是"有资料库" —— 有三份但没指定用哪份，等于不知道这局叫什么名字。
  function currentWorld() {
    for (var i = 0; i < S.worlds.length; i++) {
      if (S.worlds[i].current) return S.worlds[i];
    }
    return null;
  }

  // 按钮状态只在这里算：以前 pickSave / loadSaves / parseSelected 各写一遍
  // disabled，加了世界闸门之后三处必然打架
  function syncButtons() {
    var s = S.saves[S.selectedSave];
    var canParse = !!S.worldOk && !!s && !s.error && !S.parsing;
    var b = $('s0-parse');
    if (b) b.disabled = !canParse;
    var g = $('s0-go');
    if (g) g.disabled = !(S.worldOk && S.parsed && s && !s.error);
  }

  function renderWorldGate() {
    var w = currentWorld();
    var ok = !!w;
    S.worldOk = ok;

    var nameEl = $('s0-world-name');
    var metaEl = $('s0-world-meta');
    var badge = $('s0-world-badge');
    var warn = $('s0-world-warn');
    var readBtn = $('s0-world-read');
    var sec = $('s0-savesec');
    var lock = $('s0-savelock');
    if (!nameEl) return;

    var lines = [];
    if (!ok) {
      nameEl.textContent = '还没读过世界';
      metaEl.textContent = S.worlds.length
        ? ('资料库里有 ' + S.worlds.length + ' 份，但还没定用哪一份。')
        : ('这张地图还没读进资料库。不读的话我不知道你的省、州、国各叫什么，' +
           '后面说的地名全是原版的。');
      badge.className = 'chip off';
      badge.textContent = '待读取';
      if (readBtn) readBtn.textContent = S.worlds.length ? '去选一份 →' : '读取世界 →';
      warn.classList.add('hidden');
    } else {
      var st = w.mod_state || {};
      var same = st.same !== false;
      nameEl.textContent = w.label || w.id;
      metaEl.innerHTML = num(w.provinces) + ' 省 · ' + num(w.states) + ' 州 · ' +
        num(w.countries) + ' 国名 · 游戏 ' + esc(w.game_version || '?') +
        ' · 建于 ' + esc(w.built_at || '?') +
        '<br><span class="mono">' + esc(w.id) + '</span>';
      badge.className = 'chip ' + (same ? 'ok' : 'warn');
      badge.textContent = same ? '跟当前 mod 一致' : 'mod 对不上';

      // 这里说清"差在哪"：世界按什么建的、你现在启用什么。不说清就是"莫名其妙"
      if (!same) {
        var a = (st.world || []).join(' + ') || '原版';
        var b = (st.enabled || []).join(' + ') || '原版';
        if ((st.missing || []).length) {
          lines.push('<b>世界没读进去：</b>' + esc(st.missing.join('、')) +
                     '（世界是按「' + esc(a) + '」建的，你现在启用的是「' + esc(b) + '」）');
        }
        if ((st.extra || []).length) {
          lines.push('<b>世界多出来：</b>' + esc(st.extra.join('、')) +
                     '（你这次启动没启用它，世界是按「' + esc(a) + '」建的）');
        }
        lines.push('不影响启动，只是省名/州名可能对不上。要准就按上面那个键重读一遍。');
      }
      if (S.skipped && S.skipped.length) {
        lines.push('<b>启用了但读不进来：</b>' + S.skipped.map(function (s) {
          return esc(s.name || '(无名)') + '（' + esc(s.reason || '') + '）';
        }).join('；') + '。这几个 mod 的地图改动不会进资料库。');
      }
      if (w.stale) lines.push('世界文件在生成之后被改过，建议重读一遍。');
      (w.warnings || []).forEach(function (t) { lines.push(esc(t)); });

      if (lines.length) {
        warn.innerHTML = lines.join('<br>');
        warn.classList.remove('hidden');
      } else {
        warn.classList.add('hidden');
      }
      if (readBtn) readBtn.textContent = '重新读一遍世界';
    }

    // 锁 / 解锁存档区
    if (sec) sec.classList.toggle('locked', !ok);
    if (lock) lock.classList.toggle('hidden', ok);
    var ddbtn = $('s0-ddbtn');
    if (ddbtn) ddbtn.disabled = !ok;
    if (!ok) {
      // 锁着的时候"共 129 份 / 挑一份存档"这些话是矛盾的，先收起来
      var cnt0 = $('s0-count');
      if (cnt0) cnt0.textContent = '';
      var info0 = $('s0-info');
      if (info0) { info0.className = 'note'; info0.textContent = ''; }
    } else if (S.savesLoaded) {
      renderSaves();          // 解锁后把份数、选中状态补回来（还没列完就别覆盖"正在列"）
    }
    syncButtons();
  }

  // 点开存档下拉（世界没读就不给开）
  function ddOpen(on) {
    if (on && !S.worldOk) {
      toast('先读完世界再选存档——顺序是先 mod / 世界，再开这局');
      return;
    }
    S.ddOpen = !!on;
    var dd = $('s0-dd'), panel = $('s0-ddpanel'), btn = $('s0-ddbtn');
    if (dd) dd.classList.toggle('open', S.ddOpen);
    if (panel) panel.classList.toggle('hidden', !S.ddOpen);
    if (btn) btn.setAttribute('aria-expanded', S.ddOpen ? 'true' : 'false');
    if (!S.ddOpen) return;
    // 每次展开都从干净的全量表开始（上次的过滤词留着会让人以为存档少了）
    S.filter = '';
    var f = $('s0-filter');
    if (f) f.value = '';
    renderSaves();
    // 把已选中的那行滚到看得见的地方，不然 129 行要在里面翻半天
    try {
      var sel = document.querySelector('#s0-saves .dd-item.sel');
      if (sel && sel.scrollIntoView) sel.scrollIntoView({ block: 'nearest' });
    } catch (e) { /* 老浏览器没有 scrollIntoView 的 options，忽略 */ }
  }

  // 触发条上那行小字：玩家 · 日期 · 版本 · 大小（目录在下面用 chip 显示，别重复两遍）
  function saveMetaText(s) {
    if (!s) return '';
    if (s.error) return '读不了：' + s.error;
    var bits = [];
    if (s.player) bits.push(s.player);
    if (s.date_text) bits.push(s.date_text);
    if (s.version) bits.push(s.version);
    if (s.size_mb != null) bits.push(s.size_mb + ' MB');
    return bits.join(' · ');
  }

  function setParseLabel(done) {
    var b = $('s0-parse');
    if (b) b.textContent = done ? '重新解析' : '解析这份存档';
  }

  function renderSaves() {
    var box = $('s0-saves');
    var cnt = $('s0-count');
    var cur = (S.selectedSave >= 0 && S.saves[S.selectedSave]) || null;

    // 折叠着的那一条：选中谁就写谁，没选就写"挑一份"
    var nameEl = $('s0-picked'), metaEl = $('s0-pickmeta');
    if (nameEl) {
      nameEl.textContent = !S.worldOk
        ? '先读世界'
        : (cur ? cur.name : (S.saves.length ? '还没选存档' : '没找到存档'));
    }
    if (metaEl) {
      var meta = cur ? saveMetaText(cur) : '';
      if (cur && cur.dir_label) meta += ' · ' + cur.dir_label;
      metaEl.textContent = !S.worldOk
        ? '世界读完这里才能选'
        : (cur ? meta
               : (S.saves.length ? '点这里挑一份（共 ' + S.saves.length + ' 份）'
                                 : '存档目录里一份都没有'));
    }
    if (cnt) {
      // 世界没读完时别报"共 129 份"—— 那会儿存档区是锁着的，说了也没用
      cnt.textContent = (S.worldOk && S.saves.length)
        ? ('共 ' + S.saves.length + ' 份，按修改时间倒序（' + (S.dirSummary || '') + '）')
        : '';
    }

    // 份数多的时候给个过滤框，不然滚 129 行也是受罪
    var fw = $('s0-filterwrap');
    if (fw) fw.classList.toggle('hidden', S.saves.length <= 8);

    if (!S.saves.length) {
      box.innerHTML = '<div class="dd-empty">没找到任何存档。先让游戏存一次档，' +
                      '或者确认游戏的「存档目录」在哪。</div>';
      return;
    }

    var kw = (S.filter || '').trim().toLowerCase();
    var rows = [];
    S.saves.forEach(function (s, i) {
      if (kw) {
        var hay = [s.name, s.player, s.date_text, s.version, s.dir_label,
                   s.binary ? '二进制' : ''].join(' ').toLowerCase();
        if (hay.indexOf(kw) < 0) return;
      }
      rows.push(i);
    });

    if (!rows.length) {
      box.innerHTML = '<div class="dd-empty">没有匹配「' + esc(S.filter) + '」的存档</div>';
      return;
    }

    box.innerHTML = rows.map(function (i) {
      var s = S.saves[i];
      var tags = '<span class="chip">' + esc(s.dir_label || '存档目录') + '</span>';
      if (s.binary) tags += '<span class="chip off">二进制</span>';
      if (s.error) tags += '<span class="chip off">读不了</span>';
      return '<div class="dd-item' + (i === S.selectedSave ? ' sel' : '') +
        (s.error ? ' off' : '') + '" data-sv="' + i + '" role="option">' +
        '<span class="dd-tick">' + (i === S.selectedSave ? '✓' : '') + '</span>' +
        '<div class="dd-main">' +
          '<div class="t">' + esc(s.name) + '</div>' +
          '<div class="m">' + esc(saveMetaText(s)) + '</div>' +
          '<div class="m">' + tags + '</div>' +
        '</div></div>';
    }).join('');

    Array.prototype.forEach.call(box.querySelectorAll('[data-sv]'), function (el) {
      el.onclick = function () { pickSave(Number(el.dataset.sv)); };
    });
  }

  // 选中提示只在这里写：世界没读完就留白（否则会跟世界卡的"先读世界"打架）
  function renderSaveHint() {
    var box = $('s0-info');
    if (!box) return;
    if (!S.worldOk) { box.className = 'note'; box.textContent = ''; return; }
    if (S.parsed) { renderParse({ ok: true, info: S.parsed }); return; }
    var keep = S.saves[S.selectedSave];
    box.className = 'note';
    box.innerHTML = keep
      ? ('已选中 <b>' + esc(keep.name) + '</b>。点「解析这份存档」，' +
         '我先看一眼这是哪一局（玩家国、日期、多少师）。')
      : '在上面的下拉里选一份存档，再点「解析这份存档」——解析完才能「开始启动」。';
  }

  // 选一份：只改选择，不解析。解析由用户自己按那个键。
  function pickSave(idx) {
    var s = S.saves[idx];
    if (!s) return;
    if (!S.worldOk) {          // 世界没读：不让选（顺序是先世界、后存档）
      toast('先读完世界，再选存档');
      return;
    }
    S.selectedSave = idx;
    S.save = s.path;
    ddOpen(false);
    // 换了一份，上一份的解析结果就不能算在这个头上了
    if (!S.parsed || S.parsed.save !== s.path) S.parsed = null;
    renderSaves();

    if (s.error) {
      setParseLabel(false);
      $('s0-info').className = 'note err';
      $('s0-info').innerHTML = '<b>这份读不了：</b>' + esc(s.error);
      syncButtons();
      return;
    }

    if (S.parsed) {
      setParseLabel(true);
      renderParse({ ok: true, info: S.parsed });
    } else {
      setParseLabel(false);
      renderSaveHint();
    }
    syncButtons();
  }

  async function loadSaves() {
    $('s0-saves').innerHTML = '<div class="note">正在列存档…（只读文件头，很快）</div>';
    var cnt = $('s0-count');
    if (cnt) cnt.textContent = '';
    try {
      var r = await call('startup_saves', { game_dir: (S.game && S.game.dir) || '' });
      S.saves = r.saves || [];
      S.savesLoaded = true;
      S.dirSummary = (r.dirs || []).map(function (d) {
        return (d.label || d.dir) + ' ' + d.count + ' 份';
      }).join(' / ');
      if (r.truncated) S.dirSummary += '（只显示前 ' + r.count + ' 份）';
      // 刷新列表时尽量保住原来的选择；第一次进来不替用户选（选了就得解析，那是她的决定）
      if (S.selectedSave >= S.saves.length) S.selectedSave = -1;
      var keep = (S.selectedSave >= 0) ? S.saves[S.selectedSave] : null;
      S.save = keep ? keep.path : '';
      if (!keep || (S.parsed && S.parsed.save !== S.save)) S.parsed = null;
      renderSaves();
      setParseLabel(!!S.parsed);
      renderSaveHint();
      syncButtons();
    } catch (e) {
      $('s0-saves').innerHTML = '<div class="dd-empty">列存档失败：' +
        esc(e.message) + '</div>';
    }
  }

  // 解析结果卡：哪一局、哪一年、多少师。解析没成功就不让「开始启动」。
  function renderParse(p) {
    var box = $('s0-info');
    if (!box) return;
    if (p && p.running) {
      box.className = 'note';
      box.innerHTML = '解析中 ' + Math.round(p.percent || 0) + '% · ' +
        esc(p.phase || '') + '　<span class="mono">大存档要 30 秒上下，别关面板</span>';
      $('s0-parse').textContent = '解析中…';
      syncButtons();
      return;
    }
    if (p && p.error) {
      box.className = 'note err';
      box.innerHTML = '<b>这份解析不了：</b>' + esc(p.error);
      setParseLabel(false);
      syncButtons();
      return;
    }
    var inf = (p && p.info) || S.parsed;
    if (!inf) { box.className = 'note'; box.textContent = ''; syncButtons(); return; }
    setParseLabel(true);
    box.className = 'note ok';
    box.innerHTML =
      '<div class="row"><span class="k">玩家</span><span class="v">' +
        esc(inf.player_name || inf.player || '?') +
        (inf.player ? ' <span class="mono">' + esc(inf.player) + '</span>' : '') + '</span></div>' +
      '<div class="row"><span class="k">日期</span><span class="v">' +
        esc(inf.date_text || '?') + '</span></div>' +
      '<div class="row"><span class="k">版本</span><span class="v">存档 ' +
        esc(inf.save_version || '?') + ' / 游戏 ' + esc(inf.game_version || '?') +
        '</span></div>' +
      '<div class="row"><span class="k">规模</span><span class="v">' +
        num(inf.states) + ' 州 · ' + num(inf.countries) + ' 国名 · ' +
        num(inf.divisions) + ' 个师 · ' + num(inf.armies) + ' 个集团军' +
        (inf.army_groups ? '（' + num(inf.army_groups) + ' 个集团军群）' : '') +
        '</span></div>' +
      '<div class="row"><span class="k">用时</span><span class="v">' +
        (inf.size_mb || '?') + ' MB，解析 ' + (inf.seconds != null ? inf.seconds : (p && p.seconds) || '?') +
        ' 秒</span></div>';
  }

  async function parseSelected() {
    var s = S.saves[S.selectedSave];
    if (!S.worldOk) { toast('先把世界读完，再来解析存档'); return; }
    if (!s) { toast('先在上面的下拉里挑一份存档'); return; }
    if (S.parsing) return;                       // 连点两次会起两个后台线程
    S.parsing = true;
    S.parsed = null;
    $('s0-go').disabled = true;
    renderParse({ running: true, percent: 0, phase: '准备' });
    try {
      try {
        await call('startup_parse', {
          save_path: s.path,
          game_dir: (S.game && S.game.dir) || ''
        });
      } catch (e) {
        renderParse({ error: '发起解析失败：' + e.message });
        return;
      }
      for (var i = 0; i < 600; i++) {
        await sleep(500);
        var p = null;
        try { p = await call('startup_parse_progress'); } catch (e) { continue; }
        renderParse(p);
        if (!p.running) {
          if (p.ok) {
            S.parsed = p.info || {};
            if (!S.parsed.seconds && p.seconds) S.parsed.seconds = p.seconds;
            syncButtons();
            renderSaves();        // 触发条上的小字跟着刷一遍
          }
          return;
        }
      }
      renderParse({ error: '解析等太久了，可能卡住了' });
    } finally {
      S.parsing = false;
      if (S.parsed) setParseLabel(true);
      syncButtons();
    }
  }

  function applyStart(p) {
    S.startup = p;
    var wrap = $('s0-bar-wrap');
    if (!p.running && !p.ready && !p.error) { wrap.classList.add('hidden'); return; }
    wrap.classList.remove('hidden');
    // 0.16.12：一条进度条两半——前半段读存档（这里），后半段连游戏（renderStartPhase2）
    var half = Math.max(0, Math.min(50, (p.percent || 0) / 2));
    $('s0-bar').style.width = half + '%';
    $('s0-phase').textContent = (p.phase || '读存档') + '  ' + Math.round(half) + '%' +
      (p.ready ? '（存档接上，接着连游戏）' : '');
    renderChecklist(p, READY);
    if (p.error) {
      $('s0-note').className = 'note err';
      $('s0-note').innerHTML = '<b>卡住了：</b>' + esc(p.error);
      $('s0-go').disabled = false;
    } else if (p.ready) {
      $('s0-note').className = 'note';
      $('s0-note').textContent = '存档接上了，正在连游戏…';
    } else {
      $('s0-note').className = 'note';
      $('s0-note').textContent = '正在启动…（读大存档要 30~60 秒，别关面板）';
    }
  }

  // ── 启动清单（0.16.13）：点「启动游戏」立刻把全部项目列出来（灰色待办），
  //    每项自己的进度条 + 「已完成 / 一共多少」；启动键在跑的时候是灰的 ──
  var CHECK_ITEMS = [
    {k: 'world', label: '读世界（省 / 州 / 国名）'},
    {k: 'save', label: '读存档'},
    {k: 'game', label: '连游戏'},
    {k: 'parse', label: '解析存档（兵力 / 编制）'},
    {k: 'player', label: '认玩家国家'},
    {k: 'map', label: '扫全服版图'},
    {k: 'fronts', label: '算前线结构'}
  ];
  function ckRow(o) {
    var pct = o.done ? 100 : Math.max(0, Math.min(100, o.pct || 0));
    var cnt = o.done ? '✓ 完成' : (o.prog ? (o.prog[0] + ' / ' + o.prog[1]) : (o.pct != null ? Math.round(o.pct) + '%' : '— / —'));
    return '<li class="ck ' + (o.done ? 'ok' : (o.active ? 'active' : 'pending')) + '" data-k="' + o.k + '">' +
      '<span class="ck-mark">' + (o.done ? '✓' : (o.active ? '◎' : '○')) + '</span>' +
      '<span class="ck-name">' + esc(o.label) + '</span>' +
      '<span class="ck-bar"><i style="width:' + pct + '%"></i></span>' +
      '<span class="ck-cnt">' + esc(cnt) + '</span>' +
      (o.detail || o.sub && o.sub.length ? '<span class="ck-detail">' + esc(o.detail || '') +
        (o.sub && o.sub.length ? '<br>' + o.sub.map(esc).join('<br>') : '') + '</span>' : '') +
      '</li>';
  }
  function renderChecklist(startup, rd) {
    var steps = $('s0-steps');
    if (!steps) return;
    startup = startup || S.startup || {};
    var rows = [];
    var aRunning = startup.running && !startup.ready;
    rows.push(ckRow({k: 'world', label: CHECK_ITEMS[0].label, done: !!S.worldOk,
      pct: S.worldOk ? 100 : 0, active: !S.worldOk && !aRunning,
      detail: S.worldOk ? (S.game && S.game.dir ? '' : '') : '先读世界（找到游戏 → 选世界 → 读取）'}));
    var savePct = startup.ready ? 100 : (startup.percent || 0) / 2;
    rows.push(ckRow({k: 'save', label: CHECK_ITEMS[1].label, done: !!startup.ready,
      pct: savePct, active: aRunning, detail: startup.error ? startup.error : (startup.phase || ''),
      sub: (startup.steps || []).map(function (s) { return (s.ok ? '✓ ' : '✗ ') + s.name + (s.note ? ' ' + s.note : ''); })}));
    var live = {game: 'p', parse: 's', player: 'pl', map: 'm', fronts: 'f'};
    var rsteps = (rd && rd.steps) || [];
    var anyActive = false;
    CHECK_ITEMS.slice(2).forEach(function (it, i) {
      var s = rsteps[i] || {label: it.label, done: false, detail: ''};
      var active = !s.done && startup.ready && !anyActive && (i === 0 || (rsteps[i - 1] && rsteps[i - 1].done));
      if (active) anyActive = true;
      rows.push(ckRow({k: it.k, label: it.label, done: !!s.done, active: active,
        prog: s.progress || null, detail: s.detail || ''}));
    });
    steps.innerHTML = rows.join('');
  }

  // ── 启动第二阶段：连游戏（0.16.12）──────────────────────────────
  // 「启动游戏」一条进度条跑到底：前半段是读世界/存档（startup_progress），
  // 后半段是连游戏五步（readiness：游戏连接 → 存档解析 → 玩家国家 → 全服版图 →
  // 前线结构）。全绿之前不说「可以用了」。
  var PHASE2_LABEL = {game: '游戏连接', save: '存档解析', player: '玩家国家', map: '全服版图', fronts: '前线结构'};

  function renderStartPhase2(rd) {
    var wrap = $('s0-bar-wrap');
    if (wrap) wrap.classList.remove('hidden');
    renderReady(rd);
    var pct = Math.max(0, Math.min(100, Number(rd.percent || 0)));
    var bar = $('s0-bar');
    if (bar) bar.style.width = (50 + pct / 2) + '%';      // 前半段归读存档，后半段归连游戏
    var ph = $('s0-phase');
    if (ph) ph.textContent = (rd.ready ? '连游戏完成' : '连游戏：' + (rd.summary || ('加载中 ' + pct + '%'))) +
      '  ' + Math.round(50 + pct / 2) + '%';
    renderChecklist(S.startup || {ready: true, steps: []}, rd);
  }

  // ── 游戏里的窗（0.17.2）：命令窗/任务窗锁定、任务窗显示、读事件开关；每 5 秒刷一次状态 ──
  var HUD = { chat: null, tasks_win: null, tasks: null, events: null };
  function renderHud() {
    var el = $('hud-status');
    if (!el) return;
    var c = HUD.chat, w = HUD.tasks_win, t = HUD.tasks || {};
    var parts = [];
    if (c && c.hwnd) parts.push('命令窗：' + (c.locked ? '锁定（鼠标穿过，F11 解锁）' : '可拖动（F11 锁上）'));
    else parts.push('命令窗：没开（hud_enabled）');
    if (w && w.hwnd) parts.push('任务窗：' + (w.visible ? '显示' : '隐藏') + '（F9）');
    parts.push('任务：执行中 ' + (t.running || 0) + ' · 完成 ' + (t.done || 0) + (t.failed ? ' · 失败 ' + t.failed : ''));
    if (HUD.events) parts.push('读事件：' + (HUD.events.enabled ? '盯着画面' : '暂停') + '，读到 ' + ((HUD.events.stats || {}).popups || 0) + ' 个弹窗');
    el.textContent = parts.join(' ｜ ');
    var bL = $('hud-lock'), bT = $('hud-tasks'), bE = $('hud-events');
    if (bL) bL.textContent = c && c.locked ? '解锁（可拖动）' : '锁定（鼠标穿过）';
    if (bT) bT.textContent = w && w.visible ? '隐藏任务窗' : '显示任务窗';
    if (bE) bE.textContent = HUD.events && HUD.events.enabled ? '暂停读事件' : '开始读事件';
  }
  async function loadHud() {
    try { var hs = await call('panel_hud_status', {}); HUD.chat = hs.chat; HUD.tasks_win = hs.tasks_win; } catch (e) { /* 没开就是没开 */ }
    try { var ts = await call('panel_tasks_status', {}); HUD.tasks = ts.summary || null; } catch (e) { HUD.tasks = null; }
    try { HUD.events = await call('panel_events_status', {}); } catch (e) { HUD.events = null; }
    renderHud();
  }
  function bindHud() {
    var bL = $('hud-lock'), bT = $('hud-tasks'), bE = $('hud-events');
    if (bL) bL.onclick = async function () {
      try { var st = await call('panel_hud_status', {}); await call('panel_hud_set', { locked: !(st.chat && st.chat.locked) }); } catch (e) { toast('锁定切换失败：' + e.message); }
      loadHud();
    };
    if (bT) bT.onclick = async function () {
      try { var st2 = await call('panel_hud_status', {}); await call('panel_hud_set', { tasks_visible: !(st2.tasks_win && st2.tasks_win.visible) }); } catch (e) { toast('任务窗切换失败：' + e.message); }
      loadHud();
    };
    if (bE) bE.onclick = async function () {
      try { await call('panel_events_set', { enabled: !(HUD.events && HUD.events.enabled) }); } catch (e) { toast('读事件切换失败：' + e.message); }
      loadHud();
    };
  }

  async function pollReadinessPhase(maxWaitMs) {
    var t0 = Date.now();
    var last = null;
    while (maxWaitMs == null || Date.now() - t0 < maxWaitMs) {
      try {
        last = await call('readiness', {});
        renderStartPhase2(last);
        if (last.ready) return last;
      } catch (e) { /* 轮询失败静默 */ }
      await sleep(1000);
    }
    return last;
  }

  async function pollStart() {
    for (var i = 0; i < 600; i++) {          // 最长约 5 分钟
      await sleep(500);
      var p = null;
      try { p = await call('startup_progress'); } catch (e) { continue; }
      applyStart(p);
      if (!p.running) {
        if (p.error) { $('s0-go').disabled = false; return; }
        if (p.ready) {
          S.ready = true;
          // 接上之后把资料库状态也刷一遍，再放她去用
          await loadSnapshot(undefined, true);
          // 0.16.12：读存档只算一半——同一条进度条继续跑「连游戏」五步，
          // 全绿才说可以用了。游戏没开就停在第一步等（最多 10 分钟）。
          $('s0-note').className = 'note';
          $('s0-note').textContent = '存档接上了，正在连游戏…（没开游戏的话进度条会停在「连游戏」等它）';
          var rd = await pollReadinessPhase(10 * 60 * 1000);
          $('s0-go').disabled = false;          // 跑完（或等超时）才允许再点
          if (rd && rd.ready) {
            $('s0-bar').style.width = '100%';
            $('s0-phase').textContent = '全部就绪 100%';
            $('s0-note').className = 'note ok';
            $('s0-note').innerHTML = '<b>现在可以用了。</b> ' + esc(p.save_label || '') +
              '。回聊天窗口直接下令，或者在这里看状态。';
            // 0.15.4：启动完成直接进游戏视图
            go(6);
            loadGameView().catch(function () {});
          } else if (rd) {
            $('s0-note').className = 'note';
            $('s0-note').textContent = (rd.summary || '连游戏还没完成') +
              '。开好游戏后这里会自动接着跑；猫娘现在调工具会被告知「还在加载」。';
          } else {
            $('s0-note').className = 'note err';
            $('s0-note').textContent = '连游戏状态读不到，刷新面板再试。';
          }
          return;
        }
        $('s0-go').disabled = false;
        return;
      }
    }
    $('s0-note').className = 'note err';
    $('s0-note').textContent = '等太久了，可能卡住了。';
    $('s0-go').disabled = false;
  }

  async function startUp() {
    if (!S.worldOk) { toast('先把世界读完，再启动——顺序是世界 → 存档 → 启动'); return; }
    if (!S.save) return;
    $('s0-go').disabled = true;                   // 0.16.13：跑的时候启动键是灰的
    $('s0-note').className = 'note';
    $('s0-note').textContent = '开始启动…';
    // 0.16.13：点下去立刻把全部项目列出来（灰色待办），每项自己的进度条
    S.startup = {running: true, ready: false, percent: 0, phase: '准备', steps: []};
    $('s0-bar-wrap').classList.remove('hidden');
    $('s0-bar').style.width = '0%';
    $('s0-phase').textContent = '启动游戏 0%';
    renderChecklist(S.startup, READY);
    try {
      await call('startup_run', {
        save_path: S.save,
        game_dir: (S.game && S.game.dir) || ''
      });
    } catch (e) {
      $('s0-note').className = 'note err';
      $('s0-note').textContent = '启动失败：' + e.message;
      $('s0-go').disabled = false;
      return;
    }
    pollStart();
  }

  // ── 启动 ──────────────────────────────
  $('s0-go').onclick = function () { startUp(); };
  $('s0-refresh').onclick = function () { loadSaves(); };
  // 解析是单独一个键：选了不等于要读，用户按了才读
  $('s0-parse').onclick = function () { parseSelected(); };
  $('s0-worlds').onclick = function () {
    if (!S.worlds.length) { toast('还没有任何资料库，先读一份世界'); return; }
    renderWorlds();
    go(5);
  };

  // 世界卡的主键：没有世界 → 从头走一遍；已有世界 → 直接去重选/重读
  $('s0-world-read').onclick = function () {
    if (!S.game) { go(1); return; }        // 连游戏目录都没有，先找游戏
    if (!S.worlds.length) { go(1); return; }
    go(2);                                  // 有资料库：直接去选世界 / 重新读
    loadPreview().catch(function (e) { toast('清点世界失败：' + e.message, 'err'); });
  };

  // 下拉：点触发条展开/收起；点页面别处、按 Esc 都收回去
  $('s0-ddbtn').onclick = function (e) {
    if (e && e.stopPropagation) e.stopPropagation();
    ddOpen(!S.ddOpen);
  };
  $('s0-ddpanel').onclick = function (e) {
    if (e && e.stopPropagation) e.stopPropagation();   // 点面板里不算"点外面"
  };
  $('s0-filter').oninput = function (e) {
    S.filter = (e && e.target) ? e.target.value : $('s0-filter').value;
    renderSaves();
  };
  document.addEventListener('click', function (e) {
    if (!S.ddOpen) return;
    var dd = $('s0-dd');
    if (dd && dd.contains && e && e.target && dd.contains(e.target)) return;
    ddOpen(false);
  });
  document.addEventListener('keydown', function (e) {
    if (S.ddOpen && e && (e.key === 'Escape' || e.key === 'Esc')) ddOpen(false);
  });

  async function boot() {
    // 新顺序（0.12.7）：世界 → 存档 → 启动。
    // 0.15.2：上次停在游戏视图（s6）就直接回游戏视图——不再跳回选世界
    // 向导（用户修过一次被构建覆盖的跳回 bug，这次做进源码树）。
    var savedView = null;
    try { savedView = Number(localStorage.getItem('hoi4_view')); } catch (e) {}
    if (savedView === 6) {
      go(6);
      loadGameView().catch(function () {});
    } else {
      go(0);
    }
    window.scrollTo(0, 0);   // 别让 iframe 带着上次的滚动位置进来
    renderWorldGate();
    bindHud(); loadHud(); setInterval(loadHud, 5000);   // 0.17.2：游戏里的窗
    loadSnapshot(undefined, true).catch(function () {});
    loadSaves();
    try {
      var st = await call('startup_status');
      S.ready = !!st.ready;
      if (st.ready) {
        // 只写摘要，不搬 steps：那是**上一次**启动的清单，里面可能是旧版本
        // 留下的红叉（比如 0.12.7 之前那句假的"缺 mod"），重开面板看见会以为又坏了
        S.ready = true;
        $('s0-note').className = 'note ok';
        $('s0-note').innerHTML = '<b>存档已经接上了。</b> ' + esc(st.save_label || '') +
          (st.world ? '，世界数据 <span class="mono">' + esc(st.world) + '</span>' : '') +
          '<br><br>要换一局就在下面重新选一份存档。';
        // 0.16.12：同一条进度条接着显示「连游戏」五步，全绿才说现在可以用了
        S.startup = {ready: true, running: false, percent: 100,
                     steps: (st.steps || []).filter(function (s) { return s.ok; })};
        try {
          var rd0 = await call('readiness', {});
          renderStartPhase2(rd0);
          if (rd0.ready) {
            $('s0-note').innerHTML = '<b>现在可以用了。</b> ' + esc(st.save_label || '') +
              '。回聊天窗口直接下令。';
          } else {
            $('s0-note').className = 'note';
            $('s0-note').textContent = (rd0.summary || '连游戏还在加载') + '；这里会自动接着跑。';
            pollReadinessPhase(10 * 60 * 1000).then(function (rd) {
              if (rd && rd.ready) {
                $('s0-note').className = 'note ok';
                $('s0-note').innerHTML = '<b>现在可以用了。</b> ' + esc(st.save_label || '') + '。';
              }
            });
          }
        } catch (e) { /* readiness 问不到就只显示摘要 */ }
      } else if (st.running) {          // 上次没跑完（面板关了又开）
        applyStart(st);
        pollStart();
      }
    } catch (e) {
      // 闸门问不到就当没接上，别把人挡在错误页外面
    }
  }

  bind();
  boot().catch(function (e) {
    renderGame(null);
    $('s1-note').className = 'note err';
    $('s1-note').textContent = '读不到插件状态：' + e.message;
  });
})();