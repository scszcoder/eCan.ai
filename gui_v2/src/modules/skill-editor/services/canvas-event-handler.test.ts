const loadFlowgram = jest.fn().mockResolvedValue({ success: true });
let ready = false;
jest.mock('./canvas-controller', () => ({
  canvasController: { isReady: () => ready, loadFlowgram: (...a: any[]) => loadFlowgram(...a) },
  flowgramToDocument: (f: any) => f,
}));
jest.mock('./skill-loader', () => ({
  applyDataMappingToSkillInfo: (info: any, m: any) => { info.config = { skill_mapping: m }; },
}));
jest.mock('../../../services/ipc', () => ({ ipcClient: {} }));
jest.mock('../../../config/platform', () => ({ detectPlatform: () => 'desktop' }));

import { eventBus } from '../../../utils/eventBus';
import { handleSkillBuilt, noteSessionUsedHere } from './built-skill';
import { canvasEventHandler } from './canvas-event-handler';

const flush = () => new Promise((r) => setTimeout(r, 20));
const flowgram = { nodes: [{ id: 'start' }], edges: [] };
const done = { sessionId: 's1', state: 'complete', skillName: 'chip_prices', flowgram, dataMapping: { a: 1 } };

describe('canvas event handler', () => {
  beforeEach(() => { loadFlowgram.mockClear(); noteSessionUsedHere('s1'); });

  it('loads a skill that finished while the editor was closed, when the editor opens', async () => {
    handleSkillBuilt(done);
    await flush();
    expect(loadFlowgram).not.toHaveBeenCalled();
    ready = true;
    canvasEventHandler.startListening();
    await flush();
    expect(loadFlowgram).toHaveBeenCalledTimes(1);
    expect(loadFlowgram.mock.calls[0][0].metadata.skillName).toBe('chip_prices');
    expect(loadFlowgram.mock.calls[0][1]).toEqual({ skill_mapping: { a: 1 } });
    canvasEventHandler.stopListening();
  });

  it('handles each event once after the page was left and opened again', async () => {
    canvasEventHandler.startListening();
    canvasEventHandler.stopListening();
    canvasEventHandler.startListening();
    eventBus.emit('skill_editor:event', { type: 'canvas.load_flowgram_data', flowgram });
    await flush();
    expect(loadFlowgram).toHaveBeenCalledTimes(1);
    canvasEventHandler.stopListening();
    eventBus.emit('skill_editor:event', { type: 'canvas.load_flowgram_data', flowgram });
    await flush();
    expect(loadFlowgram).toHaveBeenCalledTimes(1);
  });
});
