const fs = require('fs'), vm = require('vm'), assert = require('assert');
const base = require('path').resolve(__dirname, '..');
const source = fs.readFileSync(base + '/static/script.js', 'utf8');
const template = fs.readFileSync(base + '/templates/index.html', 'utf8');
const minCases = template.match(/id="filter-min-cases" value="([^"]+)"/)[1];
const body = source.slice(source.indexOf('    function renderStudiesTable() {'), source.indexOf('    // Toggle details row visibility'));
const measures = source.slice(source.indexOf('    function selectedQualityFilter() {'), source.indexOf('    function selectedMeasurement() {')) + source.slice(source.indexOf('    function meetsDefaultJbiThreshold('), source.indexOf('    const jbiTooltip'));
const notices = source.slice(source.indexOf('function directionIsImputed('), source.indexOf('let reviewStoreWarningShown'));
class Element {
  constructor() { this.children=[];this.style={};this.nodes={};this.innerHTML=''; }
  appendChild(child) {this.children.push(child);}
  append(...nodes) {this.children.push(...nodes);}
  prepend(...nodes) {this.children.unshift(...nodes);}
  setAttribute() {}
  querySelector(selector) { if (selector === '.quality-badge') return null;return this.nodes[selector] ||= new Element(); }
}
let checked = 0;
for (const mode of ['yes','no']) {
 const data=JSON.parse(fs.readFileSync(`${base}/Subexposure_results/${mode}/vitamin_a/lung_and_bronchus_cancer_incidence_true_core.json`));
 const rows=data.studies.filter(r=>['19531680','36291941'].includes(String(r.PMID)));
 const table=new Element();
 const context={currentStudies:rows, elements:{studiesTbody:table,filterMinCases:{value:minCases}},document:{createElement:()=>new Element()}, window:{CaseCounts:require(base + '/static/case-counts.js'),AnalysisSettings:{measure:v=>v,convert:v=>v}},uiText:v=>v,selectedCaseBaseline:()=>({p0:.02,age:60,years:10,sex:'both'}),selectedBaselineRisk:()=>0.02,updateSortIcons:()=>{}};
 vm.createContext(context);vm.runInContext(notices + '\n' + measures + '\n' + body + '\nrenderStudiesTable();',context);
 const output=[];
 rows.forEach((row,i)=>{
   const rendered=table.children[i*2];const checkbox=rendered.innerHTML.match(/<input type="checkbox" class="study-checkbox"[^>]+>/)[0];
   const isChecked=/\schecked(?:\s|>)/.test(checkbox), isDisabled=/\sdisabled(?:\s|>)/.test(checkbox);
   assert.strictEqual(isChecked,row['Primary Estimate']===true,row['Record ID']);
   assert.strictEqual(isDisabled,row['Primary Estimate']!==true,row['Record ID']);
   for(const label of ['Ethnicity:','Gender:']) assert(rendered.innerHTML.includes(`<b>${label}</b>`));
   for(const label of ['P value:','Primary pooling estimate:']) assert(!rendered.innerHTML.includes(`<b>${label}</b>`));
   if(!isChecked) assert(rendered.nodes['[data-pooling-selection-notice]'].textContent.includes('one estimate is pooled by default'));
   output.push({record:row['Record ID'],checked:isChecked,disabled:isDisabled});checked++;
 });
 for(const field of ['direction_imputed','effect_direction_imputed','Effect Direction Imputed']) {
   assert(vm.runInContext(`directionIsImputed(${JSON.stringify({[field]:true})})`,context));checked++;
 }
 console.log(JSON.stringify({mode,minCases,rows:output}));
}
console.log('Verified actual render gates for ' + checked + ' row and direction-alias checks.');
