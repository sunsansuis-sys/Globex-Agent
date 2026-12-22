import React from "react";
import {initLanguage,usePreferences} from "./lib/i18n";
import ReactDOM from "react-dom/client";
import App from "./App";
import AccountGate from "./AccountGate";
import AdminGate from "./AdminGate";
import {opensManagement} from "./lib/account";
import IdentityBoundary from "./IdentityBoundary";
import "./styles.css";
import "./workspaceRefresh.css";
import "./shopping.css";

const SandboxWorkspace = React.lazy(() => import("./SandboxWorkspace"));
const RsiCenter = React.lazy(() => import("./RsiCenter"));
function Workspace(){
  usePreferences();
  return (
  <React.StrictMode>
    {new URLSearchParams(location.search).get("view")==="sandbox"
      ? <React.Suspense fallback={<p role="status">正在加载离线工作台…</p>}><SandboxWorkspace /></React.Suspense>
      : <AccountGate>{session=>{
        const management=opensManagement(session,location.search);
        return <IdentityBoundary key={session.account?.binding||"local"}>{management
          ? <AdminGate>{roles=><React.Suspense fallback={<p role="status">正在加载管理工作台…</p>}>
            <RsiCenter roles={roles}/>
          </React.Suspense>}</AdminGate>
          : <App/>}</IdentityBoundary>;
      }}</AccountGate>}
  </React.StrictMode>);
}
const root=ReactDOM.createRoot(document.getElementById("root")!);
void initLanguage().catch(()=>{/* 本地词典加载失败仍可使用默认界面 */}).then(()=>root.render(<Workspace/>));
