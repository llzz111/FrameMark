/* 帧点 · 离线审片打点前端（无外部依赖） */
const CATEGORIES = ['穿帮-道具', '穿帮-服装', '穿帮-人物', '穿帮-动作', '字幕', '光影', '声音', '其他'];
const PHRASES = ['道具位置不连续', '服装/发型前后变化', '手部或面部变形', '影子方向不一致', '字幕错别字', '无关物体入镜', '动作衔接跳变'];

const $ = (id) => document.getElementById(id);
const CSRF_TOKEN = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
const csrfHeaders = (extra = {}) => Object.assign({ 'X-CSRF-Token': CSRF_TOKEN }, extra);
const video = $('video');
const overlay = $('overlay');
const card = $('markCard');

let videos = [];
let currentVideo = null;
let frameIndex = null;
let issues = [];
let pending = null;
let extending = null; // { issue_id, mode: 'end'|'start', label, anchor }
let lastCategory = CATEGORIES[0];
let lastPointer = { x: 0.5, y: 0.5 };
let pollTimer = null;
let voiceAvailable = false;
let voiceState = 'idle'; // idle | recording | recognizing
let voiceStream = null;
let voiceAudioCtx = null;
let voiceSource = null;
let voiceNode = null;
let voiceSink = null;
let voiceWorkletUrl = null;
let voicePcmTail = new Int16Array(5120);
let voicePcmLen = 0;
let voiceSession = null;
let voiceTimer = null;
let voiceSeq = 0;
let voiceSending = false;
let voiceQueue = [];
let voicePrefix = '';
let voiceManual = false;

const VOICE_SAMPLES_PER_CHUNK = 5120; // 320 ms @ 16 kHz
const VOICE_MAX_QUEUE = 3;            // 有界发送队列，防止阻塞时静默丢块

// 公共采样转换与重采样：Worklet 与 ScriptProcessor 降级路径共用同一口径
function toPcm16Sample(v) {
  const x = Math.max(-1, Math.min(1, v));
  return x < 0 ? x * 0x8000 : x * 0x7FFF;
}
function resampleTo16k(input, srcRate) {
  if (!srcRate || srcRate === 16000) return input;
  const ratio = srcRate / 16000;
  const outLen = Math.max(1, Math.floor(input.length / ratio));
  const out = new Float32Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const pos = i * ratio, j = Math.floor(pos);
    const a = input[j] || 0, b = input[Math.min(j + 1, input.length - 1)] || 0;
    out[i] = a + (b - a) * (pos - j);
  }
  return out;
}
function floatToPcm16(input, srcRate) {
  const src = resampleTo16k(input, srcRate);
  const s = new Int16Array(src.length);
  for (let i = 0; i < src.length; i++) s[i] = toPcm16Sample(src[i]);
  return s;
}

const VOICE_WORKLET = `
const CHUNK = ${VOICE_SAMPLES_PER_CHUNK};
const toPcm16 = ${toPcm16Sample.toString()};
class PcmCapture extends AudioWorkletProcessor {
  constructor() { super(); this.buf = new Int16Array(0); this.ratio = sampleRate / 16000; }
  process(inputs) {
    const inp = inputs[0] && inputs[0][0];
    if (inp) {
      let src = inp;
      if (Math.abs(this.ratio - 1) > 1e-6) {
        const n = Math.max(1, Math.floor(inp.length / this.ratio));
        const out = new Float32Array(n);
        for (let i = 0; i < n; i++) {
          const p = i * this.ratio, j = Math.floor(p);
          const a = inp[j] || 0, b = inp[Math.min(j + 1, inp.length - 1)] || 0;
          out[i] = a + (b - a) * (p - j);
        }
        src = out;
      }
      const s = new Int16Array(src.length);
      for (let i = 0; i < src.length; i++) s[i] = toPcm16(src[i]);
      const m = new Int16Array(this.buf.length + s.length);
      m.set(this.buf); m.set(s, this.buf.length);
      this.buf = m;
      while (this.buf.length >= CHUNK) {
        const chunk = this.buf.slice(0, CHUNK);
        this.buf = this.buf.slice(CHUNK);
        this.port.postMessage(chunk.buffer, [chunk.buffer]);
      }
    }
    return true;
  }
}
registerProcessor('pcm-capture', PcmCapture);
`;

async function api(path, opts = {}) {
  const res = await fetch(path, {
    method: opts.method || 'GET',
    headers: csrfHeaders({ 'Content-Type': 'application/json', ...(opts.headers || {}) }),
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(data.error || `HTTP ${res.status}`);
    err.code = data.error || '';
    err.status = res.status;
    throw err;
  }
  return data;
}

function toast(msg, duration = 2600) {
  const el = $('toast');
  el.textContent = msg;
  el.classList.remove('hidden');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add('hidden'), duration);
}

function setStatus(msg, mode = '') {
  $('status').textContent = msg;
  $('statusPill').className = 'status-pill' + (mode ? ' ' + mode : '');
}

function flashConfirm(msg) {
  const el = $('markConfirm');
  el.textContent = msg;
  el.classList.remove('hidden');
  clearTimeout(flashConfirm._t);
  flashConfirm._t = setTimeout(() => el.classList.add('hidden'), 900);
}

function fpsOf() {
  if (!frameIndex) return 25;
  return frameIndex.fps_num / frameIndex.fps_den;
}

function rangeDurationText(issue) {
  if (!issue.is_range) return '单帧';
  const n = issue.end_frame_no - issue.frame_no + 1;
  return `${(n / fpsOf()).toFixed(2)}s / ${n} 帧`;
}

function frameToTC(n) {
  // 精确复刻后端 timecode.frame_to_timecode 的 Fraction 口径（NDF 标签）
  const num = frameIndex ? frameIndex.fps_num : 25;
  const den = frameIndex ? frameIndex.fps_den : 1;
  const ticks = n * den;
  const sec = Math.floor(ticks / num);
  const ff = Math.floor((ticks - sec * num) / den);
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  return [h, m, s, ff].map((v) => String(v).padStart(2, '0')).join(':');
}

function nearestFrame(ptsMs) {
  const pts = frameIndex.pts_ms;
  let lo = 0, hi = pts.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (pts[mid] < ptsMs) lo = mid + 1; else hi = mid;
  }
  if (lo > 0 && Math.abs(pts[lo - 1] - ptsMs) <= Math.abs(pts[lo] - ptsMs)) return lo - 1;
  return lo;
}

function currentFrame() {
  if (!frameIndex) return 0;
  return Math.min(frameIndex.frame_count - 1, nearestFrame(video.currentTime * 1000));
}

function syncDisplay() {
  const n = currentFrame();
  $('tcDisplay').textContent = frameToTC(n);
  $('frameDisplay').textContent = `帧 #${n} / ${frameIndex ? frameIndex.frame_count : 0}`;
  updateSeekBar(n);
  updateExtendPreview(n);
  drawOverlay();
}

function updateSeekBar(n) {
  const total = frameIndex ? Math.max(1, frameIndex.frame_count - 1) : 0;
  const ratio = frameIndex ? (total ? n / total : 0) : (video.duration ? video.currentTime / video.duration : 0);
  const pct = Math.max(0, Math.min(100, ratio * 100));
  $('seekFill').style.width = pct + '%';
  $('seekThumb').style.left = pct + '%';
  const bufRatio = video.buffered && video.buffered.length && video.duration
    ? video.buffered.end(video.buffered.length - 1) / video.duration : 0;
  $('seekBuffer').style.width = (Math.max(0, Math.min(1, bufRatio)) * 100) + '%';
  $('curTime').textContent = frameToTC(n);
  $('durTime').textContent = frameIndex ? frameToTC(frameIndex.frame_count - 1) : '00:00:00:00';
}

function renderSeekTicks() {
  const box = $('seekShots');
  box.innerHTML = '';
  if (!frameIndex) return;
  for (let i = 1; i < 10; i++) {
    const t = document.createElement('div');
    t.className = 'seek-shot';
    t.style.left = (i * 10) + '%';
    t.title = `10% 刻度 · 约 #${Math.round((frameIndex.frame_count - 1) * i / 10)} 帧`;
    box.appendChild(t);
  }
}

function seekToFrame(n) {
  if (!frameIndex) return;
  const f = Math.max(0, Math.min(frameIndex.frame_count - 1, n));
  video.currentTime = frameIndex.pts_ms[f] / 1000;
  syncDisplay();
}

function seekToRatio(ratio) {
  if (!frameIndex) return;
  const r = Math.max(0, Math.min(1, ratio));
  const n = Math.round(r * (frameIndex.frame_count - 1));
  if (n !== currentFrame()) seekToFrame(n);
  else syncDisplay();
}

function renderSeekMarks() {
  const box = $('seekMarks');
  box.innerHTML = '';
  const total = frameIndex ? Math.max(1, frameIndex.frame_count - 1) : 1;
  issues.forEach((it) => {
    if (it.is_range) {
      const start = Math.max(0, Math.min(1, it.frame_no / total));
      const end = Math.max(start, Math.min(1, it.end_frame_no / total));
      const band = document.createElement('div');
      band.className = 'seek-range';
      band.style.left = (start * 100) + '%';
      band.style.width = Math.max(0.4, (end - start) * 100) + '%';
      band.title = `${it.issue_label} [区间] ${it.timecode} → ${it.end_timecode} · ${it.description}`;
      band.onclick = (e) => { e.stopPropagation(); video.pause(); seekToFrame(it.frame_no); };
      box.appendChild(band);
    } else {
      const m = document.createElement('div');
      m.className = 'seek-mark';
      m.style.left = (Math.max(0, Math.min(1, it.frame_no / total)) * 100) + '%';
      m.title = `${it.issue_label} · ${it.timecode} · ${it.description}`;
      m.onclick = (e) => { e.stopPropagation(); video.pause(); seekToFrame(it.frame_no); };
      box.appendChild(m);
    }
  });
  updateExtendPreview(currentFrame());
}

function updateExtendPreview(n) {
  const el = $('seekRangePreview');
  if (!extending || !frameIndex) { el.classList.add('hidden'); return; }
  const total = Math.max(1, frameIndex.frame_count - 1);
  const a = Math.max(0, Math.min(1, extending.anchor / total));
  const b = Math.max(0, Math.min(1, n / total));
  el.style.left = (Math.min(a, b) * 100) + '%';
  el.style.width = Math.max(0.4, Math.abs(b - a) * 100) + '%';
  el.classList.remove('hidden');
  const verb = extending.mode === 'start' ? '重设起点' : (extending.orig_end ? '调整终点' : '扩展为区间');
  $('extendText').textContent =
    `${extending.label} ${verb} · 锚点 ${frameToTC(extending.anchor)} · 当前 ${frameToTC(n)} (#${n})`;
}

function beginExtend(issue, mode) {
  if (pending) cancelMark();
  if (extending) cancelExtend();
  extending = {
    issue_id: issue.issue_id,
    mode,
    label: issue.issue_label,
    anchor: mode === 'start' ? (issue.end_frame_no ?? issue.frame_no) : issue.frame_no,
    orig_start: issue.frame_no,
    orig_end: issue.end_frame_no,
  };
  $('extendBanner').classList.remove('hidden');
  renderIssues();
  updateExtendPreview(currentFrame());
  if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
  setStatus(`${extending.label} 选择${mode === 'start' ? '起点' : '终点'}中 · M/E 确认`, 'work');
}

async function makeSingle(issue) {
  try {
    const res = await api(`/api/issues/${issue.issue_id}`, { method: 'PATCH', body: { end_frame_no: null } });
    await loadIssues();
    startEvidencePoll();
    flashConfirm(`${res.issue.issue_label} 已转单帧`);
    toast(`${res.issue.issue_label} 已转为单帧问题`);
  } catch (e) {
    toast('操作失败：' + e.message);
  }
}

function cancelExtend() {
  if (!extending) return;
  extending = null;
  $('extendBanner').classList.add('hidden');
  $('seekRangePreview').classList.add('hidden');
  renderSeekMarks();
  renderIssues();
  updateEvidenceStatus();
}

async function confirmExtend() {
  if (!extending) return;
  const ex = extending;
  const n = currentFrame();
  const it = issues.find((i) => i.issue_id === ex.issue_id);
  if (!it) { cancelExtend(); return; }
  const body = ex.mode === 'start' ? { start_frame_no: n } : { end_frame_no: n };
  const limit = ex.mode === 'start' ? (it.end_frame_no ?? it.frame_no) : it.frame_no;
  if (ex.mode === 'start' && n > limit) { toast(`起点不能晚于终点 ${frameToTC(limit)}`); return; }
  if (ex.mode === 'end' && n < limit) { toast(`终点不能早于起点 ${frameToTC(limit)}`); return; }
  if (ex.mode === 'start' && n === it.frame_no) { cancelExtend(); return; }
  if (ex.mode === 'end' && it.is_range && n === it.end_frame_no) { cancelExtend(); return; }
  try {
    const res = await api(`/api/issues/${ex.issue_id}`, { method: 'PATCH', body });
    extending = null;
    $('extendBanner').classList.add('hidden');
    $('seekRangePreview').classList.add('hidden');
    await loadIssues();
    const label = res.issue.issue_label;
    flashConfirm(`${label} 已更新为 ${res.issue.is_range ? '区间' : '单帧'}`);
    startEvidencePoll();
    if (res.issue.is_range) {
      setStatus(`${label} 区间 ${res.issue.timecode} → ${res.issue.end_timecode}`, 'ready');
    } else {
      setStatus(`${label} 已转为单帧`, 'ready');
    }
  } catch (e) {
    toast('区间更新失败：' + e.message);
    setStatus('区间更新失败', 'error');
  }
}

function resizeOverlay() {
  const w = video.clientWidth, h = video.clientHeight;
  const dpr = window.devicePixelRatio || 1;
  overlay.width = Math.max(1, Math.round(w * dpr));
  overlay.height = Math.max(1, Math.round(h * dpr));
  overlay.style.width = w + 'px';
  overlay.style.height = h + 'px';
  const ctx = overlay.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  drawOverlay();
}

function drawOverlay() {
  const ctx = overlay.getContext('2d');
  const w = video.clientWidth, h = video.clientHeight;
  ctx.clearRect(0, 0, w, h);
  const f = currentFrame();
  for (const issue of issues) {
    if (Math.abs(issue.frame_no - f) > 2) continue;
    const x = issue.norm_x * w, y = issue.norm_y * h;
    ctx.beginPath();
    ctx.arc(x, y, 10, 0, Math.PI * 2);
    ctx.strokeStyle = '#ff4d4f';
    ctx.lineWidth = 2.5;
    ctx.stroke();
    ctx.fillStyle = '#ff4d4f';
    ctx.font = 'bold 12px Consolas, monospace';
    ctx.fillText(issue.issue_label, x + 13, y - 8);
  }
  if (pending) {
    const x = pending.norm_x * w, y = pending.norm_y * h;
    ctx.beginPath();
    ctx.arc(x, y, 12, 0, Math.PI * 2);
    ctx.strokeStyle = '#ffd666';
    ctx.lineWidth = 3;
    ctx.stroke();
  }
}

function grabThumb() {
  const c = document.createElement('canvas');
  c.width = 264; c.height = 148;
  const ctx = c.getContext('2d');
  try { ctx.drawImage(video, 0, 0, c.width, c.height); } catch (_) {}
  return c.toDataURL('image/jpeg', 0.8);
}

function renderCategories() {
  $('categoryBar').innerHTML = '';
  CATEGORIES.forEach((cat, i) => {
    const b = document.createElement('button');
    b.className = 'cat' + (pending && pending.category === cat ? ' active' : '');
    b.textContent = `${i + 1} ${cat}`;
    b.onclick = () => selectCategory(cat);
    $('categoryBar').appendChild(b);
  });
}

function renderPhrases() {
  $('phraseBar').innerHTML = '';
  PHRASES.forEach((p) => {
    const b = document.createElement('button');
    b.className = 'phrase';
    b.textContent = p;
    b.onclick = () => {
      const ta = $('descInput');
      ta.value = (ta.value ? ta.value + '；' : '') + p;
      ta.focus();
    };
    $('phraseBar').appendChild(b);
  });
}

function selectCategory(cat) {
  if (!pending) return;
  pending.category = cat;
  lastCategory = cat;
  $('catPill').textContent = cat + ' ▾';
  renderCategories();
}

function toggleMore(show) {
  const panel = $('morePanel');
  if (show === undefined) show = panel.classList.contains('hidden');
  panel.classList.toggle('hidden', !show);
  $('btnMore').textContent = show ? '▴' : '⋯';
  $('btnMore').setAttribute('aria-expanded', String(show));
  if (pending) positionCard(pending.norm_x, pending.norm_y);
}

function positionCard(nx, ny) {
  const wrap = $('playerWrap');
  const rw = wrap.clientWidth, rh = wrap.clientHeight;
  const cw = Math.min(380, window.innerWidth - 32);
  const ch = card.offsetHeight || 200;
  let left = nx > 0.5 ? nx * rw - cw - 14 : nx * rw + 14;
  let top = ny * rh - ch / 2;
  left = Math.max(4, Math.min(left, rw - cw - 4));
  top = Math.max(4, Math.min(top, rh - ch - 4));
  card.style.left = Math.round(left) + 'px';
  card.style.top = Math.round(top) + 'px';
}

function markAt(nx, ny) {
  if (!currentVideo || !frameIndex) return;
  if (voiceState !== 'idle') cancelVoice();
  if (extending) { video.pause(); syncDisplay(); confirmExtend(); return; }
  video.pause();
  const frameNo = currentFrame();
  pending = {
    frame_no: frameNo,
    norm_x: Math.max(0, Math.min(1, nx)),
    norm_y: Math.max(0, Math.min(1, ny)),
    category: lastCategory,
    thumb: grabThumb(),
  };
  $('cardLabel').textContent = `打点 #${frameNo}`;
  $('cardTc').textContent = frameToTC(frameNo);
  $('cardThumb').src = pending.thumb;
  $('catPill').textContent = lastCategory + ' ▾';
  $('descInput').value = '';
  renderCategories();
  toggleMore(false);
  card.classList.remove('hidden');
  positionCard(pending.norm_x, pending.norm_y);
  drawOverlay();
  setTimeout(() => $('descInput').focus(), 0);
}

function cancelMark() {
  if (voiceState !== 'idle') cancelVoice();
  if (!pending) return;
  pending = null;
  card.classList.add('hidden');
  drawOverlay();
  video.play().catch(() => {});
}

async function submitMark() {
  if (voiceState !== 'idle') cancelVoice();
  if (!pending) return;
  const desc = $('descInput').value.trim();
  if (!desc) { toast('请补充穿帮原因'); $('descInput').focus(); return; }
  const p = pending;
  pending = null;
  card.classList.add('hidden');
  try {
    const body = {
      fingerprint: currentVideo.fingerprint,
      frame_no: p.frame_no,
      norm_x: p.norm_x,
      norm_y: p.norm_y,
      category: p.category,
      description: desc,
    };
    let res;
    try {
      res = await api('/api/issues', { method: 'POST', body });
    } catch (e) {
      // 帧缓存失效时自动重建并原样重发，避免丢失已录入的打点
      if (e.code !== 'index_not_ready' || !currentVideo) throw e;
      setStatus('重建帧索引中…', 'work');
      await api('/api/videos/ensure-index', { method: 'POST', body: { fingerprint: currentVideo.fingerprint } });
      await refreshVideos();
      res = await api('/api/issues', { method: 'POST', body });
    }
    lastCategory = p.category;
    pending = null;
    await loadIssues();
    flashConfirm(`${res.issue.issue_label} 已记录`);
    startEvidencePoll();
    if (!$('chkHold').checked) video.play().catch(() => {});
  } catch (e) {
    // 恢复未保存的打点与描述，允许直接重试而不丢失已录入内容
    pending = p;
    $('descInput').value = desc;
    card.classList.remove('hidden');
    video.pause();
    toast('提交失败：' + e.message + '（已保留内容，可直接重试）', 4500);
    setStatus('提交失败', 'error');
  }
}

function setVoiceUI(state, text) {
  voiceState = state;
  const btn = $('btnVoice');
  const st = $('voiceStatus');
  btn.classList.toggle('recording', state === 'recording');
  btn.classList.toggle('recognizing', state === 'recognizing');
  btn.textContent = state === 'recording' ? '结束并填入' : state === 'recognizing' ? '定稿中…' : '语音 (Alt+V)';
  btn.title = state === 'recording' ? '点击结束语音并定稿（Alt+V）' : state === 'recognizing' ? '正在定稿…' : '点击开始边说边出字（Alt+V），仅本机离线识别';
  st.textContent = text || '';
  st.classList.toggle('hidden', !text);
}

async function initVoice() {
  try {
    const res = await fetch('/api/asr/status');
    const data = await res.json().catch(() => ({}));
    voiceAvailable = !!(res.ok && data.available);
  } catch (_) {
    voiceAvailable = false;
  }
  $('btnVoice').classList.toggle('hidden', !voiceAvailable);
}

function stopVoiceCapture() {
  clearTimeout(voiceTimer);
  voiceTimer = null;
  if (voiceStream) { voiceStream.getTracks().forEach((t) => t.stop()); voiceStream = null; }
  try { if (voiceNode) { voiceNode.disconnect(); if (voiceNode.port) voiceNode.port.onmessage = () => {}; } } catch (_) {}
  try { if (voiceSource) voiceSource.disconnect(); } catch (_) {}
  try { if (voiceSink) voiceSink.disconnect(); } catch (_) {}
  if (voiceAudioCtx) { voiceAudioCtx.close().catch(() => {}); voiceAudioCtx = null; }
  if (voiceWorkletUrl) { URL.revokeObjectURL(voiceWorkletUrl); voiceWorkletUrl = null; }
  voiceNode = null;
  voiceSource = null;
  voiceSink = null;
  voiceSession = null;
  voiceSending = false;
  voiceQueue = [];
}

function feedPcm16(s) {
  let off = 0;
  while (off < s.length) {
    const take = Math.min(VOICE_SAMPLES_PER_CHUNK - voicePcmLen, s.length - off);
    voicePcmTail.set(s.subarray(off, off + take), voicePcmLen);
    voicePcmLen += take;
    off += take;
    if (voicePcmLen >= VOICE_SAMPLES_PER_CHUNK) {
      enqueueVoiceChunk(new Uint8Array(voicePcmTail.buffer.slice(0)));
      voicePcmTail = new Int16Array(VOICE_SAMPLES_PER_CHUNK);
      voicePcmLen = 0;
    }
  }
}

function pushFloatSamples(input, srcRate) {
  feedPcm16(floatToPcm16(input, srcRate));
}

function enqueueVoiceChunk(bytes) {
  if (voiceState !== 'recording' || !voiceSession || voiceManual) return;
  if (voiceQueue.length >= VOICE_MAX_QUEUE) {
    toast('音频发送排队已满，请重试语音录入', 3000);
    return;
  }
  voiceQueue.push({ bytes, seq: voiceSeq, sid: voiceSession });
  drainVoiceQueue();
}

function waitVoiceQueue() {
  return new Promise((resolve) => {
    const check = () => {
      if (!voiceQueue.length && !voiceSending) resolve();
      else setTimeout(check, 20);
    };
    check();
  });
}

async function drainVoiceQueue() {
  if (voiceSending) return;
  voiceSending = true;
  try {
    while (voiceQueue.length) {
      const item = voiceQueue.shift();
      const res = await fetch('/api/asr/stream/chunk?session=' + encodeURIComponent(item.sid), {
        method: 'POST',
        headers: csrfHeaders({ 'Content-Type': 'application/octet-stream' }),
        body: item.bytes,
      });
      const data = await res.json().catch(() => ({}));
      if (item.seq !== voiceSeq || voiceState !== 'recording') { voiceQueue = []; return; }
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      if (voiceManual) { voiceQueue = []; return; }
      const ta = $('descInput');
      const val = (voicePrefix ? voicePrefix.replace(/[；;\s]+$/, '') + (data.text ? '；' : '') : '') + data.text;
      if (val !== ta.value) ta.value = val;
      setVoiceUI('recording', data.text ? `边说边出字 · 已识别 ${data.text.length} 字，点击「结束并填入」` : '正在听写…点击「结束并填入」');
    }
  } catch (err) {
    voiceQueue = [];
    if (voiceState === 'recording') cancelVoice();
    toast('语音识别中断：' + err.message);
  } finally {
    voiceSending = false;
  }
}

function cancelVoice() {
  if (voiceState === 'idle') return;
  voiceSeq++;
  const sid = voiceSession;
  stopVoiceCapture();
  if (sid) fetch('/api/asr/stream/cancel?session=' + encodeURIComponent(sid), { method: 'POST', headers: csrfHeaders() }).catch(() => {});
  if (!voiceManual) $('descInput').value = voicePrefix;
  setVoiceUI('idle', '');
}

async function startVoice() {
  if (!pending || !voiceAvailable || voiceState !== 'idle') return;
  const AC = window.AudioContext || window.webkitAudioContext;
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !AC) {
    toast('当前浏览器不支持语音录入，请用键盘输入');
    return;
  }
  try {
    const sr = await fetch('/api/asr/stream/start', { method: 'POST', headers: csrfHeaders() });
    const sd = await sr.json().catch(() => ({}));
    if (!sr.ok) throw new Error(sd.error || `HTTP ${sr.status}`);
    voiceSession = sd.session_id;
  } catch (err) {
    toast('语音启动失败：' + err.message);
    return;
  }
  try {
    voiceStream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
  } catch (_) {
    const sid = voiceSession;
    stopVoiceCapture();
    if (sid) fetch('/api/asr/stream/cancel?session=' + encodeURIComponent(sid), { method: 'POST', headers: csrfHeaders() }).catch(() => {});
    toast('麦克风不可用或权限被拒绝，请用键盘输入');
    return;
  }
  if (!pending) { cancelVoice(); return; }
  try {
    try {
      voiceAudioCtx = new AC({ sampleRate: 16000 });
      await voiceAudioCtx.resume();
    } catch (_) {
      // 部分浏览器/设备忽略或拒绝 16kHz，降级为默认采样率并由公共重采样器统一到 16kHz
      voiceAudioCtx = new AC();
      await voiceAudioCtx.resume();
    }
    voiceSource = voiceAudioCtx.createMediaStreamSource(voiceStream);
    voiceSink = voiceAudioCtx.createGain();
    voiceSink.gain.value = 0; // 静音输出，保持音频图运行但不回放麦克风声音
    voiceSink.connect(voiceAudioCtx.destination);
    let workletOk = false;
    if (voiceAudioCtx.audioWorklet) {
      try {
        const blob = new Blob([VOICE_WORKLET], { type: 'application/javascript' });
        voiceWorkletUrl = URL.createObjectURL(blob);
        await voiceAudioCtx.audioWorklet.addModule(voiceWorkletUrl);
        voiceNode = new AudioWorkletNode(voiceAudioCtx, 'pcm-capture');
        voiceNode.port.onmessage = (e) => {
          if (e.data instanceof ArrayBuffer) enqueueVoiceChunk(new Uint8Array(e.data));
        };
        voiceSource.connect(voiceNode);
        voiceNode.connect(voiceSink);
        workletOk = true;
      } catch (_) {
        workletOk = false;
      }
    }
    if (!workletOk) {
      voiceNode = voiceAudioCtx.createScriptProcessor(4096, 1, 1);
      voiceNode.onaudioprocess = (e) => pushFloatSamples(e.inputBuffer.getChannelData(0), voiceAudioCtx.sampleRate);
      voiceSource.connect(voiceNode);
      voiceNode.connect(voiceSink);
    }
  } catch (_) {
    cancelVoice();
    toast('录音初始化失败，请用键盘输入');
    return;
  }
  voicePrefix = $('descInput').value.trim();
  voiceManual = false;
  voicePcmTail = new Int16Array(VOICE_SAMPLES_PER_CHUNK);
  voicePcmLen = 0;
  voiceSeq++;
  setVoiceUI('recording', '正在听写…点击「结束并填入」（最长 20 秒）');
  voiceTimer = setTimeout(() => { if (voiceState === 'recording') finishVoice(); }, 20000);
}

async function finishVoice() {
  if (voiceState !== 'recording') return;
  const seq = voiceSeq;
  const sid = voiceSession;
  clearTimeout(voiceTimer);
  voiceTimer = null;
  const tail = voicePcmLen ? new Uint8Array(voicePcmTail.buffer.slice(0, voicePcmLen * 2)) : new Uint8Array(0);
  await waitVoiceQueue(); // 保证尾部在全部已排队分块之后发送
  if (seq !== voiceSeq) return;
  stopVoiceCapture();
  setVoiceUI('recognizing', '正在定稿…');
  try {
    const res = await fetch('/api/asr/stream/finish?session=' + encodeURIComponent(sid), {
      method: 'POST',
      headers: csrfHeaders({ 'Content-Type': 'application/octet-stream' }),
      body: tail,
    });
    const data = await res.json().catch(() => ({}));
    if (seq !== voiceSeq) return;
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    const ta = $('descInput');
    if (voiceManual) {
      toast('已保留你的手动输入，语音结果未覆盖');
    } else {
      ta.value = (voicePrefix ? voicePrefix.replace(/[；;\s]+$/, '') + '；' : '') + data.text;
      ta.focus();
      toast('语音已填入，请核对后按 Enter 提交');
    }
    setVoiceUI('idle', '');
  } catch (err) {
    if (seq !== voiceSeq) return;
    if (!voiceManual) $('descInput').value = voicePrefix;
    setVoiceUI('idle', '');
    toast('语音识别失败：' + err.message);
  }
}

function toggleVoice() {
  if (voiceState === 'idle') startVoice();
  else if (voiceState === 'recording') finishVoice();
  else cancelVoice();
}

async function loadIssues() {
  if (!currentVideo) { issues = []; renderIssues(); return; }
  const res = await api('/api/issues?fingerprint=' + encodeURIComponent(currentVideo.fingerprint));
  issues = res.issues;
  renderIssues();
  drawOverlay();
}

function openLightbox(src) {
  if (!src) return;
  $('lightboxImg').src = '/evidence/' + src.replace(/\\/g, '/');
  $('lightbox').classList.remove('hidden');
}

function renderIssues() {
  $('issueCount').textContent = issues.length;
  renderSeekMarks();
  updateEvidenceStatus();
  const box = $('issueList');
  if (!issues.length) { box.innerHTML = '<div class="empty">暂无问题记录<br/>播放中点击画面开始打点</div>'; return; }
  box.innerHTML = '';
  issues.slice().reverse().forEach((it) => {
    const el = document.createElement('div');
    el.className = 'issue status-' + it.status + (extending && extending.issue_id === it.issue_id ? ' extending' : '');
    const thumb = it.img_main ? `/evidence/${it.img_main.replace(/\\/g, '/')}` : '';
    const big = (it.img_triptych || it.img_main || '').replace(/\\/g, '/');
    const tcText = it.is_range
      ? `${it.timecode} → ${it.end_timecode || frameToTC(it.end_frame_no)} · ${rangeDurationText(it)}`
      : `#${it.frame_no} · ${it.timecode}`;
    const rangeActions = it.is_range
      ? `<button class="btn small" data-act="jump-start">起点</button>
         <button class="btn small" data-act="jump-end">终点</button>
         <button class="btn small" data-act="edit-start">改起点</button>
         <button class="btn small" data-act="edit-end">改终点</button>
         <button class="btn small" data-act="single">转单帧</button>`
      : `<button class="btn small" data-act="jump">定位</button>
         <button class="btn small primary" data-act="extend">扩展为区间</button>`;
    el.innerHTML = `
      <div class="issue-grid">
        ${thumb ? `<img class="issue-thumb" src="${thumb}" alt="问题帧" title="点击查看对比大图"/>` : '<div></div>'}
        <div class="issue-main">
          <div class="issue-top"><span class="badge">${it.issue_label}</span>
            ${it.is_range ? '<span class="range-tag">区间</span>' : ''}
            <strong>${escapeHtml(it.category)}</strong>
            <span class="tc ${it.is_range ? 'range-tc' : ''}">${tcText}</span></div>
          <div class="issue-desc" title="点击修改描述">${escapeHtml(it.description)}</div>
          <div class="issue-actions">
            ${rangeActions}
            <select data-act="status" aria-label="修改状态">
              <option value="pending" ${it.status === 'pending' ? 'selected' : ''}>待修</option>
              <option value="fixed" ${it.status === 'fixed' ? 'selected' : ''}>已修改</option>
              <option value="approved" ${it.status === 'approved' ? 'selected' : ''}>复核通过</option>
            </select>
            <button class="btn small" data-act="del">删除</button>
          </div>
        </div>
      </div>`;
    if (thumb) el.querySelector('.issue-thumb').onclick = () => openLightbox(big);
    const jump = (n) => { video.pause(); seekToFrame(n); };
    const btnJump = el.querySelector('[data-act="jump"]');
    if (btnJump) btnJump.onclick = () => jump(it.frame_no);
    const btnExtend = el.querySelector('[data-act="extend"]');
    if (btnExtend) btnExtend.onclick = () => beginExtend(it, 'end');
    const btnStart = el.querySelector('[data-act="jump-start"]');
    if (btnStart) btnStart.onclick = () => jump(it.frame_no);
    const btnEnd = el.querySelector('[data-act="jump-end"]');
    if (btnEnd) btnEnd.onclick = () => jump(it.end_frame_no);
    const btnEditStart = el.querySelector('[data-act="edit-start"]');
    if (btnEditStart) btnEditStart.onclick = () => beginExtend(it, 'start');
    const btnEditEnd = el.querySelector('[data-act="edit-end"]');
    if (btnEditEnd) btnEditEnd.onclick = () => beginExtend(it, 'end');
    const btnSingle = el.querySelector('[data-act="single"]');
    if (btnSingle) btnSingle.onclick = () => makeSingle(it);
    el.querySelector('.issue-desc').onclick = (ev) => {
      const target = ev.currentTarget;
      const ta = document.createElement('textarea');
      ta.className = 'inline-edit';
      ta.value = it.description;
      target.replaceWith(ta);
      ta.focus();
      ta.select();
      let done = false;
      const save = async () => {
        if (done) return;
        done = true;
        const val = ta.value.trim();
        if (!val || val === it.description) { renderIssues(); return; }
        try {
          await api(`/api/issues/${it.issue_id}`, { method: 'PATCH', body: { description: val } });
          await loadIssues();
          toast('描述已更新');
        } catch (err) {
          toast('更新失败：' + err.message);
          renderIssues();
        }
      };
      ta.addEventListener('keydown', (k) => {
        if (k.key === 'Enter' && !k.shiftKey) { k.preventDefault(); save(); }
        else if (k.key === 'Escape') { k.preventDefault(); done = true; renderIssues(); }
      });
      ta.addEventListener('blur', save);
    };
    el.querySelector('[data-act="status"]').onchange = async (e) => {
      await api(`/api/issues/${it.issue_id}`, { method: 'PATCH', body: { status: e.target.value } });
      loadIssues();
    };
    el.querySelector('[data-act="del"]').onclick = async () => {
      if (!confirm(`删除 ${it.issue_label}？`)) return;
      await api(`/api/issues/${it.issue_id}`, { method: 'DELETE' });
      loadIssues();
    };
    box.appendChild(el);
  });
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function updateEvidenceStatus() {
  if (!currentVideo) return;
  const total = issues.length;
  const done = issues.filter((i) => i.img_main).length;
  if (!total) setStatus('已就绪 · 0 条', '');
  else if (done < total) setStatus(`取证中 ${done}/${total}`, 'work');
  else setStatus(`已就绪 · ${total} 条`, 'ready');
}

function startEvidencePoll() {
  if (pollTimer) return;
  pollTimer = setInterval(async () => {
    if (!currentVideo) return;
    const before = issues.map((i) => i.img_main).join('|');
    await loadIssues();
    const after = issues.map((i) => i.img_main).join('|');
    const done = issues.filter((i) => i.img_main).length;
    if (before === after && done === issues.length) {
      clearInterval(pollTimer);
      pollTimer = null;
      updateEvidenceStatus();
    }
  }, 1500);
}

function toggleVideoMenu(show) {
  const menu = $('videoMenu');
  if (show === undefined) show = menu.classList.contains('hidden');
  if (show) {
    if (!menu.children.length) menu.innerHTML = '<div class="picker-empty">视频列表加载中…</div>';
    const r = $('videoBtn').getBoundingClientRect();
    const need = 300;
    menu.classList.toggle('up', r.bottom + need > window.innerHeight && r.top > need);
  }
  menu.classList.toggle('hidden', !show);
}

function videoDisplayName(v) {
  return v.display_name || v.original_name || v.filename;
}

function videoTooltip(v) {
  const parts = [videoDisplayName(v), `${v.frame_count}帧`, `指纹 ${v.fingerprint.slice(0, 10)}`];
  if (v.filename && v.filename !== videoDisplayName(v)) parts.push(`工作副本：${v.filename}`);
  return parts.join(' ｜ ');
}

function syncVideoActive() {
  const fp = currentVideo ? currentVideo.fingerprint : '';
  const label = currentVideo
    ? `${videoDisplayName(currentVideo)}${currentVideo.source_missing ? ' [源文件缺失]' : ''} (${currentVideo.index_ready === 0 ? '约' : ''}${currentVideo.frame_count}帧)`
    : '未导入视频';
  $('videoBtnText').textContent = label;
  $('videoBtn').title = currentVideo ? `${videoTooltip(currentVideo)}（点击切换视频）` : '选择已导入视频';
  document.querySelectorAll('#videoMenu .picker-item').forEach((el) => {
    el.classList.toggle('active', el.dataset.fp === fp);
  });
}

function renderVideoMenu() {
  const menu = $('videoMenu');
  menu.innerHTML = '';
  if (!videos.length) { menu.innerHTML = '<div class="picker-empty">暂无已导入视频</div>'; syncVideoActive(); return; }
  videos.forEach((v) => {
    const row = document.createElement('div');
    row.className = 'picker-item';
    row.dataset.fp = v.fingerprint;
    const name = document.createElement('span');
    name.className = 'picker-name';
    const pendingIndex = v.index_ready === 0 && !v.source_missing;
    name.textContent = `${videoDisplayName(v)} (${pendingIndex ? '约' : ''}${v.frame_count}帧)`;
    name.title = videoTooltip(v)
      + (v.source_missing ? ' ｜ 源视频文件不存在，请移除该条目或重新导入' : pendingIndex ? ' ｜ 首次打开时建立帧索引' : '');
    const del = document.createElement('button');
    del.className = 'picker-del';
    del.type = 'button';
    del.textContent = '×';
    del.title = '从导入列表移除（不删除原始视频文件）';
    del.onclick = async (e) => {
      e.stopPropagation();
      if (!confirm(`从列表移除「${videoDisplayName(v)}」？\n仅删除本工具的帧索引、截图与问题记录，不会删除您的原始视频文件。`)) return;
      try {
        await api(`/api/videos/${encodeURIComponent(v.fingerprint)}`, { method: 'DELETE' });
        if (currentVideo && currentVideo.fingerprint === v.fingerprint) {
          currentVideo = null;
          frameIndex = null;
          issues = [];
          video.pause();
          video.removeAttribute('src');
          video.load();
          renderIssues();
          syncDisplay();
          setStatus('已移除视频');
        }
        await refreshVideos();
        toast('已从导入列表移除（原始视频文件保留）');
      } catch (err) {
        toast('移除失败：' + err.message);
      }
    };
    row.onclick = async () => {
      toggleVideoMenu(false);
      await selectVideo(v.fingerprint);
    };
    row.appendChild(name);
    if (v.source_missing || pendingIndex) {
      const tag = document.createElement('span');
      tag.className = 'picker-tag' + (v.source_missing ? ' missing' : '');
      tag.textContent = v.source_missing ? '源文件缺失' : '待建索引';
      row.appendChild(tag);
    }
    row.appendChild(del);
    menu.appendChild(row);
  });
  syncVideoActive();
}

async function selectVideo(fp) {
  cancelExtend();
  currentVideo = videos.find((v) => v.fingerprint === fp) || null;
  if (!currentVideo) return;
  syncVideoActive();
  if (currentVideo.source_missing) {
    setStatus('源视频文件不存在，请移除该条目或重新导入', 'error');
    toast(`无法打开「${videoDisplayName(currentVideo)}」：源视频文件不存在`, 5000);
    return;
  }
  const ensureIndex = async () => {
    setStatus(`建立帧索引中… ${videoDisplayName(currentVideo)}`, 'work');
    const res = await api('/api/videos/ensure-index', { method: 'POST', body: { fingerprint: fp } });
    await refreshVideos();
    currentVideo = videos.find((v) => v.fingerprint === fp) || res.video;
    syncVideoActive();
    if (res.built) toast(`${videoDisplayName(currentVideo)} 帧索引已就绪`);
  };
  if (currentVideo.index_ready === 0) {
    try {
      await ensureIndex();
    } catch (e) {
      setStatus('帧索引建立失败', 'error');
      toast('帧索引建立失败：' + e.message, 5000);
      return;
    }
  }
  try {
    frameIndex = await api(`/api/videos/${fp}/frames`);
  } catch (e) {
    if (e.code !== 'index_not_ready') {
      setStatus('加载帧索引失败', 'error');
      toast('加载帧索引失败：' + e.message, 5000);
      return;
    }
    try {
      await ensureIndex();
      frameIndex = await api(`/api/videos/${fp}/frames`);
    } catch (err) {
      setStatus('帧索引重建失败', 'error');
      toast('帧索引重建失败：' + err.message, 5000);
      return;
    }
  }
  video.src = `/media/${fp}`;
  video.load();
  renderSeekTicks();
  await loadIssues();
  syncDisplay();
  updateEvidenceStatus();
}

async function refreshVideos() {
  const res = await api('/api/videos');
  videos = res.videos;
  if (currentVideo) {
    const found = videos.find((v) => v.fingerprint === currentVideo.fingerprint);
    if (!found) {
      currentVideo = null;
      frameIndex = null;
      issues = [];
      video.pause();
      video.removeAttribute('src');
      video.load();
      renderIssues();
      syncDisplay();
    } else {
      currentVideo = found;
    }
  }
  syncVideoActive();
  renderVideoMenu();
  if (!currentVideo && videos.length) await selectVideo(videos[0].fingerprint);
  renderVideoMenu();
}

function stepFrame(delta) {
  if (!frameIndex) return;
  video.pause();
  seekToFrame(currentFrame() + delta);
}

// 进度条：点击/拖动定位到任意帧，悬停预览时间码，红点标记已打点问题
const seekBar = $('seekBar');
let seeking = false;
let resumeAfterSeek = false;

function ratioFromEvent(e) {
  const r = seekBar.getBoundingClientRect();
  return r.width ? Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) : 0;
}

function updateSeekTip(e) {
  const ratio = ratioFromEvent(e);
  const tip = $('seekTip');
  if (frameIndex) {
    const n = Math.round(ratio * (frameIndex.frame_count - 1));
    tip.textContent = `${frameToTC(n)} · #${n}`;
  }
  tip.style.left = (ratio * 100) + '%';
  tip.classList.remove('hidden');
}

seekBar.addEventListener('pointerdown', (e) => {
  if (!frameIndex || e.target.classList.contains('seek-mark') || e.target.classList.contains('seek-range')) return;
  seeking = true;
  resumeAfterSeek = !video.paused;
  video.pause();
  seekBar.setPointerCapture(e.pointerId);
  seekToRatio(ratioFromEvent(e));
  updateSeekTip(e);
});

seekBar.addEventListener('pointermove', (e) => {
  if (!frameIndex) return;
  if (seeking) seekToRatio(ratioFromEvent(e));
  updateSeekTip(e);
});

function endSeek(e) {
  if (!seeking) return;
  seeking = false;
  if (e && seekBar.hasPointerCapture && seekBar.hasPointerCapture(e.pointerId)) {
    seekBar.releasePointerCapture(e.pointerId);
  }
  $('seekTip').classList.add('hidden');
  if (resumeAfterSeek) video.play().catch(() => {});
  resumeAfterSeek = false;
}

seekBar.addEventListener('pointerup', endSeek);
seekBar.addEventListener('pointercancel', endSeek);
seekBar.addEventListener('pointerleave', () => { if (!seeking) $('seekTip').classList.add('hidden'); });

// 事件绑定
$('btnImport').onclick = () => $('fileInput').click();
$('fileInput').onchange = async () => {
  for (const file of Array.from($('fileInput').files || [])) await uploadVideoFile(file);
};

function openScanModal() {
  $('scanResult').classList.add('hidden');
  $('scanModal').classList.remove('hidden');
  $('scanPathsInput').focus();
}

function closeScanModal() {
  $('scanModal').classList.add('hidden');
}

$('btnPickFolder').onclick = async () => {
  const btn = $('btnPickFolder');
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = '等待选择…';
  setStatus('请在弹出的 Windows 文件夹窗口中选择…', 'work');
  try {
    const res = await api('/api/fs/pick-dir', {
      method: 'POST',
      headers: { 'X-Local-Confirm': '1' },
    });
    if (res.cancelled || !res.path) { toast('已取消文件夹选择'); setStatus('已取消文件夹选择'); return; }
    const ta = $('scanPathsInput');
    const cur = ta.value.trim();
    ta.value = cur ? cur + '\n' + res.path : res.path;
    ta.focus();
    setStatus('已选择：' + res.path, 'ready');
  } catch (e) {
    toast('选择文件夹失败：' + e.message, 4500);
    setStatus('选择文件夹失败', 'error');
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
};

$('btnScanDir').onclick = openScanModal;
$('btnCloseScan').onclick = closeScanModal;
$('btnScanCancel').onclick = closeScanModal;
$('scanModal').onclick = (e) => { if (e.target === $('scanModal')) closeScanModal(); };
$('btnScanSubmit').onclick = async () => {
  const raw = $('scanPathsInput').value.trim();
  const paths = raw.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
  if (!paths.length) { toast('请至少填写一个本地目录或视频路径'); return; }
  const btn = $('btnScanSubmit');
  const result = $('scanResult');
  btn.disabled = true;
  result.classList.remove('hidden', 'error');
  result.textContent = '正在扫描本地目录并登记元信息…';
  setStatus('批量登记中…', 'work');
  try {
    const res = await api('/api/videos/scan-dir', {
      method: 'POST',
      headers: { 'X-Local-Confirm': '1' },
      body: { paths, recursive: $('scanRecursive').checked },
    });
    const lines = [`登记完成：${res.registered} 集（已存在 ${res.skipped} 集），耗时 ${(res.elapsed_ms / 1000).toFixed(1)} s`];
    if (res.failed.length) {
      lines.push(`失败 ${res.failed.length} 项：` + res.failed.slice(0, 5).map((f) => `${f.path.split(/[\\/]/).pop()}（${f.error}）`).join('；'));
      result.classList.add('error');
    } else {
      lines.push('未复制视频文件；帧索引将在首次打开对应剧集时按需建立。');
    }
    result.textContent = lines.join('\n');
    await refreshVideos();
    setStatus(`已登记 ${res.registered} 集`, 'ready');
    toast(`已登记 ${res.registered} 集（已存在 ${res.skipped} 集）`);
  } catch (e) {
    result.classList.add('error');
    result.textContent = '登记失败：' + e.message;
    setStatus('批量登记失败', 'error');
    toast('登记失败：' + e.message, 4500);
  } finally {
    btn.disabled = false;
  }
};

async function uploadVideoFile(file) {
  const btn = $('btnImport');
  btn.disabled = true;
  setStatus('上传中 0%…', 'work');
  try {
    await new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open('POST', '/api/videos/upload');
      xhr.setRequestHeader('X-File-Name', encodeURIComponent(file.name));
      xhr.setRequestHeader('X-CSRF-Token', CSRF_TOKEN);
      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable) setStatus(`上传中 ${Math.round(e.loaded / e.total * 100)}%…`, 'work');
      };
      xhr.onload = () => {
        let data = {};
        try { data = JSON.parse(xhr.responseText); } catch (_) {}
        if (xhr.status >= 200 && xhr.status < 300) resolve(data);
        else reject(new Error(data.error || `HTTP ${xhr.status}`));
      };
      xhr.onerror = () => reject(new Error('上传中断'));
      xhr.send(file);
    });
    setStatus('建立帧索引中…', 'work');
    await refreshVideos();
    toast('导入完成，帧索引已就绪');
  } catch (e) {
    setStatus('导入失败', 'error');
    toast('导入失败：' + e.message);
  } finally {
    btn.disabled = false;
    $('fileInput').value = '';
  }
}

$('btnExport').onclick = async () => {
  if (!currentVideo) { toast('请先导入视频'); return; }
  if (pending) { toast('当前有未提交的打点，请先按 Enter 提交或 Esc 取消', 5000); return; }
  if (extending) cancelExtend();
  if (!issues.length) { setStatus('无问题可导出', 'error'); toast('暂无问题记录，请先播放视频并打点补充穿帮原因', 5000); return; }
  const btn = $('btnExport');
  btn.disabled = true;
  try {
    setStatus('生成返修包中…', 'work');
    const res = await api('/api/export', { method: 'POST', body: { fingerprint: currentVideo.fingerprint } });
    const a = document.createElement('a');
    a.href = res.download;
    a.download = res.filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    const dl = $('btnDownload');
    dl.href = res.download;
    dl.download = res.filename;
    dl.classList.remove('hidden');
    setStatus(`已下载 ${res.filename}`, 'ready');
    toast(`浏览器已开始下载 ${res.filename}（Ctrl+J 查看下载记录）`, 6000);
  } catch (e) {
    setStatus('导出失败', 'error');
    toast('导出失败：' + e.message, 5000);
  } finally {
    btn.disabled = false;
  }
};

$('btnExportHtml').onclick = async () => {
  if (!currentVideo) { toast('请先导入视频'); return; }
  if (pending) { toast('当前有未提交的打点，请先按 Enter 提交或 Esc 取消', 5000); return; }
  if (extending) cancelExtend();
  if (!issues.length) { setStatus('无问题可导出', 'error'); toast('暂无问题记录，请先播放视频并打点补充穿帮原因', 5000); return; }
  const btn = $('btnExportHtml');
  btn.disabled = true;
  try {
    setStatus('生成 HTML 清单中…', 'work');
    const res = await api('/api/export/html', { method: 'POST', body: { fingerprint: currentVideo.fingerprint } });
    const a = document.createElement('a');
    a.href = res.download;
    a.download = res.filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    const dl = $('btnDownload');
    dl.href = res.download;
    dl.download = res.filename;
    dl.classList.remove('hidden');
    setStatus(`已下载 ${res.filename}`, 'ready');
    toast(`浏览器已开始下载单文件 HTML 清单（图片/说明/反馈均已内嵌）`, 6000);
  } catch (e) {
    setStatus('导出失败', 'error');
    toast('导出失败：' + e.message, 5000);
  } finally {
    btn.disabled = false;
  }
};

$('btnRefresh').onclick = loadIssues;
$('btnExtendConfirm').onclick = confirmExtend;
$('btnExtendCancel').onclick = cancelExtend;
$('btnSubmit').onclick = submitMark;
$('btnVoice').onclick = toggleVoice;
$('descInput').addEventListener('input', () => {
  if (voiceState === 'recording' && !voiceManual) {
    voiceManual = true;
    setVoiceUI('recording', '已切换手动输入，点击「结束并填入」完成录音');
  }
});
$('btnCancel').onclick = cancelMark;
$('btnMore').onclick = () => toggleMore();
$('catPill').onclick = () => toggleMore(true);
$('btnHelp').onclick = () => $('helpPanel').classList.remove('hidden');
$('btnCloseHelp').onclick = () => $('helpPanel').classList.add('hidden');
$('btnCloseLightbox').onclick = () => $('lightbox').classList.add('hidden');
$('lightbox').onclick = (e) => { if (e.target === $('lightbox')) $('lightbox').classList.add('hidden'); };
$('helpPanel').onclick = (e) => { if (e.target === $('helpPanel')) $('helpPanel').classList.add('hidden'); };
$('chkHold').onchange = () => {
  $('btnSubmit').textContent = $('chkHold').checked ? '提交暂停 (Enter)' : '提交续播 (Enter)';
};
$('videoBtn').onclick = (e) => { e.stopPropagation(); toggleVideoMenu(); };
document.addEventListener('click', (e) => {
  if (!$('videoPicker').contains(e.target)) toggleVideoMenu(false);
});

overlay.addEventListener('mousemove', (e) => {
  const r = video.getBoundingClientRect();
  lastPointer = { x: (e.clientX - r.left) / r.width, y: (e.clientY - r.top) / r.height };
});
overlay.addEventListener('click', (e) => {
  const r = video.getBoundingClientRect();
  markAt((e.clientX - r.left) / r.width, (e.clientY - r.top) / r.height);
});
video.addEventListener('timeupdate', syncDisplay);
video.addEventListener('seeked', syncDisplay);
video.addEventListener('progress', syncDisplay);
video.addEventListener('loadedmetadata', resizeOverlay);
window.addEventListener('resize', resizeOverlay);

window.addEventListener('keydown', (e) => {
  const el = e.target || {};
  const tag = el.tagName;
  const isTextInput = tag === 'TEXTAREA' || tag === 'INPUT' || !!el.isContentEditable;
  const isUiControl = isTextInput || tag === 'SELECT' || tag === 'BUTTON';
  if (voiceState !== 'idle') {
    if (e.key === 'Escape') { e.preventDefault(); cancelVoice(); return; }
    if (e.altKey && (e.key === 'v' || e.key === 'V')) {
      e.preventDefault();
      if (voiceState === 'recording') finishVoice(); else cancelVoice();
      return;
    }
    if (isTextInput) return; // 允许边说边改，由 input 事件触发手动抢占
    e.preventDefault();
    return;
  }
  if (e.key === 'Escape') {
    if (!$('scanModal').classList.contains('hidden')) { closeScanModal(); return; }
    if (!$('lightbox').classList.contains('hidden')) { $('lightbox').classList.add('hidden'); return; }
    if (!$('helpPanel').classList.contains('hidden')) { $('helpPanel').classList.add('hidden'); return; }
    if (!$('videoMenu').classList.contains('hidden')) { toggleVideoMenu(false); return; }
    if (extending) { e.preventDefault(); cancelExtend(); return; }
    if (pending) { e.preventDefault(); cancelMark(); return; }
  }
  if (extending) {
    if (isUiControl) return;
    if (e.key === 'm' || e.key === 'M' || e.key === 'e' || e.key === 'E' || e.key === 'Enter') {
      e.preventDefault(); confirmExtend(); return;
    }
    if (e.key === ' ') { e.preventDefault(); video.paused ? video.play().catch(() => {}) : video.pause(); return; }
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
      e.preventDefault();
      stepFrame((e.key === 'ArrowRight' ? 1 : -1) * (e.shiftKey ? 5 : 1));
      return;
    }
    return;
  }
  if (pending) {
    if (isTextInput) {
      // 描述框内：Enter 提交、Alt+1–8 选类型；数字/空格/斜杠等正常输入
      if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); submitMark(); return; }
      if (e.altKey) {
        if (e.key === 'v' || e.key === 'V') { e.preventDefault(); toggleVoice(); return; }
        const n = parseInt(e.key, 10);
        if (n >= 1 && n <= CATEGORIES.length) { e.preventDefault(); selectCategory(CATEGORIES[n - 1]); return; }
      }
      return;
    }
    if (isUiControl) return;
    if (e.altKey && (e.key === 'v' || e.key === 'V')) { e.preventDefault(); toggleVoice(); return; }
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); submitMark(); return; }
    if (e.key === '/') { e.preventDefault(); toggleMore(); return; }
    const num = parseInt(e.key, 10);
    if (num >= 1 && num <= CATEGORIES.length) { e.preventDefault(); selectCategory(CATEGORIES[num - 1]); return; }
    return;
  }
  if (isUiControl) return; // 输入控件内不劫持按键，保证数字、空格、/ 等可正常输入
  if (e.key === ' ') { e.preventDefault(); video.paused ? video.play().catch(() => {}) : video.pause(); }
  else if (e.key === 'ArrowLeft') { e.preventDefault(); stepFrame(-1); }
  else if (e.key === 'ArrowRight') { e.preventDefault(); stepFrame(1); }
  else if (e.key === 'm' || e.key === 'M') {
    e.preventDefault();
    markAt(lastPointer.x || 0.5, lastPointer.y || 0.5);
  } else if (e.key === '?') {
    e.preventDefault();
    $('helpPanel').classList.remove('hidden');
  } else if (e.key === 'Backspace' && issues.length) {
    e.preventDefault();
    const last = issues[issues.length - 1];
    if (confirm(`撤销最近一条 ${last.issue_label}？`)) {
      api(`/api/issues/${last.issue_id}`, { method: 'DELETE' }).then(loadIssues);
    }
  }
});

renderCategories();
renderPhrases();
initVoice();
refreshVideos();
