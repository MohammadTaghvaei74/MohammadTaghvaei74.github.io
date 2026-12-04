/* Read-only market summary: queue totals, total-market median, and its risk mapping. */
(function(root,factory){
 const api=factory();
 if(typeof module==='object'&&module.exports)module.exports=api;
 else { root.SorenaMarketSummary=api; api.mount(root); }
})(typeof window!=='undefined'?window:null,function(){
 'use strict';
 function number(v){return (typeof v==='number'||typeof v==='string'&&v.trim()!=='')&&Number.isFinite(Number(v))?Number(v):null;}
 function model(d){d=d||{};const m=d.market||{};return {median:number(m.median),buy:number(m.buy_value_hmt),sell:number(m.sell_value_hmt),observation:d.observed_at||d.timestamp||null};}
 function riskFromMedian(median){
  const value=number(median);
  if(value===null)return null;
  return Math.max(0,Math.min(100,Math.round((5-value)*10)));
 }
 function riskModel(d){
  const m=model(d),value=riskFromMedian(m.median);
  return {value,status:value===null?'داده موجود نیست':'ریسک بر اساس میانه امتیاز کل بازار',source_median:m.median};
 }
 function mount(win){
  if(!win||!win.document||win.__sorenaSummaryMounted)return;win.__sorenaSummaryMounted=true;
  const doc=win.document;let host=null,last=null;
  function render(){
   if(!host)return;
   const m=model(last),risk=riskModel(last),numberFmt=new Intl.NumberFormat('fa-IR',{maximumFractionDigits:2}),scoreFmt=new Intl.NumberFormat('fa-IR',{maximumFractionDigits:1});
   ['buy','sell'].forEach(k=>{const e=host.querySelector('[data-summary-value="'+k+'"]');e.textContent=m[k]===null?'ناموجود':numberFmt.format(m[k]);e.dataset.available=String(m[k]!==null);});
   const median=host.querySelector('[data-summary-value="median"]');median.textContent=m.median===null?'ناموجود':scoreFmt.format(m.median);median.dataset.available=String(m.median!==null);
   const riskValue=host.querySelector('[data-market-risk-value]');riskValue.textContent=risk.value===null?'—':numberFmt.format(risk.value);riskValue.dataset.available=String(risk.value!==null);
   const riskHost=host.querySelector('#marketRisk');if(riskHost)riskHost.dataset.state=risk.value===null?'loading':risk.value<=30?'low':risk.value<=65?'medium':'high';
   host.querySelector('.market-summary-source').textContent=last?'منبع: داده پذیرفته شده بازار؛ ریسک فقط از ميانه امتياز کل بازار محاسبه شده است.':'در انتظار دریافت داده بازار؛ مقادیر هنوز قابل تایید نیستند.';host.dataset.state=last?'received':'loading';
  }
  function boot(){
   const overview=doc.querySelector('#overview'),pair=doc.querySelector('.daily-overview-pair');if(!overview||!pair)return;host=doc.querySelector('#market-summary');if(host)return;
   host=doc.createElement('section');host.id='market-summary';host.className='market-summary';host.setAttribute('aria-label','داده ریسک بازار');const dl=doc.createElement('dl');
   [['buy','مجموع ارزش صف خرید · همت'],['sell','مجموع ارزش صف فروش · همت'],['median','میانه امتیاز کل بازار · بدون بازار پایه']].forEach(([key,label])=>{const item=doc.createElement('div'),dt=doc.createElement('dt'),dd=doc.createElement('dd');dt.textContent=label;dd.dataset.summaryValue=key;item.append(dt,dd);dl.append(item);});
   const risk=doc.createElement('div');risk.id='marketRisk';risk.className='market-risk-box';risk.setAttribute('aria-label','ریسک بازار از صفر تا صد');risk.innerHTML='<span class="market-risk-label">ریسک بازار</span><strong data-market-risk-value>—</strong><span class="market-risk-scale">۰ مساعدترین · ۱۰۰ پرریسک ترین</span>';
   const note=doc.createElement('p');note.className='market-summary-source';host.append(dl,risk,note);pair.before(host);render();
  }
  win.addEventListener('market:snapshot',e=>{if(e.detail&&e.detail.market){last=e.detail;render();}});if(doc.readyState==='loading')doc.addEventListener('DOMContentLoaded',boot,{once:true});else boot();
 }
 return {model,riskFromMedian,riskModel,mount};
});
