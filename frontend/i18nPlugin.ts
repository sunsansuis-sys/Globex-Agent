import ts from "typescript";
import type {Plugin} from "vite";

// 只在 JSX 展示边界查词，不改业务常量、表单值、事件参数或发送给模型的文本。
export function localizeJsx(): Plugin {
  return {
    name:"globex-localize-jsx", enforce:"pre",
    transform(code,id) {
      if(!/\/src\/.*\.tsx$/.test(id)||id.endsWith("/Markdown.tsx") || id.endsWith("/LanguageMenu.tsx"))return;
      const tree=ts.createSourceFile(id,code,ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX);
      const edits:[number,number,string][]=[];
      const attributes=new Set(["aria-label","title","placeholder","alt","aria-description"]);
      const visit=(node:ts.Node)=>{
        if(ts.isJsxText(node)&&/[\u3400-\u9fff]/.test(node.text)){
          const value=node.text.trim();
          const start=node.pos+node.text.indexOf(value);
          edits.push([start,start+value.length,"{__gxLabel("+JSON.stringify(value)+")}"]);
        }
        if(ts.isJsxAttribute(node)&&attributes.has(node.name.getText(tree))&&node.initializer&&
           ts.isStringLiteral(node.initializer)&&/[\u3400-\u9fff]/.test(node.initializer.text)){
          edits.push([node.initializer.getStart(tree),node.initializer.end,"{__gxLabel("+node.initializer.getText(tree)+")}"]);
        }
        if(ts.isJsxExpression(node)&&node.expression&&!node.dotDotDotToken){
          const parent=node.parent;
          const attr=ts.isJsxAttribute(parent)&&attributes.has(parent.name.getText(tree));
          const tag=ts.isJsxElement(parent)?parent.openingElement.tagName.getText(tree):"";
          if(attr||ts.isJsxFragment(parent)||(/^[a-z]/.test(tag)&&!["code","pre","textarea","script","style"].includes(tag))){
            const expr=node.expression, text=expr.getText(tree);
            // 不把用户内容、历史标题、账号、证据或模型回答作为界面词条。
            const product=!text.startsWith("[product.title,")&&/\b(?:product|sku|item|line|p|primary)\??\.(?:title|spec|brand|category|description|highlights|skus|group_label)\b/.test(text)
              && /\/(?:Product\w+|MyOrders|FavoritesList)\.tsx$/.test(id);
            const protectedData=tag==="dd"&&id.endsWith("/AiReview.tsx")||/\b(?:content|displayName|displayCaption|markdown|query|input|message|messages|displayShoppingMessage|account|history|buyer|shipping_address|observation|hypothesis|improvement|retest|quote|username|title|name)\b/.test(text);
            if(!ts.isArrowFunction(expr)&&!ts.isJsxElement(expr)&&!ts.isJsxSelfClosingElement(expr)&&
              (product||!protectedData||ts.isConditionalExpression(expr)&&!text.includes(".content")&&!text.includes("history"))){
              edits.push([expr.getStart(tree),expr.getStart(tree),product?"__gxProduct(":"__gxLabel("],[expr.end,expr.end,")"]);
            }
          }
        }
        ts.forEachChild(node,visit);
      };
      visit(tree);
      if(!edits.length)return;
      for(const [a,b,s] of edits.sort((a,b)=>b[0]-a[0]))code=code.slice(0,a)+s+code.slice(b);
      return {code:'import {ui as __gxLabel, productText as __gxProduct} from "/src/lib/i18n";\n'+code,map:null};
    }
  };
}
