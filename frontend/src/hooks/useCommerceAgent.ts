import { useEffect, useState, useSyncExternalStore } from "react";
import { buyerId } from "../lib/account";
import { browserToken } from "../IdentityBoundary";
import { CommerceClient } from "../lib/commerceClient";

export function useCommerceAgent() {
  const [client] = useState(() => {
    let storage: Storage | undefined;
    try {
      storage = window.localStorage;
    } catch {
      /* 存储受限时使用内存。 */
    }
    const base = (import.meta.env.VITE_API_BASE ?? "").replace(/\/$/, "");
    const original = browserToken();
    const accessToken = original || import.meta.env.VITE_API_TOKEN;
    const invalidate = () => {
      window.dispatchEvent(new Event("globex:identity-invalid"));
      throw new Error("买家身份已变化，请重新载入");
    };
    return new CommerceClient({ url: `${base}/commerce/ag-ui/run`, storage,
      buyerId: buyerId(), accessToken,
      fetch: async (input, init) => {
        if (browserToken() !== original) return invalidate();
        const response = await fetch(input, init);
        if (browserToken() !== original || (accessToken && response.status === 401)) return invalidate();
        return response;
      },
    });
  });
  const snapshot = useSyncExternalStore(client.subscribe, client.getSnapshot);
  useEffect(() => { void client.initialize(); return () => client.detach(); }, [client]);
  useEffect(() => {
    void client.refreshConfirmations();
    void client.refreshSkills();
  }, [client, snapshot.sessionId]);
  return {
    ...snapshot,
    submit: client.submit,
    editRequirements: client.editRequirements,
    submitForm: client.submitForm,
    resolveToolApproval: client.resolveToolApproval,
    stop: client.stop,
    reset: client.reset,
    setSession: client.setSession,
    prepareOrder: client.prepareOrder,
    prepareCancel: client.prepareCancel,
    resolveConfirmation: client.resolveConfirmation,
    refreshConfirmations: client.refreshConfirmations,
    refreshSkills: client.refreshSkills,
    refreshHistory: client.refreshHistory,
    editHistory: client.editHistory,
    workspaceRequest: client.workspaceRequest,
    resume: client.resume,
  };
}
