
document.addEventListener("DOMContentLoaded", () => {
    const authCard = document.getElementById("authCard");

    if (!authCard) return;

    const signinForm = document.getElementById("signinForm");
    const signupForm = document.getElementById("signupForm");
    const signinPanel = document.querySelector(".signin-panel");
    const signupPanel = document.querySelector(".signup-panel");

    const stepButtons = document.querySelectorAll("[data-panel-step]");
    const modeButtons = document.querySelectorAll("[data-mode]");

    // ==========================================
    // 1. SLIDING SIGN IN / SIGN UP PANEL
    // ==========================================

    function setMode(mode) {
        const isSignup = mode === "signup";

        authCard.classList.toggle("signup-active", isSignup);

        // Update accessibility attributes.
        if (signinForm) {
            signinForm.setAttribute("aria-hidden", String(isSignup));
        }

        if (signupForm) {
            signupForm.setAttribute("aria-hidden", String(!isSignup));
        }

        if (signinPanel) {
            signinPanel.setAttribute("aria-hidden", String(isSignup));
        }

        if (signupPanel) {
            signupPanel.setAttribute("aria-hidden", String(!isSignup));
        }

        // Update numbered navigation.
        stepButtons.forEach((button) => {
            const active = button.dataset.mode === mode;

            button.classList.toggle("active", active);

            if (active) {
                button.setAttribute("aria-current", "step");
            } else {
                button.removeAttribute("aria-current");
            }
        });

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


    // ==========================================
    // 3. REAL FORM SUBMISSION
    // ==========================================

    // Important: Do NOT preventDefault here.
    // Flask must receive the form submissions.
    // Native browser validation remains enabled.

    [signinForm, signupForm].forEach((form) => {
        if (!form) return;

        form.addEventListener("submit", () => {
            const submitButton = form.querySelector(
                'button[type="submit"]'
            );

            if (!submitButton) return;

            // Prevent accidental double submissions.
            submitButton.disabled = true;
            submitButton.classList.add("is-loading");

            const buttonText = submitButton.querySelector("span");

            if (buttonText) {
                buttonText.textContent =
                    form.id === "signupForm"
                        ? "Creating Account..."
                        : "Signing In...";
            }
        });
    });


    // ==========================================
    // 4. SUBTLE POINTER INTERACTION
    // ==========================================

    const supportsPointer = window.matchMedia(
        "(hover: hover) and (pointer: fine)"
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


    // ==========================================
    // 5. TERMS LINK PLACEHOLDER
    // ==========================================

    // Prevent the placeholder link from jumping to the top.
    // Replace this with a real Terms page when one is created.
    const termsLink = document.getElementById("termsLink");

    if (termsLink) {
        termsLink.addEventListener("click", (event) => {
            event.preventDefault();

            alert(
                "The Terms and Conditions page has not been created yet."
            );
        });
    }
});
