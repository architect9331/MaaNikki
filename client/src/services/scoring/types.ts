export type CollectionRegion = 'wishfield' | 'izhan' | 'xixiya';
export type RegionPriorityMode = 'global' | 'ordered';

export interface RegionFilterConfig {
  /** Enabled regions included in all/power collection scope (non-empty). */
  enabled: CollectionRegion[];
  /** 'global' = cross-region optimal; 'ordered' = farm strictly in `order`. */
  priority: RegionPriorityMode;
  /** Priority order used when `priority === 'ordered'`. */
  order: CollectionRegion[];
}

export const ATTRIBUTES = ['典雅', '清新', '甜美', '性感', '帅气'];
export const HEART_GROUPS = ['发型', '外套', '衣服', '袜子', '鞋子', '饰品'];

export interface ScoreItem {
  id: number;
  type: number;
  curve: number;
  props: number[];
  tags: number[];
  visibleTags: number[];
  major: number;
  minor: number;
  excludes: number[];
  excludesTypes: number[];
  origin: number;
  name: string;
  quality: number;
}
export interface GameItem {
  score_id: string;
  web_id: string;
  group: string;
  name: string;
  part: string;
  quality: number;
  glow_reward: boolean;
}
export interface FieldBonus {
  description: string;
  value?: number;
  types: number[];
  tags: number[];
  major: number[];
  flat: number[];
  stat: number[];
  weight: number[];
  multiplier: number;
  add: number;
  global: boolean;
  countTag?: number;
  suits?: string[];
  refreshed?: boolean;
}
export type StarCondition =
  | { kind: 'rank'; rank: number }
  | { kind: 'pieces'; tags: number[]; props: number[]; count: number }
  | { kind: 'suit'; suit?: string; tags: number[]; props: number[]; refreshed: boolean };
export interface Match {
  name: string;
  group: string;
  area: number;
  weights: number[];
  tags: Record<string, number[]>;
  eurekaTags: Record<string, number[]>;
  tagBase: number;
  dressMultiplier: number;
  bonuses: FieldBonus[];
  choices: FieldBonus[];
  stars: { description: string; groups: StarCondition[][] }[];
  max_score?: number;
  thresholds?: Record<string, number>;
}
export interface SuitVariantCatalogEntry {
  id: string;
  suit_id: number;
  kind: 'evo' | 'glow';
  stage: number;
  name: string;
  game_items: number[];
}
export interface ScoringCatalog {
  schema_version: number;
  version: string;
  source: { name: string; url: string };
  items: Record<string, ScoreItem>;
  game_items: Record<string, GameItem>;
  matches: Record<string, Match>;
  suits: {
    id: string;
    items: number[];
    name: string;
    suit_id?: number;
    release_order?: number;
    release_season?: string;
    release_date?: string;
    variants?: SuitVariantCatalogEntry[];
  }[];
  curves: { ratios: number[]; costs: Record<string, number>[] }[];
  material_names: Record<string, string>;
  part_names: Record<string, string>;
  tag_names?: Record<string, string>;
}
export interface HeartSettings {
  flat: number[];
  stat: number[];
  part: number[];
  display: number;
}
export interface ScoringSettings {
  schema_version: 1;
  heart: HeartSettings;
  levels: Record<string, number>;
  rank_thresholds: Record<string, Record<string, number>>;
  updated_at?: string;
}
export interface WardrobeRecord {
  item_ids: number[];
  names: string[];
  source: string;
}
export interface CraftingMaterialMeta {
  id: string;
  name: string;
  kind: 'monster_craft' | 'monster_glow' | 'jihua' | 'world';
  realm?: 'monster' | 'jihua';
  option_case?: string;
  level?: string;
  energy?: number;
  drop?: number;
}
export interface CraftingSketch {
  id: string;
  name: string;
  category: 'suit' | 'piece';
  suit_id?: string | null;
  suit_name?: string | null;
  quality: number;
  part: string;
  costs: Record<string, number>;
  /** Virtual Copy-2 entry generated client-side for evolvable 4★/5★ suits. */
  isEvoCopy?: boolean;
  /** Original Copy-1 sketch ID when `isEvoCopy` is true. */
  baseSketchId?: string;
}
export interface CraftingCatalog {
  schema_version: number;
  sketches: CraftingSketch[];
  materials: Record<string, CraftingMaterialMeta>;
}
export interface GlowPlanState {
  enabled: boolean;
  completed?: boolean;
  source_label?: string;
  targets: Record<string, number>;
  updated_at?: string;
}
export type PlanMode = 'all' | 'power' | 'selected';
export type RenewalScope = 'complete_suits' | 'five_star' | 'five_plus_four_suits' | 'four_plus' | 'all';
export interface CraftingPlanState {
  mode: PlanMode;
  sketch_ids: string[];
}
export interface RenewalPlanState {
  /** Legacy flag from the standalone 焕新材料筹备 task; `source` supersedes it. */
  enabled?: boolean;
  /** What drives the 焕新材料 goal: this wardrobe plan, or fixed glow_plan targets. */
  source?: 'plan' | 'targets';
  mode: PlanMode;
  /** Clothing group id -> target level (10 full level, 11 renewed); used by 自选. */
  targets: Record<string, number>;
  /** Priority clothing group id -> target level (from 搭配计算); farmed first while level < target. */
  priority_targets?: Record<string, number>;
  /** Source label of the active priority batch. */
  priority_label?: string;
  updated_at?: string;
}
export interface BlessingPlanState {
  mode: PlanMode;
  /** Five-star blessing set names chased in 自选. */
  sets: string[];
  /** Number of final missing rainbow colors reserved for rare direct-to-rainbow items (ignored in 战力 mode). */
  rainbow_reserve?: number;
}
export interface BackpackScanSummary {
  updated_at?: string;
  complete?: boolean;
  tall_mode?: boolean;
  tab1?: { items?: number; clicked?: number; unknown?: number; complete?: boolean };
  tab2?: { items?: number; clicked?: number; unknown?: number; complete?: boolean };
  bling?: number;
  total_tracked?: number;
}
export interface SketchScanState {
  updated_at?: string;
  complete?: boolean;
  tall_mode?: boolean;
  /** Sketch IDs observed as unlocked in the game's 设计图 UI. */
  unlocked_ids?: string[];
  /** Sketch IDs directly observed as craftable (standalone piece or Copy-1 full-suit). */
  game_craftable_ids?: string[];
  /** Uncrafted Copy-1 suit sketch IDs where the game showed the glowing full-suit craftable badge. */
  game_full_suit_ids?: string[];
  /** Uncrafted Copy-1 suit sketch IDs where the game showed the partial-suit craftable badge. */
  game_partial_suit_ids?: string[];
  /** Copy-2 (evolution) suit sketch IDs where the game showed the glowing full-suit craftable badge. */
  game_evo_full_suit_ids?: string[];
  /** Copy-2 (evolution) suit sketch IDs where the game showed the partial-suit craftable badge. */
  game_evo_partial_suit_ids?: string[];
  /** Suit IDs whose Copy 2 was observed as already crafted even before evolution. */
  evo_crafted_suit_ids?: string[];
  /** Per-suit scanned progress `[owned, total, 'base' | 'evo']` keyed by suit_id. */
  suit_progress?: Record<string, [number, number, string]>;
  /** Extra craftable non-wardrobe blueprints (makeup / 奇想香氛 / 大喵斗篷). */
  extra_craftable?: { tab: string; name: string }[];
  scanned_count?: number;
  unmatched_count?: number;
  reason?: string | null;
}
export interface MaterialsState {
  inventory?: Record<string, number>;
  inventory_updated_at?: string;
  backpack_scanned_day?: string;
  backpack_summary?: BackpackScanSummary | null;
  sketch_scan?: SketchScanState | null;
  wardrobe_baseline_key?: string;
  crafted_consumed?: Record<string, number>;
  crafting_scope?: 'all' | 'suits';
  /** Whether 全收集 crafting includes Copy-2 (evolution copy) for 4★/5★ suits (default true). */
  crafting_include_evo?: boolean;
  crafting_plan?: CraftingPlanState | null;
  crafting_regions?: RegionFilterConfig | null;
  renewal_scope?: RenewalScope;
  renewal_plan?: RenewalPlanState | null;
  renewal_regions?: RegionFilterConfig | null;
  blessing_plan?: BlessingPlanState | null;
  blessing_regions?: RegionFilterConfig | null;
  renewal_baseline_key?: string;
  renewal_consumed?: Record<string, number>;
  glow_plan?: GlowPlanState | null;
  updated_at?: string;
}
export interface ScoringPayload {
  account_key: string;
  uid: string;
  snapshot: {
    complete: boolean;
    updated_at: string;
    scanned_count: number;
    parts: Record<string, { name: string; items: WardrobeRecord[] }>;
  } | null;
  blessing: {
    locks?: { complete?: boolean; groups?: { name: string; slot: string; level: number; locked_count: number }[] };
    items?: { name: string; slot: string; level: number; count: number; identity_known?: boolean }[];
  } | null;
  settings: ScoringSettings | null;
  catalog: ScoringCatalog;
  materials?: MaterialsState | null;
  crafting_catalog?: CraftingCatalog | null;
  item_sources?: {
    sources?: Record<string, string>;
    chests?: unknown;
  } | null;
}
export interface OwnedItem {
  id: string;
  gameId?: string;
  group?: string;
  name: string;
  level: number | null;
  evidence?: string;
  refreshReward?: string;
}
export interface GrowthGroup {
  id: string;
  name: string;
  part: string;
  owned: number;
  inferred: string | null;
  level: number | null;
}
export interface OwnedProfile {
  items: OwnedItem[];
  groups: GrowthGroup[];
  ownedGameIds: Set<string>;
  aligned: number;
  skipped: { name: string; part: string; reason: string }[];
  cosmetics: number;
}
export interface PieceScore {
  item: OwnedItem;
  type: number;
  from: number;
  level: number;
  score: number;
  attributeScores: number[];
  grownAttributes: number[];
  tagScore: number;
  multiplier: number;
  cost: Record<string, number>;
  /** Score gain above the effective current level (unknown levels default to 0). */
  gain?: number;
}
export interface OutfitResult {
  score: number;
  pieces: PieceScore[];
  globalScore: number;
  stars: (boolean | null)[];
  cost: Record<string, number>;
  unknownCostGroups: string[];
  choice: number | null;
  exact: boolean;
  targetMet: boolean | null;
}
export interface CalculationRequest {
  catalog: ScoringCatalog;
  owned: OwnedItem[];
  settings: ScoringSettings;
  matchId: string;
  matchIds?: string[];
  excludedIds?: string[];
  choice: number | null;
  goal: 'score' | 'stars';
}
export interface BatchUpgradeItem {
  groupId: string;
  item: OwnedItem;
  from: number;
  to: number;
  totalGain: number;
  stages: string[];
  cost: Record<string, number>;
}
export interface BatchStageSummary {
  matchId: string;
  matchName: string;
  current: OutfitResult | null;
  potential: OutfitResult | null;
  starPlan?: { status: 'ready' | 'upgrade' | 'blocked' | 'unavailable'; score?: number };
}
export interface BatchCalculationResult {
  goal: 'score' | 'stars';
  stages: BatchStageSummary[];
  cost: Record<string, number>;
  upgrades: BatchUpgradeItem[];
  unknownCostGroups: string[];
  elapsedMs: number;
}
export interface CalculationResult {
  current: OutfitResult | null;
  potential: OutfitResult | null;
  batch?: BatchCalculationResult | null;
  unknownGroups: number;
  elapsedMs: number;
}

export function emptySettings(): ScoringSettings {
  return { schema_version: 1, heart: { flat: Array(5).fill(0), stat: Array(6).fill(0), part: Array(6).fill(0), display: 0 }, levels: {}, rank_thresholds: {} };
}
