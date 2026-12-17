// اختبارات SuScore (حساب مؤشر الثقة الفني) — تُستخرج الشيفرة من الصفحة المنشورة نفسها.
// التشغيل: node --test ui-tests/su_score.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function loadSuScore() {
  const html = fs.readFileSync(path.join(__dirname, '..', 'standalone-preview.html'), 'utf8');
  const m = html.match(/<script id="su-score">([\s\S]*?)<\/script>/);
  assert.ok(m, 'su-score block exists in standalone-preview.html');
  const sandbox = { self: {} };
  vm.runInNewContext(m[1], sandbox);
  return sandbox.self.SuScore;
}
const S = loadSuScore();

function lcg(seed) { let s = seed >>> 0; return () => ((s = (s * 1664525 + 1013904223) >>> 0) / 4294967296); }
function candles(n, drift, noise, seed) {
  const r = lcg(seed || 7); let p = 100; const out = [];
  for (let i = 0; i < n; i++) {
    const o = p; p = p * (1 + drift + (r() - 0.5) * 2 * noise);
    const h = Math.max(o, p) * (1 + r() * noise * 0.3), l = Math.min(o, p) * (1 - r() * noise * 0.3);
    out.push({ openTime: i * 60000, open: o, high: h, low: l, close: p, volume: 100 + r() * 50 });
  }
  return out;
}

test('ema/rsi/atr basic properties', () => {
  assert.deepEqual(Array.from(S.ema([5, 5, 5, 5], 3)), [5, 5, 5, 5]);
  const up = Array.from({ length: 30 }, (_, i) => 100 + i);
  assert.equal(S.rsi(up, 14)[29], 100);
  const a = S.atr([2, 2, 2], [1, 1, 1], [1.5, 1.5, 1.5], 14);
  assert.ok(Math.abs(a[2] - 1) < 1e-9);
});

test('PAVA output is monotone non-decreasing and conserves weight', () => {
  const xs = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6], ys = [1, 0, 1, 0, 1, 1];
  const b = S.pava(xs, ys);
  for (let i = 1; i < b.length; i++) assert.ok(b[i].mean >= b[i - 1].mean);
  assert.equal(b.reduce((s, x) => s + x.w, 0), xs.length);
  assert.equal(b.reduce((s, x) => s + x.hits, 0), 4);
});

test('calibrate applies Beta(1,1) smoothing (never 0% or 100%)', () => {
  const c = S.calibrate([{ lo: 0, hi: 1, mean: 1, w: 3, hits: 3 }], 0.5);
  assert.equal(c.p, 4 / 5);
  assert.equal(S.calibrate([], 0.3).p, 0.5);
});

test('insufficient history is reported, never scored', () => {
  const r = S.analyze(candles(20, 0.001, 0.002));
  assert.equal(r.ok, false);
  assert.equal(r.reason, 'INSUFFICIENT_HISTORY');
  assert.equal(r.have, 20);
});

test('steady uptrend → BUY with all directional agents agreeing and gate passing', () => {
  const r = S.analyze(candles(300, 0.002, 0.0015, 3));
  assert.equal(r.ok, true);
  assert.equal(r.side, 'BUY');
  assert.equal(r.agree, 3);
  assert.equal(r.veto, false);
  assert.ok(r.samples >= S.CFG.minSamples);
  assert.ok(r.confidence >= S.CFG.gateProb);
  assert.equal(r.qualifies, true);
  assert.ok(r.levels.tp > r.price && r.levels.sl < r.price);
});

test('steady downtrend → SELL (levels mirrored)', () => {
  const r = S.analyze(candles(300, -0.002, 0.0015, 5));
  assert.equal(r.side, 'SELL');
  assert.ok(r.levels.tp < r.price && r.levels.sl > r.price);
});

test('deterministic: same candles → identical output; confidence comes from data, not constants', () => {
  const k = candles(200, 0.0005, 0.004, 11);
  assert.deepEqual(JSON.stringify(S.analyze(k)), JSON.stringify(S.analyze(k)));
  const a = S.analyze(candles(300, 0.002, 0.0015, 3)).confidence, b = S.analyze(candles(300, 0.0, 0.006, 9)).confidence;
  assert.notEqual(a, b);
});

test('price shock triggers AI-4 veto and blocks the opportunity', () => {
  const k = candles(300, 0.002, 0.0015, 3); const last = k[k.length - 1];
  last.close = last.open * 1.2; last.high = last.close;
  const r = S.analyze(k);
  assert.equal(r.veto, true);
  assert.equal(r.qualifies, false);
});

test('rank keeps only qualifying results, sorted by confidence, max 10', () => {
  const mk = (c, q) => ({ ok: true, qualifies: q, confidence: c, composite: c });
  const list = S.rank([mk(0.6, true), mk(0.9, true), mk(0.99, false), ...Array.from({ length: 12 }, (_, i) => mk(0.56 + i / 1000, true))]);
  assert.equal(list.length, 10);
  assert.equal(list[0].confidence, 0.9);
  assert.ok(list.every((x) => x.qualifies));
});
