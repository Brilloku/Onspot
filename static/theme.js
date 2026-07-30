(function() {
    const toggle = document.getElementById('themeToggle');
    const html = document.documentElement;
    // Set initial theme based on saved preference or system preference
    const saved = localStorage.getItem('onspot-theme');
    if (saved) {
        if (saved === 'dark') {
            html.setAttribute('data-theme', 'dark');
        } else {
            html.removeAttribute('data-theme');
        }
    } else if (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) {
        html.setAttribute('data-theme', 'dark');
    }
    // Attach click handler to toggle theme
    if (toggle) {
        toggle.addEventListener('click', function() {
            const isDark = html.getAttribute('data-theme') === 'dark';
            const next = isDark ? 'light' : 'dark';
            if (next === 'light') {
                html.removeAttribute('data-theme');
            } else {
                html.setAttribute('data-theme', 'dark');
            }
            localStorage.setItem('onspot-theme', next);
        });
    }
})();