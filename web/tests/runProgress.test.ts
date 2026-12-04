import assert from 'node:assert/strict';
import {test} from 'node:test';

test('终态首页仍读下一页，断线后只从已消费事件续读',async()=>{
  const {readRunUpdates}=await import('../src/study/runProgress.ts');
  const cursors:number[]=[];
  const signal=new AbortController().signal;
  const base={kind:'study',run_id:'t',state:'completed',reason:null,usage:{},has_checkpoint:true,last_seq:101} as const;
  let after=0;
  const first={...base,cursor:100,has_more:true,events:Array.from({length:100},(_,i)=>({seq:i+1,state:'running' as const}))};
  await assert.rejects(readRunUpdates('/api/projects/p','study','t',0,signal,p=>{after=p.cursor},async url=>{
    cursors.push(Number(url.split('=').at(-1)));if(cursors.length===1)return first;
    throw Error('offline');
  }));
  assert.equal(after,100);
  const final=await readRunUpdates('/api/projects/p','study','t',after,signal,p=>{after=p.cursor},async url=>{
    cursors.push(Number(url.split('=').at(-1)));
    return {...base,cursor:101,has_more:false,events:[{seq:101,state:'completed'}]};
  });
  assert.equal(final.cursor,101);assert.deepEqual(cursors,[0,100,100]);
});

test('旧观察被撤销后晚回不能发布，跨运行或断号响应不能推进游标',async()=>{
  const {readRunUpdates}=await import('../src/study/runProgress.ts');
  const controller=new AbortController(); let publications=0;
  const packet={kind:'activity',run_id:'r',state:'waiting',usage:{},reason:null,has_checkpoint:true,last_seq:1,cursor:1,has_more:false,events:[{seq:1,state:'waiting'}]} as const;
  const read=()=>({...packet,events:[...packet.events]});
  await assert.rejects(readRunUpdates('/api/projects/p','activity','r',0,controller.signal,()=>publications++,async()=>{controller.abort();return read()}));
  for(const bad of [{...read(),run_id:'other'},{...read(),events:[{seq:2,state:'waiting' as const}]}]){
    await assert.rejects(readRunUpdates('/api/projects/p','activity','r',0,new AbortController().signal,()=>publications++,async()=>bad));
  }
  assert.equal(publications,0);
});

test('恢复进度只保留已消费的有序公开状态，损坏记录回到零',async()=>{
  const {restorePosition,consumeEvents}=await import('../src/study/runProgress.ts');
  const old=restorePosition(JSON.stringify({cursor:2,events:[{seq:1,state:'queued'},{seq:2,state:'running'}]}));
  const next=consumeEvents(old,[{seq:3,state:'waiting'}]);
  assert.deepEqual(next,{cursor:3,events:[{seq:1,state:'queued'},{seq:2,state:'running'},{seq:3,state:'waiting'}]});
  assert.deepEqual(restorePosition('{"cursor":3,"events":[{"seq":3,"state":"PRIVATE"}]}'),{cursor:0,events:[]});
});
