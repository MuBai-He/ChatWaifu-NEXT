import {
  useEffect,
  useState,
  useRef,
  type ReactNode,
  type FormEvent,
} from "react";
import {
  ArrowRight,
  Check,
  Cloud,
  Eye,
  EyeOff,
  Laptop,
  LoaderCircle,
  ShieldCheck,
  X,
} from "lucide-react";
import { BrandMark } from "../../components/BrandMark";
import {
  isDesktopHost,
  runtimeFetchWithConnection,
  setRemoteRuntimeConnection,
} from "../chat/runtimeEndpoint";
import { ConnectionControlsContext } from "./clientControls";
import { useDialogNavigation } from "./useDialogNavigation";
import { loginWithPassword } from "./runtimePassword";
import "./connection.css";

type ClientConnection =
  { mode: "local" } | { mode: "remote"; base_url: string; token: string };
const browserKey = "chatwaifu.client.connection";

function validateRemoteAddress(address: string): string {
  const url = new URL(address.trim());
  const octets = url.hostname.split(".").map(Number);
  const privateIpv4 =
    octets.length === 4 &&
    octets.every(
      (octet) => Number.isInteger(octet) && octet >= 0 && octet <= 255,
    ) &&
    (octets[0] === 10 ||
      (octets[0] === 172 && octets[1] >= 16 && octets[1] <= 31) ||
      (octets[0] === 192 && octets[1] === 168));
  const localAddress = url.hostname === "127.0.0.1" || privateIpv4;
  if (
    !(
      url.protocol === "https:" ||
      (url.protocol === "http:" && localAddress)
    ) ||
    url.username ||
    url.password ||
    url.search ||
    url.hash ||
    url.pathname !== "/"
  ) {
    throw new Error(
      "请填写 HTTPS 或局域网 IP 的 HTTP 根地址，例如 http://192.168.1.103:18780。",
    );
  }
  return url.origin;
}

function validateRemote(address: string, token: string): ClientConnection {
  const base_url = validateRemoteAddress(address);
  if (token.trim().length < 32)
    throw new Error("请填写服务器生成的访问令牌（至少 32 字符）。");
  return { mode: "remote", base_url, token: token.trim() };
}

async function activate(connection: ClientConnection): Promise<void> {
  setRemoteRuntimeConnection(
    connection.mode === "remote"
      ? { baseUrl: connection.base_url, token: connection.token }
      : null,
  );
  if (connection.mode === "local" && isDesktopHost()) {
    const { invoke } = await import("@tauri-apps/api/core");
    await invoke("start_runtime");
  }
}

export function RuntimeConnectionGate({
  children,
  showSwitch = true,
}: {
  children: ReactNode;
  showSwitch?: boolean;
}) {
  const [loading, setLoading] = useState(true);
  const [editing, setEditing] = useState(false);
  const [active, setActive] = useState<ClientConnection | null>(null);
  const [mode, setMode] = useState<"remote" | "local">("remote");
  const [address, setAddress] = useState("");
  const [token, setToken] = useState("");
  const [credentialType, setCredentialType] = useState<"password" | "token">(
    "password",
  );
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [showToken, setShowToken] = useState(false);
  const pendingConnection = useRef<AbortController | null>(null);
  const closeConnection = () => {
    pendingConnection.current?.abort();
    pendingConnection.current = null;
    setBusy(false);
    setEditing(false);
    setError("");
    setToken("");
  };
  const openConnection = () => {
    if (active) {
      setMode(active.mode);
      setAddress(active.mode === "remote" ? active.base_url : "");
      setToken("");
    }
    setShowToken(false);
    setError("");
    setEditing(true);
  };
  const { ref: dialogRef, onKeyDown: onDialogKeyDown } =
    useDialogNavigation<HTMLFormElement>(
      !loading && (!active || editing),
      closeConnection,
    );
  useEffect(() => () => pendingConnection.current?.abort(), []);

  useEffect(() => {
    const restore = new AbortController();
    let cancelled = false;
    let unlisten: (() => void) | undefined;
    async function load() {
      let saved: ClientConnection | null;
      if (isDesktopHost()) {
        const [{ invoke }, { listen }] = await Promise.all([
          import("@tauri-apps/api/core"),
          import("@tauri-apps/api/event"),
        ]);
        const stop = await listen("client-connection-changed", () =>
          window.location.reload(),
        );
        if (cancelled) {
          stop();
          return;
        }
        unlisten = stop;
        saved = await invoke<ClientConnection | null>("get_client_connection");
      } else {
        const raw = sessionStorage.getItem(browserKey);
        saved = raw ? (JSON.parse(raw) as ClientConnection) : null;
        let defaultAddress = "";
        try {
          defaultAddress = validateRemoteAddress(window.location.origin);
        } catch {
          /* A development origin may not support remote connection. */
        }
        setAddress(
          localStorage.getItem(`${browserKey}.address`) ?? defaultAddress,
        );
        // Preserve explicitly configured source-development environments.
        if (!saved && import.meta.env.VITE_RUNTIME_URL)
          saved = { mode: "local" };
      }
      if (cancelled) return;
      if (saved) {
        if (saved.mode === "remote")
          saved = validateRemote(saved.base_url, saved.token);
        else if (saved.mode !== "local")
          throw new Error("连接配置无效，请重新填写。");
        setMode(saved.mode);
        if (saved.mode === "remote") {
          setAddress(saved.base_url);
          const response = await runtimeFetchWithConnection(
            { baseUrl: saved.base_url, token: saved.token },
            "/v1/characters",
            {
              signal: AbortSignal.any([
                restore.signal,
                AbortSignal.timeout(10_000),
              ]),
              redirect: "error",
              cache: "no-store",
            },
          );
          if (!response.ok) {
            if (!isDesktopHost() && response.status === 401)
              sessionStorage.removeItem(browserKey);
            throw new Error(
              response.status === 401
                ? "登录已失效，请重新输入密码或访问令牌。"
                : `无法恢复服务器连接（${response.status}）。`,
            );
          }
        }
        restore.signal.throwIfAborted();
        await activate(saved);
        if (!cancelled) setActive(saved);
      }
    }
    void load()
      .catch((cause: unknown) => {
        if (!cancelled)
          setError(
            cause instanceof TypeError
              ? "暂时无法连接服务器，请检查网络或服务器地址后重试。"
              : cause instanceof Error
                ? cause.message
                : "无法恢复连接设置，请重新选择连接方式。",
          );
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
      restore.abort();
      unlisten?.();
    };
  }, []);

  async function connect(event: FormEvent) {
    event.preventDefault();
    pendingConnection.current?.abort();
    const controller = new AbortController();
    pendingConnection.current = controller;
    const signal = AbortSignal.any([
      controller.signal,
      AbortSignal.timeout(10_000),
    ]);
    setBusy(true);
    setError("");
    try {
      let next: ClientConnection = { mode: "local" };
      if (mode === "remote") {
        const baseUrl = validateRemoteAddress(address);
        if (
          credentialType === "password" &&
          (!token || [...token].length > 128)
        )
          throw new Error("请填写登录密码（最多 128 个字符）。");
        const credential =
          credentialType === "password"
            ? await loginWithPassword(baseUrl, token, signal)
            : token;
        next = validateRemote(baseUrl, credential);
      }
      if (next.mode === "remote") {
        const response = await runtimeFetchWithConnection(
          { baseUrl: next.base_url, token: next.token },
          "/v1/characters",
          { signal, redirect: "error" },
        );
        if (!response.ok)
          throw new Error(
            response.status === 401
              ? "访问令牌不正确。"
              : `服务器连接失败（${response.status}）。`,
          );
        const characters: unknown = await response.json();
        if (
          !characters ||
          typeof characters !== "object" ||
          !("items" in characters) ||
          !Array.isArray(characters.items)
        )
          throw new Error("这个地址没有返回有效的 ChatWaifu 服务。");
      }
      signal.throwIfAborted();
      if (isDesktopHost()) {
        const { invoke } = await import("@tauri-apps/api/core");
        signal.throwIfAborted();
        await invoke("set_client_connection", { connection: next });
        // The native event reloads all windows, including this one.
      } else {
        sessionStorage.setItem(browserKey, JSON.stringify(next));
        if (next.mode === "remote")
          localStorage.setItem(`${browserKey}.address`, next.base_url);
        window.location.reload();
      }
    } catch (cause) {
      if (pendingConnection.current !== controller) return;
      setError(
        cause instanceof TypeError
          ? "无法连接：请检查地址、HTTPS 证书及服务器允许的前端来源。"
          : cause instanceof Error
            ? cause.message
            : "连接失败，请重试。",
      );
    } finally {
      if (pendingConnection.current === controller) {
        pendingConnection.current = null;
        setBusy(false);
      }
    }
  }

  if (loading)
    return <div className="runtime-connection-screen">正在读取连接设置…</div>;
  return (
    <ConnectionControlsContext.Provider
      value={{
        mode: active?.mode ?? null,
        address: active?.mode === "remote" ? active.base_url : undefined,
        open: openConnection,
      }}
    >
      {active && (
        <div className="runtime-connection-content" inert={editing}>
          {children}
        </div>
      )}
      {active && !editing && showSwitch && (
        <button className="runtime-connection-switch" onClick={openConnection}>
          服务器连接
        </button>
      )}
      {(!active || editing) && (
        <div className="runtime-connection-screen">
          {isDesktopHost() && (
            <div
              className="connection-window-grip"
              data-tauri-drag-region
              aria-hidden="true"
            />
          )}
          <form
            className="runtime-connection-card"
            ref={dialogRef}
            onKeyDown={onDialogKeyDown}
            role={active ? "dialog" : undefined}
            aria-modal={active ? true : undefined}
            aria-label="连接设置"
            onSubmit={(event) => void connect(event)}
          >
            <div className="connection-card-main">
              {active && (
                <button
                  type="button"
                  className="connection-close"
                  data-dialog-close
                  aria-label="关闭连接设置"
                  onClick={closeConnection}
                >
                  <X size={18} />
                </button>
              )}
              <header className="connection-brand">
                <span className="connection-brand-icon">
                  <BrandMark />
                </span>
                <span>
                  ChatWaifu<small>你的桌面陪伴</small>
                </span>
              </header>
              <div className="connection-heading">
                <h1>{active ? "换一种连接方式" : "从这里开始"}</h1>
                <p>选择运行方式，让陪伴来到桌面。</p>
              </div>
              <fieldset className="connection-modes" disabled={busy}>
                <legend>运行方式</legend>
                {(
                  [
                    {
                      value: "local",
                      title: "本机运行",
                      detail: "服务在这台设备上",
                      icon: Laptop,
                    },
                    {
                      value: "remote",
                      title: "连接服务器",
                      detail: "只运行轻量桌宠",
                      icon: Cloud,
                    },
                  ] as const
                ).map(({ value, title, detail, icon: Icon }) => (
                  <label className="connection-mode" key={value}>
                    <input
                      type="radio"
                      name="connection-mode"
                      value={value}
                      checked={mode === value}
                      disabled={busy}
                      onChange={() => {
                        setMode(value);
                        setToken("");
                        setError("");
                      }}
                    />
                    <span className="connection-mode-content">
                      <Icon size={21} strokeWidth={1.6} aria-hidden="true" />
                      <span
                        className="connection-mode-check"
                        aria-hidden="true"
                      >
                        <Check size={11} strokeWidth={3} />
                      </span>
                      <strong>{title}</strong>
                      <small>{detail}</small>
                    </span>
                  </label>
                ))}
              </fieldset>
              {mode === "remote" && (
                <div className="connection-fields">
                  <label className="connection-field">
                    服务器地址
                    <input
                      type="url"
                      required
                      placeholder="http://192.168.1.103:18780"
                      autoComplete="url"
                      value={address}
                      disabled={busy}
                      onChange={(event) => setAddress(event.target.value)}
                    />
                  </label>
                  <label className="connection-field">
                    登录方式
                    <select
                      aria-label="登录方式"
                      value={credentialType}
                      disabled={busy}
                      onChange={(event) => {
                        setCredentialType(
                          event.target.value as "password" | "token",
                        );
                        setToken("");
                        setError("");
                        setShowToken(false);
                      }}
                    >
                      <option value="password">密码</option>
                      <option value="token">访问令牌</option>
                    </select>
                  </label>
                  <small className="connection-hint">
                    首次连接请使用访问令牌，登录后可在“连接与诊断”设置密码。
                  </small>
                  <label className="connection-field">
                    <span>
                      {credentialType === "password" ? "登录密码" : "访问令牌"}{" "}
                      <small>
                        {credentialType === "password"
                          ? "在连接设置中设置"
                          : "由服务器提供"}
                      </small>
                    </span>
                    <span className="connection-secret">
                      <input
                        type={showToken ? "text" : "password"}
                        required
                        autoComplete={
                          credentialType === "password"
                            ? "current-password"
                            : "off"
                        }
                        placeholder={
                          credentialType === "password"
                            ? "输入登录密码"
                            : "粘贴访问令牌"
                        }
                        value={token}
                        disabled={busy}
                        onChange={(event) => setToken(event.target.value)}
                      />
                      <button
                        type="button"
                        className="connection-reveal"
                        aria-label={showToken ? "隐藏登录凭据" : "显示登录凭据"}
                        aria-pressed={showToken}
                        onClick={() => setShowToken(!showToken)}
                      >
                        {showToken ? <EyeOff size={17} /> : <Eye size={17} />}
                      </button>
                    </span>
                  </label>
                </div>
              )}
              {mode === "local" && (
                <div className="connection-local-note">
                  <Laptop size={24} strokeWidth={1.5} aria-hidden="true" />
                  <strong>
                    {isDesktopHost() ? "在本机开启陪伴" : "连接本机开发服务"}
                  </strong>
                  <p>
                    {isDesktopHost()
                      ? "界面与后端一起运行，使用这台设备上的模型和服务配置。"
                      : "请先启动本机后端，再进入界面。"}
                  </p>
                </div>
              )}
            </div>
            <footer className="connection-actions">
              {error && <p role="alert">{error}</p>}
              <button
                className="connection-submit"
                type="submit"
                disabled={busy}
              >
                {busy
                  ? "正在连接…"
                  : mode === "remote"
                    ? "连接并进入"
                    : "启动并进入"}
                {busy ? (
                  <LoaderCircle
                    className="connection-spinner"
                    size={17}
                    aria-hidden="true"
                  />
                ) : (
                  <ArrowRight size={17} aria-hidden="true" />
                )}
              </button>
              <p className="connection-footnote">
                <ShieldCheck size={14} aria-hidden="true" />
                {mode === "local"
                  ? "随时可以切换为远程连接"
                  : isDesktopHost()
                    ? "连接信息仅保存在这台设备"
                    : "登录凭据仅保留在当前浏览器会话"}
              </p>
              {active && (
                <button
                  type="button"
                  className="connection-back"
                  onClick={closeConnection}
                >
                  返回当前连接
                </button>
              )}
            </footer>
          </form>
        </div>
      )}
    </ConnectionControlsContext.Provider>
  );
}
