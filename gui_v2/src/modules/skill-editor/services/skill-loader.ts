/**
 * Skill Loader Service
 * 
 * Unified entry point for loading skill files with automatic schema migration.
 * All file loading should go through this service to ensure:
 * 1. Consistent migration handling
 * 2. Automatic save after migration
 * 3. Proper schemaVersion tracking
 */

import { IPCAPI } from '../../../services/ipc/api';
import '../../../services/ipc/file-api';
import { SkillInfo } from '../typings/skill-info';
import { migrateDocument, migrateBundle, CURRENT_SCHEMA_VERSION } from './schema-migration';
import { normalizeBundle, looksLikeBundle, SheetsBundle } from '../utils/bundle-utils';
import { sanitizeApiKeysDeep } from '../utils/sanitize-utils';
import { detectPlatform } from '../../../config/platform';

export interface SkillLoadResult {
  success: boolean;
  skillInfo?: SkillInfo;
  bundle?: SheetsBundle;
  filePath: string;
  bundlePath?: string;
  dataMapping?: string;
  dataMappingPath?: string;
  migrated: boolean;
  error?: string;
}

export interface SkillLoadOptions {
  autoSaveMigrated?: boolean;
  lightweight?: boolean;
}

const DEFAULT_DATA_MAPPING = {
  developing: { mappings: [], options: { strict: false, apply_order: 'top_down' } },
  released: { mappings: [], options: { strict: true, apply_order: 'top_down' } },
  node_transfers: {},
  event_data_mapping: {},
};

const DEFAULT_DATA_MAPPING_JSON = JSON.stringify(DEFAULT_DATA_MAPPING, null, 2);

function deriveDataMappingPath(filePath: string): string {
  const normalized = String(filePath || '').replace(/\\/g, '/');
  if (normalized.includes('/diagram_dir/')) {
    const root = normalized.split('/diagram_dir/')[0];
    return `${root}/data_mapping.json`;
  }
  const baseDir = normalized.replace(/\/[^/]+$/, '');
  return `${baseDir}/data_mapping.json`;
}

async function loadDefaultDataMappingJson(isWeb: boolean): Promise<string> {
  if (!isWeb) {
    return DEFAULT_DATA_MAPPING_JSON;
  }
  try {
    const resp = await fetch('/skills/data_mapping.json', { cache: 'no-store' });
    if (resp.ok) {
      const text = await resp.text();
      return text || DEFAULT_DATA_MAPPING_JSON;
    }
  } catch {
    // ignore
  }
  return DEFAULT_DATA_MAPPING_JSON;
}

export function applyDataMappingToSkillInfo(skillInfo: SkillInfo, dataMapping: any) {
  if (!dataMapping || typeof dataMapping !== 'object') return;

  const developing = dataMapping.developing || DEFAULT_DATA_MAPPING.developing;
  const released = dataMapping.released || DEFAULT_DATA_MAPPING.released;

  const eventDataMapping = dataMapping.event_data_mapping || dataMapping.event_routing || {};

  skillInfo.config = {
    ...(skillInfo.config || {}),
    skill_mapping: {
      developing,
      released,
      event_data_mapping: eventDataMapping,
    },
  } as any;

  const nodeTransfers = dataMapping.node_transfers || {};
  const nodes = (skillInfo as any)?.workFlow?.nodes || [];
  nodes.forEach((node: any) => {
    const nodeKey = (node?.data?.name || node?.id || '').toString();
    const mappingRules = nodeTransfers[nodeKey];
    if (mappingRules && typeof mappingRules === 'object') {
      node.data = { ...(node.data || {}), mapping_rules: mappingRules };
    }
  });
}

/**
 * Load a skill file with automatic migration
 * This is the unified entry point for all skill file loading
 */
export async function loadSkillFile(
  filePath: string,
  options: SkillLoadOptions = {}
): Promise<SkillLoadResult> {
  const isWeb = detectPlatform() === 'web';
  // IPCAPI methods internally handle web vs desktop routing, so always get the instance
  const ipcApi = IPCAPI.getInstance();
  const autoSaveMigrated = options.autoSaveMigrated !== false;
  const lightweight = options.lightweight === true;
  const nowIso = new Date().toISOString();
  
  try {
    const totalStart = performance.now();
    console.time(`[Perf][SkillLoader] total ${filePath}`);
    console.log('[SkillLoader] Loading skill file:', filePath);
    
    // 1. Read the main skill file
    const openSkillFile = async () => {
      const start = performance.now();
      const response = await ipcApi.openSkillFile(filePath).catch((e) => {
        console.error('[SkillLoader] openSkillFile error:', e);
        return null;
      });
      console.log('[Perf][SkillLoader] openSkillFile duration:', `${(performance.now() - start).toFixed(1)}ms`, filePath);
      console.log('[SkillLoader] openSkillFile response:', response);
      // response is APIResponse<T> with { success, data, error }
      if (!response || !response.success || !response.data) {
        return { success: false, error: response?.error?.message || 'Failed to read skill file', data: null } as any;
      }
      // response.data is the actual file content object { content, filePath, fileName, ... }
      return { success: true, data: response.data } as any;
    };

    const readSkillFile = async (path: string) => {
      const start = performance.now();
      const response = await ipcApi.readSkillFile(path).catch((e) => {
        console.error('[SkillLoader] readSkillFile error:', e);
        return null;
      });
      console.log('[Perf][SkillLoader] readSkillFile duration:', `${(performance.now() - start).toFixed(1)}ms`, path);
      console.log('[SkillLoader] readSkillFile response:', response);
      if (!response || !response.success || !response.data) return null;
      // response.data could be array or single item
      const list = Array.isArray(response.data) ? response.data : [response.data];
      const normalized = String(path).replace(/\\/g, '/');
      const match = list.find((item) => String(item?.filePath || '').replace(/\\/g, '/') === normalized) || list[0];
      return match ? ({ success: true, data: match } as any) : null;
    };

    const writeSkillFile = async (path: string, content: string) => {
      return ipcApi.writeSkillFile({ filePath: path, content });
    };

    let fileResponse = await openSkillFile();
    if (!fileResponse.success || !fileResponse.data) {
      const fallbackResp = await readSkillFile(filePath);
      if (!fallbackResp || !fallbackResp.success || !fallbackResp.data) {
        const err1 = typeof (fileResponse as any).error === 'string' ? (fileResponse as any).error : '';
        return {
          success: false,
          filePath,
          migrated: false,
          error: err1 || 'Failed to read skill file',
        };
      }
      fileResponse = fallbackResp as any;
    }
    
    const mainParseStart = performance.now();
    const parsed = JSON.parse(fileResponse.data.content);
    console.log('[Perf][SkillLoader] main JSON.parse duration:', `${(performance.now() - mainParseStart).toFixed(1)}ms`, filePath);
    let migrated = false;
    let bundle: SheetsBundle | undefined;
    let bundlePath: string | undefined;
    let dataMappingPath: string | undefined;
    let dataMappingJson: string | undefined;

    // Derive a stable skill name from file path (folder before diagram_dir or filename)
    let nameFromPath = '';
    try {
      const norm = String(filePath).replace(/\\/g, '/');
      const parts = norm.split('/');
      const diagramIdx = parts.lastIndexOf('diagram_dir');
      if (diagramIdx > 0) {
        const folder = parts[diagramIdx - 1];
        nameFromPath = folder?.replace(/_skill$/i, '') || '';
      }
      if (!nameFromPath) {
        const fileName = parts[parts.length - 1] || '';
        nameFromPath = fileName.replace(/\.json$/i, '').replace(/_skill$/i, '');
      }
    } catch {
      // ignore
    }

    // If the selected file itself is a bundle JSON, load it as bundle (multi-sheet)
    if (looksLikeBundle(parsed)) {
      const normalizedBundle = normalizeBundle(parsed);
      if (!normalizedBundle) {
        return {
          success: false,
          filePath,
          migrated: false,
          error: 'Invalid bundle format',
        };
      }

      const bundleFromMainFile = normalizedBundle;
      bundle = bundleFromMainFile;
      bundlePath = filePath;

      const mainSheet =
        bundleFromMainFile.sheets.find((s) => s.id === bundleFromMainFile.mainSheetId) || bundleFromMainFile.sheets[0];
      const mainDoc = (mainSheet as any)?.document || { nodes: [], edges: [] };

      const syntheticSkillInfo: SkillInfo = {
        skillId: '',
        skillName: nameFromPath || 'Skill',
        version: '1.0.0',
        lastModified: nowIso,
        workFlow: mainDoc as any,
        schemaVersion: (parsed as any)?.schemaVersion,
      };

      const bundleMigrationStart = performance.now();
      const bundleMigrationResult = migrateBundle(bundleFromMainFile);
      console.log('[Perf][SkillLoader] main-file bundle migration duration:', `${(performance.now() - bundleMigrationStart).toFixed(1)}ms`, bundlePath || filePath);
      migrated = bundleMigrationResult.migratedCount > 0;
      if (migrated) {
        console.log('[SkillLoader] Bundle migration applied (main file bundle):', bundleMigrationResult);
      } else {
        console.log('[SkillLoader] Bundle migration not applied (main file bundle):', bundleMigrationResult);
      }

      // IMPORTANT: if the main selected file is the bundle itself, never overwrite it with SkillInfo JSON
      if (migrated && autoSaveMigrated) {
        try {
          const sanitizedBundle = JSON.parse(JSON.stringify(bundleFromMainFile));
          (sanitizedBundle as any).schemaVersion = CURRENT_SCHEMA_VERSION;
          sanitizeApiKeysDeep(sanitizedBundle);
          await writeSkillFile(bundlePath, JSON.stringify(sanitizedBundle, null, 2));
          console.log('[SkillLoader] Saved migrated bundle file (main file bundle):', bundlePath);
        } catch (saveErr) {
          console.warn('[SkillLoader] Failed to auto-save migrated bundle (main file bundle):', saveErr);
        }
      }

      try {
        dataMappingPath = deriveDataMappingPath(filePath);
        const mappingResp = await readSkillFile(dataMappingPath);
        if (mappingResp?.success && mappingResp.data?.content) {
          dataMappingJson = mappingResp.data.content as string;
        } else {
          dataMappingJson = await loadDefaultDataMappingJson(isWeb);
        }
      } catch {
        dataMappingJson = await loadDefaultDataMappingJson(isWeb);
      }

      try {
        const mappingParseStart = performance.now();
        const parsedMapping = dataMappingJson ? JSON.parse(dataMappingJson) : null;
        console.log('[Perf][SkillLoader] data mapping parse duration:', `${(performance.now() - mappingParseStart).toFixed(1)}ms`, dataMappingPath || filePath);
        if (parsedMapping) {
          applyDataMappingToSkillInfo(syntheticSkillInfo, parsedMapping);
        }
      } catch {
        // ignore invalid mapping JSON
      }

      console.timeEnd(`[Perf][SkillLoader] total ${filePath}`);
      console.log('[Perf][SkillLoader] total duration:', `${(performance.now() - totalStart).toFixed(1)}ms`, filePath);
      return {
        success: true,
        skillInfo: syntheticSkillInfo,
        bundle,
        filePath,
        bundlePath,
        dataMapping: dataMappingJson,
        dataMappingPath,
        migrated,
      };
    }

    const skillInfo = parsed as SkillInfo;

    // 1.5. Normalize skillName (remove _skill suffix, derive from folder if needed)
    try {
      if (nameFromPath) {
        skillInfo.skillName = nameFromPath;
      }
    } catch {
      // Keep original skillName if normalization fails
    }

    if (lightweight) {
      if (skillInfo.workFlow) {
        const docMigrationStart = performance.now();
        const docMigrationResult = migrateDocument(skillInfo.workFlow, (skillInfo as any).schemaVersion);
        console.log('[Perf][SkillLoader] lightweight document migration duration:', `${(performance.now() - docMigrationStart).toFixed(1)}ms`, filePath);
        migrated = docMigrationResult.migrated;
      }

      console.log('[SkillLoader] Lightweight mode: skipping bundle discovery and data mapping on initial load');
      console.timeEnd(`[Perf][SkillLoader] total ${filePath}`);
      console.log('[Perf][SkillLoader] total duration:', `${(performance.now() - totalStart).toFixed(1)}ms`, filePath);
      return {
        success: true,
        skillInfo,
        filePath,
        migrated,
      };
    }
    
    // 2. Try to load bundle file
    const idx = filePath.toLowerCase().lastIndexOf('.json');
    const base = idx !== -1 ? filePath.slice(0, idx) : filePath;
    const bundleCandidates = [`${base}_bundle.json`, `${base}-bundle.json`];
    
    for (const candidatePath of bundleCandidates) {
      try {
        const bundleResp = await readSkillFile(candidatePath);
        if (bundleResp.success && bundleResp.data) {
          const bundleParseStart = performance.now();
          const maybeBundle = JSON.parse(bundleResp.data.content);
          console.log('[Perf][SkillLoader] bundle candidate parse duration:', `${(performance.now() - bundleParseStart).toFixed(1)}ms`, candidatePath);
          if (looksLikeBundle(maybeBundle)) {
            const normalizedBundle = normalizeBundle(maybeBundle);
            if (normalizedBundle) {
              bundle = normalizedBundle;
              bundlePath = candidatePath;
              console.log('[SkillLoader] Found bundle:', candidatePath, 'sheets:', bundle.sheets.length);
              break;
            }
          }
        }
      } catch {
        // Bundle file doesn't exist or failed to parse, continue
      }
    }
    
    // 3. Apply migration
    if (bundle) {
      // Migrate bundle (which migrates all sheet documents)
      const bundleMigrationStart = performance.now();
      const bundleMigrationResult = migrateBundle(bundle);
      console.log('[Perf][SkillLoader] bundle migration duration:', `${(performance.now() - bundleMigrationStart).toFixed(1)}ms`, bundlePath || filePath);
      migrated = bundleMigrationResult.migratedCount > 0;
      
      if (migrated) {
        console.log('[SkillLoader] Bundle migration applied:', bundleMigrationResult);
      } else {
        console.log('[SkillLoader] Bundle migration not applied:', bundleMigrationResult);
      }
    } else if (skillInfo.workFlow) {
      // Migrate single skill document
      // Pass skillInfo.schemaVersion to help determine if migration is needed
      const docMigrationStart = performance.now();
      const docMigrationResult = migrateDocument(skillInfo.workFlow, (skillInfo as any).schemaVersion);
      console.log('[Perf][SkillLoader] document migration duration:', `${(performance.now() - docMigrationStart).toFixed(1)}ms`, filePath);
      migrated = docMigrationResult.migrated;
      
      if (migrated) {
        console.log('[SkillLoader] Document migration applied:', docMigrationResult);
      } else {
        console.log('[SkillLoader] Document migration not applied:', docMigrationResult);
      }
    }
    
    // 4. Auto-save if migration was applied
    if (migrated && autoSaveMigrated) {
      console.log('[SkillLoader] Auto-saving migrated files...');
      
      // Update schemaVersion on skillInfo
      (skillInfo as any).schemaVersion = CURRENT_SCHEMA_VERSION;
      skillInfo.lastModified = new Date().toISOString();
      
      try {
        // Create sanitized copies for saving (remove real API keys)
        const sanitizedSkillInfo = JSON.parse(JSON.stringify(skillInfo));
        sanitizeApiKeysDeep(sanitizedSkillInfo);
        
        // Save main skill file
        await writeSkillFile(filePath, JSON.stringify(sanitizedSkillInfo, null, 2));
        console.log('[SkillLoader] Saved migrated skill file:', filePath);
        
        // Save bundle file if exists
        if (bundle && bundlePath) {
          const sanitizedBundle = JSON.parse(JSON.stringify(bundle));
          sanitizedBundle.schemaVersion = CURRENT_SCHEMA_VERSION;
          sanitizeApiKeysDeep(sanitizedBundle);
          
          await writeSkillFile(bundlePath, JSON.stringify(sanitizedBundle, null, 2));
          console.log('[SkillLoader] Saved migrated bundle file:', bundlePath);
        }
      } catch (saveErr) {
        console.warn('[SkillLoader] Failed to auto-save migrated files:', saveErr);
        // Continue even if save fails - data is migrated in memory
      }
    }

    try {
      dataMappingPath = deriveDataMappingPath(filePath);
      const mappingResp = await readSkillFile(dataMappingPath);
      if (mappingResp?.success && mappingResp.data?.content) {
        dataMappingJson = mappingResp.data.content as string;
      } else {
        dataMappingJson = await loadDefaultDataMappingJson(isWeb);
      }
    } catch {
      dataMappingJson = await loadDefaultDataMappingJson(isWeb);
    }

    try {
      const mappingParseStart = performance.now();
      const parsedMapping = dataMappingJson ? JSON.parse(dataMappingJson) : null;
      console.log('[Perf][SkillLoader] data mapping parse duration:', `${(performance.now() - mappingParseStart).toFixed(1)}ms`, dataMappingPath || filePath);
      if (parsedMapping) {
        applyDataMappingToSkillInfo(skillInfo, parsedMapping);
      }
    } catch {
      // ignore invalid mapping JSON
    }
    
    console.timeEnd(`[Perf][SkillLoader] total ${filePath}`);
    console.log('[Perf][SkillLoader] total duration:', `${(performance.now() - totalStart).toFixed(1)}ms`, filePath);
    return {
      success: true,
      skillInfo,
      bundle,
      filePath,
      bundlePath,
      dataMapping: dataMappingJson,
      dataMappingPath,
      migrated,
    };
  } catch (error) {
    console.timeEnd(`[Perf][SkillLoader] total ${filePath}`);
    console.error('[SkillLoader] Error loading skill file:', error);
    return {
      success: false,
      filePath,
      migrated: false,
      error: error instanceof Error ? error.message : String(error),
    };
  }
}

/**
 * Load only bundle file with automatic migration
 * Used when bundle path is already known
 */
export async function loadBundleFile(bundlePath: string): Promise<{
  success: boolean;
  bundle?: SheetsBundle;
  migrated: boolean;
  error?: string;
}> {
  const ipcApi = IPCAPI.getInstance();
  
  try {
    console.log('[SkillLoader] Loading bundle file:', bundlePath);
    
    const bundleResp = await ipcApi.readSkillFile(bundlePath);
    if (!bundleResp.success || !bundleResp.data) {
      return {
        success: false,
        migrated: false,
        error: typeof bundleResp.error === 'string' ? bundleResp.error : 'Failed to read bundle file',
      };
    }
    
    const maybeBundle = JSON.parse(bundleResp.data.content);
    if (!looksLikeBundle(maybeBundle)) {
      return {
        success: false,
        migrated: false,
        error: 'File is not a valid bundle',
      };
    }
    
    const bundle = normalizeBundle(maybeBundle);
    if (!bundle) {
      return {
        success: false,
        migrated: false,
        error: 'Failed to normalize bundle',
      };
    }
    
    // Apply migration
    const migrationResult = migrateBundle(bundle);
    const migrated = migrationResult.migratedCount > 0;
    
    if (migrated) {
      console.log('[SkillLoader] Bundle migration applied:', migrationResult);
      
      // Auto-save
      try {
        (bundle as any).schemaVersion = CURRENT_SCHEMA_VERSION;
        await ipcApi.writeSkillFile({ filePath: bundlePath, content: JSON.stringify(bundle, null, 2) });
        console.log('[SkillLoader] Saved migrated bundle file:', bundlePath);
      } catch (saveErr) {
        console.warn('[SkillLoader] Failed to auto-save migrated bundle:', saveErr);
      }
    }
    
    return {
      success: true,
      bundle,
      migrated,
    };
  } catch (error) {
    console.error('[SkillLoader] Error loading bundle file:', error);
    return {
      success: false,
      migrated: false,
      error: error instanceof Error ? error.message : String(error),
    };
  }
}
