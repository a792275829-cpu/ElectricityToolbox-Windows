import { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { listen } from "@tauri-apps/api/event";
import { invoke } from "@tauri-apps/api/core";
import { call } from "./api";
import "./style.css";

function explain(details: string) {
  if (/ModuleNotFoundError|ImportError|Python 环境未初始化|内置 Python 不完整/i.test(details)) {
    return "运行环境缺少组件。源码版请运行初始化脚本，安装版请重新安装完整发行版。";
  }
  if (/PermissionError|access is denied|权限不足|拒绝访问/i.test(details)) {
    return "无法访问运行所需的文件。请检查安装目录和工作目录的访问权限后重试。";
  }
  if (/工作区初始化失败/.test(details)) {
    return "工作区初始化失败。请打开技术详情查看具体原因。";
  }
  return "无法连接工具箱。请重试连接，或复制错误详情以便排查。";
}

function ApplicationHost() {
  const [error, setError] = useState("");
  const [details, setDetails] = useState("");
  const [notice, setNotice] = useState("正在连接工具箱…");
  const [busy, setBusy] = useState(true);
  const inFlight = useRef(true);
  const probe = useRef(0);

  async function readDetails() {
    return invoke<string>("startup_details").catch(() => "");
  }

  async function run(message: string, action: () => Promise<void>, onFailure: (reason: unknown) => Promise<void>) {
    if (inFlight.current) return;
    inFlight.current = true;
    ++probe.current;
    setBusy(true);
    setNotice(message);
    try {
      await action();
    } catch (reason) {
      await onFailure(reason);
    } finally {
      setBusy(false);
      inFlight.current = false;
    }
  }

  function activate() {
    void run(error ? "正在恢复连接…" : "正在打开工具箱…", async () => {
      if (error) await invoke("restart_backend");
      await invoke("native_activate");
      setError("");
      setDetails("");
      setNotice("");
    }, async (reason) => {
      const diagnostics = [String(reason), await readDetails()].filter(Boolean).join("\n\n");
      setDetails(diagnostics);
      setError(explain(diagnostics));
      setNotice("连接失败");
    });
  }

  useEffect(() => {
    let active = true;
    async function check(extra = "") {
      const request = ++probe.current;
      try {
        await call("ping");
        if (extra) throw new Error(extra);
        if (active && request === probe.current) {
          setError("");
          setDetails("");
          setNotice("");
        }
      } catch (reason) {
        const diagnostics = [String(reason), await readDetails()].filter(Boolean).join("\n\n");
        if (active && request === probe.current) {
          setDetails(diagnostics);
          setError(explain(diagnostics));
          setNotice("");
        }
      }
    }
    const listener = listen<string | null>("backend-failed", ({ payload }) => {
      if (active && !inFlight.current) void check(payload ?? "");
    }).catch(() => undefined);
    void listener.then(async () => {
      await check();
      if (active) {
        inFlight.current = false;
        setBusy(false);
      }
    });
    return () => {
      active = false;
      void listener.then((dispose) => dispose?.());
    };
  }, []);

  useEffect(() => {
    document.title = error ? "电力工具箱 · 连接异常" : "电力工具箱";
  }, [error]);

  async function copyError() {
    try {
      await navigator.clipboard.writeText([error, details].filter(Boolean).join("\n\n"));
      setNotice("已复制错误详情");
    } catch {
      setNotice("复制失败。可以展开技术详情并手动复制。");
    }
  }

  return <main className="startup-window" aria-labelledby="startup-title">
    <h1 id="startup-title">{error ? "工具箱连接异常" : "电力工具箱"}</h1>
    {error && <p className="error" role="alert">{error}</p>}
    <div className="actions" aria-busy={busy}>
      <button className="primary" aria-disabled={busy} onClick={activate}>
        {error ? "重试连接" : "返回工具箱"}
      </button>
      {error && <>
        <button aria-disabled={busy} onClick={() => !inFlight.current && void copyError()}>复制错误详情</button>
        <button aria-disabled={busy} onClick={() => void run("正在打开日志目录…", async () => {
          await invoke("open_logs");
          setNotice("已打开日志目录");
        }, async () => setNotice("无法打开日志目录，请检查访问权限。"))}>打开日志目录</button>
        <button aria-disabled={busy} onClick={() => !inFlight.current && void invoke("exit_toolbox")
          .catch(() => setNotice("退出请求失败，请重试。"))}>退出工具箱</button>
      </>}
    </div>
    <p className="notice" role="status" aria-live="polite">{notice}</p>
    {error && details && <details>
      <summary>技术详情</summary>
      <pre className="error" tabIndex={0}>{details}</pre>
    </details>}
  </main>;
}
createRoot(document.getElementById("root")!).render(<ApplicationHost />);
