(() => {
    const header = document.querySelector("[data-public-nav]");
    if (!header) return;

    const toggle = header.querySelector(".public-menu-toggle");
    const navigation = header.querySelector(".public-menu");
    const mobile = matchMedia("(max-width: 800px)");

    function setExpanded(expanded) {
        toggle.setAttribute("aria-expanded", String(expanded));
        header.toggleAttribute("data-menu-open", expanded);
    }

    header.setAttribute("data-nav-ready", "");
    toggle.hidden = false;
    toggle.addEventListener("click", () => setExpanded(!header.hasAttribute("data-menu-open")));
    navigation.addEventListener("click", (event) => {
        if (event.target.closest("a")) setExpanded(false);
    });
    mobile.addEventListener("change", () => setExpanded(false));
    document.addEventListener("click", (event) => {
        if (!header.contains(event.target)) setExpanded(false);
    });
    document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && header.hasAttribute("data-menu-open")) {
            setExpanded(false);
            toggle.focus();
        }
    });

    if (!header.hasAttribute("data-public-home")) return;
    const sections = [...header.querySelectorAll("[data-public-section]")].map(link => ({
        link,
        section: document.getElementById(link.dataset.publicSection)
    }));
    let active;
    let pending = false;
    function updateCurrentSection() {
        pending = false;
        const marker = header.offsetHeight + Math.min(innerHeight * .17, 125);
        const atEnd = scrollY > 0 && scrollY + innerHeight >= document.documentElement.scrollHeight - 2;
        let current = sections[0];
        for (const item of sections) {
            if (atEnd || item.section.getBoundingClientRect().top <= marker) current = item;
        }
        if (current === active) return;
        for (const { link } of sections) link.removeAttribute("aria-current");
        current.link.setAttribute("aria-current", current === sections[0] ? "page" : "location");
        active = current;
    }
    function scheduleUpdate() {
        if (pending) return;
        pending = true;
        requestAnimationFrame(updateCurrentSection);
    }
    updateCurrentSection();
    addEventListener("scroll", scheduleUpdate, { passive: true });
    addEventListener("resize", scheduleUpdate);
    addEventListener("pageshow", scheduleUpdate);
})();
