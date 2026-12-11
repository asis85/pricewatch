for (const link of document.querySelectorAll("[data-show-price-check]")) {
  link.addEventListener("click", (event) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const quote = link.closest("article")?.querySelector("[data-quote-form]");
    const dialog = quote?.querySelector("[data-capture-dialog]");
    if (!dialog?.showModal) return;
    event.preventDefault();
    quote.closest("details").open = true;
    if (!dialog.open) dialog.showModal();
  });
}

for (const link of document.querySelectorAll("[data-start-price-check]")) {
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
      throw new Error("Select the NCL tab or window, or enter the total manually.");
    }
    video.srcObject = stream;
    await Promise.race([
      video.play(),
      new Promise((_, reject) => {
        timeout = setTimeout(() => reject(new Error("No snapshot was available. Enter the total manually.")), 5000);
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
  const status = form.querySelector("[data-screenshot-status]");

  const dialog = form.querySelector("[data-capture-dialog]");
  const captureStatus = dialog.querySelector("[data-capture-status]");
  const preview = dialog.querySelector("[data-snapshot-preview]");
  const image = preview.querySelector("img");
  const capture = dialog.querySelector("[data-capture-quote]");
  const review = form.querySelector("[data-quote-review]");
  let snapshot;
  let reading = false;

  function setStatus(message) {
    (dialog.open ? captureStatus : status).textContent = message;
  }

  function discardSnapshot() {
    if (image.hasAttribute("src")) URL.revokeObjectURL(image.src);
    image.removeAttribute("src");
    preview.hidden = true;
    snapshot = null;
  }

  dialog.querySelector("[data-close-capture]").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    discardSnapshot();
    captureStatus.textContent = "";
  });
  if (!navigator.mediaDevices?.getDisplayMedia) {
    capture.disabled = true;
    dialog.querySelector("[data-capture-unavailable]").hidden = false;
  }

  capture.addEventListener("click", async () => {
    discardSnapshot();
    capture.disabled = true;
    setStatus("In Safari, choose Allow to Share Window, then click Share This Window on the NCL booking.");
    try {
      const png = await captureFrame();
      if (!dialog.open) return;
      snapshot = png;
      image.src = URL.createObjectURL(snapshot);
      preview.hidden = false;
      setStatus("Snapshot ready. Review it before clicking Read total.");
    } catch (error) {
      if (!dialog.open) return;
      setStatus(error instanceof DOMException
        ? "Screen sharing was unavailable or canceled. Close this popup to enter the exact total."
        : error.message);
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
    setStatus("Snapshot discarded.");
  });
  form.elements.total.addEventListener("input", () => { review.hidden = true; });
  form.elements.result.addEventListener("change", () => { review.hidden = true; });

  async function readScreenshot(file) {
    if (!file || reading) return;
    if (file.type !== "image/png" || file.size > 5 * 1024 * 1024) {
      setStatus("Choose a PNG screenshot up to 5 MB.");
      return;
    }
    reading = true;
    setStatus("Reading the screenshot…");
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
        setStatus(message);
        return;
      }
      if (!/^\d{1,8}\.\d{2}$/.test(message)) {
        setStatus("Could not read a usable total. You can enter the exact amount in the quote form.");
        return;
      }
      form.elements.result.value = "total";
      form.elements.total.value = message;
      form.elements.confirmed.checked = false;
      if (dialog.open) dialog.close();
      status.textContent = "";
      review.querySelector("[data-suggested-total]").textContent = new Intl.NumberFormat(undefined, {
        style: "currency", currency: form.querySelector("[data-quote-currency]").dataset.quoteCurrency,
        currencyDisplay: "code",
      }).format(Number(message));
      review.hidden = false;
      form.elements.total.focus();
    } catch {
      setStatus("Screenshot reading was interrupted. Try again or type the total.");
    } finally {
      reading = false;
    }
  }
}
