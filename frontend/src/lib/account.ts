import type {Preferences} from "./i18n";
export type Account={preferences?:Preferences|null;name:string;buyer:string;admin:boolean;binding:string;reset:boolean;expires:number};
export type Session={enabled:boolean;account?:Account|null};
// 管理权限只决定能否访问，未指定管理页面时统一进入选购。
export function opensManagement(session:Session,search:string){
  const view=new URLSearchParams(search).get("view");
  return (!session.enabled||session.account?.admin===true)
    && ["rsi","admin","retrieval","retrieval-evaluation"].includes(view??"");
}
let account:Account|null=null;
export const activeAccount=()=>account;
export const buyerId=()=>account?.buyer||import.meta.env.VITE_BUYER_ID||"pao-coder";
export function setAccount(next?:Account|null){account=next||null;}
export function authToken(){
  if(account)return account.binding;
  try{return localStorage.getItem("globex.access-token")||"";}catch{return "";}
}
export async function accountRequest(action="",body?:Record<string,string>,signal?:AbortSignal):Promise<Session>{
  const base=(import.meta.env.VITE_API_BASE??"").replace(/\/$/,"");
  const headers=new Headers({"X-Globex-Client":"shop"});
  if(account)headers.set("Authorization","Bearer "+account.binding);
  if(body)headers.set("Content-Type","application/json");
  const res=await fetch(base+"/commerce/account"+(action?"/"+action:""),{
    method:action?"POST":"GET",headers,credentials:"same-origin",cache:"no-store",signal,
    body:body?JSON.stringify(body):undefined
  });
  if(!action&&res.status===403){
    const access=await fetch(base+"/commerce/access",{signal,cache:"no-store"});
    if(access.ok&&(await access.json()).read_only===true)return {enabled:false};
  }
  const data=await res.json().catch(()=>null);
  if(!res.ok||typeof data?.enabled!=="boolean")
    throw new Error(typeof data?.detail==="string"?data.detail:"暂时无法连接，请稍后重试。");
  return data;
}
export function logout(){
  window.dispatchEvent(new Event("globex:logout"));
}
