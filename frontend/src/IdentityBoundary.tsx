import { useEffect, useState, type ReactNode } from "react";

import {authToken,buyerId} from "./lib/account";
export const browserToken=authToken;

// 在原工作台之外卸载整个买家视图，避免会话、订单弹窗和管理页继续展示旧数据。
export default function IdentityBoundary({children}: {children: ReactNode}) {
  const [initial] = useState(browserToken);
  const [blocked,setBlocked] = useState(false);
  useEffect(()=>{
    const block = () => setBlocked(true);
    const verify = () => { if (browserToken() !== initial) block(); };
    const changed = (event: StorageEvent) => {
      if (event.key === null || event.key === "globex.access-token" ||
          (event.key === "globex.buyer" && event.newValue !== buyerId())) block();
    };
    window.addEventListener("storage", changed);
    window.addEventListener("focus", verify);
    window.addEventListener("pageshow", verify);
    window.addEventListener("globex:identity-invalid", block);
    verify();
    return ()=>{
      window.removeEventListener("storage", changed);
      window.removeEventListener("focus", verify);
      window.removeEventListener("pageshow", verify);
      window.removeEventListener("globex:identity-invalid", block);
    };
  },[initial]);
  if (blocked) return <main role="alert"><h2>当前身份已变化或失效</h2>
    <p>已关闭原工作台。请核对登录凭证后重新载入，未确认的操作不会自动重试。</p>
    <button onClick={()=>location.reload()}>重新载入</button></main>;
  return children;
}
