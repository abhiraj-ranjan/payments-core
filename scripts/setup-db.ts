/**
 * Creates the database (if missing) and loads db/schema.sql.
 *
 *   npm run db:setup            # create if missing, then load schema
 *   npm run db:setup -- --reset # drop everything first
 */
import { readFileSync } from "node:fs";
import pg from "pg";
import { loadConfig } from "../src/config";

const reset = process.argv.includes("--reset");
const config = loadConfig();
const url = new URL(config.databaseUrl);
const dbName = url.pathname.slice(1);

const adminUrl = new URL(config.databaseUrl);
adminUrl.pathname = "/postgres";
const admin = new pg.Client({ connectionString: adminUrl.toString() });
await admin.connect();
if (reset) {
  await admin.query(`DROP DATABASE IF EXISTS "${dbName}" WITH (FORCE)`);
  console.log(`dropped database ${dbName}`);
}
const exists = await admin.query(`SELECT 1 FROM pg_database WHERE datname = $1`, [dbName]);
if (exists.rowCount === 0) {
  await admin.query(`CREATE DATABASE "${dbName}"`);
  console.log(`created database ${dbName}`);
}
await admin.end();

const client = new pg.Client({ connectionString: config.databaseUrl });
await client.connect();
const hasSchema = await client.query(`SELECT 1 FROM information_schema.tables WHERE table_name = 'accounts'`);
if (hasSchema.rowCount === 0) {
  await client.query(readFileSync(new URL("../db/schema.sql", import.meta.url), "utf8"));
  console.log("schema loaded");
} else {
  console.log("schema already present (use --reset to recreate)");
}
await client.end();
