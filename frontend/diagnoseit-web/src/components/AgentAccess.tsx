import React, { useCallback, useEffect, useState } from 'react';
import { apiService } from '../services/api';
import type { AgentAccessInfo, AgentToken } from '../services/api';
import { useToast } from '../contexts/ToastContext';
import { apiErrorMessage } from '../utils/apiErrors';
import { copyText } from '../utils/clipboard';
import { IconCopy, IconTrash } from './Icons';

const EXPIRY_OPTIONS: Array<{ label: string; days: number | null }> = [
  { label: '30 days', days: 30 },
  { label: '90 days', days: 90 },
  { label: '1 year', days: 365 },
  { label: '7 days', days: 7 },
  { label: 'Never', days: null },
];

const formatDate = (value: string | null) => (value ? new Date(value).toLocaleString() : 'Never');

/** Ready-to-paste client set-ups for the MCP endpoint, shown with a freshly created key. */
function clientSnippets(url: string, key: string): Array<{ label: string; text: string }> {
  return [
    {
      label: 'Claude Code',
      text: `claude mcp add --transport http diagnoseit ${url} --header "Authorization: Bearer ${key}"`,
    },
    {
      label: 'Cursor, VS Code, and other clients (JSON)',
      text: JSON.stringify(
        { mcpServers: { diagnoseit: { type: 'http', url, headers: { Authorization: `Bearer ${key}` } } } },
        null,
        2,
      ),
    },
    {
      label: 'Claude Desktop (through mcp-remote)',
      text: JSON.stringify(
        {
          mcpServers: {
            diagnoseit: {
              command: 'npx',
              args: ['-y', 'mcp-remote', url, '--header', `Authorization: Bearer ${key}`],
            },
          },
        },
        null,
        2,
      ),
    },
  ];
}

const AgentAccess: React.FC = () => {
  const { toast, confirm } = useToast();
  const [info, setInfo] = useState<AgentAccessInfo | null>(null);
  const [tokens, setTokens] = useState<AgentToken[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [name, setName] = useState('');
  const [canWrite, setCanWrite] = useState(false);
  const [expiry, setExpiry] = useState<number | null>(90);
  const [creating, setCreating] = useState(false);
  const [created, setCreated] = useState<(AgentToken & { key: string }) | null>(null);

  const endpoint = `${window.location.origin}${info?.endpoint_path ?? '/mcp'}`;

  const refresh = useCallback(async () => {
    try {
      const [nextInfo, nextTokens] = await Promise.all([apiService.getAgentAccessInfo(), apiService.getAgentTokens()]);
      setInfo(nextInfo);
      setTokens(nextTokens);
      setError('');
    } catch (err) {
      setError(apiErrorMessage(err, 'Could not load agent access'));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  const copy = async (text: string, what: string) => {
    toast((await copyText(text)) ? `${what} copied` : 'Could not copy; select the text and copy it instead', 'info');
  };

  const create = async (event: React.FormEvent) => {
    event.preventDefault();
    if (canWrite && !(await confirm(
      'Agents using this token will be able to add, change, and delete your symptoms, results, and medicines. Continue?',
    ))) {
      return;
    }
    setCreating(true);
    try {
      const token = await apiService.createAgentToken({ name: name.trim(), can_write: canWrite, expires_in_days: expiry });
      setCreated(token);
      setName('');
      setCanWrite(false);
      await refresh();
    } catch (err) {
      toast(apiErrorMessage(err, 'Could not create the token'), 'error');
    } finally {
      setCreating(false);
    }
  };

  const revoke = async (token: AgentToken) => {
    if (!(await confirm(`Revoke "${token.name}"? Agents using it lose access immediately.`))) return;
    try {
      await apiService.revokeAgentToken(token.id);
      if (created?.id === token.id) setCreated(null);
      toast(`"${token.name}" revoked`, 'success');
      await refresh();
    } catch (err) {
      toast(apiErrorMessage(err, 'Could not revoke the token'), 'error');
    }
  };

  const readTools = info?.tools.filter(tool => !tool.write) ?? [];
  const writeTools = info?.tools.filter(tool => tool.write) ?? [];

  return (
    <div className="stack animate-fade-in">
      <div className="page-header">
        <div>
          <p className="eyebrow">Your records only</p>
          <h1 className="page-title">Agent access (MCP)</h1>
          <p className="page-subtitle">
            Let an AI agent such as Claude, ChatGPT, or Cursor read your health records through the Model Context
            Protocol. Each token gives one agent access to your own data, and you can revoke it at any time.
          </p>
        </div>
      </div>

      <div className="card stack">
        <h2 style={{ fontSize: 'var(--font-lg)' }}>Server address</h2>
        <div className="row" style={{ gap: 'var(--space-2)', flexWrap: 'wrap' }}>
          <code style={{ wordBreak: 'break-all' }}>{endpoint}</code>
          <button type="button" className="btn btn-secondary btn-sm" onClick={() => copy(endpoint, 'Address')}>
            <IconCopy size={14} /> Copy
          </button>
        </div>
        <p className="form-hint">
          Streamable HTTP transport. The agent sends its token as <code>Authorization: Bearer &lt;token&gt;</code>. What
          the agent reads is sent to whoever runs that agent's model, without the redaction the built-in AI features
          apply, so connect only agents you trust with your records.
        </p>
      </div>

      {created && (
        <div className="card stack" style={{ border: '1px solid var(--accent-success, #22c55e)' }}>
          <h2 style={{ fontSize: 'var(--font-lg)' }}>Token for "{created.name}"</h2>
          <p className="form-hint">Copy it now: it is not shown again. Anyone with it can read your records.</p>
          <div className="row" style={{ gap: 'var(--space-2)', flexWrap: 'wrap' }}>
            <code style={{ wordBreak: 'break-all' }}>{created.key}</code>
            <button type="button" className="btn btn-primary btn-sm" onClick={() => copy(created.key, 'Token')}>
              <IconCopy size={14} /> Copy token
            </button>
          </div>
          {clientSnippets(endpoint, created.key).map(snippet => (
            <div key={snippet.label} className="stack" style={{ gap: 'var(--space-2)' }}>
              <div className="row-between">
                <strong style={{ fontSize: 'var(--font-sm)' }}>{snippet.label}</strong>
                <button type="button" className="btn btn-secondary btn-sm" onClick={() => copy(snippet.text, snippet.label)}>
                  <IconCopy size={14} /> Copy
                </button>
              </div>
              <pre style={{ whiteSpace: 'pre-wrap', wordBreak: 'break-all', fontSize: 'var(--font-xs)', margin: 0 }}>
                {snippet.text}
              </pre>
            </div>
          ))}
          <div>
            <button type="button" className="btn btn-secondary" onClick={() => setCreated(null)}>Done</button>
          </div>
        </div>
      )}

      <form className="card stack" onSubmit={create}>
        <h2 style={{ fontSize: 'var(--font-lg)' }}>New token</h2>
        <div className="grid-2">
          <div className="form-group">
            <label className="form-label" htmlFor="agent-token-name">Agent name</label>
            <input
              id="agent-token-name"
              className="form-input"
              value={name}
              maxLength={100}
              placeholder="e.g. Claude on my laptop"
              onChange={e => setName(e.target.value)}
              required
            />
          </div>
          <div className="form-group">
            <label className="form-label" htmlFor="agent-token-expiry">Expires after</label>
            <select
              id="agent-token-expiry"
              className="form-input"
              value={expiry === null ? 'never' : String(expiry)}
              onChange={e => setExpiry(e.target.value === 'never' ? null : Number(e.target.value))}
            >
              {EXPIRY_OPTIONS.map(option => (
                <option key={option.label} value={option.days === null ? 'never' : String(option.days)}>
                  {option.label}
                </option>
              ))}
            </select>
          </div>
        </div>
        <label className="row" style={{ gap: 'var(--space-2)', width: 'fit-content', alignItems: 'flex-start' }}>
          <input type="checkbox" checked={canWrite} onChange={e => setCanWrite(e.target.checked)} style={{ marginTop: 3 }} />
          <span>
            Allow changes
            <span className="form-hint" style={{ display: 'block' }}>
              Lets the agent log and update symptoms, add or correct test results and medicines, delete them, and
              update your health summary. Without it the agent can only read.
            </span>
          </span>
        </label>
        <div>
          <button type="submit" className="btn btn-primary" disabled={creating || !name.trim()}>
            {creating ? <><span className="spinner" /> Creating…</> : 'Create token'}
          </button>
        </div>
      </form>

      <div className="card stack">
        <h2 style={{ fontSize: 'var(--font-lg)' }}>Your tokens</h2>
        {loading ? (
          <div className="spinner" />
        ) : error ? (
          <p className="form-error">{error}</p>
        ) : tokens.length === 0 ? (
          <p className="form-hint">No agent has access yet.</p>
        ) : (
          tokens.map(token => (
            <div key={token.id} className="row-between" style={{ flexWrap: 'wrap', gap: 'var(--space-3)' }}>
              <div>
                <div className="row" style={{ gap: 'var(--space-2)', flexWrap: 'wrap' }}>
                  <strong>{token.name}</strong>
                  <code style={{ fontSize: 'var(--font-xs)' }}>{token.prefix}…</code>
                  <span className={`badge ${token.can_write ? 'badge-warning' : 'badge-muted'}`}>
                    {token.can_write ? 'Read and change' : 'Read only'}
                  </span>
                  {token.is_expired && <span className="badge badge-danger">Expired</span>}
                </div>
                <p className="form-hint" style={{ marginTop: 'var(--space-1)' }}>
                  Created {formatDate(token.created_at)} · Last used {formatDate(token.last_used_at)} · Expires{' '}
                  {formatDate(token.expires_at)}
                </p>
              </div>
              <button type="button" className="btn btn-danger btn-sm" onClick={() => revoke(token)}>
                <IconTrash size={14} /> Revoke
              </button>
            </div>
          ))
        )}
      </div>

      {info && (
        <div className="card stack">
          <h2 style={{ fontSize: 'var(--font-lg)' }}>What agents can do</h2>
          <p className="form-hint">Read tools ({readTools.length}), available to every token:</p>
          <ul style={{ margin: 0, paddingLeft: 'var(--space-5)' }}>
            {readTools.map(tool => (
              <li key={tool.name} style={{ fontSize: 'var(--font-sm)' }}>
                <strong>{tool.title}</strong> <code style={{ fontSize: 'var(--font-xs)' }}>{tool.name}</code>
              </li>
            ))}
          </ul>
          <p className="form-hint">Change tools ({writeTools.length}), only for tokens that allow changes:</p>
          <ul style={{ margin: 0, paddingLeft: 'var(--space-5)' }}>
            {writeTools.map(tool => (
              <li key={tool.name} style={{ fontSize: 'var(--font-sm)' }}>
                <strong>{tool.title}</strong> <code style={{ fontSize: 'var(--font-xs)' }}>{tool.name}</code>
                {tool.destructive && <span className="badge badge-danger" style={{ marginLeft: 6 }}>Deletes</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
};

export default AgentAccess;
