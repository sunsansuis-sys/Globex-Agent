// @vitest-environment jsdom
import {act} from "react";
import {createRoot} from "react-dom/client";
import {expect,it,vi} from "vitest";
import RsiCenter from "../src/RsiCenter";
import AccountGate from "../src/AccountGate";
import AdminGate from "../src/AdminGate";
import {opensManagement,setAccount} from "../src/lib/account";

it.each([true,false])("案例直达沿用账号身份并通过管理权限核对 admin=%s",async admin=>{
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT",true);
  history.replaceState(null,"","/?view=rsi&demo=1&tab=pipeline&example=currency");
  const calls:string[]=[];
  vi.stubGlobal("fetch",async(path:string)=>{
    calls.push(path);
    if(path.endsWith("/account"))return Response.json({enabled:true,account:null});
    if(path.endsWith("/login"))return Response.json({enabled:true,account:{admin,binding:"example",reset:false}});
    if(path.endsWith("/rsi/access"))return Response.json({canReview:true,canOperate:true,canRollback:true});
    throw Error("unexpected request");
  });
  const host=document.createElement("div");
  document.body.append(host);
  const root=createRoot(host);
  try{
    await act(async()=>root.render(<AccountGate>{s=>opensManagement(s,location.search)
      ?<AdminGate>{roles=><RsiCenter roles={roles}/>}</AdminGate>:<p>买家工作台</p>}</AccountGate>));
    host.querySelector<HTMLInputElement>("[name=name]")!.value="example";
    host.querySelector<HTMLInputElement>("[name=password]")!.value="example-only";
    await act(async()=>host.querySelector("form")!.requestSubmit());
    await act(async()=>{await import("../src/RsiWalkthrough")});
    expect(calls.filter(x=>x.includes("/rsi/"))).toHaveLength(admin?1:0);
    expect(location.search.includes("demo=1")).toBe(admin);
    expect(host.textContent).toContain(admin?"27.18 美元":"买家工作台");
    expect(host.textContent).not.toContain("预审权限");
  }finally{
    act(()=>root.unmount());
    host.remove();
    setAccount(null);
    localStorage.clear();
    history.replaceState(null,"","/");
    vi.unstubAllGlobals();
  }
});
import data from "../src/rsiExamples.json";

it("同一演示案例跨页核对，选择独立实验不会改写商品，也不访问业务接口", async()=>{
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT",true);
  vi.stubGlobal("fetch",vi.fn());
  vi.spyOn(window,"scrollTo").mockImplementation(()=>{});
  history.replaceState(null,"","/?view=rsi&demo=1&tab=pipeline&example=stock");
  const host=document.createElement("div");
  const root=createRoot(host);
  const click=(button:Element|null)=>act(()=>(button as HTMLButtonElement).click());
  try{
    await act(async()=>{root.render(<RsiCenter/>);});
    await act(async()=>{await import("../src/RsiWalkthrough")});
    expect(host.textContent).toContain("升级版有 72 件");
    click(host.querySelector(".rw-cols button"));
    expect(host.textContent).toContain("同一会话");
    expect(location.search).toContain("example=stock");
    expect(host.querySelectorAll("nav button")).toHaveLength(12);
    for(const button of host.querySelectorAll("nav button")){
      click(button);
      const ab=location.search.includes("tab=statistics");
      const choices=host.querySelectorAll(".rw-pick button");
      expect(choices).toHaveLength(5);
      data.cases.forEach((c,i)=>{
        click(choices[i]);
        expect(host.querySelector("article")?.textContent).toContain(ab?c.abResult.why:c.answer);
        expect(host.querySelector(".rw-pick [aria-pressed=true]")).toBe(choices[i]);
      });
    }
    expect(host.textContent).not.toContain("确认发布");
    expect(fetch).not.toHaveBeenCalled();
  }finally{
    act(()=>root.unmount());
    history.replaceState(null,"","/");
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});
