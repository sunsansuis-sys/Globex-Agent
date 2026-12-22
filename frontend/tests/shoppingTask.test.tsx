import { expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { TaskSummary } from "../src/components/TaskSummary";
import { readShoppingTask } from "../src/lib/shoppingTask";
import { CommerceClient } from "../src/lib/commerceClient";

const example = {
  terms: {ship_to:"US", quantity:2, price_scope:"landed", price_max_major:450, target_currency:"CNY",
    excluded_material_tags:["合成聚合物", "不可见"], secret:"不可见"},
  source:"automation", stage:"interrupted", candidates:["不可见"], overrides:{note:"不可见"},
};

it("联合建议和最低容量分开显示",()=>{
  const task=readShoppingTask({...example,stage:"clarify",feedback:{capacityFloor:30000},
    modelSuggestion:"batch+brand+cheaper+minimum"})!;
  expect(task.tags).toContain("容量 ≥ 30L");
  for(const label of ["整批","品牌","价格更低","容量不小于"])expect(task.suggestion).toContain(label);
  expect(readShoppingTask({...example,stage:"clarify",modelSuggestion:"brand+pay"})!.suggestion).toBeUndefined();
});

it("本地模型只能展示待澄清的已知动作",()=>{
  const data={...example,source:"buyer",stage:"clarify",modelSuggestion:"cheaper"};
  const task=readShoppingTask(data)!;
  const html=renderToStaticMarkup(<TaskSummary task={task} disabled onCheck={()=>{}} onSuggestion={()=>{}}/>);
  for(const text of ["寻找价格更低的商品","采纳选购建议","忽略选购建议","disabled"])expect(html).toContain(text);
  expect(readShoppingTask({...data,modelSuggestion:"constructor"})!.suggestion).toBeUndefined();
  expect(readShoppingTask({...data,stage:"review"})!.suggestion).toBeUndefined();
});

it("聊天协商只显示已核实的反馈摘要",()=>{
  const task=readShoppingTask({...example,stage:"review",feedback:{
    rejected:{P1001:"不可见"},brands:["不可见"],fixed:true,capacity:20000,
  }})!;
  const html=renderToStaticMarkup(<TaskSummary task={task} disabled={false} onCheck={()=>{}}/>);
  for(const text of ["已排除 1 款","换其他品牌","不提高预算","容量 20L","清除选购反馈"])
    expect(html).toContain(text);
  expect(html).not.toContain("不可见");
});

it("只展示当前条件；中断后由买家决定是否核对", () => {
  const task = readShoppingTask(example)!;
  const html = renderToStaticMarkup(<TaskSummary task={task} disabled onCheck={() => {}} />);
  for (const text of ["寄往美国", "2 件", "含运税到手价 ≤ 450 CNY", "排除合成聚合物", "周期任务交接", "仅继续核对", "disabled"])
    expect(html).toContain(text);
  expect(html).not.toContain("不可见");
  expect(readShoppingTask({...example, stage:"toString"})).toBeNull();
  expect(readShoppingTask({stage:"clarify"})).toBeNull();
});

it("恢复服务器会话，等待批准时不显示继续按钮，换会话清空旧条件", async () => {
  const client = new CommerceClient({url:"/commerce/ag-ui/run", fetch: async url =>
    new Response(JSON.stringify(url.includes("/sessions?") ? {sessions:[{id:"s", title:"选购",updatedAt:1}]} :
      {run:{runId:"r",threadId:"s",status:"completed",messages:[],state:{shoppingTask:{...example,stage:"approval"}}}}),
      {headers:{"content-type":"application/json"}})});
  await client.initialize();
  const task = client.getSnapshot().shoppingTask!;
  expect(task.tags).toContain("寄往美国");
  expect(renderToStaticMarkup(<TaskSummary task={task} disabled onCheck={() => {}} />)).not.toContain("仅继续核对");
  client.reset();
  expect(client.getSnapshot().shoppingTask).toBeNull();
});
