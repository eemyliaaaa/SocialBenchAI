(() => {
    const workspace = document.querySelector(".benchmark-workspace");
    if (!workspace) return;

    const form = workspace.querySelector(".bm-filters");
    // First-use pages show data entry instead of comparison filters and charts.
    if (!form) return;
    const submit = form.querySelector('button[type="submit"]');
    const idleLabel = submit.textContent;
    form.addEventListener("submit", (event) => {
        if (submit.disabled) {
            event.preventDefault();
            return;
        }
        form.setAttribute("aria-busy", "true");
        submit.setAttribute("aria-busy", "true");
        submit.textContent = "Applying…";
        submit.disabled = true;
    });
    window.addEventListener("pageshow", () => {
        form.removeAttribute("aria-busy");
        submit.removeAttribute("aria-busy");
        submit.textContent = idleLabel;
        submit.disabled = false;
    });

    const style = getComputedStyle(workspace);
    const palette = ["blue", "purple", "pink", "sky"].map(key => style.getPropertyValue(`--bm-${key}`).trim());
    const colour = index => palette[index] || `hsl(${Math.round((index * 137.508) % 360)} 55% 43%)`;
    workspace.querySelectorAll("[data-business-color]").forEach(dot => {
        dot.style.setProperty("--bm-series", colour(Number(dot.dataset.businessColor)));
    });

    const source = document.getElementById("benchmark-chart-data");
    if (!source) return;
    const { businesses, platforms, platformKeys, metrics } = JSON.parse(source.textContent);
    const number = new Intl.NumberFormat();
    const grid = { color: style.getPropertyValue("--bm-border").trim() };
    const tickColour = style.getPropertyValue("--bm-muted").trim();
    const compact = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });
    const numberAxis = {
        beginAtZero: true, grid, border: { display: false },
        ticks: { color: tickColour, maxTicksLimit: 5, precision: 0, callback: value => compact.format(value) }
    };
    const categoryAxis = { grid: { display: false }, border: { display: false }, ticks: { color: tickColour, maxRotation: 0 } };

    function series(metric, platformChart) {
        if (platformChart) return businesses.map(business => ({
            label: business.label,
            backgroundColor: colour(business.color),
            data: platformKeys.map(key => business.platforms[key].values[metric]),
            borderRadius: 5, maxBarThickness: 29
        }));
        return [{
            data: businesses.map(business => business.values[metric]),
            backgroundColor: businesses.map(business => colour(business.color)),
            borderRadius: 5, maxBarThickness: 29
        }];
    }

    workspace.querySelectorAll("[data-bm-chart-panel]").forEach(panel => {
        const canvas = panel.querySelector("canvas");
        if (!canvas) return;
        const select = panel.querySelector("[data-bm-metric]");
        if (typeof Chart === "undefined") {
            panel.querySelector(".bm-chart-tools").hidden = true;
            const unavailable = document.createElement("p");
            unavailable.className = "bm-empty";
            unavailable.textContent = "Chart unavailable. See the comparison table and data coverage below.";
            canvas.parentElement.replaceWith(unavailable);
            return;
        }
        const platformChart = panel.dataset.bmChartPanel === "platform";
        const valueAxis = platformChart ? "y" : "x";
        if (!platformChart) canvas.parentElement.style.setProperty("--bm-chart-height", `${businesses.length * 36 + 38}px`);
        const labels = platformChart ? platforms : businesses.map(business => business.label);
        const chart = new Chart(canvas, {
            type: "bar",
            data: { labels, datasets: series(select.value, platformChart) },
            options: {
                animation: matchMedia("(prefers-reduced-motion: reduce)").matches ? false : { duration: 630, easing: "easeOutCubic" },
                responsive: true, maintainAspectRatio: false,
                indexAxis: platformChart ? "x" : "y",
                layout: { padding: { left: 5, right: 5 } },
                scales: {
                    [valueAxis]: { ...numberAxis, title: { display: true, text: metrics[select.value], color: tickColour } },
                    [platformChart ? "x" : "y"]: {
                        ...categoryAxis,
                        ticks: { ...categoryAxis.ticks, callback(index) {
                            const label = this.getLabelForValue(index);
                            if (platformChart || label.length <= 21) return label;
                            const lines = label.match(/.{1,21}(?:\s|$)|.{1,21}/g).map(line => line.trim());
                            return lines.length > 2 ? [lines[0], lines[1] + "…"] : lines;
                        } }
                    }
                },
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        callbacks: { label(point) {
                            const row = platformChart ? businesses[point.datasetIndex].platforms[platformKeys[point.dataIndex]]
                                : businesses[point.dataIndex];
                            const metric = select.value;
                            const coverage = row.coverage[metric];
                            const measured = coverage === undefined ? "" : ` · recorded on ${number.format(coverage)}/${number.format(row.records)} records`;
                            const prefix = platformChart ? `${point.dataset.label} · ` : "";
                            return `${prefix}${metrics[metric]}: ${number.format(point.parsed[valueAxis])}${measured}`;
                        } }
                    }
                }
            }
        });
        select.addEventListener("change", () => {
            chart.data.datasets = series(select.value, platformChart);
            chart.options.scales[valueAxis].title.text = metrics[select.value];
            chart.update();
        });
    });
})();
