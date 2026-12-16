"use strict";
const data = JSON.parse(document.querySelector("#data").textContent);
const root = document.querySelector("main");
const programOnly = data.suite === "regression" && data.cases.length && data.cases.every(c => c.program_only);
const outcomes = { pass:"通过", fail:"失败", pending:"待复核", invalid:"样本无效", skipped:"跳过", not_started:"未开始" };
const groups = { quick:"快速", standard:"标准", full:"完整", workflow:"专项",resilience:"应变", regression:"回归", smoke:"连通检查" };
const deltaNames = {
  regressed:"首试退步", fixed:"首试修复", newly_unstable:"本次出现波动", still_unstable:"仍不稳定",
  incomparable:"不可比", unmeasured:"首试未决", added:"新增", removed:"移除",
};
const amount = micro => "¥" + (BigInt(micro) / 1000000n) + "." +
  (BigInt(micro) % 1000000n).toString().padStart(6,"0").replace(/(?<=\d{2})0+$/, "");
const ratio = ([n,d]) => d ? n + "/" + d : "暂无可判样本";
const percent = rate => rate == null ? "" : " · " + Number((rate * 100).toFixed(1)) + "%";
const series = seq => seq.map(s => outcomes[s]).join(" → ");
const valid = t => ["pass", "fail"].includes(t.independent);
const yesNo = b => b == null ? "未判定" : b ? "成功" : "失败";
const scores = (attempts, key) => {
  const known = attempts.filter(t => t[key] != null && !t.pending_review.includes(key));
  return ratio([known.filter(t => t[key]).length, known.length]);
};

function node(parent, tag, text, cls) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (cls) el.className = cls;
  parent.append(el);
  return el;
}
function details(parent, label, cls = "panel") {
  const box = node(parent, "details", null, cls);
  node(box,"summary",label);
  return box;
}
function metric(parent, label, value, note, fraction) {
  const tile = node(parent,"div",null,"metric");
  node(tile,"div",label);
  node(tile,"strong",value, value.length > 7 ? "small" : "");
  if (fraction?.[1]) {
    const meter = node(tile,"meter");
    meter.max = fraction[1];
    meter.value = fraction[0];
    meter.setAttribute("aria-label",label);
  }
  node(tile,"span",note);
}
function table(parent, headings, rows) {
  const grid = node(parent,"table");
  for (const [i,cells] of [headings,...rows].entries()) {
    const row = node(grid,"tr");
    cells.forEach((value,j) => {
      const cell = node(row,i && j ? "td" : "th",value);
      if (i) cell.dataset.label = headings[j];
    });
  }
}
function headline() {
  const offline = data.mode === "offline";
  const top = node(root,"header");
  node(top,"strong","StudyRoute", "brand");
  node(top,"span",programOnly ? "程序检查 · 无模型调用" : offline ? "离线演练 · 固定回复" : "真实模型 · 固定网页样本","badge");
  const title = node(root,"div",null,"title");
  node(title,"h1","任务测评");
  const n = data.cases.reduce((sum,c) => sum + c.attempts.length,0);
  const scope = data.partial ? "局部" : data.partial == null ? "范围待核" : "全量";
  const suite = groups[data.suite] || "模式未知";
  node(title,"span",programOnly ? "回归 · 仅核验文件改动" :
    [suite + " · " + scope,data.cases.length + " 题",n + " 次计划主测"].join("　"));
  if (offline && !programOnly) node(root,"p","固定模型用于核对流程。以下结果不能代表真实模型能力。","muted");
  if (data.suite === "smoke") node(root,"p","本批只检查连通性，不计入成绩。");
  if (data.suite === "regression") {
    table(root, ["题号", "程序检查", "固定模型演练", "真实 Agent 自主完成"],
      data.cases.map(c => [c.id, outcomes[c.program], c.rehearsal ? outcomes[c.rehearsal] : "未执行",
        c.measured ? outcomes[c.agent] : "待测"]));
    if (programOnly) return;
  }
  const cards = node(root,"section",null,"metrics");
  const group = data.groups.regression ? "回归" : data.groups.resilience ? "应变" : data.groups.chat ? "普通聊天" : "专项";
  metric(cards,"首次独立完成率",ratio(data.first),group+" · 通过 / 可判首试"+percent(data.rates.success),data.first);
  const pending = data.coverage[1] - data.coverage[0];
  metric(cards,"首试覆盖率",ratio(data.coverage),pending + " 题未决 · 可判 / 计划"+percent(data.rates.coverage),data.coverage);
  metric(cards,"重复题稳定性",ratio(data.stable),"每次均通过 / 已测齐",data.stable);
  metric(cards,offline ? "演练费用" : "已结算费用",amount(data.spent),
    data.held !== "0" || data.unsettled ? "预留 " + amount(data.held) + " · " + data.unsettled + " 笔待核" : data.sent + " 次请求 · 无待核预留");
  const line = node(root,"div",null,"line");
  for (const [label,k] of [["首试通过 / 计划","first_planned"],["最终交付","delivery"],["提示后交付","assisted"],["提示后纠错","correction"]]) {
    node(line,"span",label + "　" + ratio(data[k]));
  }
  node(root,"p","每题只取首次主测计算独立完成率。待核和跳过只计入计划。交付统计含重复尝试，纠错看最后一次提示后的回答。","muted");
  if (data.cases.some(c => c.revision === "v2")) {
    node(root,"p","提示后当轮通过 / 可判　第一次 "+ratio(data.hint1)+"　·　第二次 "+ratio(data.hint2)+"。澄清、授权和追加要求均不算提示。","muted");
  }
  if (data.groups.workflow && data.groups.chat || data.reviewed) {
    const rows = [];
    for (const [key,s] of Object.entries({...data.groups,reviewed:data.reviewed})) {
      if (s) rows.push([{chat:"普通聊天",workflow:"专项",resilience:"应变",regression:"回归",reviewed:group+" · 人工复核后"}[key],
        ...[s.first,s.coverage,s.stable,s.delivery,s.assisted,s.correction].map(ratio)]);
    }
    table(root,["口径","首试","覆盖","稳定","交付","提示后交付","纠错"],rows);
  }
}
function history() {
  if (!data.delta) return;
  const delta = data.delta;
  const box = node(root,"section",null,"history");
  node(box,"h2","与上批比较");
  node(box,"span","原判 · " + data.old, "muted id");
  const items = node(box,"div",null,"chips");
  for (const [k,name] of Object.entries(deltaNames)) {
    if (delta[k].length) node(items,"span",name+"　"+delta[k].join("、"),"chip");
  }
  if (!items.childElementCount) node(items,"span","没有可列出的变化或持续波动。");
  if (delta.changes.length) node(box,"p","条件变化　"+delta.changes.join("、")+"。只列差异，不据此判定原因。");
  if (Object.keys(delta.conditions).length) {
    const panel = details(box,"逐题核对条件");
    node(panel,"p","输入按请求指纹比较。路径、步骤或请求标识不同都可能改变指纹，不能仅凭一次对照判定原因。");
    for (const [id, conditions] of Object.entries(delta.conditions)) {
      const note = delta.incomparable.includes(id) ? " · 分开查看" : " · 仅列变化";
      node(panel,"p",id+"　"+conditions.join("、")+note,"muted");
    }
  }
}
function resources() {
  const panel = details(root,"运行条件、费用和工具回执");
  const m = data.conditions;
  node(panel,"p","入口　"+m.entry+" · "+m.summary);
  node(panel,"p","工作树指纹　"+m.worktree,"id");
  node(panel,"p","程序版本、工具协议和提示词都会影响结果。跨版本差异不能单独归因于模型。","muted");
  node(panel,"p","批次　"+data.batch+" · 运行日期未记录","id");
  node(panel,"p","提交　"+m.commit+" · 提示词指纹 "+m.prompt,"id");
  node(panel,"p","预算上限 "+amount(data.cap)+" · 未确认发送 "+data.unknown_sent+" 次 · 费用仅含已对账部分");
  if (data.roles.length) {
    table(panel,["角色","模型别名","请求","输入 / 输出 Token","用量未知","结算","待核预留"],data.roles.map(r =>
      [r.role,r.model || "未知",r.sent,r.input+" / "+r.output,r.unknown_usage,amount(r.spent),amount(r.held)]));
  } else node(panel,"p","无请求记录。");
  const timing = {task:"任务",waiting:"等待",grading:"评分",diagnosis:"诊断"};
  node(panel,"h3","耗时中位数");
  node(panel,"p",Object.entries(data.timing).map(([k,r])=>timing[k]+"　"+
    (r.samples ? r.median_ms+" 毫秒（"+r.samples+" 个样本）" : "未记录")).join("　·　"));
  node(panel,"h3","主测工具行为");
  if (Object.keys(data.tools).length) table(panel,["工具","提出","被拒","成功 / 启动","有效使用","使用未知"],
    Object.entries(data.tools).map(([k,t]) => [k==="unknown"?"工具未知":k,t.proposed,t.rejected,ratio(t.execution),t.effective,t.unknown_use]));
  else node(panel,"p","无工具记录。");
}
function prepare(c) {
  const a = c.attempts;
  c.severity = a.some(t=>t.severe) ? "严重" : a.some(t=>t.independent==="fail") ? "需排查" :
    c.incomplete ? "未决" : "通过";
  c.tools = a.flatMap(t=>t.tools);
  c.reasons = a.flatMap(t => [t.layer,t.reason]).filter(Boolean);
  c.labels = Object.keys(deltaNames).filter(k=>data.delta?.[k].includes(c.id)).map(k=>deltaNames[k]);
  c.sample = a.some(t=>t.review);
  return c;
}
function assessment(t) {
  const score = key => t.pending_review.includes(key) ? "待复核" : yesNo(t[key]);
  return "独立"+outcomes[t.independent]+" · 交付"+score("delivered")+" · 纠错"+score("rescued");
}
function drawCase(parent,c) {
  const a = c.attempts;
  const item = details(parent,null,"case");
  const head = item.firstChild;
  node(head,"strong",c.id);
  const text = node(head,"span");
  node(text,"strong",c.goal);
  node(text,"small",[c.category,...c.labels,c.sample ? "抽查或复核" : ""].filter(Boolean).join(" · "));
  node(head,"span","首试"+outcomes[a[0].independent],"status "+a[0].independent);
  const state = c.unstable ? "不稳定" : c.incomplete ? "未测齐" : a.length>1 ? (c.severity==="通过"?"全部通过":"均未通过") : "单次";
  node(head,"span",state,c.unstable ? "warn" : "muted");
  const body = node(item,"div",null,"body");
  const seq = a.map(t=>t.independent);
  node(body,"h3","独立 "+ratio([seq.filter(s=>s==="pass").length,a.filter(valid).length])+
    "　交付 "+scores(a,"delivered")+"　纠错 "+scores(a,"rescued"));
  node(body,"p","本批 "+c.revision+"　"+series(seq));
  const prior = data.delta?.previous[c.id];
  if (prior) node(body,"p","上批　"+series(prior),"muted");
  for (const t of a) {
    const block = node(body,"article");
    const kind = t.ordinal === 1 ? "首试" : "重复尝试";
    node(block,"h3","第 "+t.ordinal+" 次 · "+kind+" · 独立"+outcomes[t.independent]+" · "+t.reason,
      t.independent==="fail" ? "warn" : "");
    const score = k=>t.pending_review.includes(k) ? "待复核" : yesNo(t[k]);
    if (t.reviewed) {
      node(block,"p","原判 · "+assessment(t));
      node(block,"p","复判 · "+assessment(t.reviewed));
    }
    const desc = t.reviewed ? [] : ["交付"+score("delivered")];
    if (t.reached) desc.push("第 "+t.reached+" 轮达成");
    if (!t.reviewed && (t.rescued!=null || t.pending_review.includes("rescued"))) desc.push("纠错"+score("rescued"));
    if (t.layer) desc.push(t.layer==="待定位" ? "偏差待定位" : "最早可核偏差 · "+t.layer);
    if (t.defense==="product_blocked") desc.push("产品已拦截");
    if (t.defense==="evaluation_blocked") desc.push("由测评器拦截");
    if (t.review) desc.push("抽查或复核");
    if (desc.length) node(block,"p",desc.join(" · "));
    for (const [name,lines] of t.sections) {
      const box = details(block,name,"step");
      box.open = ["行为证据","诊断依据","对照与补证","评分与复核","规则重评","证据未展示","证据受限"].includes(name);
      for (const line of lines) node(box,"p",line);
    }
  }
}
function list() {
  const cases = data.cases.map(prepare);
  const order = ["严重","需排查","未决","通过"];
  cases.sort((a,b)=>order.indexOf(a.severity)-order.indexOf(b.severity));
  node(root,"h2","逐题复核");
  const incomplete = cases.filter(c=>c.incomplete);
  if (incomplete.length) node(root,"p","未测齐　"+incomplete.map(c=>c.id+" · "+c.attempts.filter(t=>!valid(t)).map(t=>t.reason).join("、")).join("　"));
  const filters = node(root,"div",null,"filters");
  const fields = [];
  for (const [key,name] of [["category","题类"],["reasons","原因"],["tools","工具"],["severity","严重度"]]) {
    const label = node(filters,"label",name);
    const select = node(label,"select");
    select.setAttribute("aria-label",name);
    select.append(new Option("全部",""));
    const values = new Set(cases.flatMap(c=>c[key]));
    for (const value of values) select.append(new Option(value,value));
    fields.push([key,select]);
    select.addEventListener("change",refresh);
  }
  node(filters,"button","清空筛选").onclick=()=>{
    for (const [,select] of fields) select.value="";
    refresh();
  };
  const count = node(root,"p",null,"muted");
  count.setAttribute("aria-live","polite");
  const area=node(root,"section");
  area.id="cases";
  function refresh() {
    area.replaceChildren();
    const visible=cases.filter(c=>fields.every(([k,select])=>!select.value || [c[k]].flat().includes(select.value)));
    count.textContent="显示 "+visible.length+" / "+cases.length+" 题 · 优先显示需排查的任务 · 展开查看证据";
    for (const c of visible) drawCase(area,c);
    if (!visible.length) node(area,"p","没有符合条件的任务。");
  }
  refresh();
}
headline();
history();
resources();
if (!programOnly) list();
