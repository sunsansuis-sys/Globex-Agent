// @vitest-environment jsdom
import {act} from "react";
import {createRoot,type Root} from "react-dom/client";
import {afterEach,beforeEach,expect,it,vi} from "vitest";
import RsiPractice from "../src/RsiPractice";
import RsiCenter from "../src/RsiCenter";

let host:HTMLDivElement,root:Root;
beforeEach(()=>{
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT",true);
  vi.stubGlobal("fetch",vi.fn());
  host=document.createElement("div");document.body.append(host);
  root=createRoot(host);
  history.replaceState(null,"","/?view=rsi&practice=1&example=stock");
});
afterEach(()=>{
  act(()=>root.unmount());host.remove();
  history.replaceState(null,"","/");
  vi.unstubAllGlobals();
});
const button=(title:string)=>Array.from(host.querySelectorAll("button")).find(b=>b.textContent===title)!;
const click=async(title:string)=>{await act(async()=>button(title).click());};
const empty={items:[],calls:0,ms:null};

it("无预审授权不加载实训记录",async()=>{
  await act(async()=>root.render(<RsiPractice allowed={false}/>));
  expect(host.textContent).toContain("需要管理员预审权限");
  expect(fetch).not.toHaveBeenCalled();
});

it("从失败到预审逐次发送动作，旧条件失败后必须重新复测",async()=>{
  const state={simulated:true,published:false,stage:"ready",revision:0};
  const actions:string[]=[];
  vi.mocked(fetch).mockImplementation(async(url,init)=>{
    expect(String(url)).toMatch(/rsi\/practice\/stock$/);
    if(init?.method==="POST"){
      const body=JSON.parse(String(init.body));
      expect(body.revision).toBe(state.revision);
      actions.push(body.action);
      state.revision++;
      if(body.action==="start")Object.assign(state,{stage:"trace",trace:{id:"test",reason:"未查库存",count:2},before:empty});
      if(body.action==="diagnose")Object.assign(state,{stage:"diagnose",diagnosis:{risk:"未确认",rule:"库存",old:false,latest:true,control:empty}});
      if(body.action==="draft")Object.assign(state,{stage:"draft",candidate:"a".repeat(64),skill:{version:"v1",body:"核实库存"}});
      if(["repeat_fault","retest"].includes(body.action)){
        expect(body.candidate).toBe("a".repeat(64));
        const ok=body.action==="retest";
        Object.assign(state,{stage:ok?"retest":"draft",attempts:ok?2:1,
          test:{passed:ok,main:ok,reverse:true,result:empty,boundary:empty,lifecycle:{}}});
      }
      if(body.action==="approve")Object.assign(state,{stage:"review",review:{action:body.action,proof:"123456"}});
    }
    return Response.json(state);
  });
  await act(async()=>root.render(<RsiCenter roles={{canReview:true,canOperate:false,canRollback:false}}/>));
  await act(async()=>{await import("../src/RsiPractice")});
  expect(host.textContent).toContain("出行前核库存");
  for(const title of ["重现失败轨迹","运行原因诊断","提炼 Skill 草稿","故意沿用旧条件复测"])await click(title);
  expect(host.textContent).toContain("暂不能预审");
  expect(button("提交预审决定")).toBeUndefined();
  await act(async()=>root.render(<RsiPractice allowed/>));
  expect(host.textContent).toContain("第 1 次复测");
  await click("按新规则复测");
  expect(button("提交预审决定").disabled).toBe(true);
  act(()=>host.querySelector<HTMLInputElement>("[name=review]")!.click());
  await click("提交预审决定");
  expect(host.textContent).toContain("本次实训已保存");
  expect(actions).toEqual(["start","diagnose","draft","repeat_fault","retest","approve"]);
});

it("过期操作提示重新加载，不自动重放",async()=>{
  vi.mocked(fetch).mockResolvedValueOnce(Response.json({stage:"ready",revision:0,simulated:true,published:false}))
    .mockResolvedValueOnce(Response.json({detail:"步骤已变化"},{status:409}));
  await act(async()=>root.render(<RsiPractice allowed/>));
  await click("重现失败轨迹");
  expect(host.textContent).toContain("步骤已变化");
  expect(button("重新加载进度")).toBeTruthy();
  expect(fetch).toHaveBeenCalledTimes(2);
});
