/** 全程在浏览器计算。原图、文件名、像素和描述向量均不进入请求。 */
import type { MediaManifest } from "../components/CatalogMedia";

const SIDE = 96, GRID = 16;
const unsupported = "请选择 6 MB 以内的 PNG 或 JPEG 静态图片";
type Feature = { color: string; shape: string; ratio: number; cells: number[] };
type Reference = { key: string; feature: Feature };
export type Observation = { color: string; shape: string; asset?: string; version?: string };

export function dimensions(bytes: Uint8Array) {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.length);
  let w = 0, h = 0;
  if (bytes.length >= 33 && view.getUint32(0) === 0x89504e47 && view.getUint32(4) === 0x0d0a1a0a &&
      view.getUint32(8) === 13 && view.getUint32(12) === 0x49484452) {
    w = view.getUint32(16); h = view.getUint32(20);
    for (let pos = 8; pos+12 <= bytes.length; pos += view.getUint32(pos)+12) {
      const type = view.getUint32(pos+4);
      if (type === 0x6163544c) throw new Error(unsupported);
      if (type === 0x49444154) break;
    }
  } else if (bytes.length > 12 && view.getUint16(0) === 0xffd8) {
    let pos = 2;
    while (pos+9 <= bytes.length && bytes[pos] === 255) {
      while (bytes[pos] === 255) pos++;
      const marker = bytes[pos++];
      if (pos+7 > bytes.length || marker === 0xda || marker === 0xd9) break;
      const length = view.getUint16(pos);
      if (length < 2 || pos + length > bytes.length) break;
      if ([0xc0,0xc1,0xc2].includes(marker)) {
        h=view.getUint16(pos+3); w=view.getUint16(pos+5); break;
      }
      pos += length;
    }
  }
  if (!w || !h) throw new Error(unsupported);
  if (Math.min(w,h)<32 || Math.max(w,h)>8192 || w*h>16000000) throw new Error("图片尺寸不合适，请选用 32 像素以上、1600 万像素以内的图片");
  return [w,h];
}

function tone(r:number,g:number,b:number) {
  const hi=Math.max(r,g,b), lo=Math.min(r,g,b), c=hi-lo;
  if (hi<55) return "黑色";
  if (c<23) return hi>210 ? "白色" : "灰色";
  const hue=((hi===r ? (g-b)/c : hi===g ? 2+(b-r)/c : 4+(r-g)/c)*60+360)%360;
  if (hue<16 || hue>=340) return "红色";
  if (hue<48) return hi<165 ? "棕色" : "橙色";
  if (hue<72) return "黄色";
  if (hue<164) return "绿色";
  if (hue<195) return "青色";
  if (hue<256) return "蓝色";
  return "紫色";
}

// 用边界背景估计前景，去掉少量孤立噪点。保留前景轮廓、分块颜色和宽高比。
export function describe(data: Uint8ClampedArray, aspect = 1): Feature | null {
  if (data.length!==SIDE*SIDE*4) return null;
  const bg=[0,0,0], mask=new Uint8Array(SIDE*SIDE);
  const xs:number[]=[], ys:number[]=[], palette=new Map<string,number>();
  let count=0;
  for(let y=0;y<SIDE;y++) for(let x=0;x<SIDE;x++) {
    if(Math.min(x,y,SIDE-1-x,SIDE-1-y)>=3) continue;
    count++;
    for(let c=0;c<3;c++) bg[c]+=data[(y*SIDE+x)*4+c];
  }
  for(let c=0;c<3;c++) bg[c]/=count;
  for(let y=0;y<SIDE;y++) for(let x=0;x<SIDE;x++) {
    const i=y*SIDE+x, r=data[i*4],g=data[i*4+1],b=data[i*4+2];
    if (Math.hypot(r-bg[0],g-bg[1],b-bg[2])<46) continue;
    mask[i]=1;xs.push(x);ys.push(y);
    const name=tone(r,g,b);palette.set(name,(palette.get(name)||0)+1);
  }
  if(xs.length<120 || xs.length>0.94*SIDE*SIDE) return null;
  function bounds(a:number[]){
    a.sort((x,y)=>x-y);
    const trim=Math.floor(a.length*.015);
    return [a[trim],a[a.length-1-trim]+1-a[trim]];
  }
  const [left,w]=bounds(xs),[top,h]=bounds(ys), ratio=w*aspect/h;
  const cells:number[]=[];
  for(let y=0;y<GRID;y++) for(let x=0;x<GRID;x++){
    const sums=[0,0,0,0];
    for(let dy=0;dy<4;dy++) for(let dx=0;dx<4;dx++){
      const px=left+Math.floor((x+(dx+.5)/4)*w/GRID),py=top+Math.floor((y+(dy+.5)/4)*h/GRID);
      const i=py*SIDE+px;
      if(!mask[i]) continue;
      sums[0]++;
      for(let c=0;c<3;c++) sums[c+1]+=data[i*4+c]/255;
    }
    for(const sum of sums) cells.push(sum/16);
  }
  const [color,area]=[...palette].sort((a,b)=>b[1]-a[1])[0];
  return {cells,ratio,color:area/xs.length>=.3?color:"多色",shape:ratio>1.2?"横向":ratio<.83?"纵向":"近方形"};
}

export function match(feature: Feature, refs: Reference[]) {
  const ranks=refs.map(({key,feature:ref})=>{
    // 前置摄像头和部分平台会镜像展示。按同一参考取两个方向中的较小距离。
    let direct=0,mirrored=0;
    for(let i=0;i<feature.cells.length;i++){
      const x=Math.floor(i/4)%GRID, flip=i+4*(GRID-1-2*x);
      const weight=i%4===0 ? .4 : .2;
      direct+=Math.abs(ref.cells[i]-feature.cells[i])*weight;
      mirrored+=Math.abs(ref.cells[flip]-feature.cells[i])*weight;
    }
    return {key,distance:Math.min(direct,mirrored)/(GRID*GRID)+.12*Math.abs(Math.log(feature.ratio/ref.ratio))};
  }).sort((a,b)=>a.distance-b.distance);
  if(ranks.length<2 || ranks[0].distance>.105 || ranks[1].distance-ranks[0].distance<.03) return undefined;
  return ranks[0].key;
}

function pixels(bitmap:ImageBitmap, cell?:number, degrees=0) {
  const canvas=document.createElement("canvas");
  canvas.width=canvas.height=SIDE;
  const ctx=canvas.getContext("2d",{willReadFrequently:true});
  if(!ctx) throw new Error("当前浏览器无法分析图片");
  const scale=cell===undefined?1:4,w=bitmap.width/scale,h=bitmap.height/scale;
  ctx.fillStyle="#fff";ctx.fillRect(0,0,SIDE,SIDE);
  ctx.imageSmoothingQuality="high";
  if(degrees) {
    // 在等比坐标系中校正轻微倾斜，预留边缘以免旋转截掉主体。
    const size=SIDE*.79/Math.max(w,h);
    ctx.translate(SIDE/2,SIDE/2);ctx.scale(size,size);ctx.rotate(degrees*Math.PI/180);
    ctx.drawImage(bitmap,-w/2,-h/2,w,h);
    return describe(ctx.getImageData(0,0,SIDE,SIDE).data,1);
  }
  ctx.drawImage(bitmap,((cell??0)%4)*w,Math.floor((cell??0)/4)*h,w,h,0,0,SIDE,SIDE);
  return describe(ctx.getImageData(0,0,SIDE,SIDE).data,w/h);
}

const indexes=new WeakMap<MediaManifest,Promise<Reference[]>>();
export async function references(media:MediaManifest) {
  const cached=indexes.get(media);
  if(cached) return cached;
  const pending=(async()=>{
    const entries=Object.entries(media.assets);
    const refs:Reference[]=[];
    for(const url of new Set(entries.map(([,a])=>a.url))) {
      if(!/^\/products\/[a-zA-Z0-9_-]+\.png$/.test(url)) continue;
      const response=await fetch(url,{credentials:"omit",redirect:"error"});
      if(!response.ok) throw new Error("本地示意图库不可用");
      const bitmap=await createImageBitmap(await response.blob());
      try {
        for(const [key,a] of entries) if(a.url===url) {
          const feature=pixels(bitmap,a.cell);
          if(feature) refs.push({key,feature});
        }
      } finally { bitmap.close(); }
    }
    return refs;
  })();
  indexes.set(media,pending);
  try {return await pending} catch(err){ indexes.delete(media); throw err; }
}

export async function observe(file:File, media:MediaManifest):Promise<Observation>{
  if(file.size>6*1024*1024 || !["image/png","image/jpeg"].includes(file.type)) throw new Error(unsupported);
  dimensions(new Uint8Array(await file.arrayBuffer()));
  const bitmap=await createImageBitmap(file);
  try {
    const feature=pixels(bitmap);
    if(!feature) throw new Error("没有检测到清晰主体，请换图或使用文字");
    const refs=await references(media);
    let asset=match(feature,refs);
    if(!asset) {
      // 只在初次弃权后尝试校正。至少两个角度命中且无冲突才采用，不放宽距离门槛。
      const votes:string[]=[];
      for(const angle of [-15,-10,-5,5,10,15]){
        const adjusted=pixels(bitmap,undefined,angle);
        const key=adjusted && match(adjusted,refs);
        if(key) votes.push(key);
      }
      if(votes.length>=2 && new Set(votes).size===1) asset=votes[0];
    }
    return {color:feature.color,shape:feature.shape,asset,version:media.version};
  } finally { bitmap.close(); }
}
