/* ==============================================================================
   NEHA — Holographic Core Renderer (ui/hologram.js)
   ------------------------------------------------------------------------------
   Canvas 2D hologram: a rotating 3D point-cloud globe projected from a light
   emitter, wrapped in rotating HUD rings, a radar sweep, a voice waveform and
   drifting telemetry. Colour, speed and energy ease smoothly between NEHA's
   states. Drop-in replacement for NehaOrb: new NehaHologram(canvasId),
   setState(state), triggerActivationPulse(), pulse(hue).
   ============================================================================== */

(function (root) {
  'use strict';

  // hue: colour, speed: rotation multiplier, energy: brightness/glow,
  // wave: voice waveform amplitude, glitch: glitch probability per frame
  const STATE_STYLE = {
    hands_free_off:       { hue: 192, speed: 0.45, energy: 0.55, wave: 0.0,  glitch: 0.004, label: 'STANDBY' },
    idle:                 { hue: 190, speed: 0.6,  energy: 0.7,  wave: 0.0,  glitch: 0.004, label: 'ONLINE' },
    waiting_for_wake:     { hue: 188, speed: 0.75, energy: 0.8,  wave: 0.05, glitch: 0.004, label: 'AWAITING WAKE WORD' },
    acknowledging:        { hue: 170, speed: 1.6,  energy: 1.15, wave: 0.2,  glitch: 0.02,  label: 'ACKNOWLEDGED' },
    listening:            { hue: 160, speed: 1.0,  energy: 1.0,  wave: 0.45, glitch: 0.004, label: 'LISTENING' },
    waiting_for_question: { hue: 160, speed: 1.0,  energy: 1.0,  wave: 0.4,  glitch: 0.004, label: 'LISTENING' },
    recording:            { hue: 158, speed: 1.0,  energy: 1.05, wave: 0.5,  glitch: 0.004, label: 'RECORDING' },
    transcribing:         { hue: 45,  speed: 2.2,  energy: 1.0,  wave: 0.1,  glitch: 0.01,  label: 'DECODING SPEECH' },
    thinking:             { hue: 42,  speed: 2.6,  energy: 1.05, wave: 0.1,  glitch: 0.012, label: 'PROCESSING' },
    generating:           { hue: 42,  speed: 2.6,  energy: 1.05, wave: 0.1,  glitch: 0.012, label: 'PROCESSING' },
    speaking:             { hue: 195, speed: 1.2,  energy: 1.15, wave: 1.0,  glitch: 0.006, label: 'TRANSMITTING' },
    follow_up:            { hue: 175, speed: 0.9,  energy: 0.9,  wave: 0.3,  glitch: 0.004, label: 'FOLLOW-UP' },
    waiting_for_followup: { hue: 175, speed: 0.9,  energy: 0.9,  wave: 0.3,  glitch: 0.004, label: 'FOLLOW-UP' },
    reviewing:            { hue: 205, speed: 0.6,  energy: 0.8,  wave: 0.0,  glitch: 0.004, label: 'AWAITING CONFIRMATION' },
    setup_required:       { hue: 30,  speed: 0.5,  energy: 0.7,  wave: 0.0,  glitch: 0.03,  label: 'SETUP REQUIRED' },
    error:                { hue: 355, speed: 0.8,  energy: 0.9,  wave: 0.0,  glitch: 0.08,  label: 'FAULT' },
  };

  const TAU = Math.PI * 2;
  const lerp = (a, b, t) => a + (b - a) * t;
  // Shortest-path hue interpolation so cyan -> red doesn't sweep through green
  const lerpHue = (a, b, t) => {
    let d = ((b - a + 540) % 360) - 180;
    return (a + d * t + 360) % 360;
  };

  class NehaHologram {
    constructor(canvasId) {
      this.canvas = document.getElementById(canvasId);
      if (!this.canvas) return;
      this.ctx = this.canvas.getContext('2d');
      this.dpr = Math.min(window.devicePixelRatio || 1, 2);
      this.reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

      this.stateName = 'hands_free_off';
      const s = STATE_STYLE.hands_free_off;
      this.cur = { hue: s.hue, speed: s.speed, energy: s.energy, wave: s.wave, glitch: s.glitch };

      this.t = 0;
      this.rotY = 0;
      this.ringAngle = 0;
      this.sweep = 0;
      this.shockwaves = [];
      this.telemetry = this.makeTelemetry();
      this.lastTelemetry = 0;
      this.flicker = 1;

      this.points = this.fibonacciSphere(520);
      this.motes = Array.from({ length: 60 }, () => this.newMote(true));

      this.resize();
      window.addEventListener('resize', () => this.resize());
      this.frame = this.frame.bind(this);
      this.lastTs = performance.now();
      requestAnimationFrame(this.frame);
    }

    // ---- setup ---------------------------------------------------------------

    fibonacciSphere(n) {
      const pts = [];
      const golden = Math.PI * (3 - Math.sqrt(5));
      for (let i = 0; i < n; i++) {
        const y = 1 - (i / (n - 1)) * 2;
        const r = Math.sqrt(1 - y * y);
        const th = golden * i;
        pts.push({ x: Math.cos(th) * r, y, z: Math.sin(th) * r, seed: Math.random() * TAU });
      }
      return pts;
    }

    newMote(randomY) {
      return {
        x: (Math.random() - 0.5) * 1.6,
        y: randomY ? Math.random() : 1,
        speed: 0.08 + Math.random() * 0.18,
        size: 0.6 + Math.random() * 1.4,
        alpha: 0.2 + Math.random() * 0.6,
      };
    }

    makeTelemetry() {
      const hex = () => Math.floor(Math.random() * 0xffff).toString(16).toUpperCase().padStart(4, '0');
      return [
        `SYS ${hex()}:${hex()}`,
        `NODE ${Math.floor(Math.random() * 90 + 10)}.${Math.floor(Math.random() * 9)}`,
        `SYNC ${(97 + Math.random() * 3).toFixed(1)}%`,
        `FREQ ${(400 + Math.random() * 80).toFixed(0)}Hz`,
      ];
    }

    resize() {
      const rect = this.canvas.getBoundingClientRect();
      this.w = Math.max(rect.width, 50);
      this.h = Math.max(rect.height, 50);
      this.canvas.width = Math.round(this.w * this.dpr);
      this.canvas.height = Math.round(this.h * this.dpr);
      this.ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
      this.R = Math.min(this.w, this.h * 0.9) * 0.235;
      this.cx = this.w / 2;
      this.cy = this.h * 0.41;
      this.baseY = this.cy + this.R * 1.95;
    }

    // ---- public API ------------------------------------------------------------

    setState(name) {
      const key = STATE_STYLE[name] ? name : 'idle';
      if (!this.hasState) {
        // First state at startup: appear directly in the right colour, no fade
        this.hasState = true;
        const s = STATE_STYLE[key];
        this.cur = { hue: s.hue, speed: s.speed, energy: s.energy, wave: s.wave, glitch: s.glitch };
      }
      if (key === this.stateName) return;
      if (key === 'acknowledging' || key === 'listening' || key === 'recording') this.pulse(165);
      if (key === 'error') this.pulse(355);
      this.stateName = key;
    }

    triggerActivationPulse() { this.pulse(170); }

    /** Expanding shockwave ring, e.g. on gestures, tool actions, new replies. */
    pulse(hue) {
      this.shockwaves.push({ r: this.R * 0.9, alpha: 0.9, hue: hue == null ? this.cur.hue : hue });
    }

    get label() { return STATE_STYLE[this.stateName].label; }

    // ---- helpers -------------------------------------------------------------

    col(alpha, light = 62, hueShift = 0) {
      const a = Math.max(0, Math.min(1, alpha * this.flicker));
      return `hsla(${(this.cur.hue + hueShift + 360) % 360}, 100%, ${light}%, ${a})`;
    }

    voiceLevel() {
      // Synthetic voice envelope (TTS audio plays in Python, so we animate a plausible signal)
      const t = this.t;
      const syllables = Math.max(0, Math.sin(t * 7.3) * 0.6 + Math.sin(t * 3.1 + 1) * 0.5 + 0.35);
      return this.cur.wave * Math.min(1, syllables);
    }

    // ---- frame -----------------------------------------------------------------

    frame(ts) {
      if (!this.ctx) return;
      const dt = Math.min(0.05, (ts - this.lastTs) / 1000);
      this.lastTs = ts;
      const motion = this.reducedMotion ? 0.25 : 1;
      this.t += dt;

      // Ease toward target style
      const target = STATE_STYLE[this.stateName];
      const k = 1 - Math.pow(0.02, dt);
      this.cur.hue = lerpHue(this.cur.hue, target.hue, k);
      this.cur.speed = lerp(this.cur.speed, target.speed, k);
      this.cur.energy = lerp(this.cur.energy, target.energy, k);
      this.cur.wave = lerp(this.cur.wave, target.wave, k);
      this.cur.glitch = lerp(this.cur.glitch, target.glitch, k);

      this.rotY += dt * 0.35 * this.cur.speed * motion;
      this.ringAngle += dt * 0.25 * this.cur.speed * motion;
      this.sweep += dt * 1.4 * this.cur.speed * motion;
      this.flicker = 0.93 + Math.random() * 0.07;
      if (ts - this.lastTelemetry > 700) {
        this.telemetry = this.makeTelemetry();
        this.lastTelemetry = ts;
      }

      const ctx = this.ctx;
      ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
      ctx.clearRect(0, 0, this.w, this.h);
      ctx.globalCompositeOperation = 'lighter';

      const level = this.voiceLevel();
      this.drawBeam();
      this.drawEmitter();
      this.drawMotes(dt * motion);
      this.drawCoreGlow(level);
      this.drawSphere(level);
      this.drawRings(level);
      this.drawWaveform(level);
      this.drawShockwaves(dt);
      this.drawTelemetry();

      ctx.globalCompositeOperation = 'source-over';
      if (!this.reducedMotion && Math.random() < this.cur.glitch) this.glitch();

      requestAnimationFrame(this.frame);
    }

    // ---- layers ----------------------------------------------------------------

    drawBeam() {
      const { ctx, cx, cy, R, baseY } = this;
      const topW = R * 1.25, baseW = R * 0.42;
      const g = ctx.createLinearGradient(0, baseY, 0, cy - R * 0.4);
      g.addColorStop(0, this.col(0.22 * this.cur.energy, 60));
      g.addColorStop(0.6, this.col(0.06 * this.cur.energy, 60));
      g.addColorStop(1, this.col(0, 60));
      ctx.fillStyle = g;
      ctx.beginPath();
      ctx.moveTo(cx - baseW, baseY);
      ctx.lineTo(cx - topW, cy);
      ctx.quadraticCurveTo(cx, cy - R * 1.25, cx + topW, cy);
      ctx.lineTo(cx + baseW, baseY);
      ctx.closePath();
      ctx.fill();

      // Vertical scan streaks inside the beam
      for (let i = 0; i < 7; i++) {
        const f = (i / 6) * 2 - 1;
        const x0 = cx + f * baseW, x1 = cx + f * topW * 0.9;
        const a = 0.05 + 0.05 * Math.sin(this.t * 2 + i * 1.7);
        ctx.strokeStyle = this.col(a * this.cur.energy, 70);
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(x0, baseY);
        ctx.lineTo(x1, cy + R * 0.2);
        ctx.stroke();
      }
    }

    drawEmitter() {
      const { ctx, cx, baseY, R } = this;
      for (let i = 0; i < 3; i++) {
        const rx = R * (0.55 + i * 0.32), ry = rx * 0.22;
        ctx.strokeStyle = this.col((0.55 - i * 0.14) * this.cur.energy, 62);
        ctx.lineWidth = i === 0 ? 2 : 1;
        ctx.setLineDash(i === 1 ? [6, 8] : i === 2 ? [2, 10] : []);
        ctx.lineDashOffset = (i % 2 ? -1 : 1) * this.t * 30 * this.cur.speed;
        ctx.beginPath();
        ctx.ellipse(cx, baseY, rx, ry, 0, 0, TAU);
        ctx.stroke();
      }
      ctx.setLineDash([]);
      const g = ctx.createRadialGradient(cx, baseY, 0, cx, baseY, R * 0.6);
      g.addColorStop(0, this.col(0.5 * this.cur.energy, 75));
      g.addColorStop(1, this.col(0, 60));
      ctx.fillStyle = g;
      ctx.beginPath();
      ctx.ellipse(cx, baseY, R * 0.6, R * 0.14, 0, 0, TAU);
      ctx.fill();
    }

    drawMotes(dt) {
      const { ctx, cx, R, baseY, cy } = this;
      const height = baseY - (cy - R * 1.3);
      for (const m of this.motes) {
        m.y -= m.speed * dt * this.cur.speed;
        if (m.y < 0) Object.assign(m, this.newMote(false));
        const spread = lerp(0.35, 1.2, 1 - m.y);
        const x = cx + m.x * R * spread;
        const y = baseY - (1 - m.y) * height;
        ctx.fillStyle = this.col(m.alpha * Math.min(1, m.y * 3) * 0.7 * this.cur.energy, 75);
        ctx.fillRect(x, y, m.size, m.size);
      }
    }

    drawCoreGlow(level) {
      const { ctx, cx, cy, R } = this;
      const breathe = 0.85 + 0.15 * Math.sin(this.t * 2.2) + level * 0.35;
      const g = ctx.createRadialGradient(cx, cy, 0, cx, cy, R * 1.1 * breathe);
      g.addColorStop(0, this.col(0.55 * this.cur.energy, 80));
      g.addColorStop(0.25, this.col(0.22 * this.cur.energy, 60));
      g.addColorStop(1, this.col(0, 50));
      ctx.fillStyle = g;
      ctx.beginPath();
      ctx.arc(cx, cy, R * 1.1 * breathe, 0, TAU);
      ctx.fill();

      // Bright nucleus
      ctx.fillStyle = this.col(0.9 * this.cur.energy, 88);
      ctx.beginPath();
      ctx.arc(cx, cy, R * 0.06 * breathe, 0, TAU);
      ctx.fill();
    }

    drawSphere(level) {
      const { ctx, cx, cy, R } = this;
      const tilt = 0.38;
      const cosY = Math.cos(this.rotY), sinY = Math.sin(this.rotY);
      const cosX = Math.cos(tilt), sinX = Math.sin(tilt);
      const project = (x, y, z) => {
        const x1 = x * cosY - z * sinY;
        const z1 = x * sinY + z * cosY;
        const y2 = y * cosX - z1 * sinX;
        const z2 = y * sinX + z1 * cosX;
        return [x1, y2, z2];
      };

      // Point cloud (ripples outward with the voice)
      for (const p of this.points) {
        const ripple = 1 + level * 0.12 * Math.sin(p.y * 9 + this.t * 10 + p.seed)
                         + 0.012 * Math.sin(this.t * 1.5 + p.seed);
        const [x, y, z] = project(p.x * ripple, p.y * ripple, p.z * ripple);
        const depth = (z + 1) / 2; // 0 back .. 1 front
        const a = (0.12 + depth * 0.75) * this.cur.energy;
        const size = 0.7 + depth * 1.5;
        ctx.fillStyle = this.col(a, 55 + depth * 25);
        ctx.fillRect(cx + x * R - size / 2, cy + y * R - size / 2, size, size);
      }

      // Latitude rings and two meridians as wireframe
      ctx.lineWidth = 1;
      const drawCurve = (fn, steps) => {
        let prev = null;
        for (let i = 0; i <= steps; i++) {
          const [x, y, z] = fn(i / steps);
          const pt = [cx + x * R, cy + y * R, z];
          if (prev) {
            ctx.strokeStyle = this.col((0.08 + ((pt[2] + 1) / 2) * 0.35) * this.cur.energy, 65);
            ctx.beginPath();
            ctx.moveTo(prev[0], prev[1]);
            ctx.lineTo(pt[0], pt[1]);
            ctx.stroke();
          }
          prev = pt;
        }
      };
      for (const lat of [-0.6, 0, 0.6]) {
        const r = Math.sqrt(1 - lat * lat);
        drawCurve((u) => project(Math.cos(u * TAU) * r, lat, Math.sin(u * TAU) * r), 48);
      }
      for (const lon of [0, Math.PI / 2]) {
        drawCurve((u) => {
          const th = u * Math.PI;
          return project(Math.sin(th) * Math.cos(lon), Math.cos(th), Math.sin(th) * Math.sin(lon));
        }, 32);
      }
    }

    drawRings(level) {
      const { ctx, cx, cy, R } = this;
      const e = this.cur.energy;

      // Ring A: segmented arcs, clockwise
      const rA = R * 1.32;
      ctx.lineWidth = 3;
      for (let i = 0; i < 24; i++) {
        if (i % 6 === 5) continue;
        const a0 = this.ringAngle + (i / 24) * TAU;
        ctx.strokeStyle = this.col((i % 3 === 0 ? 0.75 : 0.4) * e, 62);
        ctx.beginPath();
        ctx.arc(cx, cy, rA, a0, a0 + TAU / 24 - 0.06);
        ctx.stroke();
      }

      // Ring B: tick marks, counter-clockwise
      const rB = R * 1.5;
      ctx.lineWidth = 1;
      for (let i = 0; i < 90; i++) {
        const a = -this.ringAngle * 0.6 + (i / 90) * TAU;
        const len = i % 10 === 0 ? 10 : i % 5 === 0 ? 6 : 3;
        ctx.strokeStyle = this.col((i % 10 === 0 ? 0.8 : 0.35) * e, 65);
        ctx.beginPath();
        ctx.moveTo(cx + Math.cos(a) * rB, cy + Math.sin(a) * rB);
        ctx.lineTo(cx + Math.cos(a) * (rB + len), cy + Math.sin(a) * (rB + len));
        ctx.stroke();
      }

      // Ring C: two long arcs with triangle markers
      const rC = R * 1.72;
      ctx.lineWidth = 1.5;
      for (let i = 0; i < 2; i++) {
        const a0 = this.ringAngle * 1.4 + i * Math.PI;
        ctx.strokeStyle = this.col(0.55 * e, 62);
        ctx.beginPath();
        ctx.arc(cx, cy, rC, a0, a0 + Math.PI * 0.62);
        ctx.stroke();
        const am = a0 + Math.PI * 0.62;
        const mx = cx + Math.cos(am) * rC, my = cy + Math.sin(am) * rC;
        ctx.fillStyle = this.col(0.9 * e, 70);
        ctx.beginPath();
        ctx.moveTo(mx + Math.cos(am) * 7, my + Math.sin(am) * 7);
        ctx.lineTo(mx + Math.cos(am + 2.4) * 5, my + Math.sin(am + 2.4) * 5);
        ctx.lineTo(mx + Math.cos(am - 2.4) * 5, my + Math.sin(am - 2.4) * 5);
        ctx.fill();
      }

      // Thin outer boundary, slightly breathing with the voice
      ctx.strokeStyle = this.col(0.18 * e, 60);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.arc(cx, cy, R * (1.9 + level * 0.04), 0, TAU);
      ctx.stroke();

      // Radar sweep wedge
      const sweepR = R * 1.28;
      for (let i = 0; i < 18; i++) {
        const a = this.sweep - i * 0.035;
        ctx.strokeStyle = this.col((0.32 - i * 0.017) * e, 65);
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.moveTo(cx + Math.cos(a) * R * 1.05, cy + Math.sin(a) * R * 1.05);
        ctx.lineTo(cx + Math.cos(a) * sweepR, cy + Math.sin(a) * sweepR);
        ctx.stroke();
      }
    }

    drawWaveform(level) {
      if (this.cur.wave < 0.03) return;
      const { ctx, cx, cy, R } = this;
      const base = R * 1.13;
      const n = 140;
      ctx.lineWidth = 1.6;
      ctx.strokeStyle = this.col(0.85 * this.cur.energy * Math.min(1, this.cur.wave * 2), 70);
      ctx.beginPath();
      for (let i = 0; i <= n; i++) {
        const a = (i / n) * TAU;
        const amp = R * 0.13 * (0.25 * this.cur.wave + level) *
          (Math.sin(a * 6 + this.t * 9) * 0.5 + Math.sin(a * 11 - this.t * 13) * 0.3 + Math.sin(a * 17 + this.t * 5) * 0.2);
        const r = base + amp;
        const x = cx + Math.cos(a) * r, y = cy + Math.sin(a) * r;
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      }
      ctx.stroke();
    }

    drawShockwaves(dt) {
      const { ctx, cx, cy, R } = this;
      this.shockwaves = this.shockwaves.filter((s) => s.alpha > 0.02);
      for (const s of this.shockwaves) {
        s.r += R * 2.4 * dt;
        s.alpha *= Math.pow(0.18, dt);
        ctx.strokeStyle = `hsla(${s.hue}, 100%, 65%, ${s.alpha})`;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.arc(cx, cy, s.r, 0, TAU);
        ctx.stroke();
      }
    }

    drawTelemetry() {
      const { ctx, cx, cy, R } = this;
      ctx.font = '600 10px "Cascadia Code", Consolas, monospace';
      ctx.textBaseline = 'middle';
      const spots = [
        [-1, -1, 'right'], [1, -1, 'left'], [-1, 1, 'right'], [1, 1, 'left'],
      ];
      spots.forEach(([sx, sy, align], i) => {
        const x = cx + sx * R * 1.95, y = cy + sy * R * 1.25;
        ctx.textAlign = align;
        ctx.fillStyle = this.col(0.55 * this.cur.energy, 70);
        ctx.fillText(this.telemetry[i], x, y);
        // connector line toward the rings
        ctx.strokeStyle = this.col(0.25 * this.cur.energy, 60);
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(x + (align === 'right' ? 6 : -6), y);
        ctx.lineTo(cx + sx * R * 1.55, cy + sy * R * 1.05);
        ctx.stroke();
      });

      // State label under the globe
      ctx.textAlign = 'center';
      ctx.font = '600 11px "Cascadia Code", Consolas, monospace';
      ctx.fillStyle = this.col(0.85 * this.cur.energy, 72);
      ctx.fillText(`◈ ${this.label} ◈`, cx, cy + R * 2.3);
    }

    glitch() {
      // Slice a horizontal band and shift it sideways for one frame
      const { ctx, canvas, dpr } = this;
      const y = Math.random() * this.h, h = 4 + Math.random() * 18;
      const dx = (Math.random() - 0.5) * 24;
      try {
        ctx.setTransform(1, 0, 0, 1, 0, 0);
        ctx.drawImage(canvas, 0, y * dpr, canvas.width, h * dpr, dx * dpr, y * dpr, canvas.width, h * dpr);
      } catch (e) { /* ignore */ }
    }
  }

  root.NehaHologram = NehaHologram;
})(typeof self !== 'undefined' ? self : this);
