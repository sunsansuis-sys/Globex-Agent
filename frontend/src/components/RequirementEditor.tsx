import { useState } from "react";
import { currencies, destinations, preferences } from "../lib/i18n";
import {
  changesFromForm, colors, labels, materialFields, materials, scopes, sizes, sources,
  type RequirementEdit, type Requirements,
} from "../lib/requirements";

export default function RequirementEditor({requirements, disabled, clarify, onEdit}: {
  requirements: Requirements; disabled: boolean; clarify: boolean; onEdit: (edit: RequirementEdit) => void;
}) {
  const {terms, taskId, revision, constraints, canUndo} = requirements;
  const [currency] = useState(() => preferences().currency);
  const [error, setError] = useState("");
  return <details className="requirement-editor" open={clarify}>
    <summary>编辑选购条件 · 条件版本 {revision}</summary>
    {constraints.map(c => <div className="requirement-meta" key={c.key}>
      <strong>{labels[c.key]}</strong>
      <span>{sources[c.source]} · {c.required ? "必须" : "可选"} · {c.confirmed ? "已确认" : "待确认"}</span>
    </div>)}
    <form onChange={() => setError("")} onSubmit={event => {
      event.preventDefault();
      if (disabled || !event.currentTarget.checkValidity()) return;
      const changes = changesFromForm(new FormData(event.currentTarget), terms, currency);
      if (typeof changes === "string") return setError(changes);
      onEdit({taskId, revision, action:"set", changes});
    }}>
      <fieldset disabled={disabled}>
        <legend>清空字段可移除条件。</legend>
        <div className="requirement-fields">
          <label>配送地区<select name="ship_to" defaultValue={terms.ship_to ?? ""}>
            {Object.entries(destinations).map(([v,label]) => <option key={v} value={v}>{label}</option>)}
          </select></label>
          <label>购买数量<input name="quantity" type="number" min={1} max={10000} step={1}
            placeholder="不限" defaultValue={terms.quantity}/></label>
          <label>预算上限<input name="price_max_major" type="number" min={0} max={1e9}
            step="any" placeholder="不限" defaultValue={terms.price_max_major}/></label>
          <label>预算口径<select name="price_scope" defaultValue={terms.price_scope ?? "unit"}>
            {Object.entries(scopes).map(([v,label]) => <option key={v} value={v}>{label}</option>)}
          </select></label>
          <label>币种<select name="target_currency" defaultValue={terms.target_currency ?? currency}>
            {currencies.map(v => <option key={v} value={v}>{v}</option>)}
          </select></label>
          {(["size", "color"] as const).map(key => <label key={key}>{labels[key]}
            <select name={key} defaultValue={terms[key] ?? ""}>
              <option value="">不限</option>
              {(key === "size" ? sizes : colors).map(v => <option key={v} value={v}>{v}</option>)}
            </select>
          </label>)}
        </div>
        {materialFields.map(key => <fieldset key={key}>
          <legend>{labels[key]}</legend>
          {materials.map(v => <label key={v}><input type="checkbox" name={key} value={v}
            defaultChecked={terms[key]?.includes(v)}/>{v}</label>)}
        </fieldset>)}
        {error && <p role="alert">{error}</p>}
        <div className="requirement-actions">
          <button type="submit">应用并重新核验</button>
          {canUndo && <button type="button" onClick={() => onEdit({taskId, revision, action:"undo"})}>撤销并重新核验</button>}
          {clarify && <button type="button" onClick={() => onEdit({taskId, revision, action:"skip"})}>跳过追问</button>}
          <button type="button" onClick={() => onEdit({taskId, revision, action:"preview"})}>先看候选</button>
        </div>
      </fieldset>
    </form>
  </details>;
}
