import { BrowserRouter, Route, Routes } from "react-router-dom";

import HomePage from "../pages/HomePage";
import WorkbenchPage from "../pages/WorkbenchPage";
import SessionList from "./SessionList";

/** 路由与布局（docs/07-frontend.md 第 2 节）：左侧会话列表常驻，右侧随路由切换。 */
export default function AppShell() {
  return (
    <BrowserRouter>
      <div className="app-shell">
        <aside className="sidebar">
          <SessionList />
        </aside>
        <main className="main">
          <Routes>
            <Route path="/" element={<HomePage />} />
            <Route path="/s/:sessionId" element={<WorkbenchPage />} />
          </Routes>
        </main>
      </div>
    </BrowserRouter>
  );
}
