import { execFileSync } from "node:child_process";
import { copyFileSync } from "node:fs";

execFileSync(process.execPath, [
  "node_modules/esbuild-wasm/bin/esbuild", "src/main.tsx",
  "--outfile=dist/assets/app.js", "--bundle", "--minify",
  "--target=es2022", "--jsx=automatic", '--define:process.env.NODE_ENV="production"',
], { stdio: "inherit" });

copyFileSync("index.html", "dist/index.html");
copyFileSync("favicon.svg", "dist/assets/favicon.svg");
