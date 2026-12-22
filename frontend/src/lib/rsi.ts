import {authToken,buyerId} from "./account";
import {replay} from "./rsiDraftReplay";
export type Stats = { runs: number; passed: number; tokens: number | null; p95_ms: number | null };
export type Pair = { baseline: Stats; candidate: Stats };
export type CostUsage = {calls:number|null;input:number|null;output:number|null;tokens:number|null;
  model_ms:number|null;archived?:boolean};
export type CostArm = {calls:number;tokens:number;tools:number;searches:number;repeated:number;
  revised:number;lookups:number;changes:Record<string,number>};
export type CostGroup = {name:string;group:string;pairs:number;baseline:CostArm;candidate:CostArm;
  delta:{tokens:number;first_input:number;later_input:number;output:number;aligned_tokens:number;extra_request_tokens:number};
  largest:{case:string;repeat:number;delta_tokens:number;delta_ms:number}};
type Tail = {case:string;repeat:number;group:string;elapsed_ms:number;model_ms:number|null;
  residual_ms:number|null;calls:number;searches:number};
export type Attribution = {number:number;agents:Record<string,CostUsage>;groups?:CostGroup[];
  totals?:Omit<CostGroup,"name"|"group"|"largest">;same_p95_pair?:boolean;
  p95?:{baseline:Tail;candidate:Tail}};
export type Metric = "tokens" | "p95_ms" | "quality";
export type Outcome = {
  number:number; state:"discovery"|"regression"|"overhead"|"restored"|"efficiency"|"stagnant";
  pairs:number; wins:number; losses:number; new:number; new_cases:number; repeated:number; known:number; restored:number;
  protected:number; retained:number; missing:number; hidden:number; active:number; discovered:number;
  change_pp:number; quality_pp:number; calls:number; tokens:number; tokens_per_new:number|null; stagnant:number;
};
export type Round = {
  outcome?:Outcome|null;
  source?: "skill"|"harness"|"ag_ui"; trajectory_sha256?: string;
  cost?: Attribution;
  number: number; decision: string; runs: number; routes: Record<string, number> | null;
  proposals: number | null; review_groups: number | null; critic_mode: string | null; archived: boolean;
  candidate_sha256: string | null; version: string | null; checks: string[] | null;
  metrics: Pair | null; results: { wins: number; losses: number } | null;
  points: (Pair & {label: string})[];
  problems: {code: string; name: string; advice: string; count: number; secondary: number}[];
  failures: {row: number; category: string; control: number | null; route: string; codes: string[]}[];
  state: string | null; eligible: boolean;
  review: {decision: string; reason: string; at: string} | null;
  changes: {title: string; action: string; exception: string; pairs: number}[];
};
export type Run = {historical_source?:boolean;id: string; time: number; decision: string; label: string; advice: string; profile: string;
  source?:string; task?:string; maxRounds: number; baseline: string | null; provided: boolean; rounds: Round[]};
export type ScheduleJob = {
  evidence?:"linked"|"unverified"|"conflict";
  id: string; source: string; status: string; profile: string; withModel: boolean; failures: number;
  attempt: number; updated: number; label: string | null; run: string | null; error: string | null;
};
export type Schedule = {
  health?:{samples:number;lastAt:number;last:string;p95Ms:number;peakMs:number;scanErrors:number;
    cancelled:number;reconciled:number;limited:number}|null;
  paused: boolean; counts: Record<string, number>; modelJobsToday: number; jobs: ScheduleJob[];
  scan: null | {at: number; profile: string; withModel: boolean; maxRounds: number; maxReviews: number; reused?:number;
    dailyLimit: number; eligible: number; excluded: number; invalid: number; duplicates: number; clean: number};
};
export type Dashboard = {runs: Run[]; skipped: number; older: number; canReview: boolean;
  schedule?: Schedule | {unavailable: true}};

export type Generation = {
  generation:number; metrics:Pair; calls:number; wins:number; losses:number; families:number;
  quality_pp:number; ci95_pp:[number,number]|null; saved_tokens:number; saved_ms:number;
  previous_fixes:number; retained:number; forgotten:number; historical_fixes:number; lost_from_history:number;
};
export type Experiment = {
  outcomes?:{rounds:Outcome[];discovered_cases:number;active:number;discovered:number;tokens_per_active:number|null};
  stability?:{regressions:number[];overheads:number[];latestLost:number|null};
  costs?: Attribution[];
  id:string; archive:string; baseline:string; profile:string; status:string; label:string; calls:number;
  total_tokens:number; break_even_runs:number|null; points:Generation[];
  lineage:{generation:number; trace?:string; parent:string; candidate:string; titles:string[]}[];
};
export type DegradationStudy = {invalid:true} | {
  acceptance?:{live:boolean; pairs:number; passed:boolean; groups:Record<string,{
    token_pct:number|null; ci95:[number,number]|null; p:number|null; passed:boolean; blocked:string[];
  }>};
  id:string; execution:"synthetic"|"controlled_replay"; groups:{
    kind:"catalog"|"comparison"|"cross_border"; rule:[number,number]|null;
    families:number; changed:number; losses:number|null; harm:number|null; blocked:string[];
    saved:{tokens:number|null;complete_p95_ms:number|null;cost_microusd:number|null}|null;
  }[];
};
type BenchmarkArm = {ndcg_at_5:number|null;recall_at_5:number|null;returned_precision:number|null;
  empty_accuracy:number|null;hard_constraint_violations:Record<string,number>;p95_ms:number};
type BenchmarkGroup = {count:number; families:number; positive_families:number; family_delta_pp:number|null;
  interval_pp:number[]|null; protected:number; retained:number; lost:number; wins:number; losses:number;
  metrics:{baseline:BenchmarkArm;candidate:BenchmarkArm}};
type RetentionGroup = Omit<BenchmarkGroup,"positive_families"> & {
  expanded:number; retries:number; recovered:number; improved_families:number; blocked:string[];
};
export type RetentionStudy = {
  selected:string; decision:"blocked"|"baseline"|"offline_signal"|"inconclusive";
  groups:Record<"blind"|"reviewed"|"regression"|"historical"|"original"|"transfer",RetentionGroup>;
  diagnostics:Partial<Record<string,{previous_losses:number;restored:number;vs_field_lost:number}>>;
  scenarios:Partial<Record<string,Pick<BenchmarkGroup,"count"|"family_delta_pp"|"wins"|"losses">>>;
  development:Record<string,Pick<RetentionGroup,"blocked"|"family_delta_pp"|"wins"|"losses">>;
};
export type Benchmark = {invalid:true}|{id:string; retention?:RetentionStudy; local:Record<"dev"|"historical"|"unseen",BenchmarkGroup>;
  skill:{unique_cases:number;rounds:Outcome[];
    partitions:Record<"dev"|"holdout",{tasks:number;families:number;unique_dialogues:number}>};
  kinds:Record<"direct"|"scenario"|"empty",{count:number;change:number|null;wins:number;losses:number}>};
export type Experiments = {benchmark?:Benchmark;experiments:Experiment[]; skipped:number; older:number; degradation?:DegradationStudy};
type Opinion = {run:string; candidate:string; reason:string};

export function requestRsi(signal?: AbortSignal, review?:Opinion) {
  return send(review?"/reviews":"",signal,review);
}
export function requestExperiments(signal: AbortSignal):Promise<Experiments> {
  return send("/experiments",signal);
}
type Distribution = {p95_ms:number|null};
type Branch = {stage:string; start_ms:number; end_ms:number; slack_ms:number|null; outcome:string};
export type ParallelLoad = {
  profile?:"current"|"compact"|"rebound"|"balanced"; rebounding?:boolean;
  learning?:{
    ignored:number; omitted:number; benefit_confirmed:false;
    groups:{
      turns:number; path:string[]; count:number; replay_limit:number|null;
      observations:{limit:number; count:number; unsafe:number; p95_ms:number|null; peak:number; cooldown:number}[];
    }[];
  };
  scope:"process"; turns:number; waiting:{session_wait:number;gateway_queue:number};
  active:number; peak:number; limit:number; ceiling:number; cooldown_ms:number; last_cut:string|null;
  decisions:Record<string,number>; shadow:Record<string,number>; adjustments:Record<string,number>;
  outcomes:Record<string,number>; p95_ms:Record<string,number|null>;
};
export type ReadControl = {
  decisions:{group:string; reason:string; observe:boolean; active:number; limit:number; available_ms:number;
    required_ms:number; turns:number; waiting:number}[];
  dropped:number;
};
type LoopGroup = {count:number; success:number; p95_ms:number|null; lag_p95_ms:number|null; stalled:number};
export type LoopStats = {
  interval_ms:number; warn_ms:number; slots:number; all:LoopGroup; busy:LoopGroup;
  unsampled:number; dropped:number; affected_ms:Record<string,number>; dispatch_p95_ms:number|null;
  queue_p95_ms:number|null; offloaded:number; gc_overlap:number; signals:Record<string,number>;
};
export type LoopTurn = {
  mode:"observe"|"enforce"; concurrent:number; samples:number; dropped:number; lag_max_ms:number|null;
  lag_ms:number; stalls:number; affected_ms:Record<string,number>; signals:string[]; gc_full:number; gc_overlap_ms:number;
  dispatch_max_ms:number|null; inline_max_ms:Record<string,number>; queued:number; offloaded:number;
  queue_max_ms:number; work_max_ms:number;
};
type GcCohort = {count:number; p95_ms:number|null};
export type GcPressure = {
  enabled:boolean; thresholds:number[]; events_total:number; window:number; evicted:number;
  generations:{generation:number; count:number; pause_us:number; p95_us:number|null; max_us:number|null;
    collected:number; uncollectable:number}[];
  turns:number; incomplete:number; compact_turns:number; with_full:GcCohort; without_full:GcCohort;
};
type MemoryLimits = {max_idle:number; idle_seconds:number; interval_seconds:number; groups:number|null};
type ScheduleProfile = "current"|"cache"|"parallel"|"joint";
export type ResourceContext = "normal_low"|"normal_busy"|"guarded_low"|"guarded_busy";
export type ScheduleMetrics = {count:number; verified:number; p95_ms:number|null; peak_bytes:number;
  goodput:number; tokens:number|null; quality:number|null};
type ScheduleTrial = {
  profile:ScheduleProfile; batches:number; wins:number; score:number|null; blocked:string[];
  base:ScheduleMetrics|null; candidate:ScheduleMetrics|null;
};
type ResourceStudy = {error:"fingerprint"|"invalid"|"unavailable"|"mismatch"}|{
  execution:"synthetic"|"controlled_replay";
  groups:Record<ResourceContext,{choice:ScheduleProfile; recommendation:ScheduleProfile;
    frontier:ScheduleProfile[]; trials:ScheduleTrial[]; holdout:ScheduleTrial|null}>;
  weights:Record<"p95_ms"|"peak_bytes"|"goodput"|"tokens"|"quality",number>;
};
type RetrainPhase = "armed"|"training"|"waiting"|"shadow"|"blocked"|"rolled_back";
export type PolicyRetraining = {
  phase:RetrainPhase; runs:number; rollbacks:number; reasons:string[];
  signals:{group:string;metric:string}[];
  events:{at:number;phase:RetrainPhase;reasons:string[];study:string|null;run:number}[];
  study:string|null; baseline:string|null; frozen:string|null; ticket?:string|null;
  execution:"synthetic"|"controlled_replay"|null;
};
export type MemoryPressure = {
  retraining?:PolicyRetraining;
  learning?:ResourceStudy;
  policy:{mode:"observe"|"enforce";rss_budget_mb:number;interval_seconds:number;high_percent:number;
    critical_percent:number;recovery_percent:number;gc_pause_ms:number};
  errors:number;
  history:{
    sampled_at:number;rss_bytes:number|null;percent:number|null;level:"normal"|"guarded"|"critical";
    action:"hold"|"recover"|"tighten"|"emergency"|"unavailable";signals:("gc_pause"|"load"|"slow_p95")[];
    busy:number;success_count:number;p95_ms:number|null;gc_peak_us:number|null;missing:number;
    proposed:MemoryLimits;applied:MemoryLimits;
    advice?:{context:ResourceContext|null; profile:ScheduleProfile; limits:MemoryLimits;
      reason:"invalid"|"protected"|"unmanaged"|"baseline"|"candidate"};
  }[];
};
export type ResourceLifecycle = {
  memory?:MemoryPressure;
  policy:{mode:"observe"|"enforce"; max_idle:number; idle_seconds:number; interval_seconds:number; stale_seconds:number};
  totals:{ttl:number; capacity:number; close_errors:number; sweep_errors:number};
  history:{
    sampled_at:number; agents:number; claims:number; idle:number; busy:number; candidates:number;
    locks:number; preferences:number; subscriptions:number; queued:number; pending:number; broadcast_errors:number;
    long_tasks:number; stalled_queues:number; long_busy:number; unpaired:number; retained:number;
  }[];
};
type DriftReading = {
  count:number; success:number; known_tokens:number; decisions:number;
  p95_ms:number|null; mean_tokens:number|null; error_rate:number; degraded_rate:number;
  serial_rate:number|null; limited_rate:number|null;
};
type DriftWindow = {overall:DriftReading; groups:Record<string,DriftReading>};
type DriftSignal = {
  group:string; metric:string; before:number; after:number|null; threshold:number;
  state:"watch"|"alert"|"recovering"|"unknown";
};
export type PolicyDrift = {
  status:"baseline"|"collecting"|"stable"|"insufficient"|"watch"|"alert"|"stale";
  window:number; minimum:number; pending:number; max_age_seconds:number;
  counts:Partial<Record<"windows"|"alarms"|"recoveries"|"expired"|"invalid"|"rejected_baselines"|"cancelled",number>>;
  baseline:DriftWindow|null;
  latest:(DriftWindow & {mix:number; matched:number; signals:DriftSignal[]})|null;
  active:DriftSignal[];
  history:{window:number; sampled_at:number; mix:number; matched:number; alerts:number; signals:number; p95_ms:number|null}[];
};
type ExperimentArm = {
  buyers:number; turns:number; pending:number; completed:number; valid_buyers:number; cancelled:number;
  success:number; limited:number; error_rate:number|null; degraded_rate:number|null;
  p95_ms:number|null; mean_tokens:number|null;
};
export type CanaryAction="start"|"advance"|"pause"|"resume"|"rollback";
export type CanaryInference = {
  plan:{metric:"first_timely_success"|"buyer_mean";slow_ms:number;mde:number;power:number;alpha:number;family_alpha:number;
    method?:"fisher_equal_tail"|"fisher_sequential"|"fisher_weighted"|"fisher_balanced"|"buyer_permutation";
    refit_turns?:number;refit_unique?:number|null;attempt?:number;pilot_turns?:number;pilot_unique?:number|null;
    cuped?:boolean;repeat_cap?:number;small_traffic?:boolean;
    fixed_preview?:{turns:number;A:number;B:number;alpha:number;mde:number|null;target:number;fits:boolean};
    balanced_plan?:{buyers:number;estimated_turns:number|null;rate:number;fits:boolean;budget:number};
    looks?:{alpha:number;gain_alpha?:number;loss_alpha?:number;buyers?:number;turns?:number;required:{A:number;B:number}}[];
    unique_fraction?:number;min_gain?:number;target?:number;
    targets?:{effect:number;required:{A:number;B:number};fits:boolean}[];
    max_turns:number;max_age_s:number|null;required:{A:number;B:number}};
  used:{A:number;B:number};
  remaining?:{A:number;B:number};turns_left?:number;
  buyers_left?:number;deadline_left?:number;
  history?:{skipped?:boolean;resolution?:boolean;p_value?:number;significant?:boolean;difference?:number;turns?:number;required?:{A:number;B:number}}[];
  result:{alpha?:number;A:number;B:number;difference:number;low:number;high:number;p_upper:number;p_value?:number;significant:boolean;
    covered?:number;exposures?:number;coefficient?:number;permutations?:number}|null;
  decision:"observe"|"hold"|"advance"|"rollback"; reasons:string[];
};
type CanaryChange={experiment:string; contract:string; revision:number; action:CanaryAction};
export type CanaryReport = {
  experiment:string; contract:string; context:ResourceContext; can_operate:boolean; failed:boolean;
  phase:"draft"|"running"|"paused"|"rolled_back"; revision:number; reason:string;
  bps:number; measured_revision:number; target:number;
  inference?:CanaryInference|null;
  stats:{A:ExperimentArm;B:ExperimentArm;actual:number|null;blocked:string[];trips:string[]};
  events:{revision:number;phase:string;bps:number;changed:number;reason:string}[];
};
type RunDistribution = { count:number; first_count:number; first_p95_ms:number|null; wait_p95_ms:number|null; p95_ms:number|null };
type DeliveryChannel = {
  active:number; all:RunDistribution; success:RunDistribution; failed:RunDistribution;
  outcomes:Record<string,number>; faults:Record<string,number>;
  reconnects:number; resume_p95_ms:number|null; redelivered:number;
};
export type DeliveryReport = {
  capacity:number; channels:Record<"web"|"queue"|"automation",DeliveryChannel>;
  recent:{ref:string; channel:string; outcome:string; fault:string|null; attempt:number; reconnects:number}[];
};
export type TurnLatency = {
  delivery?:DeliveryReport|{error:"unavailable"};
  canary?:CanaryReport|{error:"blocked"|"unavailable"};
  policy_drift?:PolicyDrift;
  resource_lifecycle?:ResourceLifecycle;
  gc_pressure?:GcPressure|null;
  loop_health?:LoopStats|null;
  parallel_load?:ParallelLoad|null;
  success:Distribution; all:Distribution; slow_count:number;
  critical_path:{
    count:number; incomplete:number;
    success:Partial<Record<"baseline"|"parallel",Distribution & {count:number}>>;
    traces:{
      status:string; elapsed_ms:number; parallel_applied:boolean; incomplete:boolean; covered_ms:number;
      bottleneck:string|null; stage_ms:Record<string,number>;
      parallel_control?:ReadControl;
      loop_health?:LoopTurn;
      gc_pressure?:{events:number; dropped:number; full:number; pause_us:number; max_us:number};
      segments:{stage:string; start_ms:number; end_ms:number}[];
      joins:{name:string; mode:string; ok:boolean; branches:Branch[]; overlap_ms:number; tied:boolean; last:string|null}[];
    }[];
  };
};
export function requestLatency(signal: AbortSignal):Promise<TurnLatency> {
  return send("/latency",signal);
}
export async function rollbackShadow(ticket:string) {
  const result=await send("/retraining/rollback",undefined,{ticket});
  if(result?.rolled_back!==true||result.published!==false)throw new Error("未收到回滚确认，请刷新核对。");
}
export async function changeCanary({experiment,contract,revision}:CanaryReport, action:CanaryAction) {
  const result=await send("/canary",undefined,{experiment,contract,revision,action});
  if(result?.revision!==revision+1)throw new Error("未收到灰度版本确认，请刷新复核。");
}
export type BusinessReview={job:string;revision:number;action:string;evidence:string};
export function requestTraces(offset:number,status:string,signal:AbortSignal){
  return send("/traces?offset="+offset+"&status="+encodeURIComponent(status),signal);
}
export function businessCases(offset:number,signal:AbortSignal,job=""){return send("/business?offset="+offset+(job?"&job="+encodeURIComponent(job):""),signal);}
export function reviewCase(review:BusinessReview){return send("/business/review",undefined,review);}
export type DraftPairInput = {run:string; number:number; baseline:string; candidate:string};
export type PlanArgs = Record<string,string|number>|null;
type TestArm = {passed:boolean; reason:string; adjusted:boolean; args:PlanArgs; calls:number;
  items:{id:string;title:string;sku:string;amount:number;currency:string}[]};
export type DraftPairReport = DraftPairInput & {
  mode:"offline_rules_v1"; snapshot?:boolean; scenario?:string; suite:string; catalog:string; versions:{baseline:string;candidate:string};
  uncovered:string[]; rows:{title:string;kind:string;key:string;task:string;initial:PlanArgs;expected:PlanArgs;
    baseline:TestArm;candidate:TestArm}[];
};
export async function compareDraft(input:DraftPairInput, signal:AbortSignal):Promise<DraftPairReport>{
  const result=await send("/draft-pair",signal,input);
  if(result?.mode!=="offline_rules_v1"||Object.entries(input).some(([k,v])=>result[k]!==v)
    || !Array.isArray(result.rows)||!result.rows.length||!result.versions||!Array.isArray(result.uncovered)
    || ![result.suite,result.catalog].every(hash=>typeof hash==="string"&&/^[a-f0-9]{64}$/.test(hash))
    || result.rows.some((row:DraftPairReport["rows"][number])=>[row?.baseline,row?.candidate].some(
      arm=>typeof arm?.passed!=="boolean"||!Array.isArray(arm.items))))throw new Error("对比报告与本轮版本不符，请刷新后重试。");
  return result;
}
async function send(path:string, signal?: AbortSignal, review?:Opinion|{ticket:string}|CanaryChange|BusinessReview|DraftPairInput) {
  const base = (import.meta.env.VITE_API_BASE ?? "").replace(/\/$/, "");
  const url = new URL(base+"/commerce/rsi"+path, window.location.origin);
  // 运维身份只取当前浏览器的运行时凭证，不在静态包里共享。
  const token=authToken();
  const headers = new Headers();
  if (token) headers.set("Authorization", "Bearer "+token);
  if (review) headers.set("Content-Type", "application/json");
  else if(path!=="/latency") url.searchParams.set("buyer_id", buyerId());
  const response = await fetch(url, {headers, signal, method:review ? "POST" : "GET",
    body:review ? JSON.stringify(review) : undefined, cache:"no-store"});
  if (response.status===401) window.dispatchEvent(new Event("globex:admin-expired"));
  if (!response.ok) {
    if (path==="/draft-pair" && response.status===409) throw new Error("归档或版本已变化，或没有适用的离线任务。请刷新后核对。");
    if (path==="/draft-pair" && response.status===404 && review && "baseline" in review){
      const report=replay(review);
      if(report)return report;
      throw new Error("后端尚未加载对比接口，当前版本没有匹配快照，请更新并重启后端。");
    }
    if (path==="/latency" && [404,503].includes(response.status)) throw new Error("延迟指标未启用，请检查服务端签名身份和运维读取配置。");
    if (response.status === 409 && path==="/retraining/rollback") throw new Error("影子版本已变化，请刷新后核对。");
    if (response.status === 409 && path==="/canary") throw new Error("灰度版本已变化或阶段门禁未通过，请刷新核对。");
    if (response.status === 409) throw new Error("预审或版本状态已更新，请刷新后再核对。");
    if ([401,403].includes(response.status)) throw new Error("当前凭证无权执行该操作，请检查运维账号。");
    throw new Error("RSI 服务暂不可用，请确认后端已启动并刷新重试。");
  }
  const data = await response.json();
  if(path.startsWith("/traces?")) {
    if(!Array.isArray(data?.items)||!Number.isInteger(data.total))throw new Error("轨迹暂不可用");
    return data;
  }
  if(path.startsWith("/business?")){
    if(!Array.isArray(data?.items)||!data?.stats)throw new Error("业务案例响应无效");
    return data;
  }
  if (path==="/latency") {
    if(!Array.isArray(data?.critical_path?.traces)) throw new Error("未收到有效的延迟报告。");
    return data;
  }
  if (!review && !Array.isArray(path ? data?.experiments : data?.runs)) throw new Error("未收到有效的 RSI 报告列表。");
  return data;
}

export const profileLabel: Record<string,string> = {smoke:"冒烟评测",dev:"开发评测",offline:"离线分析"};
export const stateLabel: Record<string,string> = {draft:"已入库草稿", reviewed:"已正式审核", published:"已发布",
  revoked:"已撤回", expired:"已过期", mismatch:"指纹不一致", unknown:"状态未知", unregistered:"未入库"};
export const routeLabel: Record<string,string> = {safety:"安全复核",operations:"服务排查",manual:"人工复核",
  evidence:"补充证据",proposal:"待验证假设",abstained:"暂不归因",model_error:"模型异常",limit:"额度用尽"};
export const metricLabel: Record<Metric,string> = {tokens:"Token 用量",p95_ms:"P95 耗时",quality:"通过率"};
export const number = (v:number) => v.toLocaleString("zh-CN",{maximumFractionDigits:2});
export const time = (v:number) => new Intl.DateTimeFormat("zh-CN",{timeZone:"Asia/Shanghai",
  month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false}).format(v);
export const value = (stats:Stats, k:Metric) => k === "quality" ? (stats.runs ? stats.passed/stats.runs*100 : null)
  : k === "p95_ms" ? (stats.p95_ms === null ? null : stats.p95_ms/1000) : stats.tokens;
export const format = (v:number|null, k:Metric) => v === null ? "—" : number(v)+(k==="p95_ms"?" s":k==="quality"?"%":"");
export const last = (r:Run) => r.rounds[r.rounds.length-1];
export const countFailures = (r:Round) => r.problems.reduce((n,p)=>n+p.count,0);
export function change(pair:Pair, k:Metric) {
  const from = value(pair.baseline,k), to = value(pair.candidate,k);
  if (from == null || to == null || (!from && k!=="quality")) return {text:"无法比较",tone:""};
  const delta = k==="quality" ? to-from : (to-from)/from*100;
  return {text:delta === 0 ? "持平" : (delta>0?"↑ ":"↓ ")+Math.abs(delta).toFixed(1)+(k==="quality"?" 个百分点":"%"),
    tone:delta===0 ? "" : ((k==="quality"?delta:-delta)>0?"good":"bad")};
}
