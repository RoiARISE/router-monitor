interface Env {
  /** Secret configured via `wrangler secret put PUSH_TOKEN` (optional in type system so missing secret fails closed at runtime). */
  PUSH_TOKEN?: string;
}
