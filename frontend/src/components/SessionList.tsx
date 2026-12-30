import { useCallback, useEffect, useState, type FormEvent } from "react";
import { Link, useMatch, useNavigate } from "react-router-dom";

import { ApiError, createSession, listSessions } from "../api/client";
import type { Session } from "../types/api";

function describe(exc: unknown, fallback: string): string {
  return exc instanceof ApiError ? `${exc.code}: ${exc.message}` : fallback;
}

export default function SessionList() {
  const [sessions, setSessions] = useState<Session[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [workdir, setWorkdir] = useState("");
  const [title, setTitle] = useState("");
  const [creating, setCreating] = useState(false);

  const navigate = useNavigate();
  // 侧栏在 <Routes> 之外，useParams 拿不到参数；用 useMatch 才能高亮当前会话
  const currentSessionId = useMatch("/s/:sessionId")?.params.sessionId;

  const refresh = useCallback(async () => {
    try {
      setSessions(await listSessions());
      setError(null);
    } catch (exc) {
      setError(describe(exc, "加载会话失败"));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  async function handleCreate(event: FormEvent) {
    event.preventDefault();
    if (creating || !workdir.trim()) {
      return;
    }
    setCreating(true);
    try {
      const session = await createSession(workdir.trim(), title.trim());
      await refresh();
      navigate(`/s/${session.id}`);
    } catch (exc) {
      setError(describe(exc, "创建会话失败"));
    } finally {
      setCreating(false);
    }
  }

  return (
    <div className="session-list">
      <h1>会话</h1>
      <form className="session-create" onSubmit={handleCreate}>
        <input
          value={workdir}
          onChange={(event) => setWorkdir(event.target.value)}
          placeholder="工作区路径（须在允许根目录内）"
        />
        <input
          value={title}
          onChange={(event) => setTitle(event.target.value)}
          placeholder="标题（可选）"
        />
        <button type="submit" disabled={creating || !workdir.trim()}>
          {creating ? "创建中…" : "新建会话"}
        </button>
      </form>

      {error && <p className="error">{error}</p>}
      {loading && <p className="hint">加载中…</p>}
      {!loading && sessions.length === 0 && <p className="hint">还没有会话</p>}

      <ul>
        {sessions.map((session) => (
          <li
            key={session.id}
            className={session.id === currentSessionId ? "active" : undefined}
          >
            <Link to={`/s/${session.id}`}>
              <span className="title">{session.title || "未命名会话"}</span>
              <span className="workdir">{session.workdir}</span>
            </Link>
          </li>
        ))}
      </ul>
    </div>
  );
}
