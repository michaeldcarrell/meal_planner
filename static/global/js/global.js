// Theme toggle: the choice lives in a cookie so the server renders the right theme on the next page.
const THEME_COLORS = {dark: '#15120f', light: '#f7f3ee'};

document.querySelectorAll('.theme-toggle').forEach(button => button.addEventListener('click', () => {
    const theme = document.documentElement.getAttribute('data-bs-theme') === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-bs-theme', theme);
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', THEME_COLORS[theme]);
    document.cookie = `theme=${theme}; path=/; max-age=31536000; SameSite=Lax`;
    document.querySelectorAll('.theme-toggle').forEach(b => {
        b.dataset.theme = theme;
        b.setAttribute('aria-label', theme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme');
    });
}));

// Claude-backed actions take a while; show it and prevent double submits.
document.querySelectorAll('form.slow').forEach(form => form.addEventListener('submit', event => {
    form.querySelectorAll('button').forEach(b => { b.disabled = true; });
    const btn = event.submitter || form.querySelector('button[type=submit]');
    if (btn) btn.innerHTML = '<span class="spinner-border spinner-border-sm" aria-hidden="true"></span> Thinking…';
}));

// Week page while a plan is being generated (maybe started from another tab or before navigating away):
// poll until it's done, then reload to show it.
const planStatus = document.querySelector('[data-plan-status]');
if (planStatus) {
    const poll = async () => {
        try {
            const res = await fetch(planStatus.dataset.planStatus, {headers: {Accept: 'application/json'}});
            if (res.ok && !(await res.json()).generating) return location.reload();
        } catch {}
        setTimeout(poll, 4000);
    };
    setTimeout(poll, 4000);
}

// File inputs that submit as soon as something is picked (recipe photos).
document.querySelectorAll('input[type=file][data-autosubmit]').forEach(input => input.addEventListener('change', () => {
    if (!input.files.length) return;
    const label = input.closest('label');
    if (label) label.lastChild.textContent = ' Uploading…';
    input.form.requestSubmit();
}));

// Forms (or one of their buttons) that ask before submitting (e.g. regenerate the week, replace a meal).
document.querySelectorAll('form[data-confirm], form:has([data-confirm])').forEach(form => form.addEventListener('submit', event => {
    const question = event.submitter?.dataset.confirm ?? form.dataset.confirm;
    if (question && !confirm(question)) {
        event.preventDefault();
        event.stopImmediatePropagation();
    }
}, {capture: true}));

// Grocery list: keep the cart button's count in step with the checkboxes.
const cartCount = document.getElementById('cart-count');
if (cartCount) {
    const boxes = document.querySelectorAll('input[name="item"]');
    const update = () => { cartCount.textContent = [...boxes].filter(b => b.checked).length; };
    boxes.forEach(b => b.addEventListener('change', update));
    update();
}

// Grocery list: "In pantry" / "Not in pantry" saves for every week without reloading, so the other
// rows keep the checks you've changed. Without JavaScript the button posts and the page reloads.
document.querySelectorAll('.pantry-toggle').forEach(btn => btn.addEventListener('click', async event => {
    event.preventDefault();
    const row = btn.closest('.check-row');
    const adding = btn.name === 'add_to_pantry';
    const body = new FormData();
    body.append('csrfmiddlewaretoken', btn.form.querySelector('[name=csrfmiddlewaretoken]').value);
    body.append(btn.name, btn.value);
    btn.disabled = true;
    try {
        const res = await fetch(btn.formAction, {method: 'POST', body, headers: {Accept: 'application/json'}});
        if (!res.ok) throw new Error(res.status);
    } catch {
        btn.disabled = false;
        return btn.form.requestSubmit(btn);  // fall back to the full post, which shows the error
    }
    btn.disabled = false;
    btn.name = adding ? 'remove_from_pantry' : 'add_to_pantry';
    btn.textContent = adding ? 'Not in pantry' : 'In pantry';
    btn.setAttribute('aria-label', adding ? `Mark ${btn.value} as not in your pantry` : `Mark ${btn.value} as in your pantry`);
    row.dataset.pantry = adding ? '1' : '';
    row.querySelector('.pantry-tag').hidden = !adding;
    const box = row.querySelector('input[name="item"]');
    box.checked = !adding && !row.dataset.ordered;
    box.dispatchEvent(new Event('change'));
    const toBuy = document.getElementById('to-buy');
    if (toBuy) toBuy.textContent = document.querySelectorAll('.check-row[data-pantry=""][data-ordered=""]').length;
}));

// Recipe list: the search box narrows the rows as you type; the dropdowns reload the list (sorting and
// filtering are server-side, so they work without JavaScript and can be bookmarked).
const recipeFilter = document.getElementById('recipe-filter');
if (recipeFilter) {
    const rows = document.querySelectorAll('[data-recipe-search]');
    const empty = document.getElementById('recipe-filter-empty');
    const count = document.getElementById('recipe-count');
    const apply = () => {
        const q = recipeFilter.value.trim().toLowerCase();
        let shown = 0;
        rows.forEach(row => {
            const match = !q || row.dataset.recipeSearch.includes(q);
            row.classList.toggle('hidden', !match);
            shown += match;
        });
        empty?.classList.toggle('hidden', shown > 0 || rows.length === 0);
        if (count) count.textContent = shown;
    };
    recipeFilter.addEventListener('input', apply);
    // Enter in the search box would reload the page for nothing: the rows are already filtered.
    recipeFilter.addEventListener('keydown', event => { if (event.key === 'Enter') event.preventDefault(); });
    apply();
}
document.querySelectorAll('form[data-autosubmit] select').forEach(select => select.addEventListener('change', () => {
    const form = select.form;
    // Leave empty choices out of the address, so it stays short and readable.
    form.querySelectorAll('select, input[type=search]').forEach(f => { f.disabled = !f.value; });
    form.submit();
}));
// Coming back with the back button restores the page as it was left, fields disabled and all.
window.addEventListener('pageshow', () => {
    document.querySelectorAll('form[data-autosubmit] select, form[data-autosubmit] input').forEach(f => { f.disabled = false; });
});

// Copy buttons: data-copy="#selector" copies that element's text.
document.querySelectorAll('[data-copy]').forEach(button => button.addEventListener('click', async () => {
    const text = document.querySelector(button.dataset.copy)?.textContent.trim();
    try {
        await navigator.clipboard.writeText(text);
        button.textContent = 'Copied';
    } catch {
        window.getSelection().selectAllChildren(document.querySelector(button.dataset.copy));
    }
}));

// Preferences meal schedule: quick picks fill the day grid; counts follow the checkboxes.
const mealSchedule = document.querySelector('[data-meal-schedule]');
if (mealSchedule) {
    const boxes = [...mealSchedule.querySelectorAll('input[data-meal-type]')];
    const presets = JSON.parse(document.getElementById('meal-presets').textContent);
    const update = () => {
        mealSchedule.querySelectorAll('.schedule-row').forEach(row => {
            row.querySelector('[data-meal-count]').textContent = row.querySelectorAll('input:checked').length;
        });
        mealSchedule.querySelector('[data-meal-total]').textContent = boxes.filter(b => b.checked).length;
    };
    boxes.forEach(b => b.addEventListener('change', update));
    mealSchedule.querySelectorAll('[data-preset]').forEach(button => button.addEventListener('click', () => {
        const preset = presets[button.dataset.preset];
        boxes.forEach(b => { b.checked = (preset[b.dataset.mealType] || []).includes(Number(b.value)); });
        update();
    }));
}

// Recipe steps: check them off while cooking. Progress is kept in this browser for 12 hours, so a
// refresh mid-recipe keeps your place but next time you cook it starts fresh.
document.querySelectorAll('[data-steps]').forEach(list => {
    const key = `steps:${list.dataset.steps}`;
    const boxes = [...list.querySelectorAll('input[data-step]')];
    const section = list.closest('section');
    const doneCount = section.querySelector('[data-steps-done]');
    const reset = section.querySelector('[data-steps-reset]');
    const save = done => {
        try { localStorage.setItem(key, JSON.stringify({done, at: Date.now()})); } catch {}
    };
    const update = () => {
        const done = boxes.filter(b => b.checked).map(b => Number(b.dataset.step));
        if (doneCount) doneCount.textContent = done.length;
        reset?.classList.toggle('hidden', done.length === 0);
        return done;
    };
    try {
        const saved = JSON.parse(localStorage.getItem(key) || 'null');
        if (saved && Date.now() - saved.at < 12 * 60 * 60 * 1000) {
            boxes.forEach(b => { b.checked = saved.done.includes(Number(b.dataset.step)); });
        }
    } catch {}
    update();
    boxes.forEach(b => b.addEventListener('change', () => save(update())));
    reset?.addEventListener('click', () => {
        boxes.forEach(b => { b.checked = false; });
        save(update());
    });
});

// Recipe form: repeating rows (ingredients, steps). A <template data-row-template="name">, a container
// [data-rows="name"], an add button [data-add-row="name"], and [data-remove-row] buttons inside each row.
const renumberSteps = container => container.querySelectorAll('[data-step-number]').forEach((el, i) => {
    el.textContent = i + 1;
    el.closest('[data-row]')?.querySelector('textarea')?.setAttribute('aria-label', `Step ${i + 1}`);
});
document.querySelectorAll('[data-add-row]').forEach(button => button.addEventListener('click', () => {
    const name = button.dataset.addRow;
    const container = document.querySelector(`[data-rows="${name}"]`);
    const template = document.querySelector(`template[data-row-template="${name}"]`);
    if (!container || !template) return;
    container.appendChild(template.content.cloneNode(true));
    renumberSteps(container);
    container.lastElementChild?.querySelector('input, textarea')?.focus();
}));
document.addEventListener('click', event => {
    const button = event.target.closest('[data-remove-row]');
    if (!button) return;
    const container = button.closest('[data-rows]');
    const row = button.closest('[data-row]');
    if (container.querySelectorAll('[data-row]').length > 1) {
        row.remove();
    } else {  // keep one empty row to type into
        row.querySelectorAll('input, textarea').forEach(field => { field.value = ''; });
        row.querySelectorAll('select').forEach(field => { field.selectedIndex = 0; });
    }
    renumberSteps(container);
    document.querySelector(`[data-add-row="${container.dataset.rows}"]`)?.focus();
});

// Recipe picker (add and swap sheets): the search box narrows the list as you type. The choices are
// radio buttons, so it works without JavaScript too. A chosen recipe stays visible while searching.
document.querySelectorAll('[data-recipe-picker]').forEach(picker => {
    const search = picker.querySelector('[data-picker-search]');
    const options = picker.querySelectorAll('[data-picker-option]');
    const empty = picker.querySelector('[data-picker-empty]');
    search.addEventListener('input', () => {
        const words = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
        let shown = 0;
        options.forEach(option => {
            const match = option.querySelector('input').checked
                || words.every(w => option.dataset.pickerOption.includes(w));
            option.classList.toggle('hidden', !match);
            shown += match;
        });
        picker.querySelectorAll('[data-picker-group]').forEach(group => {
            group.classList.toggle('hidden', !group.querySelector('[data-picker-option]:not(.hidden)'));
        });
        empty.classList.toggle('hidden', shown > 0);
    });
    // Enter would submit the form (planning a meal) before anything was picked.
    search.addEventListener('keydown', event => { if (event.key === 'Enter') event.preventDefault(); });
});
