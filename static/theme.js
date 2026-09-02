(function() {
    const html = document.documentElement;
    const saved = localStorage.getItem('onspot-theme') || 'dark';
    if (saved === 'light') {
        html.setAttribute('data-theme', 'light');
    } else {
        html.setAttribute('data-theme', 'dark');
    }

    function toggleTheme() {
        const isLight = html.getAttribute('data-theme') === 'light';
        const next = isLight ? 'dark' : 'light';
        html.setAttribute('data-theme', next);
        localStorage.setItem('onspot-theme', next);
    }

    document.addEventListener('click', function(e) {
        if (e.target.closest('#themeToggle') || e.target.closest('.theme-toggle')) {
            toggleTheme();
        }
    });
})();