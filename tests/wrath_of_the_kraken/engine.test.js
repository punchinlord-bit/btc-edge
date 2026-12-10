// Run: node tests/engine.test.js  — exercises the data and battle engines headlessly.
const vm=require('vm'),fs=require('fs'),path=require('path');
let now=0;const timers=[];
const sb={console,Math,Date:class extends Date{static now(){return 1765339200000+now}},Intl,performance:{now:()=>now},
  setInterval:(f,ms)=>timers.push({f,ms,next:ms}),setTimeout:()=>0,window:{}};
sb.window=sb;vm.createContext(sb);
for(const f of['data.js','battle.js'])vm.runInContext(fs.readFileSync(path.join(__dirname,'../../src/btc_edge/web/static/wrath-of-the-kraken/js',f),'utf8'),sb);
const {BP}=sb,D=BP.data,B=BP.battle;let fails=0;
const ok=(c,m)=>{console.log((c?'PASS ':'FAIL ')+m);if(!c)fails++};
const run=ms=>{const end=now+ms;while(now<end){now+=100;for(const t of timers){t.next-=100;if(t.next<=0){t.next+=t.ms;t.f()}}}};
const states=[];BP.bus.on((e,x)=>{if(e==='state')states.push(x.to)});
BP.sim=true;D.start();run(1000);
ok(D.ticks.length>3000,'backfills ~50 min of 1-second observations');
ok(D.ticks.every((t,i)=>!i||t.t-D.ticks[i-1].t===1000),'timestamps are strictly 1 s apart');
ok(D.markets.filter(m=>m.status==='settled').length>=2,'past contracts settled');
ok(D.markets.filter(m=>m.status==='settled').every(m=>m.result===(m.settle>=m.strike?'YES':'NO')),'settlement result matches settle vs strike');
ok(D.active.close-D.active.open===900000&&D.active.open%900000===0,'active contract is an aligned 15-minute window');
D.scenario('bear');run(30000);
ok(B.dist<0&&['KRAKEN','KRAKEN2'].includes(B.state),'bear surge gives the Kraken the advantage ('+B.state+')');
D.scenario('bull');run(30000);D.scenario('bull');run(30000);
ok(B.dist>0&&['PEARL','PEARL2'].includes(B.state),'bull surge gives the Pearl the advantage ('+B.state+')');
// hysteresis: a chop at the line should not flip state every second
D.scenario('chop');states.length=0;run(40000);
ok(states.length<=8,'chop at the line changes state at most every 4 s ('+states.length+' changes in 40 s)');
D.scenario('stall');run(8000);
ok(B.proxy===true&&B.state!=='SILENT','stale reference falls back to Coinbase proxy, not silent ('+B.state+')');
ok(D.ticks.slice(-3).every(t=>t.ref===null),'no reference values are invented while stalled');
D.scenario('dropcb');run(8000);
ok(B.state==='SILENT','stale reference AND proxy (both feeds down) silences the battle');
run(20000);
const m=D.active;D.jumpTo(m.close-2000);run(3000);
ok(m.status==='closed'&&B.state==='RECKON','closed contract awaits settlement ('+B.state+')');
run(7000);
ok(m.status==='settled'&&['WIN','LOSS'].includes(B.state),'settlement triggers the Final Reckoning ('+B.state+')');
ok(D.active!==m&&D.active.status==='open','next battle already running');

/* ---- live adapter mapping (no network): snapshot + candles -> ticks/markets ---- */
const sb2={console,Math,Date:class extends Date{static now(){return 1765339200000}},Intl,performance:{now:()=>0},
  setInterval:()=>0,setTimeout:()=>0,window:{}};
sb2.window=sb2;vm.createContext(sb2);
vm.runInContext(fs.readFileSync(path.join(__dirname,'../../src/btc_edge/web/static/wrath-of-the-kraken/js/data.js'),'utf8'),sb2);
const D2=sb2.BP.data;
D2.applySnapshot({
  serverTime:1765339200000,mode:'LIVE',
  official:{state:'LIVE',spot:{value:'101234.50',eventTs:1765339199000}},
  coinbase:{last:{value:'101230.25',eventTs:1765339198000}},
  contract:{ticker:'KXBTC15M-26DEC1015',status:'active',phase:'OPEN',openTs:1765339200000,closeTs:1765340100000,
    strike:'101200.00',result:null,yesBid:'0.48',yesAsk:'0.52',noBid:'0.48',noAsk:'0.52',lastPrice:'0.50',volume:'1234'}
});
ok(D2.ticks.length===1&&D2.ticks[0].ref===101234.5&&D2.ticks[0].cb===101230.25,'live snapshot maps BRTI + Coinbase into one observation');
ok(D2.active&&D2.active.ticker==='KXBTC15M-26DEC1015'&&D2.active.strike===101200&&D2.active.status==='open','live snapshot maps active KXBTC15M contract + strike');
ok(D2.active.yesBid===48&&D2.active.yesAsk===52,'contract quote dollars map to cents (48¢ / 52¢)');
D2.applyCandles('BRTI',5,[{time:1765339000,close:'101000.00'},{time:1765339005,close:'101010.00'}]);
ok(D2.ticks.some(x=>x.ref===101000&&x.cb==null),'candle backfill maps BRTI close into ref-only observations');
D2.applyCandles('COINBASE',5,[{time:1765339005,close:'100990.00'}]);
ok(D2.ticks.some(x=>x.ref===101010&&x.cb===100990),'Coinbase candle merges onto the same timestamp without clobbering ref');
// settlement is only ever published from an official Kalshi result
D2.applySnapshot({
  serverTime:1765340100000,mode:'LIVE',
  official:{state:'LIVE',spot:{value:'101200.00',eventTs:1765340099000}},
  coinbase:{last:{value:'101200.00',eventTs:1765340098000}},
  contract:{ticker:'KXBTC15M-26DEC1015',status:'determined',phase:'DETERMINED',openTs:1765339200000,closeTs:1765340100000,
    strike:'101200.00',result:'yes',yesBid:'0.99',yesAsk:'1.00',noBid:'0.00',noAsk:'0.01',lastPrice:'1.00',volume:'1234'}
});
ok(D2.active.status==='settled'&&D2.active.result==='YES','official Kalshi result (yes) settles the contract as YES');
process.exit(fails?1:0);
