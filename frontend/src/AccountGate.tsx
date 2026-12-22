import {useEffect,useRef,useState,type ReactNode} from "react";
import {accountRequest,activeAccount,setAccount,type Session} from "./lib/account";
import "./accounts.css";
import LanguageMenu from "./LanguageMenu";
import {applyPreferences,initLanguage,preferences} from "./lib/i18n";

export default function AccountGate({children}:{children:(session:Session)=>ReactNode}){
  const [session,show]=useState<Session>(),[busy,wait]=useState(false),[error,fail]=useState("");
  const [mode,select]=useState<"login"|"register"|"password">("login");
  const changing=useRef(false);
  const pickedBeforeLogin=useRef(false);
  const previousPassword=useRef("");
  function accept(result:Session){
    const old=activeAccount();
    if(old?.binding!==result.account?.binding){
      try{sessionStorage.removeItem("globex.admin");}catch{/* 受限浏览器 */}
    }
    setAccount(result.account);
    if(!result.account&&old){
      pickedBeforeLogin.current=false;
      void initLanguage().catch(()=>{/* 保留当前语言 */});
    }else if(!pickedBeforeLogin.current&&result.account?.preferences){
      void applyPreferences(result.account.preferences).catch(()=>{/* 保留设备语言 */});
    }
    show(result);fail("");select(result.account?.reset?"password":"login");
  }
  useEffect(()=>{
    let generation=0;
    const controller=new AbortController();
    async function check(){
      if(changing.current)return;
      const version=++generation;
      try{
        const result=await accountRequest("",undefined,controller.signal);
        if(controller.signal.aborted||version!==generation||changing.current)return;
        if(session&&result.account?.binding!==session.account?.binding){
          previousPassword.current="";
          window.location.reload();return;
        }
        if(!session||session.account?.admin!==result.account?.admin)accept(result);
      }catch{
        if(!controller.signal.aborted&&!changing.current&&version===generation){
          fail("暂时无法核对登录状态，请重新加载。");
          if(session?.account){setAccount(null);show(undefined);}
        }
      }
    }
    const reload=()=>window.location.reload();
    const changed=(e:StorageEvent)=>{if(e.key==="globex.session-change")reload();};
    async function signOut(){
      if(changing.current)return;
      changing.current=true;generation++;wait(true);
      try{
        const result=await accountRequest("logout",{});
        previousPassword.current="";accept(result);notify();
      }catch{fail("未能确认退出，请刷新后重试。");}
      finally{wait(false);changing.current=false;}
    }
    const changePassword=()=>{previousPassword.current="";fail("");select("password");};
    window.addEventListener("globex:password",changePassword);
    if(!session)void check();
    const timer=window.setInterval(check,60000);
    window.addEventListener("focus",check);
    window.addEventListener("pageshow",check);
    window.addEventListener("storage",changed);
    window.addEventListener("globex:logout",signOut);
    window.addEventListener("globex:admin-expired",reload);
    window.addEventListener("globex:identity-invalid",reload);
    return ()=>{
      controller.abort();clearInterval(timer);
      window.removeEventListener("globex:password",changePassword);
      window.removeEventListener("focus",check);window.removeEventListener("pageshow",check);
      window.removeEventListener("storage",changed);
      window.removeEventListener("globex:logout",signOut);
      window.removeEventListener("globex:admin-expired",reload);
      window.removeEventListener("globex:identity-invalid",reload);
    };
  },[session]);
  function notify(){
    const link=new URL(location.href);
    if(!activeAccount()?.admin||(link.searchParams.get("demo")!=="1"&&link.searchParams.get("practice")!=="1"&&link.searchParams.get("library")!=="1"))history.replaceState(null,"","/");
    try{localStorage.setItem("globex.session-change",String(Date.now()));}catch{/* 另有定期复核 */}
  }
  if(!session)return <main className="account-loading">{error?<><p role="alert">{error}</p><button onClick={()=>location.reload()}>重新加载</button></>:"正在进入 Globex…"}</main>;
  if(!session.enabled||(session.account&&mode!=="password"))return <>
    {error&&<div role="alert" className="account-error">{error}</div>}
    {children(session)}
  </>;
  const register=mode==="register",change=mode==="password";
  return <main className="account-page">
    <LanguageMenu onDeviceSave={()=>{pickedBeforeLogin.current=true;}}/>
    <section className="account-intro">
      <div className="account-brand"><img src="/assets/globex.svg" alt=""/>Globex</div>
      <h1>{preferences().locale==="zh-CN"?<>从一句话开始，<br/>找到适合你的好物。</>:"从一句话开始，找到适合你的好物。"}</h1>
      <p>一起挑选、比较，记住每次选购的偏好。</p>
      <img className="account-art" src="/assets/shopper.svg" alt=""/>
    </section>
    <form key={mode} onSubmit={async e=>{
      e.preventDefault();
      if(changing.current)return;
      const fields=new FormData(e.currentTarget);
      const password=String(fields.get("password"));
      if((register||change)&&fields.get("confirm")!==password){fail("两次输入的密码不一致。");return;}
      changing.current=true;wait(true);fail("");
      try{
        const result=await accountRequest(mode,change
          ?{current:previousPassword.current||String(fields.get("current")),password}
          :{name:String(fields.get("name")).trim(),password});
        previousPassword.current=result.account?.reset?password:"";
        accept(result);notify();
        if(pickedBeforeLogin.current&&result.account&&!result.account.reset){
          pickedBeforeLogin.current=false;
          try{await accountRequest("preferences",preferences());}
          catch{if(activeAccount()?.binding===result.account.binding)fail("偏好未同步，请重试");}
        }
      }catch(err){fail(err instanceof Error?err.message:"请稍后重试。");}
      finally{changing.current=false;wait(false);}
    }}>
      <h2>{change?"设置新密码":register?"创建买家账号":"欢迎回来"}</h2>
      <p>{change?(session.account?.reset?"首次登录，请先更换初始密码。":"修改后，其他设备需要重新登录。"):register?"创建自己的选购空间，收藏和偏好随账号保存。":"登录你的 Globex 账号"}</p>
      {!change&&<label>账号<input name="name" autoComplete="username" placeholder={register?"3–32 位字母、数字或 . _ -":"请输入账号"} required maxLength={32}/></label>}
      {change&&!previousPassword.current&&<label>当前密码<input type="password" name="current" autoComplete="current-password" required/></label>}
      <label>{change?"新密码":"密码"}<input name="password" type="password" required minLength={mode==="login"?1:10} maxLength={128}
        placeholder={mode==="login"?"请输入密码":"至少 10 个字符"} autoComplete={mode==="login"?"current-password":"new-password"}/></label>
      {(register||change)&&<label>确认密码<input type="password" name="confirm" required maxLength={128} autoComplete="new-password" placeholder="再次输入密码"/></label>}
      {error&&<p role="alert">{error}</p>}
      <button className="account-submit" disabled={busy}>{busy?"请稍候…":register?"注册并登录":change?"保存并继续":"登录"}</button>
      <button className="account-switch" type="button" disabled={busy} onClick={()=>{
        if(change&&session.account?.reset){window.dispatchEvent(new Event("globex:logout"));return;}
        fail("");select(register?"login":"register");
      }}>{change?(session.account?.reset?"退出登录":"取消修改"):register?"已有账号？去登录":"没有账号？免费注册"}</button>
    </form>
  </main>;
}
