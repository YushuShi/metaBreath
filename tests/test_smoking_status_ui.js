const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const path = require('path');
const root = path.resolve(__dirname, '..');
const smoking = require(path.join(root, 'static/smoking_status.js'));
const caseCounts = require(path.join(root, 'static/case-counts.js'));
for (const value of ['Past', 'Former smokers', 'Previous smoker', 'ex-smokers']) {
    assert(smoking.matches({'Smoking Status': value}, 'past'), value);
    assert(!smoking.matches({'Smoking Status': value}, 'current'), value);
}
for (const [value, selection] of [['Current smokers', 'current'], ['Never smoker', 'never']]) {
    assert(smoking.matches({'Smoking Status': value}, selection));
}
for (const value of ['', 'NA', 'Mixed', 'All', 'Never and past', 'Current/former', 'Non-smokers', '60% current smokers', 'Adjusted for smoking']) {
    for (const selection of ['past', 'current', 'never', 'never_past', 'past_current']) assert(!smoking.matches({'Smoking Status': value}, selection), value);
    assert(smoking.matches({'Smoking Status': value}, 'all'));
}
assert(!smoking.matches({'Smoking Status':'never', smoking_status:'past'}, 'never'));
assert(!smoking.matches({Abstract:'All participants were former smokers.'}, 'past'));
assert(smoking.matches({smoking_status:'former'}, 'past'));
assert(smoking.matches({'Smoking Status':'not-reported',smoking_status:'active smokers'},'current'));
assert(smoking.matches({'Smoking Status':'Mixed',smoking_status_group:'past'}, 'past'));
assert(!smoking.matches({'Smoking Status':'Never',smoking_status_group:'unknown'}, 'never'));
for (const [selection, included] of [['never_past', ['never', 'past']], ['past_current', ['past', 'current']]]) {
    assert.equal(smoking.normalizeSelection(selection), selection);
    for (const status of ['never', 'past', 'current']) {
        assert.equal(smoking.matches({'Smoking Status': status}, selection), included.includes(status));
        assert.equal(smoking.matches({smoking_status_group: status}, selection), included.includes(status));
    }
    assert(smoking.matches({'Smoking Status': 'Former smokers'}, selection));
    assert(!smoking.matches({'Smoking Status': 'never', smoking_status: 'past'}, selection));
}
assert.equal(smoking.normalizeSelection('unsupported'), 'all');
assert.equal(smoking.label('never_past'), 'Never or past');
assert.equal(smoking.label('past_current'), 'Past or current smoker');

const source = fs.readFileSync(path.join(root, 'static/script.js'), 'utf8');
const filter = source.slice(source.indexOf('    function applyFilters() {'), source.indexOf('    function selectedDiseaseOption()'));
const selection = source.slice(source.indexOf('    function selectedSmokingStatus() {'), source.indexOf('    function syncSmokingScopeLinks()'));
const allStudies = [
    {'Record ID':'past-1','Smoking Status':'Former',Timing:'Prospective','Quality Score':'Good'},
    {'Record ID':'past-2','Smoking Status':'Previous',Timing:'Retrospective','Quality Score':'Good'},
    {'Record ID':'never','Smoking Status':'Never',Timing:'Prospective','Quality Score':'Good'},
    {'Record ID':'current','Smoking Status':'Current',Timing:'Prospective','Quality Score':'Good'},
    {'Record ID':'mixed','Smoking Status':'Mixed',Timing:'Prospective','Quality Score':'Good'}
];
const context = {window:{MetaBreathSmoking:smoking}, allStudies, currentStudies:[], elements:{filterSmokingStatus:{value:'past'},filterTiming:{value:'Prospective'}},sortCurrentStudies(){},renderStudiesTable(){}};
vm.createContext(context);
vm.runInContext(selection + filter + 'applyFilters();', context);
assert.deepEqual(Array.from(context.currentStudies, row=>row['Record ID']), ['past-1']);
context.elements.filterSmokingStatus.value = 'all';
vm.runInContext('applyFilters();', context);
assert.deepEqual(Array.from(context.currentStudies, row=>row['Record ID']), ['past-1','never','current','mixed']);
for (const [selection, expected] of [['never_past', ['past-1', 'never']], ['past_current', ['past-1', 'current']]]) {
    context.elements.filterSmokingStatus.value = selection;
    vm.runInContext('applyFilters();', context);
    assert.deepEqual(Array.from(context.currentStudies, row=>row['Record ID']), expected);
}

const link = {raw:'/summary?scope=lung&lang=nl&include_subexposures=no',getAttribute(){return this.raw;},setAttribute(key,value){this.raw=value;}};
const selectionLink = {raw:'/study-selection?disease=Lung&exposure=Tea',getAttribute(){return this.raw;},setAttribute(key,value){this.raw=value;}};
context.location={href:'https://example.test/?include_subexposures=no&lang=nl',origin:'https://example.test'};
context.URL=URL;
context.history={replaceState(a,b,value){context.location.href=String(value);}};
context.document={querySelectorAll(){return [link, selectionLink];}};
const syncLinks=source.slice(source.indexOf('    function syncSmokingScopeLinks() {'), source.indexOf('    if (elements.filterSmokingStatus) {'));
vm.runInContext(syncLinks,context);
context.elements.filterSmokingStatus.value='past_current';
for (const [ethnicity, gender] of [['all', 'all'], ['Asian', 'male'], ['Middle Eastern/North African', 'female'], ['Unknown', 'all']]) {
    context.elements.filterEthnicity = {value: ethnicity};
    context.elements.filterGender = {value: gender};
    vm.runInContext('syncSmokingScopeLinks();',context);
    for(const value of [link.raw, context.location.href]) {
        const query=new URL(value,'https://example.test').searchParams;
        assert.equal(query.get('smoking_status'),'past_current');
        assert.equal(query.get('ethnicity'),ethnicity);
        assert.equal(query.get('gender'),gender);
        assert.equal(query.get('include_subexposures'),'no');
        assert.equal(query.get('lang'),'nl');
    }
    const selectionQuery = new URL(selectionLink.raw, 'https://example.test').searchParams;
    assert.equal(selectionQuery.get('smoking_status'), 'past_current');
    assert.equal(selectionQuery.get('ethnicity'), ethnicity);
    assert.equal(selectionQuery.get('gender'), gender);
    assert.equal(selectionQuery.get('disease'), 'Lung');
    assert.equal(selectionQuery.get('exposure'), 'Tea');
}
context.elements.filterEthnicity.value = 'all';
context.elements.filterGender.value = 'all';
assert.equal(new URL(link.raw,'https://example.test').searchParams.get('scope'),'lung');

// Published all-population risk cannot fill smoking-stratum case counts.
const baselineHelper = source.slice(source.indexOf('    function selectedCaseBaseline(study) {'), source.indexOf('    function refreshCaseSelection()'));
const caseStart=source.indexOf('            const caseCounts = window.CaseCounts.refresh(');
const caseEnd=source.indexOf('            const eligibleEffectMeasurement =', caseStart);
assert(caseStart >= 0 && caseEnd > caseStart);
const caseLogic=source.slice(caseStart,caseEnd);
for(const [scope, baselineSource, expected] of [
    ['all','seer',20], ['past','seer',null], ['current','seer',null],
    ['never','seer',null], ['never_past','seer',null], ['past_current','seer',null],
    ['past','manual',20]
]) {
    const study={'Sample Size':1000,Cases:7,'Estimated Cases':900};
    const fixture={study,sourceStudy:study,elements:{filterSmokingStatus:{value:scope}},
        window:{CaseCounts:caseCounts,AnalysisSettings:{get:()=>({baseline_source:baselineSource}),baseline:()=>({p0:.02})}}};
    vm.createContext(fixture);
    vm.runInContext(baselineHelper + '\nfunction refreshFixture() {' + caseLogic + '\nreturn finalCasesVal;}', fixture);
    assert.equal(vm.runInContext('refreshFixture();', fixture),7);
    assert.equal(study['Estimated Cases'],null,'Reported cases must clear stale estimates.');
    assert.equal(study.Cases,7);
    study.Cases=null;
    const finalCases=vm.runInContext('refreshFixture();', fixture);
    assert.equal(study['Estimated Cases'],expected,scope+' '+baselineSource);
    if(expected===null) assert(Number.isNaN(finalCases));
    else assert.equal(finalCases,expected);
}
const exportStart=source.indexOf('    function exportStudiesToCsv() {');
const exportEnd=source.indexOf('    // Select All / Export', exportStart);
const exportLogic=source.slice(exportStart,exportEnd);
assert(exportLogic.includes("window.AnalysisSettings.get().baseline_source === 'manual'"));
assert(exportLogic.includes("canEstimateCases ? study['Estimated Cases'] : ''"));

for(const [scope, baselineSource, expected] of [['all','seer',900],['past','seer',''],['past','manual',900],['never_past','seer',''],['past_current','seer','']]) {
    let csv='';
    const anchor={style:{},click(){},remove(){}};
    const fixture={currentStudies:[{Cases:7,'Estimated Cases':900}],
        elements:{filterSmokingStatus:{value:scope}},
        window:{CaseCounts:caseCounts,AnalysisSettings:{get:()=>({baseline_source:baselineSource})}},
        document:{querySelector:()=>null,createElement:()=>anchor,body:{appendChild(){}}},
        Blob:class {constructor(parts){csv=parts.join('');}},
        URL:{createObjectURL:()=>'',revokeObjectURL(){}},setTimeout(){},
        selectedSmokingStatus:()=>scope,selectedDiseaseValue:()=>'',selectedExposureValue:()=>'',
        studyIdentifier:()=>'',isPrimaryPoolingEstimate:()=>true,uiText:value=>value,
        csvCell:value=>JSON.stringify(value??'')};
    vm.createContext(fixture);
    vm.runInContext(exportLogic+'exportStudiesToCsv();', fixture);
    const [header,values]=csv.replace(/^\uFEFF/,'').split('\r\n').map(line=>line.split(',').map(value=>JSON.parse(value)));
    assert.equal(values[header.indexOf('Estimated Cases')],expected);
    assert.equal(values[header.indexOf('Cases')],7);
    assert.equal(values[header.indexOf('Smoking status scope')],scope);
    assert(anchor.download.includes(`smoking-${scope}_`));
}

const measurement = source.slice(source.indexOf('    function selectedMeasurement() {'), source.indexOf('    function applyFilters() {'));
const reanalysis = measurement + source.slice(source.indexOf('    async function requestReanalysis('), source.indexOf('    // Run Analysis Function'));
const calls=[];
Object.assign(context, {selectedQualityFilter:()=>'Moderate+',fairQualityRequested:()=>false,lastAnalysisContext:null,selectedDiseaseValue:()=>'',selectedExposureValue:()=>'',uiText:value=>value,
    fetch:async (url, options)=>{calls.push({url,body:JSON.parse(options.body)});return {ok:true,json:async()=>({headline:{n_studies:1}})}},
});
context.window.AnalysisSettings={get:()=>({effect_measure:'RR'})};
context.window.CaseCounts=caseCounts;
vm.runInContext(reanalysis,context);
(async()=>{
    for (const scope of ['past', 'never_past', 'past_current']) {
        await vm.runInContext(`requestReanalysis([{PMID:'1'}], {disease:'Lung',exposure:'Coffee',smoking_status:'${scope}'})`,context);
        const call = calls[calls.length - 1];
        assert.equal(call.body.smoking_status,scope);
        assert.equal(call.body.disease,'Lung');
        assert.equal(call.body.exposure,'Coffee');
        assert.equal(call.body.studies[0].PMID,'1');
    }
    const eventBlock=source.slice(source.indexOf('    if (elements.filterSmokingStatus) {'),source.indexOf('    // Filtering'));
    assert(eventBlock.includes('applyFilters();'));
    assert(eventBlock.includes('runAnalysis();'));
    assert(source.includes('smoking_status: smokingStatus'));
    assert(source.includes('study.smoking_pooling_selected !== false && study.subexposure_pooling_selected !== false && primaryEstimate'));
    assert(source.includes('study.display_only === true || study.smoking_pooling_selected === false'));
    assert(source.includes("'Smoking status scope'"));
    console.log('Smoking UI aliases, strict exclusions, intersecting filters, scoped reanalysis, and safe selection gates passed.');
})().catch(error=>{console.error(error);process.exitCode=1;});
