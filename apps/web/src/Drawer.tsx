import { useEffect, useRef } from 'react';
import type { ReactNode } from 'react';

export function Drawer({ title, close, children, connection = false }: { title: string; close: () => void; children: ReactNode; connection?: boolean }) {
  const ref = useRef<HTMLDialogElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    const dialog = ref.current!;
    dialog.showModal();
    // Start at the form field for a connection, otherwise read the evidence title first.
    (dialog.querySelector<HTMLInputElement>('input') ?? heading.current)?.focus();
    return () => { dialog.close(); previous?.focus(); };
  }, []);
  return <dialog ref={ref} className="drawer" aria-labelledby="drawer-title" aria-describedby="drawer-description" onCancel={event => { event.preventDefault(); close(); }}
    onKeyDown={event => {
      if (event.key !== 'Tab') return;
      const controls = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('button, a[href], input, select, textarea, [tabindex]'))
        .filter(element => element.tabIndex >= 0 && !element.matches(':disabled') && element.getClientRects().length > 0);
      const first = controls[0], last = controls.at(-1);
      if (!first || !last) return;
      const active = document.activeElement;
      if (event.shiftKey && (active === first || active === heading.current)) {
        event.preventDefault(); last.focus();
      } else if (!event.shiftKey && active === last) {
        event.preventDefault(); first.focus();
      }
    }}
    onClick={event => { if (event.target === event.currentTarget) close(); }}>
    <div className="drawer-content"><header><div><span className="eyebrow">{connection ? 'Controller connection' : 'Evidence inspector'}</span><h2 ref={heading} tabIndex={-1} id="drawer-title">{title}</h2></div>
      <button aria-label={connection ? 'Close connection dialog' : 'Close inspector'} onClick={close}>Close ×</button></header>{children}</div>
  </dialog>;
}
