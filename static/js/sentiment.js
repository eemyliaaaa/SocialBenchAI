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

    const style = getComputedStyle(workspace);
    const sentiment = ["positive", "negative", "neutral"];
    const colours = sentiment.map((key) => style.getPropertyValue(`--sa-${key}`).trim());
    const names = ["Positive", "Negative", "Neutral"];
    const number = new Intl.NumberFormat();
    const formatShare = new Intl.NumberFormat(undefined, { style: "percent", minimumFractionDigits: 1, maximumFractionDigits: 1 });
    const pointLabel = (label, count, total) => `${label} · ${number.format(count)}${total ? ` (${formatShare.format(count / total)})` : ""}`;
    const trend = document.getElementById("sa-trend");
    if (trend) {
        const panel = trend.closest(".sa-trend-panel");
        const tools = panel.querySelector(".sa-trend-tools");
        const earlier = tools.querySelector("[data-earlier]");
        const later = tools.querySelector("[data-later]");
        const range = tools.querySelector("[data-trend-range]");
        const period = trend.dataset.period;
        const month = period === "month";
        const fullDate = new Intl.DateTimeFormat("en-GB", {
            timeZone: "UTC", year: "numeric", month: "short", ...(!month && { day: "numeric" })
        });
        const shortDate = new Intl.DateTimeFormat("en-GB", {
            timeZone: "UTC", month: "short", day: "numeric"
        });
        const rows = JSON.parse(trend.dataset.points).map(row => {
            const date = new Date(row.date);
            const step = month ? date.getUTCFullYear() * 12 + date.getUTCMonth()
                : Math.floor(date.getTime() / (86400000 * (period === "week" ? 7 : 1)));
            return { ...row, date, step, total: sentiment.reduce((sum, key) => sum + row[key], 0) };
        });
        const pageSize = 6;
        const peak = rows.reduce((max, row) => Math.max(max, row.positive, row.negative), 1);
        const countMax = Math.ceil(peak / 4) * 4;
        const body = trend.querySelector(".sa-balance-rows");
        const template = trend.querySelector("template");
        const tip = trend.querySelector(".sa-balance-tip");
        let end = rows.length;
        let percentage = new URLSearchParams(location.search).get("measure") !== "count";

        function hideDetails() {
            tip.hidden = true;
        }

        function addPeriod(row, maximum) {
            const button = template.content.firstElementChild.cloneNode(true);
            const date = (period === "week" ? "Week of " : "") + fullDate.format(row.date);
            const time = button.querySelector("time");
            time.dateTime = row.date.toISOString().slice(0, 10);
            time.textContent = month ? fullDate.format(row.date) : shortDate.format(row.date);
            const details = sentiment.map((key, i) => {
                button.querySelector(`.sa-balance-${key}`).textContent = percentage
                    ? formatShare.format(row[key] / row.total) : number.format(row[key]);
                return pointLabel(names[i], row[key], row.total);
            });
            const gap = Math.abs(row.positive - row.negative);
            const difference = percentage
                ? (100 * gap / row.total).toFixed(1) + " percentage points"
                : number.format(gap);
            const summary = gap ? "Difference · " + difference : "Positive and negative are equal";
            const heading = date + " · " + number.format(row.total) + " total";
            button.setAttribute("aria-label", [heading, ...details, summary].join(". "));

            const track = button.querySelector(".sb-plot-track");
            const position = value => 100 * value / (percentage ? row.total : maximum);
            const positive = position(row.positive);
            const negative = position(row.negative);
            track.style.setProperty("--positive", positive + "%");
            track.style.setProperty("--negative", negative + "%");
            track.style.setProperty("--left", Math.min(positive, negative) + "%");
            track.style.setProperty("--right", Math.max(positive, negative) + "%");
            track.classList.toggle("is-tied", gap === 0);

            function showDetails() {
                tip.replaceChildren();
                [heading, ...details, summary].forEach((text, i) => {
                    const line = document.createElement(i ? "span" : "strong");
                    if (i > 0 && i <= sentiment.length) line.className = "sa-" + sentiment[i - 1];
                    line.textContent = text;
                    tip.append(line);
                });
                tip.hidden = false;
                const above = button.offsetTop - tip.offsetHeight - 4;
                tip.style.top = (button.getBoundingClientRect().top > tip.offsetHeight + 100
                    ? above : button.offsetTop + button.offsetHeight + 4) + "px";
            }
            button.addEventListener("mouseenter", showDetails);
            button.addEventListener("mouseleave", hideDetails);
            button.addEventListener("focus", showDetails);
            button.addEventListener("click", showDetails);
            button.addEventListener("blur", hideDetails);
            button.addEventListener("keydown", event => {
                if (event.key === "Escape") hideDetails();
            });
            body.append(button);
        }

        function drawBreakdown() {
            hideDetails();
            body.replaceChildren();
            const start = Math.max(0, end - pageSize);
            const visible = rows.slice(start, end);
            tools.hidden = trend.hidden = false;
            earlier.hidden = later.hidden = rows.length <= pageSize;
            earlier.disabled = start === 0;
            later.disabled = end === rows.length;
            range.textContent = fullDate.formatRange(visible[0].date, visible.at(-1).date);
            const measure = percentage ? "percentage" : "count";
            tools.querySelectorAll("[data-measure]").forEach(button => {
                button.setAttribute("aria-pressed", String(button.dataset.measure === measure));
            });
            panel.querySelectorAll(".sa-trend-heading a").forEach(link => {
                const url = new URL(link.href);
                if (percentage) url.searchParams.delete("measure");
                else url.searchParams.set("measure", "count");
                link.href = url;
            });

            // The same scale applies to every page. Neutral values have a separate column.
            const maximum = percentage ? 100 : countMax;
            const ticks = [0, 1, 2, 3, 4].map(i => {
                const tick = document.createElement("span");
                tick.textContent = number.format(maximum * i / 4) + (percentage ? "%" : "");
                return tick;
            });
            trend.querySelector(".sa-balance-axis").replaceChildren(...ticks);
            visible.forEach((row, i) => {
                const previous = rows[start + i - 1];
                const missing = previous ? row.step - previous.step - 1 : 0;
                if (missing > 0) {
                    const marker = document.createElement("div");
                    marker.className = "sa-balance-gap";
                    marker.textContent = missing + " " + period + (missing === 1 ? "" : "s") + " without data";
                    body.append(marker);
                }
                addPeriod(row, maximum);
            });
        }
        earlier.addEventListener("click", () => { end -= pageSize; drawBreakdown(); });
        later.addEventListener("click", () => { end += pageSize; drawBreakdown(); });
        tools.querySelectorAll("[data-measure]").forEach(button => {
            button.addEventListener("click", () => {
                percentage = button.dataset.measure === "percentage";
                drawBreakdown();
            });
        });
        drawBreakdown();
    }

    if (typeof Chart === "undefined") {
        if (workspace.querySelector("canvas")) {
            liveStatus.classList.remove("sr-only");
            liveStatus.textContent = "Charts are unavailable. The data is available in the lists and tables.";
        }
        return;
    }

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
