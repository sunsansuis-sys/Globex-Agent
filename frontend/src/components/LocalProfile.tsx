import {ui} from "../lib/i18n";
import { useRef, useState } from "react";
import { createPortal } from "react-dom";
import Icon from "./Icon";
import Modal from "./Modal";

type Profile = { name: string; caption: string };
const defaults: Profile = { name: "我的工作台", caption: "发现好物，认真生活" };

export default function LocalProfile({ buyerId }: { buyerId: string }) {
  const storageKey = `globex.display-profile:${buyerId}`;
  const [profile, setProfile] = useState<Profile>(() => {
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey) || "null");
      return { name: typeof saved?.name === "string" && saved.name.trim() ? saved.name.slice(0, 24) : defaults.name,
        caption: typeof saved?.caption === "string" ? saved.caption.slice(0, 48) : defaults.caption };
    } catch { return defaults; }
  });
  const displayName=profile.name===defaults.name?ui(defaults.name):profile.name;
  const displayCaption=profile.caption===defaults.caption?ui(defaults.caption):profile.caption;
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState(profile);
  const [error, setError] = useState("");
  const nameRef = useRef<HTMLInputElement>(null);
  return <>
    <button type="button" className="profile profile-edit" aria-label="编辑显示资料" title="修改昵称和签名"
      onClick={() => { setDraft(profile); setError(""); setOpen(true); }}>
      <span className="avatar">{Array.from(displayName)[0]}</span>
      <span className="profile-copy"><span className="profile-name">{displayName}</span><span className="profile-caption">{displayCaption || ui("点击编辑显示资料")}</span></span>
      <Icon name="edit" />
    </button>
    {open && createPortal(<Modal title="编辑显示资料" onClose={() => setOpen(false)} initialFocusRef={nameRef}>
      <form className="profile-form" onSubmit={event => {
        event.preventDefault();
        const next = { name: draft.name.trim(), caption: draft.caption.trim() };
        if (!next.name) { setError("请填写昵称。"); return; }
        try {
          // 仅保存本机显示资料，绝不修改请求使用的买家身份。
          localStorage.setItem(storageKey, JSON.stringify(next));
          setProfile(next); setOpen(false);
        } catch { setError("浏览器无法保存资料，请允许本站使用本地存储后重试。"); }
      }}>
        <span className="section-kicker">YOUR SPACE</span><h2>让工作台更像你</h2>
        <p>修改左下角的昵称与签名，头像会使用昵称首字。</p>
        <label>显示昵称<input ref={nameRef} value={draft.name} maxLength={24} required onChange={e => setDraft({ ...draft, name: e.target.value })} /></label>
        <label>个性签名<input value={draft.caption} maxLength={48} placeholder="写一句喜欢的话" onChange={e => setDraft({ ...draft, caption: e.target.value })} /></label>
        <div className="profile-identity">当前买家 ID：<code>{buyerId}</code><small>订单和历史仍属于这个 ID。显示资料仅保存在当前浏览器，不会修改账户身份。</small></div>
        {error && <p role="alert" className="workspace-error">{error}</p>}
        <div className="profile-form-actions"><button type="button" onClick={() => setOpen(false)}>取消</button><button type="submit" className="primary-action">保存资料</button></div>
      </form>
    </Modal>, document.body)}
  </>;
}
