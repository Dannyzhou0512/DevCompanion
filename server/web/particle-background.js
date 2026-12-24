(function () {
  "use strict";

  const canvas = document.getElementById("particle-background");
  if (!canvas || window.getComputedStyle(canvas).position !== "fixed") return;
  const context = canvas.getContext("2d");
  if (!context) return;
  canvas.hidden = false;

  const motion = window.matchMedia("(prefers-reduced-motion: no-preference)");
  const reach = 260;
  let points = [];
  let pointer = null;
  let frame = 0;
  let width = 0;
  let height = 0;
  let linkDistance = 0;

  function line(x, y, endX, endY, opacity) {
    context.globalAlpha = opacity;
    context.beginPath();
    context.moveTo(x, y);
    context.lineTo(endX, endY);
    context.stroke();
  }

  function draw(timestamp) {
    frame = 0;
    context.clearRect(0, 0, width, height);
    let moving = false;
    let nearPointer = false;
    const time = timestamp / 1000;

    for (const point of points) {
      let targetX = point.baseX;
      let targetY = point.baseY;
      point.influence = 0;
      if (pointer) {
        const distance = Math.hypot(pointer.x - point.baseX, pointer.y - point.baseY);
        const influence = Math.max(0, 1 - distance / reach);
        point.influence = influence;
        nearPointer ||= influence > 0;
        // Keep nearby particles drifting while the cursor is held still.
        const drift = 34 * influence;
        const pull = 0.56 * influence;
        targetX += (pointer.x - point.baseX) * pull + Math.sin(time * 2.8 + point.phase) * drift;
        targetY += (pointer.y - point.baseY) * pull + Math.cos(time * 2.2 + point.phase) * drift;
      }
      if (Math.hypot(targetX - point.x, targetY - point.y) > 0.25) {
        point.x += (targetX - point.x) * 0.18;
        point.y += (targetY - point.y) * 0.18;
        moving = true;
      } else {
        point.x = targetX;
        point.y = targetY;
      }
    }

    for (const [index, point] of points.entries()) {
      for (let next = index + 1; next < points.length; next += 1) {
        const other = points[next];
        const distance = Math.hypot(point.x - other.x, point.y - other.y);
        if (distance < linkDistance) {
          const opacity = 0.23 + 0.34 * Math.max(point.influence, other.influence);
          line(point.x, point.y, other.x, other.y, opacity * (1 - distance / linkDistance));
        }
      }
      if (pointer) {
        const distance = Math.hypot(pointer.x - point.x, pointer.y - point.y);
        if (distance < 125) {
          line(point.x, point.y, pointer.x, pointer.y, 0.23 * (1 - distance / 125));
        }
      }
      context.globalAlpha = 0.33 + 0.32 * point.influence;
      context.beginPath();
      context.arc(point.x, point.y, 1.6, 0, Math.PI * 2);
      context.fill();
    }
    if (nearPointer || moving) scheduleDraw();
  }

  function scheduleDraw() {
    if (!frame) frame = window.requestAnimationFrame(draw);
  }

  function resize() {
    width = canvas.clientWidth;
    height = canvas.clientHeight;
    const scale = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
    context.setTransform(scale, 0, 0, scale, 0, 0);
    context.strokeStyle = "#46857c";
    context.fillStyle = "#377b72";

    const columns = Math.min(15, Math.max(3, Math.ceil(width / 145)));
    const rows = Math.min(9, Math.max(3, Math.ceil(height / 128)));
    linkDistance = Math.max(width / columns, height / rows) * 1.4;
    points = [];
    for (let row = 0; row < rows; row += 1) {
      for (let column = 0; column < columns; column += 1) {
        const x = (column + 0.5 + 0.35 * Math.sin(row * 3 + column * 5)) * width / columns;
        const y = (row + 0.5 + 0.35 * Math.cos(row * 5 + column * 3)) * height / rows;
        points.push({ x, y, baseX: x, baseY: y, phase: row * 2.4 + column * 1.7, influence: 0 });
      }
    }
    scheduleDraw();
  }

  function resetPointer() {
    if (!pointer) return;
    pointer = null;
    scheduleDraw();
  }

  window.addEventListener("pointermove", (event) => {
    if (event.pointerType === "touch") {
      resetPointer();
      return;
    }
    if (!motion.matches) return;
    pointer = { x: event.clientX, y: event.clientY };
    scheduleDraw();
  }, { passive: true });
  document.documentElement.addEventListener("pointerleave", resetPointer);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) resetPointer();
  });
  window.addEventListener("blur", resetPointer);
  window.addEventListener("resize", resize);
  motion.addEventListener("change", () => {
    if (motion.matches) return;
    pointer = null;
    for (const point of points) {
      point.x = point.baseX;
      point.y = point.baseY;
    }
    scheduleDraw();
  });
  resize();
})();
