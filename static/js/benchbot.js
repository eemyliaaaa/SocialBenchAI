(() => {
    const widget = document.querySelector("[data-benchbot]");
    if (!widget) return;
    const dialog = widget.querySelector(".benchbot-chat");
    if (!dialog.showModal) return;

    const launchers = [...document.querySelectorAll("[data-benchbot-open]")];
    const form = dialog.querySelector(".benchbot-form");
    const input = form.elements.message;
    const thread = dialog.querySelector(".benchbot-thread");
    const log = dialog.querySelector(".benchbot-log");
    const suggestions = dialog.querySelector(".benchbot-suggestions");
    const questionButtons = [...suggestions.querySelectorAll("button")];
    const typing = dialog.querySelector(".benchbot-typing");
    const send = form.querySelector("button");
    const viewport = window.visualViewport;
    const footer = document.querySelector(".public-footer");
    const preview = document.querySelector(".public-hero .benchmark-board");
    const phone = matchMedia("(max-width: 600px)");
    let waiting = false;
    let activeLauncher;
    let positionFrame;
    let footerLift = 0;

    function updateLauncherPosition() {
        if (!footer || positionFrame) return;
        positionFrame = requestAnimationFrame(() => {
            positionFrame = undefined;
            const lift = Math.max(0, Math.ceil(window.innerHeight - footer.getBoundingClientRect().top));
            // Keep the preview's controls and comparison bars clear on phones.
            const bounds = phone.matches && preview ? preview.getBoundingClientRect() : null;
            const dock = bounds && bounds.top < innerHeight - 6 && bounds.bottom > innerHeight - 90;
            widget.toggleAttribute("data-docked", Boolean(dock));
            if (lift !== footerLift) {
                footerLift = lift;
                widget.style.setProperty("--benchbot-footer-lift", `${lift}px`);
            }
        });
    }

    function fitViewport() {
        if (!viewport || !dialog.open) return;
        const gap = Math.max(10, window.innerHeight - viewport.height - viewport.offsetTop + 10);
        dialog.style.setProperty("--benchbot-viewport-gap", `${gap}px`);
        dialog.style.setProperty("--benchbot-viewport-height", `${viewport.height}px`);
    }

    for (const launcher of launchers) {
        launcher.addEventListener("click", () => {
            activeLauncher = launcher;
            dialog.showModal();
            fitViewport();
            for (const button of launchers) button.setAttribute("aria-expanded", "true");
        });
        launcher.hidden = false;
    }
    window.addEventListener("scroll", updateLauncherPosition, { passive: true });
    window.addEventListener("resize", updateLauncherPosition);
    updateLauncherPosition();
    viewport?.addEventListener("resize", fitViewport);
    viewport?.addEventListener("scroll", fitViewport);
    dialog.querySelector("[data-benchbot-close]").addEventListener("click", () => dialog.close());
    dialog.addEventListener("click", event => {
        if (event.target !== dialog) return;
        const bounds = dialog.getBoundingClientRect();
        if (event.clientX < bounds.left || event.clientX > bounds.right ||
            event.clientY < bounds.top || event.clientY > bounds.bottom) dialog.close();
    });
    dialog.addEventListener("close", () => {
        for (const button of launchers) button.setAttribute("aria-expanded", "false");
        activeLauncher?.focus({ preventScroll: true });
    });

    function addMessage(message, author, link) {
        const bubble = document.createElement("div");
        bubble.className = author === "You" ? "benchbot-message benchbot-message--user" : "benchbot-message";
        const label = document.createElement("span");
        label.className = "sr-only";
        label.textContent = `${author}: `;
        const text = document.createElement("p");
        text.textContent = message;
        bubble.append(label, text);
        if (link?.url?.startsWith("/") && !link.url.startsWith("//")) {
            const action = document.createElement("a");
            action.href = link.url;
            action.textContent = link.label;
            action.addEventListener("click", () => dialog.close());
            bubble.append(action);
        }
        log.append(bubble);
        thread.scrollTop = thread.scrollHeight;
    }

    async function ask(message) {
        if (!message || waiting) return;
        waiting = true;
        send.disabled = true;
        questionButtons.forEach(button => { button.disabled = true; });
        suggestions.open = false;
        addMessage(message, "You");
        typing.hidden = false;
        thread.scrollTop = thread.scrollHeight;
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 11000);
        try {
            const response = await fetch(widget.dataset.endpoint, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ message }),
                signal: controller.signal,
            });
            const result = await response.json();
            const reply = response.ok ? result.reply : result.error;
            if (typeof reply !== "string") throw new Error("Invalid BenchBot response");
            addMessage(reply, "BenchBot", result.link);
        } catch {
            addMessage("I couldn’t connect. Try again, or use the Features section to learn about SocialBench AI.", "BenchBot");
        } finally {
            clearTimeout(timeout);
            typing.hidden = true;
            waiting = false;
            send.disabled = false;
            questionButtons.forEach(button => { button.disabled = false; });
        }
    }

    form.addEventListener("submit", event => {
        event.preventDefault();
        const message = input.value.trim();
        if (!message || waiting) return;
        input.value = "";
        input.focus();
        ask(message);
    });
    for (const question of questionButtons) {
        question.addEventListener("click", () => {
            suggestions.querySelector("summary").focus({ preventScroll: true });
            ask(question.textContent.trim());
        });
    }
})();
