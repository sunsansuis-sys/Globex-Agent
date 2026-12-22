import fixtures from "../rsiDraftFixtures.json";
import type {DraftPairInput, DraftPairReport, PlanArgs} from "./rsi";

type Arm=DraftPairReport["rows"][number]["candidate"];
type Task=Omit<DraftPairReport["rows"][number],"baseline"|"candidate">&{
  facts:{limit?:number; current?:boolean; valid?:boolean};empty:boolean;
};
type Snapshot={
  report:Omit<DraftPairReport,"rows">;rules:{baseline:string[];candidate:string[]};
  tasks:Task[];lookups:{args:PlanArgs;items:Arm["items"]}[];
};
function same(a:PlanArgs,b:PlanArgs){
  if(!a||!b)return a===b;
  return Object.keys(a).length===Object.keys(b).length&&Object.entries(a).every(([k,v])=>b[k]===v);
}

// 只对已核对指纹的模拟任务重放。两臂共享按调用参数索引的商品快照，不预存成绩。
function execute(task:Task, rules:string[], lookups:Snapshot["lookups"]):Arm{
  const {key,initial,facts,expected}=task;
  let args=initial;
  if(rules.includes(key)){
    if(key==="missing_search"){
      args=facts.current&&!facts.valid?lookups[0].args:null;
    }else if(key==="price_max_major"&&initial&&facts.limit!==undefined){
      args={...initial,price_max_major:facts.limit};
    }
  }
  const items=args?lookups.find(row=>same(row.args,args))?.items:[];
  if(!items)throw new Error("离线快照缺少对应的检索结果。");
  const aligned=same(args,expected);
  const passed=aligned&&(items.length===0)===task.empty&&items.every(item=>
    facts.limit===undefined||item.amount<=facts.limit);
  const reason=passed?"符合预期":aligned?"返回结果未通过核验":
    key==="missing_search"?(args?"重复查询":"漏查"):"沿用旧条件";
  return {args,adjusted:!same(args,initial),calls:args?1:0,items,passed,reason};
}

export function replay(input:DraftPairInput, scenario=""):DraftPairReport|undefined{
  const pack=(fixtures as unknown as Snapshot[]).find(({report:r})=>r.run===input.run&&r.number===input.number
    &&r.candidate===input.candidate&&r.baseline===input.baseline);
  if(!pack)return;
  const {report,rules,lookups,tasks}=pack;
  const selected=scenario?tasks.filter(t=>t.title===scenario):tasks;
  if(!selected.length)return;
  return {...report,snapshot:true,scenario:scenario||"全部场景",rows:selected.map(task=>{
    const options=lookups.filter(row=>row.args?.normalized_query===(task.initial??task.expected)?.normalized_query);
    return {...task,baseline:execute(task,rules.baseline,options),candidate:execute(task,rules.candidate,options)};
  })};
}
