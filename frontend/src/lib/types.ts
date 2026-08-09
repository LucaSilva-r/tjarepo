export type Cabinet = {
  cabinet_id: string;
  serial: string;
  name: string;
  game: string;
  game_name: string;
  build: string;
  version: string;
  song_inject: boolean;
  config_version: number;
  agent_ever: boolean;
  agent_online: boolean;
  agent_state: string;
  agent_seen: number;
  agent_transport: "poll" | "wss";
  agent_capabilities: string[];
  agent_health: AgentHealth;
  installed_games: InstalledGame[];
  games_updated_at: number;
  autoboot_dir: string;
  autoboot_delay: number;
  flavor: string;
  last_seen: number;
  have: string[];
  reported_cfg: string;
  managed: boolean;
  selection: string[];
  queued_selection: string[] | null;
  selection_seq: number;
  acked_seq: number;
  desired_ack: number;
  active_seq: number;
  verify_generation: number;
  verify_ack: number;
  package_states: Record<string, {
    revision: string;
    state: string;
    error_code: string;
  }>;
  operation_seq: number;
  operation_phase: string;
  operation_done: number;
  operation_total: number;
  operation_failed: number;
  operation_song: string;
  operation_error: string;
  transfer_active: boolean;
  transfer_asset: string;
  transfer_done: number;
  transfer_total: number;
  transfer_bps: number;
  config_pending: Record<string, string>;
  update_pending: {
    id: string;
    sha1: string;
    version: string;
    size: number;
    filename: string;
    flavor: string;
    note: string;
    uploaded_at: number;
  } | null;
  update_dispatched: boolean;
  update_installed_id: string;
  update_installed_version: string;
  update_phase: string;
  update_done: number;
  update_total: number;
  update_error: string;
  control_online: boolean;
  control_operator: boolean;
  itaiko: ItaikoDevice[];
};

/* One entry per ITAIKO drum the cabinet has plugged in, in USB attach order.
   Empty on cabinets without ITAIKO hardware, which is what hides the panel. */
export type ItaikoDevice = {
  index: number;
  input_state: "disconnected" | "starting" | "ready" | "error";
  settings_state: "unavailable" | "idle" | "reading" | "saving" | "error";
  version: string;
  edition: string;
  /* Firmware USB mode token, e.g. KEYBOARD_P1 — which player this drum drives.
     Empty on firmware that predates the report. */
  mode: string;
  settings: Record<string, number>;
  error: string;
  code?: string;
  operation_id?: string;
};

/* Relayed from webMAN's own info page, so every field is best-effort: a
   different edition, language or build simply reports fewer of them. 0 and ""
   mean "not reported", never a real reading. */
export type AgentHealth = {
  cpu_temp: number;
  rsx_temp: number;
  max_temp?: number;
  fan_percent: number;
  mem_kb?: number;
  gpu_mhz?: number;
  vram_mhz?: number;
  hdd_free?: string;
  firmware?: string;
  runtime?: string;
  power_ons?: number;
  text?: string;
  updated_at?: number;
};

export type InstalledGame = {
  directory: string;
  title_id: string;
  title: string;
  version: string;
  has_icon: boolean;
};

export type ZucchiniUpdate = {
  id: string;
  sha1: string;
  version: string;
  size: number;
  filename: string;
  flavor: string;
  note: string;
  uploaded_at: number;
};

export type SongCategory = { id: string; title: string; song_count: number };

export type Song = {
  id: string;
  title: string;
  display_title?: string;
  subtitle?: string;
  category: string;
  source?: string;
  rev?: string;
};

export type Library = {
  hash?: string;
  categories: SongCategory[];
  songs: Song[];
};

export type ManagedSong = Song & {
  source: "tja" | "osu";
  conversion_status: "ready" | "failed" | "queued" | "processing" | "retrying" | "unconverted" | "not_found";
  conversion_error: string;
  conversion_updated_at: string;
};

export type ManagedLibrary = {
  categories: { id: string; title: string }[];
  songs: ManagedSong[];
};
