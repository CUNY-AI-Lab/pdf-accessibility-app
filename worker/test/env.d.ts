import type { Env as WorkerEnv } from "../src/env";

declare global {
  namespace Cloudflare {
    interface Env extends WorkerEnv {
      /** Private JWKs by algorithm: `{ "ML-DSA-87": ..., RS256: ... }`. */
      TEST_PRIVATE_JWKS: string;
    }
  }
}
