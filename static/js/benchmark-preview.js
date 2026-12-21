(() => {
    const board = document.querySelector("[data-benchmark-preview]");
    if (!board) return;

    const samples = {
        Instagram: { brand: [82, 66, 73, 37, 48, 25, 13], competitor: [89, 77, 81, 58, 63, 46, 40], ranking: [82, 64, 46], sentiment: [61, 84] },
        TikTok: { brand: [85, 62, 76, 46, 22, 41, 18], competitor: [92, 80, 85, 65, 50, 58, 38], ranking: [89, 67, 37], sentiment: [53, 81] },
        Facebook: { brand: [79, 72, 60, 63, 42, 33, 24], competitor: [87, 80, 71, 73, 58, 53, 43], ranking: [73, 59, 51], sentiment: [66, 88] }
    };
    const controls = board.querySelector(".benchmark-platforms");
    const buttons = [...controls.querySelectorAll("[data-platform]")];
    const caption = board.querySelector("[data-benchmark-platform]");
    const brand = board.querySelector('[data-benchmark-line="brand"]');
    const competitor = board.querySelector('[data-benchmark-line="competitor"]');
    const area = board.querySelector("[data-benchmark-area]");
    const bars = board.querySelectorAll("[data-benchmark-bar]");
    const points = values => values.map((y, index) => `${index * 70},${y}`);
    const motion = matchMedia("(prefers-reduced-motion: no-preference)");
    let displayed = samples.Instagram;
    let frame;

    function render(sample) {
        displayed = sample;
        const brandPoints = points(sample.brand);
        brand.setAttribute("points", brandPoints.join(" "));
        competitor.setAttribute("points", points(sample.competitor).join(" "));
        area.setAttribute("d", `M${brandPoints.join("L")}V100H0Z`);
        bars.forEach((bar, index) => bar.style.setProperty("--benchmark-value", `${sample.ranking[index]}%`));
        board.style.setProperty("--preview-positive-share", `${sample.sentiment[0]}%`);
        board.style.setProperty("--preview-neutral-end", `${sample.sentiment[1]}%`);
    }

    function showSample(button) {
        if (button.getAttribute("aria-pressed") === "true") return;
        const platform = button.dataset.platform;
        const target = samples[platform];
        for (const control of buttons) {
            control.setAttribute("aria-pressed", String(control === button));
        }
        caption.textContent = `${platform} sample · Last 7 days`;

        // A second click continues from the shape currently on screen.
        cancelAnimationFrame(frame);
        if (!motion.matches) return render(target);
        const start = displayed;
        let firstFrame;
        function update(now) {
            firstFrame ??= now;
            const progress = (now - firstFrame) / 360;
            if (progress >= 1 || !motion.matches) return render(target);
            const eased = 1 - (1 - progress) ** 3;
            const next = {};
            for (const key of Object.keys(target)) {
                next[key] = start[key].map((value, i) => value + (target[key][i] - value) * eased);
            }
            render(next);
            frame = requestAnimationFrame(update);
        }
        frame = requestAnimationFrame(update);
    }

    for (const button of buttons) {
        button.addEventListener("click", () => showSample(button));
    }
    controls.hidden = false;

    if (board.dataset.autoplay !== 'true' || !("IntersectionObserver" in window)) return;
    let visible = false;
    let playing = motion.matches;
    let timer;
    let hovered = false;

    function schedulePreview() {
        clearTimeout(timer);
        if (!playing || !visible || document.hidden || hovered || board.contains(document.activeElement)) return;
        timer = setTimeout(() => {
            const current = buttons.findIndex(button => button.getAttribute("aria-pressed") === "true");
            showSample(buttons[(current + 1) % buttons.length]);
            schedulePreview();
        }, 5000);
    }

    function setPlaying(enabled) {
        playing = enabled;
        caption.setAttribute("aria-live", enabled ? "off" : "polite");
        schedulePreview();
    }

    // Keep the preview still while the visitor is reading or using its controls.
    board.addEventListener('pointerenter', event => {
        if (event.pointerType === 'touch') return;
        hovered = true;
        schedulePreview();
    });
    board.addEventListener('pointerleave', () => { hovered = false; schedulePreview(); });
    board.addEventListener('focusin', schedulePreview);
    board.addEventListener('focusout', () => requestAnimationFrame(schedulePreview));
    controls.addEventListener('click', schedulePreview);
    document.addEventListener("visibilitychange", schedulePreview);
    motion.addEventListener("change", () => setPlaying(motion.matches));
    setPlaying(playing);
    new IntersectionObserver(([entry]) => {
        visible = entry.intersectionRatio >= .4;
        schedulePreview();
    }, { threshold: .4 }).observe(board);
})();
