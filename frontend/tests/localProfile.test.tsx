// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it } from "vitest";
import LocalProfile from "../src/components/LocalProfile";

it("显示资料刷新恢复，按买家隔离且不改身份", async () => {
  (globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
  localStorage.clear();
  const host = document.createElement("div"); document.body.append(host);
  let root = createRoot(host);
  const button = (text: string) => [...document.querySelectorAll("button")].find(b => b.textContent === text)!;
  try {
    await act(async () => root.render(<LocalProfile buyerId="buyer-a" />));
    await act(async () => host.querySelector("button")!.click());
    const input = document.querySelector<HTMLInputElement>(".profile-form input")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "小林");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => button("保存资料").click());
    expect(host.textContent).toContain("小林");
    await act(async () => root.unmount()); root = createRoot(host);
    await act(async () => root.render(<LocalProfile buyerId="buyer-a" />));
    expect(host.textContent).toContain("小林");
    await act(async () => host.querySelector("button")!.click());
    expect(document.querySelector(".profile-identity")?.textContent).toContain("buyer-a");
    await act(async () => root.unmount()); root = createRoot(host);
    await act(async () => root.render(<LocalProfile buyerId="buyer-b" />));
    expect(host.textContent).toContain("我的工作台");
    expect(host.textContent).not.toContain("小林");
  } finally {
    await act(async () => root.unmount()); host.remove(); localStorage.clear();
  }
});
