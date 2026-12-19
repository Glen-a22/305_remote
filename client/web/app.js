'use strict';

/* 远程驾驶操作端 UI：本地 WS 状态 + 车端 WS 视频透传（WebCodecs / MJPEG 联调） */

const $ = (id) => document.getElementById(id);
const WS_URL = (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws';

const VIDEO_NAMES = ['front', 'rear', 'left', 'right'];
const VIDEO_LABELS = { front: '前视', rear: '后视', left: '左视', right: '右视' };

const LIDAR_MAGIC = 0x4C;
const LIDAR_RINGS = [1.5, 4.0, 6.5];
const LIDAR_RANGE_DEFAULT = 8.0;
/* 车体几何（base_link 后轴原点）：长 1.44m、宽 0.88m、后悬 0.31m、前悬 1.13m、轴距 0.82m */
const CAR = { length: 1.44, width: 0.88, rear: 0.31, wheelbase: 0.82 };

const S = {
  ws: null,
  wsConnected: false,
  reconnectTimer: null,
  status: null,
  host: null,
  videos: new Map(),
  lidar: {
    hello: null, range: LIDAR_RANGE_DEFAULT, points: 0,
    lastAt: 0, pending: null, raf: 0,
  },
  lastStatusAt: 0,
  decodedAny: false,
  lastIdrAt: 0,
  events: [],
  focusTimer: null,
  focused: true,
  calibOpen: false,
  shifterOpen: false,
  calibWasActive: false,
  padAxesCount: 0,
  stageReverse: false,
  drawerOpen: false,
};

/* ---------------- 工具 ---------------- */
function fmt(v, digits = 0, dash = '--') {
  if (v === null || v === undefined || Number.isNaN(v)) return dash;
  return Number(v).toFixed(digits);
}
function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
function nowMs() { return performance.now(); }

function toast(text, level = '') {
  const el = document.createElement('div');
  el.className = 'toast ' + level;
  el.textContent = text;
  $('toasts').appendChild(el);
  setTimeout(() => el.remove(), 3200);
}

function send(obj) {
  if (!S.ws || S.ws.readyState !== WebSocket.OPEN) return false;
  S.ws.send(JSON.stringify(obj));
  return true;
}

/* ---------------- WebSocket ---------------- */
function connect() {
  clearTimeout(S.reconnectTimer);
  try {
    S.ws = new WebSocket(WS_URL);
  } catch (e) {
    scheduleReconnect();
    return;
  }
  S.ws.binaryType = 'arraybuffer';

  S.ws.onopen = () => {
    S.wsConnected = true;
    send({ cmd: 'focus', focused: S.focused });
    toast('已连接操作端');
  };

  S.ws.onclose = () => {
    S.wsConnected = false;
    for (const v of S.videos.values()) {
      try { if (v.decoder && v.decoder.state !== 'closed') v.decoder.close(); } catch (e) { /* ignore */ }
      v.decoder = null;
      v.decodedAny = false;
      v.waitingKey = true;
      paneOverlay(v.name, '操作端未连接');
    }
    S.decodedAny = false;
    S.lidar.lastAt = 0;
    S.lidar.pending = null;
    setLidarOverlay('操作端未连接');
    scheduleReconnect();
  };

  S.ws.onerror = () => { /* onclose 会处理 */ };

  S.ws.onmessage = (ev) => {
    if (typeof ev.data === 'string') {
      let msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      handleText(msg);
    } else {
      if (!ev.data || ev.data.byteLength === 0) return;
      const first = new Uint8Array(ev.data, 0, 1)[0];
      if (first === LIDAR_MAGIC) onLidarFrame(ev.data);
      else onVideoFrame(ev.data);
    }
  };
}

function scheduleReconnect() {
  clearTimeout(S.reconnectTimer);
  S.reconnectTimer = setTimeout(connect, 1000);
}

function handleText(msg) {
  switch (msg.type) {
    case 'status': renderStatus(msg); break;
    case 'event': pushEvent(msg); break;
    case 'events':
      if (Array.isArray(msg.items)) {
        S.events = msg.items.slice(-6);
        renderEvents();
      }
      break;
    case 'hello_host': S.host = msg; break;
    case 'video_hello': setupVideoStream(msg); break;
    case 'lidar_hello': setupLidar(msg); break;
    case 'reply':
      if (!msg.ok) toast(msg.text || '操作失败', 'error');
      else if (msg.text) toast(msg.text, '');
      break;
  }
}

/* ---------------- 事件流 ---------------- */
function pushEvent(ev) {
  S.events.push(ev);
  if (S.events.length > 6) S.events.shift();
  renderEvents();
}

function renderEvents() {
  const box = $('hudLog');
  box.innerHTML = '';
  for (const ev of S.events) {
    const line = document.createElement('div');
    line.className = 'log-line ' + (ev.level || '');
    const t = new Date((ev.t || 0) * 1000);
    const hh = String(t.getHours()).padStart(2, '0');
    const mm = String(t.getMinutes()).padStart(2, '0');
    const ss = String(t.getSeconds()).padStart(2, '0');
    line.textContent = `${hh}:${mm}:${ss} ${ev.text}`;
    box.appendChild(line);
  }
}

/* ---------------- 状态渲染 ---------------- */
const STATE_CLASS = { IDLE: 'idle', ARMED: 'armed', REMOTE: 'remote', STOPPING: 'stopping', FAULT: 'fault', AUTO: 'auto' };

function renderStatus(st) {
  S.status = st;
  S.lastStatusAt = nowMs();
  const v = st.vehicle;
  const local = st.local || {};
  const link = st.link || {};
  const video = st.video || {};

  /* 目标 */
  $('targetLine').textContent = `${st.target.host}:${st.target.control_port} · 会话 ${st.target.session_id}`;
  $('kTarget').textContent = `${st.target.host}:${st.target.control_port}`;
  $('kSession').textContent = String(st.target.session_id);
  $('kVersion').textContent = 'v' + (st.server.version || '--');
  const streams = Array.isArray(video.streams) ? video.streams : [];
  const okStreams = streams.filter((s) => s.connected).length;
  const videoTotal = streams.length || 1;
  $('kVideo').textContent = streams.length
    ? `${okStreams}/${streams.length} · ` + streams.map((s) => `${VIDEO_LABELS[s.name] || s.name} `
      + `${s.width || '?'}x${s.height || '?'}${s.connected ? '' : '（断）'}`).join(' · ')
    : '未配置';

  /* 顶栏徽标 */
  const telAge = link.age_ms;
  setBadge('badgeTel', telAge === null || telAge === undefined ? '待机' : `${fmt(telAge, 0)} ms`,
    telAge === null || telAge === undefined ? 'warn' : telAge > 1000 ? 'bad' : telAge > 300 ? 'warn' : 'ok');
  const rtt = link.rtt_ms || 0;
  const rttP95 = link.rtt_p95_ms !== undefined && link.rtt_p95_ms !== null ? link.rtt_p95_ms : rtt;
  setBadge('badgeRtt', `${fmt(rttP95, 0)} ms`, rttP95 > 300 ? 'bad' : rttP95 > 200 ? 'warn' : rttP95 > 0 ? 'ok' : '');
  $('badgeRtt').title = `均值 ${fmt(rtt, 1)} ms · p95 ${fmt(rttP95, 1)} ms`;
  const lossCum = (link.loss_cumulative_permille !== undefined && link.loss_cumulative_permille !== null)
    ? link.loss_cumulative_permille : (v ? v.loss_permille : null);
  const lossWin = (link.loss_win_permille !== undefined && link.loss_win_permille !== null)
    ? link.loss_win_permille : lossCum;
  const probeWin = link.probe_win && link.probe_win.loss_permille !== undefined
    ? link.probe_win.loss_permille : link.probe_loss_permille;
  const lossForBadge = lossWin === null || lossWin === undefined ? null : lossWin;
  setBadge('badgeLoss', lossForBadge === null ? '--' : `${(lossForBadge / 10).toFixed(1)}%`,
    lossForBadge === null ? '' : lossForBadge > 50 ? 'bad' : lossForBadge > 10 ? 'warn' : 'ok');
  $('badgeLoss').title = `控制包 5s 窗口 ${lossForBadge === null ? '--' : (lossForBadge / 10).toFixed(1) + '%'}`
    + ` · 累计 ${lossCum === null || lossCum === undefined ? '--' : (lossCum / 10).toFixed(1) + '%'}`
    + ` · 探针 5s ${probeWin === undefined || probeWin === null ? '--' : (probeWin / 10).toFixed(1) + '%'}`;
  $('kLossWin').textContent = lossForBadge === null ? '--' : `${(lossForBadge / 10).toFixed(1)}%`;
  $('kLossCum').textContent = lossCum === null || lossCum === undefined ? '--' : `${(lossCum / 10).toFixed(1)}%`;
  $('kProbeWin').textContent = probeWin === undefined || probeWin === null ? '--' : `${(probeWin / 10).toFixed(1)}%`;
  $('kProbeLoss').textContent = link.probe_loss_permille === undefined || link.probe_loss_permille === null
    ? '--' : `${(link.probe_loss_permille / 10).toFixed(1)}%`;
  $('kRttP95').textContent = `${fmt(rttP95, 1)} ms`;
  const vAge = video.age_ms;
  const vOk = okStreams === videoTotal && vAge !== null && vAge !== undefined && vAge < 800;
  setBadge('badgeVideo', streams.length
      ? `${okStreams}/${streams.length} ${vAge === null || vAge === undefined ? '连接中' : fmt(vAge, 0) + ' ms'}`
      : '未配置',
    vOk ? 'ok' : okStreams ? 'warn' : 'bad');
  $('badgeVideo').title = `视频 5s 丢帧 ${video.gap_per_s === undefined || video.gap_per_s === null ? '--' : fmt(video.gap_per_s, 1) + '/s'}`;
  const canAge = v ? v.can_age_ms : null;
  setBadge('badgeCan', canAge === null ? '--' : `${fmt(canAge, 0)} ms`, canAge === null ? '' : canAge > 300 ? 'bad' : canAge > 150 ? 'warn' : 'ok');

  /* 车辆状态 */
  const stateName = v ? v.state_name : '无遥测';
  const pill = $('statePill');
  pill.textContent = v ? `${stateName}${local.phase && local.phase !== 'MONITOR' ? ' · ' + local.phase : ''}` : '无遥测';
  pill.className = 'state-pill ' + (STATE_CLASS[stateName] || '');
  $('kState').textContent = stateName;
  $('kRtt').textContent = `${fmt(rtt, 1)} ms`;
  $('kTelAge').textContent = telAge === null || telAge === undefined ? '--' : `${fmt(telAge, 0)} ms`;
  $('kTx').textContent = `${fmt(local.tx_hz, 1)} Hz`;
  $('kJitter').textContent = local.jitter ? `${fmt(local.jitter.p99, 1)} ms` : '--';
  $('kAuth').textContent = String(link.auth_fail || 0);
  $('kAuth').style.color = link.auth_fail ? 'var(--red)' : '';
  $('kBattery').textContent = v ? `${v.battery}%` : '--';
  $('batteryBar').firstElementChild.style.width = (v ? clamp(v.battery, 0, 100) : 0) + '%';
  $('kCanAge').textContent = v ? `${v.can_age_ms} ms` : '--';
  $('kCpu').textContent = v ? `${v.cpu_pct}%` : '--';
  $('kRemoteFps').textContent = v ? `${v.fps} fps` : '--';
  $('kVideoGap').textContent = video.gap_per_s === undefined || video.gap_per_s === null
    ? '--' : `${fmt(video.gap_per_s, 1)}/s`;
  $('kFaults').textContent = v && v.fault_texts && v.fault_texts.length ? v.fault_texts.join('、') : '无';
  $('kFaults').style.color = v && v.fault_bits ? 'var(--red)' : '';

  /* 指令与实际 */
  const cmdSpeed = (local.speed_mmps || 0) / 1000;
  const cmdSteer = (local.steer_cdeg || 0) / 100;
  $('cmdSpeed').textContent = (cmdSpeed >= 0 ? '+' : '') + cmdSpeed.toFixed(2);
  $('cmdSteer').textContent = (cmdSteer >= 0 ? '+' : '') + cmdSteer.toFixed(1);
  $('cmdFlags').textContent = '0x' + (local.flags || 0).toString(16).toUpperCase().padStart(4, '0');

  const actualSpeed = v ? v.speed_mmps / 1000 : 0;
  $('speedValue').textContent = actualSpeed.toFixed(2);
  $('speedKmh').textContent = (actualSpeed * 3.6).toFixed(1);
  $('speedCmd').textContent = cmdSpeed.toFixed(2);

  const actualSteer = v ? v.steer_cdeg / 100 : 0;
  $('steerDeg').textContent = (actualSteer >= 0 ? '+' : '') + actualSteer.toFixed(1);
  const maxSteer = local.max_steer_deg || 30;
  const norm = clamp(actualSteer / maxSteer, -1, 1);
  $('steerFill').style.left = norm < 0 ? `${50 + norm * 50}%` : '50%';
  $('steerFill').style.width = `${Math.abs(norm) * 50}%`;
  $('steerKnob').style.left = `${50 + norm * 50}%`;

  /* 输入 */
  const srcName = { gamepad: 'G29', keyboard: '键盘', none: '无' }[local.source] || '--';
  $('sourceChip').textContent = '输入 ' + srcName;
  $('sourceChip').className = 'chip' + (local.source === 'gamepad' ? ' on' : '');
  const gear = local.gear || 'neutral';
  const gearLabel = local.gear_label || '空挡';
  $('gearChip').textContent = '挡位 ' + gearLabel;
  $('gearChip').className = 'chip' + (gear === 'forward' ? ' on' : gear === 'reverse' ? ' hot' : '');
  $('phaseChip').textContent = local.phase || 'MONITOR';
  $('phaseChip').className = 'chip' + (local.phase === 'DRIVING' ? ' on' : local.phase === 'ESTOPPED' ? ' hot' : '');
  $('kSource').textContent = srcName;
  $('kGear').textContent = gearLabel;
  $('kGear').style.color = gear === 'forward' ? 'var(--green)' : gear === 'reverse' ? 'var(--amber)' : 'var(--blue)';
  const shifterMapped = !!local.shifter_mapped;
  for (const b of document.querySelectorAll('#gearSwitch button')) {
    b.classList.toggle('on', b.dataset.gear === gear);
    b.disabled = shifterMapped;
  }
  $('gearSwitch').title = shifterMapped ? '挡位由排挡杆控制' : '挡位：空挡 / 前进 / 后退';

  const steerPct = Math.round((local.steer_norm || 0) * 100);
  $('barSteer').style.width = Math.abs(steerPct) + '%';
  $('barSteer').style.marginLeft = steerPct < 0 ? `${50 + steerPct / 2}%` : '50%';
  $('vSteer').textContent = (steerPct > 0 ? '+' : '') + steerPct + '%';
  const thrPct = Math.round((local.throttle || 0) * 100);
  const brkPct = Math.round((local.brake || 0) * 100);
  $('barThr').style.width = thrPct + '%';
  $('vThr').textContent = thrPct + '%';
  $('barBrk').style.width = brkPct + '%';
  $('vBrk').textContent = brkPct + '%';
  $('thrVal').textContent = thrPct + '%';
  $('brkVal').textContent = brkPct + '%';

  /* 手柄 */
  const pad = local.gamepad;
  if (pad) {
    renderPadAxes(pad.axes || []);
    const ax = (pad.axes || []).length;
    $('padStatus').textContent = pad.connected
      ? `${pad.name || 'G29'} · ${ax} 轴 / ${(pad.buttons || []).length} 键${local.calibrated ? '' : ' · 未标定'}`
      : `G29 未连接${pad.error ? ' · ' + pad.error : ''}`;
    $('padStatus').className = 'pad-status ' + (pad.connected ? (local.calibrated ? 'ok' : 'bad') : 'bad');
  } else {
    $('padStatus').textContent = 'G29 未启用';
  }

  /* 警报 */
  renderAlerts(st.warnings || []);

  /* 按钮状态 */
  updateButtons(st, local, v);

  /* 视频与画面布局 */
  updateVideoOverlays(st);
  setStageMode(gear);

  /* 雷达俯视 */
  const lidar = st.lidar || {};
  if (!lidar.enabled) {
    setLidarInfo('未配置');
    setLidarOverlay('雷达未配置');
  } else if (!lidar.connected) {
    setLidarInfo('未连接');
    setLidarOverlay('雷达未连接');
  } else if (lidar.age_ms !== null && lidar.age_ms !== undefined && lidar.age_ms > 1500) {
    setLidarInfo('中断 ' + fmt(lidar.age_ms, 0) + 'ms');
    setLidarOverlay('雷达中断');
  } else if (lidar.points) {
    setLidarInfo(lidar.points + '点/' + fmt(lidar.fps, 0) + 'Hz');
    setLidarOverlay(null);
  } else if ((lidar.connected_s || 0) > 5) {
    setLidarInfo('无点云');
    setLidarOverlay('雷达无点云');
  } else {
    setLidarInfo('等待点云');
    setLidarOverlay(null);
  }

  /* 标定面板 */
  if (S.calibOpen) renderCalib(st);
  /* 排挡杆学习面板 */
  if (S.shifterOpen) renderShifter(st);
}

function setBadge(id, text, level) {
  const el = $(id);
  if (el.querySelector('b').textContent !== text) el.querySelector('b').textContent = text;
  const cls = 'badge ' + (level || '');
  if (el.className !== cls) el.className = cls;
}

function renderAlerts(warnings) {
  const box = $('alerts');
  const top = warnings.filter((w) => w.level === 'error' || w.level === 'warn').slice(0, 3);
  const key = top.map((w) => w.code + w.text).join('|');
  if (box.dataset.key === key) return;
  box.dataset.key = key;
  box.innerHTML = '';
  for (const w of top) {
    const div = document.createElement('div');
    div.className = 'alert ' + (w.level === 'error' ? 'error' : '');
    div.textContent = w.text;
    box.appendChild(div);
  }
}

function renderPadAxes(axes) {
  const box = $('padAxes');
  if (box.children.length !== axes.length) {
    box.innerHTML = '';
    S.padAxesCount = axes.length;
    for (let i = 0; i < axes.length; i++) {
      const row = document.createElement('div');
      row.className = 'pad-axis';
      row.innerHTML = `<span>A${i}</span><div class="bar"><i></i></div>`;
      box.appendChild(row);
    }
  }
  for (let i = 0; i < axes.length; i++) {
    const bar = box.children[i].querySelector('i');
    const v = clamp(axes[i], -1, 1);
    bar.style.width = `${Math.abs(v) * 50 + 50}%`;
    bar.style.marginLeft = '0';
    bar.style.transformOrigin = 'left';
    bar.style.transform = `scaleX(${(v + 1) / 2})`;
    bar.style.background = 'var(--blue)';
  }
}

function updateButtons(st, local, v) {
  const arm = $('btnArm');
  const disarm = $('btnDisarm');
  const clear = $('btnClearEstop');
  const phase = local.phase;

  if (phase === 'ARMING') { arm.disabled = true; arm.textContent = '申请中…'; }
  else if (phase === 'DRIVING') { arm.disabled = true; arm.textContent = '已接管'; }
  else if (phase === 'ESTOPPED') { arm.disabled = true; arm.textContent = '急停锁存'; }
  else if (v && v.state === 4) { arm.disabled = true; arm.textContent = '车端 FAULT'; }
  else if (!v) { arm.disabled = true; arm.textContent = '无遥测'; }
  else if (v.state === 0 && local.gear && local.gear !== 'neutral') { arm.disabled = false; arm.textContent = '接管'; }
  else if (v.state === 0) { arm.disabled = true; arm.textContent = '接管（需挂挡）'; }
  else { arm.disabled = true; arm.textContent = v ? '接管 ' + v.state_name : '接管'; }

  disarm.disabled = !(phase === 'ARMING' || phase === 'DRIVING');
  clear.disabled = !(local.fault_latched || (v && v.state === 4));

  const hint = local.block_reason
    ? '接管受阻：' + local.block_reason
    : (phase === 'DRIVING'
        ? '接管中：空挡只零速、不会自动退出；点“退出接管”结束'
        : (!local.gear || local.gear === 'neutral')
          ? '先挂「前进」或「后退」挡（空挡踩油门无效），再点“接管”'
          : '状态以车端遥测为准');
  $('armHint').textContent = hint;

  for (const btn of document.querySelectorAll('#srcSwitch button')) {
    btn.classList.toggle('on', btn.dataset.src === (local.config_source || 'auto'));
  }
}

/* ---------------- 视频（四路） ---------------- */
function initVideoPanes() {
  for (const name of VIDEO_NAMES) {
    const canvas = $('video-' + name);
    const ctx = canvas.getContext('2d', { alpha: false, desynchronized: true });
    ctx.fillStyle = '#05070a';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    S.videos.set(name, {
      name, canvas, ctx,
      decoder: null, decoderCfg: null, decoderBroken: false,
      waitingKey: true, decodedAny: false,
      mjpeg: false, mjpegPending: 0,
      hello: null, frames: 0, lastFrameAt: 0,
    });
  }
}

function paneOverlay(name, text) {
  const el = $('ov-' + name);
  if (!el) return;
  if (text) {
    el.textContent = text;
    el.classList.remove('hidden');
  } else {
    el.classList.add('hidden');
  }
}

function b64ToBytes(b64) {
  const raw = atob(b64);
  const out = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
  return out;
}

function setupVideoStream(hello) {
  const name = hello.name || VIDEO_NAMES[hello.stream] || 'front';
  const v = S.videos.get(name);
  if (!v) return;
  v.hello = hello;
  v.decodedAny = false;
  v.frames = 0;
  v.waitingKey = true;
  v.decoderBroken = false;
  v.mjpeg = /mjpeg/i.test(hello.codec || '');
  if (hello.width && hello.height) {
    v.canvas.width = hello.width;
    v.canvas.height = hello.height;
  }
  if (v.mjpeg) {
    v.decoder = null;
    paneOverlay(name, `MJPEG ${hello.width}x${hello.height}`);
    return;
  }
  try { if (v.decoder && v.decoder.state !== 'closed') v.decoder.close(); } catch (e) { /* ignore */ }
  v.decoder = null;
  paneOverlay(name, `初始化解码器 ${hello.codec || ''}`);
  try {
    const description = hello.avcc ? b64ToBytes(hello.avcc) : null;
    const dec = new VideoDecoder({
      output: (frame) => {
        try {
          v.ctx.drawImage(frame, 0, 0, v.canvas.width, v.canvas.height);
          v.decodedAny = true;
          v.lastFrameAt = nowMs();
          S.decodedAny = true;
          paneOverlay(name, null);
        } finally {
          frame.close();
        }
      },
      error: (e) => {
        console.error('decode error', name, e);
        v.decoderBroken = true;
        v.waitingKey = true;
        toast(`${VIDEO_LABELS[name] || name}解码错误：请求关键帧`, 'warn');
        send({ cmd: 'idr', stream: hello.stream });
      },
    });
    const cfg = {
      codec: hello.codec,
      codedWidth: hello.width,
      codedHeight: hello.height,
      optimizeForLatency: true,
    };
    v.decoderCfg = cfg;
    if (description) {
      dec.configure(Object.assign({}, cfg, { description }));
    } else {
      // hello.avcc 为空时，等第一个 IDR 从码流里自建 AVCC 配置
      console.warn('hello.avcc 为空：等待 IDR 提取 SPS/PPS', name);
      paneOverlay(name, '等待关键帧');
    }
    v.decoder = dec;
  } catch (e) {
    console.error(e);
    v.decoderBroken = true;
    toast('浏览器不支持该视频编码：' + (hello.codec || ''), 'error');
    paneOverlay(name, '无法解码视频');
  }
}

/* 从关键帧的 AVCC 载荷里提取 SPS/PPS，构造 AVCDecoderConfigurationRecord。
   仅当车端 hello.avcc 缺失/为空时使用，用于自愈。 */
function avccFromKeyframe(data) {
  const spsList = [];
  const ppsList = [];
  let o = 0;
  while (o + 4 <= data.length) {
    const len = ((data[o] << 24) | (data[o + 1] << 16) | (data[o + 2] << 8) | data[o + 3]) >>> 0;
    if (!len || o + 4 + len > data.length) break;
    const nal = data.subarray(o + 4, o + 4 + len);
    const t = nal[0] & 0x1f;
    if (t === 7) spsList.push(nal);
    else if (t === 8) ppsList.push(nal);
    o += 4 + len;
    if (spsList.length && ppsList.length) break;
  }
  const sps = spsList[0];
  const pps = ppsList[0];
  if (!sps || !pps || sps.length < 4) return null;
  const out = new Uint8Array(11 + sps.length + pps.length);
  out[0] = 1;                 // configurationVersion
  out[1] = sps[1];            // AVCProfileIndication
  out[2] = sps[2];            // profile_compatibility
  out[3] = sps[3];            // AVCLevelIndication
  out[4] = 0xFF;              // lengthSizeMinusOne = 3（4 字节长度前缀）
  out[5] = 0xE1;              // numOfSequenceParameterSets = 1
  out[6] = (sps.length >> 8) & 0xFF;
  out[7] = sps.length & 0xFF;
  out.set(sps, 8);
  let p = 8 + sps.length;
  out[p++] = 1;               // numOfPictureParameterSets
  out[p++] = (pps.length >> 8) & 0xFF;
  out[p++] = pps.length & 0xFF;
  out.set(pps, p);
  return out;
}

function onVideoFrame(buf) {
  if (buf.byteLength < 16) return;
  const dv = new DataView(buf);
  if (dv.getUint8(0) !== 0x56) return;
  const sid = dv.getUint8(3);
  const name = VIDEO_NAMES[sid] || 'front';
  const v = S.videos.get(name);
  if (!v) return;
  const key = (dv.getUint8(2) & 1) === 1;
  const pts = Number(dv.getBigUint64(8, true));
  v.lastFrameAt = nowMs();
  v.frames++;

  if (v.mjpeg) {
    const payload = new Uint8Array(buf, 16);
    if (v.mjpegPending > 3) return;   // 解码跟不上就丢帧，避免排队
    v.mjpegPending++;
    createImageBitmap(new Blob([payload], { type: 'image/jpeg' }))
      .then((bmp) => {
        v.ctx.drawImage(bmp, 0, 0, v.canvas.width, v.canvas.height);
        bmp.close();
        v.decodedAny = true;
        paneOverlay(name, null);
      })
      .catch((e) => console.error('mjpeg decode', name, e))
      .finally(() => { v.mjpegPending--; });
    return;
  }

  if (!v.decoder) return;
  if (v.decoder.state === 'unconfigured') {
    // 没有 description：用关键帧自建 AVCC 配置后重新 configure
    if (!key || !v.decoderCfg) return;
    const desc = avccFromKeyframe(new Uint8Array(buf, 16));
    if (!desc) return;
    try {
      v.decoder.configure(Object.assign({}, v.decoderCfg, { description: desc }));
      v.waitingKey = false;
    } catch (e) {
      console.error('configure from IDR failed', name, e);
      return;
    }
  } else if (v.decoder.state !== 'configured') {
    return;
  } else if (v.waitingKey) {
    if (!key) return;
    v.waitingKey = false;
  }
  if (v.decoder.decodeQueueSize > 12 && !key) return;  // 只丢 delta，不丢关键帧
  try {
    v.decoder.decode(new EncodedVideoChunk({
      type: key ? 'key' : 'delta',
      timestamp: pts,
      data: new Uint8Array(buf, 16),
    }));
  } catch (e) {
    console.error('decode submit', name, e);
    v.waitingKey = true;
  }
}

/* ---------------- 雷达俯视 ---------------- */
function setupLidar(hello) {
  S.lidar.hello = hello;
  const r = Number(hello && hello.range_m);
  S.lidar.range = r > 0 ? r : LIDAR_RANGE_DEFAULT;
  const el = $('lidarRange');
  if (el) el.textContent = S.lidar.range.toFixed(1);
  setLidarOverlay(null);
}

function setLidarInfo(text) {
  const el = $('lidarInfo');
  if (el && el.textContent !== text) el.textContent = text;
}

function setLidarOverlay(text) {
  const el = $('lidarOverlay');
  if (!el) return;
  if (text) {
    if (el.textContent !== text) el.textContent = text;
    el.classList.remove('hidden');
  } else {
    el.classList.add('hidden');
  }
}

function onLidarFrame(buf) {
  if (buf.byteLength < 8) return;
  const dv = new DataView(buf);
  if (dv.getUint8(0) !== LIDAR_MAGIC) return;
  const n = dv.getUint16(4, true);
  if (buf.byteLength < 8 + n * 6) return;
  const pts = new Array(n);
  for (let i = 0; i < n; i++) {
    const o = 8 + i * 6;
    pts[i] = [dv.getInt16(o, true) / 100, dv.getInt16(o + 2, true) / 100,
              dv.getInt16(o + 4, true) / 100];
  }
  S.lidar.lastAt = nowMs();
  S.lidar.points = n;
  S.lidar.pending = pts;
  setLidarOverlay(null);
  if (!S.lidar.raf) {
    S.lidar.raf = requestAnimationFrame(() => {
      S.lidar.raf = 0;
      drawLidar(S.lidar.pending);
    });
  }
}

function drawLidar(pts) {
  const canvas = $('lidarCanvas');
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  const W = canvas.width, H = canvas.height;
  const cx = W / 2, cy = H / 2;
  const range = S.lidar.range || LIDAR_RANGE_DEFAULT;
  const scale = (Math.min(W, H) / 2 - 24) / range;
  const frontAxle = CAR.wheelbase;      // base_link 下前轴中心的 x

  ctx.fillStyle = '#05090d';
  ctx.fillRect(0, 0, W, H);

  /* 中心微亮（中心 = 前轴中心） */
  const glow = ctx.createRadialGradient(cx, cy, 0, cx, cy, range * scale);
  glow.addColorStop(0, 'rgba(28, 48, 70, .45)');
  glow.addColorStop(.55, 'rgba(12, 22, 34, .18)');
  glow.addColorStop(1, 'rgba(5, 9, 13, 0)');
  ctx.fillStyle = glow;
  ctx.fillRect(0, 0, W, H);

  /* 距离圈：只保留淡灰虚线，不画 1.5/4/6.5 数字，避免遮挡点云 */
  ctx.save();
  ctx.strokeStyle = 'rgba(170, 185, 200, .26)';
  ctx.lineWidth = 1.5;
  ctx.setLineDash([7, 7]);
  for (const r of LIDAR_RINGS) {
    ctx.beginPath();
    ctx.arc(cx, cy, r * scale, 0, Math.PI * 2);
    ctx.stroke();
  }
  ctx.setLineDash([]);

  /* 十字轴 */
  ctx.strokeStyle = 'rgba(120, 140, 160, .16)';
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(cx, cy - range * scale);
  ctx.lineTo(cx, cy + range * scale);
  ctx.moveTo(cx - range * scale, cy);
  ctx.lineTo(cx + range * scale, cy);
  ctx.stroke();
  ctx.restore();

  /* 车身：画布中心为前轴中心；前悬 0.31m，后悬+轴距 1.13m，半宽 0.44m */
  /* 先画车身（不加发光、低透明填充），点云最后画，避免车边 20cm 左右的点被亮边盖住。 */
  const frontOverhang = CAR.length - CAR.rear - frontAxle;   // 0.31m
  const halfW = CAR.width / 2;
  const left = cx - halfW * scale;
  const top = cy - frontOverhang * scale;
  const w = CAR.width * scale;
  const h = CAR.length * scale;
  ctx.save();
  ctx.fillStyle = 'rgba(70, 150, 230, .20)';
  ctx.strokeStyle = 'rgba(191, 228, 255, .90)';
  ctx.lineWidth = 1.8;
  ctx.beginPath();
  if (ctx.roundRect) ctx.roundRect(left, top, w, h, 6);
  else ctx.rect(left, top, w, h);
  ctx.fill();
  ctx.stroke();
  ctx.restore();

  /* 车头三角 */
  ctx.fillStyle = '#e8f6ff';
  ctx.beginPath();
  ctx.moveTo(cx, top - 7);
  ctx.lineTo(cx - 10, top + 13);
  ctx.lineTo(cx + 10, top + 13);
  ctx.closePath();
  ctx.fill();

  /* 车体中心短线 + “车”字 */
  ctx.strokeStyle = 'rgba(225, 242, 255, .55)';
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.moveTo(cx, top + 22);
  ctx.lineTo(cx, top + h - 6);
  ctx.stroke();
  ctx.fillStyle = 'rgba(235, 246, 255, .92)';
  ctx.font = '13px "Microsoft YaHei", monospace';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillText('车', cx, top + h / 2);

  /* 点云最后绘制：距离从前轴中心算；红 <1.5m，黄 1.5~4m，绿 4~6.5m，蓝 >6.5m */
  if (pts) {
    for (const p of pts) {
      const px = cx - p[1] * scale;
      const py = cy - (p[0] - frontAxle) * scale;
      if (px < 2 || px > W - 2 || py < 2 || py > H - 2) continue;
      const d = Math.hypot(p[0] - frontAxle, p[1]);
      ctx.fillStyle = d < 1.5 ? '#f05252' : d < 4 ? '#f5b942' : d < 6.5 ? '#4ade80' : '#60a5fa';
      ctx.fillRect(px - 2, py - 2, 4, 4);
    }
  }
}


function updateVideoOverlays(st) {
  const streams = (st.video && st.video.streams) || [];
  const byName = {};
  for (const s of streams) byName[s.name] = s;
  for (const name of VIDEO_NAMES) {
    const v = S.videos.get(name);
    if (!v) continue;
    if (!S.wsConnected) { paneOverlay(name, '操作端未连接'); continue; }
    const s = byName[name];
    if (!s || !s.connected) { paneOverlay(name, '等待视频'); continue; }
    if (!v.decodedAny) { paneOverlay(name, v.hello ? '等待关键帧' : '等待视频'); continue; }
    if (s.age_ms !== null && s.age_ms !== undefined && s.age_ms > 800) {
      paneOverlay(name, '视频中断');
      continue;
    }
    paneOverlay(name, null);
  }
}

/* 倒车时后视进主画面、前视缩到上方 */
function setStageMode(gear) {
  const reverse = gear === 'reverse';
  if (S.stageReverse === reverse) return;
  S.stageReverse = reverse;
  $('stage').classList.toggle('reverse', reverse);
}

/* ---------------- 标定 ---------------- */
function openCalib() {
  S.calibOpen = true;
  $('calibModal').classList.remove('hidden');
  send({ cmd: 'calibrate', action: 'start' });
  toast('标定开始：按提示依次打方向/踩踏板/按键');
}

function closeCalib(cancel) {
  if (cancel) send({ cmd: 'calibrate', action: 'cancel' });
  S.calibOpen = false;
  $('calibModal').classList.add('hidden');
}

function renderCalib(st) {
  const c = st.local && st.local.calib;
  if (!c) return;
  $('calibStep').textContent = `第 ${Math.min(c.step + 1, c.total)} / ${c.total} 步`;
  $('calibTitle').textContent = c.title || '标定完成';
  $('calibHint').textContent = c.hint || '';
  $('calibProgress').style.width = `${(c.step / c.total) * 100}%`;
  $('calibSkip').disabled = !c.skip_allowed;
  $('calibNext').textContent = c.ready ? '下一步（已到位）' : '下一步';
  const bits = [];
  if (c.error) bits.push(c.error);
  else {
    if (c.note) bits.push(c.note);
    if (c.ready) bits.push('已检测到输入，可点下一步');
    if (c.last_rep) bits.push('上一步捕获: ' + c.last_rep);
  }
  $('calibMsg').textContent = bits.join(' · ');
  $('calibMsg').style.color = c.error ? 'var(--red)' : 'var(--green)';

  const axes = (st.local.gamepad && st.local.gamepad.axes) || [];
  const axesBox = $('calibAxes');
  if (axesBox.children.length !== axes.length) {
    axesBox.innerHTML = '';
    for (let i = 0; i < axes.length; i++) {
      const row = document.createElement('div');
      row.className = 'calib-axis';
      row.innerHTML = `<span>A${i}</span><div class="bar"><i></i></div><b></b>`;
      axesBox.appendChild(row);
    }
  }
  for (let i = 0; i < axes.length; i++) {
    const row = axesBox.children[i];
    const v = clamp(axes[i], -1, 1);
    const bar = row.querySelector('i');
    bar.style.transform = `scaleX(${(v + 1) / 2})`;
    bar.style.transformOrigin = 'left';
    bar.style.width = '100%';
    bar.style.marginLeft = '0';
    row.querySelector('b').textContent = v.toFixed(3);
  }
  const btns = (st.local.gamepad && st.local.gamepad.buttons) || [];
  const btnBox = $('calibButtons');
  if (btnBox.children.length !== Math.min(btns.length, 24)) {
    btnBox.innerHTML = '';
    for (let i = 0; i < Math.min(btns.length, 24); i++) {
      const b = document.createElement('div');
      b.className = 'pad-btn';
      b.textContent = i;
      btnBox.appendChild(b);
    }
  }
  for (let i = 0; i < btnBox.children.length; i++) {
    btnBox.children[i].classList.toggle('on', !!btns[i]);
  }

  if (!c.active && c.calibrated && S.calibOpen && !c.error) {
    toast('标定完成，已启用 G29');
    S.calibOpen = false;
    $('calibModal').classList.add('hidden');
  }
}

/* ---------------- 排挡杆学习 ---------------- */
function openShifter() {
  S.shifterOpen = true;
  $('shifterModal').classList.remove('hidden');
  send({ cmd: 'shifter_learn', action: 'start' });
}

function closeShifter(cancel) {
  if (cancel) send({ cmd: 'shifter_learn', action: 'cancel' });
  S.shifterOpen = false;
  $('shifterModal').classList.add('hidden');
}

function renderShifter(st) {
  const c = st.local && st.local.shifter;
  if (!c) return;
  $('shifterStep').textContent = `第 ${Math.min(c.step + 1, c.total)} / ${c.total} 步`;
  $('shifterTitle').textContent = c.title || '完成';
  $('shifterProgress').style.width = `${(c.step / c.total) * 100}%`;
  const pressed = (c.pressed || []).map((b) => `#${b}`).join(' ');
  $('shifterPressed').textContent = pressed ? `当前按下的按键：${pressed}` : '当前按键：无（请把挡杆挂入挡位）';
  const mapped = Object.entries(c.mapped || {}).map(([k, v]) => `${k}→#${v}`).join('  ');
  $('shifterMsg').textContent = c.error || (mapped ? '已记录：' + mapped : '');
  $('shifterMsg').style.color = c.error ? 'var(--red)' : 'var(--green)';
  if (!c.active && c.message && c.message.indexOf('完成') >= 0 && S.shifterOpen) {
    toast('排挡杆学习完成，挡杆已接管挡位');
    S.shifterOpen = false;
    $('shifterModal').classList.add('hidden');
  }
}

/* ---------------- 键盘与焦点 ---------------- */
const pressedKeys = new Set();

function keySend(key, down) {
  if (down) { if (pressedKeys.has(key)) return; pressedKeys.add(key); }
  else { if (!pressedKeys.has(key)) return; pressedKeys.delete(key); }
  send({ cmd: 'key', key, down });
}

document.addEventListener('keydown', (e) => {
  const tag = (e.target && e.target.tagName) || '';
  if (tag === 'INPUT' || tag === 'TEXTAREA') return;
  switch (e.code) {
    case 'Digit1':
      if (!e.repeat) send({ cmd: 'gear', value: 'neutral' });
      return;
    case 'Digit2':
      if (!e.repeat) send({ cmd: 'gear', value: 'forward' });
      return;
    case 'Digit3':
      if (!e.repeat) send({ cmd: 'gear', value: 'reverse' });
      return;
    case 'KeyW': case 'KeyS': case 'KeyA': case 'KeyD':
      e.preventDefault();
      keySend(e.code.slice(3).toLowerCase(), true);
      return;
    case 'KeyE':
      if (!e.repeat) triggerEstop();
      return;
    case 'KeyI':
      if (!e.repeat) send({ cmd: 'idr' });
      return;
    case 'F1':
      e.preventDefault();
      toggleHelp();
      return;
    case 'Tab':
      e.preventDefault();
      setDrawer(!S.drawerOpen);
      return;
    case 'F11':
      e.preventDefault();
      toggleFullscreen();
      return;
  }
}, { capture: true });

document.addEventListener('keyup', (e) => {
  switch (e.code) {
    case 'KeyW': case 'KeyS': case 'KeyA': case 'KeyD':
      keySend(e.code.slice(3).toLowerCase(), false);
      return;
  }
}, { capture: true });

window.addEventListener('blur', () => {
  S.focused = false;
  clearTimeout(S.focusTimer);
  S.focusTimer = setTimeout(() => {
    send({ cmd: 'focus', focused: false });
    pressedKeys.clear();
    toast('页面失焦 2 秒：已释放键盘量', 'warn');
  }, 2000);
});

window.addEventListener('focus', () => {
  S.focused = true;
  clearTimeout(S.focusTimer);
  send({ cmd: 'focus', focused: true });
});

/* ---------------- 按钮 ---------------- */
function triggerEstop() {
  send({ cmd: 'estop' });
  toast('软急停已触发（车端将锁存 FAULT）', 'error');
}

$('btnArm').addEventListener('click', () => {
  if (!S.status) return;
  const gear = S.status.local.gear;
  if (!gear || gear === 'neutral') {
    toast('请先挂「前进」或「后退」挡（空挡踩油门无效）', 'warn');
    return;
  }
  send({ cmd: 'arm' });
});
$('btnDisarm').addEventListener('click', () => send({ cmd: 'disarm' }));

/* 挡位选择：空挡/前进/后退（空挡不给油） */
for (const btn of document.querySelectorAll('#gearSwitch button')) {
  btn.addEventListener('click', () => send({ cmd: 'gear', value: btn.dataset.gear }));
}
$('btnClearEstop').addEventListener('click', () => send({ cmd: 'clear_estop' }));
$('btnIdr').addEventListener('click', () => send({ cmd: 'idr' }));
$('btnEstop').addEventListener('click', triggerEstop);
$('btnCalib').addEventListener('click', openCalib);
$('btnShifter').addEventListener('click', openShifter);
$('shifterNext').addEventListener('click', () => send({ cmd: 'shifter_learn', action: 'next' }));
$('shifterCancel').addEventListener('click', () => closeShifter(true));
$('shifterClose').addEventListener('click', () => closeShifter(true));
$('btnFullscreen').addEventListener('click', toggleFullscreen);
$('btnHelp').addEventListener('click', toggleHelp);
$('helpClose').addEventListener('click', toggleHelp);
$('calibClose').addEventListener('click', () => closeCalib(true));
$('calibCancel').addEventListener('click', () => closeCalib(true));
$('calibNext').addEventListener('click', () => send({ cmd: 'calibrate', action: 'next' }));
$('calibSkip').addEventListener('click', () => send({ cmd: 'calibrate', action: 'skip' }));

for (const btn of document.querySelectorAll('#srcSwitch button')) {
  btn.addEventListener('click', () => send({ cmd: 'source', value: btn.dataset.src }));
}

function toggleHelp() {
  $('helpModal').classList.toggle('hidden');
}

function toggleFullscreen() {
  if (document.fullscreenElement) document.exitFullscreen();
  else document.documentElement.requestFullscreen().catch((e) => toast('全屏失败: ' + e.message, 'warn'));
}

/* ---------------- 时钟 ---------------- */
setInterval(() => {
  const d = new Date();
  $('clock').textContent = [d.getHours(), d.getMinutes(), d.getSeconds()]
    .map((n) => String(n).padStart(2, '0')).join(':');
}, 1000);

/* ---------------- 启动 ---------------- */
function init() {
  initVideoPanes();
  drawLidar(null);
  setLidarOverlay('等待雷达');
  renderEvents();
  for (const name of VIDEO_NAMES) paneOverlay(name, '等待操作端');
  connect();
  setInterval(() => {
    if (S.lastStatusAt && nowMs() - S.lastStatusAt > 2000) {
      for (const name of VIDEO_NAMES) paneOverlay(name, '状态超时');
      return;
    }
    if (S.status) updateVideoOverlays(S.status);
    if (S.wsConnected && S.lidar.lastAt && nowMs() - S.lidar.lastAt > 1500) {
      setLidarOverlay('雷达中断');
    }
    // 车端 force-IDR 有竞态：连接后可能一直发 delta。收到帧却解不出画面时按路请求关键帧。
    if (!S.wsConnected) return;
    for (const v of S.videos.values()) {
      if (!v.hello || v.mjpeg || v.decodedAny || v.frames <= 30) continue;
      const now = Date.now();
      if (!v.lastIdrAt || now - v.lastIdrAt > 2000) {
        v.lastIdrAt = now;
        send({ cmd: 'idr', stream: v.hello.stream });
      }
    }
  }, 1000);
}

/* ---------------- 抽屉 / 自动隐藏 ---------------- */
function setDrawer(open) {
  S.drawerOpen = open;
  $('drawer').classList.toggle('open', open);
  $('drawerMask').classList.toggle('show', open);
  if (open) wakeChrome();
}

let chromeTimer = null;
function wakeChrome() {
  document.body.classList.remove('chrome-hidden');
  clearTimeout(chromeTimer);
  chromeTimer = setTimeout(() => {
    if (!S.drawerOpen && !S.calibOpen && !S.shifterOpen) {
      document.body.classList.add('chrome-hidden');
    }
  }, 3000);
}

function initChrome() {
  $('btnDrawer').addEventListener('click', () => setDrawer(!S.drawerOpen));
  $('drawerClose').addEventListener('click', () => setDrawer(false));
  $('drawerMask').addEventListener('click', () => setDrawer(false));
  document.addEventListener('mousemove', wakeChrome);
  wakeChrome();
}

initChrome();
init();
