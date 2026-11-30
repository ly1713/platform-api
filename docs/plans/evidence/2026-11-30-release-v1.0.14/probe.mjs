import { launch, newPage, goto, evaluate, clickAt, clickSelector, typeText } from './cdp.mjs'
import { setTimeout as sleep } from 'node:timers/promises'
const BASE='http://192.168.2.4:9100', PASSWORD=process.env.NAS_PASSWORD
await launch(); const page = await newPage()
async function clickText(text){
  const b = await evaluate(page, `(() => {
    const t=${JSON.stringify(text)};
    const el=[...document.querySelectorAll('button,a,.ui-btn,.ui-tab,.ui-nav-item')].find(n=>{
      if(!n.offsetParent && getComputedStyle(n).position!=='fixed') return false;
      return (n.textContent||'').trim().includes(t)});
    if(!el) return null; el.scrollIntoView({block:'center'});
    const r=el.getBoundingClientRect(); return {x:r.x+r.width/2,y:r.y+r.height/2};})()`)
  if(!b) return null; await clickAt(page,b.x,b.y); return b
}
await goto(page,`${BASE}/#/login`); await sleep(2000)
await clickSelector(page,'input[type=password]'); await typeText(page,PASSWORD)
await clickText('进入工作台'); await sleep(3000)
const api = await evaluate(page,`(async()=>{
  const r = await fetch('/api/model-access/providers');
  const d = await r.json();
  return d.map(p=>({id:p.id,name:p.name,last_test_status:p.last_test_status,
    last_test_at:p.last_test_at,latency_ms:p.latency_ms,latency_updated_at:p.latency_updated_at,
    balance_amount:p.balance_amount,balance_error:(p.balance_error||'').slice(0,80)}));
})()`)
console.log(JSON.stringify(api,null,2))
process.exit(0)
