import {useRef,useState} from "react";
import {createPortal} from "react-dom";
import {activeAccount,accountRequest} from "./lib/account";
import {applyPreferences,loadLocale,currencies,destinations,languages,ui,usePreferences,type Locale} from "./lib/i18n";
import "./languages.css";

export default function LanguageMenu({onDeviceSave}:{onDeviceSave?:()=>void}={}){
  const current=usePreferences();
  const dialog=useRef<HTMLDialogElement>(null);
  const [draft,edit]=useState(current);
  const [busy,wait]=useState(false);
  const [error,fail]=useState(false);
  async function save(){
    if(busy)return;
    const user=activeAccount();
    fail(false); wait(true);
    try{
      await loadLocale(draft.locale);
      if(user?.binding!==activeAccount()?.binding)return;
      if(user&&!user.reset){
        const result=await accountRequest("preferences",draft);
        if(activeAccount()?.binding!==user.binding)return;
        if(!result.account?.preferences)throw new Error();
      }
      await applyPreferences(draft,!user||user.reset);
      if(!user||user.reset)onDeviceSave?.();
      dialog.current?.close();
    }catch{fail(true);}finally{wait(false);}
  }
  return <>
    <button type="button" className="gx-language" aria-haspopup="dialog" aria-label={ui("语言与地区")}
      onClick={()=>{edit(current);fail(false);dialog.current?.showModal();}}>
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true">
        <circle cx="12" cy="12" r="9.5"/><ellipse cx="12" cy="12" rx="4.3" ry="9.5"/><path d="M2.5 12h19"/>
      </svg>
      <span>{languages[current.locale]}</span>
    </button>
    {typeof document!=="undefined"&&createPortal(<dialog className="gx-settings" ref={dialog} aria-labelledby="gx-title" onCancel={e=>{if(busy)e.preventDefault();}}>
      <h2 id="gx-title">{ui("语言与地区")}</h2>
      <fieldset disabled={busy}>
        <legend>{ui("界面语言")}</legend>
        <div className="gx-options">
          {(Object.keys(languages) as Locale[]).map(code=><button type="button" key={code} lang={code}
            aria-pressed={draft.locale===code} onClick={()=>edit({...draft,locale:code})}>{languages[code]}</button>)}
        </div>
        <div className="gx-regions">
          <label>{ui("默认币种")}<select value={draft.currency} onChange={e=>edit({...draft,currency:e.target.value})}>
            {currencies.map(code=><option key={code} value={code}>{code}</option>)}</select></label>
          <label>{ui("默认配送地区")}<select value={draft.shipTo} onChange={e=>edit({...draft,shipTo:e.target.value})}>
            {Object.entries(destinations).map(([code,name])=><option key={code} value={code}>{ui(name)}</option>)}</select></label>
        </div>
        <p>{ui("新会话使用以下默认值，已有报价和订单保持原样。")}</p>
        {error&&<p role="alert">{ui("设置保存失败，请重试。")}</p>}
        <footer><button type="button" onClick={()=>dialog.current?.close()}>{ui("取消")}</button>
          <button type="button" className="gx-save" onClick={()=>void save()}>{ui(busy?"请稍候…":"保存设置")}</button></footer>
      </fieldset>
    </dialog>,document.body)}
  </>;
}
