(() => {
    window.addEventListener("pageshow", (event) => {
        if (event.persisted && document.body.classList.contains("report-print-page")) {
            window.location.reload();
        }
    });
    const form = document.getElementById("report-config");
    if (form) {
        const range = form.elements.range;
        const platform = form.elements.platform;
        const competitorMode = form.elements.competitor_mode;
        const competitorGroup = form.querySelector("[data-report-competitors]");
        const choices = form.querySelector("[data-report-choices]");
        const dates = form.querySelectorAll("[data-report-date]");
        const submit = form.querySelector("button[type='submit']");
        const status = form.querySelector("[data-report-status]");
        const summary = document.getElementById("report-summary");
        const buttonLabel = submit.querySelector("span");
        const idleLabel = buttonLabel.textContent;
        let submitting = false;
        function sync() {
            const benchmark = form.querySelector("input[name='report_type']:checked").value === "benchmark";
            const custom = range.value === "custom";
            competitorGroup.hidden = !benchmark;
            competitorGroup.disabled = !benchmark;
            choices.hidden = competitorMode.value !== "selected";
            choices.querySelectorAll("input").forEach((input) => { input.disabled = choices.hidden; });
            const website = platform.querySelector("option[value='website']");
            if (website) {
                website.disabled = benchmark;
                if (benchmark && platform.value === "website") platform.value = "";
            }
            dates.forEach((label) => {
                label.hidden = !custom;
                const input = label.querySelector("input");
                input.disabled = !custom;
                input.required = custom;
            });
        }
        sync();
        const formState = () => new URLSearchParams(new FormData(form)).toString();
        const generatedState = summary ? formState() : null;
        function refreshSummary() {
            if (!summary) return;
            summary.hidden = formState() !== generatedState;
            status.textContent = summary.hidden ? "Generate a report to apply your changes." : "";
        }
        form.addEventListener("change", () => {
            sync();
            refreshSummary();
        });
        form.addEventListener("submit", (event) => {
            if (submitting) {
                event.preventDefault();
                return;
            }
            submitting = true;
            submit.disabled = true;
            submit.setAttribute("aria-busy", "true");
            form.setAttribute("aria-busy", "true");
            buttonLabel.textContent = "Generating…";
            status.textContent = "Generating report…";
        });
        window.addEventListener("pageshow", () => {
            submitting = false;
            submit.disabled = false;
            submit.removeAttribute("aria-busy");
            form.removeAttribute("aria-busy");
            buttonLabel.textContent = idleLabel;
            status.textContent = "";
            sync();
            refreshSummary();
        });
    }

    const downloadStatus = document.querySelector("[data-report-download-status]");
    const downloadIllustration = document.querySelector("[data-report-export-illustration]");
    if (downloadStatus && "download" in HTMLAnchorElement.prototype && window.fetch) {
        document.querySelectorAll("[data-report-download]").forEach(link => {
            link.addEventListener("click", async event => {
                if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                event.preventDefault();
                if (link.hasAttribute("aria-busy")) return;
                const format = link.dataset.reportDownload;
                const controller = new AbortController();
                const deadline = setTimeout(() => controller.abort(), 90000);
                link.setAttribute("aria-busy", "true");
                link.setAttribute("aria-disabled", "true");
                delete downloadStatus.dataset.tone;
                downloadStatus.textContent = `Preparing ${format}…`;
                try {
                    const response = await fetch(link.href, { signal: controller.signal });
                    const disposition = response.headers.get("Content-Disposition");
                    if (!response.ok || !disposition || !/^attachment\b/i.test(disposition)) throw new Error();
                    const filename = /filename="?([^";]+)/i.exec(disposition)?.[1]?.trim() || `SocialBenchAI.${format.toLowerCase()}`;
                    const URLToSave = URL.createObjectURL(await response.blob());
                    const download = document.createElement("a");
                    download.href = URLToSave;
                    download.download = filename;
                    document.body.append(download);
                    download.click();
                    download.remove();
                    setTimeout(() => URL.revokeObjectURL(URLToSave), 15000);
                    downloadStatus.dataset.tone = "success";
                    const message = `${format} download started.`;
                    if (downloadIllustration) downloadStatus.replaceChildren(downloadIllustration.content.cloneNode(true), message);
                    else downloadStatus.textContent = message;
                } catch (_) {
                    downloadStatus.dataset.tone = "error";
                    downloadStatus.textContent = `The ${format} could not be prepared. Select the download again to retry.`;
                } finally {
                    clearTimeout(deadline);
                    link.removeAttribute("aria-busy");
                    link.removeAttribute("aria-disabled");
                }
            });
        });
    }

    const print = document.querySelector("[data-print-report]");
    if (print) {
        print.addEventListener("click", () => window.print());
        if (print.hasAttribute("data-auto-print")) {
            window.addEventListener("load", () => window.print(), { once: true });
        }
    }
})();
