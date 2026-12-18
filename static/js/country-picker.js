// The country filter (core.fields.CountryPicker): a search box over the grouped checkboxes. Typing
// suggests countries (by their own name, English name or code) and the regions and continents they
// are grouped in; choosing one ticks its checkboxes. The ticked ones show as chips, × unticks. The
// checkboxes stay the form's values: the Filter button submits them as before.
(function () {
    'use strict';

    const fold = s => s.normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();

    function init(root) {
        const bar = root.querySelector('.country-picker-bar');
        const chips = root.querySelector('.country-chips');
        const input = root.querySelector('.country-search');
        const list = root.querySelector('.country-suggestions');
        const labels = [...root.querySelectorAll('.country-options label')];
        const box = l => l.querySelector('input[type=checkbox]');
        const groups = [...root.querySelectorAll('[data-group]')].filter(
            // a region named as its continent (South America) is offered once
            (g, i, all) => all.findIndex(h => h.dataset.group === g.dataset.group) === i);
        let shown = [];
        let active = -1;
        bar.hidden = false;

        function flagOf(l) {
            const f = l.querySelector('img.flag, .flag-missing');
            return f ? f.cloneNode(true) : document.createTextNode('');
        }

        function renderChips() {
            chips.replaceChildren(...labels.filter(l => box(l).checked).map(l => {
                const chip = document.createElement('button');
                chip.type = 'button';
                chip.className = 'country-chip';
                chip.title = 'Remove ' + l.title;
                const name = document.createElement('span');
                name.textContent = l.querySelector('.country-name').textContent;
                const x = document.createElement('span');
                x.className = 'country-chip-x';
                x.textContent = '×';
                chip.append(flagOf(l), name, x);
                chip.addEventListener('click', () => {
                    box(l).checked = false;
                    renderChips();
                    input.focus();
                });
                return chip;
            }));
        }

        function matches(q) {
            if (!q) return [];
            const words = text => text.split(/\s+/);
            const starts = [], inside = [];
            for (const g of groups) {
                const name = fold(g.dataset.group);
                if (name.startsWith(q) || words(name).some(w => w.startsWith(q))) {
                    const members = [...g.querySelectorAll('.country-options label')];
                    if (members.some(l => !box(l).checked)) starts.push({group: g, members});
                }
            }
            for (const l of labels) {
                if (box(l).checked) continue;
                const s = l.dataset.search;
                if (words(s).some(w => w.startsWith(q))) starts.push({label: l});
                else if (s.includes(q)) inside.push({label: l});
            }
            // countries first (what one types for most), then the groups
            const order = m => (m.label ? 0 : 1);
            return starts.sort((a, b) => order(a) - order(b)).concat(inside).slice(0, 12);
        }

        function suggest() {
            shown = matches(fold(input.value.trim()));
            active = shown.length ? 0 : -1;
            list.replaceChildren(...shown.map((m, i) => {
                const li = document.createElement('li');
                li.setAttribute('role', 'option');
                if (m.label) {
                    const name = document.createElement('span');
                    name.textContent = m.label.querySelector('.country-name').textContent;
                    li.append(flagOf(m.label), name);
                    const en = m.label.querySelector('.country-english');
                    if (en) {
                        const e = document.createElement('span');
                        e.className = 'country-english';
                        e.textContent = en.textContent;
                        li.append(e);
                    }
                    const n = m.label.querySelector('.country-count');
                    if (n) li.append(n.cloneNode(true));
                } else {
                    const name = document.createElement('span');
                    name.className = 'country-group-name';
                    name.textContent = m.group.dataset.group;
                    const n = document.createElement('span');
                    n.className = 'country-english';
                    n.textContent = `all ${m.members.length} countries`;
                    li.append(name, n);
                }
                li.addEventListener('mousedown', e => {
                    e.preventDefault();           // keep the focus in the box
                    choose(i);
                });
                return li;
            }));
            highlight();
            list.hidden = !shown.length;
        }

        function highlight() {
            [...list.children].forEach((li, i) => li.classList.toggle('active', i === active));
        }

        function choose(i) {
            const m = shown[i];
            if (!m) return;
            (m.label ? [m.label] : m.members).forEach(l => { box(l).checked = true; });
            input.value = '';
            suggest();
            renderChips();
        }

        input.addEventListener('input', suggest);
        input.addEventListener('keydown', e => {
            if (e.key === 'ArrowDown' && shown.length) {
                e.preventDefault();
                active = (active + 1) % shown.length;
                highlight();
            } else if (e.key === 'ArrowUp' && shown.length) {
                e.preventDefault();
                active = (active - 1 + shown.length) % shown.length;
                highlight();
            } else if (e.key === 'Enter' && shown.length) {
                e.preventDefault();               // choosing, not submitting; an empty box submits
                choose(active);
            } else if (e.key === 'Escape') {
                input.value = '';
                suggest();
            } else if (e.key === 'Backspace' && !input.value) {
                const last = labels.filter(l => box(l).checked).pop();
                if (last) {
                    box(last).checked = false;
                    renderChips();
                }
            }
        });
        input.addEventListener('blur', () => { list.hidden = true; });
        input.addEventListener('focus', () => { list.hidden = !shown.length; });

        root.addEventListener('change', renderChips);
        root.querySelectorAll('.country-group-toggle').forEach(button => button.addEventListener('click', () => {
            const boxes = [...button.closest('[data-group]').querySelectorAll('.country-options input')];
            const all = boxes.every(b => b.checked);
            boxes.forEach(b => { b.checked = !all; });
            renderChips();
        }));
        renderChips();
    }

    document.addEventListener('DOMContentLoaded', () => document.querySelectorAll('.country-picker').forEach(init));
})();
