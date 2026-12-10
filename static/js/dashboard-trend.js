(() => {
    const card = document.getElementById("sentiment-over-time");
    if (!card) return;

    const custom = card.querySelector(".sot-custom");
    const from = custom.querySelector('[name="sentiment_start"]');
    const through = custom.querySelector('[name="sentiment_end"]');
    const updateDateLimit = () => { through.min = from.value; };
    updateDateLimit();
    from.addEventListener("change", updateDateLimit);
    custom.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || !custom.open) return;
        custom.open = false;
        custom.querySelector("summary").focus();
    });
    document.addEventListener("click", (event) => {
        if (!custom.contains(event.target)) custom.open = false;
    });

    const canvas = document.getElementById("sentimentTrendChart");
    if (!canvas) return;
    if (typeof Chart === "undefined") {
        const message = document.createElement("p");
        message.className = "sot-empty";
        message.textContent = "The trend chart is unavailable. The analysed comment total appears above.";
        canvas.parentElement.replaceWith(message);
        return;
    }

    const dayMs = 86400000;
    const dayNumber = date => Date.parse(date) / dayMs;
    const rows = JSON.parse(canvas.dataset.points);
    const keys = ["positive", "negative", "neutral"];
    const labels = ["Positive", "Negative", "Neutral"];
    const style = getComputedStyle(card);
    const colours = keys.map(key => style.getPropertyValue(`--sot-${key}`).trim());
    const muted = style.getPropertyValue("--sot-muted").trim();
    const number = new Intl.NumberFormat();
    const share = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 1 });
    const longDate = new Intl.DateTimeFormat(undefined, {
        timeZone: "UTC", day: "numeric", month: "long", year: "numeric"
    });
    const start = dayNumber(canvas.dataset.start);
    const end = dayNumber(canvas.dataset.end);
    const period = canvas.dataset.period;
    const dateLabel = new Intl.DateTimeFormat(undefined, end - start > 90 || period === "month"
        ? { timeZone: "UTC", month: "short", year: "2-digit" }
        : { timeZone: "UTC", month: "short", day: "numeric" });

    function dateTicks(limit) {
        if (start === end) return [start];
        if (period === "month") {
            const day = new Date(start * dayMs);
            if (day.getUTCDate() !== 1) day.setUTCMonth(day.getUTCMonth() + 1, 1);
            const months = (new Date(end * dayMs).getUTCFullYear() - day.getUTCFullYear()) * 12
                + new Date(end * dayMs).getUTCMonth() - day.getUTCMonth() + 1;
            const step = Math.max(1, Math.ceil(months / limit));
            const ticks = [];
            for (; day.getTime() <= end * dayMs; day.setUTCMonth(day.getUTCMonth() + step)) {
                ticks.push(day.getTime() / dayMs);
            }
            if (ticks.length) return ticks;
        }
        const interval = period === "week" ? 7 : 1;
        const step = Math.max(interval, Math.ceil((end - start) / ((limit - 1) * interval)) * interval);
        const ticks = [];
        for (let day = start; day <= end; day += step) ticks.push(day);
        if (ticks.length === 1 || end - ticks.at(-1) >= step / 2) ticks.push(end);
        return ticks;
    }

    function gradient(colour) {
        let cached;
        let bounds;
        return ({ chart }) => {
            const area = chart.chartArea;
            if (!area) return colour + "00";
            const next = `${area.top}:${area.bottom}:${chart.currentDevicePixelRatio}`;
            if (next !== bounds) {
                bounds = next;
                cached = chart.ctx.createLinearGradient(0, area.top, 0, area.bottom);
                cached.addColorStop(0, colour + "30");
                cached.addColorStop(1, colour + "03");
            }
            return cached;
        };
    }

    const tooltip = card.querySelector(".sot-tooltip");
    const dateNode = tooltip.querySelector("[data-sot-tooltip-date]");
    const totalNode = tooltip.querySelector("[data-sot-tooltip-total]");
    const valueNodes = keys.map(key => tooltip.querySelector(`[data-sot-tooltip-value="${key}"]`));
    const live = card.querySelector("[data-sot-live]");
    const describe = row => keys.map(key => row[key]);
    const chart = new Chart(canvas, {
        type: "line",
        data: {
            datasets: keys.map((key, index) => ({
                label: labels[index],
                data: rows.map(row => ({ x: dayNumber(row.date), y: row[key] })),
                borderColor: colours[index],
                backgroundColor: gradient(colours[index]),
                borderWidth: 2.25,
                cubicInterpolationMode: "monotone",
                pointRadius: rows.length === 1 ? 3.5 : 2,
                pointHoverRadius: 4.5,
                pointBackgroundColor: colours[index],
                pointHoverBackgroundColor: colours[index],
                pointHoverBorderColor: "#fff",
                pointHoverBorderWidth: 1.5,
                pointStyle: "circle",
                fill: "origin",
                spanGaps: 1
            }))
        },
        options: {
            responsive: true, maintainAspectRatio: false, animation: false,
            normalized: true, parsing: false,
            interaction: { mode: "index", axis: "x", intersect: false },
            layout: { padding: { left: 2, right: 5, top: 4 } },
            scales: {
                x: {
                    type: "linear", min: start - (start === end ? 1 : 0), max: end + (start === end ? 1 : 0),
                    grid: { display: false }, border: { display: false },
                    afterBuildTicks: (axis) => {
                        axis.ticks = dateTicks(axis.chart.width < 360 ? 4 : 6).map(value => ({ value }));
                    },
                    ticks: { autoSkip: true, maxRotation: 0, color: muted, padding: 6,
                        font: { size: 11 }, callback: value => dateLabel.format(value * dayMs) }
                },
                y: {
                    beginAtZero: true, suggestedMax: 1,
                    title: { display: true, text: "Comments", color: muted, font: { size: 11 } },
                    border: { display: false },
                    grid: { color: style.getPropertyValue("--sot-border").trim(), drawTicks: false },
                    ticks: { precision: 0, maxTicksLimit: 5, color: muted, padding: 5, font: { size: 11 } }
                }
            },
            plugins: {
                legend: { display: false },
                tooltip: {
                    enabled: false,
                    external({ tooltip: state }) {
                        const point = state.dataPoints?.[0];
                        tooltip.hidden = !state.opacity || !point;
                        if (tooltip.hidden) return;
                        const row = rows[point.dataIndex];
                        const counts = describe(row);
                        const total = counts.reduce((sum, count) => sum + count, 0);
                        dateNode.textContent = longDate.format(dayNumber(row.date) * dayMs);
                        valueNodes.forEach((node, index) => {
                            const count = counts[index];
                            node.textContent = `${number.format(count)} (${share.format(count / total)})`;
                        });
                        totalNode.textContent = number.format(total);
                        const width = tooltip.offsetWidth;
                        const height = tooltip.offsetHeight;
                        const plot = canvas.parentElement;
                        const left = state.caretX + width + 10 <= plot.clientWidth
                            ? state.caretX + 10 : state.caretX - width - 10;
                        tooltip.style.left = `${Math.max(0, Math.min(left, plot.clientWidth - width))}px`;
                        tooltip.style.top = `${Math.max(0, Math.min(state.caretY - 12, plot.clientHeight - height))}px`;
                    }
                }
            }
        }
    });

    let keyboardIndex = 0;
    function inspectDate(index) {
        keyboardIndex = Math.min(rows.length - 1, Math.max(0, index));
        const active = keys.map((_, datasetIndex) => ({ datasetIndex, index: keyboardIndex }));
        const point = chart.getDatasetMeta(0).data[keyboardIndex];
        chart.setActiveElements(active);
        chart.tooltip.setActiveElements(active, { x: point.x, y: point.y });
        chart.update("none");
        const row = rows[keyboardIndex];
        live.textContent = `${dateNode.textContent}. ${labels.map((label, idx) =>
            `${label} ${number.format(row[keys[idx]])}`).join(", ")}. Total analysed ${totalNode.textContent}.`;
    }
    canvas.addEventListener("focus", () => inspectDate(keyboardIndex));
    canvas.addEventListener("keydown", (event) => {
        const target = { ArrowLeft: keyboardIndex - 1, ArrowRight: keyboardIndex + 1, Home: 0, End: rows.length - 1 }[event.key];
        if (target === undefined) return;
        event.preventDefault();
        inspectDate(target);
    });
    canvas.addEventListener("blur", () => {
        chart.setActiveElements([]);
        chart.tooltip.setActiveElements([], { x: 0, y: 0 });
        chart.update("none");
        live.textContent = "";
    });
})();
