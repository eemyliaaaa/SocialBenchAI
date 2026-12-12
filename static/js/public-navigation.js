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

    if (header.hasAttribute("data-public-home")) {
        const links = header.querySelectorAll("[data-public-section]");
        function updateCurrentSection() {
            const anchor = location.hash.slice(1) || "home";
            const current = document.getElementById(anchor)?.dataset.publicNavParent || anchor;
            for (const link of links) {
                if (link.dataset.publicSection === current) {
                    link.setAttribute("aria-current", current === "home" ? "page" : "location");
                } else {
                    link.removeAttribute("aria-current");
                }
            }
        }
        updateCurrentSection();
        addEventListener("hashchange", updateCurrentSection);
    }
})();
