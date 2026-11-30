import { useRef, type ReactNode } from "react";
import { useModalFocus } from "../../components/useModalFocus";
import { createPortal } from "react-dom";
import { ProductIcon } from "../../components/ProductIcon";
import "./settings-controls.css";
import "./settings-glass.css";

/** The same settings material and controls remain available outside the shell. */
export function SettingsDialog({
  title,
  description,
  label,
  closeLabel,
  className = "",
  returnFocusTo,
  onClose,
  children,
}: {
  title: string;
  description: string;
  label: string;
  closeLabel: string;
  className?: string;
  returnFocusTo?: HTMLElement | null;
  onClose: () => void;
  children: ReactNode;
}) {
  const overlay = useRef<HTMLDivElement>(null);
  useModalFocus(overlay, onClose, returnFocusTo);
  return createPortal(
    <div
      ref={overlay}
      className="settings-dialog-overlay settings-material settings-surface settings-controls"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <section
        className={`settings-dialog ${className}`}
        role="dialog"
        aria-modal="true"
        aria-label={label}
      >
        <header className="settings-dialog-heading">
          <div>
            <h2>{title}</h2>
            <p>{description}</p>
          </div>
          <button type="button" aria-label={closeLabel} onClick={onClose}>
            <ProductIcon name="close" />
          </button>
        </header>
        <div className="settings-dialog-body">{children}</div>
      </section>
    </div>,
    document.body,
  );
}
