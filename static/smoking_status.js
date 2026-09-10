/* Match explicitly reported smoking status; do not infer it from article text. */
(function (root) {
    'use strict';
    const labels = { all: 'All', never: 'Never', never_past: 'Never or past',
        past: 'Past smoker', past_current: 'Past or current smoker', current: 'Current smoker' };
    const selectionStatuses = { never: ['never'], never_past: ['never', 'past'],
        past: ['past'], past_current: ['past', 'current'], current: ['current'] };
    function normalizeSelection(value) {
        const key = String(value || 'all').trim().toLowerCase();
        return Object.prototype.hasOwnProperty.call(labels, key) ? key : 'all';
    }
    function normalizedText(value) {
        return String(value || '').toLowerCase().replace(/[_-]+/g, ' ').replace(/\s+/g, ' ').trim();
    }
    function status(value) {
        const text = normalizedText(value);
        if (/^(past|former|previous|ex)( smokers?| smoking)?$/.test(text)) return 'past';
        if (/^(current|active)( smokers?| smoking)?$/.test(text)) return 'current';
        if (/^never( smokers?| smoking)?$/.test(text)) return 'never';
        return '';
    }
    function explicitStatus(study) {
        if (Object.prototype.hasOwnProperty.call(study, 'smoking_status_group')) {
            return ['past', 'current', 'never'].includes(study.smoking_status_group) ? study.smoking_status_group : '';
        }
        const missing = new Set(['', 'na', 'n/a', 'nr', 'none', 'null', 'nan', 'unknown', 'not reported']);
        const values = ['Smoking Status', 'smoking_status']
            .map(key => study[key]).filter(value => !missing.has(normalizedText(value)));
        if (!values.length) return '';
        const normalized = values.map(status);
        return normalized[0] && normalized.every(value => value === normalized[0]) ? normalized[0] : '';
    }
    function matches(study, selection) {
        const key = normalizeSelection(selection);
        return key === 'all' || selectionStatuses[key].includes(explicitStatus(study));
    }
    const api = { normalizeSelection, status, explicitStatus, matches,
        label: key => labels[key] || labels.all };
    root.MetaBreathSmoking = api;
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
