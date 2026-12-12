(() => {
    if (!("IntersectionObserver" in window)) return;
    const elements = document.querySelectorAll("[data-home-reveal]");
    const observer = new IntersectionObserver((entries) => {
        for (const entry of entries) {
            if (!entry.isIntersecting) continue;
            entry.target.classList.add("home-revealed");
            observer.unobserve(entry.target);
        }
    }, { threshold: 0.08 });
    for (const element of elements) observer.observe(element);
})();
