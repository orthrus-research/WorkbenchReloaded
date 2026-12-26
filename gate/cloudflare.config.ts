import { bindings, defineConfig, triggers } from "cf/config";
import * as entrypoint from "./src/index.ts" with { type: "cf-worker" };

export default defineConfig({
	worker: {
		name: "wb-gate",
		compatibilityDate: "2026-12-01",
		entrypoint,
		env: {
			DB: bindings.d1({ name: "wb-gate" }),
			// the GitHub App's private key (PKCS#1 PEM, as GitHub gives it) and its webhook secret
			APP_KEY: bindings.secret(),
			WEBHOOK_SECRET: bindings.secret(),
			// the App's client ID: the issuer of the tokens APP_KEY signs, not a secret
			APP_ID: bindings.text("Iv23lihAnuuBFa7YUbAP"),
			CHECK_NAME: bindings.text("wb/gate"),
		},
		// the round that expires leases and posts wb/gate on heads a missed delivery left without it
		triggers: [triggers.scheduled({ schedule: "*/5 * * * *" })],
		observability: {
			enabled: true,
			logs: { enabled: true, invocationLogs: true },
			traces: { enabled: true },
		},
	},
});
