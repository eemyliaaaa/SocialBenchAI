(() => {
    const workspace = document.querySelector(".settings-workspace");
    if (!workspace) return;

    const navigation = workspace.querySelector(".settings-navigation");
    const announcement = workspace.querySelector("[data-settings-live]");
    let panel = workspace.querySelector("#settings-panel");
    let activeRequest;

    // Keep the same section URLs and history on narrow screens.
    const picker = document.createElement("select");
    picker.className = "settings-picker";
    picker.setAttribute("aria-label", "Settings section");
    navigation.querySelectorAll("[data-settings-link]").forEach((link) => {
        picker.add(new Option(link.title, link.href));
    });
    picker.addEventListener("change", () => openSection(picker.value, true));
    navigation.append(picker);

    function showChanges(form) {
        const changedSelect = [...form.querySelectorAll("select")].some((select) =>
            [...select.options].some((option) => option.selected !== option.defaultSelected)
        );
        const changedSwitch = [...form.querySelectorAll("input[type=checkbox]")].some((checkbox) =>
            checkbox.checked !== checkbox.defaultChecked
        );
        const dirty = changedSelect || changedSwitch;
        form.querySelector("[data-settings-dirty]").hidden = !dirty;
        form.querySelector("[data-settings-discard]").hidden = !dirty;
    }

    function revealCurrentSection() {
        const current = navigation.querySelector("[aria-current]");
        if (current) picker.value = current.href;
    }

    async function openSection(url, updateHistory) {
        activeRequest?.abort();
        const controller = new AbortController();
        activeRequest = controller;
        panel.setAttribute("aria-busy", "true");

        try {
            const response = await fetch(url, {
                headers: { "X-SocialBench-Partial": "settings" },
                signal: controller.signal,
            });
            if (!response.ok || response.headers.get("X-SocialBench-Panel") !== "settings") {
                window.location.assign(response.redirected ? response.url : url);
                return;
            }
            const markup = new DOMParser().parseFromString(await response.text(), "text/html");
            if (controller.signal.aborted) return;
            const incoming = markup.querySelector("#settings-panel");
            if (!incoming) {
                window.location.assign(url);
                return;
            }

            panel.replaceWith(incoming);
            panel = incoming;
            navigation.querySelectorAll("[data-settings-link]").forEach((link) => {
                if (link.dataset.settingsLink === panel.dataset.settingsSection) {
                    link.setAttribute("aria-current", "page");
                    announcement.textContent = link.textContent.trim();
                } else {
                    link.removeAttribute("aria-current");
                }
            });
            if (updateHistory && url !== window.location.href) history.pushState(null, "", url);
            revealCurrentSection();
            document.dispatchEvent(new CustomEvent("socialbench:settings-panel", { detail: panel }));
            panel.focus({ preventScroll: true });
        } catch (error) {
            if (error.name !== "AbortError") window.location.assign(url);
        } finally {
            if (activeRequest === controller) {
                panel.removeAttribute("aria-busy");
                activeRequest = undefined;
            }
        }
    }

    workspace.addEventListener("click", (event) => {
        const link = event.target.closest("a[data-settings-link]");
        if (!link || event.defaultPrevented || event.button !== 0 ||
            event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        if (link.dataset.settingsLink !== panel.dataset.settingsSection || activeRequest) {
            openSection(link.href, true);
        }
    });
    workspace.addEventListener("submit", (event) => {
        if (event.target.matches("[data-settings-reset]") &&
            !window.confirm("Reset your appearance, notification and analysis preferences?")) {
            event.preventDefault();
        }
    });
    workspace.addEventListener("change", (event) => {
        const form = event.target.closest("[data-settings-preferences]");
        if (form) showChanges(form);
    });
    workspace.addEventListener("reset", (event) => {
        const form = event.target;
        if (form.matches("[data-settings-preferences]")) setTimeout(() => showChanges(form), 0);
    });
    window.addEventListener("popstate", () => openSection(window.location.href, false));
    revealCurrentSection();
})();
