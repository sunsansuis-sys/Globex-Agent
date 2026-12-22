import {languages,type Locale} from "./i18n";

// 顺序与 languages 一致，所有界面文本在此统一维护。
const labels={
  plan:"组合清单|組合清單|Bundle|まとめ買い|묶음 목록|Conjunto|Sélection|Paket",
  add:"加入组合|加入組合|Add to bundle|まとめ買いに追加|묶음에 추가|Añadir al conjunto|Ajouter à la sélection|Zum Paket hinzufügen",
  close:"关闭|關閉|Close|閉じる|닫기|Cerrar|Fermer|Schließen",
  budget:"预算|預算|Budget|予算|예산|Presupuesto|Budget|Budget",
  region:"配送至|配送至|Ship to|配送先|배송지|Destino|Livraison|Ziel",
  newItem:"新增分项|新增分項|New item|新しい項目|새 항목|Nuevo artículo|Nouvel article|Neue Position",
  alternate:"作为备选|作為備選|Add alternative|候補に追加|후보 추가|Añadir alternativa|Ajouter une option|Alternative hinzufügen",
  purpose:"用途|用途|Purpose|用途|용도|Uso|Usage|Zweck",
  quantity:"数量|數量|Quantity|数量|수량|Cantidad|Quantité|Menge",
  required:"必需|必需|Required|必須|필수|Obligatorio|Requis|Pflicht",
  owned:"已拥有|已擁有|Already owned|所持済み|보유 중|Ya lo tengo|Déjà acquis|Vorhanden",
  prefer:"优先考虑|優先考慮|Prioritize|優先する|우선 고려|Priorizar|Privilégier|Bevorzugen",
  keep:"必须保留|必須保留|Must keep|必ず含める|반드시 포함|Incluir siempre|Inclure impérativement|Unbedingt behalten",
  exclude:"不再考虑|不再考慮|Exclude|候補から外す|제외|Excluir|Exclure|Ausschließen",
  why:"推荐理由|推薦理由|Why we recommend it|おすすめの理由|추천 이유|Motivo de la recomendación|Motif de la recommandation|Grund der Empfehlung",
  basis:"候选依据|候選依據|Factors considered|判断材料|고려 사항|Factores considerados|Critères pris en compte|Bewertungskriterien",
  remove:"移除|移除|Remove|削除|삭제|Quitar|Retirer|Entfernen",
  hint:"AI 会在重算时评估候选。每项只能保留一个，再点已选操作可撤销。|AI 會在重算時評估候選。每項只能保留一個，再點已選操作可撤銷。|AI evaluates options when you recalculate. Keep one per item. Tap a selected action again to undo it.|再計算時にAIが候補を評価します。各項目で固定できるのは1つです。再度押すと解除できます。|다시 계산할 때 AI가 후보를 평가합니다. 항목마다 하나만 고정할 수 있습니다. 다시 누르면 취소됩니다.|La IA evalúa las opciones al recalcular. Puedes fijar una por artículo. Vuelve a pulsar para deshacer.|L’IA évalue les options à chaque recalcul. Une seule option imposée par article. Appuyez à nouveau pour annuler.|Die KI bewertet die Optionen bei der Neuberechnung. Eine Option pro Position ist fixierbar. Zum Aufheben erneut antippen.",
  save:"保存并重算|儲存並重算|Save and recalculate|保存して再計算|저장 후 재계산|Guardar y recalcular|Enregistrer et recalculer|Speichern und neu berechnen",
  reload:"重新载入并放弃草稿|重新載入並放棄草稿|Discard draft and reload|下書きを破棄して再読込|초안 삭제 및 새로고침|Descartar y recargar|Abandonner et recharger|Entwurf verwerfen und neu laden",
  failed:"请求失败，请重试|請求失敗，請重試|Request failed. Retry.|失敗しました。再試行してください|실패했습니다. 다시 시도하세요|Error. Reintentar|Échec. Réessayer|Fehler. Erneut versuchen",
  changed:"版本冲突，请重新载入|版本衝突，請重新載入|Version conflict. Reload.|更新が競合しました。再読込してください|버전 충돌. 새로고침하세요|Conflicto de versión. Recargar|Conflit de version. Recharger|Versionskonflikt. Neu laden",
  draft:"未保存|未儲存|Unsaved|未保存|저장 안 됨|Sin guardar|Non enregistré|Ungespeichert",
  selected:"已选|已選|Selected|選択済み|선택됨|Elegido|Retenu|Ausgewählt",
  subtotal:"商品小计|商品小計|Subtotal|小計|소계|Subtotal|Sous-total|Zwischensumme",
  freight:"运费|運費|Shipping|送料|배송비|Envío|Port|Versand",
  tax:"税费|稅費|Tax|税金|세금|Impuestos|Taxes|Steuern",
  total:"合计|合計|Total|合計|합계|Total|Total|Gesamt",
  remaining:"余额|餘額|Remaining|残額|잔액|Saldo|Solde|Restbetrag",
  estimated:"逐项估算，合单待确认|逐項估算，合單待確認|Item estimates only. Combined quote pending.|個別見積り。合算未確認|개별 추정액. 합산 견적 미확정|Estimación por artículo. Total pendiente|Estimations par article. Total à confirmer|Einzelschätzungen. Gesamtpreis offen",
  unknown:"待确认|待確認|Pending|未確認|미확정|Pendiente|À confirmer|Offen",
  within_budget:"预算内|預算內|Within budget|予算内|예산 이내|Dentro del presupuesto|Budget respecté|Im Budget",
  over_budget:"超预算|超預算|Over budget|予算超過|예산 초과|Presupuesto superado|Budget dépassé|Über Budget",
  conflict:"组合冲突，请调整保留或排除设置，或更换候选|組合衝突，請調整保留或排除設定，或更換候選|Conflict. Review kept or excluded options, or try an alternative.|組合せ不可。固定や除外を見直すか、候補を変更してください|조합 충돌. 고정 또는 제외 설정을 검토하거나 후보를 변경하세요|Conflicto. Revisa las inclusiones y exclusiones o cambia de opción.|Conflit. Vérifiez les options imposées ou exclues, ou changez de candidat.|Konflikt. Fixierte oder ausgeschlossene Optionen prüfen oder Alternative wählen.",
  unavailable:"不可用|不可用|Unavailable|利用不可|이용 불가|No disponible|Indisponible|Nicht verfügbar",
  out_of_stock:"库存不足|庫存不足|Insufficient stock|在庫不足|재고 부족|Stock insuficiente|Stock insuffisant|Bestand zu gering",
  undeliverable:"无法配送|無法配送|Cannot ship|配送不可|배송 불가|Sin envío|Livraison impossible|Versand unmöglich",
  mapping_conflict:"规格冲突|規格衝突|Variant mismatch|仕様不一致|옵션 불일치|Variante incorrecta|Variante incompatible|Variante unpassend",
  note:"仅从清单候选中选择，不会下单|僅從清單候選中選擇，不會下單|Only listed options are considered. No order is placed.|リスト内のみで選択。注文はしません|목록에서만 선택하며 주문하지 않습니다|Solo opciones de la lista. No se compra nada.|Choix limité à la liste. Aucune commande.|Nur gelistete Optionen. Keine Bestellung.",
};
export function bundleLabels(locale:Locale){
  const index=Object.keys(languages).indexOf(locale);
  return (key:keyof typeof labels)=>labels[key].split("|")[index];
}

const reasonLabels={
  prefer:"你希望优先考虑|你希望優先考慮|You gave it priority|優先に指定済み|우선 고려로 지정함|Le diste prioridad|Vous l’avez privilégié|Von dir bevorzugt",
  keep:"你要求保留|你要求保留|You chose to keep it|必ず含めるよう指定済み|필수로 지정함|Pediste incluirlo|Vous avez demandé à le garder|Von dir festgelegt",
  exclude:"你已排除|你已排除|You excluded it|除外に指定済み|직접 제외함|Lo excluiste|Vous l’avez exclu|Von dir ausgeschlossen",
  favorite:"你收藏过这件商品|你收藏過這件商品|You saved this product|お気に入りに登録した商品|즐겨찾기에 추가한 상품|Lo guardaste en favoritos|Vous l’avez ajouté aux favoris|Von dir als Favorit gespeichert",
  similar:"与你喜欢的商品相似|與你喜歡的商品相似|Similar to products you like|好みの商品に類似|좋아하는 상품과 유사함|Similar a productos que te gustan|Similaire aux produits que vous aimez|Ähnelt Produkten, die dir gefallen",
  match:"商品信息匹配用途|商品資訊符合用途|Product details match the purpose|商品情報が用途に一致|상품 정보가 용도와 일치|Los datos coinciden con el uso|Caractéristiques adaptées à l’usage|Produktdaten passen zum Zweck",
  lower_cost:"在该分项中价格较低|在該分項中價格較低|Lower price among these options|この項目内で低価格|이 항목에서 가격이 낮음|Precio bajo entre estas opciones|Prix parmi les plus bas de cette catégorie|Günstig im Vergleich zu den Alternativen",
  fallback:"暂无个性化依据|暫無個人化依據|No personalization data available|個人の好みに関する情報なし|개인화 정보 없음|Sin datos para personalizar|Aucune donnée de personnalisation|Keine Daten zur Personalisierung",
  selected:"综合组合条件后选中|綜合組合條件後選中|Chosen based on the full bundle requirements|組合せ全体の条件に基づき選択|전체 조합 조건에 따라 선택됨|Elegido según los requisitos del conjunto|Retenu selon les contraintes de la sélection|Aufgrund der Paketvorgaben ausgewählt",
};
export function bundleReasons(locale:Locale,codes:string[],purpose?:string){
  const index=Object.keys(languages).indexOf(locale);
  return [...new Set(codes)]
    .filter((code):code is keyof typeof reasonLabels=>Object.prototype.hasOwnProperty.call(reasonLabels,code))
    .map(code=>reasonLabels[code].split("|")[index]+(code==="match" && purpose ? ` “${purpose}”` : "")).join(" · ");
}
