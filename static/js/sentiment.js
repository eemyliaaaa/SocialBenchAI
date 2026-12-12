(() => {
    const workspace = document.getElementById("sentiment-analysis");
    if (!workspace) return;

    const liveStatus = workspace.querySelector("[data-sa-live]");
    workspace.querySelectorAll("[data-sa-submit]").forEach((form) => {
        const button = form.querySelector('button[type="submit"]');
        const label = button.querySelector("span");
        const idleLabel = label.textContent;
        form.addEventListener("submit", (event) => {
            if (form.getAttribute("aria-busy") === "true") {
                event.preventDefault();
                return;
            }
            form.setAttribute("aria-busy", "true");
            button.setAttribute("aria-busy", "true");
            label.textContent = form.dataset.busyLabel;
            liveStatus.textContent = label.textContent;
            if (form.dataset.busyLabel === "Analysing…") liveStatus.classList.remove("sr-only");
            button.disabled = true;
        });
        window.addEventListener("pageshow", () => {
            form.removeAttribute("aria-busy");
            button.removeAttribute("aria-busy");
            label.textContent = idleLabel;
            liveStatus.textContent = "";
            liveStatus.classList.add("sr-only");
            button.disabled = false;
        });
    });

    const dates = workspace.querySelector("[data-sa-date]");
    if (dates) {
        const start = dates.querySelector('[name="start"]');
        const end = dates.querySelector('[name="end"]');
        const updateDateLimits = () => {
            start.max = end.value;
            end.min = start.value;
        };
        dates.addEventListener("change", updateDateLimits);
        dates.closest("form").addEventListener("invalid", (event) => {
            if (dates.contains(event.target)) dates.open = true;
        }, true);
        updateDateLimits();
        document.addEventListener("click", (event) => {
            if (!dates.contains(event.target) && !event.target.closest("#sentiment-filters button")) dates.open = false;
        });
        dates.addEventListener("keydown", (event) => {
            if (event.key === "Escape" && dates.open) {
                dates.open = false;
                dates.querySelector("summary").focus();
            }
        });
    }

    if (typeof Chart === "undefined") {
        if (workspace.querySelector("canvas")) {
            liveStatus.classList.remove("sr-only");
            liveStatus.textContent = "Charts are unavailable. The data is available in the lists and tables.";
        }
        return;
    }

    const style = getComputedStyle(workspace);
    const sentiment = ["positive", "negative", "neutral"];
    const colours = sentiment.map((key) => style.getPropertyValue(`--sa-${key}`).trim());
    const names = ["Positive", "Negative", "Neutral"];
    const number = new Intl.NumberFormat();
    const formatShare = new Intl.NumberFormat(undefined, { style: "percent", minimumFractionDigits: 1, maximumFractionDigits: 1 });
    const pointLabel = (label, count, total) => `${label} · ${number.format(count)}${total ? ` (${formatShare.format(count / total)})` : ""}`;
    const frame = {
        responsive: true,
        maintainAspectRatio: false,
        animation: matchMedia("(prefers-reduced-motion: reduce)").matches ? false : { duration: 610, easing: "easeOutCubic" }
    };
    const xAxis = {
        grid: { display: false },
        border: { display: false },
        ticks: { color: style.getPropertyValue("--sa-muted").trim(), maxRotation: 0, padding: 5 }
    };
    const yAxis = {
        beginAtZero: true,
        border: { display: false },
        grid: { color: style.getPropertyValue("--sa-border").trim() },
        ticks: { precision: 0, maxTicksLimit: 6, color: xAxis.ticks.color, padding: 7 }
    };

    const donut = document.getElementById("sa-distribution");
    if (donut) {
        const summary = JSON.parse(donut.dataset.summary);
        const sentimentLinks = workspace.querySelectorAll("[data-sa-sentiment]");
        new Chart(donut, {
            type: "doughnut",
            data: {
                labels: names,
                datasets: [{
                    data: sentiment.map((key) => summary.counts[key]),
                    backgroundColor: colours,
                    borderColor: "#ffffff",
                    borderWidth: 3,
                    hoverOffset: 6,
                    borderRadius: 5,
                    spacing: 1
                }]
            },
            options: {
                ...frame,
                cutout: "75%",
                layout: { padding: 5 },
                onHover: (event, points) => { donut.style.cursor = points.length ? "pointer" : ""; },
                onClick: (event, points) => {
                    if (points.length) window.location.assign(sentimentLinks[points[0].index].href);
                },
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        callbacks: {
                            label: (point) => pointLabel(point.label, point.raw, summary.total)
                        }
                    }
                }
            }
        });
    }

    const trend = document.getElementById("sa-trend");
    if (trend) {
        const period = trend.dataset.period;
        const rows = JSON.parse(trend.dataset.points);
        const dayMs = 86400000;
        const month = period === "month";
        const dayNumber = (date) => Date.parse(date) / dayMs;
        const coordinates = rows.map((row) => dayNumber(row.date));
        const dateFormatter = new Intl.DateTimeFormat(undefined, {
            timeZone: "UTC",
            month: "short",
            ...(month ? { year: "numeric" } : { day: "numeric" })
        });
        const dateWithYear = new Intl.DateTimeFormat(undefined, {
            timeZone: "UTC", month: "short", day: "numeric", year: "numeric"
        });
        const start = coordinates[0];
        const end = coordinates.at(-1);
        const longRangeLabels = new Intl.DateTimeFormat(undefined, {
            timeZone: "UTC", month: "short", year: "2-digit"
        });
        const tickFormat = end - start >= 240 || month ? longRangeLabels : dateFormatter;
        const tickCount = Math.min(5, end - start + 1);
        const axisDates = tickCount === 1 ? [start] : Array.from(
            { length: tickCount },
            (_, index) => Math.round(start + index * (end - start) / (tickCount - 1))
        );
        const series = sentiment.map((key, index) => ({
            label: names[index],
            data: rows.map((row, point) => ({ x: coordinates[point], y: row[key] })),
            borderColor: colours[index],
            backgroundColor: colours[index] + "60",
            pointBackgroundColor: colours[index],
            fill: "stack",
            pointStyle: ["circle", "rectRot", "rectRounded"][index],
            borderDash: [[], [5, 3], [2, 2]][index],
            pointRadius: rows.length > 80 ? 2 : 3,
            pointHoverRadius: 5,
            borderWidth: 2,
            spanGaps: { day: 1, week: 7, month: 31 }[period]
        }));
        new Chart(trend, {
            type: "line",
            data: { datasets: series },
            options: {
                ...frame,
                interaction: { intersect: false, mode: "index" },
                scales: {
                    x: {
                        ...xAxis,
                        type: "linear",
                        min: start === end ? start - 1 : start,
                        max: start === end ? end + 1 : end,
                        afterBuildTicks: (scale) => {
                            scale.ticks = axisDates.map((value) => ({ value }));
                        },
                        ticks: {
                            ...xAxis.ticks,
                            autoSkip: true,
                            maxTicksLimit: 5,
                            callback: (value) => tickFormat.format(value * dayMs)
                        }
                    },
                    y: { ...yAxis, stacked: true }
                },
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        callbacks: {
                            title: (points) => {
                                const date = points[0].parsed.x * dayMs;
                                if (month) return dateFormatter.format(date);
                                return `${period === "week" ? "Week of " : ""}${dateWithYear.format(date)}`;
                            },
                            label: (point) => {
                                const row = rows[point.dataIndex];
                                return pointLabel(point.dataset.label, point.parsed.y,
                                    sentiment.reduce((total, key) => total + row[key], 0));
                            }
                        }
                    }
                }
            }
        });
    }

    const platform = document.getElementById("sa-platform");
    if (platform) {
        const rows = JSON.parse(platform.dataset.platforms);
        const links = new Map([...workspace.querySelectorAll(".sa-platform-links a")].map((link) => [link.dataset.platform, link.href]));
        new Chart(platform, {
            type: "bar",
            data: {
                labels: rows.map((row) => row.label),
                datasets: sentiment.map((key, index) => ({
                    label: names[index],
                    data: rows.map((row) => row.total ? row.counts[key] : null),
                    backgroundColor: colours[index],
                    borderRadius: 5,
                    maxBarThickness: 25
                }))
            },
            options: {
                ...frame,
                indexAxis: "y",
                scales: { x: yAxis, y: xAxis },
                interaction: { mode: "index", intersect: true },
                onHover: (event, points) => {
                    event.native.target.style.cursor = points.length ? "pointer" : "";
                },
                onClick: (event, points) => {
                    if (points.length) window.location.assign(links.get(rows[points[0].index].key));
                },
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        callbacks: {
                            label: (point) => pointLabel(point.dataset.label, point.parsed.x, rows[point.dataIndex].total)
                        }
                    }
                }
            }
        });
    }

    const histogram = document.getElementById("sa-length");
    if (histogram) {
        const bins = JSON.parse(histogram.dataset.bins);
        new Chart(histogram, {
            type: "bar",
            data: {
                labels: bins.map(bin => bin.label),
                datasets: [{ data: bins.map(bin => bin.count),
                    backgroundColor: style.getPropertyValue("--sa-indigo").trim(),
                    categoryPercentage: .96, barPercentage: 1 }]
            },
            options: {
                ...frame,
                scales: {
                    x: { ...xAxis, title: { display: true, text: "Characters per comment" } },
                    y: yAxis
                },
                plugins: { legend: { display: false }, tooltip: { callbacks: {
                    title: points => points[0].label + " characters",
                    label: point => number.format(point.raw) + " analysed comments"
                } } }
            }
        });
    }
})();
