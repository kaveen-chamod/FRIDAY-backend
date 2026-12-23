'use strict';
const $=q=>document.querySelector(q), tg=window.Telegram?.WebApp, form=$('form');
const kinds=["accounts","messages","message_revisions","signals","positions","trades","trade_events","market_candles","equity_history","risk_history","daily_reports","system_health","owner_reviews","settings","sync_state"];
let token='',page=0,cycle=0,expiry;
const lk=s=>new Date(s).toLocaleString('en-GB',{timeZone:'Asia/Colombo'});
function element(tag,text=''){const node=document.createElement(tag);node.textContent=text;return node}
function lock(){cycle++;token='';clearTimeout(expiry);$('section').hidden=true;$('#rows').replaceChildren();$('#summary').replaceChildren();$('#notice').textContent='Locked. Reopen the app from Telegram.'}
$('#lock').onclick=lock;
for(const k of kinds)$('select').add(new Option(k.replaceAll('_',' '),k));
$('select').value='daily_reports';
if(tg?.initData){
 tg.ready();form.hidden=false;$('#notice').textContent='Verify your authenticator code.';
}
form.onsubmit=async e=>{
 e.preventDefault();
 try{
  const code=$('input').value;$('input').value='';
  const res=await fetch('/session',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({init:tg.initData,code})});
  if(!res.ok)throw Error();
  token=(await res.json()).token;expiry=setTimeout(lock,900000);
  form.hidden=true;$('section').hidden=false;refresh();
 }catch{$('#notice').textContent='Access denied. Check the code or reopen from your private chat.'}
};
async function get(section,n=0){
 const res=await fetch('/reports/'+section+'?page='+n,{headers:{Authorization:'Bearer '+token}});
 if(res.status===401)lock();
 if(!res.ok)throw Error();
 return res.json();
}
async function refresh(){
 const seq=++cycle;
 try{
  const [health,account,rows]=await Promise.all([get('sync_state'),get('accounts'),get($('select').value,page)]);
  if(seq!==cycle)return;
  const h=health[0],a=account[0],age=Date.now()-Date.parse(h?.stamp);
  $('#notice').textContent=(age>=-5000&&age<90000&&h?.body.feed?'Recent snapshot':'Offline or stale')+' · '+(h?lk(h.stamp):'No sync');
  $('#summary').replaceChildren(...['balance','equity','profit'].map(k=>{
   const card=element('article',k==='profit'?'Floating P/L':k[0].toUpperCase()+k.slice(1));
   const v=a?.body[k];card.append(element('strong',typeof v==='number'?'$'+v.toFixed(2):'—'),element('time',a?lk(a.stamp):'Unavailable'));return card;
  }));
  $('#prev').disabled=!page;$('#next').disabled=rows.length<100;
  $('#rows').replaceChildren(...rows.map(r=>{
   const card=element('article'),list=element('dl');card.append(element('time',lk(r.stamp)),list);
   for(const [k,v] of Object.entries(r.body))list.append(element('dt',k.replaceAll('_',' ')),element('dd',v==null?'—':typeof v==='object'?JSON.stringify(v):String(v)));
   return card;
  }));
  if(!rows.length)$('#rows').textContent='No synchronized records';
 }catch{if(token&&seq===cycle)$('#notice').textContent='Connection unavailable · Previous snapshot only'}
}
$('select').onchange=()=>{page=0;refresh()};
$('#prev').onclick=()=>{page=Math.max(0,page-1);refresh()};
$('#next').onclick=()=>{page++;refresh()};
setInterval(()=>{if(token&&!document.hidden)refresh()},30000);
