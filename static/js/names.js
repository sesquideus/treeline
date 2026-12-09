// A summit page's names section (mountains/summit/blocks/names.html): the browser remembers how
// many names to show — none, 5 or all — and asks for that choice again on the next summit.
(() => {
    const KEY = 'treeline:names-shown';
    const CHOICES = ['none', '5', 'all'];

    // A button pressed: remember the choice before htmx swaps the section.
    document.addEventListener('click', (event) => {
        const button = event.target.closest('#names button[data-show]');
        if (button) {
            window.localStorage.setItem(KEY, button.dataset.show);
        }
    });

    // The page is served with the default; ask for the remembered choice if it differs.
    const section = document.getElementById('names');
    const wanted = window.localStorage.getItem(KEY);
    if (section && CHOICES.includes(wanted) && wanted !== section.dataset.show && window.htmx) {
        htmx.ajax('GET', `${section.dataset.url}?show=${wanted}`, {target: '#names', swap: 'outerHTML'});
    }
})();
