(() => {
    const motion = matchMedia("(prefers-reduced-motion: no-preference)");
    const dashboardMetrics = [...document.querySelectorAll("[data-kpi]")];
    const user = document.documentElement.dataset.sidebarUser;

    if (dashboardMetrics.length) {
        const storageKey = `socialbench-kpis:${user}`;
        let previous = {};
        try { previous = JSON.parse(sessionStorage.getItem(storageKey)) || {}; } catch (_) {}
        const values = Object.fromEntries(dashboardMetrics.map(node => [node.dataset.kpi, Number(node.dataset.value)]));
        try { sessionStorage.setItem(storageKey, JSON.stringify(values)); } catch (_) {}

        if (motion.matches) {
            const format = new Intl.NumberFormat("en-US");
            const counters = dashboardMetrics.flatMap(card => {
                const key = card.dataset.kpi;
                const node = card.querySelector("strong");
                const end = values[key];
                const start = Number.isFinite(previous[key]) ? previous[key] : 0;
                if (!Number.isFinite(end) || end === start) return [];
                const display = card.dataset.format === "percent"
                    ? value => value.toFixed(1) + "%"
                    : value => format.format(Math.round(value));

                const accessible = document.createElement("span");
                accessible.className = "sr-only";
                accessible.textContent = node.textContent;
                const visual = document.createElement("span");
                visual.setAttribute("aria-hidden", "true");
                visual.textContent = display(start);
                node.replaceChildren(accessible, visual);
                return [{ visual, start, end, display }];
            });
            if (counters.length) {
                const time = performance.now();
                function frame(now) {
                    const progress = motion.matches ? Math.min(1, (now - time) / 610) : 1;
                    const eased = 1 - (1 - progress) ** 3;
                    for (const { visual, start, end, display } of counters) {
                        visual.textContent = display(start + (end - start) * eased);
                    }
                    if (progress < 1) requestAnimationFrame(frame);
                }
                requestAnimationFrame(frame);
            }
        }
    }

    const sidebar = document.querySelector(".workspace-sidebar");
    if (sidebar) {
        const shell = sidebar.closest(".workspace-shell");
        const desktop = matchMedia("(min-width: 901px)");
        const tip = document.createElement("span");
        tip.className = "sidebar-tip";
        tip.hidden = true;
        tip.setAttribute("aria-hidden", "true");
        document.body.append(tip);

        function hideTip() { tip.hidden = true; }
        function showTip(event) {
            const link = event.target.closest("[data-sidebar-tip]");
            if (!link || !desktop.matches || !shell.hasAttribute("data-sidebar-compact")) return;
            const box = link.getBoundingClientRect();
            tip.style.left = `${box.right + 12}px`;
            tip.style.top = `${box.top + box.height / 2}px`;
            tip.textContent = link.dataset.sidebarTip;
            tip.hidden = false;
        }
        sidebar.addEventListener("pointerover", showTip);
        sidebar.addEventListener("pointerleave", hideTip);
        sidebar.addEventListener("pointerout", event => {
            const link = event.target.closest("[data-sidebar-tip]");
            if (link && !link.contains(event.relatedTarget)) hideTip();
        });
        sidebar.addEventListener("focusin", showTip);
        sidebar.addEventListener("focusout", hideTip);
        sidebar.addEventListener("scroll", hideTip);
        sidebar.addEventListener("click", hideTip);
        sidebar.addEventListener("keydown", event => {
            if (event.key === "Escape") hideTip();
        });
        desktop.addEventListener("change", hideTip);
    }

    if (sidebar && motion.matches && "IntersectionObserver" in window) {
        const visibility = new IntersectionObserver(entries => {
            for (const entry of entries) {
                if (!entry.isIntersecting) continue;
                entry.target.setAttribute("data-in-view", "");
                visibility.unobserve(entry.target);
            }
        });
        for (const element of document.querySelectorAll(".sb-plot-list, .overview-insight-grid, .workspace-panel-icon")) {
            visibility.observe(element);
        }
    }

    const recordFilters = document.querySelector(".workspace-record-filters");
    // Native form submission stays intact; feedback only reflects a real submit.
    const workbenchForms = [...document.querySelectorAll('.st-workbench form')];
    workbenchForms.forEach(form => form.addEventListener('submit', () => {
        form.setAttribute('aria-busy', 'true');
        const button = form.querySelector('button[type="submit"]');
        if (button) {
            button.disabled = true;
            button.dataset.motionSubmitting = '';
        }
    }));
    window.addEventListener('pageshow', () => workbenchForms.forEach(form => {
        form.removeAttribute('aria-busy');
        const button = form.querySelector('[data-motion-submitting]');
        if (button) { button.disabled = false; delete button.dataset.motionSubmitting; }
    }));
    recordFilters?.addEventListener("submit", () => recordFilters.setAttribute("aria-busy", "true"));
    window.addEventListener("pageshow", () => recordFilters?.removeAttribute("aria-busy"));
    document.addEventListener("socialbench:settings-panel", event => {
        event.detail.setAttribute("data-section-enter", "");
    });

    if (motion.matches && typeof Chart !== "undefined" && document.querySelector("[data-motion-chart]")) {
        const frames = new WeakMap();
        Chart.register({
            id: "chartLoadingState",
            beforeInit(chart) {
                const frame = chart.canvas.closest("[data-motion-chart]");
                if (!frame) return;
                frames.set(chart, frame);
                frame.setAttribute("data-chart-loading", "");
            },
            afterDraw(chart) {
                frames.get(chart)?.removeAttribute("data-chart-loading");
                frames.delete(chart);
            }
        });
    }
})();
