import { useRef, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useModalFocus } from "../../components/useModalFocus";

export function KnowledgeDetail({
  workspace,
  onClose,
  children,
  footer,
}: {
  workspace: boolean;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
}) {
  const overlay = useRef<HTMLDivElement>(null);
  useModalFocus(overlay, onClose);
  return createPortal(
    <div
      ref={overlay}
      className="knowledge-page km-modal"
      data-workspace={workspace || undefined}
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <section
        className="km-detail"
        role="dialog"
        aria-modal="true"
        aria-label="详情"
      >
        <div className="km-detail-body">{children}</div>
        {footer && <div className="km-detail-footer">{footer}</div>}
      </section>
    </div>,
    document.body,
  );
}
