// @vitest-environment jsdom
import {expect,it,vi} from "vitest";
import {act} from "react";
import {createRoot} from "react-dom/client";
import {renderToStaticMarkup} from "react-dom/server";
import {readProducts} from "../src/lib/commerceClient";
import {readSearchNotes} from "../src/lib/recommendation";
import {RecommendationEvidence,PendingEvidence} from "../src/components/RecommendationEvidence";
import ProductCards from "../src/components/ProductCards";

const quote_id="b".repeat(64);
const matched=[{field:"pricing.spec",label:"销售规格",value:"M"},
  {field:"pricing.unit_major",label:"单价",value:"89.00 CNY"},
  {field:"skus[P1234-S1].stock",label:"目录库存",value:"3"}];
const rec={eligibility:"eligible",offer_id:quote_id,rank_version:"v1",observed_at:"2026-12-21T05:00:00Z",
  task_revision:2,matched,tradeoffs:[{field:"pricing.price_scope",label:"预算口径",value:"单价未含运税"}],
  unknown:[],components:{relevance:{input:0.4,points:7,weight:7},
    preference:{input:null,points:0,weight:2},price:{input:89,points:0.4,weight:1}},total:7.4};
const product={product_id:"P1234",title:"示例上衣",brand:"A",category:"服装",origin_country:"CN",
  currency:"CNY",price_major:89,score:1,highlights:[],default_sku_id:"P1234-S1",
  skus:[{sku_id:"P1234-S1",spec:"M",stock:3,price_major:89,currency:"CNY"}],
  pricing:{quote_id,product_id:"P1234",sku_id:"P1234-S1",spec:"M",quantity:1,ship_to:null,
    currency:"CNY",source_currency:"CNY",source_unit_minor:8900,unit_major:89,subtotal_major:89,
    price_scope:"unit",price_max_major:null,within_budget:null},recommendation:rec};

it("推荐理由随报价恢复，解释分项不显示为购买概率",()=>{
  const cards=readProducts(JSON.parse(JSON.stringify(readProducts([product]))));
  const host=document.createElement("div");
  const root=createRoot(host);
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT",true);
  act(()=>root.render(<ProductCards products={cards} favoriteIds={new Set()} comparedIds={new Set()}
    onCompare={vi.fn()} onDetail={vi.fn()} onFavorite={vi.fn()}/>));
  const html=host.textContent;
  act(()=>root.unmount());
  vi.unstubAllGlobals();
  for (const s of ["销售规格","推荐依据","89.00 CNY","未计分","7.40 / 10","单价未含运税","pricing.spec"]) expect(html).toContain(s);
  expect(html).not.toContain("74%");
  expect(renderToStaticMarkup(<RecommendationEvidence product={{...cards[0],default_sku_id:"P1234-S2"}}/>)).toBe("");
});
it.each([{eligibility:"pending"},{observed_at:"no"},{offer_id:"wrong"},{task_revision:-2},
  {matched:[{...matched[0],value:"XL"}]},{matched:[{...matched[1],value:"0.01 CNY"}]},
  {matched:[{...matched[2],value:"200"}]}])("无效依据隐藏，保留目录商品 %j",patch=>{
  const [card]=readProducts([{...product,recommendation:{...rec,...patch}}]);
  expect(card.product_id).toBe("P1234");
  expect(card.recommendation).toBeUndefined();
});
it("分数复算不一致时，保留事实但隐藏得分",()=>{
  const [card]=readProducts([{...product,recommendation:{...rec,total:8}}]);
  expect(card.recommendation?.total).toBeUndefined();
  expect(card.recommendation?.matched.length).toBe(3);
});
it("同等相关候选的价格权重按候选规模变化，不能固定满分",()=>{
  const components={...rec.components,price:{input:89,points:0.1,weight:0.125}};
  const [card]=readProducts([{...product,recommendation:{...rec,components,total:7.1}}]);
  expect(card.recommendation?.maximum).toBe(9.125);
  expect(card.recommendation?.total).toBe(7.1);
});
it("六位取整的价格分和已核实功能可在会话恢复后复算",()=>{
  const components={...rec.components,price:{input:89,points:0.269231,weight:3.5/13}};
  const evidence={source:"catalog_snapshot",stock_source:"inventory_snapshot",product_id:product.product_id,
    sku_id:product.default_sku_id,platform:"demo",listing:"id",catalog_date:null,checked:["stock"],
    weight_conflict:false,mapping:"catalog",basis:"type",verified_requirements:["长袖"]};
  const facts=[...matched,{field:"evidence.verified_requirements",label:"功能或参数",value:"长袖"}];
  const [card]=readProducts(readProducts([{...product,source_platform:"demo",evidence,
    recommendation:{...rec,matched:facts,components,total:7.269231}}]));
  expect(card.recommendation?.total).toBe(7.269231);
  expect(card.evidence?.verified_requirements).toEqual(["长袖"]);
});
it("未知字段不构成购买依据，待核实区不提供交易操作",()=>{
  const row={product_id:"P1234",title:"示例",recommendation:{eligibility:"pending",
    unknown:[{field:"material_tags",label:"材质",value:"待核实"}]}};
  const notes=readSearchNotes({pending:[null,row,{...row,recommendation:rec}],relaxations:["确认后重查",4]})!;
  expect(notes.pending.length).toBe(1);
  const html=renderToStaticMarkup(<PendingEvidence notes={notes} onReview={vi.fn()}/>);
  expect(html).toContain("材质");
  expect(html).toContain("确认后重查");
  expect(html).not.toContain("加入比较");
  expect(readSearchNotes({pending:[{...row,recommendation:{eligibility:"pending",unknown:[{field:"unknown",label:"x",value:"x"}]}}]})).toBeUndefined();
});
