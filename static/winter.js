/* Mild seasonal winter theme controller: per-user toggle + gentle snowfall canvas.
   Respects prefers-reduced-motion and pauses when the tab is hidden. */
(function () {
  'use strict';

  const STORAGE_KEY = 'mams_winter';
  const root = document.documentElement;
  const reducedMotion = () => window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const isDark = () => window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;

  let canvas = null;
  let ctx = null;
  let rafId = null;
  let flakes = [];
  let W = 0;
  let H = 0;

  function isOn() {
    return root.dataset.winter === 'on';
  }

  function syncControls() {
    const on = isOn();
    document.querySelectorAll('[data-winter-toggle]').forEach(btn => {
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      btn.title = on ? 'Winter theme: on (click to turn off)' : 'Winter theme: off (click to turn on)';
    });
    document.querySelectorAll('[data-winter-toggle-link]').forEach(a => {
      a.textContent = on ? 'Turn off winter theme' : 'Turn on winter theme';
    });
  }

  function makeFlake(randomY) {
    return {
      x: Math.random() * W,
      y: randomY ? Math.random() * H : -8,
      r: 1.3 + Math.random() * 2.2,
      vy: 0.35 + Math.random() * 0.65,
      vx: (Math.random() - 0.5) * 0.25,
      phase: Math.random() * Math.PI * 2,
      amp: 0.2 + Math.random() * 0.45,
      alpha: 0.28 + Math.random() * 0.42,
    };
  }

  function resize() {
    if (!canvas) return;
    W = window.innerWidth;
    H = window.innerHeight;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  function step() {
    if (!canvas || !isOn() || document.hidden || reducedMotion()) {
      rafId = null;
      return;
    }
    ctx.clearRect(0, 0, W, H);
    const dark = isDark();
    ctx.fillStyle = dark ? 'rgba(226, 238, 255, 1)' : 'rgba(130, 170, 215, 1)';
    for (let i = 0; i < flakes.length; i++) {
      const f = flakes[i];
      f.phase += 0.012;
      f.x += f.vx + Math.sin(f.phase) * f.amp;
      f.y += f.vy;
      if (f.y > H + 8) {
        flakes[i] = makeFlake(false);
        continue;
      }
      if (f.x < -8) f.x = W + 8;
      else if (f.x > W + 8) f.x = -8;
      ctx.globalAlpha = dark ? f.alpha * 0.75 : f.alpha * 0.6;
      ctx.beginPath();
      ctx.arc(f.x, f.y, f.r, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.globalAlpha = 1;
    rafId = window.requestAnimationFrame(step);
  }

  function startSnow() {
    if (reducedMotion() || !isOn()) return;
    if (!canvas) {
      canvas = document.createElement('canvas');
      canvas.id = 'winter-snow';
      canvas.setAttribute('aria-hidden', 'true');
      document.body.appendChild(canvas);
      ctx = canvas.getContext('2d');
      resize();
      const count = Math.min(42, Math.max(20, Math.round(W / 36)));
      flakes = Array.from({ length: count }, () => makeFlake(true));
    }
    if (!rafId && !document.hidden) {
      rafId = window.requestAnimationFrame(step);
    }
  }

  function stopSnow() {
    if (rafId) {
      window.cancelAnimationFrame(rafId);
      rafId = null;
    }
    if (canvas) {
      canvas.remove();
      canvas = null;
      ctx = null;
      flakes = [];
    }
  }

  function toggleTheme(e) {
    if (e) e.preventDefault();
    const next = isOn() ? 'off' : 'on';
    root.dataset.winter = next;
    try {
      localStorage.setItem(STORAGE_KEY, next);
    } catch (_) {}
    syncControls();
    if (next === 'on') startSnow();
    else stopSnow();
  }

  document.querySelectorAll('[data-winter-toggle], [data-winter-toggle-link]').forEach(el => {
    el.addEventListener('click', toggleTheme);
  });
  window.addEventListener('resize', resize, { passive: true });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      if (rafId) { window.cancelAnimationFrame(rafId); rafId = null; }
    } else if (isOn()) {
      startSnow();
    }
  });

  syncControls();
  startSnow();
})();
