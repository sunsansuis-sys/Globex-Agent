// @vitest-environment jsdom
import {act} from "react";
import {createRoot} from "react-dom/client";
import {it,expect,vi} from "vitest";
import IdentityBoundary from "../src/IdentityBoundary";
import {useCommerceAgent} from "../src/hooks/useCommerceAgent";

function Buyer(){
  useCommerceAgent();
  return <div>旧订单</div>;
}

it.each(["storage","focus","401"])("%s 让旧工作台停止展示买家数据",async(reason)=>{
  (globalThis as any).IS_REACT_ACT_ENVIRONMENT=true;
  const el=document.createElement("div");
  const root=createRoot(el);
  localStorage.setItem("globex.access-token","fixture");
  vi.stubGlobal("fetch",vi.fn(async()=>Response.json({}, {status:reason==="401"?401:200})));
  try {
    await act(async()=>root.render(<IdentityBoundary><Buyer/></IdentityBoundary>));
    if(reason!=="401"){
      expect(el.textContent).toContain("旧订单");
      localStorage.removeItem("globex.access-token");
      act(()=>{window.dispatchEvent(reason==="focus"?new Event("focus"):
        new StorageEvent("storage",{key:"globex.access-token"}))});
    }
    expect(el.textContent).not.toContain("旧订单");
    expect(el.textContent).toContain("身份已变化或失效");
  }finally{
    act(()=>root.unmount());
    vi.unstubAllGlobals();
    localStorage.clear();
  }
});
