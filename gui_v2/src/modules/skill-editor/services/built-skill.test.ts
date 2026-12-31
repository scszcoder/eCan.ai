import { eventBus } from '../../../utils/eventBus';
import { BUILT_SKILL_EVENT, handleSkillBuilt, hasBuiltSkill, noteSessionUsedHere, readBuiltSkill, takeBuiltSkill } from './built-skill';

const done = {
  sessionId: 's1', state: 'complete', intent: 'create_flowgram', skillName: 'chip_prices',
  flowgram: { nodes: [{ id: 'start' }], edges: [] }, dataMapping: '{"node_transfers":{"start":{}}}',
};

describe('built skill', () => {
  it('ignores Manager builds, unfinished turns, saves and other computers', () => {
    expect(readBuiltSkill({ ...done, managerHandoff: { sessionId: 't' } })).toBeNull();
    expect(readBuiltSkill({ ...done, state: 'awaiting_plan_approval' })).toBeNull();
    expect(readBuiltSkill({ ...done, intent: 'save_skill' })).toBeNull();
    expect(readBuiltSkill({ ...done, flowgram: null })).toBeNull();
    handleSkillBuilt(done);                                  // a chat never used in this window
    expect(hasBuiltSkill()).toBe(false);
  });

  it('keeps a skill finished while the editor is closed until the editor takes it', () => {
    const seen = jest.fn();
    eventBus.on(BUILT_SKILL_EVENT, seen);
    noteSessionUsedHere('s1');
    handleSkillBuilt(done);
    expect(seen).toHaveBeenCalledTimes(1);
    expect(hasBuiltSkill()).toBe(true);
    const built = takeBuiltSkill();
    expect(built?.skillName).toBe('chip_prices');
    expect(built?.dataMapping).toEqual({ node_transfers: { start: {} } });
    expect(takeBuiltSkill()).toBeNull();                     // shown once
    expect(hasBuiltSkill()).toBe(true);                      // the last file must not be reopened over it
    eventBus.off(BUILT_SKILL_EVENT, seen);
  });

  it('shows a skill the user asked to open', () => {
    expect(readBuiltSkill({ ...done, state: 'idle', intent: 'load_skill' })?.skillName).toBe('chip_prices');
  });
});
