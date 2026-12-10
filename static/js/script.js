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
    document.querySelectorAll("[data-auth-password-toggle]").forEach((button) => {
        const field = document.getElementById(button.dataset.authPasswordToggle);
        if (!field) return;
        const label = field.labels[0].textContent.toLowerCase();
        button.hidden = false;
        button.addEventListener("click", () => {
            const show = field.type === "password";
            field.type = show ? "text" : "password";
            button.textContent = show ? "Hide" : "Show";
            button.setAttribute("aria-label", (show ? "Hide " : "Show ") + label);
        });
    });

    const resetPasswordForm = document.getElementById("resetPasswordForm");
    if (resetPasswordForm) {
        const newPass = resetPasswordForm.elements.password;
        const confirmPass = resetPasswordForm.elements.confirm_password;
        if (newPass && confirmPass) {
            const syncValidity = () => {
                confirmPass.setCustomValidity(
                    confirmPass.value && confirmPass.value !== newPass.value
                        ? "The passwords do not match."
                        : ""
                );
            };
            newPass.addEventListener("input", syncValidity);
            confirmPass.addEventListener("input", syncValidity);
        }
    }

});

document.addEventListener("DOMContentLoaded", () => {
    if (document.querySelector(".profile-settings")) {
        const openLinkedSetting = () => {
            const setting = document.getElementById(location.hash.slice(1));
            if (setting?.matches("details.profile-setting")) setting.open = true;
        };
        openLinkedSetting();
        window.addEventListener("hashchange", openLinkedSetting);
    }

    const editor = document.getElementById("profileEditDialog");
    const editLink = document.querySelector("[data-profile-edit]");
    if (editor?.showModal && editLink) {
        const form = editor.querySelector("form");
        const standalone = editor.hasAttribute("data-open-on-load");
        const photo = form.elements.avatar_image;
        const removePhoto = form.elements.remove_avatar;
        const preview = form.querySelector("[data-profile-photo-preview]");
        const initials = form.querySelector("[data-profile-photo-initials]");
        const savedPhoto = preview.getAttribute("src");
        let temporaryPhoto = null;

        function refreshPhotoPreview() {
            if (temporaryPhoto) URL.revokeObjectURL(temporaryPhoto);
            const file = photo.files[0];
            temporaryPhoto = file && ["image/jpeg", "image/png", "image/webp"].includes(file.type)
                ? URL.createObjectURL(file) : null;
            const source = temporaryPhoto || (!removePhoto?.checked && savedPhoto);
            if (source) preview.src = source;
            else preview.removeAttribute("src");
            preview.hidden = !source;
            initials.hidden = Boolean(source);
        }

        photo.addEventListener("change", () => {
            if (removePhoto && photo.files.length) removePhoto.checked = false;
            refreshPhotoPreview();
        });
        removePhoto?.addEventListener("change", () => {
            if (removePhoto.checked) photo.value = "";
            refreshPhotoPreview();
        });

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
            refreshPhotoPreview();
            editLink.focus({ preventScroll: true });
        });
    }

});

function initializeAccountPassword(root) {
    const passwordForm = root.querySelector("[data-account-password]");
    if (!passwordForm) return;

    const newPassword = passwordForm.elements.new_password;
    const confirmation = passwordForm.elements.confirm_password;
    const progress = passwordForm.querySelector("[data-password-progress]");

    function checkPassword() {
        const value = newPassword.value;
        if (progress) {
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
        }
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
}
document.addEventListener("DOMContentLoaded", () => initializeAccountPassword(document));
document.addEventListener("socialbench:settings-panel", (event) => initializeAccountPassword(event.detail));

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
                const { sidebarDensity, sidebarUser } = document.documentElement.dataset;
                sessionStorage.setItem("socialbench-sidebar-override", JSON.stringify({
                    density: sidebarDensity, user: sidebarUser, compact: nextCompact,
                }));
            } catch (_) {}
        });
    }
});

document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("[data-manual-collection]").forEach((form) => {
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

        function updatePlatformHint() {
            const platform = { facebook: "Facebook", instagram: "Instagram", tiktok: "TikTok" }[form.elements.platform.value];
            form.elements.post_url.placeholder = platform ? "Link to the " + platform + " post or video" : "Link to the post or video";
        }

        kind.addEventListener("change", updateRecordType);
        form.querySelectorAll("[name=platform]").forEach((option) => option.addEventListener("change", updatePlatformHint));
        form.addEventListener("reset", () => requestAnimationFrame(() => {
            updateRecordType();
            updatePlatformHint();
        }));
        updateRecordType();
        updatePlatformHint();
    });

    const detailDialog = document.getElementById("workspaceRecordDialog");
    if (detailDialog) {
        const content = detailDialog.querySelector("[data-record-detail-content]");
        document.querySelectorAll("[data-record-detail]").forEach((button) => {
            button.addEventListener("click", () => {
                const template = document.getElementById(button.dataset.recordDetail);
                content.replaceChildren(template.content.cloneNode(true));
                detailDialog.showModal();
            });
        });
    }
});


document.addEventListener("DOMContentLoaded", () => {
    const form = document.getElementById("dashboardFilterForm");
    if (!form) return;

    const range = form.elements.range;
    const start = form.elements.start;
    const end = form.elements.end;
    const zone = form.elements.tz;
    const dialog = document.getElementById("customDatePopup");
    const trigger = document.getElementById("customDateTrigger");
    const previous = document.getElementById("calendarPrevMonth");
    const next = document.getElementById("calendarNextMonth");
    const heading = document.getElementById("calendarMonthTitle");
    const days = document.getElementById("calendarDays");
    const selection = document.getElementById("calendarSelectionLabel");
    const apply = document.getElementById("calendarApply");
    const presets = [...dialog.querySelectorAll("[data-preset]")];
    const error = document.getElementById("dashboardDateFilterError");
    const localZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (localZone) zone.value = localZone;

    // UTC is used only to represent civil dates for safe day and month arithmetic.
    // The current date starts from the user's local calendar.
    const civilDay = (year, month, day) => {
        const value = new Date(0);
        value.setUTCFullYear(year, month, day);
        return value;
    };
    const civilToday = () => {
        const now = new Date();
        return civilDay(now.getFullYear(), now.getMonth(), now.getDate());
    };
    const key = (date) => date.toISOString().slice(0, 10);
    function parseDay(value) {
        if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
        const [year, month, day] = value.split("-").map(Number);
        if (!year) return null;
        const date = civilDay(year, month - 1, day);
        return key(date) === value ? date : null;
    }
    const firstOfMonth = (date, offset = 0) => civilDay(date.getUTCFullYear(), date.getUTCMonth() + offset, 1);
    const moveDay = (date, offset) => civilDay(date.getUTCFullYear(), date.getUTCMonth(), date.getUTCDate() + offset);
    const monthLabel = new Intl.DateTimeFormat(undefined, { month: "long", year: "numeric", timeZone: "UTC" });
    const dayLabel = new Intl.DateTimeFormat(undefined, { weekday: "long", month: "long", day: "numeric", year: "numeric", timeZone: "UTC" });
    function formatDate(value) {
        const [year, month, day] = key(value).split("-");
        if (document.body.dataset.dateFormat === "YYYY-MM-DD") return `${year}-${month}-${day}`;
        if (document.body.dataset.dateFormat === "MM/DD/YYYY") return `${month}/${day}/${year}`;
        return `${day}/${month}/${year}`;
    }

    let draftStart;
    let draftEnd;
    let draftPreset;
    let month;

    function renderCalendar(focusDay) {
        const today = key(civilToday());
        const low = draftStart && key(draftStart);
        const high = draftEnd && key(draftEnd);
        const prefix = key(month).slice(0, 7);
        const tabDay = focusDay || [low, today].find((value) => value?.startsWith(prefix)) || key(month);
        const firstCell = moveDay(month, -month.getUTCDay());
        const monthLength = moveDay(firstOfMonth(month, 1), -1).getUTCDate();
        const cells = Math.ceil((month.getUTCDay() + monthLength) / 7) * 7;
        heading.textContent = monthLabel.format(month);
        days.replaceChildren();
        for (let offset = 0; offset < cells; offset++) {
            const date = moveDay(firstCell, offset);
            const value = key(date);
            const button = document.createElement("button");
            button.type = "button";
            button.className = "custom-calendar-day";
            button.dataset.date = value;
            button.textContent = date.getUTCDate();
            button.tabIndex = value === tabDay ? 0 : -1;
            button.setAttribute("aria-label", dayLabel.format(date));
            button.setAttribute("aria-pressed", String(Boolean(low && (value === low || (high && value >= low && value <= high)))));
            button.classList.toggle("outside-month", date.getUTCMonth() !== month.getUTCMonth());
            button.classList.toggle("range-start", value === low);
            button.classList.toggle("range-end", value === high);
            button.classList.toggle("in-range", Boolean(low && high && value > low && value < high));
            if (value === today) {
                button.classList.add("today");
                button.setAttribute("aria-current", "date");
            }
            days.append(button);
            if (focusDay === value) button.focus();
        }
        presets.forEach((button) => button.setAttribute("aria-pressed", String(button.dataset.preset === draftPreset)));
        selection.textContent = draftEnd
            ? `${formatDate(draftStart)} – ${formatDate(draftEnd)}`
            : draftStart ? "From " + formatDate(draftStart) + " · choose an end date"
                : "Choose a start and end date";
        apply.disabled = !draftEnd;
        previous.disabled = month.getUTCFullYear() === 1 && month.getUTCMonth() === 0;
        next.disabled = month.getUTCFullYear() === 9999 && month.getUTCMonth() === 11;
    }

    function presetDates(preset) {
        const today = civilToday();
        if (preset === "month") return [firstOfMonth(today), today];
        return [moveDay(today, preset === "today" ? 0 : 1 - Number(preset)), today];
    }

    function openCalendar() {
        if (dialog.open) return;
        draftPreset = presets.some((button) => button.dataset.preset === range.value) ? range.value : "";
        [draftStart, draftEnd] = draftPreset
            ? presetDates(draftPreset)
            : range.value === "custom" ? [parseDay(start.value), parseDay(end.value)] : [null, null];
        month = firstOfMonth(draftStart || civilToday());
        renderCalendar();
        dialog.showModal();
        trigger.setAttribute("aria-expanded", "true");
    }

    trigger.addEventListener("click", openCalendar);
    dialog.addEventListener("close", () => trigger.setAttribute("aria-expanded", "false"));
    document.getElementById("calendarCancel").addEventListener("click", () => dialog.close());
    previous.addEventListener("click", () => {
        month = firstOfMonth(month, -1);
        renderCalendar();
    });
    next.addEventListener("click", () => {
        month = firstOfMonth(month, 1);
        renderCalendar();
    });
    presets.forEach((button) => button.addEventListener("click", () => {
        draftPreset = button.dataset.preset;
        [draftStart, draftEnd] = presetDates(draftPreset);
        month = firstOfMonth(draftEnd);
        renderCalendar();
    }));

    days.addEventListener("click", (event) => {
        const date = parseDay(event.target.closest("[data-date]")?.dataset.date || "");
        if (!date) return;
        if (!draftStart || draftEnd) {
            draftStart = date;
            draftEnd = null;
        } else {
            [draftStart, draftEnd] = date < draftStart ? [date, draftStart] : [draftStart, date];
        }
        draftPreset = "";
        month = firstOfMonth(date);
        renderCalendar(key(date));
    });

    days.addEventListener("keydown", (event) => {
        const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 }[event.key];
        if (!step) return;
        const previousDay = parseDay(event.target.dataset.date || "");
        if (!previousDay) return;
        const date = moveDay(previousDay, step);
        if (date.getUTCFullYear() < 1 || date.getUTCFullYear() > 9999) return;
        event.preventDefault();
        month = firstOfMonth(date);
        renderCalendar(key(date));
    });

    apply.addEventListener("click", () => {
        if (!draftStart || !draftEnd || draftStart > draftEnd) return;
        start.value = key(draftStart);
        end.value = key(draftEnd);
        // Presets in the calendar commit the exact highlighted dates.
        range.value = "custom";
        dialog.close();
        form.requestSubmit();
    });

    let committedRange = range.value;
    range.addEventListener("change", () => {
        error.hidden = true;
        if (range.value === "custom") {
            range.value = committedRange;
            openCalendar();
        } else {
            committedRange = range.value;
        }
    });

    form.addEventListener("submit", (event) => {
        if (range.value === "custom" && (!parseDay(start.value) || !parseDay(end.value) || start.value > end.value)) {
            event.preventDefault();
            error.hidden = false;
            error.textContent = "Choose a valid start and end date.";
            openCalendar();
        }
    });

    // A saved relative default needs the viewer's timezone even on the first visit.
    if (localZone && !form.dataset.timeZone && ["today", "7", "30", "month"].includes(range.value)) {
        const url = new URL(location.href);
        url.searchParams.set("tz", localZone);
        location.replace(url);
    }
});
