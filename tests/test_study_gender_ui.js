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
const genderChange = between('    if (elements.filterGender) {', '    if (elements.filterTiming)');
const analysis = between('    async function runAnalysis() {', '    // Update (Re-analyze) Logic');

const html = fs.readFileSync(path.join(root, 'templates/index.html'), 'utf8');
const genderSelect = html.match(/<select\b[^>]*\bid="filter-gender"[^>]*>([\s\S]*?)<\/select>/);
assert(genderSelect, 'Extracted Studies must expose a gender dropdown.');
const genderOptions = Array.from(genderSelect[1].matchAll(/<option\b[^>]*\bvalue="([^"]+)"[^>]*>/g), match => match[1]);
assert.deepStrictEqual(genderOptions, ['all', 'male', 'female'], 'All is the default; only explicit male/female groups have separate options.');

const rows = [
    {'Record ID': 'male-asian-past', Gender: 'Male', gender_group: 'male', Ethnicity: 'Asian', 'Smoking Status': 'Former', Timing: 'Prospective'},
    {'Record ID': 'male-asian-current', Gender: 'Men', gender_group: 'male', Ethnicity: 'Asian', 'Smoking Status': 'Current', Timing: 'Retrospective'},
    {'Record ID': 'male-white-trial', Gender: 'Male', gender_group: 'male', Ethnicity: 'White', 'Smoking Status': 'Never', Design: 'Clinical Trials'},
    {'Record ID': 'female-white-past', Gender: 'Female', gender_group: 'female', Ethnicity: 'White', 'Smoking Status': 'Former', Timing: 'Prospective'},
    {'Record ID': 'female-asian-past', Gender: 'Women', gender_group: 'female', Ethnicity: 'Asian', 'Smoking Status': 'Former', Timing: 'Prospective'},
    {'Record ID': 'mixed', Gender: 'Both', gender_group: 'mixed', Ethnicity: 'Asian', 'Smoking Status': 'Never', Timing: 'Prospective'},
    {'Record ID': 'unknown', Gender: 'Unknown', gender_group: 'unknown', Ethnicity: 'White', 'Smoking Status': 'Former', Timing: 'Prospective'},
    {'Record ID': 'missing', Ethnicity: 'Asian', 'Smoking Status': 'Never', Timing: 'Prospective'},
    {'Record ID': 'raw-male', Gender: 'Male', Ethnicity: 'Asian', 'Smoking Status': 'Former', Timing: 'Prospective'}
];
const filterContext = {
    window: {MetaBreathSmoking: smoking}, allStudies: rows, currentStudies: [],
    elements: {filterGender: {value: 'all'}, filterEthnicity: {value: 'all'}, filterSmokingStatus: {value: 'all'}, filterTiming: {value: 'All'}},
    sortCurrentStudies() {}, renderStudiesTable() {}
};
vm.createContext(filterContext);
vm.runInContext(smokingSelection + filters, filterContext);
function filteredIds(gender, ethnicity = 'all', status = 'all', timing = 'All') {
    filterContext.elements.filterGender = gender === undefined ? undefined : {value: gender};
    filterContext.elements.filterEthnicity.value = ethnicity;
    filterContext.elements.filterSmokingStatus.value = status;
    filterContext.elements.filterTiming.value = timing;
    vm.runInContext('applyFilters();', filterContext);
    return Array.from(filterContext.currentStudies, row => row['Record ID']);
}
for (const gender of ['all', '', undefined]) {
    assert.deepStrictEqual(filteredIds(gender), rows.map(row => row['Record ID']), 'All or an absent gender selection must retain mixed, unknown, and missing groups.');
}
assert.deepStrictEqual(filteredIds('male'), ['male-asian-past', 'male-asian-current', 'male-white-trial', 'mixed', 'unknown', 'missing', 'raw-male']);
assert.deepStrictEqual(filteredIds('female'), ['female-white-past', 'female-asian-past', 'mixed', 'unknown', 'missing']);
assert.deepStrictEqual(filteredIds('male', 'Asian', 'past', 'Prospective'), ['male-asian-past', 'raw-male']);
assert.deepStrictEqual(filteredIds('female', 'Asian', 'past', 'Prospective'), ['female-asian-past']);
assert.deepStrictEqual(filteredIds('male', 'White', 'never_past', 'Clinical Trials'), ['male-white-trial']);
assert.deepStrictEqual(filteredIds('female', 'White', 'current'), []);
assert.deepStrictEqual(filteredIds('all', 'Asian', 'never'), ['mixed', 'missing']);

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
        filterGender: {addEventListener(event, callback) {assert.equal(event, 'change'); change = callback;}},
        loading: {classList: classList(loading ? [] : ['hidden'])}
    }, lastAnalysisContext: hasContext ? {gender: 'male'} : null, allStudies: studies,
    syncSmokingScopeLinks() {}, applyFilters() {filterCalls++;}, runAnalysis() {analysisCalls++;}};
    vm.createContext(fixture);
    vm.runInContext(genderChange, fixture);
    change();
    assert.equal(filterCalls, 1);
    assert.equal(analysisCalls, expected, 'Changing gender must rerun an existing or pending analysis.');
}

// Parse real CSV quoting so recorded gender may contain commas, quotes, or newlines.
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
for (const scope of ['all', 'male', 'female', undefined]) {
    let csv;
    let clicked = false;
    const anchor = {style: {}, click() {clicked = true;}, remove() {}};
    const exportRows = [
        {Study: 'Example', Gender: 'Male, as "reported"\nin the article', gender_group: 'male', Ethnicity: 'Asian'},
        {Study: 'Missing classification'}
    ];
    const fixture = {currentStudies: exportRows,
        elements: {filterGender: scope === undefined ? undefined : {value: scope}, filterEthnicity: {value: 'Asian'}, filterSmokingStatus: {value: 'all'}},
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
    assert.equal(cell(0, 'Gender'), exportRows[0].Gender, 'CSV must preserve the recorded gender text.');
    assert.equal(cell(1, 'Gender'), 'Unknown');
    assert.equal(cell(0, 'Gender scope'), scope || 'all');
    assert.equal(cell(1, 'Gender scope'), scope || 'all');
    assert.equal(cell(0, 'Ethnicity scope'), 'Asian');
    assert.match(anchor.download, /^[a-z0-9_.-]+\.csv$/);
    assert(anchor.download.includes(`_gender-${scope || 'all'}_`));
}

async function testReanalysis() {
    const calls = [];
    const fixture = {elements: {filterGender: {value: 'female'}, filterEthnicity: {value: 'White'}}, lastAnalysisContext: null,
        window: {CaseCounts: {minimum: () => 0}, AnalysisSettings: {get: () => ({effect_measure: 'RR'})}},
        selectedDiseaseValue: () => 'Lung', selectedExposureValue: () => 'Coffee', selectedSmokingStatus: () => 'past',
        selectedQualityFilter: () => 'Moderate+', fairQualityRequested: () => false, uiText: value => value,
        fetch: async (url, options) => {calls.push({url, body: JSON.parse(options.body)}); return {ok: true, json: async () => ({headline: {n_studies: 1}})};}
    };
    vm.createContext(fixture);
    vm.runInContext(reanalysis, fixture);
    fixture.chosen = [rows[0], rows[2]];
    await vm.runInContext("requestReanalysis(chosen, {disease: 'Lung', exposure: 'Coffee', smoking_status: 'never_past', ethnicity: 'Asian', gender: 'male'});", fixture);
    assert.equal(calls[0].body.gender, 'male', 'Captured context must take precedence over the current dropdown.');
    assert.equal(calls[0].body.ethnicity, 'Asian');
    assert.equal(calls[0].body.smoking_status, 'never_past');
    fixture.lastAnalysisContext = {disease: 'Lung', exposure: 'Coffee', gender: 'all'};
    await vm.runInContext('requestReanalysis(chosen);', fixture);
    assert.equal(calls[1].body.gender, 'all');
    fixture.lastAnalysisContext = null;
    await vm.runInContext('requestReanalysis(chosen);', fixture);
    assert.equal(calls[2].body.gender, 'female', 'Missing context must use the dropdown.');
    delete fixture.elements.filterGender;
    await vm.runInContext('requestReanalysis(chosen);', fixture);
    assert.equal(calls[3].body.gender, 'all');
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
        elements: {filterGender: {value: 'male'}, filterEthnicity: {value: 'White'}, filterSmokingStatus: {value: 'all'}, outcome: {value: 'Incidence'},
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
    assert.equal(calls[0].body.gender, 'male');
    fixture.elements.filterGender.value = 'female';
    const second = vm.runInContext('runAnalysis();', fixture);
    await tick();
    assert.equal(calls[1].body.gender, 'female');
    calls[0].respond({studies: [rows[2]]});
    await first;
    assert.equal(calls.length, 2, 'Stale initial response must not start reanalysis.');
    assert.equal(fixture.allStudies.length, 0, 'Stale response must not replace the study table.');
    assert.equal(displayed.length, 0);
    assert(!fixture.elements.loading.classList.contains('hidden'), 'Stale completion must not hide active loading.');
    calls[1].respond({studies: [rows[3], {...rows[3], 'Record ID': 'unchecked', selected: false},
        {...rows[3], 'Record ID': 'disabled', disabled: true}, rows[2], rows[4], rows[5], rows[6]]});
    await tick();
    assert.equal(calls[2].url, '/reanalyze');
    assert.equal(calls[2].body.gender, 'female');
    assert.equal(calls[2].body.ethnicity, 'White');
    assert.deepStrictEqual(calls[2].body.studies.map(row => row['Record ID']), ['female-white-past', 'unknown'], 'Only checked matching or unspecified women’s analysis rows in the selected ethnicity are reanalyzed.');
    fixture.elements.filterGender.value = 'all';
    fixture.elements.filterEthnicity.value = 'all';
    const third = vm.runInContext('runAnalysis();', fixture);
    await tick();
    assert.equal(calls[3].body.gender, 'all');
    calls[3].respond({studies: [rows[5], rows[6], rows[7]]});
    await tick();
    assert.equal(calls[4].body.gender, 'all');
    assert.deepStrictEqual(calls[4].body.studies.map(row => row['Record ID']), ['mixed', 'unknown', 'missing']);
    calls[4].respond({headline: {n_studies: 3}, marker: 'All gender result'});
    await third;
    calls[2].respond({headline: {n_studies: 1}, marker: 'Obsolete female result'});
    await second;
    assert.equal(displayed.length, 1, 'Stale reanalysis must not overwrite a newer gender result.');
    assert.equal(displayed[0].data.marker, 'All gender result');
    assert.equal(displayed[0].context.gender, 'all', 'Displayed context must preserve the gender captured for its request.');
    assert.deepStrictEqual(Array.from(fixture.currentStudies, row => row['Record ID']), ['mixed', 'unknown', 'missing']);
    assert(fixture.elements.loading.classList.contains('hidden'));
}

(async () => {
    await testReanalysis();
    await testAnalysisRaces();
    console.log('Gender UI defaults, filtering, scoped requests, selected rows, CSV scope, dropdown changes, and stale response protection passed.');
})().catch(error => {console.error(error); process.exitCode = 1;});
