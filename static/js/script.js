const pendingSubmissions = new Map();

document.addEventListener("submit", (event) => {
    const form = event.target;
    if (pendingSubmissions.has(form)) {
        event.preventDefault();
        return;
    }

    const button = event.submitter;
    const pendingLabel = button?.dataset.submitLabel;
    const label = button?.querySelector("[data-action-label]");
    if (event.defaultPrevented || !pendingLabel || !label) return;

    // Keep the submitter enabled so its name and value reach Flask.
    pendingSubmissions.set(form, { button, label, idleLabel: label.textContent });
    form.setAttribute("aria-busy", "true");
    button.setAttribute("aria-busy", "true");
    button.setAttribute("aria-disabled", "true");
    label.textContent = pendingLabel;
});

window.addEventListener("pageshow", () => {
    for (const [form, { button, label, idleLabel }] of pendingSubmissions) {
        form.removeAttribute("aria-busy");
        button.removeAttribute("aria-busy");
        button.removeAttribute("aria-disabled");
        label.textContent = idleLabel;
    }
    pendingSubmissions.clear();
});

document.addEventListener("DOMContentLoaded", () => {
    const authCard = document.getElementById("authCard");

    if (!authCard) return;

    const signinForm = document.getElementById("signinForm");
    const signupForm = document.getElementById("signupForm");
    const signinPanel = document.querySelector(".signin-panel");
    const signupPanel = document.querySelector(".signup-panel");

    const modeButtons = document.querySelectorAll("[data-mode]");

    // ==========================================
    // 1. SLIDING SIGN IN / SIGN UP PANEL
    // ==========================================

    function setMode(mode) {
        const isSignup = mode === "signup";

        authCard.classList.toggle("signup-active", isSignup);

        [
            [signinPanel, isSignup],
            [signupPanel, !isSignup],
        ].forEach(([panel, hidden]) => {
            if (!panel) return;
            panel.inert = hidden;
            panel.setAttribute("aria-hidden", String(hidden));
        });
        signinForm?.setAttribute("aria-hidden", String(isSignup));
        signupForm?.setAttribute("aria-hidden", String(!isSignup));

        // Update the page title.
        document.title = isSignup
            ? "Create Account | SocialBench AI"
            : "Sign In | SocialBench AI";
    }

    // Attach all Sign In / Sign Up controls.
    modeButtons.forEach((button) => {
        button.addEventListener("click", () => {
            const mode = button.dataset.mode;

            if (mode === "signin" || mode === "signup") {
                setMode(mode);
                const activeForm = mode === "signup" ? signupForm : signinForm;
                activeForm?.querySelector("input:not([type=hidden])")?.focus({ preventScroll: true });
            }
        });
    });

    // Initial state, including Flask redirects with ?mode=signup.
    const initialMode = new URLSearchParams(
        window.location.search
    ).get("mode");

    setMode(initialMode === "signup" ? "signup" : "signin");


    // ==========================================
    // 2. SHOW / HIDE PASSWORD
    // ==========================================

    document.querySelectorAll(".password-toggle").forEach((button) => {
        button.addEventListener("click", () => {
            const input = document.getElementById(
                button.dataset.target
            );

            const icon = button.querySelector("i");

            if (!input || !icon) return;

            const isPassword = input.type === "password";

            input.type = isPassword ? "text" : "password";

            icon.classList.toggle("fa-eye", !isPassword);
            icon.classList.toggle("fa-eye-slash", isPassword);

            button.setAttribute(
                "aria-label",
                isPassword ? "Hide password" : "Show password"
            );

            button.setAttribute(
                "aria-pressed",
                String(isPassword)
            );
        });
    });


    const supportsPointer = window.matchMedia(
        "(hover: hover) and (pointer: fine) and (prefers-reduced-motion: no-preference)"
    ).matches;

    if (supportsPointer) {
        authCard.addEventListener("pointermove", (event) => {
            const bounds = authCard.getBoundingClientRect();

            const x = (event.clientX - bounds.left) / bounds.width;
            const y = (event.clientY - bounds.top) / bounds.height;

            authCard.style.setProperty(
                "--pointer-x",
                `${x * 100}%`
            );

            authCard.style.setProperty(
                "--pointer-y",
                `${y * 100}%`
            );
        });

        authCard.addEventListener("pointerleave", () => {
            authCard.style.setProperty("--pointer-x", "50%");
            authCard.style.setProperty("--pointer-y", "50%");
        });
    }
});

document.addEventListener("DOMContentLoaded", () => {
    const editor = document.getElementById("profileEditDialog");
    const editLink = document.querySelector("[data-profile-edit]");
    if (editor?.showModal && editLink) {
        const form = editor.querySelector("form");
        const standalone = editor.hasAttribute("data-open-on-load");

        if (standalone) {
            editor.removeAttribute("open");
            editor.showModal();
        } else {
            editLink.addEventListener("click", (event) => {
                if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
                event.preventDefault();
                editor.showModal();
            });
            editor.querySelector("[data-profile-cancel]").addEventListener("click", (event) => {
                event.preventDefault();
                editor.close();
            });
        }

        editor.addEventListener("close", () => {
            form.reset();
            editLink.focus({ preventScroll: true });
        });
    }

    const passwordForm = document.querySelector("[data-account-password]");
    if (!passwordForm) return;

    const newPassword = passwordForm.elements.new_password;
    const confirmation = passwordForm.elements.confirm_password;
    const progress = passwordForm.querySelector("[data-password-progress]");

    function checkPassword() {
        const value = newPassword.value;
        const requirements = [
            Array.from(value).length >= 8,
            /\p{Ll}/u.test(value) && /\p{Lu}/u.test(value),
            /\p{Nd}/u.test(value),
            /[^\p{L}\p{N}]/u.test(value),
        ];
        const met = requirements.filter(Boolean).length;
        progress.hidden = !value;
        progress.querySelector("progress").value = met;
        progress.querySelector("span").textContent = met === 4 ? "All requirements met" : `${met} of 4 requirements met`;
        confirmation.setCustomValidity(
            confirmation.value && confirmation.value !== value ? "The new passwords do not match." : ""
        );
    }

    newPassword.addEventListener("input", checkPassword);
    confirmation.addEventListener("input", checkPassword);

    passwordForm.querySelectorAll("[data-password-toggle]").forEach((button) => {
        const field = document.getElementById(button.dataset.passwordToggle);
        const label = field.labels[0].textContent.toLowerCase();
        button.hidden = false;
        button.setAttribute("aria-controls", field.id);
        button.addEventListener("click", () => {
            const show = field.type === "password";
            field.type = show ? "text" : "password";
            button.textContent = show ? "Hide" : "Show";
            button.setAttribute("aria-label", `${show ? "Hide" : "Show"} ${label}`);
        });
    });
});

document.addEventListener("DOMContentLoaded", () => {
    const shell = document.getElementById("workspaceShell");
    const collapseButton = document.getElementById("workspaceCollapseButton");
    const mobileNavToggle = document.getElementById("workspaceNavToggle");

    if (shell && collapseButton) {
        const compact = document.documentElement.dataset.sidebarCompact !== undefined;
        shell.toggleAttribute("data-sidebar-compact", compact);
        collapseButton.setAttribute("aria-expanded", String(!compact));
        collapseButton.setAttribute("aria-label", compact ? "Expand sidebar" : "Collapse sidebar");

        collapseButton.addEventListener("click", () => {
            const nextCompact = !shell.hasAttribute("data-sidebar-compact");
            shell.toggleAttribute("data-sidebar-compact", nextCompact);
            document.documentElement.toggleAttribute("data-sidebar-compact", nextCompact);
            collapseButton.setAttribute("aria-expanded", String(!nextCompact));
            collapseButton.setAttribute("aria-label", nextCompact ? "Expand sidebar" : "Collapse sidebar");
            try {
                sessionStorage.setItem("socialbench-sidebar", nextCompact ? "compact" : "expanded");
            } catch (_) {}
        });
    }

    if (shell && mobileNavToggle) {
        mobileNavToggle.addEventListener("click", () => {
            const open = !shell.hasAttribute("data-navigation-open");
            shell.toggleAttribute("data-navigation-open", open);
            mobileNavToggle.setAttribute("aria-expanded", String(open));
        });
    }
});

document.addEventListener("DOMContentLoaded", () => {
    const form = document.querySelector("[data-manual-collection]");
    if (!form) return;

    const kind = form.elements.kind;
    const textLabel = form.querySelector("[data-manual-text-label]");
    const commentFields = form.querySelectorAll("[data-manual-comment]");
    function updateRecordType() {
        const isComment = kind.value === "comment";
        textLabel.textContent = isComment ? "Comment text" : "Post caption";
        commentFields.forEach((field) => {
            field.hidden = !isComment;
            field.querySelector("input").disabled = !isComment;
        });
    }

    kind.addEventListener("change", updateRecordType);
    updateRecordType();
});
