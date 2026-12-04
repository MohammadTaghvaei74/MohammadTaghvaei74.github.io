const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs');
const summary=require('../market/market-summary.js');
test('summary preserves source numbers, real zero and observation; never publication time',()=>{
 assert.ok(fs.existsSync('market/market-summary.js'),'summary module missing');
 const {model}=summary;
 assert.deepEqual(model({market:{median:0,buy_value_hmt:2.4,sell_value_hmt:null},observed_at:'2026-11-01T12:29:00+03:30'}),{median:0,buy:2.4,sell:null,observation:'2026-11-01T12:29:00+03:30'});
 assert.deepEqual(model({market:{median:'',buy_value_hmt:true},published_at:'2026-11-01T18:00:00+03:30'}),{median:null,buy:null,sell:null,observation:null});
 assert.equal(model({generated_at:'2026-11-01T18:00:00+03:30'}).observation,null);
});

test('market risk maps median exactly from 5 to -5 and clamps outside the contract',()=>{
 const {riskFromMedian,riskModel}=summary;
 assert.equal(riskFromMedian(5),0);
 assert.equal(riskFromMedian(4.9),1);
 assert.equal(riskFromMedian(0),50);
 assert.equal(riskFromMedian(-4.9),99);
 assert.equal(riskFromMedian(-5),100);
 assert.equal(riskFromMedian(6),0);
 assert.equal(riskFromMedian(-6),100);
 assert.equal(riskFromMedian(null),null);
 assert.deepEqual(riskModel({market:{median:2.3,buy_value_hmt:10,sell_value_hmt:2}}),{value:27,status:'ریسک بر اساس میانه امتیاز کل بازار',source_median:2.3});
});
