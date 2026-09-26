(() => {
    'use strict';
    const header = document.querySelector('.site-header');
    if (!header) return;
    const sizeHeader = () => document.documentElement.style.setProperty('--site-header-height', `${header.getBoundingClientRect().height}px`);
    sizeHeader();
    if (window.ResizeObserver) new ResizeObserver(sizeHeader).observe(header);
    else window.addEventListener('resize', sizeHeader);

    // Keep population and language choices when moving between views.
    function syncLinks() {
        const current = new URL(location.href);
        const locale = window.MetaBreathI18n?.getLanguage();
        const mode = document.getElementById('include-subexposures')?.value || current.searchParams.get('include_subexposures');
        for (const form of document.querySelectorAll('.summary-scope-form, .selection-filters')) {
            for (const [key, value] of Object.entries({lang: locale, include_subexposures: mode})) {
                if (!value) continue;
                let input = form.querySelector(`input[name="${key}"]`);
                if (!input) {input = document.createElement('input');input.type = 'hidden';input.name = key;form.append(input);}
                input.value = value;
            }
        }
        const fields = {
            smoking_status: ['filter-smoking-status', 'summary-smoking-status', 'selection-smoking-status'],
            ethnicity: ['filter-ethnicity', 'summary-ethnicity', 'selection-ethnicity'],
            gender: ['filter-gender', 'summary-gender', 'selection-gender'],
            include_subexposures: ['include-subexposures'],
            outcome: ['selection-outcome', 'summary-outcome', 'outcome'],
        };
        for (const link of header.querySelectorAll('a[data-site-link]')) {
            const url = new URL(link.href, location.href);
            for (const key of ['scope', 'disease', 'exposure', 'outcome', 'lang']) {
                if (current.searchParams.has(key)) url.searchParams.set(key, current.searchParams.get(key));
            }
            for (const [key, ids] of Object.entries(fields)) {
                const control = ids.map(id => document.getElementById(id)).find(Boolean);
                if (control) url.searchParams.set(key, control.value);
                else if (current.searchParams.has(key)) url.searchParams.set(key, current.searchParams.get(key));
            }
            const scope = document.getElementById('summary-scope');
            const disease = document.getElementById('disease');
            const selectionDisease = document.getElementById('selection-disease');
            if (scope?.value) url.searchParams.set('scope', scope.value);
            if (disease?.value) {
                url.searchParams.set('disease', disease.value);
                const key = disease.selectedOptions?.[0]?.dataset.scopeKey;
                if (key) url.searchParams.set('scope', key);
            }
            if (selectionDisease?.value) {
                url.searchParams.set('disease', selectionDisease.value);
                const key = selectionDisease.selectedOptions?.[0]?.dataset.scopeKey;
                if (key) url.searchParams.set('scope', key);
            }
            const exposure = document.getElementById('selection-exposure') || document.getElementById('exposure');
            if (exposure?.value) url.searchParams.set('exposure', exposure.dataset.canonicalExposure || exposure.value);
            const language = window.MetaBreathI18n?.getLanguage();
            if (language) url.searchParams.set('lang', language);
            link.href = url.pathname + url.search + url.hash;
        }
    }
    syncLinks();
    document.addEventListener('change', syncLinks);
    window.addEventListener('metabreath:languagechange', syncLinks);
    header.addEventListener('click', event => {
        if (event.target.closest('a[data-site-link]')) syncLinks();
    }, true);
})();
