import { generateKeyPairSync } from "node:crypto";
import { cloudflareTest } from "@cloudflare/vitest-plugin";
import { defineConfig } from "vitest/config";

// The production Worker (wrangler.jsonc) runs in workerd. test/worker.ts adds
// a Gateway double the GATEWAY binding points to. Identity tokens are signed
// per run with an ML-DSA-87 key and an RSA key, the two keys Doorway publishes
// during its move off RS256; the Worker's CAIL_IDENTITY_JWKS holds both public
// halves.
function testKey(kid: string, alg: "ML-DSA-87" | "RS256") {
  const { publicKey, privateKey } =
    alg === "RS256" ? generateKeyPairSync("rsa", { modulusLength: 2048 }) : generateKeyPairSync("ml-dsa-87");
  return {
    publicJwk: { ...publicKey.export({ format: "jwk" }), kid, alg, use: "sig" },
    privateJwk: { ...privateKey.export({ format: "jwk" }), kid, alg },
  };
}
const mlDsa = testKey("pdf-accessibility-ml-dsa", "ML-DSA-87");
const rsa = testKey("pdf-accessibility-rsa", "RS256");

export default defineConfig({
  plugins: [
    cloudflareTest({
      main: "./test/worker.ts",
      wrangler: { configPath: "./wrangler.jsonc" },
      miniflare: {
        bindings: {
          CAIL_IDENTITY_JWKS: JSON.stringify({ keys: [rsa.publicJwk, mlDsa.publicJwk] }),
          RUNNER_TOKEN: "runner-secret",
          PDF_RELAY_MODELS: "qwen3-vl,budget-spent",
          MODEL_LED_JOBS: "on",
          TEST_PRIVATE_JWKS: JSON.stringify({ "ML-DSA-87": mlDsa.privateJwk, RS256: rsa.privateJwk }),
        },
        serviceBindings: { GATEWAY: { name: "cail-pdf-accessibility", entrypoint: "GatewayDouble" }, PDF_NOTICES: { name: "cail-pdf-accessibility", entrypoint: "NoticesDouble" } },
      },
    }),
  ],
  test: { include: ["test/**/*.test.ts"] },
});
