export type Pending = { id: string; rule: string; deadline: number }
export type Asking = { id: string; summary: string; deadline: number }

declare module 'claude-code' {
  interface PluginState {
    'bom-senso-band': { pending: Pending | null; asking: Asking | null; now: number }
  }
}
