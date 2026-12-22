import React, { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';
import FileTree from '../workspace/FileTree';
import FileViewer from '../workspace/FileViewer';
import TerminalPanel from '../workspace/TerminalPanel';
import { viewerStore } from '../workspace/viewerInstance';
import { terminalStore } from '../workspace/terminalInstance';
import { notify } from '../Dialogs';
import { fetchTerminalCapabilities } from '../../services/terminal';
import { explorerStore, isInside, moveRel } from '../../utils/explorerState';
import {
  describeTerminalAvailability,
  resolveCtrlBacktickAction,
  resolveDefaultShell,
  shellPrefsStore,
  toggleTerminalPlacement,
} from '../../utils/terminalWorkbench';

const REFRESH_THROTTLE_MS = 250;

/** Vista «Archivos»: explorador del workspace activo + visor/editor + terminal integrada (FE-001, FE-003, RQ-013). */
export default function FilesView({ workspace = null, terminalCommand = null, onTerminalCommandHandled = null }) {
  // La clave es la ruta del workspace: al cambiar de workspace el explorador y la disposición de la terminal
  // se montan con el estado recordado de ESE workspace, nunca mezclados con el anterior.
  const path = workspace?.path || '';
  return (
    <FilesPane
      key={path}
      workspace={workspace}
      workspacePath={path}
      terminalCommand={terminalCommand}
      onTerminalCommandHandled={onTerminalCommandHandled}
    />
  );
}

function FilesPane({ workspace, workspacePath, terminalCommand, onTerminalCommandHandled }) {
  const workbenchRef = useRef(null);
  const lastDiskRefreshRef = useRef(0);
  const terminalHadFocusRef = useRef(false);
  const handledCommandSeqRef = useRef(0);

  const [selected, setSelected] = useState(() => explorerStore.load(workspacePath).selected);
  const [termLayout, setTermLayout] = useState(() => explorerStore.load(workspacePath).terminal);
  const [treeRefreshSignal, setTreeRefreshSignal] = useState(0);

  // Almacén de terminales de este workspace (vive fuera de React: sobrevive a cambios de vista/workspace y recargas)
  useState(() => terminalStore.ensure(workspacePath));
  const getTerminalSnapshot = () => terminalStore.snapshot(workspacePath);
  const { terminals, active: activeTerminalId } = useSyncExternalStore(
    terminalStore.subscribe,
    getTerminalSnapshot,
    getTerminalSnapshot,
  );

  // Capacidades del servidor (shells detectadas, PRAXEON_TERMINAL, disponibilidad de PTY) y shell por defecto recordada
  const [capabilities, setCapabilities] = useState(null);
  const [capabilitiesError, setCapabilitiesError] = useState(null);
  const [savedShellId, setSavedShellId] = useState(() => shellPrefsStore.load());
  const [openingTerminal, setOpeningTerminal] = useState(false);

  const refreshCapabilities = useCallback(async () => {
    setCapabilitiesError(null);
    try {
      const caps = await fetchTerminalCapabilities();
      setCapabilities(caps);
      return caps;
    } catch (err) {
      setCapabilitiesError(err?.message || 'No se pudo consultar la terminal en el servidor.');
      return null;
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    fetchTerminalCapabilities()
      .then((caps) => {
        if (cancelled) return;
        setCapabilitiesError(null);
        setCapabilities(caps);
      })
      .catch((err) => {
        if (cancelled) return;
        setCapabilitiesError(err?.message || 'No se pudo consultar la terminal en el servidor.');
      });
    return () => { cancelled = true; };
  }, []);

  // Reconciliar terminales vivas del servidor para este workspace al mostrar la vista
  useEffect(() => {
    if (workspacePath) terminalStore.activate(workspacePath);
  }, [workspacePath]);

  // La selección y la disposición de la terminal (sitio, visibilidad, ancho) se recuerdan por workspace en `explorerStore`
  useEffect(() => {
    explorerStore.save(workspacePath, (s) => ({ ...s, selected }));
  }, [workspacePath, selected]);

  useEffect(() => {
    explorerStore.save(workspacePath, (s) => ({ ...s, terminal: termLayout }));
  }, [workspacePath, termLayout]);

  // Si el archivo seleccionado se renombra, se mueve o se elimina desde el explorador, la selección lo sigue o se limpia
  useEffect(() => {
    const onEntry = (e) => {
      const { action, path, newPath } = e.detail || {};
      if (!path) return;
      if (action === 'rename' && newPath) setSelected((s) => (s ? moveRel(s, path, newPath) : s));
      else if (action === 'delete') setSelected((s) => (s && isInside(s, path) ? null : s));
    };
    window.addEventListener('praxeon:workspace-entry-changed', onEntry);
    return () => window.removeEventListener('praxeon:workspace-entry-changed', onEntry);
  }, []);

  // Lo que cambie un comando en disco aparece: refresco silencioso del árbol y de las pestañas sin cambios del visor
  // (lo editado jamás se pisa; lo garantiza `viewerStore.activate`/`refreshTab`).
  const triggerDiskRefresh = useCallback(() => {
    const now = Date.now();
    if (now - lastDiskRefreshRef.current < REFRESH_THROTTLE_MS) return;
    lastDiskRefreshRef.current = now;
    setTreeRefreshSignal((n) => n + 1);
    if (workspacePath) viewerStore.activate(workspacePath);
  }, [workspacePath]);

  // Al volver el foco a la ventana mientras hay alguna terminal abierta en este workspace, refrescar cambios en disco
  const hasTerminals = terminals.length > 0;
  useEffect(() => {
    if (!hasTerminals) return undefined;
    const onWindowFocus = () => triggerDiskRefresh();
    window.addEventListener('focus', onWindowFocus);
    return () => window.removeEventListener('focus', onWindowFocus);
  }, [hasTerminals, triggerDiskRefresh]);

  // Si una shell termina (p. ej. `exit`), refrescar inmediatamente los archivos que haya podido crear o modificar
  const exitedCount = terminals.filter((t) => t.status === 'exited').length;
  const prevExitedCountRef = useRef(exitedCount);
  useEffect(() => {
    if (exitedCount > prevExitedCountRef.current) {
      queueMicrotask(() => triggerDiskRefresh());
    }
    prevExitedCountRef.current = exitedCount;
  }, [exitedCount, triggerDiskRefresh]);

  const forgetSelection = useCallback(() => setSelected(null), []);

  const defaultShellId = resolveDefaultShell(capabilities, savedShellId);
  const availability = describeTerminalAvailability(capabilities, capabilitiesError);

  const openNewTerminal = useCallback(async (shellId = null, { cwd = '', rememberDefault = false } = {}) => {
    if (!workspacePath) {
      notify('Selecciona un workspace antes de abrir una terminal.', { tone: 'info' });
      return null;
    }

    const caps = capabilities ?? (await refreshCapabilities());
    const avail = describeTerminalAvailability(caps, caps ? null : capabilitiesError);
    if (!avail.available) {
      const detail = [avail.reason, avail.hint].filter(Boolean).join('\n');
      notify(detail || avail.title, { tone: 'info' });
      setTermLayout((prev) => (prev.placement === 'panel' ? { ...prev, panelOpen: true } : prev));
      return null;
    }

    const chosenShell = shellId || resolveDefaultShell(caps, savedShellId);
    if (rememberDefault && chosenShell) {
      shellPrefsStore.save(chosenShell);
      setSavedShellId(chosenShell);
    }

    setOpeningTerminal(true);
    try {
      const entry = await terminalStore.open(workspacePath, {
        shellId: chosenShell || undefined,
        cwd: cwd || '',
      });
      setTermLayout((prev) => (
        prev.placement === 'panel'
          ? { ...prev, panelOpen: true }
          : { ...prev, viewerFocus: 'terminal' }
      ));
      return entry;
    } catch (err) {
      notify(err?.message || 'No se pudo abrir la terminal.');
      if (err?.status === 403 || err?.status === 503) {
        refreshCapabilities();
      }
      return null;
    } finally {
      setOpeningTerminal(false);
    }
  }, [workspacePath, capabilities, capabilitiesError, savedShellId, refreshCapabilities]);

  const handleCloseTerminal = useCallback(async (id) => {
    try {
      await terminalStore.close(workspacePath, id);
    } catch (err) {
      notify(err?.message || 'No se pudo cerrar la terminal.');
    } finally {
      triggerDiskRefresh();
    }
  }, [workspacePath, triggerDiskRefresh]);

  const handleSelectTerminal = useCallback((id) => {
    terminalStore.select(workspacePath, id);
    setTermLayout((prev) => (prev.placement === 'tab' && prev.viewerFocus !== 'terminal' ? { ...prev, viewerFocus: 'terminal' } : prev));
  }, [workspacePath]);

  const handleTerminalFocus = useCallback(() => {
    terminalHadFocusRef.current = true;
  }, []);

  const handleTerminalBlur = useCallback(() => {
    terminalHadFocusRef.current = false;
    triggerDiskRefresh();
  }, [triggerDiskRefresh]);

  const handleWorkspaceInteract = useCallback((e) => {
    if (!terminalHadFocusRef.current) return;
    if (e?.target?.closest?.('[data-terminal-surface]')) return;
    terminalHadFocusRef.current = false;
    triggerDiskRefresh();
  }, [triggerDiskRefresh]);

  const handleSelectFile = useCallback(() => {
    if (hasTerminals) {
      terminalHadFocusRef.current = false;
      triggerDiskRefresh();
    }
    setTermLayout((prev) => (prev.placement === 'tab' && prev.viewerFocus === 'terminal' ? { ...prev, viewerFocus: 'file' } : prev));
  }, [hasTerminals, triggerDiskRefresh]);

  const handleTogglePlacement = useCallback(() => {
    setTermLayout((prev) => toggleTerminalPlacement(prev));
  }, []);

  const handleTogglePanel = useCallback((forceShow = false) => {
    const { nextLayout, shouldAutoOpen } = resolveCtrlBacktickAction(termLayout, terminals.length, { forceShow });
    setTermLayout(nextLayout);
    if (shouldAutoOpen && availability.available) {
      openNewTerminal(null, { rememberDefault: false });
    }
  }, [termLayout, terminals.length, availability.available, openNewTerminal]);

  const handleHidePanel = useCallback(() => {
    setTermLayout((prev) => ({ ...prev, panelOpen: false }));
    triggerDiskRefresh();
  }, [triggerDiskRefresh]);

  const handlePanelWidthCommit = useCallback((nextWidth) => {
    setTermLayout((prev) => (prev.panelWidth === nextWidth ? prev : { ...prev, panelWidth: nextWidth }));
  }, []);

  // Procesar órdenes lanzadas desde `Ctrl+\`` o la paleta de comandos de `App.jsx`
  useEffect(() => {
    if (!terminalCommand || terminalCommand.seq === handledCommandSeqRef.current) return undefined;
    const needsCapabilities =
      terminalCommand.type === 'new-terminal' ||
      ((terminalCommand.type === 'show-panel' || terminalCommand.type === 'toggle-panel') && terminals.length === 0);
    if (needsCapabilities && capabilities === null && capabilitiesError === null) return undefined;

    handledCommandSeqRef.current = terminalCommand.seq;
    const cmd = terminalCommand;
    queueMicrotask(() => {
      if (cmd.type === 'new-terminal') {
        openNewTerminal(null, { rememberDefault: false });
      } else if (cmd.type === 'show-panel') {
        handleTogglePanel(true);
      } else if (cmd.type === 'toggle-panel') {
        handleTogglePanel(false);
      } else if (cmd.type === 'toggle-placement') {
        handleTogglePlacement();
      }
      onTerminalCommandHandled?.(cmd.seq);
    });
    return undefined;
  }, [
    terminalCommand,
    capabilities,
    capabilitiesError,
    terminals.length,
    openNewTerminal,
    handleTogglePanel,
    handleTogglePlacement,
    onTerminalCommandHandled,
  ]);

  const showRightPanel = termLayout.placement === 'panel' && termLayout.panelOpen;

  return (
    <div ref={workbenchRef} style={{ display: 'flex', flex: 1, minWidth: 0, minHeight: 0 }}>
      <aside
        onPointerDownCapture={handleWorkspaceInteract}
        onFocusCapture={handleWorkspaceInteract}
        style={{ width: 260, minWidth: 180, borderRight: '1px solid var(--line)', display: 'flex', flexDirection: 'column' }}
      >
        <FileTree
          workspaceName={workspace?.name || ''}
          workspacePath={workspacePath}
          selectedPath={selected}
          refreshSignal={treeRefreshSignal}
          onSelectedMissing={forgetSelection}
          onOpenTerminalHere={(dir) => openNewTerminal(null, { cwd: dir, rememberDefault: false })}
          onOpenFile={(p) => {
            setSelected(p);
            viewerStore.open(workspacePath, p);
            handleSelectFile();
          }}
        />
      </aside>

      <section
        onPointerDownCapture={handleWorkspaceInteract}
        onFocusCapture={handleWorkspaceInteract}
        style={{ flex: 1, minWidth: 0, minHeight: 0 }}
      >
        <FileViewer
          workspacePath={workspacePath}
          terminalPlacement={termLayout.placement}
          terminalPanelOpen={termLayout.panelOpen}
          terminals={terminals}
          activeTerminalId={activeTerminalId}
          viewerFocus={termLayout.viewerFocus}
          capabilities={capabilities}
          capabilitiesError={capabilitiesError}
          defaultShellId={defaultShellId}
          openingTerminal={openingTerminal}
          onNewTerminal={(shellId, opts) => openNewTerminal(shellId, opts)}
          onRefreshCapabilities={refreshCapabilities}
          onSelectFile={handleSelectFile}
          onSelectTerminal={handleSelectTerminal}
          onCloseTerminal={handleCloseTerminal}
          onTogglePlacement={handleTogglePlacement}
          onTogglePanel={() => handleTogglePanel(false)}
          onTerminalFocus={handleTerminalFocus}
          onTerminalBlur={handleTerminalBlur}
        />
      </section>

      {showRightPanel && (
        <TerminalPanel
          workspacePath={workspacePath}
          containerRef={workbenchRef}
          width={termLayout.panelWidth}
          terminals={terminals}
          activeTerminalId={activeTerminalId}
          capabilities={capabilities}
          capabilitiesError={capabilitiesError}
          defaultShellId={defaultShellId}
          opening={openingTerminal}
          onSelectTerminal={handleSelectTerminal}
          onNewTerminal={(shellId, opts) => openNewTerminal(shellId, opts)}
          onCloseTerminal={handleCloseTerminal}
          onMoveToTab={handleTogglePlacement}
          onHide={handleHidePanel}
          onWidthCommit={handlePanelWidthCommit}
          onRefreshCapabilities={refreshCapabilities}
          onTerminalFocus={handleTerminalFocus}
          onTerminalBlur={handleTerminalBlur}
        />
      )}
    </div>
  );
}
