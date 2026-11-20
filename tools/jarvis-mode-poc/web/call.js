'use strict';

// Phone side of the call: full-duplex PCM over one WebSocket. The bridge decides when to speak;
// this page only captures, plays, flushes on barge-in and keeps the screen awake.
const $ = (id) => document.getElementById(id);
const MIC_RATE = 16000;
const STATES = {
  idle: ['Ready', 'Put the phone down, tap Call, then just talk.'],
  connecting: ['Connecting...', ''],
  listening: ['Listening', 'Talk whenever you want, you can interrupt.'],
  thinking: ['Thinking...', ''],
  speaking: ['Speaking', 'Talk to interrupt.'],
  ended: ['Call ended', ''],
};

let ctx = null;
let player = null;
let micStream = null;
let micSource = null;
let micNode = null;
let ws = null;
let inCall = false;
let wakeLock = null;

function setStage(name, hint) {
  const [title, defaultHint] = STATES[name] || [name, ''];
  $('status').textContent = title;
  $('hint').textContent = hint ?? defaultHint;
}

function addCaption(role, text) {
  const li = document.createElement('li');
  li.textContent = `${role === 'user' ? 'You' : 'Lumi'}: ${text}`;
  $('captions').appendChild(li);
}

function send(ev) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(ev));
}

async function setupAudio() {
  if (!ctx) {
    ctx = new (window.AudioContext || window.webkitAudioContext)({ latencyHint: 'interactive' });
    await ctx.audioWorklet.addModule('/static/audio-worklet.js');
    player = new AudioWorkletNode(ctx, 'pcm-player', {
      numberOfInputs: 0, outputChannelCount: [1],
      processorOptions: { sourceRate: 24000, prebufferMs: 90 },
    });
    player.connect(ctx.destination);
    // the bridge announces results only once the speaker is really quiet
    player.port.onmessage = (e) => send({ type: 'playback', playing: !!e.data.playing });
  }
  if (ctx.state !== 'running') await ctx.resume();
  if (micStream && micStream.getAudioTracks().some((t) => t.readyState === 'live')) return;
  micStream = await navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
  });
  releaseMicNodes();
  micSource = ctx.createMediaStreamSource(micStream);
  micNode = new AudioWorkletNode(ctx, 'mic-capture', {
    numberOfOutputs: 1, outputChannelCount: [1],
    processorOptions: { targetRate: MIC_RATE, frameMs: 40 },
  });
  const sink = ctx.createGain(); // keeps the capture node pulled without echoing the mic
  sink.gain.value = 0;
  micSource.connect(micNode);
  micNode.connect(sink);
  sink.connect(ctx.destination);
  micNode.port.onmessage = (e) => {
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    if (ws.bufferedAmount > 96000) return; // network stalled: drop audio rather than lag behind
    ws.send(e.data);
  };
}

function releaseMicNodes() {
  if (micSource) micSource.disconnect();
  if (micNode) {
    micNode.port.onmessage = null;
    micNode.disconnect();
  }
  micSource = micNode = null;
}

async function keepAwake() {
  try {
    if ('wakeLock' in navigator && !wakeLock) {
      wakeLock = await navigator.wakeLock.request('screen');
      wakeLock.addEventListener('release', () => { wakeLock = null; });
    }
  } catch (err) { /* not fatal: the screen may lock */ }
}

function onEvent(ev) {
  switch (ev.type) {
    case 'state': setStage(ev.state); break;
    case 'clear': if (player) player.port.postMessage('clear'); break;
    case 'caption': addCaption(ev.role, ev.text); break;
    case 'hangup': endCall(); break;
    case 'error': endCall(ev.message); break;
    default: break;
  }
}

async function startCall() {
  inCall = true;
  $('call').hidden = true;
  $('hangup').hidden = false;
  setStage('connecting');
  try {
    if (navigator.audioSession) navigator.audioSession.type = 'play-and-record'; // iOS: keep mic + speaker
  } catch (err) { /* older Safari */ }
  try {
    await setupAudio();
  } catch (err) {
    endCall('Microphone blocked: allow it for this site, then try again.');
    return;
  }
  await keepAwake();
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  const sock = new WebSocket(`${proto}://${location.host}/ws?rate=${MIC_RATE}`);
  sock.binaryType = 'arraybuffer';
  ws = sock;
  sock.onmessage = (e) => {
    if (typeof e.data === 'string') onEvent(JSON.parse(e.data));
    else if (player) player.port.postMessage(e.data, [e.data]);
  };
  sock.onclose = () => { if (sock === ws && inCall) endCall('Connection lost.'); };
}

function endCall(message) {
  inCall = false;
  if (ws) {
    send({ type: 'hangup' });
    ws.close();
    ws = null;
  }
  if (player) player.port.postMessage('clear');
  if (micStream) micStream.getTracks().forEach((t) => t.stop());
  micStream = null;
  releaseMicNodes();
  if (ctx && ctx.state === 'running') ctx.suspend();
  if (wakeLock) wakeLock.release().catch(() => {});
  wakeLock = null;
  $('call').hidden = false;
  $('hangup').hidden = true;
  setStage('ended', message);
}

$('call').addEventListener('click', startCall);
$('hangup').addEventListener('click', () => endCall());
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && inCall) {
    keepAwake(); // the wake lock is released whenever the page is hidden
    setupAudio().catch(() => { $('hint').textContent = 'Microphone lost: hang up and call again.'; });
  }
});
setStage('idle');
