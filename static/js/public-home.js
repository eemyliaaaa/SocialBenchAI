(() => {
    if (!("IntersectionObserver" in window)) return;
    const motion = matchMedia("(prefers-reduced-motion: no-preference)");
    const elements = document.querySelectorAll(
        "[data-home-reveal], .public-feature-card, .public-workflow li, .showcase-kpis, .showcase-tile"
    );

    function countDemoTotals(row) {
        const totals = row.querySelectorAll("[data-demo-total]");
        const numbers = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
        let start;
        function tick(now) {
            start ??= now;
            const progress = motion.matches ? Math.min(1, (now - start) / 800) : 1;
            const eased = 1 - (1 - progress) ** 3;
            for (const total of totals) {
                total.textContent = numbers.format(Number(total.dataset.demoTotal) * eased);
            }
            if (progress < 1) requestAnimationFrame(tick);
        }
        requestAnimationFrame(tick);
    }

    const observer = new IntersectionObserver((entries) => {
        for (const entry of entries) {
            if (!entry.isIntersecting) continue;
            entry.target.classList.add("home-revealed");
            if (motion.matches && entry.target.matches(".showcase-kpis")) {
                countDemoTotals(entry.target);
            }
            observer.unobserve(entry.target);
        }
    }, { rootMargin: "0px 0px -36px 0px" });
    for (const element of elements) observer.observe(element);
})();
