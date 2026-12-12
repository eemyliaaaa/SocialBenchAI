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

    function showSample(button) {
        const platform = button.dataset.platform;
        const sample = samples[platform];
        const brandPoints = points(sample.brand);

        for (const control of buttons) {
            control.setAttribute("aria-pressed", String(control === button));
        }
        caption.textContent = `${platform} sample · Last 7 days`;
        brand.setAttribute("points", brandPoints.join(" "));
        competitor.setAttribute("points", points(sample.competitor).join(" "));
        area.setAttribute("d", `M${brandPoints.join("L")}V100H0Z`);
        bars.forEach((bar, index) => bar.style.setProperty("--benchmark-value", `${sample.ranking[index]}%`));
        board.style.setProperty("--preview-positive-share", `${sample.sentiment[0]}%`);
        board.style.setProperty("--preview-neutral-end", `${sample.sentiment[1]}%`);
    }

    for (const button of buttons) {
        button.addEventListener("click", () => showSample(button));
    }
    controls.hidden = false;
})();
