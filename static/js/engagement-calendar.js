(() => {
    const calendar = document.getElementById("engagementCalendar");
    if (!calendar) return;

    const rows = JSON.parse(calendar.dataset.values);
    const byDate = new Map(rows.map(row => [row.date, row]));
    const peak = rows.reduce((maximum, row) => Math.max(maximum, row.interactions ?? 0), 0);
    const metricNames = ["likes", "comments", "shares"];
    const isPartial = row => row.interactions !== null && metricNames.some(key => row.coverage[key] !== row.posts);
    const monthIndex = value => Number(value.slice(0, 4)) * 12 + Number(value.slice(5, 7)) - 1;
    const startMonth = monthIndex(calendar.dataset.start || rows[0].date);
    const endMonth = monthIndex(calendar.dataset.end || rows.at(-1).date);
    let month = monthIndex(rows.at(-1).date);

    const monthLabel = calendar.querySelector("[data-calendar-month]");
    const monthSummary = calendar.querySelector("[data-calendar-summary]");
    const controls = calendar.querySelectorAll("[data-month-step]");
    const plot = calendar.querySelector(".engagement-calendar-plot");
    const days = document.getElementById("engagementCalendarDays");
    const tooltip = document.getElementById("engagementCalendarTooltip");
    const tooltipDate = tooltip.querySelector("[data-calendar-date]");
    const tooltipValues = tooltip.querySelectorAll("[data-calendar-metric]");
    const dateOptions = { timeZone: "UTC", calendar: "gregory", month: "long", year: "numeric" };
    const monthFormat = new Intl.DateTimeFormat(undefined, dateOptions);
    const dateFormat = new Intl.DateTimeFormat(undefined, { ...dateOptions, weekday: "long", day: "numeric" });
    const number = new Intl.NumberFormat();
    let activeCell = null;
    let pinnedCell = null;
    let hoverDismissed = false;

    function calendarDate(month, day) {
        const value = new Date(0);
        value.setUTCFullYear(Math.floor(month / 12), month % 12, day);
        return value;
    }

    function positionTooltip() {
        const cell = activeCell.getBoundingClientRect();
        const frame = plot.getBoundingClientRect();
        const left = cell.left - frame.left + (cell.width - tooltip.offsetWidth) / 2;
        const roomBelow = Math.min(frame.bottom, window.innerHeight - 4) - cell.bottom;
        const roomAbove = cell.top - Math.max(frame.top, 4);
        const top = roomBelow >= tooltip.offsetHeight || roomBelow >= roomAbove ? cell.bottom : cell.top - tooltip.offsetHeight;
        tooltip.style.left = `${Math.max(0, Math.min(left, plot.clientWidth - tooltip.offsetWidth))}px`;
        tooltip.style.top = `${top - frame.top}px`;
    }

    function hideTooltip() {
        activeCell?.removeAttribute("aria-describedby");
        activeCell = null;
        tooltip.hidden = true;
    }

    function showTooltip(cell) {
        activeCell?.removeAttribute("aria-describedby");
        activeCell = cell;
        const row = byDate.get(cell.dataset.date);
        tooltipDate.textContent = cell.getAttribute("aria-label");
        for (const output of tooltipValues) {
            const key = output.dataset.calendarMetric;
            const value = row[key];
            output.textContent = value === null ? "Not available" : number.format(value);
            const partial = key === "interactions" ? isPartial(row) : row.coverage[key] < row.posts;
            if (value !== null && key !== "posts" && partial) {
                const detail = document.createElement("small");
                detail.textContent = key === "interactions" ? "Partial total" : `${row.coverage[key]} of ${row.posts} posts`;
                output.append(detail);
            }
        }
        tooltip.hidden = false;
        cell.setAttribute("aria-describedby", tooltip.id);
        positionTooltip();
    }

    function dismissUnlessFocused(event) {
        if (event.pointerType !== "mouse" || pinnedCell || document.activeElement === activeCell) return;
        if (!tooltip.contains(event.relatedTarget) && !activeCell?.contains(event.relatedTarget)) hideTooltip();
    }

    function renderMonth() {
        pinnedCell = null;
        hideTooltip();
        const first = calendarDate(month, 1);
        const offset = (first.getUTCDay() + 6) % 7;
        const lastDay = calendarDate(month + 1, 0).getUTCDate();
        let posts = 0;
        let recorded = false;
        const fragment = document.createDocumentFragment();
        for (let day = 1; day <= lastDay; day += 1) {
            const date = calendarDate(month, day);
            const iso = date.toISOString().slice(0, 10);
            const row = byDate.get(iso);
            const cell = document.createElement(row ? "button" : "span");
            cell.className = "engagement-day";
            cell.textContent = day;
            if (day === 1) cell.style.gridColumnStart = offset + 1;
            if (row) {
                posts += row.posts;
                recorded ||= row.interactions !== null;
                cell.type = "button";
                cell.dataset.date = iso;
                cell.dataset.level = row.interactions === null ? "unknown" : row.interactions === 0 ? "zero"
                    : Math.ceil(row.interactions * 5 / peak);
                cell.toggleAttribute("data-partial", isPartial(row));
                cell.setAttribute("aria-label", dateFormat.format(date));
                cell.addEventListener("pointerenter", event => {
                    if (event.pointerType === "mouse" && !pinnedCell && !hoverDismissed) showTooltip(cell);
                });
                cell.addEventListener("pointerleave", dismissUnlessFocused);
                cell.addEventListener("focus", () => {
                    pinnedCell = null;
                    showTooltip(cell);
                });
                cell.addEventListener("blur", () => {
                    pinnedCell = null;
                    if (activeCell === cell) hideTooltip();
                });
                cell.addEventListener("click", () => {
                    pinnedCell = pinnedCell === cell ? null : cell;
                    if (pinnedCell) showTooltip(cell);
                    else hideTooltip();
                });
            } else {
                const outside = calendar.dataset.start && (iso < calendar.dataset.start || iso > calendar.dataset.end);
                if (outside) cell.dataset.level = "out-of-range";
                cell.setAttribute("aria-hidden", "true");
            }
            fragment.append(cell);
        }
        days.replaceChildren(fragment);
        monthLabel.textContent = monthFormat.format(first);
        monthSummary.textContent = posts === 0 ? "No posts this month" : `${number.format(posts)} published ${posts === 1 ? "post" : "posts"}`;
        if (posts && !recorded) monthSummary.textContent += " · Interactions unavailable";
        for (const button of controls) {
            button.setAttribute("aria-disabled", String(button.dataset.monthStep === "-1" ? month === startMonth : month === endMonth));
        }
    }

    for (const button of controls) {
        button.addEventListener("click", () => {
            if (button.getAttribute("aria-disabled") === "true") return;
            month += Number(button.dataset.monthStep);
            renderMonth();
        });
    }
    tooltip.addEventListener("pointerleave", dismissUnlessFocused);
    plot.addEventListener("pointermove", event => {
        if (!hoverDismissed || event.pointerType !== "mouse" || !(event.movementX || event.movementY)) return;
        hoverDismissed = false;
        const cell = event.target.closest("button.engagement-day");
        if (cell && !pinnedCell) showTooltip(cell);
    });
    document.addEventListener("pointerdown", event => {
        if (activeCell && !activeCell.contains(event.target) && !tooltip.contains(event.target)) {
            pinnedCell = null;
            hideTooltip();
        }
    });
    document.addEventListener("keydown", event => {
        if (event.key === "Escape" && activeCell) {
            pinnedCell = null;
            // Lifting the tooltip can expose a cell beneath a stationary pointer.
            hoverDismissed = true;
            hideTooltip();
        }
    });
    window.addEventListener("resize", () => { if (activeCell) positionTooltip(); });

    calendar.querySelector("[data-calendar-partial]").hidden = !rows.some(isPartial);
    renderMonth();
    calendar.hidden = false;
})();
