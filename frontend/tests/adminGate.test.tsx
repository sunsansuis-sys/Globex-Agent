// @vitest-environment jsdom
import {act} from "react";
import {createRoot} from "react-dom/client";
import {afterEach,expect,it,vi} from "vitest";
import AdminGate from "../src/AdminGate";
import AccountGate from "../src/AccountGate";
import {activeAccount,logout,opensManagement,setAccount} from "../src/lib/account";
import RsiCenter from "../src/RsiCenter";
import {applyPreferences} from "../src/lib/i18n";

it.each([true,false])("恢复登录态时只有明确指定管理页面才允许进入 RSI admin=%s",admin=>{
  const session={enabled:true,account:{name:"alice",buyer:"id1",admin,binding:"web.synthetic",reset:false,expires:1}};
  for(const search of ["","?view=shop","?tab=overview","?view=unknown"]){
    expect(opensManagement(session,search)).toBe(false);
  }
  for(const search of ["?view=admin","?view=rsi&tab=business","?view=retrieval","?view=retrieval-evaluation"]){
    expect(opensManagement(session,search)).toBe(admin);
    expect(opensManagement({enabled:false},search)).toBe(true);
  }
  expect(opensManagement({enabled:false},"")).toBe(false);
});

afterEach(()=>{sessionStorage.clear();localStorage.removeItem("globex.preferences.v1");setAccount(null);vi.unstubAllGlobals();});
it.each([true,false])("登录默认选购，管理员主动打开 RSI，退出后重新登录仍回选购 admin=%s",async admin=>{
  // 退出时会恢复设备语言，本用例使用中文控件名称，显式固定设备语言。
  await applyPreferences({locale:"zh-CN",shipTo:"",currency:"CNY"},true);
  history.replaceState(null,"","/?view=admin");
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT",true);
  vi.stubGlobal("scrollTo",vi.fn());
  const fetch=vi.fn(async(path:URL|string,init:RequestInit)=>{
    const url=String(path);
    if(url.endsWith("/account"))return Response.json({enabled:true,account:null});
    if(url.endsWith("/account/login")){
      expect(JSON.parse(String(init.body))).toEqual({name:"alice",password:"test-password"});
      return Response.json({enabled:true,account:{name:"alice",binding:"web.synthetic",admin,buyer:"id1",reset:false}});
    }
    expect(new Headers(init.headers).get("Authorization")).toBe("Bearer web.synthetic");
    if(url.endsWith("/logout"))return Response.json({enabled:true,account:null});
    if(url.endsWith("/access"))return Response.json({canReview:true});
    if(url.includes("/jobs"))return Response.json({jobs:[],candidates:[],remaining:1});
    if(url.includes("/traces"))return Response.json({total:1,items:[{
      id:"anon",session:"abc",created:123456,status:"completed",elapsed:345,case:"abc",reason:"待核对",
      steps:[{kind:"tool",seq:1,tool:"product_search_tool"}]
    }]});
    return Response.json({runs:[],skipped:0,older:0,canReview:true});
  });
  vi.stubGlobal("fetch",fetch);
  const host=document.createElement("div");document.body.append(host);
  const root=createRoot(host);
  const renderEntry=()=>root.render(<AccountGate>{s=>opensManagement(s,location.search)?<AdminGate>{roles=><RsiCenter roles={roles}/>}</AdminGate>
    :<main>选购工作台<button onClick={logout}>退出登录</button></main>}</AccountGate>);
  await act(renderEntry);
  expect(host.textContent).not.toMatch(/管理凭证|选择角色/);
  async function login(){
    host.querySelector<HTMLInputElement>("[name=name]")!.value="alice";
    host.querySelector<HTMLInputElement>("[name=password]")!.value="test-password";
    await act(async()=>host.querySelector("form")!.requestSubmit());
    expect(location.search).toBe("");
    expect(host.textContent).toContain("选购工作台");
  }
  await login();
  expect(fetch.mock.calls.some(([path])=>String(path).includes("/rsi"))).toBe(false);
  history.replaceState(null,"","/?view=admin");
  await act(renderEntry);
  expect(activeAccount()?.buyer).toBe("id1");
  if(admin){
    expect(host.textContent).toContain("预审权限");
    expect(host.querySelector("nav [aria-current]")?.textContent).toBe("候选提炼与评测");
    await act(async()=>[...host.querySelectorAll("nav button")].find(x=>x.textContent==="线上轨迹与问题池")!.click());
    await act(async()=>[...host.querySelectorAll(".control-tabs button")].find(x=>x.textContent==="选购轨迹")!.click());
    expect(host.textContent).toContain("搜索商品");
    expect(host.querySelector(".trace-item a")?.getAttribute("href")).toContain("case=abc");
  }else expect(fetch.mock.calls.some(([path])=>String(path).includes("/rsi"))).toBe(false);
  expect(localStorage.getItem("globex.access-token")).toBeNull();
  await act(async()=>[...host.querySelectorAll("button")].find(x=>x.textContent==="退出登录")!.click());
  expect(host.textContent).toContain("欢迎回来");
  expect(activeAccount()).toBeNull();
  await login();
  await act(async()=>root.unmount());host.remove();history.replaceState(null,"","/");
});
