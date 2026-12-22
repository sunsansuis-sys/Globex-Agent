import type { ShoppingTask } from "../types";
import { stages } from "../lib/shoppingTask";
import "./shoppingTask.css";
import RequirementEditor from "./RequirementEditor";
import type { RequirementEdit } from "../lib/requirements";

export function TaskSummary({task, disabled, onCheck, onSuggestion, onDirection, onEdit}: {
  onEdit?: (edit: RequirementEdit) => void;
  onDirection?: (kind:string)=>void;
  task: ShoppingTask; disabled: boolean; onCheck: () => void; onSuggestion?: (apply:boolean)=>void;
}) {
  const paused = task.stage === "interrupted" || task.stage === "stopped";
  return <section className="shopping-task" aria-label="当前选购条件">
    <header><strong>{task.automatic ? "周期任务交接" : task.reset ? "已重置选购条件" : "当前选购条件"}</strong>
      <span>{stages[task.stage]}</span></header>
    {!!task.tags.length && <ul>{task.tags.map(label => <li key={label}>{label}</li>)}</ul>}
    {task.requirements?.preview && <p role="status">仅预览候选，报价尚未核验。</p>}
    {task.requirements && onEdit && <RequirementEditor
      key={task.requirements.taskId + ":" + task.requirements.revision}
      requirements={task.requirements} disabled={disabled} clarify={task.stage === "clarify"} onEdit={onEdit}/>}
    {task.stage==="review" && <p>可告诉我“第一款太贵了”“换一批”或“第一款换个品牌”。输入“清除选购反馈”可取消排除。</p>}
    {task.directions && onDirection ? <div><span>请选择品类，保留其他条件并重新核价</span>
      {task.directions.map(d=><button type="button" key={d.kind} disabled={disabled || !d.count}
        onClick={()=>onDirection(d.kind)}>{d.kind} · 初筛 {d.count} 款</button>)}
    </div> : task.suggestion && onSuggestion ? <div>
      <span>本地模型建议 · {task.suggestion}</span>
      <button type="button" disabled={disabled} onClick={()=>onSuggestion(true)}>采纳选购建议</button>
      <button type="button" disabled={disabled} onClick={()=>onSuggestion(false)}>忽略选购建议</button>
    </div> : paused ? <div><span>保留已知条件，重新查价不会重提交易。</span>
      <button type="button" disabled={disabled} onClick={onCheck}>仅继续核对</button></div>
      : task.stage === "clarify" ? <p>请在下方补充或修改条件。长期偏好可在个人资料中核对。</p>
      : task.readOnly ? <p>本轮仅核对信息，未恢复写操作。</p>
      : task.automatic && <p>沿用本会话的明确修改。交易仍需本人确认。</p>}
  </section>;
}
