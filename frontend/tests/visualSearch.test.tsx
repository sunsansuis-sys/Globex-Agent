// @vitest-environment jsdom
import {act} from "react";
import {createRoot} from "react-dom/client";
import {expect,it,vi} from "vitest";
import {dimensions,describe,match,observe} from "../src/lib/visualSearch";
import VisualSearch from "../src/components/VisualSearch";

const media={assets:{},products:{},skus:{}};
it("坏图、伪装格式和解码前尺寸限制",async()=>{
  expect(()=>dimensions(new Uint8Array([1,2]))).toThrow();
  const png=new Uint8Array(33),dv=new DataView(png.buffer);
  [0x89504e47,0x0d0a1a0a,13,0x49484452,4000,4000].forEach((n,i)=>dv.setUint32(i*4,n));
  expect(dimensions(png)).toEqual([4000,4000]);
  dv.setUint32(16,4001);
  expect(()=>dimensions(png)).toThrow(/尺寸/);
  await expect(observe(new File(["<svg/>"],"image.svg",{type:"image/svg+xml"}),media)).rejects.toThrow();
  await expect(observe({size:6*1024*1024+1,type:"image/png"} as File,media)).rejects.toThrow();
});
it("主色和轮廓只来自像素，对无主体、并列和过远结果弃权",()=>{
  const frame=new Uint8ClampedArray(96*96*4).fill(255);
  expect(describe(frame)).toBeNull();
  for(let y=10;y<86;y++)for(let x=25;x<71;x++)frame.set([9,27,175,255],4*(96*y+x));
  const f=describe(frame)!;
  expect([f.color,f.shape]).toEqual(["蓝色","纵向"]);
  const same={key:"one",feature:f},far={key:"other",feature:{...f,ratio:8}};
  expect(match(f,[same,far])).toBe("one");
  expect(match(f,[same,{...same,key:"two"}])).toBeUndefined();
  expect(match(f,[far])).toBeUndefined();
  expect(match(f,[far,{key:"last",feature:{...f,ratio:30}}])).toBeUndefined();
});
it.each([undefined,"bound-session"])("不选图不读取图库，纯文字查询复用目录路由 %s",async(sessionId)=>{
  (globalThis as any).IS_REACT_ACT_ENVIRONMENT=true;
  const el=document.createElement("div");document.body.append(el);
  const root=createRoot(el);
  const request=vi.fn(async()=>({hits:[],mode:"text",reason:"text_only"}));
  try {
    await act(async()=>root.render(<VisualSearch sessionId={sessionId} request={request} onClose={()=>{}} onDetail={()=>{}}/>));
    const button=el.querySelector(".vf-submit") as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    const input=el.querySelector(".vf-query input") as HTMLInputElement;
    act(()=>{
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value")!.set!.call(input,"ML-01-3");
      input.dispatchEvent(new Event("input",{bubbles:true}));
    });
    await act(async()=>button.click());
    expect(request).toHaveBeenCalledTimes(1);
    expect(request).toHaveBeenCalledWith("/catalog/visual-search","POST",expect.objectContaining({query:"ML-01-3",asset:undefined}));
    if(sessionId) expect(request).toHaveBeenCalledWith("/catalog/visual-search","POST",expect.objectContaining({session_id:sessionId}));
    expect(el.textContent).toContain("仅按文字检索");
  }finally{act(()=>root.unmount());el.remove()}
});

it("品类分歧先展示选项，明确选择后沿用原查询",async()=>{
  (globalThis as any).IS_REACT_ACT_ENVIRONMENT=true;
  const el=document.createElement("div");document.body.append(el);
  const root=createRoot(el);
  const request=vi.fn().mockResolvedValueOnce({hits:[],mode:"text",reason:"text_only",
    recovery:{status:"choose_category",message:"请选择方向",categories:[{kind:"台灯",count:0},{kind:"背包",count:2}]}})
    .mockResolvedValueOnce({hits:[],mode:"text",reason:"category_choice"});
  try {
    await act(async()=>root.render(<VisualSearch request={request} onClose={()=>{}} onDetail={()=>{}}/>));
    const input=el.querySelector(".vf-query input") as HTMLInputElement;
    act(()=>{
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value")!.set!.call(input,"想找能放台灯的东西");
      input.dispatchEvent(new Event("input",{bubbles:true}));
    });
    await act(async()=>(el.querySelector(".vf-submit") as HTMLButtonElement).click());
    const buttons=el.querySelectorAll<HTMLButtonElement>(".vf-options button");
    expect(buttons[0].disabled).toBe(true);
    expect(request).toHaveBeenCalledTimes(1);
    await act(async()=>buttons[1].click());
    expect(request).toHaveBeenLastCalledWith("/catalog/visual-search","POST",
      expect.objectContaining({category_choice:"背包",query:"想找能放台灯的东西"}));
  }finally{act(()=>root.unmount());el.remove()}
});

it("保留原条件不触发重新查询或修改预算",async()=>{
  (globalThis as any).IS_REACT_ACT_ENVIRONMENT=true;
  const el=document.createElement("div");document.body.append(el);
  const root=createRoot(el);
  const request=vi.fn(async()=>({hits:[],mode:"text",recovery:{field:"budget",message:"候选超出预算"},proposals:[{
    choice:"a".repeat(64),change:"budget",currency:"CNY",amount:180,increase:80,retained:[],
  }]}));
  try {
    await act(async()=>root.render(<VisualSearch request={request} onClose={()=>{}} onDetail={()=>{}}/>));
    const type=(selector:string,value:string)=>act(()=>{
      const input=el.querySelector(selector)!;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value")!.set!.call(input,value);
      input.dispatchEvent(new Event("input",{bubbles:true}));
    });
    type(".vf-query input","背包");type("input[type=number]","100");
    await act(async()=>el.querySelector<HTMLButtonElement>(".vf-submit")!.click());
    act(()=>Array.from(el.querySelectorAll("button")).find(b=>b.textContent==="保留原条件")!.click());
    expect(el.querySelector(".vf-options")).toBeNull();
    expect(el.querySelector<HTMLInputElement>("input[type=number]")!.value).toBe("100");
    expect(request).toHaveBeenCalledTimes(1);
    await act(async()=>el.querySelector<HTMLButtonElement>(".vf-submit")!.click());
    const click=async(label:string)=>act(async()=>Array.from(el.querySelectorAll("button")).find(b=>b.textContent===label)!.click());
    await click("不提高预算");
    expect(request).toHaveBeenLastCalledWith("/catalog/visual-search","POST",expect.objectContaining({
      feedback:{fixed_budget:true,skipped:[]},price_max_major:100}));
    await click("清除本轮反馈");
    expect(el.querySelector(".vf-options")).toBeNull();
    expect(request).toHaveBeenCalledTimes(3);
  }finally{act(()=>root.unmount());el.remove()}
});

it("改配送地区保留到手预算并展示冲突回退原因",async()=>{
  (globalThis as any).IS_REACT_ACT_ENVIRONMENT=true;
  const el=document.createElement("div");document.body.append(el);
  const root=createRoot(el);
  const request=vi.fn(async()=>({hits:[],mode:"text",reason:"text_priority",recovery:{field:"budget",message:"候选超出预算"}}));
  try {
    await act(async()=>root.render(<VisualSearch request={request} onClose={()=>{}} onDetail={()=>{}}/>));
    const country=el.querySelector("select")!;
    const change=(value:string)=>act(()=>{
      country.value=value;country.dispatchEvent(new Event("change",{bubbles:true}));
    });
    const type=(selector:string,value:string)=>act(()=>{
      const input=el.querySelector(selector)!;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value")!.set!.call(input,value);
      input.dispatchEvent(new Event("input",{bubbles:true}));
    });
    type(".vf-query input","DryPack");change("CN");type("input[type=number]","210");change("US");
    await act(async()=>el.querySelector<HTMLButtonElement>(".vf-submit")!.click());
    expect(request).toHaveBeenCalledWith("/catalog/visual-search","POST",expect.objectContaining({
      ship_to:"US",price_max_major:210,price_scope:"landed"}));
    expect(el.textContent).toContain("明确品牌");
    expect(el.textContent).toContain("候选超出预算");
    act(()=>el.querySelector<HTMLButtonElement>(".vf-hint button")!.click());
    expect(document.activeElement).toBe(el.querySelector("input[type=number]"));
    expect(request).toHaveBeenCalledTimes(1);
    change("JP");
    expect(el.textContent).not.toContain("候选超出预算");
    expect(el.querySelector(".vf-note")).toBeNull();
  }finally{act(()=>root.unmount());el.remove()}
});
