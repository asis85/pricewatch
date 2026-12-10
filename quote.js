for (const form of document.querySelectorAll("[data-quote-form]")) {
  const screenshot = form.querySelector("[data-screenshot]");
  const status = form.querySelector("[data-screenshot-status]");
  const fileInput = screenshot.querySelector("input");
  screenshot.hidden = false;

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
