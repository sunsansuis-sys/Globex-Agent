import { expect, it, vi } from "vitest";
import { CommerceClient } from "../src/lib/commerceClient";

const taskId = "a".repeat(32);
const task = (revision:number) => ({taskId, revision, stage:"review", constraints:{}, terms:{quantity:revision}});
const undo = {taskId, revision:2, action:"undo" as const};

it("普通对话和面板共享版本，丢弃同轮过期快照并阻止重复提交", async () => {
  const calls:unknown[] = [];
  const client = new CommerceClient({url:"/commerce/ag-ui/run", fetch: async (_, init) => {
    const {runId, threadId, forwardedProps} = JSON.parse(String(init.body));
    calls.push(forwardedProps.requirementEdit);
    const events = [
      {type:"RUN_STARTED", threadId, runId},
      {type:"STATE_SNAPSHOT", snapshot:{shoppingTask:task(1+calls.length)}},
      {type:"STATE_SNAPSHOT", snapshot:{shoppingTask:task(1)}},
      {type:"RUN_FINISHED", threadId, runId},
    ];
    return new Response(events.map(e=>"data: "+JSON.stringify(e)+"\n\n").join(""),
      {headers:{"Content-Type":"text/event-stream"}});
  }});
  await client.submit("背包");
  await Promise.all([client.editRequirements(undo), client.submit("换颜色")]);
  expect(client.getSnapshot().shoppingTask?.requirements?.revision).toBe(3);
  await client.editRequirements(undo);
  expect(client.getSnapshot().error).toContain("条件已更新");
  await client.submit("改成蓝色");
  expect(calls).toEqual([undefined, undo, {taskId, revision:3, action:"check"}]);
});

it("恢复会话后处理跨页面 409，不重放失败请求或保留错误运行", async () => {
  const client = new CommerceClient({url:"/commerce/ag-ui/run", fetch: async url => {
    const conflict = url.endsWith("/run");
    const body = conflict ? {detail:{message:"不可见", shoppingTask:task(5)}}
      : url.includes("/sessions?") ? {sessions:[{id:"s", title:"选购", updatedAt:1}]}
      : {run:{runId:"r", threadId:"s", status:"completed", messages:[], state:{shoppingTask:task(2)}}};
    return new Response(JSON.stringify(body), {status:conflict?409:200, headers:{"content-type":"application/json"}});
  }});
  await client.initialize();
  const logged = vi.spyOn(console, "error").mockImplementation(() => {});
  try {
    await client.editRequirements(undo);
    expect(JSON.stringify(logged.mock.calls)).not.toContain("不可见");
  } finally {
    logged.mockRestore();
  }
  const state = client.getSnapshot();
  expect(state.shoppingTask?.requirements?.revision).toBe(5);
  expect(state.error).toContain("条件已更新");
  expect(state.recoverableRunId).toBeNull();
  expect(state.messages).toEqual([]);
});
