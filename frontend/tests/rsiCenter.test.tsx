// @vitest-environment jsdom
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import RsiCenter from "../src/RsiCenter";
import { change, compareDraft } from "../src/lib/rsi";
import fixtures from "../src/rsiDraftFixtures.json";

const run = "b".repeat(64), candidate = "a".repeat(64);
const request = vi.fn();
let root: Root;

function dashboard(canReview = true, review: object | null = null) {
  return Response.json({ canReview, older: 0, skipped: 0, runs: [{
    id: run, time: 2000, decision: "review_candidate", label: "建议复核", profile: "dev", maxRounds: 2,
    rounds: [{ number: 1, eligible: true, version: "opt-demo", candidate_sha256: candidate, state: "draft",
      review, points: [], problems: [], failures: [], changes: [], runs: 3 }]
  }] });
}

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", request.mockReset());
  vi.spyOn(window, "scrollTo").mockImplementation(() => undefined);
  document.body.innerHTML = "<div id='test'></div>";
  root = createRoot(document.getElementById("test")!);
});

afterEach(() => {
  act(() => root.unmount());
  window.history.replaceState(null, "", "/");
  localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("评测首页需明确同意费用才提交版本指纹与档位",async()=>{
  const choice={id:"d".repeat(32),version:"opt-x",baseline:"b".repeat(64),content_hash:candidate,changes:["核对预算"]};
  request.mockImplementation(async (url:URL,init:RequestInit)=>String(url).includes("/jobs")
    ?Response.json(init.method==="POST"?{id:"job"}:{jobs:[],candidates:[choice],remaining:1}):dashboard());
  const confirm=vi.spyOn(window,"confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
  await act(async()=>root.render(<RsiCenter roles={roles}/>));
  const launch=Array.from(document.querySelectorAll("button")).find(x=>x.textContent==="发起配对评测")!;
  const jobs=()=>request.mock.calls.filter(([url])=>String(url).includes("/jobs/evaluate"));
  await act(async()=>launch.click());
  expect(jobs()).toHaveLength(0);
  await act(async()=>launch.click());
  expect(confirm).toHaveBeenCalledTimes(2);
  expect(jobs()).toHaveLength(1);
  const init=jobs()[0][1];
  expect(init.headers.get("X-Globex-Client")).toBe("rsi");
  expect(JSON.parse(init.body)).toEqual({profile:"smoke",content_hash:candidate,baseline:choice.baseline,id:choice.id});
});

const pairInput={run,number:1,baseline:"c".repeat(64),candidate};
const roles={canReview:true,canOperate:false,canRollback:false};
it("归档暂时不可读时仍能从首页按场景测固定草稿，离线计算无需接口",async()=>{
  history.replaceState(null,"","/?view=rsi&tab=evaluation");
  request.mockResolvedValueOnce(new Response(null,{status:503}));
  await act(async()=>root.render(<RsiCenter roles={roles}/>));
  expect(document.querySelector("nav")?.textContent).not.toContain("检索评测");
  expect(document.querySelector(".rs-head")?.textContent).toContain("草稿评测");
  const range=document.querySelector<HTMLSelectElement>('[aria-label="预算上限测试范围"]')!;
  await act(async()=>{range.value="咖啡两袋限额";range.dispatchEvent(new Event("change",{bubbles:true}));});
  await act(async()=>document.querySelector<HTMLButtonElement>('[aria-label="预算上限 · 开始离线评测"]')!.click());
  expect(document.querySelectorAll(".rs-draft-pair article")).toHaveLength(3);
  expect(document.querySelector(".rs-draft-pair")?.textContent).toContain("咖啡两袋限额");
  expect(document.querySelector(".rs-draft-pair")?.textContent).not.toContain("学生换电脑");
  expect(request).toHaveBeenCalledTimes(1);
});

it.each(["overview","history"])("%s 可以点草稿所在行直接评测并保留结果，错版不显示快捷操作",async tab=>{
  history.replaceState(null,"","/?view=rsi&tab="+tab);
  const runs=fixtures.map(({report})=>({
    id:report.run,baseline:report.baseline,profile:"offline",time:2000,decision:"draft",label:"草稿待评测",maxRounds:1,
    rounds:[{number:1,decision:"draft",candidate_sha256:report.candidate,version:report.versions.candidate,
      checks:["missing_search"],runs:2,failures:[],problems:[],changes:[],points:[]}]
  }));
  request.mockResolvedValueOnce(Response.json({canReview:true,older:0,skipped:0,runs:[...runs,{...runs[0],id:run}]}));
  await act(async()=>root.render(<RsiCenter roles={roles}/>));
  const buttons=document.querySelectorAll<HTMLButtonElement>(".ev-row .rs-primary");
  expect(buttons).toHaveLength(2);
  await act(async()=>buttons[1].click());
  expect(document.querySelectorAll(".rs-draft-pair article")).toHaveLength(9);
  expect(document.querySelector(".rs-draft-pair")?.textContent).toContain("预算上限");
  request.mockResolvedValueOnce(Response.json({jobs:[],candidates:[],remaining:1}));
  await act(async()=>Array.from(document.querySelectorAll<HTMLButtonElement>("nav button")).find(b=>b.textContent==="候选提炼与评测")!.click());
  await act(async()=>Array.from(document.querySelectorAll<HTMLButtonElement>(".control-tabs button")).find(b=>b.textContent==="运行历史")!.click());
  expect(document.querySelector(".rs-history")?.textContent).toContain("本页已测 9 题");
  await act(async()=>document.querySelector<HTMLButtonElement>(".ev-row .rs-primary")!.click());
  expect(document.querySelectorAll(".rs-draft-pair article")).toHaveLength(6);
  expect(request).toHaveBeenCalledTimes(2);
});

it("只读账号能看草稿说明，不能从评测首页运行",async()=>{
  history.replaceState(null,"","/?view=rsi&tab=evaluation");
  request.mockResolvedValueOnce(dashboard(false));
  await act(async()=>root.render(<RsiCenter roles={{...roles,canReview:false}}/>));
  expect(document.querySelector(".ev-page")?.textContent).toContain("当前账号只读");
  expect(document.querySelector(".ev-page button")).toBeNull();
});
function drafts(canReview=true){
  const row={number:1,decision:"draft",version:"opt-01",candidate_sha256:candidate,
    checks:["missing_search"],changes:[{title:"核实商品",action:"先核实",exception:"避免重复",pairs:1}],
    runs:2,problems:[],failures:[],points:[]};
  const draft={id:run,baseline:pairInput.baseline,decision:"draft",label:"草稿待评测",profile:"offline",time:1000,rounds:[row]};
  return Response.json({canReview,older:0,skipped:0,runs:[draft,{...draft,id:"d".repeat(64)}]});
}
it("任务接口缺失时保留总览中的草稿和详情，重新加载不提交任务",async()=>{
  let restored=false;
  request.mockImplementation(async (url:URL)=>String(url).includes("/jobs")
    ?restored?Response.json({jobs:[],candidates:[],remaining:1}):Response.json({detail:"Not Found"},{status:404})
    :drafts());
  await act(async()=>root.render(<RsiCenter roles={roles}/>));
  expect(document.querySelector('[role="alert"]')?.textContent).toContain("后端");
  expect(document.body.textContent).not.toContain("Not Found");
  expect(document.querySelectorAll(".control-archives .control-row")).toHaveLength(2);
  expect(document.querySelector(".control-archives")?.textContent).toContain("先核实");
  expect(document.querySelector(".control-form")).toBeNull();
  restored=true;
  await act(async()=>document.querySelector<HTMLButtonElement>(".control-error button")!.click());
  expect(document.querySelector(".control-error")).toBeNull();
  expect(document.querySelector<HTMLButtonElement>(".control-form button")!.disabled).toBe(true);
  expect(request.mock.calls.some(([,init])=>init?.method==="POST")).toBe(false);
});

it("总览工具栏保留所选草稿，进入配对页不直接扣费",async()=>{
  history.replaceState(null,"","/?view=rsi&tab=overview");
  const candidates=[run,"d".repeat(64)].map((id,i)=>({id:id+"-1",version:"opt-"+i,baseline:pairInput.baseline,content_hash:candidate,changes:["核实商品"]}));
  request.mockResolvedValueOnce(drafts()).mockResolvedValueOnce(Response.json({jobs:[],candidates,remaining:1}));
  await act(async()=>root.render(<RsiCenter roles={roles}/>));
  const select=document.querySelector<HTMLSelectElement>(".run-toolbar select")!;
  await act(async()=>{select.value="d".repeat(64);select.dispatchEvent(new Event("change",{bubbles:true}))});
  await act(async()=>document.querySelector<HTMLButtonElement>(".run-toolbar button")!.click());
  expect(document.querySelector<HTMLSelectElement>('[aria-label="候选草稿"]')!.value).toBe(candidates[1].id);
  expect(request.mock.calls.some(([,init])=>init?.method==="POST")).toBe(false);
});

function pairResponse(id=run){
  const arm={passed:true,reason:"符合预期",args:{normalized_query:"杯子"},adjusted:true,calls:1,items:[]};
  return Response.json({...pairInput,run:id,mode:"offline_rules_v1",suite:"e".repeat(64),catalog:"f".repeat(64),
    versions:{baseline:"ref-01",candidate:"opt-01"},
    uncovered:[],rows:[{title:"补查库存",kind:"故障注入",task:"核实库存",initial:null,expected:arm.args,
      baseline:{...arm,passed:false,reason:"漏查",args:null,calls:0},candidate:arm}]});
}

it("诊断发起同轮离线对比，拒绝错版，能重试、跨页查看并在换运行时清除",async()=>{
  window.history.replaceState(null,"","/?view=rsi&tab=diagnosis");
  request.mockResolvedValueOnce(drafts()).mockResolvedValueOnce(pairResponse("x")).mockResolvedValueOnce(pairResponse());
  await act(async()=>root.render(<RsiCenter/>));
  const button=()=>document.querySelector<HTMLButtonElement>(".rs-draft-pair .rs-primary")!;
  expect(button().textContent).toBe("开始离线对比");
  await act(async()=>button().click());
  const [url,opts]=request.mock.calls[1];
  expect(url.pathname).toBe("/commerce/rsi/draft-pair");
  expect(opts.method).toBe("POST");
  expect(JSON.parse(opts.body)).toEqual(pairInput);
  expect(document.querySelector("[role=alert]")?.textContent).toContain("与本轮版本不符");
  await act(async()=>button().click());
  expect(document.querySelector(".rs-draft-pair")?.textContent).toContain("改对 1");
  await act(async()=>Array.from(document.querySelectorAll<HTMLButtonElement>("nav button")).find(
    b=>b.textContent==="版本与预审")!.click());
  expect(document.querySelector(".rs-draft-pair details")?.textContent).toContain("核实库存");
  const picker=document.querySelector<HTMLSelectElement>("[aria-label=选择运行]")!;
  await act(async()=>{picker.value="d".repeat(64);picker.dispatchEvent(new Event("change",{bubbles:true}));});
  expect(document.querySelector(".rs-draft-pair article")).toBeNull();
  expect(request).toHaveBeenCalledTimes(3);
});

it("只读账号不会启动离线对比",async()=>{
  request.mockResolvedValueOnce(drafts(false));
  await act(async()=>root.render(<RsiCenter/>));
  expect(document.querySelector(".rs-draft-pair")?.textContent).toContain("需要预审权限");
  expect(document.querySelector(".rs-draft-pair button")).toBeNull();
  expect(request).toHaveBeenCalledTimes(1);
});

it("只有旧后端 404 且两份文档、轮次和归档完全匹配时允许用商品快照复算",async()=>{
  const signal=new AbortController().signal;
  for(const fixture of fixtures){
    const {run,number,baseline,candidate}=fixture.report;
    const params={run,number,baseline,candidate};
    request.mockResolvedValueOnce(new Response(null,{status:404}));
    const report=await compareDraft(params,signal);
    expect(report.snapshot).toBe(true);
    expect(report.rows.length).toBe(fixture.tasks.length);
    expect(report.rows.every(r=>r.candidate.passed)).toBe(true);
    expect(report.rows.filter(r=>r.baseline.passed)).toHaveLength(report.rows.length/3);
    for(const status of [403,409]){
      request.mockResolvedValueOnce(new Response(null,{status}));
      await expect(compareDraft(params,signal)).rejects.toThrow();
    }
    request.mockResolvedValueOnce(new Response(null,{status:404}));
    await expect(compareDraft({...params,number:2},signal)).rejects.toThrow("没有匹配快照");
  }
});

it("显示自动诊断的证据、假设和合成复测，保留手工复核",async()=>{
  request.mockImplementation(async (url:URL)=>url.pathname.endsWith("/business")?Response.json({
    enabled:true,canReview:true,stats:{total:1,cases:1,negative:0,helpful:0,pending:0},
    items:[{id:"a".repeat(64),title:"已给信息仍被追问",tests:["复测"],revision:0,review:"",origin:"live",created:1000,job:"done",
      analysis:{stage:"检索前",evidence:["已经提供编号"],causes:["标题引号"],suggestions:["合并编号"],
        probes:[{label:"双编号",before:"请求澄清",current:"锁定目标",expected:"锁定目标",passed:true}]}}]
  }):dashboard());
  await act(async()=>root.render(<RsiCenter/>));
  const nav=Array.from(document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button"));
  await act(async()=>nav.find(b=>b.textContent?.includes("业务失败案例"))!.click());
  const box=document.querySelector(".business-cases article")!;
  for(const label of ["已经提供编号","标题引号","合并编号","双编号","诊断时通过 1 / 1","开始排查"])
    expect(box.textContent).toContain(label);
  expect(box.querySelector("input[type=checkbox]")).toBeNull();
  const actions=box.querySelectorAll<HTMLButtonElement>('[aria-label="案例复核"] button');
  expect(Array.from(actions,b=>b.textContent)).toEqual(["开始排查","排除问题"]);
  await act(async()=>actions[0].click());
  expect(actions[0].getAttribute("aria-expanded")).toBe("true");
  expect(box.querySelector(".case-action")?.textContent).toContain("确认登记");
  await act(async()=>actions[1].click());
  expect(actions[0].getAttribute("aria-expanded")).toBe("false");
  expect(box.querySelector("input[type=file]")).not.toBeNull();
  await act(async()=>box.querySelector<HTMLButtonElement>('.case-action button[type=button]')!.click());
  expect(box.querySelector(".case-action")).toBeNull();
});

it("业务失败案例独立读取运行诊断，演示只读",async()=>{
  request.mockImplementation(async (url:URL)=>url.pathname.endsWith("/business")?Response.json({
    enabled:true,canReview:false,stats:{total:3,cases:1,negative:1,helpful:0,pending:0},
    items:[{id:"b".repeat(64),title:"疑似重复追问",tests:["仅追问缺项"],origin:"history",created:1000,job:"done",sample:"test"}]
  }):dashboard());
  await act(async()=>root.render(<RsiCenter/>));
  const nav=Array.from(document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button"));
  await act(async()=>nav.find(b=>b.textContent?.includes("业务失败案例"))!.click());
  expect(document.querySelector(".business-cases")!.textContent).toContain("疑似重复追问");
  expect(document.querySelector(".business-cases")!.textContent).toContain("历史补录");
  expect(document.querySelector(".business-cases article button")).toBeNull();
});

async function openVersions() {
  await act(async () => root.render(<RsiCenter />));
  act(() => document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[2].click());
}

it("按轨迹、父版本和候选关联实验，签名指标拒绝不影响预审入口",async()=>{
  const d=await dashboard().json(), trace="1".repeat(64), baseline="2".repeat(64);
  d.runs[0].baseline=baseline;
  d.runs[0].rounds[0].trajectory_sha256=trace;
  d.schedule={jobs:[{run,id:"task-id",evidence:"linked"},{run:null,evidence:"conflict"}]};
  const generation={trace,candidate,parent:baseline,generation:1};
  const trials=[generation,{...generation,parent:"other"},{...generation,trace:"different"}]
    .map((g,i)=>({archive:"test"+i,lineage:[g],label:"冒烟"}));
  request.mockImplementation(async(url:URL)=>{
    if(url.pathname==="/commerce/rsi/experiments")return Response.json({experiments:trials,older:0,skipped:0});
    if(url.pathname==="/commerce/rsi/latency")return new Response(null,{status:403});
    return Response.json(d);
  });
  window.history.replaceState(null,"","/?view=rsi&tab=pipeline&run="+run);
  await act(async()=>root.render(<RsiCenter/>));
  const panel=document.querySelector(".rs-pipeline")!;
  for(const text of ["已绑定任务 #task-id","1 项证据未复核或不匹配","轨迹、基线与候选一致","仅确认轨迹同源","当前凭证无权"])
    expect(panel.textContent).toContain(text);
  expect(panel.textContent).not.toContain("test2");
  expect(request.mock.calls.map(([url,init])=>[url.pathname,init.method]).sort()).toEqual([
    ["/commerce/rsi","GET"],["/commerce/rsi/experiments","GET"],["/commerce/rsi/latency","GET"]]);
  await act(async()=>panel.querySelectorAll<HTMLButtonElement>(".rs-chain-round button")[1].click());
  expect(document.querySelector("nav [aria-current]")?.textContent).toBe("版本与预审");
});

it("没有运行也能独立核对资源链路，灰度故障不显示扩流建议",async()=>{
  request.mockResolvedValueOnce(Response.json({runs:[],older:0,skipped:1,canReview:false}))
    .mockResolvedValueOnce(new Response(null,{status:503}))
    .mockResolvedValueOnce(Response.json({critical_path:{traces:[]},policy_drift:{status:"alert"},
      resource_lifecycle:{memory:{retraining:{phase:"shadow",runs:2}}},
      canary:{phase:"rolled_back",revision:3,bps:0,failed:true,inference:{decision:"advance"}}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[7].click());
  const text=document.querySelector(".rs-pipeline")!.textContent;
  for(const label of ["暂无可展示","暂不可用","影子观察","已回滚","实例异常"])expect(text).toContain(label);
  expect(text).not.toContain("建议扩流");
});

it("进入延迟分析请求运维投影，可切换回合及查看分支余量",async()=>{
  const sample={status:"success",elapsed_ms:120,parallel_applied:true,incomplete:false,covered_ms:120,
    bottleneck:"embedding",stage_ms:{embedding:120},segments:[{stage:"embedding",start_ms:0,end_ms:120}],
    joins:[{name:"catalog",mode:"parallel",overlap_ms:80,ok:true,last:"embedding",tied:false,branches:[
      {stage:"catalog_read",start_ms:0,end_ms:80,slack_ms:40,outcome:"ok"},
      {stage:"embedding",start_ms:0,end_ms:120,slack_ms:0,outcome:"ok"}]}]};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({
    success:{p95_ms:120},all:{p95_ms:120},slow_count:1,
    critical_path:{count:2,incomplete:1,success:{parallel:{p95_ms:120,count:1}},
      traces:[sample,{...sample,incomplete:true,joins:[],bottleneck:null,parallel_applied:false}]}}));
  localStorage.setItem("globex.access-token","test");
  await act(async()=>root.render(<RsiCenter/>));
  expect(request).toHaveBeenCalledTimes(1);
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  expect(request.mock.calls[1][0].pathname).toBe("/commerce/rsi/latency");
  expect(request.mock.calls[1][0].search).toBe("");
  expect(request.mock.calls[1][1].headers.get("Authorization")).toBe("Bearer test");
  const panel=document.querySelector(".rs-latency")!;
  for(const text of ["生成查询向量 最后完成","余量 40 ms","重叠 80 ms","成功回合 P95"])
    expect(panel.textContent).toContain(text);
  const select=panel.querySelector("select")!;
  act(()=>{select.value="1";select.dispatchEvent(new Event("change",{bubbles:true}));});
  expect(panel.textContent).toContain("路径不完整");
  expect(panel.textContent).not.toContain("余量 40 ms");
});

it("延迟指标未开放时不展示模拟数据",async()=>{
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(new Response("",{status:404}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  expect(document.querySelector("[role=alert]")?.textContent).toContain("延迟指标未启用");
  expect(document.querySelector(".rl-strip")).toBeNull();
});

it("展示负载、观察建议和顺序回退原因，收缩不抹掉在途读任务",async()=>{
  const load={scope:"process",turns:10,waiting:{session_wait:1,gateway_queue:2},
    active:2,peak:3,limit:1,ceiling:4,cooldown_ms:800,last_cut:"queue_pressure",
    decisions:{admitted:7,capacity:2,queue_pressure:1},shadow:{capacity:4},outcomes:{ok:5},
    adjustments:{queue_pressure:1},p95_ms:{preferences:40,catalog:null,hybrid:12}};
  const control={dropped:2,decisions:[{group:"catalog",reason:"capacity",observe:false,
    active:2,limit:2,available_ms:850,required_ms:120,turns:8,waiting:0}]};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({
    success:{p95_ms:250},all:{p95_ms:250},slow_count:0,parallel_load:load,
    critical_path:{count:1,incomplete:0,success:{},traces:[{status:"success",elapsed_ms:250,parallel_applied:false,
      incomplete:false,covered_ms:250,bottleneck:"model_response",stage_ms:{model_response:250},
      segments:[{stage:"model_response",start_ms:0,end_ms:250}],joins:[],parallel_control:control}]}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  const text=document.querySelector(".rs-latency")!.textContent!;
  for(const label of ["自适应并行度","2 / 1 组","冷却中","排队积压","观察建议 4 次","7 / 3","检索准备 · 顺序读取","额度已满","850 ms","检索准备 —","2 次决策未保留"])
    expect(text).toContain(label);
});

it("首个请求还未结束时保留可见的观察建议",async()=>{
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({
    parallel_load:{scope:"process",turns:1,waiting:{session_wait:0,gateway_queue:0},
      active:0,peak:0,limit:2,ceiling:4,cooldown_ms:0,last_cut:null,decisions:{},
      shadow:{admitted:1},outcomes:{},adjustments:{},p95_ms:{}},critical_path:{traces:[]}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  expect(document.querySelector(".rl-load")!.textContent).toContain("仅观察");
  expect(document.querySelector(".rs-latency")!.textContent).toContain("暂无回合耗时");
});

it("联合分析区分观测对照、回放额度和未知耗时，无自动发布动作",async()=>{
  const study={ignored:6,omitted:2,benefit_confirmed:false,groups:[{
    turns:5,count:43,path:["preferences","catalog"],replay_limit:2,observations:[
      {limit:3,count:23,p95_ms:980,peak:3,cooldown:0,unsafe:0},
      {limit:2,count:20,p95_ms:810,peak:2,cooldown:0,unsafe:0}]},
    {turns:2,count:1,path:["catalog"],replay_limit:null,observations:[
      {limit:1,count:1,p95_ms:null,peak:0,cooldown:1,unsafe:1}]}]};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({
    parallel_load:{profile:"balanced",learning:study,turns:1,waiting:{session_wait:0,gateway_queue:0},
      active:0,peak:3,limit:2,ceiling:3,cooldown_ms:0,decisions:{},shadow:{},outcomes:{},
      adjustments:{},p95_ms:{}},critical_path:{traces:[]}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  const panel=document.querySelector(".rl-learning")!;
  for(const text of ["限额与快速恢复","建议回放额度 2 组","3 组 · 对照","810 ms","—","保留现状","已排除 6","未自动应用"])
    expect(panel.textContent).toContain(text);
  expect(panel.querySelector("button")).toBeNull();
  expect(request).toHaveBeenCalledTimes(2);
});

it("循环延迟显示无样本、重叠阶段与本回合证据，不重复计入总时间",async()=>{
  const group={count:8,success:7,p95_ms:330,lag_p95_ms:98,stalled:3};
  const detail={mode:"observe",concurrent:5,samples:2,dropped:0,lag_max_ms:98,lag_ms:98,stalls:1,
    affected_ms:{preferences_read:98},signals:["loop_lag","preference_file"],gc_full:1,gc_overlap_ms:62,
    dispatch_max_ms:40,inline_max_ms:{preference_file:110},queued:0,offloaded:0,queue_max_ms:0,work_max_ms:0};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({
    loop_health:{interval_ms:20,warn_ms:20,slots:4,all:group,busy:group,unsampled:1,dropped:0,
      affected_ms:detail.affected_ms,dispatch_p95_ms:40,queue_p95_ms:null,offloaded:0,gc_overlap:1,signals:{}},
    success:{p95_ms:330},all:{p95_ms:330},slow_count:1,critical_path:{count:8,incomplete:0,success:{},traces:[
      {status:"success",elapsed_ms:330,incomplete:false,covered_ms:330,loop_health:detail,stage_ms:{},
       segments:[],joins:[],parallel_applied:false}]}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  const text=document.querySelector(".rs-latency")!.textContent!;
  for(const label of ["事件循环与长尾","3 / 8 回合受影响","隔离排队 P95—","最大循环延迟 98 ms","偏好文件读取 110 ms","读取偏好 98 ms","已归因 330 ms / 330 ms","完整 GC 与循环延迟重叠 62 ms"])
    expect(text).toContain(label);
  expect(text).not.toMatch(/undefined|NaN/);
});

it("分代停顿区分零和缺少样本，标明回合区间缺失",async()=>{
  const gc={enabled:true,thresholds:[700,10,10],window:2,evicted:1,turns:4,compact_turns:3,incomplete:1,
    with_full:{count:0,p95_ms:null},without_full:{count:3,p95_ms:144},
    generations:[0,1,2].map(generation=>({generation,count:generation===2?0:1,pause_us:generation===0?1800:0,
      max_us:generation===2?null:0,p95_us:generation===2?null:0,collected:0,uncollectable:0}))};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({
    gc_pressure:gc,success:{p95_ms:144},all:{p95_ms:144},slow_count:0,
    critical_path:{count:4,incomplete:0,success:{},traces:[{status:"success",elapsed_ms:144,covered_ms:144,
      stage_ms:{},segments:[],joins:[],gc_pressure:{events:3,dropped:1,full:0,pause_us:1800,max_us:950}}]}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  const text=document.querySelector(".rs-latency")!.textContent!;
  for(const label of ["GC 压力与内存分配","3 / 4 回合","成功 P95—","第 2 代","0 μs","950 μs","缺失 1 次明细"])
    expect(text).toContain(label);
  expect(text).not.toMatch(/undefined|NaN/);
});

it.each(["observe","enforce"])("无耗时数据时仍显示资源趋势和滞留提醒 %s",async(mode)=>{
  const sample={sampled_at:1000,agents:5,claims:5,idle:4,busy:1,candidates:2,locks:1,preferences:0,
    subscriptions:3,queued:2,pending:1,broadcast_errors:0,long_tasks:0,stalled_queues:1,long_busy:0,unpaired:0,retained:2};
  const resource_lifecycle={policy:{mode,max_idle:2,idle_seconds:60,interval_seconds:5,stale_seconds:20},
    totals:{ttl:0,capacity:0,close_errors:1,sweep_errors:0},history:[sample,{...sample,sampled_at:1005,agents:6}]};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({resource_lifecycle,critical_path:{traces:[]}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  const panel=document.querySelector(".rl-resources")!;
  expect(panel.querySelectorAll(".rl-resource-bars i")).toHaveLength(2);
  for(const label of [mode==="observe"?"仅观测":"自动回收","峰值 6","订阅队列未消费 1","移出缓存后仍被引用 2","客户端关闭 1"])
    expect(panel.textContent).toContain(label);
  expect(panel.textContent).not.toMatch(/undefined|NaN/);
});

it.each(["observe","enforce","missing","empty"])("内存调度显示建议、实际限制和缺测 %s",async variant=>{
  const limits={max_idle:16,idle_seconds:600,interval_seconds:30,groups:4};
  const reduced={max_idle:4,idle_seconds:150,interval_seconds:7,groups:0};
  const absent=variant==="missing";
  const observe=variant==="observe";
  const sample={sampled_at:1200,rss_bytes:absent?null:104857600,percent:absent?null:100,
    busy:7,p95_ms:null,gc_peak_us:null,success_count:2,level:absent?"normal":"critical",signals:["load"],
    action:absent?"unavailable":"emergency",missing:absent?3:0,proposed:absent?limits:reduced,applied:absent||observe?limits:reduced};
  const memory={policy:{mode:observe?"observe":"enforce",rss_budget_mb:100,interval_seconds:5,high_percent:80,
    critical_percent:95,recovery_percent:65,gc_pause_ms:50},history:variant==="empty"?[]:[sample],errors:absent?3:0};
  const resource_lifecycle={policy:{...limits,mode:"enforce",stale_seconds:60},totals:{ttl:0,capacity:0,close_errors:0,sweep_errors:0},
    history:[{sampled_at:1200,agents:4,idle:4,claims:4,locks:0,preferences:0,busy:0,candidates:0,subscriptions:0,queued:0,
      pending:0,broadcast_errors:0,long_tasks:0,stalled_queues:0,long_busy:0,unpaired:0,retained:0}],memory};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({resource_lifecycle,critical_path:{traces:[]}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  const text=document.querySelector(".rs-latency")!.textContent!;
  expect(text).not.toMatch(/undefined|NaN/);
  expect(text).toContain("内存压力与资源调度");
  if(variant==="empty"){expect(text).toContain("等待首次内存采样");return;}
  expect(text).toContain("成功回合 P95—");
  expect(text).toContain(variant==="enforce"?"4 / 4":"4 / 16");
  if(absent){
    expect(text).toContain("连续缺失，回到基础配置");
    expect(text).toContain("当前进程 RSS—");
  }else{
    expect(text).toContain("暂停新增并行");
    expect(text).toContain("100.0 MiB");
    expect(text).toContain(observe?"仅给出建议":"自动调节");
  }
});

it.each(["normal","invalid"])("资源学习只展示影子建议及独立留出结果 %s",async variant=>{
  const limits={max_idle:16,idle_seconds:600,interval_seconds:30,groups:4};
  const base={p95_ms:208,goodput:32.4,peak_bytes:104857600,quality:100,tokens:1000,verified:50,count:50};
  const trial={profile:"joint",batches:6,wins:5,blocked:[],score:.935,base,candidate:{...base,p95_ms:200}};
  const group={choice:"joint",frontier:["joint"],recommendation:"joint",trials:[trial],holdout:trial};
  const blocked={...group,recommendation:"current",holdout:{...trial,score:null,blocked:["usage_unknown"],candidate:{...base,tokens:null}}};
  const learning=variant==="invalid"?{error:"mismatch"}:{execution:"synthetic",
    weights:{p95_ms:.3,peak_bytes:.25,goodput:.2,tokens:.15,quality:.1},
    groups:{normal_low:group,normal_busy:blocked,guarded_low:group,guarded_busy:{...group,choice:"current",holdout:null,recommendation:"current"}}};
  const sample={sampled_at:1100,rss_bytes:52428800,percent:50,busy:1,p95_ms:null,gc_peak_us:null,success_count:0,
    level:"normal",action:"hold",signals:[],missing:0,proposed:limits,applied:limits,
    advice:{context:"normal_low",profile:"joint",reason:"candidate",limits:{...limits,max_idle:8,groups:2}}};
  const memory={policy:{mode:"enforce",rss_budget_mb:100,interval_seconds:5,high_percent:80,critical_percent:95,
    recovery_percent:65,gc_pause_ms:50},history:[sample],errors:0,learning};
  const resource_lifecycle={policy:{...limits,mode:"enforce"},history:[],totals:{close_errors:0,sweep_errors:0},memory};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({resource_lifecycle,critical_path:{traces:[]}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  const panel=document.querySelector(".rl-study")!;
  if(variant==="invalid"){expect(panel.textContent).toContain("配置不一致，沿用原策略");return;}
  expect(panel.textContent).toContain("合成实验 · 未发布");
  expect(panel.textContent).toContain("空闲上限 8");
  expect(panel.textContent).toContain("0.935");
  const buttons=panel.querySelectorAll<HTMLButtonElement>("button");
  const calls=request.mock.calls.length;
  await act(async()=>buttons[1].click());
  expect(panel.textContent).toContain("未通过留出复核 · Token 账本不完整");
  expect(panel.textContent).toContain("分组建议沿用原策略");
  await act(async()=>buttons[3].click());
  expect(panel.textContent).toContain("没有合格候选");
  expect(panel.textContent).not.toMatch(/NaN|undefined/);
  expect(request.mock.calls).toHaveLength(calls);
});

it.each(["baseline","stale","alert"])("策略漂移支持无轨迹、数据过期和已确认信号 %s",async status=>{
  const item={group:"lookup/low/current",metric:"mean_tokens",before:100,after:status==="stale"?null:160,
    threshold:132,state:status==="stale"?"unknown":"alert"};
  const policy_drift={status,pending:4,window:64,minimum:8,counts:{},history:[],max_age_seconds:1800,
    active:status==="baseline"?[]:[item],baseline:status==="baseline"?null:{groups:{}},
    latest:status==="baseline"?null:{matched:32,mix:.15,groups:{},signals:[item]}};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({policy_drift,critical_path:{traces:[]}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  const panel=document.querySelector(".rl-drift")!;
  expect(panel.textContent).not.toMatch(/undefined|NaN/);
  expect(panel.textContent).toContain("4 / 64");
  if(status==="baseline"){
    expect(panel.textContent).toContain("建立基线");
    expect(panel.querySelector("table")).toBeNull();
  }else if(status==="stale"){
    expect(panel.textContent).toContain("观测已过期");
    expect(panel.textContent).toContain("未知");
    expect(panel.textContent).not.toContain("15.0%");
  }else{
    expect(panel.textContent).toContain("50.0%");
    expect(panel.textContent).toContain("单品查询 · 低负载 · 现有控制器");
    expect(panel.querySelectorAll("td[data-state=alert]")).toHaveLength(1);
  }
});

it.each(["reader","success","conflict"])("影子策略仅授权时可撤回，确认后检查版本 %s",async variant=>{
  const ticket="1".repeat(32);
  const response=(active:boolean)=>Response.json({critical_path:{traces:[]},resource_lifecycle:{
    policy:{mode:"enforce"},history:[],totals:{close_errors:0,sweep_errors:0},
    memory:{policy:{mode:"observe",interval_seconds:5},history:[],errors:0,retraining:{
      phase:active?"shadow":"rolled_back",runs:1,rollbacks:active?0:1,baseline:null,study:candidate,
      ticket:active&&variant!=="reader"?ticket:null,signals:[{metric:"p95_ms",group:"catalog/low/current"}],
      reasons:active?[]:["manual"],events:[{phase:"training",run:1,at:100,reasons:[]}]}}}});
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(response(true));
  localStorage.setItem("globex.access-token","test-only");
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  const buttons=()=>document.querySelectorAll<HTMLButtonElement>(".rl-revert button");
  expect(document.querySelector(".rl-retrain")!.textContent).toContain("影子观察");
  if(variant==="reader"){
    expect(buttons()).toHaveLength(0);
    return;
  }
  await act(async()=>buttons()[0].click());
  expect(buttons()[1].textContent).toBe("确认回滚");
  await act(async()=>buttons()[0].click());
  expect(request).toHaveBeenCalledTimes(2);
  request.mockResolvedValueOnce(variant==="success"?Response.json({rolled_back:true,published:false}):new Response("private",{status:409}))
    .mockResolvedValueOnce(response(false));
  await act(async()=>buttons()[0].click());
  await act(async()=>buttons()[1].click());
  const [url,options]=request.mock.calls[2];
  expect(url.pathname).toBe("/commerce/rsi/retraining/rollback");
  expect(options.method).toBe("POST");
  expect(options.headers.get("Authorization")).toBe("Bearer test-only");
  expect(JSON.parse(options.body)).toEqual({ticket});
  const panel=document.querySelector(".rl-retrain")!;
  expect(panel.textContent).toContain(variant==="success"?"运维手动撤回":"影子版本已变化");
  expect(panel.textContent).not.toMatch(/private|undefined|NaN/);
  expect(buttons()).toHaveLength(0);
  expect(request).toHaveBeenCalledTimes(variant==="success"?4:3);
});

it.each(["read","insufficient","advance","conflict","blocked"])("在线灰度对照与操作权限 %s",async variant=>{
  const arm={buyers:30,valid_buyers:30,completed:32,turns:32,pending:0,limited:1,success:32,cancelled:0,
    mean_tokens:200,p95_ms:180,error_rate:0,degraded_rate:0};
  const response=(revision:number)=>Response.json({critical_path:{traces:[]},canary:variant==="blocked"?{error:"blocked"}:{
    revision,experiment:"demo",contract:run,phase:"running",context:"normal_busy",can_operate:variant!=="read",
    bps:revision*500,target:revision*500,events:[],measured_revision:revision,
    stats:{A:{...arm,limited:0,buyers:570},B:{...arm,mean_tokens:null},actual:.05,
      blocked:variant==="insufficient"?["insufficient"]:[],trips:[]}}});
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(response(1));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  if(variant==="blocked"){
    expect(document.body.textContent).toContain("沿用原控制器");
    return;
  }
  const panel=document.querySelector(".rl-canary")!;
  const button=(key:string)=>document.querySelector<HTMLButtonElement>('.rl-actions [data-action="'+key+'"]');
  expect(panel.textContent).toContain("5.0%");
  expect(panel.textContent).toContain("未知");
  expect(panel.textContent).not.toMatch(/undefined|NaN/);
  if(variant==="read"){
    expect(button("advance")).toBeNull();
    expect(button("rollback")).toBeNull();
    return;
  }
  if(variant==="insufficient"){
    expect(button("advance")?.disabled).toBe(true);
    expect(button("rollback")?.disabled).toBe(false);
    return;
  }
  request.mockResolvedValueOnce(variant==="conflict"?new Response("private",{status:409}):Response.json({revision:2}))
    .mockResolvedValueOnce(response(2));
  await act(async()=>button("advance")!.click());
  expect(request).toHaveBeenCalledTimes(2);
  await act(async()=>button("confirm")!.click());
  const [url,options]=request.mock.calls[2];
  expect(url.pathname).toBe("/commerce/rsi/canary");
  expect(options.method).toBe("POST");
  expect(JSON.parse(options.body)).toEqual({experiment:"demo",contract:run,revision:1,action:"advance"});
  expect(document.querySelector(".rl-canary")!.textContent).toContain(variant==="conflict"?"灰度版本已变化":"版本 2");
  expect(document.body.textContent).not.toContain("private");
  expect(request).toHaveBeenCalledTimes(variant==="conflict"?3:4);
});

it.each([
  ["observe","collecting","继续观察"],["advance","better","建议扩流"],
  ["hold","inconclusive","保持现状"],["rollback","worse","建议回滚"],
])("灰度分析只读建议 %s",async (decision,reason,label)=>{
  const arm={buyers:150,valid_buyers:150,completed:150,turns:150,pending:0,limited:10,success:150,
    mean_tokens:200,p95_ms:8000,error_rate:0,degraded_rate:0,cancelled:0};
  const difference=decision==="advance"?.22:decision==="rollback"?-.22:0;
  const inference={decision,reasons:[reason],used:{A:2826,B:decision==="observe"?121:149},
    plan:{metric:"first_timely_success",required:{A:2826,B:149},slow_ms:8000,mde:.2,power:.8,
      max_age_s:86400,max_turns:4000,alpha:.025,family_alpha:.05},
    result:decision==="observe"?null:{A:.6,B:.6+difference,difference,low:difference-.12,high:difference+.12,
      significant:difference!==0,p_upper:difference?2e-6:1}};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({critical_path:{traces:[]},canary:{
    revision:1,experiment:"demo",contract:run,phase:"running",context:"normal_busy",can_operate:true,
    bps:500,target:500,events:[],measured_revision:1,inference,
    stats:{A:{...arm,limited:0,buyers:3000},B:arm,actual:.05,blocked:[],trips:[]}}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  const panel=document.querySelector(".rl-inference")!;
  expect(panel.textContent).toContain(label);
  expect(panel.textContent).toContain("2826 / 2826");
  expect(panel.textContent).toContain("20 个百分点");
  expect(panel.textContent).not.toMatch(/undefined|NaN/);
  if(decision==="observe"){
    expect(panel.textContent).toContain("本次未出具");
    expect(panel.textContent).not.toContain("p 值上界");
  }else{
    expect(panel.textContent).toContain("97.500% 置信区间");
    expect(panel.textContent).toContain("p 值上界");
    expect(panel.textContent).toContain(difference===0?"差异不显著":difference>0?"+22.00":"-22.00");
  }
  await act(async()=>document.querySelector<HTMLButtonElement>('[data-action="advance"]')!.click());
  expect(document.body.textContent?.includes("扩流将结束本版观察")).toBe(decision!=="advance");
  expect(request).toHaveBeenCalledTimes(2);
});

async function submit() {
  const button = document.querySelector<HTMLButtonElement>(".rs-versions .rs-primary")!;
  const select = document.querySelector<HTMLSelectElement>(".rs-versions select")!;
  expect(button.disabled).toBe(true);
  act(() => {
    select.value = "verified";
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await act(async () => button.click());
}

it("指定的运行已失效时不会切换成另一份可预审的候选", async () => {
  window.history.replaceState(null, "", "/?view=rsi&run=" + "c".repeat(64));
  request.mockResolvedValueOnce(dashboard());
  await act(async () => root.render(<RsiCenter />));
  expect(document.querySelector("[role=alert]")?.textContent).toContain("指定运行不存在");
  expect(document.querySelector(".rs-stats")).toBeNull();
});

it("独立展示降级实验的留出退化、未知消耗和发布限制", async () => {
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({
    experiments:[], skipped:0, older:0, degradation:{execution:"synthetic", id:run, groups:[
      {kind:"catalog", rule:[125,50], families:6, changed:6, losses:0, harm:1, blocked:[],
       saved:{tokens:40,complete_p95_ms:50}},
      {kind:"comparison", rule:[125,100], families:6, changed:6, losses:1, harm:2,
       blocked:["completion_loss","unknown_usage"],saved:{tokens:null,complete_p95_ms:null}},
    ]}}));
  await act(async () => root.render(<RsiCenter />));
  await act(async () => document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[4].click());
  const text=document.querySelector(".rs-evolution")?.textContent;
  for(const label of ["合成实验 · 未发布","125% / 50%","仅可做影子对照","完整回答减少","消耗未知","节省 Token未知"])
    expect(text).toContain(label);
});

it("区分模拟统计、实际验收与完整请求收益", async () => {
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({
    experiments:[], skipped:0, older:0, degradation:{execution:"synthetic", id:run,
      acceptance:{live:false, pairs:432, passed:false, groups:{
        catalog:{token_pct:10.3, ci95:[8,12], p:0.0078, passed:false, blocked:["offline_only"]}}},
      groups:[{kind:"catalog", rule:[125,0], families:7, changed:7, losses:0, harm:0,
        blocked:[], saved:{tokens:40,complete_p95_ms:0}}]}}));
  await act(async () => root.render(<RsiCenter />));
  await act(async () => document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[4].click());
  const text=document.querySelector(".rs-evolution")?.textContent;
  for(const label of ["432 组配对","离线模拟，真实收益待验收","10.3%","8% ~ 12%","仅供离线诊断"])
    expect(text).toContain(label);
  expect(text).not.toContain("阶段验收通过");
});

it("任务基准在无长期实验时也能切换分区并区分模型证据",async()=>{
  const arm={ndcg_at_5:0.75,recall_at_5:0.8,returned_precision:0.2,p95_ms:83,
    empty_accuracy:1,hard_constraint_violations:{budget:0}};
  const g={count:30,families:9,positive_families:9,protected:29,retained:27,lost:2,wins:0,losses:2,
    interval_pp:[-4,0],family_delta_pp:-1.5,metrics:{baseline:arm,candidate:arm}};
  const protectedGroup={...g,blocked:[],expanded:2,retries:1,recovered:1,improved_families:2};
  const retention={selected:"wide",decision:"blocked",
    groups:{blind:{...protectedGroup,count:48},reviewed:protectedGroup,regression:protectedGroup,historical:{...protectedGroup,blocked:["precision"]},
      original:protectedGroup,transfer:protectedGroup},
    scenarios:{blind:{count:24,family_delta_pp:1,wins:2,losses:1}},
    diagnostics:{historical:{previous_losses:4,restored:3,vs_field_lost:2}},
    development:{wide:{family_delta_pp:3,blocked:[]}}};
  const benchmark={retention,id:run,local:{unseen:g,dev:{...g,count:18},historical:{...g,count:54,lost:4}},
    skill:{rounds:[],unique_cases:4,partitions:{dev:{tasks:160},holdout:{tasks:240}}},
    kinds:{direct:{change:0},scenario:{change:-3},empty:{count:10}}};
  request.mockImplementation(async(url:URL)=>url.pathname==="/commerce/rsi/experiments"
    ? Response.json({benchmark,experiments:[],skipped:0,older:0}) : dashboard());
  window.history.replaceState(null,"","/?view=rsi&tab=evolution");
  await act(async()=>root.render(<RsiCenter/>));
  const box=document.querySelector('[aria-label="任务泛化验证"]')!;
  for(const label of ["2 题未保留","场景问法 -3","未测 Skill 留出","240 道留出题"])
    expect(box.textContent).toContain(label);
  const menu=box.querySelector("select")!;
  act(()=>{menu.value="historical";menu.dispatchEvent(new Event("change",{bubbles:true}))});
  expect(box.textContent).toContain("4 题未保留");
  expect(box.textContent).not.toContain("场景问法");
  const panel=document.querySelector('[aria-label="泛化与历史保护"]')!;
  expect(panel.textContent).toContain("存在退化，保留基线");
  expect(panel.textContent).toContain("24 道场景题");
  const control=panel.querySelector("select")!;
  act(()=>{control.value="historical";control.dispatchEvent(new Event("change",{bubbles:true}))});
  expect(panel.textContent).toContain("精度下降");
  expect(panel.textContent).toContain("4 题中恢复 3 题");
  expect(panel.textContent).not.toContain("24 道场景题");
});

it("基准损坏时不展示成绩或影响其他实验",async()=>{
  request.mockImplementation(async(url:URL)=>url.pathname==="/commerce/rsi/experiments"
    ? Response.json({benchmark:{invalid:true},experiments:[],skipped:0,older:0}) : dashboard());
  window.history.replaceState(null,"","/?view=rsi&tab=evolution");
  await act(async()=>root.render(<RsiCenter/>));
  expect(document.body.textContent).toContain("任务基准暂时无法展示");
  expect(document.querySelector('[aria-label="任务泛化验证"]')).toBeNull();
});

const improvement = {number:1,new:2,new_cases:1,state:"discovery",change_pp:25,known:0,repeated:0,
  protected:0,retained:0,missing:0,restored:0,hidden:0,calls:8,tokens:180,tokens_per_new:90,
  discovered:2,active:2,stagnant:0};

it("运行总览显示逐轮改进，历史缺口不给出单位成本", async () => {
  const data = await dashboard().json();
  data.runs[0].rounds[0].outcome={...improvement,state:"regression",hidden:1,missing:1,tokens_per_new:null};
  request.mockResolvedValueOnce(Response.json(data));
  await act(async()=>root.render(<RsiCenter/>));
  const box=document.querySelector('[aria-label="改进与保留"]')?.textContent;
  for(const label of ["第 1 轮","存在退化或遗忘","两组均失败","不估算","180 Token"]) expect(box).toContain(label);
});

it("长期实验独立读取，选代后更新配对证据并保留冒烟限制", async () => {
  const stats = {passed:4,runs:4,tokens:100,p95_ms:200};
  const point = {generation:1, metrics:{baseline:stats,candidate:{...stats,tokens:80}},calls:8,
    quality_pp:0,wins:0,losses:0,saved_tokens:20,saved_ms:0,historical_fixes:0,lost_from_history:0};
  const sample = {id:run,archive:run,baseline:run,profile:"smoke",label:"仅验证链路",calls:16,total_tokens:360,
    lineage:[1,2].map(generation=>({generation,parent:run,candidate,titles:["检查项"]})),
    outcomes:{rounds:[improvement,{...improvement,number:2,state:"regression",hidden:1,tokens_per_new:null}],
      discovered_cases:1,active:1,tokens_per_active:360},
    stability:{regressions:[2],overheads:[1],latestLost:1},
    points:[point,{...point,generation:2,saved_ms:-4,previous_fixes:2,historical_fixes:2,lost_from_history:1}]};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(
    Response.json({experiments:[sample],skipped:1,older:0}));
  await act(async () => root.render(<RsiCenter />));
  expect(request).toHaveBeenCalledTimes(1);
  await act(async () => document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[4].click());
  expect(request.mock.calls[1][0].pathname).toBe("/commerce/rsi/experiments");
  expect(document.querySelector(".rs-details")?.textContent).toContain("1 / 2");
  expect(document.querySelector(".rs-details")?.textContent).toContain("P95 增加4 ms");
  expect(document.querySelector('[aria-label="改进与保留"]')?.textContent).toContain("两组均失败");
  expect(document.body.textContent).toContain("每对 360 Token");
  act(()=>document.querySelector<HTMLButtonElement>(".rs-evolution .rs-group")!.click());
  expect(document.querySelector(".rs-details")?.textContent).toContain("G1 配对明细");
  const box=document.querySelector('[aria-label="改进与保留"]')?.textContent;
  expect(box).toContain("90 Token");
  expect(box).toContain("2 对 · 1 个新场景");
  expect(box).not.toContain("两组均失败");
  expect(document.querySelector('[aria-label="跨代稳定性"]')?.textContent).toContain("G2 退化或遗忘");
  expect(document.querySelector('[aria-label="跨代稳定性"]')?.textContent).toContain("G1 用量或耗时上升");
  expect(document.body.textContent).toContain("冒烟仅验证链路");
  expect(location.search).toContain("tab=evolution");
});

it("归因页将变参和同参分开，缺失时长显示未知，存档反思单列", async () => {
  const data = await dashboard().json();
  const a = {searches:1,repeated:0,revised:0,calls:2,changes:{}};
  const b = {...a,searches:4,repeated:1,revised:2,changes:{category:2}};
  const delta={tokens:12,first_input:1,later_input:14,output:-3,aligned_tokens:-1,extra_request_tokens:13};
  const point={group:"negative",name:"反例",pairs:1,baseline:a,candidate:b,delta,
    largest:{case:"demo",repeat:0,delta_tokens:12}};
  const tail={case:"demo",repeat:0,elapsed_ms:2000,model_ms:null,residual_ms:null,searches:1};
  data.runs[0].rounds[0].cost={agents:{failure_critic:{archived:true,tokens:null,calls:null,model_ms:null}},
    totals:{delta},groups:[point,{...point,name:"多轮修改",group:"revision"}],
    same_p95_pair:false,p95:{baseline:tail,candidate:{...tail,case:"other"}}};
  request.mockResolvedValueOnce(Response.json(data));
  await act(async () => root.render(<RsiCenter />));
  const panel=document.querySelector(".rs-cost")!;
  expect(panel.textContent).toContain("同参重复 0 → 1");
  expect(panel.textContent).toContain("变参检索 0 → 2");
  act(()=>panel.querySelectorAll<HTMLButtonElement>(".rs-cost-groups button")[1].click());
  expect(panel.textContent).toContain("多轮修改 · 1 组配对");
  act(()=>panel.querySelectorAll<HTMLButtonElement>(".rs-cost-tabs button")[1].click());
  expect(panel.textContent).toContain("不同配对");
  expect(panel.textContent).toContain("未知");
  act(()=>panel.querySelectorAll<HTMLButtonElement>(".rs-cost-tabs button")[2].click());
  expect(panel.textContent).toContain("复用历史记录");
});

it("调度显示跨周期异常，即使最近一次轮询空闲也保留提示",async()=>{
  const health={lastAt:2000,last:"idle",samples:64,p95Ms:125,peakMs:800,scanErrors:1,cancelled:0,
    reconciled:2,limited:3};
  request.mockResolvedValueOnce(Response.json({runs:[],skipped:0,older:0,canReview:false,
    schedule:{health,paused:false,counts:{},jobs:[],scan:null,modelJobsToday:0}}));
  await act(async()=>root.render(<RsiCenter/>));
  act(()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[3].click());
  const panel=document.querySelector('[aria-label="调度稳定性"]')!;
  for(const label of ["空闲","最近 64 个周期","125 ms","800 ms","近期有扫描异常","2 次","3 次"])
    expect(panel.textContent).toContain(label);
});

it("自动调度展示待审任务并能定位到对应版本", async () => {
  const sample = await dashboard().json();
  const job = {id:candidate,source:"sample",run,profile:"dev",status:"completed",updated:2000,
    attempt:1,failures:3,label:"建议人工复核"};
  sample.schedule = {paused:true,counts:{completed:1},jobs:[job],scan:null,modelJobsToday:1};
  request.mockResolvedValueOnce(Response.json(sample));
  await act(async () => root.render(<RsiCenter />));
  act(() => document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[3].click());
  expect(document.body.textContent).toContain("已暂停");
  expect(document.body.textContent).toContain("1 项待预审");
  act(() => document.querySelector<HTMLButtonElement>(".rs-job button")!.click());
  expect(location.search).toContain(run);
  expect(document.querySelector(".rs-versions select")).not.toBeNull();
  expect(request).toHaveBeenCalledTimes(1);
});

it("空归档也能查看调度，失效报告不提供跳转", async () => {
  const job = {id:candidate,source:"sample",run,profile:"dev",status:"completed",updated:2000,
    attempt:1,failures:3,label:"建议人工复核"};
  request.mockResolvedValueOnce(Response.json({runs:[],skipped:1,older:0,canReview:false,
    schedule:{paused:false,counts:{completed:1},jobs:[job],scan:null,modelJobsToday:0}}));
  await act(async () => root.render(<RsiCenter />));
  act(() => document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[3].click());
  expect(document.body.textContent).toContain("报告不在复核列表");
  expect(document.querySelector(".rs-job button")).toBeNull();
});

it("只读访问者不能提交已入选候选", async () => {
  request.mockResolvedValueOnce(dashboard(false));
  await openVersions();
  expect(document.querySelector(".rs-versions select")).toBeNull();
  expect(document.body.textContent).toContain("只有查看权限");
  expect(request).toHaveBeenCalledTimes(1);
});

it("绑定本次运行和候选，提交后回读并锁定预审结果", async () => {
  localStorage.setItem("globex.access-token", "test-only");
  const review = { decision: "accept", reason: "证据与改动一致", at: new Date().toISOString() };
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json(review, {status:201}))
    .mockResolvedValueOnce(dashboard(true, review));
  await openVersions();
  await submit();
  const [url, options] = request.mock.calls[1];
  expect(url.pathname).toBe("/commerce/rsi/reviews");
  expect(options.method).toBe("POST");
  expect(options.headers.get("Authorization")).toBe("Bearer test-only");
  expect(JSON.parse(options.body)).toEqual({run, candidate, reason: "verified"});
  expect(document.querySelector(".rs-versions select")).toBeNull();
  expect(document.body.textContent).toContain("同意送审");
  expect(request).toHaveBeenCalledTimes(3);
});

it("版本冲突提示刷新，不渲染后端错误正文", async () => {
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(new Response("private", {status:409}));
  await openVersions();
  await submit();
  expect(document.querySelector("[role=alert]")?.textContent).toContain("请刷新");
  expect(document.body.textContent).not.toContain("private");
});

it("鉴权失败可以重新加载，空归档不显示虚构数据", async () => {
  request.mockResolvedValueOnce(new Response(null, {status:401}))
    .mockResolvedValueOnce(Response.json({runs:[], skipped:2, older:0, canReview:false}));
  await act(async () => root.render(<RsiCenter />));
  expect(document.body.textContent).toContain("无权");
  await act(async () => document.querySelector<HTMLButtonElement>("[role=alert] button")!.click());
  expect(document.body.textContent).toContain("最近的购物对话");
  expect(document.querySelector(".rs-kpi")).toBeNull();
});

it("通过率按百分点、耗时按相对值统计，缺失用量不等于零", () => {
  const baseline = { runs: 4, passed: 2, tokens: null, p95_ms: 100 };
  const pair = { baseline, candidate: {...baseline, passed: 3, p95_ms: 80, tokens: 10} };
  expect(change(pair, "quality").text).toBe("↑ 25.0 个百分点");
  expect(change(pair, "p95_ms")).toEqual({text:"↓ 20.0%", tone:"good"});
  expect(change(pair, "tokens").text).toBe("无法比较");
});

it.each([
  ["hold","below_target","近似区间上限低于目标增幅"],
  ["hold","marginal","实际增幅未达到扩流建议门槛"],
  ["observe","collecting","首曝样本尚未收齐"],
  ["advance","better","建议扩流"],
  ["rollback","worse","建议回滚"],
])("小幅收益检验与样本规划 %s %s",async (decision,reason,label)=>{
  const arm={buyers:1800,valid_buyers:1800,completed:1800,turns:1800,pending:0,limited:10,success:1800,
    mean_tokens:200,p95_ms:8000,error_rate:0,degraded_rate:0,cancelled:0};
  const difference=decision==="advance"?.05:decision==="rollback"?-.05:reason==="marginal"?.015:0;
  const waiting=decision==="observe";
  const inference={decision,reasons:[reason],used:{A:2571,B:waiting?780:857},remaining:{A:0,B:waiting?77:0},turns_left:200,
    plan:{metric:"first_timely_success",method:"fisher_equal_tail",required:{A:2571,B:857},slow_ms:8000,mde:.075,power:.8,
      max_age_s:86400,max_turns:4000,alpha:.005,family_alpha:.05,min_gain:.02,target:.05,unique_fraction:.9,
      targets:[{effect:.05,required:{A:5405,B:1802},fits:false},{effect:.1,required:{A:1371,B:457},fits:true}]},
    result:waiting?null:{A:.9,B:.9+difference,difference,low:difference-.01,high:difference+.01,
      significant:difference!==0,p_value:difference?2e-6:1,p_upper:1}};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({critical_path:{traces:[]},canary:{
    revision:3,experiment:"demo",contract:run,phase:"running",context:"normal_busy",can_operate:false,
    bps:2500,target:2500,events:[],measured_revision:3,inference,
    stats:{A:{...arm,limited:0,buyers:2850},B:{...arm,buyers:950},actual:.25,blocked:[],trips:[]}}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  const panel=document.querySelector(".rl-inference")!;
  expect(panel.textContent).toContain(label);
  expect(panel.textContent).toContain("7.5 个百分点");
  expect(panel.textContent).toContain("7207 位买家");
  expect(panel.textContent).toContain("剩余 200 回合");
  expect(panel.textContent).not.toMatch(/undefined|NaN|Hoeffding|p 值上界/);
  expect(panel.querySelectorAll('table[aria-label="样本量规划"] tbody tr')).toHaveLength(2);
  expect(panel.textContent).toContain("可覆盖");
  expect(panel.textContent).toContain("不足");
  expect(panel.textContent).toContain(waiting?"B 组 77 人":"Fisher 双侧 p 值");
  expect(document.querySelector("[data-action]")).toBeNull();
  expect(request).toHaveBeenCalledTimes(2);
});

it.each(["pilot","frozen","interim","stop","final"])("自适应样本与序贯检验 %s",async mode=>{
  const required={A:1720,B:1720};
  const interim={alpha:.001,required:{A:1032,B:1032}};
  const final={alpha:.042,required};
  const stopped=mode==="stop";
  const done=mode==="final";
  const n={pilot:240,frozen:250,interim:1150,stop:1250,final:1720}[mode]!;
  const first={...interim,p_value:stopped?.0001:.023,difference:stopped?.12:.05,significant:stopped};
  const last={...final,p_value:.00275,difference:.05,significant:true};
  const inference={decision:stopped||done?"hold":"observe",
    reasons:[stopped||done?"ceiling":mode==="interim"?"continue_sampling":"collecting"],
    used:{A:n,B:n},remaining:{A:1720-n,B:1720-n},turns_left:4000-2*n,
    plan:{metric:"first_timely_success",method:"fisher_sequential",required,slow_ms:8000,mde:.05,power:.8,
      max_age_s:86400,max_turns:4000,alpha:.043,family_alpha:.05,min_gain:.02,target:.05,unique_fraction:.9,
      attempt:1,pilot_turns:500,pilot_unique:mode==="pilot"?null:450,looks:[interim,final],
      targets:[{effect:.05,required:{A:1694,B:1694},fits:true}]},
    history:done?[first,last]:n>=1032?[first]:[],
    result:done||stopped?{A:.6,B:stopped?.72:.65,low:.01,high:.15,...(done?last:first)}:null};
  const arm={buyers:n,valid_buyers:n,completed:n,turns:n,pending:0,limited:5,success:n,
    mean_tokens:200,p95_ms:7900,error_rate:0,degraded_rate:0,cancelled:0};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({critical_path:{traces:[]},canary:{
    revision:4,experiment:"demo",contract:run,phase:"running",context:"normal_busy",can_operate:true,
    bps:5000,target:5000,events:[],measured_revision:4,inference,
    stats:{A:{...arm,limited:0},B:arm,actual:.5,blocked:[],trips:[]}}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  const panel=document.querySelector(".rl-inference")!;
  expect(panel.querySelectorAll(".rl-checkpoint")).toHaveLength(2);
  expect(panel.textContent).toContain(mode==="pilot"?"按去重率调整一次":"样本计划已冻结");
  expect(panel.textContent).toContain("本版计划可覆盖");
  expect(panel.textContent).not.toMatch(/NaN|undefined|Hoeffding/);
  if(stopped||done){
    expect(panel.textContent).toContain(stopped?"99.900%":"95.800%");
    expect(panel.textContent).not.toContain("95.700%");
    if(stopped)expect(panel.textContent).toContain("统计结论锁定");
  }else{
    expect(panel.textContent).not.toContain("近似置信区间");
    if(mode==="interim")expect(panel.textContent).toContain("继续收集终检样本");
  }
  expect(document.querySelector('[data-action="advance"]')).toBeNull();
  expect(request).toHaveBeenCalledTimes(2);
});

it.each(["pilot","refit","skipped","final"])("重复买家与方向加权检验 %s",async mode=>{
  const ready=mode!=="pilot";
  const done=mode==="final";
  const interim={alpha:.0002,required:{A:1858,B:98},buyers:1956,turns:2300,gain_alpha:.00016,loss_alpha:.00004};
  const final={alpha:.0073,required:{A:3097,B:163},buyers:3260,turns:3950,gain_alpha:.00584,loss_alpha:.00146};
  const first={...interim,required:{A:1810,B:15},skipped:true,significant:false};
  const last={...final,required:{A:3000,B:160},p_value:.00275,difference:.15,significant:true};
  const inference={decision:done?"hold":"observe",reasons:[done?"ceiling":"collecting"],
    used:done?last.required:mode==="skipped"?first.required:{A:380,B:20},buyers_left:1435,deadline_left:1650,
    plan:{metric:"first_timely_success",method:"fisher_weighted",required:final.required,
      slow_ms:8000,mde:.14,power:.8,max_age_s:86400,max_turns:4000,alpha:.0075,family_alpha:.05,min_gain:.02,
      target:.05,unique_fraction:.8,attempt:1,pilot_turns:500,pilot_unique:400,refit_turns:1500,
      refit_unique:ready?1200:null,looks:[interim,final],targets:[{effect:.05,required:{A:20000,B:1053},fits:false}]},
    history:done?[first,last]:mode==="skipped"?[first]:[],
    result:done?{A:.6,B:.75,low:.01,high:.25,...last}:null};
  const arm={buyers:200,valid_buyers:200,completed:200,turns:250,pending:0,limited:5,success:120,
    mean_tokens:200,p95_ms:7900,error_rate:0,degraded_rate:0,cancelled:0};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({critical_path:{traces:[]},canary:{
    revision:4,experiment:"demo",contract:run,phase:"running",context:"normal_busy",can_operate:false,
    bps:500,target:500,events:[],measured_revision:4,inference,
    stats:{A:{...arm,limited:0},B:arm,actual:.05,blocked:[],trips:[]}}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  const panel=document.querySelector(".rl-inference")!;
  expect(panel.textContent).toContain(ready?"触发条件已冻结":"将在第 1500 回合复估");
  expect(panel.textContent).toContain("3260 人或 3950 回合");
  expect(panel.textContent).toContain("改善 α");
  expect(panel.textContent).toContain("退化 α");
  expect(panel.textContent).not.toMatch(/NaN|undefined|Hoeffding/);
  if(done){
    expect(panel.textContent).toContain("实测 A 3000 / B 160");
    expect(panel.textContent).toContain("Fisher 加权双侧 p 值");
    expect(panel.textContent).toContain("99.270%");
  }else{
    expect(panel.textContent).toContain("1435 位不同买家，或再分配 1650 回合");
    expect(panel.textContent).not.toContain("置信区间");
  }
  if(mode==="skipped"||done){
    const checkpoint=panel.querySelector(".rl-checkpoint")!;
    expect(checkpoint.textContent).toContain("人数不足，已跳过");
    expect(checkpoint.textContent).not.toContain("p ");
  }
  expect(document.querySelector("[data-action]")).toBeNull();
  expect(request).toHaveBeenCalledTimes(2);
});

it.each(["buyer_permutation","fisher_balanced","fisher_weighted"])("双向预算与离线统计方法 %s",async method=>{
  const cluster=method==="buyer_permutation";
  const legacy=method==="fisher_weighted";
  const required={A:1000,B:1000};
  const inference={decision:"hold",reasons:["ceiling"],used:required,
    plan:{metric:cluster?"buyer_mean":"first_timely_success",method,required,
      slow_ms:8000,mde:.07,power:.8,max_age_s:legacy?86400:null,max_turns:4000,alpha:.0345,
      family_alpha:.05,min_gain:.02,target:.05,unique_fraction:.5,attempt:1,repeat_cap:3,cuped:cluster,
      balanced_plan:{buyers:3958,rate:legacy?0:.5,estimated_turns:legacy?null:8333,budget:4000,fits:false},
      targets:[{effect:.05,required:{A:1799,B:1799},fits:false}]},
    result:{A:.6,B:.65,difference:.06,low:.01,high:.11,p_value:.00024,significant:true,
      exposures:4000,covered:1600,permutations:8191}};
  const arm={buyers:1000,valid_buyers:1000,completed:2000,turns:2000,pending:0,limited:5,success:1200,
    mean_tokens:200,p95_ms:7900,error_rate:0,degraded_rate:0,cancelled:0};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({critical_path:{traces:[]},canary:{
    revision:4,experiment:"demo",contract:run,phase:"running",context:"normal_busy",can_operate:false,
    bps:5000,target:5000,events:[],measured_revision:4,inference,
    stats:{A:{...arm,limited:0},B:arm,actual:.5,blocked:[],trips:[]}}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  const panel=document.querySelector(".rl-inference")!;
  expect(panel.textContent).toContain(legacy?"近窗无新增买家":"预计需要 8333 回合");
  expect(panel.textContent).toContain(legacy?"当前样本上限与决策规则保持不变":"离线新设计");
  expect(panel.textContent).not.toMatch(/NaN|undefined|0 小时或/);
  if(cluster){
    expect(panel.textContent).toContain("买家置换 8191 次");
    expect(panel.textContent).toContain("CUPED 调整后");
    expect(panel.textContent).toContain("实验前记录覆盖 1600 人");
    expect(panel.textContent).not.toMatch(/Fisher|只看首次曝光/);
  }else expect(panel.textContent).toContain(legacy?"Fisher 加权":"Fisher 双侧");
  const slider=panel.querySelector<HTMLInputElement>("input[type=range]")!;
  await act(async()=>{
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value")!.set!.call(slider,"100");
    slider.dispatchEvent(new Event("input",{bubbles:true}));
  });
  expect(panel.querySelector("output")?.textContent).toContain("约需 4167 回合");
  expect(document.querySelector("[data-action]")).toBeNull();
  expect(request).toHaveBeenCalledTimes(2);
});

it.each(["weak","blind","first","planning"])("小流量固定预算和盲态调整 %s",async mode=>{
  const active=mode!=="planning";
  const first=mode==="first";
  const required={A:1900,B:100};
  const look={alpha:.0156,required,buyers:4000,turns:4000,gain_alpha:.0078,loss_alpha:.0078};
  const inference={decision:"hold",reasons:[first?"direction_conflict":"inconclusive"],used:required,
    plan:{metric:active&&!first?"buyer_mean":"first_timely_success",
      method:active?"buyer_permutation":"fisher_weighted",required,
      slow_ms:8000,mde:.18,power:.8,max_age_s:active?null:86400,max_turns:4000,alpha:active?.016:.0075,
      family_alpha:.05,min_gain:.02,target:.05,unique_fraction:.5,attempt:1,repeat_cap:first?1:3,cuped:active,
      small_traffic:active,refit_unique:750,refit_turns:1500,
      fixed_preview:{turns:4000,...required,alpha:.016,mde:active?.18:null,target:.05,fits:false},
      balanced_plan:{buyers:26000,rate:.5,estimated_turns:54737,budget:4000,fits:false},
      looks:[{...look,turns:2400,buyers:2400,alpha:.0004,gain_alpha:.0002,loss_alpha:.0002},look],
      targets:[{effect:.05,required:{A:22500,B:1185},fits:false}]},
    result:{A:.6,B:.65,difference:first?-.06:.05,low:-.08,high:.18,p_value:.2,significant:false,
      exposures:first?2000:4000,covered:1600,coefficient:mode==="weak"?0:.5,permutations:8191}};
  const arm={buyers:1000,valid_buyers:1000,completed:2000,turns:2000,pending:0,limited:5,success:1200,
    mean_tokens:200,p95_ms:7900,error_rate:0,degraded_rate:0,cancelled:0};
  request.mockResolvedValueOnce(dashboard()).mockResolvedValueOnce(Response.json({critical_path:{traces:[]},canary:{
    revision:1,experiment:"demo",contract:run,phase:"running",context:"normal_busy",can_operate:false,
    bps:500,target:500,events:[],measured_revision:1,inference,
    stats:{A:{...arm,limited:0},B:arm,actual:.05,blocked:[],trips:[]}}}));
  await act(async()=>root.render(<RsiCenter/>));
  await act(async()=>document.querySelectorAll<HTMLButtonElement>(".rs-nav nav button")[6].click());
  const panel=document.querySelector(".rl-inference")!;
  const card=panel.querySelector('[aria-label="固定预算小流量规划"]')!;
  expect(card.textContent).toContain("4,000 回合");
  expect(card.textContent).toContain("降低均分档的检出率");
  expect(card.textContent).toContain(active?"18 个百分点":"人数不足");
  expect(panel.textContent).not.toMatch(/NaN|undefined/);
  if(active){
    expect(panel.textContent).toContain("按固定回合查看");
    expect(panel.textContent).not.toMatch(/固定系数 0.5|54737|4000 人或/);
    expect(panel.textContent).toContain(mode==="weak"?"信号不足，本次未调整":"盲态估计系数 0.500");
    if(mode==="weak")expect(panel.textContent).not.toContain("CUPED 调整后");
    if(first){
      expect(panel.textContent).toContain("原始差值与调整后方向不一致");
      expect(panel.textContent).not.toContain("最多取前三次");
    }
  }else expect(panel.textContent).toContain("不改变本次检验");
  expect(request).toHaveBeenCalledTimes(2);
  expect(document.querySelector("[data-action]")).toBeNull();
});
