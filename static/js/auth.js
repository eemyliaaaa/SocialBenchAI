(() => {
    const form = document.querySelector("[data-auth-form]");
    if (!form) return;
    const submit = form.querySelector('button[type="submit"]');

    for (const button of form.querySelectorAll("[data-auth-password-toggle]")) {
        const input = document.getElementById(button.dataset.authPasswordToggle);
        const label = input.labels[0].textContent.toLowerCase();
        const icon = button.querySelector("i");
        const text = button.querySelector("span");
        button.hidden = false;
        button.addEventListener("click", () => {
            const show = input.type === "password";
            input.type = show ? "text" : "password";
            icon.classList.toggle("fa-eye", !show);
            icon.classList.toggle("fa-eye-slash", show);
            text.textContent = show ? "Hide" : "Show";
            button.setAttribute("aria-label", `${text.textContent} ${label}`);
            button.toggleAttribute("data-password-visible", show);
        });
    }

    const password = form.elements.password;
    const confirmation = form.elements.confirm_password;
    const lengthIndicator = form.querySelector("[data-password-length]");

    function updatePasswordFeedback() {
        if (!confirmation) return;
        const meetsLength = Boolean(password.value.trim()) && password.value.length >= password.minLength;
        const different = confirmation.value && password.value !== confirmation.value;
        password.setCustomValidity(password.value && !meetsLength ? "Use at least 8 characters." : "");
        confirmation.setCustomValidity(different ? "The passwords do not match." : "");
        lengthIndicator?.toggleAttribute("data-length-met", meetsLength);
        if (lengthIndicator) lengthIndicator.textContent = meetsLength ? "Length requirement met" : "8+ characters";
    }

    function showFieldError(input) {
        const error = document.getElementById(`${input.id}-error`);
        const invalid = !input.validity.valid;
        if (invalid) input.setAttribute("aria-invalid", "true");
        else input.removeAttribute("aria-invalid");
        error.textContent = invalid ? input.validationMessage : "";
        error.hidden = !invalid;
    }

    form.addEventListener("invalid", event => {
        const input = event.target;
        if (!input.matches(".access-input input")) return;
        event.preventDefault();
        showFieldError(input);
        if (input === form.querySelector("input:invalid")) input.focus();
    }, true);

    form.addEventListener("input", event => {
        const input = event.target;
        if (!input.matches(".access-input input")) return;
        if (input === password || input === confirmation) {
            updatePasswordFeedback();
            if (input === password && confirmation?.hasAttribute("aria-invalid")) showFieldError(confirmation);
        }
        if (input.hasAttribute("aria-invalid")) showFieldError(input);
    });

    form.addEventListener("focusout", event => {
        const input = event.target;
        if (event.relatedTarget === submit) return;
        if (input.matches(".access-input input") && input.value) showFieldError(input);
    });

    updatePasswordFeedback();
})();
