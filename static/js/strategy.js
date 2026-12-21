(() => {
    const root = document.querySelector('.strategy-lab');
    if (!root) return;
    const links = [...root.querySelectorAll('.sl-tabs a')];
    const sections = [...root.querySelectorAll('.sl-section')];
    const activate = hash => {
        if (!links.some(link => link.hash === hash)) hash = '#opportunities';
        links.forEach(link => {
            const active = link.hash === hash;
            link.classList.toggle('is-active', active);
            if (active) link.setAttribute('aria-current', 'location');
            else link.removeAttribute('aria-current');
        });
        sections.forEach(section => { section.hidden = `#${section.id}` !== hash; });
    };
    root.querySelectorAll('.sl-overview a').forEach(link => link.addEventListener('click', () => activate(link.hash)));
    links.forEach(link => link.addEventListener('click', event => {
        event.preventDefault();
        activate(link.hash);
        history.replaceState(null, '', link.hash);
    }));
    activate(location.hash);
    window.addEventListener('hashchange', () => activate(location.hash || '#opportunities'));
    // Shared page search may reveal matching sections; restore the selected one on clear.
    document.querySelector('#dashboardSearch')?.addEventListener('input', event => {
        if (!event.target.value.trim()) requestAnimationFrame(() => activate(location.hash));
    });
    const filter = root.querySelector('#sl-status-filter');
    if (filter) {
        root.querySelector('[data-task-filter]').hidden = false;
        const cards = [...root.querySelectorAll('.sl-task')];
        const apply = () => {
            let count = 0;
            cards.forEach(card => {
                card.hidden = filter.value !== 'all' && card.dataset.status !== filter.value;
                if (!card.hidden) count++;
            });
            root.querySelector('#sl-no-tasks').hidden = count !== 0;
            root.querySelector('#sl-filter-status').textContent = `${count} ${count === 1 ? 'task' : 'tasks'} shown.`;
        };
        filter.addEventListener('change', apply);
        root.querySelector('#sl-reset-filter').addEventListener('click', () => {filter.value = 'all'; apply(); filter.focus();});
    }
    root.querySelectorAll('form').forEach(form => form.addEventListener('submit', () => {
        const button = form.querySelector('button[type="submit"]');
        if (button) {
            button.dataset.originalLabel = button.textContent;
            button.disabled = true;
            button.textContent = form.classList.contains('sl-task-form') ? 'Saving…' : 'Loading…';
        }
        form.setAttribute('aria-busy', 'true');
    }));
    window.addEventListener('pageshow', () => root.querySelectorAll('form[aria-busy]').forEach(form => {
        form.removeAttribute('aria-busy');
        const button = form.querySelector('button[type="submit"]');
        if (button) {button.disabled = false; button.textContent = button.dataset.originalLabel;}
    }));
})();
