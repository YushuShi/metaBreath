/* Published ethnicity options drive preview, conversion and planning in Settings. */
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname, '..');
const catalog = JSON.parse(fs.readFileSync(path.join(root, 'static/seer-baseline.json')));
const listeners = {}, stored = {}, events = [];
function node(id, extra={}) {
    return {dataset:{},value:'',textContent:'',children:[],options:[],classList:{toggle(){}},
        addEventListener(type,callback){listeners[id+':'+type]=callback;},
        replaceChildren(...children){this.children=children;this.options=children;},
        append(...children){this.children.push(...children);},...extra};
}
const option={value:'Lung and bronchus cancer',textContent:'Lung and bronchus cancer',dataset:{}};
const nodes={disease:node('disease',{value:option.value,selectedOptions:[option]}),
    'analysis-settings-dialog':node('dialog',{dataset:{repository:'metaBreath'}})};
for(const id of ['settings-race','settings-sex','settings-age','settings-years','settings-risk-value',
    'settings-risk-context','settings-disease-name','settings-disease-definition','settings-baseline-note',
    'pooled-incidence','analysis-baseline-citation','settings-source-citation','settings-summary-help'])nodes[id]=node(id);
const document={readyState:'complete',getElementById:id=>nodes[id] || null,
    createElement:()=>node('created'),addEventListener(){}};
const window={addEventListener(){},dispatchEvent(event){events.push(event);}};
const sandbox={window,document,URL,location:{pathname:'/',href:'https://example.test/'},
    localStorage:{getItem:key=>stored[key] || null,setItem:(key,value)=>{stored[key]=value;}},
    fetch:async url=>({ok:true,json:async()=>url.includes('seer-baseline')?catalog:{}}),
    setTimeout:callback=>{callback();return 1;},clearTimeout(){},
    CustomEvent:class{constructor(type,options){this.type=type;this.detail=options.detail;}},
    Event:class{constructor(type){this.type=type;}}};
(async()=>{
    vm.createContext(sandbox);
    vm.runInContext(fs.readFileSync(path.join(root,'static/settings.js'),'utf8'),sandbox);
    await window.AnalysisSettings.ready;
    const settings=window.AnalysisSettings;
    assert.equal(nodes['settings-race'].options.length,8);
    assert.deepEqual(nodes['settings-race'].options.map(x=>x.value),catalog.races.map(x=>x.id));
    assert.equal(settings.p0(),0.014373);
    const previousConversion=settings.convert(2,'OR','RR');
    const powerElements={pooledPowerAnalysis:{classList:{remove(){}}},pooledPowerNTotal:{textContent:''}};
    const headline={pooled_es:1.5,ci_low:1.2,ci_upp:1.8};
    settings.power(powerElements,headline);
    const previousPower=powerElements.pooledPowerNTotal.textContent;
    settings.set('race','non_hispanic_black');
    assert.equal(settings.get().race,'non_hispanic_black');
    assert.ok(Math.abs(settings.p0()-0.016829)<1e-12);
    assert.equal(nodes['pooled-incidence'].value,'1.6829');
    assert.match(nodes['settings-risk-context'].textContent,/Both Sexes; Non-Hispanic Black/);
    assert.notEqual(settings.convert(2,'OR','RR'),previousConversion);
    settings.power(powerElements,headline);
    assert.notEqual(powerElements.pooledPowerNTotal.textContent,previousPower);
    assert.equal(JSON.parse(stored['analysis-settings-v1:metaBreath']).race,'non_hispanic_black');
    assert.equal(events.at(-1).type,'analysissettingschange');
    nodes.disease.value=option.value=option.textContent='Non-small cell lung cancer';
    settings.sync();
    assert.equal(settings.baseline().available,false);
    assert.equal(nodes['pooled-incidence'].value,'');
    assert.equal(nodes['settings-risk-value'].textContent,'Unavailable');
    assert.match(nodes['settings-baseline-note'].textContent,/No exact site\/histology endpoint/);
    nodes.disease.value=option.value=option.textContent='Chronic obstructive pulmonary disease (COPD)';
    settings.sync();
    assert.equal(settings.baseline().available,false);
    assert.equal(settings.convert(2,'HR','RR'),2);
    assert.match(nodes['settings-baseline-note'].textContent,/non-RR estimates held.*stay display-only/);
    assert.match(nodes['analysis-baseline-citation'].children[0].textContent,/Published cancer baselines are not used/);
    delete nodes.disease;
    nodes['summary-scope']=node('summary-scope',{value:'idiopathic_pulmonary_fibrosis_ipf',selectedOptions:[{
        value:'idiopathic_pulmonary_fibrosis_ipf',textContent:'Idiopathic pulmonary fibrosis (IPF)',dataset:{disease:'Idiopathic pulmonary fibrosis (IPF)'}}]});
    settings.sync();
    assert.equal(nodes['settings-disease-name'].textContent,'Idiopathic pulmonary fibrosis (IPF)');
    assert.equal(settings.baseline().available,false);
    assert.equal(nodes['settings-summary-help'].hidden,false);
    assert.match(nodes['settings-source-citation'].children[0].textContent,/No validated baseline is installed/);
    console.log('metaBreath: ethnicity selector, risk, conversion, planning, persistence and unavailable subtype passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
