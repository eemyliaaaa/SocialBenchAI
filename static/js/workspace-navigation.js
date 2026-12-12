(() => {
    const sidebar = document.getElementById("workspaceSidebar");
    const form = sidebar.querySelector(".workspace-navigation-search");
    const input = document.getElementById("workspaceNavigationSearch");
    const primary = document.getElementById("workspacePrimaryNav");
    const clear = form.querySelector(".workspace-navigation-clear");
    const empty = sidebar.querySelector(".workspace-navigation-empty");
    const status = sidebar.querySelector("[data-navigation-status]");
    const destinations = [...sidebar.querySelectorAll("[data-navigation-item]")];

    function filterNavigation() {
        const query = input.value.trim().toLowerCase();
        const terms = query.split(/\s+/).filter(Boolean);
        const matches = destinations.filter(link => {
            const label = link.getAttribute("aria-label").toLowerCase();
            link.hidden = !terms.every(term => label.includes(term));
            return !link.hidden;
        });
        primary.hidden = !matches.some(link => primary.contains(link));
        clear.hidden = !input.value;
        empty.hidden = matches.length > 0;
        status.textContent = query ? `${matches.length} matching navigation ${matches.length === 1 ? "item" : "items"}.` : "";
        return matches;
    }

    function resetSearch() {
        input.value = "";
        filterNavigation();
    }

    form.hidden = false;
    input.addEventListener("input", filterNavigation);
    input.addEventListener("keydown", event => {
        if (event.key !== "Escape" || !input.value) return;
        event.preventDefault();
        event.stopPropagation();
        resetSearch();
    });
    clear.addEventListener("click", () => {
        resetSearch();
        input.focus();
    });
    form.addEventListener("submit", event => {
        event.preventDefault();
        if (input.value.trim()) filterNavigation()[0]?.click();
    });
    document.getElementById("workspaceCollapseButton").addEventListener("click", resetSearch);
    matchMedia("(min-width: 901px)").addEventListener("change", resetSearch);
})();
