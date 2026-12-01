// Where toasts can be seen: the page, or the topmost open modal dialog (everything outside it is inert and hidden
// below it). Dialogs register themselves while they are open; the registration ends before the dialog leaves the page,
// so a toast never lands in a dialog that is about to go.

let hosts = [];
const listeners = new Set();
const emit = () => { for (const fn of listeners) fn(); };

export function addHost(element) {
  hosts = [...hosts, element];
  emit();
  return () => {
    hosts = hosts.filter(h => h !== element);
    emit();
  };
}

export const subscribeHosts = fn => { listeners.add(fn); return () => listeners.delete(fn); };
export const getHosts = () => hosts;
