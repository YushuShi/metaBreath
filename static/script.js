let latestAnalysisRequest = 0;

let currentStudies = [];
let allStudies = []; // Store full dataset
let currentSort = { field: 'Quality Score', direction: 'asc' };
let lastHeadlineData = null; // Store original RR results for transformation
let lastHeadlineStudyCount = null;
let lastAnalysisContext = null;

function uiText(source, variables = {}) {
    if (window.MetaBreathI18n) return window.MetaBreathI18n.t(source, variables);
    return String(source).replace(/\{([a-zA-Z0-9_]+)\}/g, (match, key) => (
        Object.prototype.hasOwnProperty.call(variables, key) ? String(variables[key]) : match
    ));
}

const EXPOSURE_DISPLAY_ALIASES = Object.freeze({
    'olive oil intake': 'Olive oil'
});

function exposureDisplayName(value) {
    const canonical = String(value || '').trim();
    return EXPOSURE_DISPLAY_ALIASES[canonical.toLowerCase().replace(/_/g, ' ')] || canonical;
}

function exposureDisplayText(value) {
    return uiText(exposureDisplayName(value));
}
function directionIsImputed(study) {
    return ['direction_imputed', 'effect_direction_imputed', 'Effect Direction Imputed']
        .some(field => study[field] === true || String(study[field] || '').toLowerCase() === 'true');
}

function directionImputationReason(study) {
    if (!directionIsImputed(study)) return '';
    const reason = String(study.direction_imputation_reason || study.effect_direction_imputation_reason || '').trim();
    if (reason && !['na', 'n/a', '-', 'none'].includes(reason.toLowerCase())) return reason;
    const comparison = study.comparison || study.comparison_type || 'high vs low / yes vs no';
    return uiText('Assumed {comparison}; direction was not explicit in the article.', { comparison });
}

function appendDirectionImputationNotice(container, study, showReason = false) {
    if (!container || !directionIsImputed(study)) return;
    const reason = directionImputationReason(study);
    const badge = document.createElement('span');
    badge.className = 'direction-imputed-badge';
    badge.textContent = uiText('Direction imputed');
    badge.title = reason;
    badge.tabIndex = 0;
    badge.setAttribute('aria-label', `${uiText('Direction imputed')}: ${reason}`);
    container.appendChild(badge);
    if (showReason) {
        const explanation = document.createElement('span');
        explanation.className = 'direction-imputation-reason notranslate';
        explanation.setAttribute('translate', 'no');
        explanation.textContent = reason;
        container.appendChild(explanation);
    }
}
let reviewStoreWarningShown = false;

// Global Error Handler for Debugging
window.onerror = function (msg, url, line, col, error) {
    console.error("Global Error:", msg, "at", url, ":", line);
    const errorMsg = document.getElementById('error-message');
    if (errorMsg) {
        errorMsg.textContent = uiText('JavaScript Error: {message} (at line {line})', { message: msg, line });
        errorMsg.classList.remove('hidden');
    }
};

document.addEventListener('DOMContentLoaded', async () => {
    console.log("MetaBreath JS Loaded");

    // Elements
    const elements = {
        outcome: document.getElementById('outcome'),
        stageFilterContainer: document.getElementById('stage-filter-container'),
        exposure: document.getElementById('exposure'),
        exposureOptions: document.getElementById('exposure-options'),
        disease: document.getElementById('disease'),
        analyzeBtn: document.getElementById('analyze-btn'),
        updateBtn: document.getElementById('update-btn'),
        loading: document.getElementById('loading'),
        results: document.getElementById('results'),
        errorMsg: document.getElementById('error-message'),
        filterTiming: document.getElementById('filter-timing'),
        filterSmokingStatus: document.getElementById('filter-smoking-status'),
        filterEthnicity: document.getElementById('filter-ethnicity'),
        filterGender: document.getElementById('filter-gender'),
        filterMinCases: document.getElementById('filter-min-cases'),
        filterStage: document.getElementById('filter-stage'),
        filterQuality: document.getElementById('filter-quality'),
        filterMeasure: document.getElementById('filter-measure'),
        filterExposureType: document.getElementById('filter-exposure-type'),
        selectAllCheckbox: document.getElementById('select-all-checkbox'),
        selectAllBtn: document.getElementById('select-all-btn'),
        exportStudiesBtn: document.getElementById('export-studies-btn'),
        deselectAllBtn: document.getElementById('deselect-all-btn'),
        studiesTbody: document.querySelector('#studies-table tbody'),
        forestPlot: document.getElementById('forest-plot'),
        funnelPlot: document.getElementById('funnel-plot'),
        headlineResult: document.getElementById('headline-result'),
        pooledEs: document.getElementById('pooled-es'),
        pooledCi: document.getElementById('pooled-ci'),
        interpretation: document.getElementById('interpretation'),
        lastUpdated: document.getElementById('last-updated'),
        heterogeneityStats: document.getElementById('heterogeneity-stats'),
        valI2: document.getElementById('val-i2'),
        valTau2: document.getElementById('val-tau2'),
        valEggers: document.getElementById('val-eggers'),
        funnelInterpretation: document.getElementById('funnel-interpretation'),
        resultsInterpretation: document.getElementById('results-interpretation'),
        influenceSection: document.getElementById('influence-section'),
        baujatPlot: document.getElementById('baujat-plot'),
        looTbody: document.getElementById('loo-tbody'),
        synonymsBox: document.getElementById('synonyms-box'),
        synonymsPills: document.getElementById('synonyms-pills'),
        savedResultsStatus: document.getElementById('saved-results-status'),
        scopeSummaryLink: document.getElementById('scope-summary-link'),
        displayMeasure: document.getElementById('display-measure'),
        pooledLabel: document.getElementById('pooled-label'),
        pooledPowerAnalysis: document.getElementById('pooled-power-analysis'),
        pooledIncidence: document.getElementById('pooled-incidence'),
        estimatedRiskPercent: document.getElementById('estimated-risk-percent'),
        pooledPowerEsText: document.getElementById('pooled-power-es-text'),
        pooledPowerNTotal: document.getElementById('pooled-power-n-total'),
        pooledPowerCases: document.getElementById('pooled-power-cases'),
        powerAlpha: document.getElementById('power-alpha'),
        powerValue: document.getElementById('power-value'),
        powerSides: document.getElementById('power-sides'),
        powerEffect: document.getElementById('power-effect'),
        powerArms: document.getElementById('power-arms'),
        powerTextDisplay: document.getElementById('power-text-display'),
        alphaTextDisplay: document.getElementById('alpha-text-display'),
        sidesTextDisplay: document.getElementById('sides-text-display'),
        piContainer: document.getElementById('pi-container'),
        pooledPi: document.getElementById('pooled-pi'),
        pooledPowerPerGroup: document.getElementById('pooled-power-per-group')
    };
    let lastKeepLatestCohort = window.AnalysisSettings?.get().keep_latest_cohort || false;
    let lastIncludePreprints = window.AnalysisSettings?.get().include_preprints || false;
    window.addEventListener('analysissettingsready', () => {lastKeepLatestCohort=window.AnalysisSettings.get().keep_latest_cohort;lastIncludePreprints=window.AnalysisSettings.get().include_preprints;updateBaselineIncidence();});
    window.addEventListener('analysissettingschange', () => {
        const keepLatest = window.AnalysisSettings.get().keep_latest_cohort;
        const includePreprints = window.AnalysisSettings.get().include_preprints;
        const preprintSourceChanged=includePreprints!==lastIncludePreprints;
        if (keepLatest !== lastKeepLatestCohort || includePreprints !== lastIncludePreprints) {
            lastKeepLatestCohort = keepLatest;
            lastIncludePreprints = includePreprints;
            if ((preprintSourceChanged && selectedDiseaseValue() && selectedExposureValue()) || allStudies.length || (elements.loading && !elements.loading.classList.contains('hidden'))) {runAnalysis();return;}
        }
        updateBaselineIncidence();
        if (currentStudies.length) {
            refreshCaseSelection();
            if (elements.updateBtn) {elements.updateBtn.disabled = false;elements.updateBtn.click();}
        } else if (elements.loading && !elements.loading.classList.contains('hidden')) runAnalysis();
    });


    function meetsDefaultJbiThreshold(study) {
        const rating = String(study['Quality Score'] || '').trim().toLowerCase();
        return rating === 'good' || rating === 'moderate';
    }

    function isPrimaryPoolingEstimate(study) {
        const value = study['Primary Estimate'];
        if (value === undefined || value === null || String(value).trim() === '') return true;
        return !['false', '0', 'no'].includes(String(value).trim().toLowerCase());
    }

    function canonicalEffectMeasure(value) {
        const effectType = String(value || '')
            .toUpperCase()
            .replace(/[^A-Z]+/g, ' ')
            .trim();
        const aliases = {
            'RISK RATIO': 'RR',
            'RELATIVE RISK': 'RR',
            'INCIDENCE RATE RATIO': 'IRR',
            'ODDS RATIO': 'OR',
            'HAZARD RATIO': 'HR'
        };
        return aliases[effectType] || effectType;
    }

    function hasEligibleEffectMeasurement(study) {
        const eligibleType = ['RR', 'IRR', 'OR', 'HR']
            .includes(canonicalEffectMeasure(study['Effect Type']));
        const effect = Number(study['Effect Size']);
        const lower = Number(study['Lower CI']);
        const upper = Number(study['Upper CI']);
        return eligibleType && effect > 0 && lower > 0 && upper > lower && lower <= effect && effect <= upper;
    }

    function itemizedJbiEntries(study) {
        if (!study.JBI || typeof study.JBI !== 'object' || Array.isArray(study.JBI)) return [];
        return Object.entries(study.JBI)
            .filter(([question]) => /^q\d+$/i.test(question))
            .sort(([a], [b]) => {
                const numberA = parseInt(a.replace(/[^0-9]/g, '')) || 0;
                const numberB = parseInt(b.replace(/[^0-9]/g, '')) || 0;
                return numberA - numberB;
            })
            .map(([question, answer]) => ({
                question: question.toUpperCase(),
                answer: String(answer || 'Unclear')
            }));
    }

    const jbiTooltip = document.createElement('div');
    jbiTooltip.className = 'jbi-tooltip';
    jbiTooltip.id = 'jbi-item-tooltip';
    jbiTooltip.setAttribute('role', 'tooltip');
    jbiTooltip.hidden = true;
    document.body.appendChild(jbiTooltip);

    function hideJbiTooltip() {
        jbiTooltip.hidden = true;
        jbiTooltip.replaceChildren();
    }

    function showJbiTooltip(anchor, qualityScore, entries) {
        jbiTooltip.replaceChildren();

        const heading = document.createElement('div');
        heading.className = 'jbi-tooltip-heading';
        heading.textContent = uiText('JBI Assessment:');
        jbiTooltip.appendChild(heading);

        const rating = document.createElement('div');
        rating.className = 'jbi-tooltip-rating';
        rating.textContent = uiText('Overall rating: {rating}', { rating: uiText(qualityScore) });
        jbiTooltip.appendChild(rating);

        if (entries.length) {
            const list = document.createElement('dl');
            list.className = 'jbi-tooltip-list';
            entries.forEach((entry) => {
                const question = document.createElement('dt');
                question.textContent = entry.question;
                const answer = document.createElement('dd');
                answer.textContent = uiText(entry.answer);
                list.append(question, answer);
            });
            jbiTooltip.appendChild(list);
        } else {
            const unavailable = document.createElement('div');
            unavailable.className = 'jbi-tooltip-unavailable';
            unavailable.textContent = uiText('Itemized JBI assessment is unavailable.');
            jbiTooltip.appendChild(unavailable);
        }

        jbiTooltip.hidden = false;
        jbiTooltip.style.visibility = 'hidden';
        const anchorRect = anchor.getBoundingClientRect();
        const tooltipRect = jbiTooltip.getBoundingClientRect();
        const margin = 8;
        const left = Math.min(
            window.innerWidth - tooltipRect.width - margin,
            Math.max(margin, anchorRect.left + (anchorRect.width - tooltipRect.width) / 2)
        );
        let top = anchorRect.bottom + margin;
        if (top + tooltipRect.height > window.innerHeight - margin) {
            top = Math.max(margin, anchorRect.top - tooltipRect.height - margin);
        }
        jbiTooltip.style.left = `${left}px`;
        jbiTooltip.style.top = `${top}px`;
        jbiTooltip.style.visibility = 'visible';
    }
    let exposures = [];
    let exposureCatalog = [];
    let cachedExposuresByScope = null;
    let refreshAvailableExposures = () => {};

    function selectedExposureValue() {
        if (!elements.exposure) return '';
        const stored = elements.exposure.dataset.canonicalExposure;
        if (stored) return stored;
        const visibleValue = elements.exposure.value.trim();
        const resolved = exposures.find((exposure) => (
            exposure.toLowerCase() === visibleValue.toLowerCase()
            || exposureDisplayText(exposure).toLowerCase() === visibleValue.toLowerCase()
        ));
        return resolved || visibleValue;
    }

    function setSelectedExposure(canonicalExposure) {
        if (!elements.exposure) return;
        const canonical = String(canonicalExposure || '').trim();
        if (!canonical) {
            delete elements.exposure.dataset.canonicalExposure;
            elements.exposure.value = '';
            return;
        }
        elements.exposure.dataset.canonicalExposure = canonical;
        elements.exposure.value = exposureDisplayText(canonical);
    }

    function localizedAnalysisLabel(value) {
        const raw = String(value || '').trim();
        if (!raw) return raw;
        const normalized = raw.replace(/_/g, ' ').replace(/\s+/g, ' ').trim();
        const exposureMatch = exposures.find((exposure) => (
            exposure.toLowerCase() === normalized.toLowerCase()
        ));
        if (exposureMatch) return exposureDisplayText(exposureMatch);

        const candidates = [raw, normalized];
        if (normalized) {
            candidates.push(normalized.charAt(0).toUpperCase() + normalized.slice(1).toLowerCase());
        }
        for (const candidate of candidates) {
            const translated = uiText(candidate);
            if (translated !== candidate) return translated;
        }
        return normalized;
    }

    function headlineDirection(measure, increased) {
        if (measure === 'OR') return uiText(increased ? 'increased odds' : 'decreased odds');
        if (measure === 'HR') return uiText(increased ? 'increased hazard' : 'decreased hazard');
        return uiText(increased ? 'increased risk' : 'decreased risk');
    }

    function resultsDirection(measure, increased) {
        if (measure === 'OR') return uiText(increased ? 'higher odds' : 'lower odds');
        if (measure === 'HR') return uiText(increased ? 'higher hazard' : 'lower hazard');
        return uiText(increased ? 'higher risk' : 'lower risk');
    }

    function heterogeneityInterpretation(i2, includeBetweenStudy) {
        let level;
        let implication;
        if (i2 < 25) {
            level = includeBetweenStudy ? 'low between-study heterogeneity' : 'low heterogeneity';
            implication = 'indicating consistent findings across the included studies';
        } else if (i2 < 50) {
            level = includeBetweenStudy ? 'moderate between-study heterogeneity' : 'moderate heterogeneity';
            implication = 'suggesting some variability in the results across studies';
        } else if (i2 < 75) {
            level = includeBetweenStudy ? 'substantial between-study heterogeneity' : 'substantial heterogeneity';
            implication = 'reflecting considerable variability across studies';
        } else {
            level = includeBetweenStudy ? 'very high between-study heterogeneity' : 'very high heterogeneity';
            implication = 'reflecting highly inconsistent results across studies';
        }
        return { level: uiText(level), implication: uiText(implication) };
    }

    function renderHeadlineInterpretation(measure, es, low, upp) {
        if (!elements.interpretation || !lastHeadlineData || !lastHeadlineData.interpretation) return;
        elements.interpretation.classList.remove('notranslate');
        elements.interpretation.removeAttribute('translate');

        const original = String(lastHeadlineData.interpretation);

        if (/statistically significant/i.test(original)) {
            // The server determines significance from the unrounded estimate.
            // Preserve that decision instead of recalculating it from the
            // two-decimal CI displayed in the browser.
            const isSignificant = !/not statistically significant/i.test(original);
            if (!isSignificant) {
                elements.interpretation.textContent = uiText('Not statistically significant');
                return;
            }
            const increased = /increased/i.test(original) || (!/decreased/i.test(original) && es > 1);
            elements.interpretation.textContent = uiText('Statistically significant ({direction})', {
                direction: headlineDirection(measure, increased)
            });
            return;
        }

        elements.interpretation.textContent = uiText(original);
    }

    function renderResultsInterpretation(measure, es, low, upp) {
        if (!elements.resultsInterpretation || !lastHeadlineData) return;
        elements.resultsInterpretation.classList.remove('notranslate');
        elements.resultsInterpretation.removeAttribute('translate');

        const original = String(lastHeadlineData.results_interpretation || '');
        elements.resultsInterpretation.style.display = original ? 'block' : 'none';
        if (!original) {
            elements.resultsInterpretation.textContent = '';
            return;
        }

        if (!/^The pooled analysis of \d+ studies yielded/i.test(original)) {
            elements.resultsInterpretation.textContent = uiText(original);
            return;
        }

        const i2 = Number(lastHeadlineData.i2);
        if (![es, low, upp, i2].every(Number.isFinite)) {
            elements.resultsInterpretation.textContent = uiText(original);
            return;
        }

        const countMatch = original.match(/^The pooled analysis of (\d+) studies/i);
        const count = countMatch ? countMatch[1] : String(lastHeadlineStudyCount || '');
        // The saved interpretation reflects the server's unrounded test;
        // displayed CI limits may round to exactly 1.00.
        const isSignificant = !/indicating no statistically significant association/i.test(original);
        const increased = es > 1;
        // Keep the labels tied to the analysis response. A user may edit the
        // controls before changing language or effect measure.
        const exposure = localizedAnalysisLabel(
            lastAnalysisContext ? lastAnalysisContext.exposure : selectedExposureValue()
        );
        const disease = localizedAnalysisLabel(
            lastAnalysisContext ? lastAnalysisContext.disease : selectedDiseaseValue()
        );
        const common = {
            count,
            estimate: es.toFixed(2),
            low: low.toFixed(2),
            high: upp.toFixed(2),
            exposure,
            disease,
            i2: i2.toFixed(2)
        };

        if (isSignificant) {
            const heterogeneity = heterogeneityInterpretation(i2, true);
            common.direction = resultsDirection(measure, increased);
            common.heterogeneity = heterogeneity.level;
            common.implication = heterogeneity.implication;
            const template = i2 >= 50
                ? 'The pooled analysis of {count} studies yielded an overall effect size of {estimate} (95% CI: {low}–{high}), suggesting that {exposure} is associated with a {direction} of {disease}. However, this association should be interpreted with caution, as there was {heterogeneity} (I² = {i2}%), {implication}.'
                : 'The pooled analysis of {count} studies yielded an overall effect size of {estimate} (95% CI: {low}–{high}), suggesting that {exposure} is associated with a {direction} of {disease}. These findings were supported by {heterogeneity} (I² = {i2}%), {implication}.';
            elements.resultsInterpretation.textContent = uiText(template, common);
            return;
        }

        const heterogeneity = heterogeneityInterpretation(i2, false);
        common.relationship = uiText(increased ? 'positive' : 'inverse');
        common.heterogeneity = heterogeneity.level;
        common.implication = heterogeneity.implication;
        elements.resultsInterpretation.textContent = uiText(
            'The pooled analysis of {count} studies yielded an effect size of {estimate} (95% CI: {low}–{high}), indicating no statistically significant association between {exposure} and {disease}. Although the point estimate suggests a potential {relationship} relationship, the confidence interval includes the null. These findings were accompanied by {heterogeneity} (I² = {i2}%), {implication}.',
            common
        );
    }

    function renderFunnelInterpretation() {
        if (!elements.funnelInterpretation || !lastHeadlineData) return;
        elements.funnelInterpretation.classList.remove('notranslate');
        elements.funnelInterpretation.removeAttribute('translate');
        const original = String(lastHeadlineData.funnel_interpretation || '');
        if (!original) {
            elements.funnelInterpretation.textContent = uiText('No interpretation available.');
            return;
        }

        const hasStudyCount = lastHeadlineStudyCount !== null
            && Number.isFinite(Number(lastHeadlineStudyCount));
        const studyCount = Number(lastHeadlineStudyCount);
        const hasEggerP = lastHeadlineData.eggers_p !== null
            && lastHeadlineData.eggers_p !== undefined
            && String(lastHeadlineData.eggers_p).trim() !== ''
            && Number.isFinite(Number(lastHeadlineData.eggers_p));
        const exposure = localizedAnalysisLabel(
            lastAnalysisContext ? lastAnalysisContext.exposure : selectedExposureValue()
        );
        const disease = localizedAnalysisLabel(
            lastAnalysisContext ? lastAnalysisContext.disease : selectedDiseaseValue()
        );
        if (hasStudyCount && studyCount < 10) {
            elements.funnelInterpretation.textContent = uiText(
                'Egger’s test was not performed because fewer than 10 studies were available. With a small number of studies, the test generally has insufficient power to reliably detect funnel plot asymmetry.'
            );
            return;
        }
        if (hasStudyCount && !hasEggerP) {
            elements.funnelInterpretation.textContent = uiText(
                'Egger’s test could not be reliably estimated for this meta-analysis.'
            );
            return;
        }
        if (hasStudyCount && hasEggerP) {
            const p = Number(lastHeadlineData.eggers_p).toFixed(4);
            const template = Number(lastHeadlineData.eggers_p) < 0.05
                ? 'Egger’s test indicates significant funnel plot asymmetry (p={p}) for the meta-analysis of {exposure} and {disease}. This finding suggests the presence of small-study effects, which may arise from publication bias or other sources of heterogeneity related to study size. The pooled estimate should therefore be interpreted with appropriate caution.'
                : 'Egger’s test does not indicate significant funnel plot asymmetry (p={p}) for the meta-analysis of {exposure} and {disease}. There is no statistical evidence of small-study effects based on this test, although the absence of significance does not rule out publication bias.';
            elements.funnelInterpretation.textContent = uiText(template, {
                p, exposure, disease
            });
            return;
        }

        let match = original.match(
            /^Egger's test indicates no significant funnel plot asymmetry \(p=([^)]*)\)\. The distribution of studies appears symmetric, suggesting a lower risk of publication bias\.$/i
        );
        if (match) {
            elements.funnelInterpretation.textContent = uiText(
                "Egger's test indicates no significant funnel plot asymmetry (p={p}). The distribution of studies appears symmetric, suggesting a lower risk of publication bias.",
                { p: match[1] }
            );
            return;
        }

        match = original.match(
            /^The significant funnel plot asymmetry \(Egger's p=([^)]*)\) indicates substantial publication bias in this meta-analysis on (.+) and (.+)\. This specific pattern suggests that smaller studies with smaller or null effects may be underrepresented, compromising the reliability of the pooled estimate and potentially leading to an overestimation of the true association\.$/i
        );
        if (match) {
            elements.funnelInterpretation.textContent = uiText(
                "The significant funnel plot asymmetry (Egger's p={p}) indicates substantial publication bias in this meta-analysis on {exposure} and {disease}. This specific pattern suggests that smaller studies with smaller or null effects may be underrepresented, compromising the reliability of the pooled estimate and potentially leading to an overestimation of the true association.",
                {
                    p: match[1],
                    exposure: localizedAnalysisLabel(match[2]),
                    disease: localizedAnalysisLabel(match[3])
                }
            );
            return;
        }

        match = original.match(/^Egger's test p-value: (.+)\.$/i);
        if (match) {
            elements.funnelInterpretation.textContent = uiText("Egger's test p-value: {p}.", { p: match[1] });
            return;
        }

        match = original.match(/^Formal Egger's testing requires at least (\d+) eligible studies\.$/i);
        if (match) {
            elements.funnelInterpretation.textContent = uiText(
                "Formal Egger's testing requires at least {count} eligible studies.",
                { count: match[1] }
            );
            return;
        }

        match = original.match(/^Egger’s test is generally not recommended when fewer than (\d+) studies are available\.$/i);
        if (match) {
            elements.funnelInterpretation.textContent = uiText(
                'Egger’s test is generally not recommended when fewer than {count} studies are available.',
                { count: match[1] }
            );
            return;
        }

        if (/^Insufficient studies to perform formal publication bias testing\.$/i.test(original)) {
            elements.funnelInterpretation.textContent = uiText(
                'Insufficient studies to perform formal publication bias testing.'
            );
            return;
        }

        if (/^Egger's test could not be estimated from the available studies\.$/i.test(original)) {
            elements.funnelInterpretation.textContent = uiText(
                "Egger's test could not be estimated from the available studies."
            );
            return;
        }

        if (/^No interpretation available\.$/i.test(original)) {
            elements.funnelInterpretation.textContent = uiText('No interpretation available.');
            return;
        }

        elements.funnelInterpretation.textContent = uiText(original);
    }

    window.addEventListener('metabreath:languagechange', () => {
        if (!elements.exposure) return;
        const canonical = elements.exposure.dataset.canonicalExposure;
        if (canonical) setSelectedExposure(canonical);
        refreshAvailableExposures();
        if (elements.exposureOptions && elements.exposureOptions.style.display === 'block') {
            elements.exposure.dispatchEvent(new Event('input'));
        }
    });

    // Verify critical elements
    for (const [name, el] of Object.entries(elements)) {
        if (!el && !['stageFilterContainer', 'funnelPlot'].includes(name)) {
            console.warn(`Critical element missing: ${name}`);
        }
    }

    // Initialize Last Updated - removed default call to avoid showing current time on load

    // Toggle Stage Filter
    function toggleStageFilter() {
        if (!elements.outcome || !elements.stageFilterContainer) return;
        const outcome = elements.outcome.value;
        if (outcome === 'Incidence') {
            elements.stageFilterContainer.classList.add('hidden');
            elements.stageFilterContainer.style.display = 'none';
        } else {
            elements.stageFilterContainer.classList.remove('hidden');
            elements.stageFilterContainer.style.display = 'block';
        }
    }

    if (elements.outcome) {
        elements.outcome.addEventListener('change', toggleStageFilter);
        toggleStageFilter();
    }

    // Exposure Input Handling
    if (elements.exposure) {
        setSelectedExposure(new URL(location.href).searchParams.get('exposure') || 'Vitamin A');

        let synonymsMap = {}; // { "soy": {core: "...", downstream: "..."}, ... }
        let isReadOnly = false;
        let cachedExposures = [];

        function safePathComponent(val) {
            return (val || '').toLowerCase()
                .replace(/[^a-z0-9]/g, '_')
                .replace(/_+/g, '_')
                .replace(/(^_|_$)/g, '');
        }

        try {
            const [expRes, synRes, configRes] = await Promise.all([
                fetch('/api/exposures'),
                fetch('/api/synonyms'),
                fetch('/api/config')
            ]);
            if (expRes.ok) {
                exposureCatalog = await expRes.json();
                exposures = exposureCatalog.slice();
            }
            if (synRes.ok) synonymsMap = await synRes.json();
            if (configRes.ok) {
                const configData = await configRes.json();
                isReadOnly = configData.read_only;
                cachedExposures = Array.isArray(configData.cached_exposures)
                    ? configData.cached_exposures
                    : [];
                cachedExposuresByScope = (
                    configData.cached_exposures_by_scope
                    && typeof configData.cached_exposures_by_scope === 'object'
                ) ? configData.cached_exposures_by_scope : null;
                if (configData.last_updated) {
                    updateLastUpdated(configData.last_updated);
                }
            }
        } catch (e) {
            console.error("Error fetching exposures/synonyms/config:", e);
        }

        if (isReadOnly && !cachedExposuresByScope && cachedExposures.length) {
            // Compatibility fallback for an older server: use exact slugs only.
            const cachedKeys = new Set(cachedExposures.map(safePathComponent));
            exposures = exposureCatalog.filter(exposure => cachedKeys.has(safePathComponent(exposure)));
        }

        refreshAvailableExposures = () => {
            const option = selectedDiseaseOption();
            const scopeKey = option ? option.dataset.scopeKey : '';
            const disease = selectedDiseaseValue();
            let available = exposures;

            if (isReadOnly && cachedExposuresByScope) {
                const savedLabels = Array.isArray(cachedExposuresByScope[scopeKey])
                    ? cachedExposuresByScope[scopeKey]
                    : [];
                const catalogByName = new Map(
                    exposureCatalog.map(exposure => [exposure.toLowerCase(), exposure])
                );
                available = savedLabels.map(label => (
                    catalogByName.get(String(label).toLowerCase()) || String(label)
                ));
                exposures = available;

                const current = selectedExposureValue();
                const currentMatch = available.find(exposure => (
                    exposure.toLowerCase() === String(current || '').toLowerCase()
                ));
                setSelectedExposure(currentMatch || available[0] || '');
                elements.exposure.disabled = available.length === 0;
                if (elements.analyzeBtn) elements.analyzeBtn.disabled = available.length === 0;
                elements.exposure.placeholder = available.length
                    ? uiText('Choose a saved exposure')
                    : uiText('No saved exposures for this disease');

                if (elements.savedResultsStatus) {
                    elements.savedResultsStatus.textContent = available.length
                        ? uiText('{count} saved exposure result sets are available for {disease}.', {
                            count: available.length,
                            disease: uiText(disease)
                        })
                        : uiText('No saved exposure results are available for {disease}.', {
                            disease: uiText(disease)
                        });
                }
            }

            if (elements.scopeSummaryLink) {
                const summaryUrl = new URL('/summary', location.href);
                summaryUrl.searchParams.set('scope', scopeKey);
                summaryUrl.searchParams.set('include_subexposures', window.includeSubexposuresMode ? window.includeSubexposuresMode() : 'yes');
                const language = new URL(location.href).searchParams.get('lang');
                if (language) summaryUrl.searchParams.set('lang', language);
                elements.scopeSummaryLink.href = summaryUrl.pathname + summaryUrl.search;
            }
            syncSmokingScopeLinks();
            updateSynonymsBox(selectedExposureValue());
        };

        // Summary links select only an installed disease and a saved exposure.
        const evidenceLink = new URLSearchParams(location.search);
        const linkedScope = evidenceLink.get('scope');
        const linkedDisease = Array.from(elements.disease?.options || []).find(option =>
            option.dataset.scopeKey === linkedScope || option.value === evidenceLink.get('disease'));
        if (linkedDisease) elements.disease.value = linkedDisease.value;
        refreshAvailableExposures();
        const linkedExposure = exposures.find(value => safePathComponent(value) === safePathComponent(evidenceLink.get('exposure')));
        if (linkedExposure) {
            setSelectedExposure(linkedExposure);
            updateBaselineIncidence();
            if (evidenceLink.get('load') === '1') {
                // Run after the rest of this page's controls have initialized.
                setTimeout(() => runAnalysis(), 0);
            }
        }

        // Show synonyms for current exposure value on load
        updateSynonymsBox(selectedExposureValue());

        function getSynEntry(val) {
            const lc = (val || '').toLowerCase().trim();
            // 1. Direct match with key
            let matchKey = Object.keys(synonymsMap).find(k => k.toLowerCase() === lc);

            // 2. Resolve to canonical key if the value is listed inside any core synonym list
            if (!matchKey) {
                matchKey = Object.keys(synonymsMap).find(k => {
                    const entry = synonymsMap[k];
                    if (!entry || !entry.core) return false;
                    const coreTerms = entry.core.split(',').map(t => t.trim().toLowerCase());
                    return coreTerms.includes(lc);
                });
            }

            // 3. Fallback to substring matching
            if (!matchKey) {
                matchKey = Object.keys(synonymsMap).find(k => lc.includes(k.toLowerCase()) || k.toLowerCase().includes(lc));
            }

            if (!matchKey) return null;
            const entry = synonymsMap[matchKey];
            return entry;
        }

        function cleanAndNormalizeTerms(terms, val) {
            const seen = new Set();
            const result = [];

            // Helper to clean apostrophes and trim
            const clean = (s) => (s || '').replace(/[’â€™Ã¢â‚¬â„¢]/g, "'").trim().toLowerCase();
            const valClean = clean(val);

            terms.forEach(term => {
                const cleaned = clean(term);
                if (!cleaned || cleaned === valClean || seen.has(cleaned)) {
                    return;
                }
                seen.add(cleaned);

                // Capitalize the term nicely for display
                let formatted = term.split(' ').map(w => w.charAt(0).toUpperCase() + w.slice(1)).join(' ');

                // Keep some special acronyms uppercase
                if (formatted.toLowerCase() === '5-htp') formatted = '5-HTP';
                else if (formatted.toLowerCase() === 'bcaas') formatted = 'BCAAs';
                else if (formatted.toLowerCase() === 'cbd') formatted = 'CBD';
                else if (formatted.toLowerCase() === 'hmb') formatted = 'HMB';
                else if (formatted.toLowerCase() === 'msm') formatted = 'MSM';
                else if (formatted.toLowerCase() === 'nac') formatted = 'NAC';

                result.push(formatted);
            });

            return result;
        }

        function updateSynonymsBox(val) {
            if (!elements.synonymsBox || !elements.synonymsPills) return;
            const entry = getSynEntry(val);
            if (!entry && !val) {
                elements.synonymsBox.style.display = 'none';
                return;
            }

            const primaryVal = val.trim();
            const primaryDisplay = exposureDisplayText(primaryVal).trim();
            const rawSynonyms = entry && entry.core ? entry.core.split(',') : [];
            const excludedPrimaryTerms = new Set([
                exposureDisplayName(primaryVal).toLowerCase(),
                primaryDisplay.toLowerCase()
            ]);
            const cleanedSynonyms = cleanAndNormalizeTerms(rawSynonyms, primaryVal)
                .filter(term => !excludedPrimaryTerms.has(term.toLowerCase()));
            const coreTerms = [primaryDisplay].concat(cleanedSynonyms);

            const rawDownstream = entry && entry.downstream ? entry.downstream.split(',') : [];
            const downstreamTerms = cleanAndNormalizeTerms(rawDownstream, primaryVal);

            const corePills = coreTerms.map((t, i) => `<span style="
                display:inline-block; padding: 3px 10px; border-radius: 20px;
                font-size: 0.8rem; font-weight: ${i === 0 ? 700 : 400};
                background: rgba(var(--primary-rgb), ${i === 0 ? '0.15' : '0.06'});
                border: 1px solid rgba(var(--primary-rgb), ${i === 0 ? '0.45' : '0.2'});
                color: #333;
            ">${t}</span>`).join('');

            const downstreamPills = downstreamTerms.map(t => `<span style="
                display:inline-block; padding: 3px 10px; border-radius: 20px;
                font-size: 0.8rem; font-weight: 400;
                background: rgba(100,100,100,0.07);
                border: 1px solid rgba(150,150,150,0.35);
                color: #555;
            ">${t}</span>`).join('');

            elements.synonymsPills.innerHTML = corePills + (downstreamPills ? '<span style="font-size:0.7rem;color:#999;align-self:center;padding:0 4px;">|</span>' + downstreamPills : '');
            elements.synonymsBox.style.display = (coreTerms.length > 0 || downstreamTerms.length > 0) ? 'block' : 'none';
        }

        function getDropdownMatches(val) {
            if (!val) return exposures.map(e => ({ label: e, value: e, hint: null }));

            const lc = val.toLowerCase();
            const results = [];
            const seen = new Set();

            exposures.forEach(exp => {
                if (exp.toLowerCase().includes(lc) || exposureDisplayText(exp).toLowerCase().includes(lc)) {
                    results.push({ label: exp, value: exp, hint: null });
                    seen.add(exp.toLowerCase());
                }
            });

            // Also match against synonyms
            Object.entries(synonymsMap).forEach(([key, entry]) => {
                if (!entry) return;
                const synStr = typeof entry === 'string' ? entry : [entry.core, entry.downstream].filter(Boolean).join(',');
                const syns = synStr.split(',').map(s => s.trim()).filter(Boolean);
                const matchedSyn = syns.find(s => s.toLowerCase().includes(lc));
                if (!matchedSyn) return;

                // Find the canonical exposure name (case-insensitive key match)
                const canonical = exposures.find(e => e.toLowerCase() === key.toLowerCase());
                if (!canonical) return;
                if (!seen.has(canonical.toLowerCase())) {
                    results.push({ label: canonical, value: canonical, hint: matchedSyn });
                    seen.add(canonical.toLowerCase());
                }
            });

            return results;
        }

        elements.exposure.addEventListener('input', () => {
            const val = elements.exposure.value;
            const stored = elements.exposure.dataset.canonicalExposure;
            if (stored && val.trim().toLowerCase() !== stored.toLowerCase()
                && val.trim().toLowerCase() !== exposureDisplayText(stored).toLowerCase()) {
                delete elements.exposure.dataset.canonicalExposure;
            }
            updateSynonymsBox(selectedExposureValue());
            const matches = getDropdownMatches(val.toLowerCase ? val : val);

            if (elements.exposureOptions) {
                elements.exposureOptions.innerHTML = '';
                if (matches.length > 0) {
                    matches.forEach(match => {
                        const div = document.createElement('div');
                        if (match.hint) {
                            div.innerHTML = `${exposureDisplayText(match.label)} <span style="font-size:0.8em; opacity:0.65; font-style:italic;">— ${match.hint}</span>`;
                        } else {
                            div.textContent = exposureDisplayText(match.label);
                        }
                        div.addEventListener('click', () => {
                            setSelectedExposure(match.value);
                            elements.exposureOptions.style.display = 'none';
                            updateSynonymsBox(match.value);
                        });
                        elements.exposureOptions.appendChild(div);
                    });
                    elements.exposureOptions.style.display = 'block';
                } else {
                    elements.exposureOptions.style.display = 'none';
                }
            }
        });

        elements.exposure.addEventListener('focus', () => {
            elements.exposure.dispatchEvent(new Event('input'));
        });

        document.addEventListener('click', (e) => {
            if (elements.exposureOptions && !elements.exposure.contains(e.target) && !elements.exposureOptions.contains(e.target)) {
                elements.exposureOptions.style.display = 'none';
            }
        });
    }

    // Select All Logic (Fixed Nesting)
    if (elements.selectAllCheckbox) {
        elements.selectAllCheckbox.addEventListener('change', (e) => {
            const checkboxes = document.querySelectorAll('.study-checkbox:not(:disabled)');
            checkboxes.forEach(cb => cb.checked = e.target.checked);
        });
    }

    // Delegated Change Listener for Study Checkboxes
    document.addEventListener('change', (e) => {
        if (e.target && e.target.classList.contains('study-checkbox')) {
            if (elements.selectAllCheckbox) {
                const checkboxes = document.querySelectorAll('.study-checkbox:not(:disabled)');
                const checkedCount = Array.from(checkboxes).filter(cb => cb.checked).length;
                elements.selectAllCheckbox.checked = checkedCount === checkboxes.length;
                elements.selectAllCheckbox.indeterminate = checkedCount > 0 && checkedCount < checkboxes.length;
            }
        }
    });

    function firstStudyValue(study, keys) {
        for (const key of keys) {
            const value = study[key];
            if (value !== undefined && value !== null && String(value).trim()) {
                return String(value).trim();
            }
        }
        return '';
    }

    function studyIdentifier(study, type) {
        const isPmcid = type === 'PMCID';
        const direct = firstStudyValue(study, isPmcid
            ? ['PMCID', 'pmcid', 'PMC ID', 'pmc_id']
            : ['PMID', 'pmid']);
        const searchable = [
            direct,
            study.Study,
            study.Reference,
            study.Link,
            study.full_text_url,
            study['Full Text Link']
        ].filter(Boolean).join(' ');
        if (isPmcid) {
            const match = searchable.match(/\bPMC\s*:?\s*(\d+)\b/i);
            if (match) return `PMC${match[1]}`;
            return /^\d+$/.test(direct) ? `PMC${direct}` : '';
        }
        if (direct) {
            const directMatch = direct.match(/\d+/);
            if (directMatch) return directMatch[0];
        }
        const match = searchable.match(/(?:\bPMID\s*:?\s*|pubmed\.ncbi\.nlm\.nih\.gov\/)(\d+)\b/i);
        return match ? match[1] : '';
    }

    function csvCell(value) {
        let text = value === undefined || value === null ? '' : String(value);
        if (/^[\s]*[=+@]/.test(text) || (/^[\s]*-/.test(text) && Number.isNaN(Number(text)))) {
            text = `'${text}`;
        }
        return `"${text.replace(/"/g, '""')}"`;
    }

    function exportStudiesToCsv() {
        if (!currentStudies.length) {
            alert(uiText('No studies to export.'));
            return;
        }
        const canEstimateCases = !elements.filterSmokingStatus || elements.filterSmokingStatus.value === 'all'
            || window.AnalysisSettings.get().baseline_source === 'manual';
        const hasPreprints=currentStudies.some(study=>study.preprint_derived===true);
        const columns = [
            'Include subexposures', 'Smoking status scope', 'Ethnicity scope', 'Gender scope', 'Source exposure',
            'Row', 'Record ID', 'Selected', 'Study', 'PMID', 'PMCID', 'Effect Type', 'Effect Size',
            'Lower CI', 'Upper CI', 'P Value', 'P Value Relation', 'Primary Estimate',
            'Sample Size', 'Cases', 'Estimated Cases', 'Estimated Cases Method', 'Case Estimation Baseline', 'Minimum Cases',
            'Quality Score', 'VERIFY', 'Exclusion Flags', 'Article', 'Comparison',
            'Design', 'Timing', 'Continent', 'Ethnicity', 'Ethnicity Basis', 'Ethnicity Supporting Text', 'Gender', 'Smoking Status',
            'Exposure Quantification', 'Exposure Measurement', 'Journal', 'Year', 'Link',
            ...(hasPreprints ? ['Preprint-derived evidence','Preprint source ID','Preprint version','Preprint posted date','Preprint source SHA-256','Journal PMID anchor','Journal publication date anchor'] : [])
        ].map(column => uiText(column));
        const rows = currentStudies.map((study, index) => {
            const checkbox = document.querySelector(`.study-checkbox[data-index="${index}"]`);
            return [
                window.includeSubexposuresMode ? window.includeSubexposuresMode() : 'yes',
                selectedSmokingStatus(),
                elements.filterEthnicity?.value || 'all',
                elements.filterGender?.value || 'all',
                study['Direct Exposure'] || study.subexposure_source || '',
                index + 1,
                study['Record ID'] || '',
                uiText(checkbox && checkbox.checked && !checkbox.disabled ? 'Yes' : 'No'),
                study.Study,
                studyIdentifier(study, 'PMID'),
                studyIdentifier(study, 'PMCID'),
                study['Effect Type'],
                study['Effect Size'],
                study['Lower CI'],
                study['Upper CI'],
                study['P Value'],
                study['P Value Relation'] || '',
                uiText(isPrimaryPoolingEstimate(study) ? 'Yes' : 'No'),
                study.Participants || study['Sample Size'],
                study.Cases,
                canEstimateCases ? study['Estimated Cases'] : '',
                study['Estimated Cases Method'],
                study['Case Estimation'] ? JSON.stringify(study['Case Estimation']) : '',
                window.CaseCounts.minimum(elements.filterMinCases?.value),
                study['Quality Score'],
                study.verifications || 0,
                study.exclusion_flags || 0,
                study.Reference,
                study.comparison_type,
                study.Design,
                study.Timing,
                study.Continent,
                study.Ethnicity || 'Unknown',
                study['Ethnicity Basis'] || '',
                study['Ethnicity Supporting Text'] || '',
                study.Gender || study.gender || 'Unknown',
                study['Smoking Status'] || 'NA',
                study['Exposure Quantification'] || 'NA',
                study.exposure_measurement_type || 'unclear',
                study.Journal,
                study.Year,
                study.Link,
                ...(hasPreprints ? [study.preprint_derived===true ? 'Yes' : 'No',study.preprint_source?.id || '',study.preprint_source?.version || '',study.preprint_source?.posted_date || '',study.preprint_source?.source_sha256 || '',study.preprint_publication_anchor?.pmid || '',study.preprint_publication_anchor?.journal_publication_date || ''] : [])
            ];
        });
        const csv = [columns, ...rows].map(row => row.map(csvCell).join(',')).join('\r\n');
        const blob = new Blob([`\uFEFF${csv}`], { type: 'text/csv;charset=utf-8' });
        const scope = [selectedDiseaseValue(), selectedExposureValue()]
            .filter(Boolean)
            .join('_')
            .toLowerCase()
            .replace(/[^a-z0-9]+/g, '_')
            .replace(/^_+|_+$/g, '');
        const downloadUrl = URL.createObjectURL(blob);
        const anchor = document.createElement('a');
        anchor.href = downloadUrl;
        const ethnicityScope = (elements.filterEthnicity?.value || 'all').toLowerCase().replace(/[^a-z0-9]+/g, '-');
        const genderScope = elements.filterGender?.value || 'all';
        anchor.download = `metabreath_extracted_studies_smoking-${selectedSmokingStatus()}_ethnicity-${ethnicityScope}_gender-${genderScope}_subexposures-${window.includeSubexposuresMode ? window.includeSubexposuresMode() : 'yes'}${scope ? `_${scope}` : ''}.csv`;
        anchor.style.display = 'none';
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();
        setTimeout(() => URL.revokeObjectURL(downloadUrl), 0);
    }

    // Select All / Export / Deselect All Buttons
    if (elements.selectAllBtn) {
        elements.selectAllBtn.addEventListener('click', () => {
            const checkboxes = document.querySelectorAll('.study-checkbox:not(:disabled)');
            checkboxes.forEach(cb => cb.checked = true);
            if (elements.selectAllCheckbox) {
                elements.selectAllCheckbox.checked = checkboxes.length > 0;
                elements.selectAllCheckbox.indeterminate = false;
            }
        });
    }
    if (elements.exportStudiesBtn) {
        elements.exportStudiesBtn.addEventListener('click', exportStudiesToCsv);
    }
    if (elements.deselectAllBtn) {
        elements.deselectAllBtn.addEventListener('click', () => {
            const checkboxes = document.querySelectorAll('.study-checkbox:not(:disabled)');
            checkboxes.forEach(cb => cb.checked = false);
            if (elements.selectAllCheckbox) {
                elements.selectAllCheckbox.checked = false;
                elements.selectAllCheckbox.indeterminate = false;
            }
        });
    }

    function selectedSmokingStatus() {
        return window.MetaBreathSmoking.normalizeSelection(elements.filterSmokingStatus?.value);
    }

    function syncSmokingScopeLinks() {
        const selections = {
            smoking_status: selectedSmokingStatus(),
            ethnicity: elements.filterEthnicity?.value || 'all',
            gender: elements.filterGender?.value || 'all'
        };
        const pageUrl = new URL(location.href);
        for (const [key, value] of Object.entries(selections)) pageUrl.searchParams.set(key, value);
        history.replaceState(null, '', pageUrl);
        for (const link of document.querySelectorAll('a[href]')) {
            const url = new URL(link.getAttribute('href'), location.href);
            if (url.origin === location.origin && ['/summary', '/study-selection'].includes(url.pathname)) {
                for (const [key, value] of Object.entries(selections)) url.searchParams.set(key, value);
                link.setAttribute('href', url.pathname + url.search + url.hash);
            }
        }
    }

    if (elements.filterSmokingStatus) {
        elements.filterSmokingStatus.addEventListener('change', () => {
            syncSmokingScopeLinks();
            applyFilters();
            if (lastAnalysisContext || allStudies.length || !elements.loading.classList.contains('hidden')) {
                runAnalysis();
            }
        });
    }

    // Filtering
    if (elements.filterEthnicity) {
        elements.filterEthnicity.addEventListener('change', () => {
            syncSmokingScopeLinks();
            applyFilters();
            if (lastAnalysisContext || allStudies.length || !elements.loading.classList.contains('hidden')) {
                runAnalysis();
            }
        });
    }
    if (elements.filterGender) {
        elements.filterGender.addEventListener('change', () => {
            syncSmokingScopeLinks();
            applyFilters();
            if (lastAnalysisContext || allStudies.length || !elements.loading.classList.contains('hidden')) {
                runAnalysis();
            }
        });
    }
    if (elements.filterTiming) elements.filterTiming.addEventListener('change', applyFilters);
    if (elements.filterMinCases) elements.filterMinCases.addEventListener('input', refreshCaseSelection);
    if (elements.filterStage) elements.filterStage.addEventListener('change', applyFilters);
    if (elements.filterQuality) elements.filterQuality.addEventListener('change', applyFilters);
    if (elements.filterMeasure) elements.filterMeasure.addEventListener('change', applyFilters);
    if (elements.filterExposureType) {
        elements.filterExposureType.addEventListener('change', () => {
            if (lastAnalysisContext || allStudies.length) runAnalysis();
            else applyFilters();
        });
    }

    // Quality chooses inclusion; all grades remain visible for review.
    function selectedQualityFilter() {
        return elements.filterQuality ? elements.filterQuality.value : 'Moderate+';
    }

    function fairQualityRequested() {
        return selectedQualityFilter() === 'All';
    }

    function qualitySelectionRow(study) {
        if (!fairQualityRequested() || study.fair_quality_opt_in_available !== true) return study;
        // The server supplies only the fields its quality-only review permits.
        return { ...study, ...(study.fair_quality_selection_overrides || {}) };
    }

    function matchesQualitySelection(study) {
        const grade = String(study['Quality Score'] || '').trim().toLowerCase();
        if (grade === 'fair') return fairQualityRequested() && study.fair_quality_opt_in_available === true;
        if (selectedQualityFilter() === 'Good') return grade === 'good';
        return grade === 'good' || grade === 'moderate';
    }

    function selectedMeasurement() {
        const selected = elements.filterExposureType?.value;
        if (selected === 'Dietary intake or supplement only') return 'dietary_intake';
        if (selected === 'Human biospecimen only') return 'human_biospecimen';
        return 'all';
    }

    function applyFilters() {
        const timing = elements.filterTiming ? elements.filterTiming.value : 'All';
        const stage = elements.filterStage ? elements.filterStage.value : 'All';
        const measure = elements.filterMeasure ? elements.filterMeasure.value : 'All';
        const exposureType = elements.filterExposureType ? elements.filterExposureType.value : 'Anything';
        const ethnicity = elements.filterEthnicity?.value || 'all';
        const gender = elements.filterGender?.value || 'all';

        function matchesStudyDesign(study, selected) {
            const normalize = value => String(value || '').trim().toLowerCase()
                .replace(/[_\u2010-\u2015\u2212]/g, '-').replace(/\s+/g, ' ');
            const filter = normalize(selected);
            if (!filter || filter === 'all') return true;

            const design = normalize(study.Design);
            // An observational analysis within a trial retains its own recorded design.
            const trialPosition = design.search(/\b(?:rcts?|trials?)\b/);
            const observationalPosition = design.search(/\bobservational\b/);
            const observational = /\b(?:cohort|case[ -]?(?:control|referent)|cross[ -]?sectional|ecological|biomarker[ -]analysis)\b/.test(design) ||
                (observationalPosition >= 0 && (trialPosition < 0 || observationalPosition < trialPosition));
            const clinicalTrial = !observational && !/\btrial[ -]emulation\b/.test(design) && (
                trialPosition >= 0 ||
                (/\brandomi[sz]ed\b/.test(design) && !/\bnon[ -]?randomi[sz]ed\b/.test(design) &&
                    /\b(?:intervention|controlled|treatment)\b/.test(design))
            );
            if (/^clinical trials?$/.test(filter)) return clinicalTrial;
            if (filter !== 'prospective' && filter !== 'retrospective') return false;

            const temporal = filter === 'prospective' ? /\bprospective\b/ : /\bretrospective\b/;
            // Design is authoritative; Timing is only a legacy temporal fallback.
            if (/\b(?:prospective|retrospective)\b/.test(design)) return temporal.test(design);
            if (clinicalTrial) return false;
            return temporal.test(normalize(study.Timing));
        }

        currentStudies = allStudies.filter(study => {
            if (!window.MetaBreathSmoking.matches(study, selectedSmokingStatus())) return false;
            if (ethnicity !== 'all' && (study.Ethnicity || 'Unknown') !== ethnicity) return false;
            if (gender !== 'all') {
                const raw = String(study.Gender || study.gender || study.Sex || study.sex || '').trim().toLowerCase();
                const fallback = /^(men|males?)( only)?$/.test(raw) ? 'male' :
                    /^(women|females?)( only)?$/.test(raw) ? 'female' : 'unknown';
                if (![gender, 'mixed', 'unknown'].includes(study.gender_group || fallback)) return false;
            }
            if (!matchesStudyDesign(study, timing)) return false;
            if (stage !== 'All' && study.Stage !== stage) return false;
            // Quality affects selection, not whether an extracted row is visible.
            if (measure !== 'All' && canonicalEffectMeasure(study['Effect Type']) !== measure) return false;

            const studyExpType = study.exposure_measurement_type || 'unclear';
            if (exposureType === 'Dietary intake or supplement only') {
                if (studyExpType !== 'dietary_intake') return false;
            } else if (exposureType === 'Human biospecimen only') {
                if (studyExpType !== 'human_biospecimen') return false;
            }
            return true;
        });

        sortCurrentStudies();
        renderStudiesTable();
    }

    function selectedDiseaseOption() {
        return elements.disease && elements.disease.selectedOptions
            ? elements.disease.selectedOptions[0]
            : null;
    }

    function selectedDiseaseValue() {
        const option = selectedDiseaseOption();
        return option && option.dataset.disease
            ? option.dataset.disease
            : (elements.disease ? elements.disease.value : '');
    }

    function selectedBaselineRisk() {
        return window.AnalysisSettings.p0();
    }

    function updateBaselineIncidence() {
        window.AnalysisSettings.syncBaseline();
        updatePooledPowerAnalysis();
    }

    if (elements.disease) {
        elements.disease.addEventListener('change', () => {
            updateBaselineIncidence();
            refreshAvailableExposures();
        });
        updateBaselineIncidence();
    }

    if (elements.analyzeBtn) {
        elements.analyzeBtn.addEventListener('click', runAnalysis);
    }

    function selectedStudiesFromTable() {
        return Array.from(document.querySelectorAll('.study-checkbox'))
            .filter((checkbox) => checkbox.checked && !checkbox.disabled)
            .map((checkbox) => currentStudies[Number(checkbox.dataset.index)])
            .filter(Boolean);
    }

    async function requestReanalysis(selectedStudies, analysisContext) {
        const context = analysisContext || lastAnalysisContext || {
            disease: selectedDiseaseValue(),
            exposure: selectedExposureValue()
        };
        const response = await fetch('/reanalyze', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                analysis_settings: window.AnalysisSettings.get(),
                min_cases: window.CaseCounts.minimum(elements.filterMinCases?.value),
                exposure_measurement_type: selectedMeasurement(),
                studies: selectedStudies,
                disease: context.disease,
                exposure: context.exposure,
                smoking_status: context.smoking_status || selectedSmokingStatus(),
                ethnicity: context.ethnicity || elements.filterEthnicity?.value || 'all',
                gender: context.gender || elements.filterGender?.value || 'all',
                outcome: elements.outcome ? elements.outcome.value : 'Incidence',
                exclude_meta: true,
                quality_filter: selectedQualityFilter(),
                allow_fair_quality: fairQualityRequested()
            })
        });
        const data = await response.json();
        if (!response.ok || data.error) {
            throw new Error(uiText(data.error || `Server returned ${response.status}: ${response.statusText}`));
        }
        return data;
    }

    // Run Analysis Function
    async function runAnalysis() {
        await window.AnalysisSettings.ready;
        const requestSequence = ++latestAnalysisRequest;
        const requestModeVersion = window.subexposureModeVersion ? window.subexposureModeVersion() : 0;
        const staleRequest = () => requestSequence !== latestAnalysisRequest || (window.subexposureModeVersion && requestModeVersion !== window.subexposureModeVersion());
        const disease = selectedDiseaseValue();
        const exposure = selectedExposureValue();
        const outcome = elements.outcome.value;
        const smokingStatus = selectedSmokingStatus();
        const ethnicity = elements.filterEthnicity?.value || 'all';
        const gender = elements.filterGender?.value || 'all';
        const excludeMeta = true;

        if (!disease || !exposure) {
            alert(uiText('Please enter both disease and exposure.'));
            return;
        }

        elements.loading.classList.remove('hidden');
        elements.results.classList.add('hidden');
        elements.errorMsg.classList.add('hidden');

        try {
            const response = await fetch('/analyze', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                quality_filter: selectedQualityFilter(), allow_fair_quality: fairQualityRequested(),
                analysis_settings: window.AnalysisSettings.get(),
                min_cases: window.CaseCounts.minimum(elements.filterMinCases?.value),
                    disease,
                    exposure,
                    outcome,
                    exposure_measurement_type: selectedMeasurement(),
                    smoking_status: smokingStatus,
                    ethnicity,
                    gender,
                    exclude_meta: excludeMeta
                })
            });

            let data;
            try {
                data = await response.json();
            } catch (jsonErr) {
                // Ignore json parse error if not JSON
            }

            if (staleRequest()) return;
            if (!response.ok) {
                const errMsg = (data && data.error) ? data.error : `Server returned ${response.status}: ${response.statusText}`;
                throw new Error(errMsg);
            }

            if (data && data.error) {
                elements.errorMsg.textContent = data.error;
                elements.errorMsg.classList.remove('hidden');
            } else {
                if (data.review_store_available === false && !reviewStoreWarningShown) {
                    reviewStoreWarningShown = true;
                    alert(uiText('Article flag status is temporarily unavailable. The evidence results are still shown, but do not rely on the displayed flag counts.'));
                }
                allStudies = Array.isArray(data.studies) ? data.studies : [];
                applyFilters();
                const analysisContext = { disease, exposure, smoking_status: smokingStatus, ethnicity, gender };
                let displayedAnalysis = data;

                // Do not expose the cached all-quality result while waiting for
                // the default Moderate+ analysis. The result shown first must
                // already match the checked studies in the filtered table.
                const selectedStudies = selectedStudiesFromTable();
                if (selectedStudies.length === 0) {
                    displayedAnalysis = { ...data, headline: null, plot_url: null, funnel_plot_url: null, baujat_plot_url: null,
                        summary_html: '<p>Eligible studies are listed below. No studies meet the default pooling criteria.</p>' };
                } else {
                    displayedAnalysis = (data.subexposure_projection && !fairQualityRequested()) ? data : await requestReanalysis(selectedStudies, analysisContext);
                }

                if (staleRequest()) return;
                updateResultsUI(displayedAnalysis, analysisContext);
                elements.results.classList.remove('hidden');
            }
        } catch (e) {
            if (staleRequest() || e.name === 'AbortError') return;
            elements.errorMsg.textContent = uiText(
                'Error: {message}. Please check your connection and server status.',
                { message: e.message }
            );
            elements.errorMsg.classList.remove('hidden');
            console.error("Analyze error:", e);
        } finally {
            if (staleRequest()) return;
            elements.loading.classList.add('hidden');
        }
    }

    // Update (Re-analyze) Logic
    if (elements.updateBtn) {
        elements.updateBtn.addEventListener('click', async () => {
            const requestSequence = ++latestAnalysisRequest;
            const requestModeVersion = window.subexposureModeVersion ? window.subexposureModeVersion() : 0;
            const staleRequest = () => requestSequence !== latestAnalysisRequest || (window.subexposureModeVersion && requestModeVersion !== window.subexposureModeVersion());
            const selectedStudies = selectedStudiesFromTable();

            if (selectedStudies.length === 0) {
                updateResultsUI({headline:null, studies:currentStudies, plot_url:null, funnel_plot_url:null, baujat_plot_url:null,
                    summary_html:'<p>No studies meet the selected pooling criteria.</p>'});
                return;
            }

            elements.updateBtn.textContent = uiText('Updating...');
            elements.updateBtn.disabled = true;
            const analysisContext = lastAnalysisContext || {
                disease: selectedDiseaseValue(),
                exposure: selectedExposureValue()
            };

            try {
                const data = await requestReanalysis(selectedStudies, analysisContext);
                if (staleRequest()) return;
                updateResultsUI(data, analysisContext);
            } catch (e) {
                if (staleRequest() || e.name === 'AbortError') return;
                console.error("Update error:", e);
                alert(`${uiText('Failed to update analysis.')} ${e.message}`);
            } finally {
                elements.updateBtn.textContent = uiText('Update Analysis');
                elements.updateBtn.disabled = false;
            }
        });
    }

    function selectedCaseBaseline(study) {
        const baseline = {...window.AnalysisSettings.get(), ...window.AnalysisSettings.baseline()};
        if (elements.filterSmokingStatus && elements.filterSmokingStatus.value !== 'all' && baseline.baseline_source !== 'manual') baseline.p0 = NaN;
        return baseline;
    }

    function refreshCaseSelection() {
        resetCohortSelectionForFilters();
        window.CaseCounts.rememberSelection(currentStudies);
        renderStudiesTable();
        window.CaseCounts.restoreSelection(currentStudies);
    }

    window.updateStudyCounts = (index, field, value) => {
        currentStudies[index][field] = window.CaseCounts.count(value, field === 'Cases');
        if (field === 'Sample Size') currentStudies[index].Participants = currentStudies[index][field];
        refreshCaseSelection();
    };

    // Render Table
    function resetCohortSelectionForFilters() {
        for (const row of [...allStudies, ...currentStudies]) {
            row.cohort_latest_excluded = false;
            delete row.cohort_selection_reason;
        }
    }

    function renderStudiesTable() {
        if (!elements.studiesTbody) return;
        elements.studiesTbody.innerHTML = '';

        currentStudies.forEach((study, index) => {
            const sourceStudy = study;
            study = qualitySelectionRow(study);
            const tr = document.createElement('tr');
            const outcomeTerm = 'Cases';

            if (study.verification_status === 'review_requested') tr.style.backgroundColor = '#fff8e1';


            const caseCounts = window.CaseCounts.refresh(study, selectedCaseBaseline(study));
            if (study !== sourceStudy) window.CaseCounts.refresh(sourceStudy, selectedCaseBaseline(sourceStudy));
            const casesVal = caseCounts.reported ?? NaN;
            const estCasesVal = caseCounts.estimated ?? NaN;
            const finalCasesVal = caseCounts.value ?? NaN;
            const passesMinimum = window.CaseCounts.meetsMinimum(caseCounts.value, elements.filterMinCases?.value);
            const eligibleEffectMeasurement = hasEligibleEffectMeasurement(study);
            const minCases = elements.filterMinCases ? (parseInt(elements.filterMinCases.value) || 0) : 0;
            const qualityScore = String(study['Quality Score'] || 'Fair');
            const qualityIsEligible = matchesQualitySelection(study);
            const primaryEstimate = study['Settings Pooling Selected'] === true || isPrimaryPoolingEstimate(study);
            const finalNonpoolable = study.scientific_pooling_eligible === false;
            const jbiEntries = itemizedJbiEntries(study);
            const isChecked = ((study['Settings Pooling Selected'] !== false || study.fair_quality_opted_in === true) && study.cohort_latest_excluded !== true && !finalNonpoolable && study.smoking_pooling_selected !== false && study.subexposure_pooling_selected !== false && primaryEstimate && qualityIsEligible && eligibleEffectMeasurement && passesMinimum) ? 'checked' : '';

            // Build Exclusion Reason Title
            let unselectedReason = "";
            if (!isChecked) {
                const projectionReason = String(study.smoking_pooling_reason || study.subexposure_pooling_reason || '').trim();
                if (study.cohort_latest_excluded === true) unselectedReason = study.cohort_selection_reason;
                else if (finalNonpoolable) unselectedReason = 'Eligible but not poolable: displayed as evidence; excluded from pooled estimates.';
                else if ((study.smoking_pooling_selected === false || study.subexposure_pooling_selected === false) && projectionReason && !['-', 'na', 'n/a', 'none'].includes(projectionReason.toLowerCase())) unselectedReason = projectionReason;
                else if (!primaryEstimate) unselectedReason = uiText('Additional estimate from this article; one estimate is pooled by default to avoid counting the same participants twice.');
                else if (!qualityIsEligible) unselectedReason = uiText('Excluded by default: JBI rating is below Moderate');
                else if (!eligibleEffectMeasurement) unselectedReason = uiText('Excluded from meta-analysis: effect measurement must be RR, IRR, OR, or HR');
                else if (minCases > 0 && isNaN(finalCasesVal)) unselectedReason = uiText('Excluded: Cases not specified or invalid');
                else if (finalCasesVal < minCases) {
                    const isEst = isNaN(casesVal);
                    unselectedReason = uiText('Excluded: Cases < {minimum}{estimated}', {
                        minimum: minCases,
                        estimated: isEst ? uiText(' (estimated)') : ''
                    });
                }
            }

            if (study.verification_status === 'review_requested') {
                tr.style.backgroundColor = '#fff8e1';
            } else if (!isChecked) {
                tr.style.opacity = '0.6'; // Make initially excluded rows look slightly faded
                tr.style.backgroundColor = 'rgba(200, 200, 200, 0.15)';
            }

            tr.innerHTML = `
                <td style="text-align: center; padding: 0.75rem; vertical-align: middle;">
                    <button class="expand-btn" data-index="${index}" style="background: none; border: none; color: var(--primary); padding: 0; cursor: pointer; font-size: 1.1rem; width: 100%; display: flex; align-items: center; justify-content: center; transition: transform 0.2s;" onclick="window.toggleStudyDetails(${index}, this)">▶</button>
                </td>
                <td><input type="checkbox" class="study-checkbox" data-index="${index}" ${passesMinimum && study.cohort_latest_excluded !== true ? '' : 'disabled'} ${isChecked} ${study.display_only === true || study.smoking_pooling_selected === false || study.subexposure_pooling_selected === false || finalNonpoolable || (qualityScore.toLowerCase() === 'fair' && !study.fair_quality_opted_in) ? 'disabled' : ''}></td>
                <td>${index + 1}</td>
                <td title="${unselectedReason}">
                    <a href="${study.Link}" target="_blank" class="notranslate" translate="no" style="color: var(--primary); text-decoration: none; font-weight: 800;">
                        ${(() => {
                            let parts = study.Study.split(' ');
                            let first = parts[0].toLowerCase();
                            if (first === 'van' || first === 'de' || first === 'la' || first === 'al') {
                                let nameParts = [];
                                for (let p of parts) {
                                    if (p === 'et' || p.startsWith('(')) break;
                                    nameParts.push(p);
                                }
                                if (nameParts.length > 1) nameParts.pop();
                                return nameParts.join(' ') + ' et al.';
                            }
                            return parts[0] + ' et al.';
                        })()}
                    </a>
                </td>
                <td>
                    <div style="display: flex; flex-direction: column; gap: 2px;">
                        <div style="display: flex; align-items: center; gap: 2px;">
                            <span class="notranslate" translate="no" style="font-size: 0.7em; min-width: 20px;">${study['Effect Type'] || 'NA'}</span>
                            <input type="number" step="0.001" placeholder="NA" value="${(Number.isFinite(parseFloat(study['Effect Size'])) ? parseFloat(study['Effect Size']).toFixed(3) : '')}"
                                   style="width: 60px; font-size: 0.8em;"
                                   onchange="currentStudies[${index}]['Effect Size'] = parseFloat(this.value)">
                        </div>
                        ${(() => {
                            const es = parseFloat(study['Effect Size']);
                            const type = window.AnalysisSettings.measure(study['Effect Type']);
                            if (!isNaN(es)) {
                                const p0 = selectedBaselineRisk();
                                const pctText = Number.isFinite(p0) ? (p0 * 100).toFixed(4) + '%' : 'unavailable; identity approximation';
                                if (type === 'OR' || type === 'ODDS RATIO') {
                                    const rr = window.AnalysisSettings.convert(es, 'OR', 'RR', p0);
                                    return `<div style="font-size: 0.65em; color: #777; padding-left: 2px;" title="${uiText('Estimated Relative Risk (assuming {risk} baseline risk)', { risk: pctText })}">${uiText('Est. RR:')} <span class="notranslate" translate="no">${rr.toFixed(3)}</span></div>`;
                                } else if (type === 'HR' || type === 'HAZARD RATIO' || type === 'IRR' || type === 'INCIDENCE RATE RATIO') {
                                    const rr = window.AnalysisSettings.convert(es, type, 'RR', p0);
                                    return `<div style="font-size: 0.65em; color: #777; padding-left: 2px;" title="${uiText('Estimated Relative Risk (assuming {risk} baseline risk)', { risk: pctText })}">${uiText('Est. RR:')} <span class="notranslate" translate="no">${rr.toFixed(3)}</span></div>`;
                                }
                            }
                            return '';
                        })()}
                    </div>
                </td>
                <td>
                    <div style="display: flex; gap: 2px;">
                        <input type="number" step="0.001" placeholder="NA" value="${(Number.isFinite(parseFloat(study['Lower CI'])) ? parseFloat(study['Lower CI']).toFixed(3) : '')}" style="width: 50px; font-size: 0.8em;" onchange="currentStudies[${index}]['Lower CI'] = parseFloat(this.value)">
                        <input type="number" step="0.001" placeholder="NA" value="${(Number.isFinite(parseFloat(study['Upper CI'])) ? parseFloat(study['Upper CI']).toFixed(3) : '')}" style="width: 50px; font-size: 0.8em;" onchange="currentStudies[${index}]['Upper CI'] = parseFloat(this.value)">
                    </div>
                </td>
                <td>
                    <div style="display:flex; flex-direction:column; gap:3px;">
                        <div style="display:flex; align-items:center; gap:3px; font-size:0.75em;">
                            <span style="opacity:0.65;">N:</span>
                            <input type="number" step="1" value="${parseInt(String(study.Participants || study['Sample Size'] || '').replace(/,/g,'')||0) || ''}"
                                   style="width:68px; font-size:0.95em;"
                                   onchange="window.updateStudyCounts(${index}, 'Sample Size', this.value)">
                        </div>
                        <div style="display:flex; align-items:center; gap:3px; font-size:0.75em;">
                            <span style="opacity:0.65;">${outcomeTerm}:</span>
                            <input type="number" step="1"
                                   value="${caseCounts.reported ?? ''}"
                                   placeholder="${study['Estimated Cases'] !== undefined && study['Estimated Cases'] !== null ? 'est. ' + study['Estimated Cases'] : ''}"
                                   style="width:68px; font-size:0.95em;"
                                   onchange="window.updateStudyCounts(${index}, 'Cases', this.value)">
                        </div>
                    </div>
                </td>
                <td>
                    <div class="quality-badge quality-${qualityScore.toLowerCase()}"
                         tabindex="0" aria-describedby="jbi-item-tooltip"
                         style="font-size: 0.7rem; padding: 2px 6px; border-radius: 12px; color: white;">
                         ${uiText(qualityScore)}
                    </div>
                </td>
                <td>
                    <button onclick="window.verifyStudy('${study.PMID}', this)" style="cursor: pointer;">✓ ${study.verifications || 0}</button>
                </td>
                <td>
                    <button onclick="window.excludeStudy('${study.PMID}', this)"
                            style="cursor: pointer; background: ${(study.exclusion_flags || 0) > 0 ? '#f57c00' : '#6c757d'}; color: white; border: none; padding: 2px 8px; border-radius: 4px;"
                            title="Flag for developer review (2 flags email developers; results do not change)">
                        ⚑ ${study.exclusion_flags || 0}
                    </button>
                </td>
                <td class="notranslate" translate="no" style="font-size: 0.75em;" title="${unselectedReason}">${study.Reference || '-'}</td>
                <td style="font-size: 0.75em;" title="${unselectedReason}">
                    <span data-direction-imputation></span>
                    <span data-ci-assumption></span>
                    <span data-pooling-selection-notice></span>
                    <b>Context:</b> ${study.comparison_type || '-'}<br>
                    <b>Design:</b> ${study.Design || '-'}<br>
                    <b>Location:</b> ${study.Continent || '-'}<br>
                    <b>Ethnicity:</b> <span data-study-ethnicity></span><br>
                    <b>Gender:</b> <span data-study-gender></span><br>
                    <b>Smoking status:</b> ${study['Smoking Status'] || 'NA'}<br>
                    <b>Exposure quantification:</b> ${study['Exposure Quantification'] || 'NA'}<br>
                    <b>Exposure measurement:</b><br>
                    <select ${study.exposure_measurement_overridden === true ? 'disabled title="User-approved exposure classification"' : ''} onchange="currentStudies[${index}]['exposure_measurement_type'] = this.value; (function(selectEl) {
                        const val = selectEl.value;
                        if (val === 'dietary_intake') selectEl.style.color = '#2e7d32';
                        else if (val === 'human_biospecimen') selectEl.style.color = 'var(--primary)';
                        else selectEl.style.color = '#e65100';
                    })(this)" style="font-weight: bold; border: 1px solid #ccc; border-radius: 4px; padding: 2px; font-size: 0.8em; max-width: 100%; box-sizing: border-box; color: ${
                        (() => {
                            const t = study.exposure_measurement_type || 'unclear';
                            if (t === 'dietary_intake') return '#2e7d32';
                            if (t === 'human_biospecimen') return 'var(--primary)';
                            return '#e65100';
                        })()
                    }">
                        <option value="unclear" ${(!study.exposure_measurement_type || study.exposure_measurement_type === 'unclear') ? 'selected' : ''}>Unclear</option>
                        <option value="dietary_intake" ${study.exposure_measurement_type === 'dietary_intake' ? 'selected' : ''}>Dietary intake or supplement only</option>
                        <option value="human_biospecimen" ${study.exposure_measurement_type === 'human_biospecimen' ? 'selected' : ''}>Biospecimen</option>
                    </select>
                </td>
                <td class="notranslate" translate="no" style="font-size: 0.75em;" title="${unselectedReason}">${study.Journal || '-'}</td>
                <td class="notranslate" translate="no" style="font-size: 0.75em;" title="${unselectedReason}">${study.Year || '-'}</td>
            `;

            appendDirectionImputationNotice(tr.querySelector('[data-direction-imputation]'), study);
            if (!isChecked && unselectedReason) {
                const notice = tr.querySelector('[data-pooling-selection-notice]');
                notice.className = 'pooling-selection-notice';
                notice.textContent = unselectedReason;
            }

            const qualityBadge = tr.querySelector('.quality-badge');
            if (qualityBadge) {
                const showTooltip = () => showJbiTooltip(qualityBadge, qualityScore, jbiEntries);
                qualityBadge.addEventListener('mouseenter', showTooltip);
                qualityBadge.addEventListener('mouseleave', hideJbiTooltip);
                qualityBadge.addEventListener('focus', showTooltip);
                qualityBadge.addEventListener('blur', hideJbiTooltip);
                qualityBadge.addEventListener('keydown', (event) => {
                    if (event.key === 'Escape') {
                        hideJbiTooltip();
                        qualityBadge.blur();
                    }
                });
            }

            // Build Details row
            if (study.subexposure_inherited) {
                const sourceCell = tr.querySelector('td:nth-child(4)');
                if (sourceCell) {
                    const sourceNote = document.createElement('div');
                    sourceNote.style.cssText = 'font-size:.7rem;opacity:.75;margin-top:.2rem';
                    sourceNote.textContent = 'From ' + (study['Direct Exposure'] || study.subexposure_source);
                    sourceCell.appendChild(sourceNote);
                }
            }
            const detailsTr = document.createElement('tr');
            detailsTr.className = 'details-row hidden';
            detailsTr.id = `details-row-${index}`;
            if (study.verification_status === 'review_requested') detailsTr.style.backgroundColor = '#fff8e1';
            else if (!isChecked) detailsTr.style.backgroundColor = 'rgba(200, 200, 200, 0.15)';
            else detailsTr.style.backgroundColor = '#fafafa';

            // Get supporting text dictionary safely
            const policyMarkers = [
                study.exposure_measurement_policy?.id === 'reported_measurement' ? 'Measurement from ' + study.exposure_measurement_policy.source.replaceAll('_', ' ') : '',
                directionIsImputed(study) ? 'Direction imputed: ' + directionImputationReason(study) : '',
                study.effect_size_imputed === true ? 'Point estimate computed from CI assuming log symmetry' : '',
                study.effect_is_adjusted === true ? 'Adjusted ratio estimate' : ''
            ].filter(Boolean).join(' · ');
            const est = study.extraction_supporting_text || {
                "sample_size": "",
                "effect_size": "",
                "effect_direction": "",
                "p_value": "",
                "confidence_interval": "",
                "outcome_definition": "",
                "exposure_definition": ""
            };

            const ethnicityLabel = tr.querySelector('[data-study-ethnicity]');
            ethnicityLabel.textContent = uiText(study.Ethnicity || 'Unknown');
            ethnicityLabel.title = study['Ethnicity Basis'] || '';
            tr.querySelector('[data-study-gender]').textContent = uiText({
                male: 'Male', female: 'Female', mixed: 'Mixed', unknown: 'Unknown'
            }[study.gender_group] || 'Unknown');

            detailsTr.innerHTML = `
                <td colspan="14" style="padding: 1.25rem 2rem; border-bottom: 1px solid var(--border);">
                    <div class="snippets-container" style="display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 1.25rem; border-left: 4px solid var(--primary); padding-left: 1.25rem; margin-left: 0.5rem;">
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">Ethnicity classification</span>
                            <span data-ethnicity-basis class="notranslate" translate="no" style="font-size: 0.88rem;"></span>
                            <span data-ethnicity-support class="notranslate" translate="no" style="font-size: 0.88rem; font-style: italic;"></span>
                        </div>
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">Exposure Measurement Explanation</span>
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${policyMarkers ? '<strong class="poolability-assumptions">' + policyMarkers.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;') + '</strong><br>' : ''}${study.exposure_measurement_supporting_text ? `<span class="notranslate" translate="no">"${study.exposure_measurement_supporting_text}"</span>` : '<i>Not available</i>'}</span>
                        </div>
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">Sample Size Quote</span>
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${est.sample_size ? `<span class="notranslate" translate="no">"${est.sample_size}"</span>` : '<i>Not available</i>'}</span>
                        </div>
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">Effect Size Quote</span>
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${est.effect_size ? `<span class="notranslate" translate="no">"${est.effect_size}"</span>` : '<i>Not available</i>'}</span>
                        </div>
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">Effect Direction Quote</span>
                            <span data-direction-imputation></span>
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${est.effect_direction ? `<span class="notranslate" translate="no">"${est.effect_direction}"</span>` : '<i>Not available</i>'}</span>
                        </div>
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">P-Value Quote</span>
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${est.p_value ? `<span class="notranslate" translate="no">"${est.p_value}"</span>` : '<i>Not available</i>'}</span>
                        </div>
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">Confidence Interval Quote</span>
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${est.confidence_interval ? `<span class="notranslate" translate="no">"${est.confidence_interval}"</span>` : '<i>Not available</i>'}</span>
                        </div>
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">Outcome Definition Quote</span>
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${est.outcome_definition ? `<span class="notranslate" translate="no">"${est.outcome_definition}"</span>` : '<i>Not available</i>'}</span>
                        </div>
                        <div class="snippet-item" style="display: flex; flex-direction: column; gap: 0.25rem;">
                            <span style="font-weight: 700; color: #555; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em;">Exposure Definition Quote</span>
                            <span style="font-size: 0.88rem; font-style: italic; color: #111; line-height: 1.45;">${est.exposure_definition ? `<span class="notranslate" translate="no">"${est.exposure_definition}"</span>` : '<i>Not available</i>'}</span>
                        </div>
                    </div>
                </td>
            `;

            detailsTr.querySelector('[data-ethnicity-basis]').textContent = study['Ethnicity Basis'] || 'Unknown';
            detailsTr.querySelector('[data-ethnicity-support]').textContent = study['Ethnicity Supporting Text'] || '';
            appendDirectionImputationNotice(detailsTr.querySelector('[data-direction-imputation]'), study, true);

            if(study.preprint_derived===true){tr.classList.add('preprint-derived');const article=tr.querySelector('a[href]');if(article){article.append(document.createTextNode(' · Preprint'));article.title='Preprint-derived statistics; this source has not been peer reviewed.';}}
            if (study.population_estimate) {
                const pair = study.population_estimate;
                const notice = document.createElement('p');
                const method = pair.method === 'arithmetic_mean' ? 'equal weights' : 'equal population shares with ' + pair.risk_source + ' baseline risks';
                notice.textContent = 'Combined once with the other sex using ' + method + '. RR ' + pair.rr.toFixed(3) + ' (95% CI ' + pair.lower.toFixed(3) + '–' + pair.upper.toFixed(3) + ').';
                detailsTr.querySelector('.snippets-container')?.prepend(notice);
            }
            const cohortDetails = document.createElement('div');
            cohortDetails.className = 'snippet-item cohort-details';
            const cohortHeading = document.createElement('strong');
            cohortHeading.textContent = 'Cohort / study name';
            const cohortValue = document.createElement('div');
            cohortValue.className = 'notranslate';
            cohortValue.setAttribute('translate', 'no');
            cohortValue.textContent = study['Cohort Name'] || 'Not reported';
            const cohortDate = document.createElement('div');
            cohortDate.textContent = 'Publication date: ' + (study['Cohort Publication Date'] || 'Not reported');
            const cohortSource = document.createElement('div');
            cohortSource.textContent = 'Name source: ' + ({saved_row:'Saved study record',registry_exact_record:'Saved cohort registry for this estimate',registry_publication:'Saved cohort registry for this publication',registry_exact_record_unresolved:'Unresolved for this estimate',unresolved:'Not reported'}[study.cohort_provenance?.identity_source] || 'Not reported');
            cohortDetails.append(cohortHeading, cohortValue, cohortDate, cohortSource);
            if (study.preprint_derived === true) {
                const sourceNotice=document.createElement('div');sourceNotice.className='preprint-evidence-details preprint-derived';
                const sourceTitle=document.createElement('strong');sourceTitle.className='preprint-evidence-badge';sourceTitle.textContent='Preprint-derived evidence — not peer reviewed';
                const sourceInfo=document.createElement('div');
                sourceInfo.textContent=`${study.preprint_source?.id || ''} · version ${study.preprint_source?.version || 'not recorded'} · posted ${study.preprint_source?.posted_date || 'not recorded'}. Journal PMID and publication date remain the article anchor.`;
                sourceNotice.append(sourceTitle,sourceInfo);
                if(study.preprint_source?.url){const link=document.createElement('a');link.href=study.preprint_source.url;link.target='_blank';link.rel='noopener';link.textContent='Preprint source used for these statistics';sourceNotice.append(link);}
                cohortDetails.prepend(sourceNotice);
            }


            if (study.cohort_latest_excluded === true) {
                const cohortReason = document.createElement('div');
                cohortReason.textContent = study.cohort_selection_reason;
                cohortDetails.appendChild(cohortReason);
            }
            (detailsTr.querySelector('.snippets-container') || detailsTr.querySelector('td'))?.prepend(cohortDetails);

            elements.studiesTbody.appendChild(tr);
            elements.studiesTbody.appendChild(detailsTr);
        });
        updateSortIcons();
    }

    // Toggle details row visibility
    window.toggleStudyDetails = (index, btn) => {
        const detailsRow = document.getElementById(`details-row-${index}`);
        if (!detailsRow) return;

        if (detailsRow.classList.contains('hidden')) {
            detailsRow.classList.remove('hidden');
            btn.textContent = '▼';
            btn.style.color = 'var(--primary-hover)';
        } else {
            detailsRow.classList.add('hidden');
            btn.textContent = '▶';
            btn.style.color = 'var(--primary)';
        }
    };

    // Verify Study (attached to window for inline onclick)
    window.verifyStudy = async (pmid, btn) => {
        if (!pmid) return;
        const study = currentStudies.find(s => String(s.PMID) === String(pmid));
        const disease = selectedDiseaseValue();
        const exposure = selectedExposureValue();
        const outcome = elements.outcome.value;

        btn.disabled = true;
        try {
            const res = await fetch('/verify', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ pmid, study_data: study, disease, exposure, outcome })
            });
            const data = await res.json();
            if (!res.ok) {
                throw new Error(data.error || `Server returned ${res.status}`);
            }
            if (res.ok) {
                btn.textContent = `✓ ${data.count}`;
                if (study) study.verifications = data.count;
                if (data.review_requested) {
                    if (study) study.verification_status = 'review_requested';
                    btn.style.background = '#f57c00';
                    if (data.notification_sent) {
                        alert(uiText('Two matching submissions were received. Developers have been emailed for review; results remain unchanged.'));
                    } else if (data.notification_pending) {
                        alert(uiText('Two matching submissions were saved and the review email is pending; results remain unchanged.'));
                    } else if (!data.notification_already_sent) {
                        alert(uiText('Developer review was requested, but the notification email could not be sent. Results remain unchanged.'));
                    }
                }
            }
        } catch (e) {
            console.error("Verify error:", e);
            alert(uiText('The verification was not saved: {message}', { message: e.message }));
        } finally {
            btn.disabled = false;
        }
    };

    window.excludeStudy = async (pmid, btn) => {
        if (!pmid) return;
        if (!confirm(uiText('Flag this study for developer review? Two flags will email developers.'))) return;

        btn.disabled = true;
        try {
            const disease = selectedDiseaseValue();
            const exposure = selectedExposureValue();
            const outcome = elements.outcome.value;

            const res = await fetch('/exclude', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ pmid, study_data: currentStudies.find(s => String(s.PMID) === String(pmid)), disease, exposure, outcome })
            });
            const data = await res.json();
            if (!res.ok) {
                throw new Error(data.error || `Server returned ${res.status}`);
            }
            if (res.ok) {
                const study = currentStudies.find(s => String(s.PMID) === String(pmid));
                if (study) study.exclusion_flags = data.exclusions;
                btn.textContent = `⚑ ${data.exclusions}`;
                btn.style.background = '#f57c00';
                if (data.already_flagged) {
                    alert(uiText('Your flag was already recorded for this article.'));
                }
                if (data.review_requested) {
                    if (study) study.verification_status = 'review_requested';
                    if (data.notification_sent) {
                        alert(uiText('The review threshold was reached. Developers have been emailed; results remain unchanged.'));
                    } else if (data.notification_already_sent) {
                        alert(uiText('Developers were already notified about these flags. Results remain unchanged.'));
                    } else if (data.notification_pending) {
                        alert(uiText('The review request was saved and its email notification is pending. Results remain unchanged.'));
                    } else {
                        alert(uiText('Developer review was requested, but the notification email could not be sent. Results remain unchanged.'));
                    }
                }
            }
        } catch (e) {
            console.error("Exclude error:", e);
            alert(uiText('The flag was not saved: {message}', { message: e.message }));
        } finally {
            btn.disabled = false;
        }
    };

    // Sorting
    function sortCurrentStudies() {
        const field = currentSort.field;
        const qualityOrder = { Good: 0, Moderate: 1, Fair: 2, Poor: 3 };

        currentStudies.sort((a, b) => {
            let valA = a[field], valB = b[field];
            if (field === 'Effect Size') { valA = parseFloat(a[field]); valB = parseFloat(b[field]); }
            if (field === 'Sample Size') {
                valA = parseInt(String(a.Participants || a['Sample Size'] || '').replace(/,/g, ''), 10);
                valB = parseInt(String(b.Participants || b['Sample Size'] || '').replace(/,/g, ''), 10);
                if (Number.isNaN(valA)) valA = currentSort.direction === 'asc' ? Infinity : -Infinity;
                if (Number.isNaN(valB)) valB = currentSort.direction === 'asc' ? Infinity : -Infinity;
            }
            if (field === 'Quality Score') {
                valA = qualityOrder[a[field]] ?? qualityOrder.Fair;
                valB = qualityOrder[b[field]] ?? qualityOrder.Fair;
            }
            if (valA < valB) return currentSort.direction === 'asc' ? -1 : 1;
            if (valA > valB) return currentSort.direction === 'asc' ? 1 : -1;
            return 0;
        });
    }

    window.handleSort = (field) => {
        if (currentSort.field === field) currentSort.direction = currentSort.direction === 'asc' ? 'desc' : 'asc';
        else { currentSort.field = field; currentSort.direction = 'asc'; }

        sortCurrentStudies();
        renderStudiesTable();
    };

    function updateSortIcons() {
        document.querySelectorAll('th.sortable').forEach(th => th.classList.remove('sort-asc', 'sort-desc'));
        const map = { 'Study': 'th-study', 'Effect Size': 'th-es', 'Sample Size': 'th-n-cases', 'Quality Score': 'th-quality', 'Year': 'th-year', 'Journal': 'th-journal' };
        const id = map[currentSort.field];
        if (id) {
            const el = document.getElementById(id);
            if (el) el.classList.add(currentSort.direction === 'asc' ? 'sort-asc' : 'sort-desc');
        }
    }

    function updateLastUpdated(ts = null) {
        if (!elements.lastUpdated || ts === null || ts === '') return;
        const date = Number.isFinite(Number(ts))
            ? new Date(Number(ts) * 1000)
            : new Date(String(ts).replace(' ', 'T'));
        if (Number.isNaN(date.getTime())) return;
        elements.lastUpdated.textContent = date.toLocaleString();
        elements.lastUpdated.setAttribute('datetime', date.toISOString());
    }
    function clearPreviousAnalysis(data) {
        lastHeadlineData = null;
        lastHeadlineStudyCount = null;
        for (const name of ['headlineResult', 'heterogeneityStats', 'influenceSection', 'pooledPowerAnalysis']) {
            if (elements[name]) elements[name].classList.add('hidden');
        }
        for (const name of ['pooledEs', 'pooledCi', 'valI2', 'valTau2', 'valEggers']) {
            if (elements[name]) elements[name].textContent = 'NA';
        }
        if (elements.looTbody) elements.looTbody.innerHTML = '';
        for (const [name, field] of [['forestPlot','plot_url'], ['funnelPlot','funnel_plot_url'], ['baujatPlot','baujat_plot_url']]) {
            if (elements[name] && !data[field]) elements[name].removeAttribute('src');
            if (elements[name]) elements[name].classList.toggle('hidden', !data[field]);
        }
        const notice = document.getElementById('pooling-status-notice');
        if (notice) notice.classList.toggle('hidden', Boolean(data.headline));
    }

    function mergeCohortSelectionUpdates(data) {
        if (Array.isArray(data.studies)) {
            const cohortRowKey = row => row.cohort_selection_record_id || row.cohort_record_metadata_id || JSON.stringify(['PMID','Study','Effect Size','Lower CI','Upper CI'].map(key=>String(row[key] ?? '')));
            const selection = new Map(data.studies.map(row=>[cohortRowKey(row),row]));
            for (const row of [...allStudies, ...currentStudies]) {
                const update = selection.get(cohortRowKey(row));
                if (update) {
                    for (const field of ['Cohort Name','Cohort Publication Date','cohort_provenance','cohort_ids','cohort_selection_record_id','cohort_record_metadata_id','cohort_record_metadata','cohort_record_metadata_source']) {
                        if (field in update) row[field] = update[field];
                    }
                    row['Settings Pooling Selected'] = update['Settings Pooling Selected'];
                    row.population_estimate = update.population_estimate;
                    if (update.cohort_selection_evaluated === true) {
                        row.cohort_latest_excluded = update.cohort_latest_excluded === true;
                        row.cohort_selection_reason = update.cohort_selection_reason;
                        row.cohort_selection_evaluated = true;
                    }
                }
            }
            window.CaseCounts.rememberSelection(currentStudies);
            renderStudiesTable();
            window.CaseCounts.restoreSelection(currentStudies);
        }
    }

    function updateResultsUI(data, analysisContext = null) {
        data = window.AnalysisSettings.receive(data);
        mergeCohortSelectionUpdates(data);

        clearPreviousAnalysis(data);
        if (analysisContext) {
            lastAnalysisContext = {
                disease: analysisContext.disease,
                exposure: analysisContext.exposure,
                smoking_status: analysisContext.smoking_status || 'all',
                ethnicity: analysisContext.ethnicity || 'all',
                gender: analysisContext.gender || 'all'
            };
        }
        for (const plot of [elements.forestPlot, elements.funnelPlot, elements.baujatPlot]) {
            if (plot) plot.dataset.smokingStatus = data.smoking_status || lastAnalysisContext?.smoking_status || 'all';
            if (plot) plot.dataset.ethnicity = data.ethnicity || lastAnalysisContext?.ethnicity || 'all';
            if (plot) plot.dataset.gender = data.gender || lastAnalysisContext?.gender || 'all';
        }
        const smokingScopeNotice = document.getElementById('analysis-smoking-status');
        if (smokingScopeNotice) {
            const scope = data.smoking_status || lastAnalysisContext?.smoking_status || 'all';
            smokingScopeNotice.textContent = uiText('Smoking status: {status}', {
                status: uiText(window.MetaBreathSmoking.label(scope))
            });
            const ethnicity = data.ethnicity || lastAnalysisContext?.ethnicity || elements.filterEthnicity?.value || 'all';
            smokingScopeNotice.textContent += ' · ' + uiText('Study ethnicity: {ethnicity}', {
                ethnicity: uiText(ethnicity === 'all' ? 'All' : ethnicity)
            });
            const gender = data.gender || lastAnalysisContext?.gender || elements.filterGender?.value || 'all';
            smokingScopeNotice.textContent += ' · ' + uiText('Study gender: {gender}', {
                gender: uiText({all: 'Both', male: 'Male', female: 'Female'}[gender] || 'Both')
            });
            const caseNote = data.effect_size_conversion?.case_estimation_note;
            if (caseNote) smokingScopeNotice.textContent += ' · ' + uiText(caseNote);
        }
        if (elements.forestPlot && data.plot_url) elements.forestPlot.src = window.AnalysisSettings.plotUrl(data.plot_url);
        if (elements.funnelPlot && data.funnel_plot_url) elements.funnelPlot.src = window.AnalysisSettings.plotUrl(data.funnel_plot_url);

        if (data.headline && elements.headlineResult) {
            elements.headlineResult.classList.remove('hidden');
            elements.pooledEs.textContent = data.headline.pooled_es;
            elements.pooledCi.textContent = `${data.headline.ci_low}, ${data.headline.ci_upp}`;

            // Since the pooled result is now explicitly calculated as an RR in the backend,
            // we no longer need to show the estimated OR/HR conversions for the headline.
            const rrContainer = document.getElementById('estimated-rr-container');
            if (rrContainer) {
                rrContainer.style.display = 'none';
            }

            // Save original data for measure transformation toggle
            lastHeadlineData = JSON.parse(JSON.stringify(data.headline));
            const interpretationCount = String(data.headline.results_interpretation || '').match(
                /^The pooled analysis of (\d+) studies/i
            );
            lastHeadlineStudyCount = Number(data.headline.n_studies)
                || (interpretationCount ? Number(interpretationCount[1]) : null)
                || (Array.isArray(data.studies) ? data.studies.length : null);
            if (elements.displayMeasure) {
                // Reset to RR whenever new data is loaded
                elements.displayMeasure.value = window.AnalysisSettings.get().effect_measure;
            }
            applyResultMeasureTransformation();

            // Heterogeneity & Egger's
            if (elements.heterogeneityStats) {
                elements.heterogeneityStats.classList.remove('hidden');
                elements.valI2.textContent = data.headline.i2 !== null ? data.headline.i2 : '-';
                elements.valTau2.textContent = data.headline.tau2 !== null ? data.headline.tau2 : '-';
                elements.valEggers.textContent = (data.headline.eggers_p !== null && data.headline.eggers_p !== undefined) ? data.headline.eggers_p.toFixed(4) : '-';
            }

            // Pooled Power Analysis Update
            updatePooledPowerAnalysis();
            if (elements.pooledIncidence && !elements.pooledIncidence.hasListener) {
                elements.pooledIncidence.addEventListener('input', updatePooledPowerAnalysis);
                elements.pooledIncidence.hasListener = true;
            }
            if (elements.powerAlpha && !elements.powerAlpha.hasListener) {
                elements.powerAlpha.addEventListener('input', updatePooledPowerAnalysis);
                elements.powerAlpha.hasListener = true;
            }
            if (elements.powerValue && !elements.powerValue.hasListener) {
                elements.powerValue.addEventListener('input', updatePooledPowerAnalysis);
                elements.powerValue.hasListener = true;
            }
            if (elements.powerSides && !elements.powerSides.hasListener) {
                elements.powerSides.addEventListener('change', updatePooledPowerAnalysis);
                elements.powerSides.hasListener = true;
            }
            if (elements.powerEffect && !elements.powerEffect.hasListener) {
                elements.powerEffect.addEventListener('change', updatePooledPowerAnalysis);
                elements.powerEffect.hasListener = true;
            }
            if (elements.powerArms && !elements.powerArms.hasListener) {
                elements.powerArms.addEventListener('change', updatePooledPowerAnalysis);
                elements.powerArms.hasListener = true;
            }

            // Influence & Sensitivity
            if (elements.influenceSection) {
                if (data.baujat_plot_url || (data.headline.loo_results && data.headline.loo_results.length > 0)) {
                    elements.influenceSection.classList.remove('hidden');
                    if (elements.baujatPlot && data.baujat_plot_url) {
                        elements.baujatPlot.src = window.AnalysisSettings.plotUrl(data.baujat_plot_url);
                    }
                    if (elements.looTbody) {
                        elements.looTbody.innerHTML = '';
                        (data.headline.loo_results || []).forEach(res => {
                            const tr = document.createElement('tr');
                            tr.innerHTML = `
                                <td class="notranslate" translate="no">${res.omitted}</td>
                                <td data-loo-significant="${Boolean(res.is_significant)}" style="color: ${res.is_significant ? '#b91c1c' : '#666'}">
                                    ${(res.pooled_es !== undefined && res.pooled_es !== null) ? res.pooled_es.toFixed(2) : '-'} (${(res.ci_low !== undefined && res.ci_low !== null) ? res.ci_low.toFixed(2) : '-'}, ${(res.ci_upp !== undefined && res.ci_upp !== null) ? res.ci_upp.toFixed(2) : '-'})
                                </td>
                            `;
                            elements.looTbody.appendChild(tr);
                        });
                    }
                } else {
                    elements.influenceSection.classList.add('hidden');
                }
            }
        }
        // The app update date comes from the published inventory, not a rerun timestamp.


        // Update Table Head
        const thCases = document.getElementById('th-n-cases');
        if (thCases && elements.outcome) {
            const term = 'Cases';
            thCases.innerHTML = `N<span class="sort-icon"></span> / ${term}`;
        }
    }

    // Measure Transformation Logic
    if (elements.displayMeasure) {
        elements.displayMeasure.addEventListener('change', applyResultMeasureTransformation);
    }

    function applyResultMeasureTransformation() {
        if (!lastHeadlineData || !elements.pooledEs || !elements.pooledCi) return;
        const measure = window.AnalysisSettings.get().effect_measure;
        const convert = value => window.AnalysisSettings.convert(value, 'RR', measure);
        const es = convert(lastHeadlineData.pooled_es), low = convert(lastHeadlineData.ci_low), upp = convert(lastHeadlineData.ci_upp);
        const pi_low = convert(lastHeadlineData.pi_low), pi_upp = convert(lastHeadlineData.pi_upp);
        const fmt = value => Number.isFinite(value) ? value.toFixed(2) : 'N/A';
        const label = {RR:'Pooled Relative Risk (RR)',HR:'Pooled Hazard Ratio (HR)',OR:'Pooled Odds Ratio (OR)'}[measure];
        if (elements.pooledLabel) elements.pooledLabel.textContent = uiText(label);
        elements.pooledEs.textContent = fmt(es);
        elements.pooledCi.textContent = `${fmt(low)}, ${fmt(upp)}`;
        if (elements.piContainer && elements.pooledPi) {
            elements.pooledPi.textContent = `${fmt(pi_low)}, ${fmt(pi_upp)}`;
            elements.piContainer.style.display = Number.isFinite(pi_low) && Number.isFinite(pi_upp) ? 'inline' : 'none';
        }
        if (typeof renderHeadlineInterpretation === 'function') renderHeadlineInterpretation(measure,es,low,upp);
        else if (elements.interpretation) elements.interpretation.textContent = `${measure}: ${fmt(es)} (95% CI ${fmt(low)}–${fmt(upp)}).`;
        if (typeof renderResultsInterpretation === 'function') renderResultsInterpretation(measure,es,low,upp);
        else if (elements.resultsInterpretation) elements.resultsInterpretation.textContent = `Pooled ${measure} ${fmt(es)} (95% CI ${fmt(low)}–${fmt(upp)}), using the reference risk and conversion assumptions in Settings.`;
        if (typeof renderFunnelInterpretation === 'function') renderFunnelInterpretation();
        updatePooledPowerAnalysis();
    }

    function updatePooledPowerAnalysis() {
        window.AnalysisSettings.power(elements, lastHeadlineData);
    }

    // --- Tab Switching Logic (Removed as only one tab remains) ---

    // --- Power Calculator Logic (Helper for integrated results calculator) ---
    function getZ(p) {
        if (p < 0.5) return -getZ(1 - p);
        const t = Math.sqrt(-2.0 * Math.log(1.0 - p));
        const c0 = 2.515517, c1 = 0.802853, c2 = 0.010328;
        const d1 = 1.432788, d2 = 0.189269, d3 = 0.001308;
        return t - (c0 + c1 * t + c2 * t * t) / (1.0 + d1 * t + d2 * t * t + d3 * t * t * t);
    }

    window.addEventListener('metabreath:languagechange', () => {
        if (elements.updateBtn) {
            elements.updateBtn.textContent = uiText(elements.updateBtn.disabled ? 'Updating...' : 'Update Analysis');
        }
        if (currentStudies.length) renderStudiesTable();
        if (lastHeadlineData) applyResultMeasureTransformation();
    });
});
