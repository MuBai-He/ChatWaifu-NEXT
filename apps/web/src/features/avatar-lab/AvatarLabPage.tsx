import { useState } from "react";

import { ProductIcon } from "../../components/ProductIcon";
import { AudioDebugPanel } from "./AudioDebugPanel";
import { AiriMotionPanel } from "./AiriMotionPanel";
import { AvatarDebugPanel } from "./AvatarDebugPanel";
import { AvatarViewport } from "./AvatarViewport";
import { CueTimelinePanel } from "./CueTimelinePanel";
import { useAvatarLab, type RendererKind } from "./useAvatarLab";
import "./avatar-lab.css";

export function AvatarLabPage() {
  const experiment =
    new URLSearchParams(window.location.search).get("motion") === "airi";
  const [rendererKind, setRendererKind] = useState<RendererKind>(() =>
    new URLSearchParams(window.location.search).get("motion") === "airi"
      ? "live2d"
      : "fake",
  );
  const lab = useAvatarLab(rendererKind);

  return (
    <main
      className={`avatar-lab-page${experiment ? " avatar-lab-experiment" : ""}`}
    >
      <header className="lab-hero">
        <div>
          <a href="/" className="back-link">
            <ProductIcon name="back" />
            ChatWaifu NEXT
          </a>
          <p className="eyebrow">
            {experiment ? "CW2 × AIRI · Motion Lab" : "开发工具"}
          </p>
          <h1>{experiment ? "宁宁 · 动作实验" : "Live2D Avatar Lab"}</h1>
        </div>
        <p>
          {experiment
            ? "切换安静与活泼的动作，看看哪一种更适合宁宁。也可以随时回到原有动作。"
            : "使用模拟或 Live2D 渲染器检查角色动作、音频口型和事件记录。"}
        </p>
      </header>

      {lab.error ? (
        <aside className="renderer-error" data-testid="renderer-error">
          <strong>{lab.error.code}</strong>
          <span>{lab.error.message}</span>
          {lab.error.action ? <code>{lab.error.action}</code> : null}
        </aside>
      ) : null}

      <div className="lab-layout">
        <section className="lab-render-section" aria-label="渲染预览">
          <div className="panel-heading">
            <h2>渲染预览</h2>{" "}
            <label>
              渲染器
              <select
                value={rendererKind}
                onChange={(event) =>
                  setRendererKind(event.target.value as RendererKind)
                }
              >
                <option value="fake">模拟渲染器</option>
                <option value="live2d">Live2D 渲染器</option>
              </select>
            </label>
          </div>
          <AvatarViewport
            key={rendererKind}
            canvasRef={lab.canvasRef}
            snapshot={lab.snapshot}
            onResize={lab.resize}
            onPointer={lab.handlePointer}
          />
        </section>
        <div className="lab-controls">
          <AiriMotionPanel
            controllerRef={lab.controllerRef}
            rendererKind={rendererKind}
            ready={lab.snapshot?.status === "ready"}
          />
          <AvatarDebugPanel onCue={lab.sendCue} onReset={lab.reset} />
          <AudioDebugPanel
            onStart={lab.startSpeaking}
            onStop={lab.stopSpeaking}
          />
          <CueTimelinePanel
            snapshot={lab.snapshot}
            interactions={lab.interactions}
          />
        </div>
      </div>
    </main>
  );
}
