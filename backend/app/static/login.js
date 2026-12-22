/* 跃航 ERP 登录页动态背景：粒子航线网 + 鼠标光晕 + 视差倾斜（零依赖 canvas） */
(function () {
  var wrap = document.getElementById("login");
  var canvas = document.getElementById("login-canvas");
  if (!wrap || !canvas) return;
  var ctx = canvas.getContext("2d");
  var glow = document.getElementById("login-glow");
  var brand = document.getElementById("login-brand");
  var card = document.getElementById("login-card");
  var reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var W = 0, H = 0, pts = [], mouse = { x: -9999, y: -9999 }, raf = null, running = false;

  function resize() {
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    W = wrap.clientWidth; H = wrap.clientHeight;
    canvas.width = W * dpr; canvas.height = H * dpr;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    var n = Math.max(40, Math.min(110, Math.round(W * H / 16000)));
    pts = [];
    for (var i = 0; i < n; i++) {
      pts.push({
        x: Math.random() * W, y: Math.random() * H,
        vx: (Math.random() - .5) * .45, vy: (Math.random() - .5) * .45,
        r: Math.random() * 1.9 + .8,
        coral: Math.random() < .35
      });
    }
  }

  function frame() {
    if (!running) return;
    ctx.clearRect(0, 0, W, H);
    var LINK = 130, i, j, p, q, dx, dy, d;
    for (i = 0; i < pts.length; i++) {
      p = pts[i];
      /* 鼠标附近粒子被轻轻推开，形成互动波纹 */
      dx = p.x - mouse.x; dy = p.y - mouse.y; d = Math.hypot(dx, dy);
      if (d < 150 && d > 0.01) { p.x += dx / d * 1.1; p.y += dy / d * 1.1; }
      p.x += p.vx; p.y += p.vy;
      if (p.x < -20) p.x = W + 20; if (p.x > W + 20) p.x = -20;
      if (p.y < -20) p.y = H + 20; if (p.y > H + 20) p.y = -20;
    }
    ctx.lineWidth = 1;
    for (i = 0; i < pts.length; i++) {
      p = pts[i];
      for (j = i + 1; j < pts.length; j++) {
        q = pts[j]; dx = p.x - q.x; dy = p.y - q.y;
        if (Math.abs(dx) > LINK || Math.abs(dy) > LINK) continue;
        d = Math.hypot(dx, dy);
        if (d < LINK) {
          ctx.strokeStyle = "rgba(167,139,250," + (0.20 * (1 - d / LINK)).toFixed(3) + ")";
          ctx.beginPath(); ctx.moveTo(p.x, p.y); ctx.lineTo(q.x, q.y); ctx.stroke();
        }
      }
      /* 粒子与鼠标连线，像航线汇聚到光标 */
      dx = p.x - mouse.x; dy = p.y - mouse.y; d = Math.hypot(dx, dy);
      if (d < 190) {
        ctx.strokeStyle = "rgba(255,138,101," + (0.45 * (1 - d / 190)).toFixed(3) + ")";
        ctx.beginPath(); ctx.moveTo(p.x, p.y); ctx.lineTo(mouse.x, mouse.y); ctx.stroke();
      }
      ctx.fillStyle = p.coral ? "rgba(255,138,101,.95)" : "rgba(196,181,253,.9)";
      ctx.beginPath(); ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2); ctx.fill();
    }
    raf = requestAnimationFrame(frame);
  }

  function start() { if (!running && !reduced) { running = true; frame(); } }
  function stop() { running = false; if (raf) cancelAnimationFrame(raf); }

  /* 登录页显示时才跑动画，隐藏后停掉省电 */
  new MutationObserver(function () {
    if (wrap.style.display !== "none" && wrap.offsetParent !== null || wrap.style.display === "flex" || wrap.style.display === "block") {
      resize(); start();
    } else stop();
  }).observe(wrap, { attributes: true, attributeFilter: ["style"] });
  window.addEventListener("resize", function () { if (running) resize(); });
  document.addEventListener("visibilitychange", function () { document.hidden ? stop() : start(); });

  wrap.addEventListener("pointermove", function (e) {
    var rect = wrap.getBoundingClientRect();
    mouse.x = e.clientX - rect.left; mouse.y = e.clientY - rect.top;
    if (glow) {
      glow.style.left = mouse.x + "px"; glow.style.top = mouse.y + "px"; glow.style.opacity = "1";
    }
    if (reduced) return;
    var nx = mouse.x / W - .5, ny = mouse.y / H - .5;
    if (brand) brand.style.transform = "translate(" + (nx * -14) + "px," + (ny * -10) + "px)";
    if (card) card.style.transform = "perspective(1100px) rotateY(" + (nx * 5) + "deg) rotateX(" + (ny * -5) + "deg)";
  });
  wrap.addEventListener("pointerleave", function () {
    mouse.x = -9999; mouse.y = -9999;
    if (glow) glow.style.opacity = "0";
    if (brand) brand.style.transform = "";
    if (card) card.style.transform = "";
  });

  /* 密码显隐 + 回车登录 + 登录失败抖动 */
  var pass = document.getElementById("lg-pass");
  var eye = document.getElementById("lg-eye");
  if (eye && pass) eye.addEventListener("click", function () {
    pass.type = pass.type === "password" ? "text" : "password";
    pass.focus();
  });
  ["lg-user", "lg-pass"].forEach(function (id) {
    var el = document.getElementById(id);
    if (el) el.addEventListener("keydown", function (e) { if (e.key === "Enter") doLogin(); });
  });
  var err = document.getElementById("login-err");
  if (err && card) new MutationObserver(function () {
    if (err.textContent) { card.classList.remove("shake"); void card.offsetWidth; card.classList.add("shake"); }
  }).observe(err, { childList: true, characterData: true, subtree: true });

  resize(); start();
})();
