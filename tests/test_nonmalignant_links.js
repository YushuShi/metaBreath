const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/script.js', 'utf8');
const start = source.indexOf('        // Summary links select');
const end = source.indexOf('        // Show synonyms', start);
assert(start >= 0 && end > start);
const code = source.slice(start, end);
const safePathComponent = value => (value || '').toLowerCase().replace(/[^a-z0-9]/g, '_').replace(/_+/g, '_').replace(/^_|_$/g, '');
for (const [exposure, expected] of [
    ['non_nutritive_sweetener_intake', 'Non-nutritive sweetener intake'],
    ['polyunsaturated_fat_pufa', 'Polyunsaturated fat (PUFA)'],
    ['not_saved', null],
]) {
    let selected = null, analyzed = 0;
    const context = {URLSearchParams, safePathComponent,
        location: {search: `?scope=ipf&exposure=${exposure}&load=1`},
        elements: {disease: {value:'lung',options:[{value:'IPF',dataset:{scopeKey:'ipf'}}]}},
        exposures:['Non-nutritive sweetener intake', 'Polyunsaturated fat (PUFA)'],
        refreshAvailableExposures(){}, setSelectedExposure(value){selected=value;},
        updateBaselineIncidence(){}, setTimeout(fn){fn();}, runAnalysis(){analyzed++;}};
    vm.runInNewContext(code, context);
    assert.equal(context.elements.disease.value, 'IPF');
    assert.equal(selected, expected);
    assert.equal(analyzed, expected ? 1 : 0);
}
const i18n = fs.readFileSync('static/i18n.js', 'utf8');
const imageFunction = i18n.slice(i18n.indexOf('    function updateLocalizedPlotElement('), i18n.indexOf('    function updateLocalizedPlotUrls('));
const img = {localName:'img', attributes:{src:'/coverage?format=png'},
    getAttribute(key){return this.attributes[key];},setAttribute(key,value){this.attributes[key]=value;}};
vm.runInNewContext(imageFunction + "updateLocalizedPlotElement(img, 'ko', 1)", {
    img, localizedPlotSources: new WeakMap(), localizedPlotUrl: (url, language) => `${url}&lang=${language}`});
assert.equal(img.attributes.src, '/coverage?format=png&lang=ko');
assert.equal(img.attributes.href, undefined);
console.log('Saved evidence links preserve exposure punctuation and coverage previews follow plot language.');
