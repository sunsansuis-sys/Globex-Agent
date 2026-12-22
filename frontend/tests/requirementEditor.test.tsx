// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { TaskSummary } from "../src/components/TaskSummary";
import { readShoppingTask } from "../src/lib/shoppingTask";

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const version = {taskId:"a".repeat(32), revision:2};
const task = {
  ...version, stage:"clarify", canUndo:true,
  terms:{ship_to:"US", quantity:2, price_max_major:300, target_currency:"USD", price_scope:"landed",
    required_material_tags:["玻璃", "不可见"]},
  constraints:{ship_to:{source:"current", required:true, confirmed:true},
    quantity:{source:"history", required:false, confirmed:false},
    preference_material:{source:"preference", required:true, confirmed:false, note:"不可见"},
    color:{source:"不可见", required:true, confirmed:false}},
};

it("仅对合法版本和字段开启面板", () => {
  for (const invalid of [{taskId:""}, {revision:0}, {revision:1.5}, {constraints:null}])
    expect(readShoppingTask({...task, ...invalid})?.requirements).toBeUndefined();
  expect(JSON.stringify(readShoppingTask(task))).not.toContain("不可见");
});

it("以服务端条件回填，提交预算及口径，移除条件并按新版本撤销、跳过或预览", () => {
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  const edit = vi.fn();
  function render(revision:number, disabled=false) {
    act(() => root.render(<TaskSummary task={readShoppingTask({...task, revision})!} onEdit={edit}
      disabled={disabled} onCheck={() => {}}/>));
  }
  const input = (name:string) => host.querySelector<HTMLInputElement>('[name="'+name+'"]')!;
  const click = (text:string) => act(() => {
    [...host.querySelectorAll("button")].find(x=>x.textContent===text)!.click();
  });
  try {
    render(2);
    expect(host.textContent).toContain("本轮指定 · 必须 · 已确认");
    expect(host.textContent).toContain("历史条件 · 可选 · 待确认");
    expect(host.textContent).toContain("长期偏好 · 必须 · 待确认");
    expect(input("ship_to").value).toBe("US");
    expect(input("price_scope").value).toBe("landed");
    expect(input("price_max_major").value).toBe("300");
    click("应用并重新核验");
    expect(edit).not.toHaveBeenCalled();
    input("price_max_major").value = "500";
    click("应用并重新核验");
    expect(edit).toHaveBeenCalledWith({...version, action:"set", changes:{
      price_max_major:500, target_currency:"USD", price_scope:"landed"}});
    render(3);
    expect(input("price_max_major").value).toBe("300");
    input("price_max_major").value = "";
    input("ship_to").value = "";
    input("quantity").value = "";
    host.querySelector<HTMLInputElement>('[value="玻璃"]')!.checked = false;
    click("应用并重新核验");
    expect(edit).toHaveBeenLastCalledWith({...version, revision:3, action:"set", changes:{
      price_max_major:null, ship_to:null, quantity:null, required_material_tags:null}});
    for (const [label, action] of [["撤销并重新核验","undo"],["跳过追问","skip"],["先看候选","preview"]]) {
      click(label);
      expect(edit).toHaveBeenLastCalledWith({...version, revision:3, action});
    }
    render(4, true);
    click("撤销并重新核验");
    expect(edit).toHaveBeenCalledTimes(5);
    act(() => root.render(<TaskSummary task={readShoppingTask({...task, stage:"review", preview:true})!}
      disabled={false} onEdit={edit} onCheck={() => {}}/>));
    expect(host.querySelector("details")!.open).toBe(false);
    expect(host.querySelector('[role="status"]')?.closest("details")).toBeNull();
    expect(host.textContent).toContain("报价尚未核验");
  } finally {
    act(() => root.unmount());
    host.remove();
  }
});
