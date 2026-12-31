/**
 * Canvas Controller Service
 * 
 * Exposes flowgram editor methods for external control (e.g., from chat AI).
 * This service acts as a bridge between the chat panel and the editor canvas.
 * 
 * The controller is designed to be:
 * 1. Callable from IPC handlers (backend-initiated commands)
 * 2. Usable as MCP tools for the AI agent
 * 3. Accessible from the ChatPanel component
 */

import { 
  CanvasPosition, 
  NodeConfig, 
  EdgeDefinition,
  SkillEditorEvent,
  SkillEditorEventType,
} from '../types';
import { IPCAPI } from '../../../services/ipc/api';
import { useRunningNodeStore } from '../stores/running-node-store';
import { useUserStore } from '../../../stores/userStore';

// ============================================================
// Types
// ============================================================

export interface CanvasNode {
  id: string;
  type: string;
  label: string;
  position: CanvasPosition;
  data?: Record<string, unknown>;
}

export interface CanvasEdge {
  id: string;
  source: string;
  sourceHandle?: string;
  target: string;
  targetHandle?: string;
  label?: string;
}

export interface CanvasState {
  nodes: CanvasNode[];
  edges: CanvasEdge[];
  flowgramId?: string;
  flowgramName?: string;
}

export type CanvasCommandResult = {
  success: boolean;
  message?: string;
  data?: unknown;
  error?: string;
};

/** Callback type for canvas events */
export type CanvasEventCallback = (event: SkillEditorEvent) => void;

// ============================================================
// Canvas Controller Class
// ============================================================

/**
 * Convert an agent-generated (UI-format) flowgram into the editor's native
 * document shape. Used by loadFlowgram, and to save a flowgram without
 * loading it into the canvas (the Manager's background builds).
 */
export function flowgramToDocument(flowgramData: {
  nodes: Array<Record<string, any>>;
  edges: Array<Record<string, any>>;
}): { nodes: Array<Record<string, any>>; edges: Array<Record<string, any>> } {
  // Convert nodes to the native editor format.
  // The backend model_dump produces nodes with:
  //   meta.position, data.title, data.inputsValues, blocks, internal_edges/edges
  // The editor (initial-data / loadBundle) expects:
  //   meta.position, data (with title, inputsValues, etc.), top-level blocks & edges
  const nodes = flowgramData.nodes.map((node: any) => {
    // Position: prefer meta.position (native), fall back to top-level position
    const pos =
      node.meta?.position ??
      node.position ??
      { x: 100, y: 100 };

    // Data: prefer node.data (native, has title/inputsValues), fall back to assembled
    const dataObj = (node.data && typeof node.data === 'object' && Object.keys(node.data).length > 0)
      ? { ...node.data }
      : {
          title: node.label || node.title || node.id,
          ...(node.config || {}),
        };
    // Ensure title exists
    if (!dataObj.title) {
      dataObj.title = node.label || node.title || node.id;
    }

    const result: Record<string, any> = {
      id: node.id,
      type: node.type,
      meta: { position: pos },
      data: dataObj,
    };

    // Loop nodes: blocks and internal edges at TOP LEVEL (not inside data)
    const blocks = node.blocks;
    if (Array.isArray(blocks) && blocks.length > 0) {
      result.blocks = blocks;
    }
    // Internal edges: try internal_edges first, then edges (on loop nodes only)
    const internalEdges = node.internal_edges ?? (node.type === 'loop' ? node.edges : undefined);
    if (Array.isArray(internalEdges) && internalEdges.length > 0) {
      result.edges = internalEdges;
    }

    return result;
  });
  
  // Convert edges to the native editor format (sourceNodeID/targetNodeID).
  // Accept multiple legacy key names from the backend.
  const edges = flowgramData.edges.map((edge: any) => {
    const source =
      edge.sourceNodeID ??
      edge.source ??
      edge.sourceNodeId ??
      edge.from;
    const target =
      edge.targetNodeID ??
      edge.target ??
      edge.targetNodeId ??
      edge.to;
    const sourcePortID =
      edge.sourcePortID ??
      edge.sourcePortId ??
      edge.source_handle ??
      edge.sourceHandle ??
      edge.sourceAnchor;
    const targetPortID =
      edge.targetPortID ??
      edge.targetPortId ??
      edge.target_handle ??
      edge.targetHandle;

    const edgeObj: Record<string, any> = {
      sourceNodeID: source,
      targetNodeID: target,
    };
    if (sourcePortID) edgeObj.sourcePortID = sourcePortID;
    if (targetPortID) edgeObj.targetPortID = targetPortID;
    if (edge.label) edgeObj.label = edge.label;
    return edgeObj;
  });
  return { nodes, edges };
}

class CanvasControllerService {
  private static instance: CanvasControllerService | null = null;
  
  // Editor service references (set by EditorBridge component)
  private documentService: any = null;
  private commandService: any = null;
  private playground: any = null;
  private sheetsStore: any = null;
  private skillInfoStore: any = null;
  
  // Event listeners
  private eventListeners: Set<CanvasEventCallback> = new Set();
  
  // Session tracking
  private currentSessionId: string | null = null;
  
  private constructor() {}
  
  static getInstance(): CanvasControllerService {
    if (!CanvasControllerService.instance) {
      CanvasControllerService.instance = new CanvasControllerService();
    }
    return CanvasControllerService.instance;
  }
  
  // ==================== Service Registration ====================
  
  /**
   * Register editor services (called by EditorBridge component)
   */
  registerServices(services: {
    documentService?: any;
    commandService?: any;
    playground?: any;
    sheetsStore?: any;
    skillInfoStore?: any;
  }): void {
    if (services.documentService) this.documentService = services.documentService;
    if (services.commandService) this.commandService = services.commandService;
    if (services.playground) this.playground = services.playground;
    if (services.sheetsStore) this.sheetsStore = services.sheetsStore;
    if (services.skillInfoStore) this.skillInfoStore = services.skillInfoStore;
    
    console.log('[CanvasController] Services registered:', {
      hasDocument: !!this.documentService,
      hasCommand: !!this.commandService,
      hasPlayground: !!this.playground,
      hasSheets: !!this.sheetsStore,
      hasSkillInfo: !!this.skillInfoStore,
    });
  }
  
  /**
   * Check if services are available
   */
  isReady(): boolean {
    return !!(this.documentService && this.commandService);
  }
  
  // ==================== Event System ====================
  
  /**
   * Subscribe to canvas events
   */
  addEventListener(callback: CanvasEventCallback): () => void {
    this.eventListeners.add(callback);
    return () => this.eventListeners.delete(callback);
  }
  
  /**
   * Emit an event to all listeners
   */
  private emitEvent(type: SkillEditorEventType, payload: unknown): void {
    const event: SkillEditorEvent = {
      eventId: crypto.randomUUID(),
      type,
      timestamp: Date.now(),
      sessionId: this.currentSessionId || '',
      payload,
    } as SkillEditorEvent;
    
    this.eventListeners.forEach(callback => {
      try {
        callback(event);
      } catch (e) {
        console.error('[CanvasController] Event listener error:', e);
      }
    });
  }
  
  /**
   * Set current session ID for event tracking
   */
  setSessionId(sessionId: string): void {
    this.currentSessionId = sessionId;
  }
  
  // ==================== Canvas State ====================
  
  /**
   * Get current canvas state
   */
  getCanvasState(): CanvasState {
    console.log('[CanvasController] Getting canvas state');
    if (!this.documentService) {
      console.warn('[CanvasController] Document service not available');
      return { nodes: [], edges: [] };
    }
    
    try {
      const nodes = this.documentService.getNodes?.() || [];
      const edges = this.documentService.getEdges?.() || [];
      
      const state = {
        nodes: nodes.map((n: any) => ({
          id: n.id,
          type: n.type || n.data?.nodeType || 'unknown',
          label: n.data?.label || n.data?.title || n.id,
          position: { x: n.position?.x || 0, y: n.position?.y || 0 },
          data: n.data,
        })),
        edges: edges.map((e: any) => ({
          id: e.id,
          source: e.source,
          sourceHandle: e.sourceHandle,
          target: e.target,
          targetHandle: e.targetHandle,
          label: e.label,
        })),
        flowgramId: this.skillInfoStore?.getState?.()?.skillInfo?.id,
        flowgramName: this.skillInfoStore?.getState?.()?.skillInfo?.skillName,
      };
      console.log('[CanvasController] Canvas state:', { nodeCount: state.nodes.length, edgeCount: state.edges.length });
      return state;
    } catch (e) {
      console.error('[CanvasController] Error getting canvas state:', e);
      return { nodes: [], edges: [] };
    }
  }
  
  // ==================== Node Operations ====================
  
  /**
   * Add a node to the canvas
   */
  async addNode(
    nodeType: string,
    position: CanvasPosition,
    config?: NodeConfig
  ): Promise<CanvasCommandResult> {
    console.log('[CanvasController] Adding node:', { nodeType, position, config });
    if (!this.isReady()) {
      console.error('[CanvasController] Not ready - cannot add node');
      return { success: false, error: 'Canvas controller not ready' };
    }
    
    try {
      const nodeId = `node_${Date.now()}_${Math.random().toString(36).substr(2, 9)}`;
      
      // Create node data based on type
      const nodeData = {
        id: nodeId,
        type: nodeType,
        position,
        data: {
          nodeType,
          label: config?.label || nodeType,
          ...config?.inputsValues,
          ...config?.config,
        },
      };
      
      // Use command service to add node
      if (this.commandService?.executeCommand) {
        await this.commandService.executeCommand('workflow.node.add', nodeData);
      } else if (this.documentService?.addNode) {
        this.documentService.addNode(nodeData);
      }
      
      this.emitEvent('canvas.add_node', { nodeId, nodeType, position, config });
      
      console.log('[CanvasController] Node added successfully:', nodeId);
      return { 
        success: true, 
        message: `Added ${nodeType} node`,
        data: { nodeId }
      };
    } catch (e) {
      const error = e instanceof Error ? e.message : String(e);
      console.error('[CanvasController] Error adding node:', e);
      return { success: false, error };
    }
  }
  
  /**
   * Remove a node from the canvas
   */
  async removeNode(nodeId: string): Promise<CanvasCommandResult> {
    console.log('[CanvasController] Removing node:', nodeId);
    if (!this.isReady()) {
      console.error('[CanvasController] Not ready - cannot remove node');
      return { success: false, error: 'Canvas controller not ready' };
    }
    
    try {
      if (this.commandService?.executeCommand) {
        await this.commandService.executeCommand('workflow.node.delete', { nodeId });
      } else if (this.documentService?.removeNode) {
        this.documentService.removeNode(nodeId);
      }
      
      this.emitEvent('canvas.remove_node', { nodeId });
      
      console.log('[CanvasController] Node removed successfully:', nodeId);
      return { success: true, message: `Removed node ${nodeId}` };
    } catch (e) {
      const error = e instanceof Error ? e.message : String(e);
      console.error('[CanvasController] Error removing node:', e);
      return { success: false, error };
    }
  }
  
  /**
   * Update a node's configuration
   */
  async updateNode(
    nodeId: string,
    config: Partial<NodeConfig>,
    position?: CanvasPosition
  ): Promise<CanvasCommandResult> {
    if (!this.isReady()) {
      return { success: false, error: 'Canvas controller not ready' };
    }
    
    try {
      const updateData: any = { nodeId };
      if (config) updateData.data = config;
      if (position) updateData.position = position;
      
      if (this.commandService?.executeCommand) {
        await this.commandService.executeCommand('workflow.node.update', updateData);
      } else if (this.documentService?.updateNode) {
        this.documentService.updateNode(nodeId, updateData);
      }
      
      this.emitEvent('canvas.update_node', { nodeId, config, position });
      
      return { success: true, message: `Updated node ${nodeId}` };
    } catch (e) {
      const error = e instanceof Error ? e.message : String(e);
      console.error('[CanvasController] Error updating node:', e);
      return { success: false, error };
    }
  }
  
  // ==================== Edge Operations ====================
  
  /**
   * Add an edge between nodes
   */
  async addEdge(edge: EdgeDefinition): Promise<CanvasCommandResult> {
    console.log('[CanvasController] Adding edge:', edge);
    if (!this.isReady()) {
      console.error('[CanvasController] Not ready - cannot add edge');
      return { success: false, error: 'Canvas controller not ready' };
    }
    
    try {
      const edgeId = `edge_${Date.now()}_${Math.random().toString(36).substr(2, 9)}`;
      
      const edgeData = {
        id: edgeId,
        source: edge.sourceNodeId,
        sourceHandle: edge.sourceHandle,
        target: edge.targetNodeId,
        targetHandle: edge.targetHandle,
        label: edge.label,
      };
      
      if (this.commandService?.executeCommand) {
        await this.commandService.executeCommand('workflow.edge.add', edgeData);
      } else if (this.documentService?.addEdge) {
        this.documentService.addEdge(edgeData);
      }
      
      this.emitEvent('canvas.add_edge', { edgeId, ...edge });
      
      console.log('[CanvasController] Edge added successfully:', edgeId);
      return { 
        success: true, 
        message: `Added edge from ${edge.sourceNodeId} to ${edge.targetNodeId}`,
        data: { edgeId }
      };
    } catch (e) {
      const error = e instanceof Error ? e.message : String(e);
      console.error('[CanvasController] Error adding edge:', e);
      return { success: false, error };
    }
  }
  
  /**
   * Remove an edge
   */
  async removeEdge(edgeId: string): Promise<CanvasCommandResult> {
    if (!this.isReady()) {
      return { success: false, error: 'Canvas controller not ready' };
    }
    
    try {
      if (this.commandService?.executeCommand) {
        await this.commandService.executeCommand('workflow.edge.delete', { edgeId });
      } else if (this.documentService?.removeEdge) {
        this.documentService.removeEdge(edgeId);
      }
      
      this.emitEvent('canvas.remove_edge', { edgeId });
      
      return { success: true, message: `Removed edge ${edgeId}` };
    } catch (e) {
      const error = e instanceof Error ? e.message : String(e);
      console.error('[CanvasController] Error removing edge:', e);
      return { success: false, error };
    }
  }
  
  // ==================== Flowgram Operations ====================
  
  /**
   * Load a flowgram from JSON data into the canvas
   * This is used when the AI generates a new flowgram
   */
  async loadFlowgram(flowgramData: {
    nodes: Array<Record<string, any>>;
    edges: Array<Record<string, any>>;
    metadata?: {
      skillName?: string;
      description?: string;
      [key: string]: unknown;
    };
  }, config?: Record<string, any>): Promise<CanvasCommandResult> {
    console.log('[CanvasController] Loading flowgram:', {
      nodeCount: flowgramData.nodes?.length || 0,
      edgeCount: flowgramData.edges?.length || 0,
      metadata: flowgramData.metadata,
    });
    
    if (!this.isReady()) {
      console.error('[CanvasController] Not ready - cannot load flowgram');
      return { success: false, error: 'Canvas controller not ready' };
    }
    
    try {
      const skillName = flowgramData.metadata?.skillName || 'generated_skill';
      const description = flowgramData.metadata?.description || 'Generated by AI';
      
      const { nodes: convertedNodes, edges: convertedEdges } = flowgramToDocument(flowgramData);
      
      console.log('[CanvasController] Converted nodes:', convertedNodes.length);
      console.log('[CanvasController] Converted edges:', convertedEdges.length);
      
      // Load document into the editor via loadBundle (replaces any existing sheet).
      // initMain() is a no-op when the 'main' sheet already exists, so we must
      // use loadBundle() which fully replaces sheet state and bumps revision,
      // causing ActiveSheetBinder to call ctx.document.fromJSON(doc).
      if (this.sheetsStore?.getState) {
        const document = {
          nodes: convertedNodes,
          edges: convertedEdges,
        };
        const syntheticBundle = {
          mainSheetId: 'main',
          sheets: [{
            id: 'main',
            name: 'Main',
            document,
            createdAt: Date.now(),
            lastOpenedAt: Date.now(),
          }],
          openTabs: ['main'],
          activeSheetId: 'main',
        };
        console.log('[CanvasController] Loading flowgram via loadBundle');
        this.sheetsStore.getState().loadBundle(syntheticBundle);
      }
      
      // Update skill info
      // Deferred to next microtask to avoid re-render cascade during loadFlowgram
      if (this.skillInfoStore?.getState) {
        const { setSkillInfo, setCurrentFilePath } = this.skillInfoStore.getState();
        if (setSkillInfo) {
          const infoPayload = {
            skillName,
            description,
            ...(config ? { config } : {}),
            workFlow: {
              nodes: convertedNodes,
              edges: convertedEdges,
            },
          };
          queueMicrotask(() => {
            try {
              setSkillInfo(infoPayload);
              // Clear currentFilePath so the next Save treats this as a first-time save
              // and creates the proper nested directory structure.
              setCurrentFilePath(null);
              console.log('[CanvasController] setSkillInfo applied:', { skillName, description });
              console.log('[CanvasController] currentFilePath cleared for first-time save');
            } catch (err) {
              console.warn('[CanvasController] setSkillInfo error (non-fatal):', err);
            }
          });
        }
      }
      
      this.emitEvent('canvas.load_flowgram', { 
        skillName, 
        nodeCount: convertedNodes.length,
        edgeCount: convertedEdges.length,
      });
      
      console.log('[CanvasController] Flowgram loaded successfully');
      return { 
        success: true, 
        message: `Loaded flowgram: ${skillName} with ${convertedNodes.length} nodes`,
        data: { skillName, nodeCount: convertedNodes.length, edgeCount: convertedEdges.length }
      };
    } catch (e) {
      const error = e instanceof Error ? e.message : String(e);
      console.error('[CanvasController] Error loading flowgram:', e);
      return { success: false, error };
    }
  }
  
  /**
   * Create a new flowgram
   */
  async createFlowgram(name: string, description?: string): Promise<CanvasCommandResult> {
    try {
      // Clear current canvas
      if (this.sheetsStore?.initMain) {
        const emptyDoc = { nodes: [], edges: [] };
        this.sheetsStore.initMain(emptyDoc);
      }
      
      // Update skill info
      if (this.skillInfoStore?.getState) {
        const { setSkillInfo } = this.skillInfoStore.getState();
        setSkillInfo?.({
          skillName: name,
          description: description || '',
          workFlow: { nodes: [], edges: [] },
        });
      }
      
      this.emitEvent('canvas.create_flowgram', { name, description });
      
      return { success: true, message: `Created flowgram: ${name}` };
    } catch (e) {
      const error = e instanceof Error ? e.message : String(e);
      console.error('[CanvasController] Error creating flowgram:', e);
      return { success: false, error };
    }
  }
  
  /**
   * Clear all nodes and edges from canvas
   */
  async clearCanvas(): Promise<CanvasCommandResult> {
    if (!this.isReady()) {
      return { success: false, error: 'Canvas controller not ready' };
    }
    
    try {
      const state = this.getCanvasState();
      
      // Remove all edges first
      for (const edge of state.edges) {
        await this.removeEdge(edge.id);
      }
      
      // Then remove all nodes
      for (const node of state.nodes) {
        await this.removeNode(node.id);
      }
      
      this.emitEvent('canvas.clear_canvas', { confirmed: true });
      
      return { success: true, message: 'Canvas cleared' };
    } catch (e) {
      const error = e instanceof Error ? e.message : String(e);
      console.error('[CanvasController] Error clearing canvas:', e);
      return { success: false, error };
    }
  }
  
  // ==================== Run Controls ====================
  
  /**
   * Get current skill data for running
   */
  private getCurrentSkillData(): Record<string, unknown> | null {
    try {
      if (!this.skillInfoStore?.getState) return null;
      const { skillInfo } = this.skillInfoStore.getState();
      if (!skillInfo) return null;
      
      // Get sheets data
      let sheetsData = null;
      if (this.sheetsStore?.getState) {
        const sheetsState = this.sheetsStore.getState();
        sheetsData = {
          sheets: Object.entries(sheetsState.sheets || {}).map(([id, sheet]: [string, any]) => ({
            id,
            name: sheet.name,
            document: sheet.document,
          })),
          order: sheetsState.order,
          activeSheetId: sheetsState.activeSheetId,
        };
      }
      
      return {
        ...skillInfo,
        diagram: {
          workFlow: skillInfo.workFlow,
          bundle: sheetsData,
        },
      };
    } catch (e) {
      console.error('[CanvasController] Error getting skill data:', e);
      return null;
    }
  }
  
  /**
   * Trigger flowgram run (delegates to existing run_skill IPC)
   */
  async runFlowgram(input?: Record<string, unknown>): Promise<CanvasCommandResult> {
    console.log('[CanvasController] Running flowgram with input:', input);
    try {
      const runId = `run_${Date.now()}`;
      this.emitEvent('run.start', { runId, input });
      
      // Get current skill data
      const skillData = this.getCurrentSkillData();
      if (!skillData) {
        return { success: false, error: 'No skill data available' };
      }
      
      // Call existing run_skill IPC handler
      console.log('[CanvasController] Calling run_skill IPC');
      const api = IPCAPI.getInstance();
      const response = await api.runSkillViaIPC(skillData);
      console.log('[CanvasController] run_skill response:', { success: response.success });
      
      if (response.success) {
        return { 
          success: true, 
          message: 'Run initiated',
          data: { runId, result: response.data }
        };
      } else {
        return { 
          success: false, 
          error: response.error?.message || 'Failed to start run'
        };
      }
    } catch (e) {
      const error = e instanceof Error ? e.message : String(e);
      console.error('[CanvasController] Error running flowgram:', e);
      return { success: false, error };
    }
  }
  
  /**
   * Single step execution
   */
  async stepFlowgram(): Promise<CanvasCommandResult> {
    try {
      const runId = `step_${Date.now()}`;
      this.emitEvent('run.step', { runId });
      
      // Call existing step_run_skill IPC handler
      const api = IPCAPI.getInstance();
      const response = await api.stepRunSkillViaIPC();
      
      if (response.success) {
        return { success: true, message: 'Step initiated', data: response.data };
      } else {
        return { success: false, error: response.error?.message || 'Failed to step' };
      }
    } catch (e) {
      const error = e instanceof Error ? e.message : String(e);
      console.error('[CanvasController] Error stepping flowgram:', e);
      return { success: false, error };
    }
  }
  
  /**
   * Pause execution
   */
  async pauseFlowgram(): Promise<CanvasCommandResult> {
    console.log('[CanvasController] Pausing flowgram');
    try {
      this.emitEvent('run.pause', { runId: 'current' });
      
      // Call existing pause_run_skill IPC handler
      const api = IPCAPI.getInstance();
      const response = await api.pauseRunSkillViaIPC();
      console.log('[CanvasController] pause_run_skill response:', { success: response.success });
      
      if (response.success) {
        return { success: true, message: 'Pause requested', data: response.data };
      } else {
        return { success: false, error: response.error?.message || 'Failed to pause' };
      }
    } catch (e) {
      const error = e instanceof Error ? e.message : String(e);
      console.error('[CanvasController] Error pausing flowgram:', e);
      return { success: false, error };
    }
  }
  
  /**
   * Resume execution
   */
  async resumeFlowgram(): Promise<CanvasCommandResult> {
    console.log('[CanvasController] Resuming flowgram');
    try {
      this.emitEvent('run.resume', { runId: 'current' });
      
      // Call existing resume_run_skill IPC handler
      const api = IPCAPI.getInstance();
      const response = await api.resumeRunSkillViaIPC();
      console.log('[CanvasController] resume_run_skill response:', { success: response.success });
      
      if (response.success) {
        return { success: true, message: 'Resume requested', data: response.data };
      } else {
        return { success: false, error: response.error?.message || 'Failed to resume' };
      }
    } catch (e) {
      const error = e instanceof Error ? e.message : String(e);
      console.error('[CanvasController] Error resuming flowgram:', e);
      return { success: false, error };
    }
  }
  
  /**
   * Stop execution
   */
  async stopFlowgram(): Promise<CanvasCommandResult> {
    console.log('[CanvasController] Stopping flowgram');
    try {
      this.emitEvent('run.stop', { runId: 'current', reason: 'User requested' });
      
      // Prefer cancelling with real runtime identifiers.
      const api = IPCAPI.getInstance();
      const runningState = useRunningNodeStore.getState();
      const username = useUserStore.getState().username;
      const activeRunId = runningState.activeRunId;
      const latestTracked =
        [...(runningState.devTasks || [])]
          .sort((a, b) => b.startedAt - a.startedAt)[0];
      const effectiveRunId = activeRunId || latestTracked?.runId || null;
      const effectiveSkillId = latestTracked?.skillId || null;

      const response = username
        ? await api.cancelRunSkill(username, {
            ...(effectiveRunId ? { run_id: effectiveRunId } : {}),
            ...(effectiveSkillId ? { skill_id: effectiveSkillId } : {}),
          })
        : await api.cancelRunSkillViaIPC();
      console.log('[CanvasController] cancel_run_skill response:', { success: response.success });
      
      if (response.success) {
        return { success: true, message: 'Stop requested', data: response.data };
      } else {
        return { success: false, error: response.error?.message || 'Failed to stop' };
      }
    } catch (e) {
      const error = e instanceof Error ? e.message : String(e);
      console.error('[CanvasController] Error stopping flowgram:', e);
      return { success: false, error };
    }
  }
}

// Export singleton instance
export const canvasController = CanvasControllerService.getInstance();

// Export for use in components
export default canvasController;
