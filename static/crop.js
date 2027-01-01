"use strict";

(() => {
  const input = document.querySelector('input[name="photo"]');
  const dialog = document.querySelector("#crop");
  if (!input || !dialog.showModal || !window.DataTransfer) return;

  const canvas = dialog.querySelector("canvas");
  const context = canvas.getContext("2d");
  const zoom = dialog.querySelector("#zoom");
  const error = dialog.querySelector("[role=alert]");
  const apply = dialog.querySelector("#apply-photo");
  const picker = input.cloneNode();
  picker.removeAttribute("id");
  picker.removeAttribute("name");
  const preview = new Image();
  preview.className = "pet-photo";
  preview.alt = "Выбранный кадр";
  preview.hidden = true;
  input.after(preview);

  const diameter = canvas.width * 0.75;
  const center = canvas.width / 2;
  let accepted = input.files;
  let image;
  let x = 0;
  let y = 0;
  let drag;
  let revision = 0;

  function side() {
    return Math.min(image.width, image.height) / Number(zoom.value);
  }

  function draw() {
    if (!image) return;
    const size = side();
    const half = size / 2;
    x = Math.max(half, Math.min(image.width - half, x));
    y = Math.max(half, Math.min(image.height - half, y));
    context.clearRect(0, 0, canvas.width, canvas.height);
    const scale = diameter / size;
    context.fillStyle = "#555";
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.drawImage(image, center - x * scale, center - y * scale,
      image.width * scale, image.height * scale);

    context.beginPath();
    context.rect(0, 0, canvas.width, canvas.height);
    context.moveTo(center + diameter / 2, center);
    context.arc(center, center, diameter / 2, 0, Math.PI * 2);
    context.fillStyle = "rgba(90, 90, 90, 0.65)";
    context.fill("evenodd");
    context.strokeStyle = "white";
    context.lineWidth = 3;
    context.stroke();
  }

  async function select(file) {
    if (!file) return;
    const current = ++revision;
    image = null;
    drag = null;
    context.clearRect(0, 0, canvas.width, canvas.height);
    if (!dialog.open) dialog.showModal();
    apply.disabled = true;
    error.textContent = "";
    const url = URL.createObjectURL(file);
    try {
      if (file.size > 10 * 1024 * 1024 || !/\.(jpe?g|png|webp)$/i.test(file.name)) {
        throw new Error("Выберите JPG, PNG или WebP до 10 МБ.");
      }
      const next = new Image();
      next.src = url;
      await next.decode();
      if (current !== revision) return;
      if (next.width * next.height > 50000000) throw new Error("Допустимо до 50 мегапикселей.");
      image = next;
      x = image.width / 2;
      y = image.height / 2;
      zoom.value = "1";
      draw();
      canvas.focus();
    } catch (reason) {
      if (current === revision) {
        error.textContent = reason instanceof DOMException ? "Не удалось открыть фото." : reason.message;
      }
    } finally {
      URL.revokeObjectURL(url);
      if (current === revision) apply.disabled = !image;
    }
  }

  input.addEventListener("change", () => {
    const file = input.files[0];
    input.files = accepted;
    select(file);
  });
  document.querySelector("#replace-photo").onclick = () => picker.click();
  picker.onchange = () => {
    select(picker.files[0]);
    picker.value = "";
  };
  zoom.oninput = draw;
  canvas.addEventListener("wheel", event => {
    if (!image || !event.deltaY || event.ctrlKey) return;
    event.preventDefault();
    const delta = event.deltaMode === WheelEvent.DOM_DELTA_PIXEL
      ? event.deltaY : event.deltaY * 32;
    const steps = Math.max(1, Math.min(20, Math.round(Math.abs(delta) / 5)));
    if (delta < 0) zoom.stepUp(steps);
    else zoom.stepDown(steps);
    draw();
  }, { passive: false });
  canvas.onpointerdown = event => {
    if (!image || !event.isPrimary) return;
    canvas.setPointerCapture(event.pointerId);
    drag = { x: event.clientX, y: event.clientY };
  };
  canvas.onlostpointercapture = () => { drag = null; };
  canvas.onpointermove = event => {
    if (!drag || !canvas.hasPointerCapture(event.pointerId)) return;
    const ratio = side() * canvas.width / (diameter * canvas.getBoundingClientRect().width);
    x -= (event.clientX - drag.x) * ratio;
    y -= (event.clientY - drag.y) * ratio;
    drag = { x: event.clientX, y: event.clientY };
    draw();
  };
  canvas.onkeydown = event => {
    const directions = { ArrowLeft: [1, 0], ArrowRight: [-1, 0], ArrowUp: [0, 1], ArrowDown: [0, -1] };
    const direction = directions[event.key];
    if (!image || !direction) return;
    event.preventDefault();
    x += direction[0] * side() / 40;
    y += direction[1] * side() / 40;
    draw();
  };
  document.querySelector("#cancel-photo").onclick = () => dialog.close();
  dialog.onclose = () => {
    revision++;
    image = null;
    drag = null;
    context.clearRect(0, 0, canvas.width, canvas.height);
  };
  apply.onclick = () => {
    if (!image || apply.disabled) return;
    const current = ++revision;
    apply.disabled = true;
    // Export directly from the source so the overlay stays in the editor.
    const output = document.createElement("canvas");
    output.width = output.height = 640;
    const size = side();
    output.getContext("2d").drawImage(image, x - size / 2, y - size / 2,
      size, size, 0, 0, output.width, output.height);
    output.toBlob(blob => {
      if (current !== revision || !dialog.open) return;
      if (!blob) {
        error.textContent = "Не удалось подготовить фото. Попробуйте ещё раз.";
        apply.disabled = false;
        return;
      }
      const files = new DataTransfer();
      files.items.add(new File([blob], "photo.png", { type: blob.type }));
      input.files = files.files;
      accepted = input.files;
      if (preview.src) URL.revokeObjectURL(preview.src);
      preview.src = URL.createObjectURL(blob);
      preview.hidden = false;
      dialog.close();
    }, "image/png");
  };
})();
