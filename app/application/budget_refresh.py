"""从服务端选购任务重建预算检索，复用检索条件，不复用结果。"""
from app.application.localization import LANGUAGES


async def search_target(task, store, buyer, session):
    terms = task["terms"]
    identifiers = task.get("exactSelection")
    if identifiers:
        return {"normalized_query": " ".join(identifiers)}
    if identifier := terms.get("sku_id") or terms.get("product_id"):
        return {"normalized_query": identifier}
    # 不把上次命中的商品当作全集。放宽预算时，原来被筛掉的款式也应有机会重新入选。
    if store and task.get("searchRef"):
        source = await store.get(buyer, session, task["searchRef"])
        if source and source["kind"] == "products" and source["data"].get("taskId") == task["taskId"]:
            args = source["data"].get("query_conditions") or {}
            if args.get("normalized_query") and not (args.get("product_id") or args.get("sku_id")):
                # 预算、币种、地区、数量、材质由 bind_search 按最新任务及当前长期偏好重新绑定。
                return {key: args[key] for key in (
                    "normalized_query", "category", "product_type", "top_k", "max_weight_kg",
                    "sku_spec", "preferred_product_type", "prefer_lightweight", "compare_platforms",
                ) if key in args}
    if kind := terms.get("product_type"):
        return {"normalized_query": kind}
    return None


def refresh_message(result, locale):
    # 缺少工具结果、无可推荐候选和成功命中分别反馈。报价与规格统一由商品卡展示。
    labels = {
        "zh-CN": ("本次未能核实商品，请稍后重试。", "按最新条件重新检索后，暂无可推荐的商品。", "已按最新条件重新检索，找到 {n} 款商品。"),
        "zh-TW": ("本次未能核實商品，請稍後重試。", "依最新條件重新搜尋後，暫無可推薦的商品。", "已依最新條件重新搜尋，找到 {n} 款商品。"),
        "en": ("Could not verify the products. Please retry.", "No matches under the updated budget.", "Found {n} matching product(s) after updating the budget."),
        "ja": ("商品を確認できませんでした。再試行してください。", "更新した予算に該当する商品はありません。", "更新した予算で再検索し、{n} 件見つかりました。"),
        "ko": ("상품을 확인할 수 없습니다. 다시 시도해 주세요.", "변경된 예산에 맞는 상품이 없습니다.", "변경된 예산으로 다시 검색해 상품 {n}개를 찾았습니다."),
        "es": ("No se pudieron verificar los productos. Inténtalo de nuevo.", "No hay resultados con el nuevo presupuesto.", "Se encontraron {n} opciones con el presupuesto actualizado."),
        "fr": ("Vérification impossible. Veuillez réessayer.", "Aucun résultat avec le nouveau budget.", "La recherche avec le nouveau budget a donné {n} résultat(s)."),
        "de": ("Prüfung fehlgeschlagen. Bitte erneut versuchen.", "Keine Treffer für das neue Budget.", "Mit dem neuen Budget wurden {n} Treffer gefunden."),
    }
    count = len(result["hits"]) if result else 0
    messages = labels[locale if locale in LANGUAGES else "zh-CN"]
    return messages[0 if not result else 2 if count else 1].format(n=count)
