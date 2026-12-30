import { useEffect, useState } from "react";

import { ApiError, getFileContent } from "../api/client";
import type { FileContentResponse } from "../types/api";

function describe(exc: unknown, fallback: string): string {
  return exc instanceof ApiError ? `${exc.code}: ${exc.message}` : fallback;
}

/** F-42：只读文件查看；按行范围展示，截断后可继续加载下一段。 */
export default function FileViewer({
  sessionId,
  path,
}: {
  sessionId: string;
  path: string;
}) {
  const [data, setData] = useState<FileContentResponse | null>(null);
  const [startLine, setStartLine] = useState<number | undefined>(undefined);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setError(null);
    setLoading(true);
    getFileContent(sessionId, path, { startLine })
      .then((result) => {
        if (!cancelled) {
          setData(result);
        }
      })
      .catch((exc: unknown) => {
        if (!cancelled) {
          setData(null);
          setError(describe(exc, "读取文件失败"));
        }
      })
      .finally(() => {
        if (!cancelled) {
          setLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, path, startLine]);

  const lines = data && data.content !== "" ? data.content.split("\n") : [];
  return (
    <div className="file-viewer">
      {error && <p className="error">{error}</p>}
      {!data && !error && (
        <p className="hint">{loading ? "加载中…" : "选择左侧文件查看内容"}</p>
      )}
      {data && (
        <>
          <div className="file-viewer-head">
            <span className="file-viewer-path">{data.path}</span>
            <span className="file-viewer-range">
              {data.total_lines === 0
                ? "空文件"
                : `${data.start_line}–${data.end_line} / ${data.total_lines} 行`}
            </span>
          </div>
          {lines.length > 0 && (
            <pre className="file-content">
              {lines.map((line, index) => (
                <span key={data.start_line + index} className="file-line">
                  <span className="file-line-no">
                    {data.start_line + index}
                  </span>
                  {line}
                  {"\n"}
                </span>
              ))}
            </pre>
          )}
          {data.truncated && (
            <div className="file-viewer-more">
              {data.end_line < data.total_lines && (
                <button
                  type="button"
                  disabled={loading}
                  onClick={() => setStartLine(data.end_line + 1)}
                >
                  下一段
                </button>
              )}
              <span className="hint">
                内容已截断，仅显示 {data.start_line}–{data.end_line} 行
              </span>
            </div>
          )}
        </>
      )}
    </div>
  );
}
