import {useEffect,useState,type ReactNode} from "react";
import {authToken,logout} from "./lib/account";
import "./admin.css";
export {logout};
export type Permissions={canReview:boolean;canOperate:boolean;canRollback:boolean};

export default function AdminGate({children}:{children:(roles:Permissions)=>ReactNode}){
  const [roles,setRoles]=useState<Permissions>();
  const [failed,fail]=useState(false);
  useEffect(()=>{
    const c=new AbortController();
    const base=(import.meta.env.VITE_API_BASE??"").replace(/\/$/,"");
    async function check(){
      try{
        const res=await fetch(base+"/commerce/rsi/access",{headers:{Authorization:"Bearer "+authToken()},cache:"no-store",signal:c.signal});
        if(!res.ok)throw new Error();
        const next=await res.json();
        if(typeof next.canReview!=="boolean")throw new Error();
        if(!c.signal.aborted){setRoles(next);fail(false);}
      }catch{
        if(!c.signal.aborted){setRoles(undefined);fail(true);}
      }
    }
    void check();
    const timer=setInterval(check,60000);
    return ()=>{c.abort();clearInterval(timer);};
  },[]);
  if(roles)return children(roles);
  return <main className="account-loading">{failed?<><h2>暂时无法访问管理工作台</h2>
    <a href="/?view=shop">返回选购</a><button onClick={logout}>退出登录</button></>:"正在核对账号权限…"}</main>;
}
