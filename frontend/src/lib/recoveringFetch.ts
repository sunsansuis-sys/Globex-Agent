import type { HttpAgentConfig } from "@ag-ui/client";

type Fetcher = NonNullable<HttpAgentConfig["fetch"]>;
type Options = {
  runId: string;
  eventsUrl: string;
  resume?: boolean;
  onReconnect: () => void;
  onConnected: () => void;
  retries?: number;
  retryDelay?: number;
};

/** 保留官方 SDK 的协议校验/归约器；传输层只处理游标、重复帧与断线重连。 */
export function recoveringFetch(fetcher: Fetcher, options: Options): Fetcher {
  return async (input, init) => {
    const signal = init?.signal;
    let cursor = 0, terminal = false, journaled = options.resume === true, closed = false;
    let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
    const headers = new Headers(init?.headers);
    headers.set("Accept", "text/event-stream");
    const reconnect = () => fetcher(`${options.eventsUrl}&after=${cursor}`, {
      method: "GET", signal, headers,
    });
    let attempts = 0;
    const stopped = () => closed || signal?.aborted;
    const transient = (status: number) => [408, 429, 500, 502, 503, 504].includes(status);
    async function recover(error: unknown): Promise<Response> {
      while (!stopped() && attempts < (options.retries ?? 8)) {
        attempts++;
        options.onReconnect();
        await new Promise<void>((resolve, reject) => {
          const abort = () => { clearTimeout(timer); reject(new DOMException("已断开订阅", "AbortError")); };
          const timer = setTimeout(() => {
            signal?.removeEventListener("abort", abort);
            resolve();
          }, Math.min(2000, (options.retryDelay ?? 200) * attempts));
          signal?.addEventListener("abort", abort, { once: true });
          if (signal?.aborted) abort();
        });
        if (stopped()) break;
        let next: Response;
        try {
          next = await reconnect();
        } catch (failure) {
          error = failure;
          continue;
        }
        if (next.ok && next.body) return next;
        await next.body?.cancel().catch(() => {});
        error = new Error(`HTTP ${next.status}`);
        if (!transient(next.status)) throw error;
      }
      if (stopped()) throw new DOMException("已断开订阅", "AbortError");
      throw error;
    }
    let response: Response;
    try {
      response = await (options.resume ? reconnect() : fetcher(input, init));
    } catch (error) {
      response = await recover(error);
      journaled = true;
    }
    // POST 已有明确 HTTP 结果时交给现有错误处理。只有读取持久日志才重试瞬时 HTTP 错误。
    if (options.resume && transient(response.status)) {
      await response.body?.cancel().catch(() => {});
      response = await recover(new Error(`HTTP ${response.status}`));
      journaled = true;
    }
    if (!response.ok || !response.body) return response;
    const encoder = new TextEncoder();
    const body = new ReadableStream<Uint8Array>({
      async start(controller) {
        try {
          while (!closed) {
            let buffer = "";
            const decoder = new TextDecoder();
            try {
              reader = response.body!.getReader();
              while (!closed) {
                const chunk = await reader.read();
                if (chunk.done) break;
                buffer = (buffer + decoder.decode(chunk.value, { stream: true })).replace(/\r\n/g, "\n");
                let boundary: number;
                while ((boundary = buffer.indexOf("\n\n")) >= 0) {
                  const frame = buffer.slice(0, boundary);
                  buffer = buffer.slice(boundary + 2);
                  const data = frame.split("\n").filter((line) => line.startsWith("data:")).map((line) => line.slice(5).trimStart()).join("\n");
                  if (!data) continue;
                  const event = JSON.parse(data) as { type?: string };
                  const id = frame.split("\n").find((line) => line.startsWith("id:"))?.slice(3).trim();
                  if (id) {
                    journaled = true;
                    const prefix = `${options.runId}:`;
                    if (!id.startsWith(prefix) || !/^\d+$/.test(id.slice(prefix.length))) throw new Error("事件游标不属于当前运行");
                    const sequence = Number(id.slice(prefix.length));
                    if (!Number.isSafeInteger(sequence)) throw new Error("事件游标无效");
                    if (sequence <= cursor) continue;
                    if (sequence !== cursor + 1) throw new Error("事件顺序有缺口，重新读取持久日志");
                    cursor = sequence;
                  } else if (journaled) throw new Error("恢复流缺少持久事件游标");
                  terminal = event.type === "RUN_FINISHED" || event.type === "RUN_ERROR";
                  options.onConnected();
                  controller.enqueue(encoder.encode(`${frame}\n\n`));
                  if (terminal) { controller.close(); return; }
                }
              }
              if (!journaled) throw new Error("当前连接不支持持久恢复，且缺少终态事件");
              throw new Error("事件流提前结束");
            } catch (error) {
              await reader?.cancel().catch(() => {});
              reader = undefined;
              if (closed || signal?.aborted) throw error;
              if (!journaled) throw error;
              response = await recover(error);
            }
          }
        } catch (error) {
          if (!closed) controller.error(error);
        } finally {
          await reader?.cancel().catch(() => {});
        }
      },
      async cancel() { closed = true; await reader?.cancel().catch(() => {}); },
    });
    return new Response(body, { status: response.status, headers: response.headers });
  };
}
