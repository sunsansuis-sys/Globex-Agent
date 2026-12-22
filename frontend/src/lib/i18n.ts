import {useSyncExternalStore} from "react";
import terms from "../locales/products.json";

export const languages={"zh-CN":"简体中文","zh-TW":"繁體中文",en:"English",ja:"日本語",ko:"한국어",es:"Español",fr:"Français",de:"Deutsch"};
export type Locale=keyof typeof languages;
export const currencies=["CNY","USD","EUR","GBP","JPY","HKD","AUD","CAD","SGD"];
export const destinations={"":"未指定",CN:"中国",US:"美国",JP:"日本",SG:"新加坡",EU:"欧盟"};
export type Preferences={locale:Locale;currency:string;shipTo:string};
const base:Preferences={locale:"zh-CN",currency:"CNY",shipTo:""};
const deviceKey="globex.preferences.v1";
const codes=Object.keys(languages) as Locale[];
const subscribers=new Set<()=>void>();
let selected=base;
let labels:Record<string,string>={};
let generation=0;
// 按语言加载本地词典，模块由浏览器缓存。语言切换不请求翻译服务。
export async function loadLocale(locale:Locale):Promise<Record<string,string>>{
  if(locale==="zh-CN")return {};
  if(!codes.includes(locale))throw new Error("无效语言");
  return (await import(`../locales/${locale}.json`)).default;
}
export function browserLocale(list:readonly string[]):Locale {
  for(const tag of list){
    const [lang]=tag.toLowerCase().split("-");
    if(lang==="zh")return /-(tw|mo|hk|hant)\b/i.test(tag)?"zh-TW":"zh-CN";
    if(codes.includes(lang as Locale))return lang as Locale;
  }
  return "en";
}
function valid(p?:Preferences|null):p is Preferences{
  return !!p&&codes.includes(p.locale)&&currencies.includes(p.currency)&&Object.prototype.hasOwnProperty.call(destinations,p.shipTo);
}
export function initLanguage(){
  let saved:Preferences|undefined;
  try{saved=JSON.parse(localStorage.getItem(deviceKey)||"null");}catch{/* 存储可能不可用 */}
  return applyPreferences(valid(saved)?saved:{...base,locale:browserLocale(navigator.languages?.length?navigator.languages:[navigator.language])});
}
export async function applyPreferences(next:Preferences,remember=false){
  if(!valid(next))return;
  const request=++generation;
  const dictionary=await loadLocale(next.locale);
  if(request!==generation)return;
  selected=next;
  labels=dictionary;
  document.documentElement.lang=next.locale;
  document.title="Globex · "+ui("AI 选购助手");
  if(remember){
    try{localStorage.setItem(deviceKey,JSON.stringify(next));}catch{/* 仅本次使用 */}
  }
  subscribers.forEach(fn=>fn());
}
export const preferences=()=>selected;
function subscribe(fn:()=>void){
  subscribers.add(fn);
  return ()=>{subscribers.delete(fn);};
}
export const usePreferences=()=>useSyncExternalStore(subscribe,preferences);
export function requestPreferences(){
  const {locale,currency,shipTo}=selected;
  return {locale,currency,...(shipTo?{shipTo}:{})};
}
function translate(text:string){
  const key=text.trim();
  const entry=labels[key];
  return entry ? text.replace(key,()=>entry) : text;
}
export function ui<T>(value:T):T {
  if(selected.locale==="zh-CN"||typeof value!=="string"||!/[\u3400-\u9fff]/.test(value))return value;
  const exact=translate(value);
  if(exact!==value)return exact as T;
  return value.replace(/[\u3400-\u9fff]+/g,word=>translate(word)) as T;
}

const cache=new Map<string,string>();
const vocabulary=new RegExp(terms.sort((a,b)=>b.length-a.length)
  .map(s=>s.replace(/[.*+?^$()|[\]\\{}]/g,"\\$&")).join("|"),"g");
// 目录译名只在展示时生成。保留商品标识、原文、报价、交易参数，未识别的词照原样显示。
export function productText<T>(value:T):T{
  if(selected.locale==="zh-CN"||typeof value!=="string"||!value)return value;
  const id=selected.locale+"\n"+value;
  const hit=cache.get(id);
  if(hit)return hit as T;
  const output=Object.prototype.hasOwnProperty.call(labels,value)?labels[value]:value.replace(vocabulary,word=>translate(word));
  if(cache.size>=512)cache.clear();
  cache.set(id,output);
  return output as T;
}
