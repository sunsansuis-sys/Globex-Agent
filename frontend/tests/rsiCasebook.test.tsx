// @vitest-environment jsdom
import {act} from "react";
import {createRoot,type Root} from "react-dom/client";
import {afterEach,beforeEach,expect,it,vi} from "vitest";
import RsiCenter from "../src/RsiCenter";
import Casebook from "../src/RsiCasebook";
import book from "../src/rsiCasebook.json";

let root:Root, host:HTMLDivElement;
beforeEach(()=>{
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT",true);
  vi.stubGlobal("fetch",vi.fn(async()=>Response.json({runs:[],skipped:0,older:0,canReview:true})));
  vi.spyOn(window,"scrollTo").mockImplementation(()=>{});
  host=document.createElement("div");
  document.body.append(host);root=createRoot(host);
});
afterEach(()=>{
  act(()=>root.unmount());host.remove();history.replaceState(null,"","/");
  vi.restoreAllMocks();vi.unstubAllGlobals();
});

it("案例复盘独立展示，切章节保留选择，进入系统页后不再重复展示",async()=>{
  history.replaceState(null,"","/?view=rsi&library=1&tab=pipeline&sample=coffee");
  await act(async()=>root.render(<RsiCenter roles={{canReview:true,canOperate:false,canRollback:false}}/>));
  await act(async()=>{await import("../src/RsiCasebook")});
  expect(host.textContent).not.toContain("离线案例库");
  expect(host.querySelectorAll(".rc-list button")).toHaveLength(10);
  expect(host.querySelector(".rc-detail")?.textContent).toContain("156 CNY");
  expect(host.querySelector(".rc-actions a")?.getAttribute("href")).toContain("example=coffee");
  await act(async()=>host.querySelectorAll<HTMLButtonElement>(".rc-flow button")[3].click());
  expect(host.textContent).toContain("55 次累积检查通过");
  expect(host.textContent).toContain("沿用第 1 轮");
  expect(host.querySelectorAll(".rc-progress .retained")).toHaveLength(6);
  expect(fetch).not.toHaveBeenCalled();
  expect(location.search).toContain("library=1");
  expect(host.querySelector("nav a[href*='library=1']")).toBeTruthy();
  for(const label of ["运行总览","失败诊断","版本与预审","自动调度","长期演进","运行历史","全链路核对"]){
    const group=label==="版本与预审"?"线上能力库与发布":label==="长期演进"?"演进趋势与系统健康":"候选提炼与评测";
    await act(async()=>Array.from(host.querySelectorAll<HTMLButtonElement>("nav button")).find(b=>b.textContent===group)!.click());
    const button=Array.from(host.querySelectorAll<HTMLButtonElement>(".control-tabs button")).find(b=>b.textContent===label)!;
    await act(async()=>button.click());
    expect(host.querySelector(".rc-panel")).toBeNull();
    expect(location.search).not.toMatch(/library|sample/);
    if(label==="运行总览")expect(host.textContent).toContain("暂无通过复核的运行");
  }
  expect(vi.mocked(fetch).mock.calls.every(([,init])=>!init?.method||init.method==="GET")).toBe(true);
});

it("每组有独立调度证据，未授权用户没有实训动作",async()=>{
  await act(async()=>root.render(<Casebook tab="schedule" go={()=>{}} canPractice={false}/>));
  expect(new Set(book.cases.map(c=>c.job)).size).toBe(10);
  const picks=host.querySelectorAll<HTMLButtonElement>(".rc-list button");
  for(const [index,c] of book.cases.entries()){
    act(()=>picks[index].click());
    expect(host.querySelector(".rc-detail")?.textContent).toContain(c.job);
    expect(host.querySelector(".rc-detail")?.textContent).toContain(c.candidate);
    expect(location.search).toContain("sample="+c.id);
  }
  expect(host.querySelector(".rc-actions a")).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
});

it("新实训案例可直接打开，回到同一条全链路记录",async()=>{
  history.replaceState(null,"","/?view=rsi&practice=1&example=camp");
  vi.mocked(fetch).mockResolvedValueOnce(Response.json({stage:"ready",revision:0,simulated:true,published:false}));
  await act(async()=>root.render(<RsiCenter roles={{canReview:true,canOperate:false,canRollback:false}}/>));
  await act(async()=>{await import("../src/RsiPractice")});
  expect(host.querySelectorAll(".rw-pick button")).toHaveLength(15);
  expect(host.querySelector("article")?.textContent).toContain("营灯采购降预算");
  expect(host.querySelector("a[href*='sample=camp']")).toBeTruthy();
  expect(vi.mocked(fetch).mock.calls[0][0]).toContain("/practice/camp");
});
