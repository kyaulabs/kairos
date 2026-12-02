const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {runInNewContext} = require('node:vm');
const path = require('node:path');
const browser = {};
runInNewContext(readFileSync(path.join(__dirname, '../kairos/static/assessment.js'), 'utf8'), {window:browser});
const View = browser.AssessmentView;

test('model weights preserve genuine zeros and never fabricate missing probabilities', () => {
  const values = View.weights({probabilities:{buy:0,hold:.8,sell:.2}});
  assert.equal(values[0].value,0);
  assert.equal(values[1].value,.8);
  for (const probabilities of [{buy:null,hold:.8,sell:.2},{buy:NaN,hold:1,sell:0},{buy:1,hold:1,sell:1},{buy:-.1,hold:.9,sell:.2},{}]) assert.equal(View.weights({probabilities}),null);
  assert.equal(View.weights({deterministic:true,probabilities:{buy:1,hold:0,sell:0}}),null);
});

test('assessments cannot masquerade as another market, mode, product or strategy', () => {
  const state={mode:'dry-run',settings:{pair:'XXBTZUSD',product:'spot',strategy:'htf'}};
  const decision={pair:'XXBTZUSD',mode:'dry-run',strategy:'htf',state:{product:'spot'}};
  assert.ok(View.matches(decision,state));
  for(const update of [{pair:'XETHZUSD'},{mode:'trading'},{strategy:'scalp'},{state:{product:'futures'}}]) assert.equal(View.matches({...decision,...update},state),false);
  assert.equal(View.matches(null,state),false);
});

test('missing metrics remain unavailable rather than becoming zero', () => {
  for(const value of [null,undefined,'',false,true,NaN,Infinity,'not a number']) assert.equal(View.number(value),null);
  assert.equal(View.number('0'),0);
  assert.equal(View.number('-2.5'),-2.5);
});

test('Bollinger position uses the assessed bands, not model scores or a configurable sigma', () => {
  const input={lower:'98',middle:'100',upper:'102',series:[{time:60,close:'100'}]};
  for (const [close,expected] of [[98,-1],[100,0],[102,1],[96,-2],[104,2]]) {
    assert.equal(View.bandPosition({...input,series:[{time:60,close}]}),expected);
  }
  for (const update of [{series:[]},{series:[{close:null}]},{series:[{close:'NaN'}]},{lower:'100',upper:'100'},{upper:'99'},{middle:null}]) {
    assert.equal(View.bandPosition({...input,...update}),null);
  }
});

// Minimal DOM surface for actual vendored D3 selections; browser checks cover geometry/fonts.
function documentFixture() {
  const doc = {documentElement:{namespaceURI:'http://www.w3.org/1999/xhtml'}};
  class Element {
    constructor(name, namespace) {
      this.name=name;this.namespaceURI=namespace;this.ownerDocument=doc;this.children=[];
      this.attributes=new Map();this.clientWidth=220;this.textContent='';
      this.style={setProperty(){},removeProperty(){}};
    }
    get nextSibling() { return this.parentNode?.children[this.parentNode.children.indexOf(this)+1] || null; }
    appendChild(child) { return this.insertBefore(child,null); }
    insertBefore(child,next) {
      if(child.parentNode)child.parentNode.removeChild(child);
      const index=next?this.children.indexOf(next):this.children.length;
      this.children.splice(index,0,child);child.parentNode=this;return child;
    }
    removeChild(child) { this.children.splice(this.children.indexOf(child),1);child.parentNode=null;return child; }
    setAttribute(key,value) { this.attributes.set(key,String(value)); }
    getAttribute(key) { return this.attributes.get(key) || null; }
    removeAttribute(key) { this.attributes.delete(key); }
    compareDocumentPosition() { return 4; }
    querySelectorAll(selector) {
      const nodes=this.children.flatMap(child=>[child,...child.querySelectorAll('*')]);
      return nodes.filter(node=>selector==='*' || (selector[0]==='.' ? (node.getAttribute('class')||'').split(' ').includes(selector.slice(1)) : node.name===selector));
    }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  }
  doc.createElementNS=(namespace,name)=>new Element(name,namespace);
  doc.createElement=name=>doc.createElementNS(doc.documentElement.namespaceURI,name);
  return doc.createElement('div');
}

function instrumentFixture() {
  const window={};
  runInNewContext(readFileSync(path.join(__dirname,'../kairos/static/assessment.js'),'utf8'),{
    window,d3:require('../kairos/static/vendor/d3.v7.9.0.min.js'),ResizeObserver:class {observe(){}},
  });
  const root=documentFixture(), view=new window.AssessmentView(root);
  return {root,view};
}

test('real D3 renders model, missing data, program and band instruments without invalid geometry or input mutations', () => {
  const {root,view}=instrumentFixture();
  const model={action:'buy',probabilities:{buy:.72,hold:.2,sell:.08},state:{eight_candle_return_bps:'195.4',round_trip_cost_bps:'100',trend:'rising',spread_bps:'10',inventory:'0'}};
  const state={mode:'dry-run',settings:{strategy:'maker',product:'spot',pair:'XXBTZUSD'}};
  const before=JSON.stringify({model,state});
  view.render(model,state);
  assert.equal(root.querySelectorAll('path').length,30);
  assert.match(root.querySelector('svg').getAttribute('aria-label'),/64.0 percentage points/);
  assert.equal(JSON.stringify({model,state}),before);
  view.render(null,state);
  assert.match(root.querySelector('svg').getAttribute('aria-label'),/No current model/);
  view.render({deterministic:true,state:{trend:'rising'}},{...state,settings:{...state.settings,strategy:'htf',candle_minutes:60}});
  assert.match(root.querySelector('svg').getAttribute('aria-label'),/Deterministic HTF/);
  assert.equal(root.querySelectorAll('path').length,0);
  assert.ok(root.querySelectorAll('text').some(node=>node.textContent==='RISING TREND'));
  view.render(null,{...state,settings:{...state.settings,strategy:'twap',twap_slices:12} },[],{scheduled:true});
  assert.equal(root.querySelector('svg'),null); // No schedule: don't invent an execution summary.
  const program = {status:'complete', next_slot:2, skipped_slots:0, orders:0, config:{twap_slices:2}, execution:{outcome:'no_fills', orders:{filled:0}, guard_skipped_slots:2, skip_evidence:[{message:'Skipped TWAP slot: parent limit is not marketable'}]}};
  const originalProgram = JSON.stringify(program);
  view.render(null,{...state,settings:{...state.settings,strategy:'twap',twap_slices:12},program},[],{scheduled:true});
  assert.match(root.querySelector('svg').getAttribute('aria-label'),/Claimed slots/);
  assert.ok(root.querySelectorAll('text').some(n=>n.textContent==='0 ORDERS WITH FILLS'));
  assert.ok(root.querySelectorAll('text').some(n=>n.textContent==='2 / 2 WINDOWS PROCESSED · NOT FILLS'));
  assert.ok(root.querySelectorAll('p').some(n=>n.textContent.includes('Historical bid/ask values were not recorded')));
  assert.equal(view.constructor.programStatus(program, false), 'Finished — no fills');
  for (const [outcome,label] of [['partial','Finished — partial fills'],['filled','Finished — filled'],['unresolved','Finished — unresolved']]) assert.equal(view.constructor.programStatus({...program,execution:{outcome}},false),label);
  assert.equal(JSON.stringify(program),originalProgram);
  const rule={deterministic:true,state:{window:30,candle_close_time:1800,lower:'99',middle:'100',upper:'101',series:[{time:0,close:'100'},{time:60,close:'98'},{time:120,close:'99.5'}]}};
  view.render(rule,{...state,settings:{...state.settings,strategy:'scalp'}});
  assert.match(root.querySelector('.range-gauge').getAttribute('aria-label'),/Not confidence or permission to trade/);
  assert.match(root.querySelector('.bollinger-instrument').getAttribute('aria-label'),/one-minute closing prices/);
  assert.equal(root.querySelector('.bollinger-instrument').getAttribute('viewBox'),'0 0 360 214');
  assert.equal(root.querySelectorAll('path').length,1);
  const segments=root.querySelector('.range-segments').querySelectorAll('rect');
  assert.equal(segments.length,30);
  assert.equal(segments[0].getAttribute('x'),'14');
  assert.ok(Math.abs(Number(segments.at(-1).getAttribute('x'))+Number(segments.at(-1).getAttribute('width'))-346)<1e-8);
  for(const node of root.querySelectorAll('*')) for(const value of node.attributes.values()) assert.doesNotMatch(value,/NaN|Infinity/);
  view.render({...rule,state:{...rule.state,lower:'100',middle:'100',upper:'100'}},{...state,settings:{...state.settings,strategy:'scalp'}});
  assert.ok(root.querySelectorAll('text').some(node=>node.textContent==='FLAT'));
  assert.equal(root.querySelector('.instrument-needle'),null);
});

test('pullback room preserves negative costs and range observations cannot imply fills or profits', () => {
  const {root,view}=instrumentFixture();
  const state={mode:'dry-run',settings:{strategy:'htf',product:'spot',pair:'XXBTZUSD',candle_minutes:60},htf_review:{range_observation:{eligible:true,signal:'buy'}}};
  const decision={deterministic:true,action:'hold',state:{entry_policy:'pullback-v1',trend:'rising',entry_signal:'hold',target_net_room_bps:{buy:'-25'},required_net_room_bps:'15'}};
  view.render(decision,state);
  const gauge=root.querySelector('.cost-instrument');
  assert.match(gauge.getAttribute('aria-label'),/after costs -25.0 bps/);
  assert.ok(gauge.querySelectorAll('text').some(node=>node.textContent==='-25.0 bps net room'));
  assert.equal(gauge.querySelectorAll('rect')[1].getAttribute('width'),'0');
  assert.ok(root.querySelectorAll('p').some(node=>/Range observation only: BUY candidate. Not orders, fills or P&L/.test(node.textContent)));
  for(const node of root.querySelectorAll('*')) for(const value of node.attributes.values()) assert.doesNotMatch(value,/NaN|Infinity/);
});

test('horizontal meter moves with band position, caps its needle, and labels paused and saved data', () => {
  const {root,view}=instrumentFixture();
  const state={running:true,mode:'dry-run',settings:{strategy:'scalp',product:'spot',pair:'XXBTZUSD'}};
  const input={window:30,candle_close_time:120,lower:'98',middle:'100',upper:'102',z_score:'-2',series:[{time:0,close:'100'},{time:60,close:'98'}]};
  const decision={deterministic:true,action:'hold',state:input};
  const before=JSON.stringify({state,decision});
  view.render(decision,state);
  const lower=Number(root.querySelector('.instrument-needle').getAttribute('x2'));
  assert.equal(lower,346);
  assert.equal(root.querySelector('.instrument-needle').getAttribute('x1'),String(lower));
  assert.ok(Number(root.querySelector('.instrument-needle').getAttribute('y2'))>Number(root.querySelector('.instrument-needle').getAttribute('y1')));
  assert.equal(root.querySelector('svg'),root.querySelector('.range-gauge'));
  assert.match(root.querySelector('.range-gauge').getAttribute('aria-label'),/Latest assessed window/);
  const chart=root.querySelector('.bollinger-instrument');
  const plot=chart.querySelector('path').getAttribute('d');
  assert.equal(chart.querySelector('circle').getAttribute('cx'),'346');
  assert.equal(chart.querySelector('rect').getAttribute('width'),'332');
  for(const label of chart.querySelectorAll('.band-label')) {
    assert.equal(label.getAttribute('text-anchor'),'end');
    assert.ok(Number(label.getAttribute('x'))<346);
    assert.ok(chart.children.indexOf(label)>chart.children.indexOf(chart.querySelector('path')));
  }
  view.render({...decision,state:{...input,z_score:'2',series:[{time:0,close:'100'},{time:60,close:'102'}]}},state);
  const upper=Number(root.querySelector('.instrument-needle').getAttribute('x2'));
  assert.equal(upper,14);
  assert.notEqual(root.querySelector('.bollinger-instrument').querySelector('path').getAttribute('d'),plot);
  view.render({...decision,state:{...input,z_score:'4',series:[{time:0,close:'100'},{time:60,close:'104'}]}},state);
  assert.equal(Number(root.querySelector('.instrument-needle').getAttribute('x2')),upper);
  assert.equal(root.querySelector('.instrument-score').textContent,'+4.00σ');
  view.render({...decision,state:{...input,z_score:'0',series:[{time:0,close:'100'},{time:60,close:'100'}]}},state);
  assert.equal(root.querySelector('.instrument-needle').getAttribute('x2'),'180');
  view.render(decision,{...state,running:false});
  assert.match(root.querySelector('.range-gauge').getAttribute('aria-label'),/Paused, last assessed/);
  view.render(null,{...state,running:false,scalp:{position:{signal:input,stop:'97',target:'100',deadline:300}}});
  assert.match(root.querySelector('.range-gauge').getAttribute('aria-label'),/Saved entry window/);
  assert.equal(Number(root.querySelector('.instrument-needle').getAttribute('x2')),lower);
  view.render(null,state);
  assert.equal(root.querySelector('.instrument-needle'),null);
  assert.equal(root.querySelector('.bollinger-instrument'),null);
  assert.equal(root.querySelector('.instrument-score').textContent,'—');
  assert.equal(JSON.stringify({state,decision}),before);
});

test('meta status shows deterministic warm-up and durable protection, never model weights or stale assessments', () => {
  const {root,view}=instrumentFixture();
  const state={mode:'dry-run',settings:{strategy:'vwap-meta',product:'spot',pair:'XXBTZUSD',meta_structure_minutes:360},meta:{structure_observed_bars:12,confirmation_observed_bars:299,entries_halted:true,position:{stop:'99',target:'105',deadline:1800}}};
  const decision={strategy:'vwap-meta',pair:'XXBTZUSD',mode:'dry-run',deterministic:true,reason:'Fixture selected setup',state:{product:'spot',structure_minutes:360}};
  const before=JSON.stringify({state,decision});
  view.render(decision,state);
  assert.equal(root.getAttribute('data-kind'),'meta');
  assert.equal(root.querySelector('svg'),null);
  assert.ok(root.querySelectorAll('p').some(n=>n.textContent.includes('360m structure · 15m confirmation · no Jev')));
  assert.ok(root.querySelectorAll('p').some(n=>n.textContent.includes('12/50 structure')&&n.textContent.includes('Entry loss latch active')));
  assert.ok(root.querySelectorAll('p').some(n=>n.textContent.includes('Stop 99 · target 105')));
  const flat={...state,meta:{...state.meta,entries_halted:false,position:null}};
  for(const stale of [{...decision,pair:'XETHZUSD'},{...decision,mode:'trading'},{...decision,state:{...decision.state,structure_minutes:60}}]) {
    view.render(stale,flat);
    assert.ok(root.querySelectorAll('p').every(n=>!n.textContent.includes('Fixture selected setup')));
  }
  assert.equal(JSON.stringify({state,decision}),before);
});

test('Fibonacci status reports three clocks and percentage inputs without stale profile decisions', () => {
  const {root,view}=instrumentFixture();
  const settings={strategy:'fib-meta',pair:'XXBTZUSD',product:'spot',meta_structure_minutes:60,fib_context_minutes:240,fib_confirmation_minutes:5,fib_max_hold_seconds:28800,fib_stop_pct:'0',fib_target_pct:'0'};
  const state={mode:'dry-run',settings,meta:{background_context:{observed_bars:70,bullish:true,support:'9500',resistance:'11000'},structure_observed_bars:200,confirmation_observed_bars:250}};
  const decision={strategy:'fib-meta',pair:settings.pair,mode:'dry-run',deterministic:true,reason:'Current Fibonacci profile',state:{product:'spot',structure_minutes:60,configuration:{...settings}}};
  view.render(decision,state);
  const text=()=>root.querySelectorAll('p').map(n=>n.textContent).join(' ');
  assert.ok(text().includes('240m context · 60m structure · 5m confirmation'));
  assert.ok(text().includes('70/50 context'));
  assert.ok(text().includes('support 9500 · resistance 11000'));
  assert.ok(text().includes('SL required · TP required'));
  assert.ok(text().includes('Current Fibonacci profile'));
  for(const key of ['fib_context_minutes','fib_confirmation_minutes','fib_max_hold_seconds','fib_stop_pct','fib_target_pct']) {
    view.render({...decision,state:{...decision.state,configuration:{...settings,[key]:'different'}}},state);
    assert.ok(!text().includes('Current Fibonacci profile'));
  }
  assert.equal(root.querySelector('svg'),null);
});
