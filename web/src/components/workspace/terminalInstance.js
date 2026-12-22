import { closeTerminal, createTerminal, listTerminals } from '../../services/terminal';
import { createTerminalPersistence, createTerminalStore } from '../../utils/terminalStore';

const persistence = createTerminalPersistence();

/**
 * Instancia única del almacén de terminales por workspace (RQ-013, plan §3 y §4 D6).
 *
 * Vive fuera de los componentes React: al cambiar de vista o workspace conserva el estado y al recargar
 * recuerda únicamente ids, shell y título en `sessionStorage` para reengancharse a las shells vivas.
 */
export const terminalStore = createTerminalStore({
  list: listTerminals,
  create: createTerminal,
  close: closeTerminal,
  load: (ws) => persistence.load(ws),
  persist: (ws, state) => persistence.save(ws, state),
});
