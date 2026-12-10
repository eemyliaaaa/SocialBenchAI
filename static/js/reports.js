(() => {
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
            form.setAttribute("aria-busy", "true");
            buttonLabel.textContent = "Generating…";
            status.textContent = "Generating report…";
        });
        window.addEventListener("pageshow", () => {
            submitting = false;
            submit.disabled = false;
            form.removeAttribute("aria-busy");
            buttonLabel.textContent = idleLabel;
            status.textContent = "";
            sync();
            refreshSummary();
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
