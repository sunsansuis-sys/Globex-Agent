import { expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { recoveringFetch } from "../src/lib/recoveringFetch";
import { DeliveryPanel } from "../src/RsiLatency";

const options = {runId:"r",eventsUrl:"/events?buyer_id=test",onReconnect:vi.fn(),onConnected:vi.fn(),retryDelay:0,retries:3};
const end = 'id: r:1\ndata: {"type":"RUN_FINISHED"}\n\n';

it("首个 POST 失联后仅重试 GET，代理错误也消耗同一预算",async()=>{
  const methods:string[]=[];
  const request=recoveringFetch(async (_url,init)=>{
    methods.push(init.method!);
    if(methods.length<=2) throw new Error("offline");
    if(methods.length===3) return new Response(null,{status:503});
    return new Response(end);
  },options);
  expect(await (await request("/run",{method:"POST"})).text()).toBe(end);
  expect(methods).toEqual(["POST","GET","GET","GET"]);
});

it("鉴权失效立即停止，网络错误有总次数限制",async()=>{
  for(const status of [403,503]){
    let calls=0;
    const request=recoveringFetch(async ()=>{
      calls++;
      if(calls===1) throw new Error("offline");
      return new Response(null,{status});
    },options);
    await expect(request("/run",{method:"POST"})).rejects.toThrow("HTTP "+status);
    expect(calls).toBe(status===403?2:4);
  }
});

it("等待重连时取消不会继续请求",async()=>{
  const controller=new AbortController();
  const fetcher=vi.fn(async()=>{throw new Error("offline")});
  const request=recoveringFetch(fetcher,{...options,onReconnect:()=>controller.abort()});
  await expect(request("/run",{method:"POST",signal:controller.signal})).rejects.toMatchObject({name:"AbortError"});
  expect(fetcher).toHaveBeenCalledTimes(1);
});

it("运行统计分开显示全量、成功、失败与无数据",()=>{
  const stats={count:3,first_count:2,first_p95_ms:3,wait_p95_ms:1,p95_ms:44};
  const group={active:1,all:stats,success:{...stats,p95_ms:10},failed:{...stats,p95_ms:null},outcomes:{waiting:1},
    faults:{retrieval:1},reconnects:2,resume_p95_ms:7,redelivered:1};
  const html=renderToStaticMarkup(<DeliveryPanel data={{capacity:4096,channels:{web:group,queue:group,automation:group},recent:[]}}/>);
  for(const term of ["网页选购","队列任务","买家自动化","44 ms","10 ms","商品检索","—"]) expect(html).toContain(term);
  expect(renderToStaticMarkup(<DeliveryPanel data={{error:"unavailable"}}/>)).toContain("统计未知");
});
