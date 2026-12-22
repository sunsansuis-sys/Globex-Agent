// @vitest-environment jsdom
import {act} from "react";
import {createRoot} from "react-dom/client";
import {afterEach,expect,it,vi} from "vitest";
import LanguageMenu from "../src/LanguageMenu";
import {setAccount} from "../src/lib/account";
import {applyPreferences,browserLocale,initLanguage,languages,loadLocale,preferences,productText,requestPreferences,ui,usePreferences,type Locale} from "../src/lib/i18n";
import {CommerceClient} from "../src/lib/commerceClient";
import AiReview from "../src/AiReview";
import AccountGate from "../src/AccountGate";


afterEach(async()=>{
  setAccount(null);
  localStorage.clear();
  await applyPreferences({locale:"zh-CN",shipTo:"",currency:"CNY"});
  vi.unstubAllGlobals();
});
it("语言与地区独立，未识别商品原文及型号保持不变",async()=>{
  expect(browserLocale(["zh-Hant-HK"])).toBe("zh-TW");
  expect(browserLocale(["it","de-AT"])).toBe("de");
  expect(browserLocale(["it"])).toBe("en");
  for(const locale of Object.keys(languages) as Locale[]){
    await applyPreferences({locale,shipTo:"JP",currency:"EUR"});
    expect(requestPreferences()).toEqual({locale,shipTo:"JP",currency:"EUR"});
    expect(productText("【模拟】云帆 连帽卫衣 灰色 M码 YF110")).toContain("YF110");
    expect(productText("Unknown 12 P820010-S1")).toBe("Unknown 12 P820010-S1");
    if(locale!=="zh-CN")expect(ui("欢迎回来")).not.toBe("欢迎回来");
  }
  const keys=Object.keys(await loadLocale("en")).sort();
  for(const locale of Object.keys(languages) as Locale[]){
    if(locale==="zh-CN")continue;
    const dict=await loadLocale(locale);
    expect(Object.keys(dict).sort()).toEqual(keys);
    expect(Object.values(dict).every(x=>x.length>0)).toBe(true);
  }
});
it("真实登录组件、语言按钮、草稿保留和审查请求按新语言同步",async()=>{
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT",true);
  Object.assign(HTMLDialogElement.prototype,{showModal(){this.open=true;},close(){this.open=false;}});
  let account:any=null;
  const posts:any[]=[];
  vi.stubGlobal("fetch",async (url:string,init:RequestInit)=>{
    if(init.method==="POST")posts.push(JSON.parse(String(init.body)));
    if(String(url).includes("ai-review"))return Response.json({items:[],model:"test",remaining:0});
    if(String(url).endsWith("preferences"))account.preferences=posts.at(-1);
    return Response.json({enabled:true,account});
  });
  const root=createRoot(document.body.appendChild(document.createElement("div")));
  const click=async(selector:string)=>act(async()=>document.querySelector<HTMLButtonElement>(selector)!.click());
  function Screen(){
    usePreferences();
    return <><LanguageMenu/><textarea/><AiReview refresh={0}/></>;
  }
  try{
    await applyPreferences({locale:"en",currency:"USD",shipTo:"CN"});
    await act(async()=>root.render(<AccountGate>{()=>null}</AccountGate>));
    expect(document.querySelector("h2")?.textContent).toBe("Welcome back");
    expect(document.querySelector("input")?.placeholder).not.toMatch(/[一-鿿]/);
    account={name:"trial",buyer:"trial",binding:"synthetic"};
    setAccount(account);
    await act(async()=>root.render(<Screen/>));
    const input=document.querySelector("textarea")!;
    input.value="购物 123";
    await click(".gx-language");
    await click('button[lang="ja"]');
    await click(".gx-save");
    expect(input).toBe(document.querySelector("textarea"));
    expect(input.value).toBe("购物 123");
    expect(document.documentElement.lang).toBe("ja");
    expect(posts[0]).toEqual({locale:"ja",currency:"USD",shipTo:"CN"});
    expect(productText("连帽卫衣 灰色 M码")).toContain("パーカー");
    await click(".ai-controls .rs-primary");
    await click(".ai-consent .rs-primary");
    expect(posts[1]).toMatchObject({mode:"next",locale:"ja"});
    expect(account.preferences.locale).toBe("ja");
    expect(localStorage.getItem("globex.preferences.v1")).toBeNull();
    setAccount(null);
    await click(".gx-language");
    await click('button[lang="fr"]');
    await click(".gx-save");
    await act(async()=>{await initLanguage();});
    expect(preferences().locale).toBe("fr");
  }finally{act(()=>root.unmount());}
});

it("同一会话切换，官方 SDK 保留原提问并更新语言，无自动提交",async()=>{
  const sent:any[]=[];
  const client=new CommerceClient({url:"/run", fetch:async(_,init)=>{
    const body=JSON.parse(String(init.body));
    sent.push(body);
    const events=["RUN_STARTED","RUN_FINISHED"].map(type=>({type,threadId:body.threadId,runId:body.runId}));
    return new Response(events.map(x=>"data: "+JSON.stringify(x)+"\n\n").join(""),{headers:{"Content-Type":"text/event-stream"}});
  }});
  await applyPreferences({locale:"es",currency:"USD",shipTo:"CN"});
  await client.submit("Busco una sudadera");
  await applyPreferences({locale:"fr",currency:"USD",shipTo:"CN"});
  expect(sent).toHaveLength(1);
  await client.submit("Vérifiez le prix");
  expect(sent[1].threadId).toBe(sent[0].threadId);
  expect(sent[0].forwardedProps).toMatchObject({locale:"es",currency:"USD",shipTo:"CN"});
  expect(sent[1].forwardedProps).toMatchObject({locale:"fr",currency:"USD",shipTo:"CN"});
  expect(sent[0].messages.at(-1).content).toBe("Busco una sudadera");
  expect(sent[1].messages.at(-1).content).toBe("Vérifiez le prix");
});
