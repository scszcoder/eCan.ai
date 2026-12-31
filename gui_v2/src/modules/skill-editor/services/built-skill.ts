/**
 * Shows the skill the assistant just built (or was asked to open) in the Skill Editor.
 *
 * The assistant's chat panel is on every page, but only an open Skill Editor listens for canvas commands, so a skill
 * finished while the user was elsewhere never appeared. The finished turn (`skill_editor.chat.stream_end`) carries the
 * flowgram, its name and its data mapping: keep it here, go to the editor page (GlobalAgentChat), and let the editor
 * take it when it is ready (canvas-event-handler).
 */
import { eventBus } from '../../../utils/eventBus';

export const BUILT_SKILL_EVENT = 'skill_editor:built_skill';

export interface BuiltSkill {
  flowgram: { nodes: any[]; edges: any[] };
  skillName?: string;
  description?: string;
  dataMapping: Record<string, any> | null;
}

// Chats the user talked to in this app window. The cloud sends the same events to every computer on the account, and
// only the one in use should switch pages.
const sessionsUsedHere = new Set<string>();
let pending: BuiltSkill | null = null;
let shown = false;

export function noteSessionUsedHere(sessionId: string): void {
  sessionsUsedHere.add(sessionId);
}

function asObject(value: any): any {
  if (typeof value === 'string') {
    try { return JSON.parse(value); } catch { return null; }
  }
  return value && typeof value === 'object' ? value : null;
}

export function readBuiltSkill(payload: any): BuiltSkill | null {
  if (!payload || payload.managerHandoff) return null;              // a Manager build stays off the canvas
  if (payload.state !== 'complete' && payload.intent !== 'load_skill') return null;
  if (payload.intent === 'save_skill') return null;                 // it came from the canvas
  const flowgram = asObject(payload.flowgram);
  if (!flowgram || !Array.isArray(flowgram.nodes) || flowgram.nodes.length === 0) return null;
  return {
    flowgram: { nodes: flowgram.nodes, edges: Array.isArray(flowgram.edges) ? flowgram.edges : [] },
    skillName: payload.skillName || flowgram.metadata?.skillName || undefined,
    description: payload.skillDescription || flowgram.metadata?.description || undefined,
    dataMapping: asObject(payload.dataMapping),
  };
}

/** Called for every finished turn. */
export function handleSkillBuilt(payload: any): void {
  if (!sessionsUsedHere.has(String(payload?.sessionId || ''))) return;
  const built = readBuiltSkill(payload);
  if (!built) return;
  pending = built;
  eventBus.emit(BUILT_SKILL_EVENT);
}

/** The skill waiting to be shown; the caller shows it. */
export function takeBuiltSkill(): BuiltSkill | null {
  const built = pending;
  pending = null;
  if (built) shown = true;
  return built;
}

/** True once a built skill is on, or on its way to, the canvas: reopening the last file would replace it. */
export function hasBuiltSkill(): boolean {
  return shown || pending !== null;
}
