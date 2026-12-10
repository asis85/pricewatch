for (const link of document.querySelectorAll("[data-ncl-window]")) {
  link.addEventListener("click", (event) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    window.open(link.href, "_blank", "popup,width=1100,height=850,noopener,noreferrer");
  });
}

async function captureFrame() {
  const stream = await navigator.mediaDevices.getDisplayMedia({
    video: { displaySurface: "window" },
    audio: false,
    monitorTypeSurfaces: "exclude",
    selfBrowserSurface: "exclude",
  });
  const video = document.createElement("video");
  video.muted = true;
  video.playsInline = true;
  let timeout;
  try {
    const surface = stream.getVideoTracks()[0]?.getSettings().displaySurface;
    if (surface !== "window" && surface !== "browser") {
      throw new Error("Select the NCL tab or window, or paste a cropped screenshot.");
    }
    video.srcObject = stream;
    await Promise.race([
      video.play(),
      new Promise((_, reject) => {
        timeout = setTimeout(() => reject(new Error("No snapshot was available. Try pasting a PNG.")), 5000);
      }),
    ]);
    const canvas = document.createElement("canvas");
    const scale = Math.min(1, 2400 / Math.max(video.videoWidth, video.videoHeight));
    canvas.width = Math.round(video.videoWidth * scale);
    canvas.height = Math.round(video.videoHeight * scale);
    if (!canvas.width || !canvas.height) throw new Error("No screenshot was available.");
    canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
    return await new Promise((resolve, reject) => {
      canvas.toBlob((png) => png ? resolve(png) : reject(new Error("Could not create the screenshot.")), "image/png");
    });
  } finally {
    clearTimeout(timeout);
    stream.getTracks().forEach((track) => track.stop());
    video.srcObject = null;
  }
}

for (const form of document.querySelectorAll("[data-quote-form]")) {
  const screenshot = form.querySelector("[data-screenshot]");
  const status = form.querySelector("[data-screenshot-status]");
  const fileInput = screenshot.querySelector("input");
  screenshot.hidden = false;

  if (navigator.mediaDevices?.getDisplayMedia) {
    const tools = screenshot.querySelector("[data-snapshot-tools]");
    const preview = tools.querySelector("[data-snapshot-preview]");
    const image = preview.querySelector("img");
    const capture = tools.querySelector("[data-capture-quote]");
    let snapshot;
    tools.hidden = false;

    function discardSnapshot() {
      if (image.hasAttribute("src")) URL.revokeObjectURL(image.src);
      image.removeAttribute("src");
      preview.hidden = true;
      snapshot = null;
    }

    capture.addEventListener("click", async () => {
      discardSnapshot();
      capture.disabled = true;
      status.textContent = "Select the NCL tab or window in your browser’s sharing picker.";
      try {
        snapshot = await captureFrame();
        image.src = URL.createObjectURL(snapshot);
        preview.hidden = false;
        status.textContent = "Snapshot ready. Review it before clicking Read total.";
      } catch (error) {
        status.textContent = error instanceof DOMException
          ? "Screen sharing was unavailable or canceled. Paste or choose a PNG below."
          : error.message;
      } finally {
        capture.disabled = false;
      }
    });

    preview.querySelector("[data-read-snapshot]").addEventListener("click", async () => {
      const png = snapshot;
      discardSnapshot();
      await readScreenshot(png);
    });
    preview.querySelector("[data-discard-snapshot]").addEventListener("click", () => {
      discardSnapshot();
      status.textContent = "Snapshot discarded.";
    });
  }

  async function readScreenshot(file) {
    if (!file || screenshot.dataset.busy) return;
    if (file.type !== "image/png" || file.size > 5 * 1024 * 1024) {
      status.textContent = "Choose a PNG screenshot up to 5 MB.";
      return;
    }
    screenshot.dataset.busy = "1";
    status.textContent = "Reading the screenshot…";
    try {
      const response = await fetch("/quote-image", {
        method: "POST",
        headers: {
          "Content-Type": "image/png",
          "X-Pricewatch-CSRF": form.elements.csrf.value,
          "X-Pricewatch-Watch": form.elements.watch.value,
        },
        body: file,
        cache: "no-store",
      });
      const message = await response.text();
      if (!response.ok) {
        status.textContent = message;
        return;
      }
      if (!/^\d{1,8}\.\d{2}$/.test(message)) {
        status.textContent = "Could not read a usable total. Enter the total below.";
        return;
      }
      form.elements.result.value = "total";
      form.elements.total.value = message;
      form.elements.confirmed.checked = false;
      status.textContent = "Suggested total filled in. Verify the amount and currency against NCL before saving.";
      form.elements.total.focus();
    } catch {
      status.textContent = "Screenshot reading was interrupted. Try again or type the total.";
    } finally {
      delete screenshot.dataset.busy;
      fileInput.value = "";
    }
  }

  screenshot.addEventListener("paste", (event) => {
    const item = Array.from(event.clipboardData?.items ?? []).find((entry) => entry.type === "image/png");
    if (!item) return;
    event.preventDefault();
    readScreenshot(item.getAsFile());
  });
  fileInput.addEventListener("change", () => readScreenshot(fileInput.files[0]));
}
