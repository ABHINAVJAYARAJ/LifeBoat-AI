import { useEffect, useRef } from 'react';
import type { ReactNode } from 'react';

export function Drawer({ title, close, children }: { title: string; close: () => void; children: ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    const dialog = ref.current!;
    dialog.showModal();
    return () => { dialog.close(); previous?.focus(); };
  }, []);
  return <dialog ref={ref} className="drawer" aria-labelledby="drawer-title" onCancel={event => { event.preventDefault(); close(); }}
    onClick={event => { if (event.target === event.currentTarget) close(); }}>
    <div className="drawer-content"><header><div><span className="eyebrow">Evidence inspector</span><h2 id="drawer-title">{title}</h2></div>
      <button aria-label="Close inspector" onClick={close}>Close ×</button></header>{children}</div>
  </dialog>;
}
