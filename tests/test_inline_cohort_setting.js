/* Old browser preferences and programmatic updates cannot re-enable duplicate pooling. */
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),assert=require('node:assert/strict');
const sourcePath=path.resolve(process.argv[2] || path.join(__dirname,'../static/settings.js'));
const source=fs.readFileSync(sourcePath,'utf8');
const repository=path.basename(path.dirname(path.dirname(sourcePath)));
const catalog={repository,defaults:{sex:'both',race:'all_races_ethnicities'},ages:[60],years:[10],
    sexes:[{id:'both'}],races:[{id:'all_races_ethnicities'}],diseases:[],records:[],source:{}};
async function runtime(savedValue,inline=true){
    function control(){let value='';return {listeners:{},get value(){return value;},set value(next){value=String(next);},
        addEventListener(type,fn){this.listeners[type]=fn;},change(next){this.value=next;this.listeners.change({target:this});}};}
    const nodes={'analysis-settings-dialog':{dataset:{repository},addEventListener(){}},'settings-keep-latest-cohort':control()};
    if(inline)nodes['evidence-keep-latest-cohort']=control();
    const storage=new Map(),events=[],timers=new Map();let serial=0;
    if(savedValue!==undefined)storage.set('analysis-settings-v1:'+repository,JSON.stringify({keep_latest_cohort:savedValue}));
    const window={dispatchEvent(event){events.push(event);},addEventListener(){}};
    const context={window,document:{readyState:'complete',getElementById:id=>nodes[id] || null,addEventListener(){},querySelectorAll:()=>[]},
        location:{pathname:'/',href:'http://localhost/',origin:'http://localhost'},URL,
        localStorage:{getItem:key=>storage.get(key),setItem:(key,value)=>storage.set(key,value)},
        fetch:async url=>({ok:true,json:async()=>url.includes('seer-baseline')?catalog:{}}),
        Event:class {constructor(type){this.type=type;}},CustomEvent:class {constructor(type,options){this.type=type;this.detail=options.detail;}},
        setTimeout(fn){const id=++serial;timers.set(id,fn);return id;},clearTimeout(id){timers.delete(id);}};
    vm.createContext(context);vm.runInContext(source,context);await window.AnalysisSettings.ready;
    return {settings:window.AnalysisSettings,nodes,events,storage,flush(){for(const fn of timers.values())fn();timers.clear();}};
}
(async()=>{
    for (const saved of [undefined, true, false]) {
        const browser=await runtime(saved, false);
        assert.equal(browser.settings.get().keep_latest_cohort,true);
        browser.settings.set('keep_latest_cohort',false);browser.flush();
        assert.equal(browser.settings.get().keep_latest_cohort,true);
        assert.equal(browser.events.filter(e=>e.type==='analysissettingschange').length,0);
        browser.settings.set('age',55);browser.flush();
        assert.equal(browser.events.filter(e=>e.type==='analysissettingschange').length,1);
        assert.equal(JSON.parse(browser.storage.get('analysis-settings-v1:'+repository)).keep_latest_cohort,true);
    }
    console.log(repository+': latest cohort enforced for new, saved and programmatic settings');
})().catch(error=>{console.error(error);process.exitCode=1;});
