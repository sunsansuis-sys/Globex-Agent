// @vitest-environment jsdom
import {act} from "react";
import {createRoot,type Root} from "react-dom/client";
import {afterEach,beforeEach,expect,it,vi} from "vitest";
import RsiRelease from "../src/RsiRelease";
import report from "../src/rsiPolicies.json";

let host:HTMLDivElement,root:Root;
beforeEach(()=>{
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT",true);
  vi.stubGlobal("fetch",vi.fn());
  host=document.createElement("div");document.body.append(host);root=createRoot(host);
});
afterEach(()=>{
  act(()=>root.unmount());host.remove();vi.unstubAllGlobals();
});
function render(canOperate=false,id=report.matrix){
  act(()=>root.render(<RsiRelease canOperate={canOperate} reasons={{no_gain:"未见净收益"}}
    study={{execution:"synthetic",id,groups:[],published:false,benefit_confirmed:false}}/>));
}
const find=(selector:string)=>host.querySelector<HTMLButtonElement>(selector)!;
const click=async(selector:string)=>act(async()=>find(selector).click());
it("按场景核对四种合成候选，评审单不能直接发布",async()=>{
  render(true);
  const select=host.querySelector("select")!;
  expect(select.options.length).toBe(3);
  for(const option of Array.from(select.options)){
    act(()=>{select.value=option.value;select.dispatchEvent(new Event("change",{bubbles:true}))});
    const options=host.querySelectorAll<HTMLButtonElement>(".rp-options button");
    expect(options.length).toBe(4);
    for(const b of options){
      act(()=>b.click());
      await click(".rs-primary");
      expect(find(".rp-result button").disabled).toBe(true);
      const sheet=JSON.parse(decodeURIComponent(host.querySelector("a")!.href.split(",")[1]));
      expect(sheet).toMatchObject({eligible:false,published:false,simulated:true,comparison:{kind:option.value,count:84}});
      expect(sheet.comparison.name).toBe(b.querySelector("b")!.textContent);
      expect(sheet.shadow[option.value]).toEqual([sheet.comparison.pressure,sheet.comparison.coverage]);
      if(!sheet.comparison.saved)expect(host.textContent).toContain("未见净收益");
    }
  }
  render(true,"stale");
  expect(host.textContent).toContain("样本不匹配");
  expect(host.querySelector("a")).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
});

it("试算复用同一规则的时间和覆盖率边界，未发起在线调用",()=>{
  render();
  const [time,count]=host.querySelectorAll<HTMLSelectElement>(".rp-preview select");
  const change=(s:HTMLSelectElement,value:string)=>act(()=>{s.value=value;s.dispatchEvent(new Event("change",{bubbles:true}))});
  expect(find(".rp-preview strong").textContent).toContain("改用简答");
  change(count,"1");
  expect(find(".rp-preview strong").textContent).toContain("继续完整回答");
  change(time,"0");
  expect(find(".rp-preview strong").textContent).toContain("仅返回已有信息");
  expect(fetch).not.toHaveBeenCalled();
});

it.each([[true,true],[false,true],[true,false]])("灰度启用同时检查角色 %s 和服务授权 %s，确认前无写入",async(role,server)=>{
  const arm={valid_buyers:0,limited:0,success:0,completed:0,error_rate:null,degraded_rate:null};
  const canary={experiment:"mock",phase:"draft",bps:0,target:0,revision:1,events:[],reason:"created",
    can_operate:server,stats:{A:arm,B:arm,trips:[],blocked:[],actual:null}};
  vi.mocked(fetch).mockResolvedValueOnce(Response.json({critical_path:{traces:[]},canary}));
  render(role);
  await click(".rp-panel button.rs-link");
  expect(!!find("[data-action=start]")).toBe(role&&server);
  if(role&&server){
    await click("[data-action=start]");
    expect(find("[data-action=confirm]")).toBeTruthy();
    render(false);
    expect(find("[data-action=confirm]")).toBeNull();
  }
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(vi.mocked(fetch).mock.calls[0][1]?.method).toBe("GET");
});

it("没有资源配置时说明缺项并禁用灰度",async()=>{
  vi.mocked(fetch).mockResolvedValueOnce(Response.json({critical_path:{traces:[]}}));
  render(true);
  await click(".rp-panel button.rs-link");
  expect(host.textContent).toContain("没有配置资源灰度实验");
  expect(find(".rp-check button:disabled")).toBeTruthy();
});
