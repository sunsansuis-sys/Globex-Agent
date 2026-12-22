// @vitest-environment jsdom
import {act} from "react";
import {createRoot} from "react-dom/client";
import {expect,it,vi} from "vitest";
import AiReview from "../src/AiReview";

it("独立审查默认只读，需确认付费范围才提交，展示证据与假设并可停止",async()=>{
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT",true);
  const calls:unknown[]=[];
  let remaining=0;
  const items:unknown[]=[];
  vi.stubGlobal("fetch",async (_url:URL,init:RequestInit)=>{
    if(init.method==="POST"){
      const input=JSON.parse(String(init.body));
      expect(new Headers(init.headers).get("X-Globex-Client")).toBe("rsi");
      calls.push(input);
      remaining=input.mode==="stop"?0:input.count-1;
      if(remaining)items.push({id:"sample",state:"issue",created:100,result:{title:"异常标题",observation:"偏差",
        hypothesis:"待验证原因",improvement:"改进步骤",retest:"对照组",model:"审查模型",sources:["需求","回答"],usage:{total_tokens:750}}});
    }
    return Response.json({model:"审查模型",remaining,items,expires:1000});
  });
  const host=document.createElement("div");
  const root=createRoot(host);
  const click=async (label:string)=>act(async()=>[...host.querySelectorAll("button")].find(b=>b.textContent===label)!.click());
  try{
    await act(async()=>root.render(<AiReview refresh={0}/>));
    await click("审查最近一轮");
    expect(host.textContent).toContain("可能产生费用");
    await click("取消");
    expect(calls).toHaveLength(0);
    const select=host.querySelector("select")!;
    await act(async()=>{select.value="5";select.dispatchEvent(new Event("change",{bubbles:true}));});
    await click("开启自动审查");
    expect(calls).toHaveLength(0);
    await click("同意并启动");
    expect(calls).toEqual([{mode:"next",count:5}]);
    for(const text of ["还可审查 4 轮","异常标题","待验证原因","改进步骤","对照组","750 tokens"])
      expect(host.textContent).toContain(text);
    await click("停止审查");
    expect(calls[1]).toMatchObject({mode:"stop"});
    expect(host.textContent).toContain("未开启自动审查");
  }finally{
    act(()=>root.unmount());
    vi.unstubAllGlobals();
  }
});
