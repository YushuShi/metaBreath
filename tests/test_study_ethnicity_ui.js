const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const root = path.resolve(__dirname, '..');
const source = fs.readFileSync(path.join(root, 'static/script.js'), 'utf8');
const smoking = require(path.join(root, 'static/smoking_status.js'));
function between(start, end) {
    const first = source.indexOf(start);
    const last = source.indexOf(end, first + start.length);
    assert(first >= 0 && last > first, `Missing script boundaries: ${start}`);
    return source.slice(first, last);
}
const smokingSelection = between('    function selectedSmokingStatus() {', '    function syncSmokingScopeLinks()');
const filters = between('    function applyFilters() {', '    function selectedDiseaseOption()');
const selectedRows = between('    function selectedStudiesFromTable() {', '    async function requestReanalysis(');
const measurement = source.slice(source.indexOf('    function selectedMeasurement() {'), source.indexOf('    function applyFilters() {'));
const reanalysis = measurement + between('    async function requestReanalysis(', '    // Run Analysis Function');
const csvExport = between('    function csvCell(value) {', '    // Select All / Export');
const ethnicityChange = between('    if (elements.filterEthnicity) {', '    if (elements.filterTiming)');
const analysis = between('    async function runAnalysis() {', '    // Update (Re-analyze) Logic');

const rows = [
    {'Record ID': 'asian-past', Ethnicity: 'Asian', 'Smoking Status': 'Former', Timing: 'Prospective'},
    {'Record ID': 'asian-current', Ethnicity: 'Asian', 'Smoking Status': 'Current', Timing: 'Retrospective'},
    {'Record ID': 'asian-trial', Ethnicity: 'Asian', 'Smoking Status': 'Never', Design: 'Clinical Trials'},
    {'Record ID': 'white-past', Ethnicity: 'White', 'Smoking Status': 'Former', Timing: 'Prospective'},
    {'Record ID': 'mixed', Ethnicity: 'Mixed', 'Smoking Status': 'Never', Timing: 'Prospective'},
    {'Record ID': 'unknown', Ethnicity: 'Unknown', 'Smoking Status': 'Former', Timing: 'Prospective'},
    {'Record ID': 'missing', 'Smoking Status': 'Never', Timing: 'Prospective'}
];
const filterContext = {
    window: {MetaBreathSmoking: smoking}, allStudies: rows, currentStudies: [],
    elements: {filterEthnicity: {value: 'all'}, filterSmokingStatus: {value: 'all'}, filterTiming: {value: 'All'}},
    sortCurrentStudies() {}, renderStudiesTable() {}
};
vm.createContext(filterContext);
vm.runInContext(smokingSelection + filters, filterContext);
function filteredIds(ethnicity, status = 'all', timing = 'All') {
    filterContext.elements.filterEthnicity.value = ethnicity;
    filterContext.elements.filterSmokingStatus.value = status;
    filterContext.elements.filterTiming.value = timing;
    vm.runInContext('applyFilters();', filterContext);
    return Array.from(filterContext.currentStudies, row => row['Record ID']);
}
assert.deepStrictEqual(filteredIds('all'), rows.map(row => row['Record ID']), 'All must retain Unknown and missing ethnicity.');
for (const [ethnicity, expected] of [
    ['Asian', ['asian-past', 'asian-current', 'asian-trial']], ['White', ['white-past']],
    ['Mixed', ['mixed']], ['Unknown', ['unknown', 'missing']]
]) assert.deepStrictEqual(filteredIds(ethnicity), expected, ethnicity);
assert.deepStrictEqual(filteredIds('Asian', 'past', 'Prospective'), ['asian-past']);
assert.deepStrictEqual(filteredIds('White', 'past', 'Prospective'), ['white-past']);
assert.deepStrictEqual(filteredIds('Asian', 'never_past', 'Clinical Trials'), ['asian-trial']);
assert.deepStrictEqual(filteredIds('Unknown', 'never', 'Prospective'), ['missing']);
assert.deepStrictEqual(filteredIds('Mixed', 'current'), []);

function classList(initial = []) {
    const values = new Set(initial);
    return {add: value => values.add(value), remove: value => values.delete(value), contains: value => values.has(value)};
}
for (const [hasContext, studies, loading, expected] of [
    [false, [], false, 0], [true, [], false, 1], [false, rows, false, 1], [false, [], true, 1]
]) {
    let change;
    let filterCalls = 0;
    let analysisCalls = 0;
    const fixture = {elements: {
        filterEthnicity: {addEventListener(event, callback) {assert.equal(event, 'change'); change = callback;}},
        loading: {classList: classList(loading ? [] : ['hidden'])}
    }, lastAnalysisContext: hasContext ? {ethnicity: 'Asian'} : null, allStudies: studies,
    syncSmokingScopeLinks() {}, applyFilters() {filterCalls++;}, runAnalysis() {analysisCalls++;}};
    vm.createContext(fixture);
    vm.runInContext(ethnicityChange, fixture);
    change();
    assert.equal(filterCalls, 1);
    assert.equal(analysisCalls, expected, 'Changing ethnicity must rerun an existing or pending analysis.');
}

// Parse real CSV quoting so supporting text may contain commas, quotes, or newlines.
function parseCsv(csv) {
    const records = [];
    let record = [], value = '', quoted = false;
    const text = csv.replace(/^\uFEFF/, '');
    for (let i = 0; i < text.length; i++) {
        const ch = text[i];
        if (ch === '"') {
            if (quoted && text[i + 1] === '"') {value += '"'; i++;}
            else quoted = !quoted;
        } else if (!quoted && ch === ',') {record.push(value); value = '';}
        else if (!quoted && ch === '\r' && text[i + 1] === '\n') {
            record.push(value); records.push(record); record = []; value = ''; i++;
        } else value += ch;
    }
    record.push(value); records.push(record);
    return records;
}
for (const scope of ['all', 'Middle Eastern/North African']) {
    let csv;
    let clicked = false;
    const anchor = {style: {}, click() {clicked = true;}, remove() {}};
    const exportRows = [
        {Study: 'Example', Ethnicity: 'Asian', 'Ethnicity Basis': 'Reported ethnicity',
            'Ethnicity Supporting Text': 'Participants were "Asian", as reported.'},
        {Study: 'Missing classification'}
    ];
    const fixture = {currentStudies: exportRows,
        elements: {filterEthnicity: {value: scope}, filterSmokingStatus: {value: 'all'}},
        window: {CaseCounts: {minimum: () => 0}, AnalysisSettings: {get: () => ({baseline_source: 'seer'})}},
        document: {querySelector: () => ({checked: true, disabled: false}), createElement: () => anchor, body: {appendChild() {}}},
        Blob: class {constructor(parts) {csv = parts.join('');}},
        URL: {createObjectURL: () => 'blob:csv', revokeObjectURL() {}}, setTimeout() {},
        selectedSmokingStatus: () => 'all', selectedDiseaseValue: () => 'Lung cancer', selectedExposureValue: () => 'Coffee/tea',
        studyIdentifier: () => '', isPrimaryPoolingEstimate: () => true, uiText: value => value};
    vm.createContext(fixture);
    vm.runInContext(csvExport + 'exportStudiesToCsv();', fixture);
    const [header, ...values] = parseCsv(csv);
    const cell = (row, column) => values[row][header.indexOf(column)];
    assert(clicked);
    assert.equal(cell(0, 'Ethnicity'), 'Asian');
    assert.equal(cell(1, 'Ethnicity'), 'Unknown');
    assert.equal(cell(0, 'Ethnicity Basis'), exportRows[0]['Ethnicity Basis']);
    assert.equal(cell(0, 'Ethnicity Supporting Text'), exportRows[0]['Ethnicity Supporting Text']);
    assert.equal(cell(0, 'Ethnicity scope'), scope);
    assert.equal(cell(1, 'Ethnicity scope'), scope);
    assert.equal(cell(1, 'Ethnicity Basis'), '');
    assert.match(anchor.download, /^[a-z0-9_.-]+\.csv$/);
    assert(anchor.download.includes(`_ethnicity-${scope.toLowerCase().replace(/[^a-z0-9]+/g, '-')}_`));
}

async function testReanalysis() {
    const calls = [];
    const fixture = {elements: {filterEthnicity: {value: 'White'}}, lastAnalysisContext: null,
        window: {CaseCounts: {minimum: () => 0}, AnalysisSettings: {get: () => ({effect_measure: 'RR'})}},
        selectedDiseaseValue: () => 'Lung', selectedExposureValue: () => 'Coffee', selectedSmokingStatus: () => 'past',
        selectedQualityFilter: () => 'Moderate+', fairQualityRequested: () => false, uiText: value => value,
        fetch: async (url, options) => {calls.push({url, body: JSON.parse(options.body)}); return {ok: true, json: async () => ({headline: {n_studies: 1}})};}
    };
    vm.createContext(fixture);
    vm.runInContext(reanalysis, fixture);
    fixture.chosen = [rows[0], rows[2]];
    await vm.runInContext("requestReanalysis(chosen, {disease: 'Lung', exposure: 'Coffee', smoking_status: 'never_past', ethnicity: 'Asian'});", fixture);
    assert.equal(calls[0].body.ethnicity, 'Asian', 'Captured context must take precedence over the current dropdown.');
    assert.equal(calls[0].body.smoking_status, 'never_past');
    assert.deepStrictEqual(calls[0].body.studies, fixture.chosen);
    fixture.lastAnalysisContext = {disease: 'Lung', exposure: 'Coffee', ethnicity: 'Mixed'};
    await vm.runInContext('requestReanalysis(chosen);', fixture);
    assert.equal(calls[1].body.ethnicity, 'Mixed');
    fixture.lastAnalysisContext = null;
    await vm.runInContext('requestReanalysis(chosen);', fixture);
    assert.equal(calls[2].body.ethnicity, 'White', 'Missing context must use the dropdown.');
    delete fixture.elements.filterEthnicity;
    await vm.runInContext('requestReanalysis(chosen);', fixture);
    assert.equal(calls[3].body.ethnicity, 'all');
    for (const call of calls) {
        assert.equal(call.url, '/reanalyze');
        assert.deepStrictEqual(call.body.studies, fixture.chosen);
    }
}

const tick = () => new Promise(resolve => setImmediate(resolve));
async function testAnalysisRaces() {
    const calls = [], displayed = [];
    const fixture = {
        allStudies: [], currentStudies: [], latestAnalysisRequest: 0, reviewStoreWarningShown: false,
        elements: {filterEthnicity: {value: 'Asian'}, filterSmokingStatus: {value: 'all'}, outcome: {value: 'Incidence'},
            loading: {classList: classList(['hidden'])}, results: {classList: classList(['hidden'])}, errorMsg: {classList: classList(['hidden'])}},
        window: {MetaBreathSmoking: smoking, CaseCounts: {minimum: () => 0}, AnalysisSettings: {ready: Promise.resolve(), get: () => ({})}},
        selectedDiseaseValue: () => 'Lung', selectedExposureValue: () => 'Coffee', selectedQualityFilter: () => 'Moderate+',
        fairQualityRequested: () => false, sortCurrentStudies() {}, renderStudiesTable() {}, uiText: value => value,
        document: {querySelectorAll: () => fixture.currentStudies.map((row, index) => ({
            checked: row.selected !== false, disabled: row.disabled === true, dataset: {index: String(index)}
        }))},
        updateResultsUI(data, context) {displayed.push({data, context});},
        alert(message) {throw new Error(message);}, console,
        fetch(url, options) {
            return new Promise(resolve => calls.push({url, body: JSON.parse(options.body),
                respond(data) {resolve({ok: true, json: async () => data});}}));
        }
    };
    vm.createContext(fixture);
    vm.runInContext(smokingSelection + filters + selectedRows + reanalysis + analysis, fixture);
    const first = vm.runInContext('runAnalysis();', fixture);
    await tick();
    assert.equal(calls[0].body.ethnicity, 'Asian');
    fixture.elements.filterEthnicity.value = 'White';
    const second = vm.runInContext('runAnalysis();', fixture);
    await tick();
    assert.equal(calls[1].body.ethnicity, 'White');
    calls[0].respond({studies: [rows[0]]});
    await first;
    assert.equal(calls.length, 2, 'Stale initial response must not start reanalysis.');
    assert.equal(fixture.allStudies.length, 0, 'Stale response must not replace the study table.');
    assert.equal(displayed.length, 0);
    assert(!fixture.elements.loading.classList.contains('hidden'), 'Stale completion must not hide active loading.');
    calls[1].respond({studies: [rows[3], {...rows[3], 'Record ID': 'unchecked', selected: false},
        {...rows[3], 'Record ID': 'disabled', disabled: true}, rows[5]]});
    await tick();
    assert.equal(calls[2].url, '/reanalyze');
    assert.equal(calls[2].body.ethnicity, 'White');
    assert.deepStrictEqual(calls[2].body.studies.map(row => row['Record ID']), ['white-past'], 'Only checked eligible rows in the ethnicity scope are reanalyzed.');
    fixture.elements.filterEthnicity.value = 'Mixed';
    const third = vm.runInContext('runAnalysis();', fixture);
    await tick();
    assert.equal(calls[3].body.ethnicity, 'Mixed');
    calls[3].respond({studies: [rows[4], rows[3]]});
    await tick();
    assert.equal(calls[4].body.ethnicity, 'Mixed');
    assert.deepStrictEqual(calls[4].body.studies.map(row => row['Record ID']), ['mixed']);
    calls[4].respond({headline: {n_studies: 1}, marker: 'Mixed result'});
    await third;
    calls[2].respond({headline: {n_studies: 1}, marker: 'Obsolete White result'});
    await second;
    assert.equal(displayed.length, 1, 'Stale reanalysis must not overwrite a newer ethnicity result.');
    assert.equal(displayed[0].data.marker, 'Mixed result');
    assert.equal(displayed[0].context.ethnicity, 'Mixed', 'Displayed context must preserve the ethnicity captured for its request.');
    assert.deepStrictEqual(Array.from(fixture.currentStudies, row => row['Record ID']), ['mixed']);
    assert(fixture.elements.loading.classList.contains('hidden'));
}

(async () => {
    await testReanalysis();
    await testAnalysisRaces();
    console.log('Ethnicity UI filtering, scoped requests, selected rows, CSV provenance, dropdown changes, and stale response protection passed.');
})().catch(error => {console.error(error); process.exitCode = 1;});
