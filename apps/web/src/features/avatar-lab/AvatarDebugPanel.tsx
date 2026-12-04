import type { AvatarCue } from "@chatwaifu/protocol";

interface AvatarDebugPanelProps {
  onCue: (
    kind: AvatarCue["kind"],
    name: string,
    options?: Partial<AvatarCue>,
  ) => void;
  onReset: () => void;
}

const CUES: Array<{ kind: AvatarCue["kind"]; name: string }> = [
  { kind: "state", name: "listening" },
  { kind: "state", name: "thinking" },
  { kind: "state", name: "speaking" },
  { kind: "expression", name: "happy" },
  { kind: "expression", name: "curious" },
  { kind: "expression", name: "shy" },
  { kind: "expression", name: "sad" },
  { kind: "expression", name: "angry" },
  { kind: "expression", name: "surprised" },
  { kind: "motion", name: "headpat" },
  { kind: "motion", name: "stare" },
  { kind: "motion", name: "flustered" },
  { kind: "motion", name: "sing" },
  { kind: "gaze", name: "pointer" },
];

export function AvatarDebugPanel({ onCue, onReset }: AvatarDebugPanelProps) {
  return (
    <section className="lab-panel debug-panel">
      <div className="panel-heading">
        <div>
          <h2>动作测试</h2>
        </div>
      </div>
      <div className="cue-grid">
        {CUES.map((cue) => (
          <button
            key={`${cue.kind}:${cue.name}`}
            type="button"
            className={`cue-button cue-${cue.kind}`}
            aria-label={cue.name}
            onClick={() => {
              onCue(cue.kind, cue.name);
              if (cue.name === "speaking") onCue("speech", "speaking");
            }}
          >
            <small>{cue.kind}</small>
            {cue.name}
          </button>
        ))}
        <button
          type="button"
          className="cue-button cue-override"
          aria-label="中断实验动作"
          onClick={() =>
            onCue("override", "interrupt", {
              priority: 100,
              duration_ms: 500,
            })
          }
        >
          中断实验动作
        </button>
        <button
          type="button"
          className="cue-button cue-reset"
          onClick={onReset}
        >
          重置动作调度器
        </button>
      </div>
    </section>
  );
}
