import React, {useMemo, useState} from "react";

function renderInline(text) {
  const parts = [];
  const regex = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\[[^\]]+\]\(https?:\/\/[^)\s]+\))/g;
  let last = 0;
  let match;
  let key = 0;
  while ((match = regex.exec(text)) !== null) {
    if (match.index > last) parts.push(text.slice(last, match.index));
    const token = match[0];
    if (token.startsWith("`")) {
      parts.push(<code className="inline-code" key={key++}>{token.slice(1, -1)}</code>);
    } else if (token.startsWith("**")) {
      parts.push(<strong key={key++}>{token.slice(2, -2)}</strong>);
    } else {
      const m = token.match(/^\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)$/);
      if (m) {
        parts.push(<a key={key++} href={m[2]} target="_blank" rel="noreferrer">{m[1]}</a>);
      } else {
        parts.push(token);
      }
    }
    last = regex.lastIndex;
  }
  if (last < text.length) parts.push(text.slice(last));
  return parts;
}

function CodeBlock({lang, code}) {
  const [copied, setCopied] = useState(false);
  async function copy() {
    try {
      await navigator.clipboard.writeText(code);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      setCopied(false);
    }
  }
  return <div className="code-block">
    <div className="code-head">
      <span>{lang || "text"}</span>
      <button type="button" className="quiet copy-btn" onClick={copy}>{copied ? "已复制" : "复制"}</button>
    </div>
    <pre><code>{code}</code></pre>
  </div>;
}

export function MarkdownView({text}) {
  const blocks = useMemo(() => {
    const src = String(text || "").replace(/\r\n/g, "\n");
    if (!src) return [];
    const out = [];
    const fence = /```([\w.+-]*)\n([\s\S]*?)```/g;
    let last = 0;
    let m;
    while ((m = fence.exec(src)) !== null) {
      if (m.index > last) out.push({type: "prose", content: src.slice(last, m.index)});
      out.push({type: "code", lang: m[1], content: m[2].replace(/\n$/, "")});
      last = fence.lastIndex;
    }
    if (last < src.length) out.push({type: "prose", content: src.slice(last)});
    return out;
  }, [text]);

  function renderProse(content, blockIdx) {
    const lines = content.split("\n");
    const nodes = [];
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (!line.trim()) { i++; continue; }
      const heading = line.match(/^(#{1,3})\s+(.+)$/);
      if (heading) {
        const level = heading[1].length;
        const Tag = level === 1 ? "h4" : level === 2 ? "h5" : "h6";
        nodes.push(<Tag className="md-h" key={`${blockIdx}-${i}`}>{renderInline(heading[2])}</Tag>);
        i++; continue;
      }
      if (line.startsWith("> ")) {
        const quoteLines = [];
        while (i < lines.length && lines[i].startsWith("> ")) {
          quoteLines.push(lines[i].slice(2));
          i++;
        }
        nodes.push(<blockquote className="md-quote" key={`${blockIdx}-q-${i}`}>{renderInline(quoteLines.join("\n"))}</blockquote>);
        continue;
      }
      if (/^\s*[-*]\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*[-*]\s+/, ""));
          i++;
        }
        nodes.push(<ul className="md-list" key={`${blockIdx}-ul-${i}`}>{items.map((it, idx) => <li key={idx}>{renderInline(it)}</li>)}</ul>);
        continue;
      }
      if (/^\s*\d+\.\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*\d+\.\s+/, ""));
          i++;
        }
        nodes.push(<ol className="md-list" key={`${blockIdx}-ol-${i}`}>{items.map((it, idx) => <li key={idx}>{renderInline(it)}</li>)}</ol>);
        continue;
      }
      if (line.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
        const splitRow = r => r.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(c => c.trim());
        const head = splitRow(line);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
          rows.push(splitRow(lines[i]));
          i++;
        }
        nodes.push(<div className="md-table-wrap" key={`${blockIdx}-tbl-${i}`}>
          <table className="md-table">
            <thead><tr>{head.map((h, hi) => <th key={hi}>{renderInline(h)}</th>)}</tr></thead>
            <tbody>{rows.map((r, ri) => <tr key={ri}>{r.map((c, ci) => <td key={ci}>{renderInline(c)}</td>)}</tr>)}</tbody>
          </table>
        </div>);
        continue;
      }
      const para = [];
      while (i < lines.length && lines[i].trim() && !/^(#{1,3}\s+|>\s+|\s*[-*]\s+|\s*\d+\.\s+)/.test(lines[i])) {
        para.push(lines[i]);
        i++;
      }
      nodes.push(<p key={`${blockIdx}-p-${i}`}>{renderInline(para.join("\n"))}</p>);
    }
    return nodes;
  }

  return <div className="md-body">
    {blocks.map((b, idx) => b.type === "code"
      ? <CodeBlock key={idx} lang={b.lang} code={b.content} />
      : <React.Fragment key={idx}>{renderProse(b.content, idx)}</React.Fragment>)}
  </div>;
}

function parseDiffFiles(raw) {
  const text = String(raw || "").replace(/\r\n/g, "\n");
  if (!text.trim()) return [];
  const lines = text.split("\n");
  const files = [];
  let current = null;
  for (const line of lines) {
    if (line.startsWith("diff --git ")) {
      const m = line.match(/^diff --git a\/(.+?) b\/(.+)$/);
      current = {name: m ? m[2] : line.slice(11), added: 0, removed: 0, lines: []};
      files.push(current);
      continue;
    }
    if (!current) {
      current = {name: "变更差异", added: 0, removed: 0, lines: []};
      files.push(current);
    }
    if (line.startsWith("+") && !line.startsWith("+++")) current.added++;
    else if (line.startsWith("-") && !line.startsWith("---")) current.removed++;
    current.lines.push(line);
  }
  return files;
}

export function DiffViewer({diff}) {
  const files = useMemo(() => parseDiffFiles(diff), [diff]);
  const [collapsed, setCollapsed] = useState({});
  if (!files.length) return <small>没有可展示的代码差异。</small>;
  const totalAdd = files.reduce((s, f) => s + f.added, 0);
  const totalDel = files.reduce((s, f) => s + f.removed, 0);
  const toggleAll = value => {
    const next = {};
    files.forEach((_, idx) => { next[idx] = value; });
    setCollapsed(next);
  };
  return <div className="diff-viewer">
    <div className="diff-summary">
      <span>共 {files.length} 个文件 · <b className="diff-add-stat">+{totalAdd}</b> <b className="diff-del-stat">-{totalDel}</b></span>
      <div className="buttons">
        <button type="button" className="quiet" onClick={() => toggleAll(false)}>全部展开</button>
        <button type="button" className="quiet" onClick={() => toggleAll(true)}>全部折叠</button>
      </div>
    </div>
    {files.map((file, idx) => {
      const isCollapsed = !!collapsed[idx];
      return <div className="diff-file" key={`${file.name}-${idx}`}>
        <button type="button" className="diff-file-head" onClick={() => setCollapsed(c => ({...c, [idx]: !c[idx]}))}>
          <span className="diff-file-name">{isCollapsed ? "▸" : "▾"} {file.name}</span>
          <span className="diff-file-stats">
            <b className="diff-add-stat">+{file.added}</b> <b className="diff-del-stat">-{file.removed}</b>
          </span>
        </button>
        {!isCollapsed && <div className="diff-code">
          {file.lines.map((line, li) => {
            const cls = line.startsWith("@@") ? "diff-hunk"
              : (line.startsWith("+") && !line.startsWith("+++")) ? "diff-add"
              : (line.startsWith("-") && !line.startsWith("---")) ? "diff-del"
              : (line.startsWith("+++") || line.startsWith("---") || line.startsWith("index ")) ? "diff-meta" : "";
            return <div key={li} className={`diff-line ${cls}`}>{line || " "}</div>;
          })}
        </div>}
      </div>;
    })}
  </div>;
}

export function DiagnosticsModal({request, action, onClose}) {
  const [loading, setLoading] = useState(true);
  const [items, setItems] = useState([]);
  const [acpCmd, setAcpCmd] = useState("");
  const [cliPaths, setCliPaths] = useState({});
  const [editing, setEditing] = useState({});
  const [err, setErr] = useState("");
  const [saving, setSaving] = useState(false);
  const configurable = new Set(["codex", "claude", "deepseek", "trae", "antigravity"]);

  async function load() {
    setLoading(true);
    setErr("");
    try {
      const res = await request("/api/diagnostics");
      setItems(res.agents || []);
      setAcpCmd(res.acpCommand || "");
      setCliPaths(res.cliPaths || {});
    } catch (e) {
      setErr(e.message);
    } finally {
      setLoading(false);
    }
  }

  React.useEffect(() => { load(); }, []);

  async function saveAcp() {
    setSaving(true);
    if (await action({action: "acp_settings", command: acpCmd})) {
      await load();
    }
    setSaving(false);
  }

  async function savePath(provider) {
    setSaving(true);
    if (await action({action: "cli_path", provider, path: cliPaths[provider] || ""})) {
      setEditing(cur => ({...cur, [provider]: false}));
      await load();
    }
    setSaving(false);
  }

  const readyCount = items.filter(i => i.ready).length;
  return <>
    <h2>Agent 环境体检</h2>
    <p>检测本机已接入的 Agent CLI、桌面桥接与就绪状态（当前就绪 {readyCount}/{items.length || 7}）。</p>
    {err && <p className="warning">{err}</p>}
    {loading ? <small role="status">正在检测本机 Agent 环境…</small> : <div className="diag-list">
      {items.map(item => {
        const canConfig = configurable.has(item.provider);
        const showInput = canConfig && (!item.installed || editing[item.provider]);
        return <div key={item.provider} className={`diag-item ${item.ready ? "diag-ok" : "diag-warn"}`}>
          <div className="diag-row">
            <strong>{item.label}</strong>
            <span className={`badge ${item.ready ? "badge-ok" : "badge-warn"}`}>{item.status}</span>
          </div>
          {item.binary && <small className="task-workspace">{item.binary}</small>}
          {item.hint && <small>{item.hint}</small>}
          <div className="buttons">
            {item.can_login && <button type="button" className="quiet"
              onClick={() => action({action: "provider_login", provider: item.provider})}>打开登录终端</button>}
            {canConfig && !showInput && <button type="button" className="quiet"
              onClick={() => setEditing(cur => ({...cur, [item.provider]: true}))}>自定义 CLI 路径</button>}
          </div>
          {showInput && <div className="folder-field">
            <input value={cliPaths[item.provider] || ""} placeholder="输入可执行文件完整路径（留空恢复自动检测）"
              onChange={e => setCliPaths(cur => ({...cur, [item.provider]: e.target.value}))} />
            <button type="button" disabled={saving} onClick={() => savePath(item.provider)}>保存路径</button>
          </div>}
        </div>;
      })}
    </div>}
    <label>通用 ACP 启动命令（可选）
      <input value={acpCmd} placeholder="例如：opencode acp 或自定义 ACP CLI 命令"
        onChange={e => setAcpCmd(e.target.value)} />
    </label>
    <div className="buttons">
      <button type="button" className="primary" disabled={saving} onClick={saveAcp}>保存 ACP 命令</button>
      <button type="button" disabled={loading} onClick={load}>重新检测</button>
      <button type="button" className="quiet" onClick={onClose}>关闭</button>
    </div>
  </>;
}

export function TerminalTab({roomId, cwd, request}) {
  const [cmd, setCmd] = useState("");
  const [running, setRunning] = useState(false);
  const [history, setHistory] = useState([]);
  const [err, setErr] = useState("");

  async function run(command) {
    const value = (command ?? cmd).trim();
    if (!value || running) return;
    setRunning(true);
    setErr("");
    try {
      const res = await request("/api/action", {action: "terminal", room: roomId, command: value});
      setHistory(prev => [res, ...prev].slice(0, 15));
      if (command === undefined) setCmd("");
    } catch (e) {
      setErr(e.message);
    } finally {
      setRunning(false);
    }
  }

  return <div className="terminal-panel">
    <h3>工作区快捷终端</h3>
    <small className="task-workspace" title={cwd}>{cwd}</small>
    <div className="buttons">
      <button type="button" className="quiet" disabled={running} onClick={() => run("git status -sb")}>git status</button>
      <button type="button" className="quiet" disabled={running} onClick={() => run("git log -n 5 --oneline")}>git log</button>
      <button type="button" className="quiet" disabled={running} onClick={() => run("git branch -a")}>git branch</button>
    </div>
    <div className="folder-field">
      <input placeholder="输入单条命令后回车" value={cmd} disabled={running}
        onChange={e => setCmd(e.target.value)}
        onKeyDown={e => { if (e.key === "Enter") { e.preventDefault(); run(); } }} />
      <button type="button" className="primary" disabled={running || !cmd.trim()} onClick={() => run()}>运行</button>
    </div>
    {err && <small className="warning">{err}</small>}
    {running && <small role="status">正在执行命令…</small>}
    <div className="term-history">
      {history.map((item, idx) => <div className="term-entry" key={idx}>
        <div className="term-head">
          <code>$ {item.command}</code>
          <span className={item.exit === 0 ? "badge badge-ok" : "badge badge-warn"}>exit {item.exit}</span>
        </div>
        <pre>{item.output || "（无输出）"}</pre>
      </div>)}
    </div>
  </div>;
}
