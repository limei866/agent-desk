import React, {useEffect, useRef, useState} from "react";
import {createRoot} from "react-dom/client";
import {DiagnosticsModal, DiffViewer, MarkdownView, TerminalTab} from "./components.jsx";
import "./style.css";

const token = location.hash.slice(1) || sessionStorage.getItem("desk-token") || "";
if (location.hash) {
  sessionStorage.setItem("desk-token", token);
  history.replaceState(null, "", location.pathname);
}
const headers = {Authorization: "Bearer " + token, "Content-Type": "application/json"};
const defaultProviders = [["codex","Codex"],["claude","Claude Code"],["deepseek","DeepSeek"],["workbuddy","WorkBuddy"],
  ["trae","Trae"],["antigravity","Antigravity"],["acp","ACP Agent"]];
const modes = {"read-only":"只读","workspace-write":"工作区可写","danger-full-access":"完全访问"};
const approvals = {"never":"不请求额外授权","on-request":"按需询问","untrusted":"非信任命令先询问"};
const labels = {queued:"排队中",running:"执行中",completed:"已完成",failed:"失败",interrupted:"已中断",
  pending:"等待前置任务",skipped:"已跳过",cancelled:"已取消",consulting:"求助中",continuing:"续做中"};
async function request(url, body) {
  const answer = await fetch(url, body ? {method:"POST",headers,body:JSON.stringify(body)} : {headers});
  const data = await answer.json();
  if (!answer.ok) throw new Error(data.error || "服务无法连接");
  return data;
}

function ModelPicker({room, member, onChange, onLogin}) {
  const [catalog,setCatalog] = useState({state:"loading",models:[]});
  const [refresh,setRefresh] = useState(0);
  const [custom,setCustom] = useState(false);
  const connection = member.connection;
  const ident = member.id;
  useEffect(() => {
    let active=true;
    let timer;
    setCatalog({state:"loading",models:[]});
    const query=new URLSearchParams({room,member:ident,connection});
    async function load(reload) {
      const url="/api/models?"+query.toString()+(reload?"&refresh=1":"");
      try {
        const answer=await request(url);
        if (!active) return;
        setCatalog(answer);
        if (answer.state==="loading") timer=setTimeout(()=>load(false),450);
      } catch(err) {
        if (active) setCatalog({state:"error",error:err.message});
      }
    }
    load(refresh>0);
    return () => {active=false;clearTimeout(timer);};
  },[room,ident,connection,refresh]);

  const models=catalog.models || [];
  const manual=custom || (member.model && !models.some(model=>model.value===member.model));
  return <div className="model-picker">
    <label>模型<select aria-label="模型" value={manual?"__custom__":member.model}
      onChange={e=>{
        const value=e.target.value;
        setCustom(value==="__custom__");
        if (value!=="__custom__") onChange(value);
      }}>
      <option value="">{connection==="desktop"?"跟随原生会话":"使用运行时默认模型"}</option>
      {models.map(model=><option key={model.value} value={model.value}>
        {model.group?model.group+" · ":""}{model.label}{model.default?"（目录默认）":""}
      </option>)}
      <option value="__custom__">手填模型 ID</option>
    </select></label>
    {manual && <label>模型 ID<input value={member.model} placeholder={connection==="desktop"?"provider/model":"模型 ID"}
      onChange={e=>onChange(e.target.value)}/></label>}
    <div className="buttons">
      <small role="status">{catalog.state==="loading"?"正在读取模型列表…":
        catalog.state==="error"?catalog.error:models.length?"来源 "+catalog.source:"当前运行时没有返回模型选项"}</small>
      {catalog.state!=="loading" && <button className="quiet" onClick={()=>setRefresh(n=>n+1)}>刷新模型</button>}
      {["trae","antigravity","claude","workbuddy"].includes(member.provider) && catalog.state==="error" &&
        <button className="quiet" onClick={onLogin}>打开 CLI 登录</button>}
    </div>
  </div>;
}

function App() {
  const [data,setData] = useState({rooms:[],projects:[]});
  const [room,setRoom] = useState("");
  const [showArchived,setShowArchived] = useState(false);
  const [gitSubmitting,setGitSubmitting] = useState(false);
  const [query,setQuery] = useState("");
  const [error,setError] = useState("");
  const [composer,setComposer] = useState("");
  const [lead,setLead] = useState(false);
  const [isolate,setIsolate] = useState(false);
  const [recipient,setRecipient] = useState("");
  const [reviewer,setReviewer] = useState("");
  const [tab,setTab] = useState("tasks");
  const [panel,setPanel] = useState("");
  const [selected,setSelected] = useState(null);
  const [scope,setScope] = useState("project");
  const [note,setNote] = useState(null);
  const [folder,setFolder] = useState("");
  const [pickingFolder,setPickingFolder] = useState(false);
  const [title,setTitle] = useState("");
  const [checks,setChecks] = useState("");
  const [setupCmd,setSetupCmd] = useState("");
  const [budget,setBudget] = useState({rounds:0,tokens:0});
  const [discussion,setDiscussion] = useState("");
  const [memberForm,setMemberForm] = useState(null);
  const [reassign,setReassign] = useState({});
  const [providers,setProviders] = useState(["codex","deepseek"]);
  const [liveStatus,setLiveStatus] = useState("connecting");
  const end = useRef(null);
  const active = data.room;
  const members = data.members || [];
  const availableProviders = data.providers?.length ? data.providers : defaultProviders;
  useEffect(() => {
    let live = true;
    let pendingTimer = null;
    let inflight = false;
    let queued = false;
    const poll = async () => {
      if (!live) return;
      if (inflight) { queued = true; return; }
      inflight = true;
      try {
        const next = await request("/api/state?room="+encodeURIComponent(room)+(showArchived?"&archived=1":""));
        if (live) setData(next);
      } catch(err) {
        if (live) setError(err.message);
      } finally {
        inflight = false;
        if (live && queued) { queued = false; poll(); }
      }
    };
    const schedulePoll = () => {
      if (pendingTimer) return;
      pendingTimer = setTimeout(() => { pendingTimer = null; poll(); }, 60);
    };
    poll();
    let es = null;
    if (typeof EventSource !== "undefined" && token) {
      es = new EventSource("/api/events?token=" + encodeURIComponent(token));
      es.addEventListener("ready", () => { if (live) setLiveStatus("live"); });
      es.addEventListener("update", () => { if (live) { setLiveStatus("live"); schedulePoll(); } });
      es.onerror = () => { if (live) setLiveStatus("reconnecting"); };
    } else {
      setLiveStatus("polling");
    }
    const fallback = setInterval(poll, 12000);
    return () => {
      live = false;
      clearInterval(fallback);
      clearTimeout(pendingTimer);
      if (es) es.close();
    };
  },[room,showArchived]);
  useEffect(() => { end.current?.scrollIntoView(); },[active?.id,data.messages?.at(-1)?.id]);

  async function action(message) {
    setError("");
    try {
      const answer=await request("/api/action",{room:active?.id,...message});
      if (answer.room) {
        setShowArchived(false);
        switchRoom(answer.room);
      }
      if (answer.deleted || Object.hasOwn(answer,"archived")) {
        setData(current=>({...current,room:null,rooms:current.rooms.filter(r=>r.id!==active?.id)}));
        switchRoom("");
      }
      return true;
    } catch(err) {setError(err.message);return false;}
  }
  function switchRoom(ident) {
    setRoom(ident);setComposer("");setLead(false);setIsolate(false);setRecipient("");setReviewer("");setSelected(null);setPanel("");
  }
  async function send() {
    const member=recipient || members[0]?.id;
    if (!composer.trim() || !member) return;
    if (await action({action:"message",body:composer,recipients:[member],lead,isolate:lead && isolate,reviewer:reviewer || null})) {
      setComposer("");setLead(false);setIsolate(false);
    }
  }
  function openNote(value) {
    setNote(value || {title:"",body:""});
    setPanel("notes");
  }
  function openNew() {
    setFolder(active?.cwd || data.projects[0]?.cwd || "");
    setTitle("");
    setPanel("new");
  }
  function openWorktree() {
    setFolder(data.worktreeParent || "");
    setPanel("worktree");
  }
  async function runWorktree(operation) {
    setGitSubmitting(true);
    try {
      if (await action({action:"worktree",operation,folder,root:data.root})) {
        setData(current=>({...current,gitJob:{state:"running",operation}}));
      }
    } finally {
      setGitSubmitting(false);
    }
  }
  const gitBusy = gitSubmitting || data.gitJob?.state==="running";
  async function browseFolder() {
    setPickingFolder(true);
    setError("");
    const pick={action:"choose_directory",room:active?.id,folder};
    try {
      let result=await request("/api/action",pick);
      while (result.selecting) {
        await new Promise(resolve=>setTimeout(resolve,250));
        result=await request("/api/action",{...pick,pending:true});
      }
      if (result.folder) setFolder(result.folder);
    } catch(err) {
      setError(err.message);
    } finally {
      setPickingFolder(false);
    }
  }
  async function cancelFolder() {
    try {
      await request("/api/action",{action:"choose_directory",room:active?.id,cancel:true});
    } catch(err) {
      setError(err.message);
    } finally {
      setPickingFolder(false);
    }
  }

  return <div className="desk">
    <aside className="sidebar">
      <div className="brand-row">
        <h1><span>◉</span> Agent Desk</h1>
        <span className={`live-dot live-${liveStatus}`} title={liveStatus==="live"?"SSE 实时连接":"等待重连"} />
      </div>
      <div className="sidebar-actions">
        <button className="primary wide" onClick={openNew}>＋ 新建会话</button>
        <button className="wide" onClick={()=>setPanel("diagnostics")}>⚙ Agent 体检</button>
      </div>
      <input placeholder="搜索会话" value={query} onChange={e=>setQuery(e.target.value)}/>
      <label className="archive-filter"><input type="checkbox" checked={showArchived} onChange={e=>{
        setShowArchived(e.target.checked);switchRoom("");
      }}/> 显示归档</label>
      <nav>{data.projects.map(project=>{
        const list=data.rooms.filter(r=>r.project===project.id && (r.name+" "+project.name).toLowerCase().includes(query.toLowerCase()));
        if (!list.length) return null;
        return <section key={project.id}><h3>{project.name}</h3>{list.map(room=><button key={room.id}
          className={active?.id===room.id?"room active":"room"} onClick={()=>switchRoom(room.id)}>{room.name}</button>)}</section>;
      })}</nav>
    </aside>
    <main>
      {active ? <>
        <header><div><h2>{active.name}</h2><small title={active.cwd}>{active.cwd}</small></div>
          <div className="buttons">
            {!active.archived && <><button onClick={openWorktree}>工作树</button>
              <button onClick={()=>action({action:"pause"})}>{data.paused?"继续派发":"暂停派发"}</button>
              <button onClick={()=>action({action:"stop"})}>停止</button></>}
            <button onClick={()=>setPanel("room-settings")}>会话管理</button>
          </div></header>
        <div className="members">{members.map(m=><button key={m.id} disabled={!!active.archived} onClick={()=>{
          setMemberForm({ ...m, connection:m.connection_mode, preset:m.native_preset || "" });
          setPanel("member");
        }}><i />{m.label}</button>)}
        {active.kind==="room" && !active.archived && <button onClick={()=>{setMemberForm({provider:"codex",label:""});setPanel("invite");}}>＋ 成员</button>}</div>
        <section className="timeline" aria-label="会话">
          {(data.messages || []).map(msg=>{
            const run=msg.run;
            const compact=msg.kind==="notice" || msg.kind==="handoff";
            return <article key={msg.id} className={compact?"notice":msg.kind==="user" || msg.kind==="plan"?"mine":""}>
              {!compact && <strong>{msg.author}{msg.meta?.to?.length ? "  →  "+msg.meta.to.join("、"):""}</strong>}
              {compact ? <p>{msg.body}</p>
                : (msg.body ? <MarkdownView text={msg.body} />
                  : <p>{run?.state==="running"?"正在等待回复…":""}</p>)}
              {run && <button className="quiet" onClick={()=>{setSelected(msg.id);setTab("details");}}>{labels[run.state]} · 执行详情</button>}
              {run?.error && <small className="warning">{run.error}</small>}
              {run && Object.values(run.detail?.approvals || {}).map(a=><div className="approval" key={a.id}>
                <p>{a.params?.command || a.params?.reason || "等待审批"}</p>
                {a.params?.decidable===false ? <small>请在原生应用审批</small> :
                <div className="buttons">
                  <button onClick={()=>action({action:"approve",run:run.id,request:a.id,allow:false})}>拒绝</button>
                  <button onClick={()=>action({action:"approve",run:run.id,request:a.id,allow:true})}>允许一次</button>
                </div>}
              </div>)}
            </article>;
          })}
          <span ref={end}/>
        </section>
        {!active.archived && <div className="compose">
          <div className="buttons">
            <label>{lead?"负责人":"发给"} <select value={recipient || members[0]?.id || ""} onChange={e=>setRecipient(e.target.value)}>
              {members.map(m=><option key={m.id} value={m.id}>{m.label}</option>)}</select></label>
            {members.length>1 && <label><input type="checkbox" checked={lead} onChange={e=>setLead(e.target.checked)}/> 负责人模式</label>}
            {lead && <label><input type="checkbox" checked={isolate} onChange={e=>setIsolate(e.target.checked)}/>
              子任务使用独立 Git 工作树</label>}
            {lead && <select aria-label="验收人" value={reviewer} onChange={e=>setReviewer(e.target.value)}>
              <option value="">负责人指定验收人</option>
              {members.map(m=><option key={m.id}>{m.label}</option>)}</select>}
          </div>
          <textarea placeholder="输入任务或消息" value={composer} onChange={e=>setComposer(e.target.value)}
            onKeyDown={e=>{if(e.ctrlKey && e.key==="Enter"){e.preventDefault();send();}}}/>
          <div className="compose-bottom"><small>Ctrl + Enter 发送</small><button className="primary" onClick={send} disabled={!composer.trim()}>发送</button></div>
        </div>}
      </> : <div className="welcome"><h2>{showArchived?"没有归档会话":"开始协作"}</h2>
        <p>首次使用建议先运行 Agent 体检，确认各平台 CLI 与登录状态。</p>
        <div className="buttons welcome-actions">
          <button className="primary" onClick={openNew}>新建会话</button>
          <button onClick={()=>setPanel("diagnostics")}>Agent 体检</button>
        </div></div>}
    </main>
    <aside className="side-panel">
      <div className="tabs">{[["tasks","任务"],["notes","记忆"],["details","记录"],["terminal","终端"]].map(([key,name])=>
        <button key={key} className={tab===key?"active":""} onClick={()=>setTab(key)}>{name}</button>)}</div>
      {active && tab==="tasks" && <>
        <h3>当前计划</h3>
        {(data.saved || []).length > 0 && <div className="status-card warning-card">
          <strong>计划已中断，可恢复</strong>
          <small>已完成子任务的成果会保留，仅恢复未完成回合。</small>
          <div className="buttons">{(data.saved || []).map(p=><button className="primary" key={p.root} onClick={()=>{
            const started=JSON.parse(p.runs).some(r=>r.state==="running");
            if (!started || confirm("已开始的回合可能留下改动。核对工作区后重试？")) action({action:"resume",root:p.root,allow_running:started});
          }}>恢复 #{p.root}</button>)}</div>
        </div>}
        {["failed","interrupted"].includes(data.verifier?.state) && <div className="status-card warning-card">
          <strong>自动验证未通过</strong>
          <small className="warning">{data.verifier.error || "项目检查失败，请查看执行详情。"}</small>
          <div className="buttons">
            <button className="primary" disabled={!!active.archived} onClick={()=>action({action:"retry_checks",root:data.root})}>重试自动验证</button>
            {data.planWorktree && <button onClick={()=>setPanel("plan-worktree")}>查看收拢成果</button>}
          </div>
        </div>}
        {data.planRejected && !data.planApplied && <div className="status-card warning-card">
          <strong>{data.reviewVerdict || "验收未通过"}</strong>
          {data.reviewFeedback && <small>{data.reviewFeedback.slice(0,220)}</small>}
          <small>可在下方选择相关子任务点击「重做并复验」或改派成员。</small>
        </div>}
        {data.planWorktree && data.planTargetStatus && !["ready","applied"].includes(data.planTargetStatus.state) && <div className="status-card warning-card">
          <strong>目标分支状态异常</strong>
          <small className="warning">{data.planTargetStatus.message}</small>
          {data.planTargetStatus.state==="branch_updated" && !data.planApplied &&
            <button className="primary" disabled={!!active.archived} onClick={()=>action({action:"reverify_latest",root:data.root})}>
              基于最新分支重新验证
            </button>}
        </div>}
        {data.planCanApply && !data.planApplied && <div className="status-card">
          <strong>验收通过，待确认合并</strong>
          <small>已通过自动验证与成员验收，可查看差异并合并到 {data.planWorktree?.base_branch}。</small>
          <button className="primary" onClick={()=>setPanel("plan-worktree")}>查看差异并合并</button>
        </div>}
        {!(data.tasks || []).length && <small>还没有分派任务。</small>}
        {(data.tasks || []).map(task=>{
          const canRepair = data.planWorktree && !data.planApplied && task.state==="completed" &&
            (data.verifier?.state==="failed" || data.planRejected);
          const canRetry = task.state==="failed" || canRepair;
          const targetMember = reassign[task.no] || task.member;
          return <article className="task" key={task.no}>
            <strong>#{task.no} {task.label}</strong><small>{task.blocked?"等待改派":labels[task.run_state==="running"?"running":task.state]}</small>
            <p>{task.body}</p>
            {task.workspace && <small className="task-workspace" title={task.workspace}>{task.workspace}</small>}
            {!!task.depends_on?.length && <small>依赖 {task.depends_on.map(no=>"#"+no).join("、")}</small>}
            {task.error && <small className="warning">{task.error}</small>}
            {canRetry && <div className="buttons task-actions">
              {members.length>1 && <select aria-label={`任务 #${task.no} 执行成员`} value={targetMember}
                onChange={e=>setReassign(current=>({...current,[task.no]:e.target.value}))}>
                {members.map(m=><option key={m.id} value={m.id}>{m.label}</option>)}
              </select>}
              <button disabled={!!active.archived} onClick={()=>action({
                action:"manage",root:data.root,number:task.no,operation:"retry",
                member:targetMember!==task.member?targetMember:undefined,
              })}>{canRepair?"重做并复验":(targetMember!==task.member?"改派重试":"重试")}</button>
            </div>}
          </article>;
        })}
        <div className="settings-links">
          <button onClick={()=>{setChecks(JSON.stringify(data.checks || [],null,2));setPanel("checks");}}>验收规则</button>
          <button onClick={()=>{setSetupCmd(data.setupCommand || "");setPanel("setup-cmd");}}>工作树初始化</button>
          {data.planWorktree && <button onClick={()=>setPanel("plan-worktree")}>查看收拢成果</button>}
          <button onClick={()=>{setBudget({rounds:data.budget?.rounds || 0,tokens:data.budget?.tokens || 0});setPanel("budget");}}>任务预算</button>
          {members.length>1 && <button onClick={()=>{setDiscussion("");setPanel("discussion");}}>成员讨论</button>}
        </div>
      </>}
      {active && tab==="notes" && <>
        <div className="buttons"><select value={scope} onChange={e=>setScope(e.target.value)}><option value="project">项目约定</option><option value="room">房间决策</option></select>
          <button onClick={()=>openNote()}>新建</button></div>
        {(data.notes?.[scope] || []).map(n=><button className="note-row" key={n.id} onClick={()=>openNote(n)}><strong>{n.title}</strong><small>{n.body.slice(0,90)}</small></button>)}
      </>}
      {active && tab==="details" && <>
        <h3>房间用量</h3>
        <small>{data.usage?.tokens?.toLocaleString() || 0} tokens · {data.usage?.known_tokens || 0} 个有用量回执</small>
        <small>已知费用 US$ {data.usage?.usd || 0} · 累计耗时 {data.usage?.seconds || 0} 秒</small>
        {(data.messages || []).filter(m=>m.id===selected && m.run).map(m=><div className="run-details" key={m.id}>
          <h3>{m.author}的执行记录</h3>
          {Object.values(m.run.detail?.commands || {}).map(c=><pre key={c.id}>{c.name}{"\n"}{c.output}</pre>)}
          {m.run.detail?.diff && <DiffViewer diff={m.run.detail.diff} />}
          {m.run.error && <p className="warning">{m.run.error}</p>}
        </div>)}
      </>}
      {active && tab==="terminal" && <TerminalTab roomId={active.id} cwd={active.cwd} request={request} />}
    </aside>
    {error && <div className="error" role="alert">{error}<button onClick={()=>setError("")}>关闭</button></div>}
    {panel && <div className="overlay"><section className="modal" role="dialog" aria-modal="true">
      {panel==="new" && <>
        <h2>新建会话</h2><label htmlFor="new-room-folder">工作目录</label>
        <div className="folder-field">
          <input id="new-room-folder" value={folder} onChange={e=>setFolder(e.target.value)} disabled={pickingFolder}/>
          <button type="button" onClick={browseFolder} disabled={pickingFolder}>浏览…</button>
        </div>
        {pickingFolder && <small role="status">已打开目录选择窗口，选好后这里会自动填入；点「取消」可放弃。</small>}
        <label>会话名称<input value={title} onChange={e=>setTitle(e.target.value)}/></label>
        <div className="buttons">{availableProviders.map(([id,name])=>
          <label key={id}><input type="checkbox" checked={providers.includes(id)} onChange={()=>setProviders(
            providers.includes(id)?providers.filter(p=>p!==id):[...providers,id])}/>{name}</label>)}</div>
        <button className="primary" disabled={pickingFolder || !title.trim() || !folder.trim() || !providers.length}
          onClick={()=>action({action:"new",title,folder,providers})}>创建</button>
      </>}
      {panel==="room-settings" && active && <>
        <h2>会话管理</h2><p>{active.name}</p>
        <div className="buttons">
          <button onClick={()=>action({action:"archive_room",archived:!active.archived})}>
            {active.archived?"恢复会话":"归档会话"}
          </button>
          <button className="danger-action" onClick={()=>setPanel("delete-room")}>删除会话</button>
        </div>
      </>}
      {panel==="delete-room" && active && <>
        <h2>删除会话</h2>
        <p>永久删除「{active.name}」的消息、任务和房间记忆。项目文件与各平台原生会话会保留。</p>
        <button className="danger-action" onClick={()=>action({action:"delete_room"})}>永久删除</button>
      </>}
      {panel==="diagnostics" && <DiagnosticsModal request={request} action={action} onClose={()=>setPanel("")} />}
      {panel==="setup-cmd" && <>
        <h2>工作树初始化命令</h2>
        <p>新建独立 Git 工作树时自动执行一次（例如安装依赖或复制 .env），留空表示不执行。</p>
        <input value={setupCmd} placeholder="例如：npm ci 或 copy ..\.env .env" onChange={e=>setSetupCmd(e.target.value)} />
        <div className="buttons">
          <button className="primary" onClick={async()=>{if(await action({action:"setup_command",command:setupCmd})) setPanel("");}}>保存</button>
        </div>
      </>}
      {panel==="plan-worktree" && data.planWorktree && <>
        <h2>收拢成果</h2>
        <p>目标分支 {data.planWorktree.base_branch} · 基线 {data.planWorktree.base?.slice(0,8)}</p>
        {data.verifier?.error && <p className="warning">{data.verifier.error}</p>}
        {data.reviewVerdict && <p className={data.planRejected?"warning":""}>验收结论：{data.reviewVerdict}</p>}
        {data.planRejected && data.reviewFeedback && <div className="worktree-diff"><MarkdownView text={data.reviewFeedback} /></div>}
        {data.planTargetStatus && !["ready","applied"].includes(data.planTargetStatus.state) &&
          <p className="warning">{data.planTargetStatus.message}</p>}
        {data.verifier?.detail?.workspace && <small className="task-workspace">{data.verifier.detail.workspace}</small>}
        {Object.values(data.verifier?.detail?.commands || {}).length > 0 && <div className="worktree-diff">
          <h3>自动检查回执</h3>
          {Object.values(data.verifier.detail.commands).map(c=><pre key={c.id}>{c.name} (exit {c.exit ?? "-"}){"\n"}{c.output}</pre>)}
        </div>}
        {data.verifier?.detail?.diff && <div className="worktree-diff"><h3>候选提交差异</h3><DiffViewer diff={data.verifier.detail.diff} /></div>}
        {data.planApplied && <p>已合并 · {data.planApplied}</p>}
        {data.gitJob?.operation==="apply_plan" && data.gitJob.state==="failed" &&
          <p className="warning">{data.gitJob.error}</p>}
        {data.gitJob?.operation==="cleanup_plan" && data.gitJob.state==="completed" &&
          <p>已清理工作树 {data.gitJob.value.removed_worktrees} 个、分支 {data.gitJob.value.removed_branches} 个。</p>}
        {data.gitJob?.operation==="cleanup_plan" && data.gitJob.state==="failed" &&
          <p className="warning">{data.gitJob.error}</p>}
        <div className="buttons">
          {["failed","interrupted"].includes(data.verifier?.state) && !data.planApplied &&
            <button disabled={!!active?.archived} onClick={()=>{setPanel("");action({action:"retry_checks",root:data.root});}}>重试自动验证</button>}
          {data.planTargetStatus?.state==="branch_updated" && !data.planApplied &&
            <button className="primary" disabled={!!active?.archived} onClick={()=>{setPanel("");action({action:"reverify_latest",root:data.root});}}>
              基于最新分支重新验证
            </button>}
          {data.planCanApply && !data.planApplied && <button className="primary" disabled={gitBusy || !!active?.archived}
            onClick={()=>setPanel("apply-plan")}>合并已验收成果</button>}
          {data.planWorktreeInfo?.count > 0 && <button disabled={gitBusy || !!active?.archived}
            onClick={()=>{if(confirm(`清理本次计划的 ${data.planWorktreeInfo.worktrees.length} 个工作树和 ${data.planWorktreeInfo.branches.length} 个临时分支？`)) runWorktree("cleanup_plan");}}>
            清理工作树 ({data.planWorktreeInfo.count})
          </button>}
        </div>
      </>}
      {panel==="apply-plan" && data.planCanApply && <>
        <h2>合并已验收成果</h2>
        <p>将已验证的提交应用到 {data.planWorktree.base_branch}。</p>
        <button className="primary" onClick={()=>{setPanel("plan-worktree");runWorktree("apply_plan");}}>确认合并</button>
      </>}
      {panel==="worktree" && active && <>
        <h2>Git 工作树</h2>
        {data.worktree ? <>
          <p>{data.worktree.branch} → {data.worktree.base_branch}</p>
          <div className="buttons">
            <button disabled={gitBusy} onClick={()=>runWorktree("review")}>查看差异</button>
            <button disabled={gitBusy} onClick={()=>setPanel("commit-worktree")}>提交更改</button>
            <button disabled={gitBusy} onClick={()=>setPanel("merge-worktree")}>验证并合并</button>
          </div>
        </> : <>
          <label htmlFor="worktree-folder">存放目录</label>
          <div className="folder-field">
            <input id="worktree-folder" value={folder} onChange={e=>setFolder(e.target.value)} disabled={gitBusy || pickingFolder}/>
            <button type="button" onClick={browseFolder} disabled={gitBusy || pickingFolder}>浏览…</button>
          </div>
          <button className="primary" disabled={gitBusy || pickingFolder || !folder.trim()}
            onClick={()=>runWorktree("create")}>新建工作树会话</button>
        </>}
        {data.gitRemote?.is_git && <div className="status-card">
          <strong>当前仓库 · {data.gitRemote.branch || "detached"}</strong>
          {data.gitRemote.remote_url ? <small className="task-workspace">{data.gitRemote.remote_url}</small>
            : <small>未配置 origin 远端仓库</small>}
          <div className="buttons">
            {data.gitRemote.remote_url && <button disabled={gitBusy} onClick={()=>runWorktree("push")}>推送分支到 origin</button>}
            {data.gitRemote.pr_url && <a className="btn-link" href={data.gitRemote.pr_url} target="_blank" rel="noreferrer">打开 PR 页面 ↗</a>}
          </div>
        </div>}
        {gitBusy && <p role="status">正在执行工作树操作…</p>}
        {data.gitJob?.state==="failed" && <p className="warning">{data.gitJob.error}</p>}
        {data.gitJob?.state==="completed" && data.gitJob.operation==="push" &&
          <p>已推送 {data.gitJob.value.branch}{data.gitJob.value.pr_url && <> · <a href={data.gitJob.value.pr_url} target="_blank" rel="noreferrer">创建 PR ↗</a></>}</p>}
        {data.gitJob?.state==="completed" && data.gitJob.operation==="create" &&
          <button onClick={()=>switchRoom(data.gitJob.value)}>打开新工作树会话</button>}
        {data.gitJob?.state==="completed" && ["commit","merge"].includes(data.gitJob.operation) &&
          <p>{data.gitJob.operation==="commit"?"工作树已提交":"已验证并合并"} · {data.gitJob.value}</p>}
        {data.gitJob?.state==="completed" && data.gitJob.operation==="review" && <div className="worktree-diff">
          <h3>暂存与未提交的文件</h3><pre>{data.gitJob.value.status || "工作树干净"}</pre>
          {data.gitJob.value.uncommitted && <><h3>未提交差异</h3><DiffViewer diff={data.gitJob.value.uncommitted} /></>}
          {data.gitJob.value.committed && <><h3>相对目标分支的已提交差异</h3><DiffViewer diff={data.gitJob.value.committed} /></>}
        </div>}
      </>}
      {["commit-worktree","merge-worktree"].includes(panel) && data.worktree && <>
        <h2>{panel==="commit-worktree"?"提交工作树":"验证并合并"}</h2>
        <p>{panel==="commit-worktree"?"将此工作树中所有未忽略的更改提交到当前分支。":
          "合并到 "+data.worktree.base_branch+" 前，在临时工作树运行 "+data.checksToMerge+" 条项目验收规则及 Git 差异检查。"}</p>
        <button className="primary" onClick={()=>{
          const operation=panel==="commit-worktree"?"commit":"merge";
          setPanel("worktree");runWorktree(operation);
        }}>确认{panel==="commit-worktree"?"提交":"合并"}</button>
      </>}
      {panel==="notes" && note && <>
        <h2>{scope==="project"?"项目约定":"房间决策"}</h2>
        <label>标题<input value={note.title} onChange={e=>setNote({...note,title:e.target.value})}/></label>
        <label>正文<textarea value={note.body} onChange={e=>setNote({...note,body:e.target.value})}/></label>
        <div className="buttons">
          {note.id && <button onClick={async()=>{if(confirm("删除此条记忆？") && await action({action:"delete_note",scope,note:note.id,revision:note.updated})) setPanel("");}}>删除</button>}
          <button className="primary" onClick={async()=>{if(await action({action:"save_note",scope,note:note.id,revision:note.updated,title:note.title,body:note.body})) setPanel("");}}>保存</button>
        </div>
      </>}
      {panel==="invite" && memberForm && <>
        <h2>邀请成员</h2>
        <label>平台<select value={memberForm.provider} onChange={e=>setMemberForm({...memberForm,provider:e.target.value})}>
          {availableProviders.map(([id,name])=><option key={id} value={id}>{name}</option>)}
        </select></label>
        <label>房间昵称<input value={memberForm.label} onChange={e=>setMemberForm({...memberForm,label:e.target.value})}/></label>
        <button className="primary" onClick={async()=>{if(await action({action:"add_member",provider:memberForm.provider,label:memberForm.label})) setPanel("");}}>邀请</button>
      </>}
      {panel==="member" && memberForm && <>
        <h2>{memberForm.label} · 成员设置</h2>
        {memberForm.native_title && <small>当前原生会话 {memberForm.native_title}</small>}
        <ModelPicker key={memberForm.id+":"+memberForm.connection} room={active.id} member={memberForm}
          onChange={model=>setMemberForm({...memberForm,model})}
          onLogin={()=>action({action:"native_login",member:memberForm.id})}/>
        {memberForm.provider==="deepseek" && <label>运行方式<select value={memberForm.connection}
          onChange={e=>setMemberForm({...memberForm,connection:e.target.value,approval:"never",model:""})}>
          <option value="desktop">DSH Desktop</option><option value="headless">DSH Headless</option>
        </select></label>}
        {(memberForm.provider!=="deepseek" || memberForm.connection!=="desktop") &&
          <label>执行权限<select value={memberForm.mode} onChange={e=>setMemberForm({...memberForm,mode:e.target.value})}>
            {Object.entries(modes).filter(([key])=>!["workbuddy","antigravity"].includes(memberForm.provider) || key!=="danger-full-access")
              .map(([key,label])=><option key={key} value={key}>{memberForm.provider==="antigravity" && key==="read-only"?"规划模式":label}</option>)}
          </select></label>}
        {["codex","trae"].includes(memberForm.provider) && <label>审批<select value={memberForm.approval}
          onChange={e=>setMemberForm({...memberForm,approval:e.target.value})}>
          {Object.entries(approvals).map(([key,label])=><option key={key} value={key}>{label}</option>)}
        </select></label>}
        {memberForm.provider==="deepseek" && memberForm.connection==="desktop" &&
          <label>DSH 原生预设<input placeholder="留空跟随原生会话" value={memberForm.preset}
            onChange={e=>setMemberForm({...memberForm,preset:e.target.value})}/></label>}
        {memberForm.connection==="desktop" && <label><input type="checkbox" checked={!!memberForm.reset_native}
          onChange={e=>setMemberForm({...memberForm,reset_native:e.target.checked})}/> 下次建立新的原生会话</label>}
        <div className="buttons">
          <button className="primary" onClick={async()=>{const m=memberForm;
            if(await action({action:"member_settings",member:m.id,mode:m.mode,approval:m.approval,
              preset:m.preset,model:m.model.trim(),connection:m.connection,reset_native:m.reset_native})) setPanel("");
          }}>保存</button>
          {members.length>1 && <button onClick={async()=>{if(confirm("移出该成员？") &&
            await action({action:"remove_member",member:memberForm.id})) setPanel("");}}>移出房间</button>}
        </div>
      </>}
      {panel==="budget" && <>
        <h2>{data.root ? "当前计划预算" : "项目默认预算"}</h2>
        <label>模型调用次数上限<input type="number" min="0" max="1000" value={budget.rounds}
          onChange={e=>setBudget({...budget,rounds:e.target.value})}/></label>
        <label>已报告 Token 上限<input type="number" min="0" max="1000000000" value={budget.tokens}
          onChange={e=>setBudget({...budget,tokens:e.target.value})}/></label>
        <small>填 0 表示不限。达到上限后暂停后续派发。</small>
        <button className="primary" onClick={async()=>{if(await action({action:"budget",root:data.root,
          rounds:Number(budget.rounds),tokens:Number(budget.tokens)})) setPanel("");}}>保存</button>
      </>}
      {panel==="discussion" && <>
        <h2>开启成员讨论</h2>
        <label>首位回应成员<select value={recipient || members[0]?.id} onChange={e=>setRecipient(e.target.value)}>
          {members.map(m=><option key={m.id} value={m.id}>{m.label}</option>)}</select></label>
        <label>讨论题目<textarea value={discussion} onChange={e=>setDiscussion(e.target.value)}/></label>
        <button className="primary" disabled={!discussion.trim()} onClick={async()=>{if(await action({
          action:"discuss",body:discussion,first:recipient || members[0]?.id})) setPanel("");}}>开始</button>
      </>}
      {panel==="checks" && <>
        <h2>项目验收规则</h2><textarea value={checks} onChange={e=>setChecks(e.target.value)}/>
        <button className="primary" onClick={async()=>{try{if(await action({action:"checks",checks:JSON.parse(checks)})) setPanel("");}catch(err){setError(err.message);}}}>保存</button>
      </>}
      {panel!=="diagnostics" && <button className="quiet" onClick={()=>{if(panel==="new" && pickingFolder) cancelFolder(); else setPanel("");}}>取消</button>}
    </section></div>}
  </div>;
}

createRoot(document.getElementById("root")).render(<App/>);
