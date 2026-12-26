import { cloudflareTest, readD1Migrations } from "@cloudflare/vitest-plugin";
import { defineConfig } from "vite-plus";

export default defineConfig(async () => ({
	plugins: [
		cloudflareTest({
			config: true,
			miniflare: {
				// test values only: the deployed secrets come from cf deploy --secrets-file
				bindings: { WEBHOOK_SECRET: "test-webhook-secret", APP_KEY: "", TEST_MIGRATIONS: await readD1Migrations("./migrations") },
			},
		}),
	],
}));
