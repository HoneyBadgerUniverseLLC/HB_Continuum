import fs from "node:fs";
import path from "node:path";
import ts from "typescript";
import { fileURLToPath } from "node:url";

const root = path.dirname(fileURLToPath(import.meta.url));
const rust = fs.readFileSync(path.join(root, "../src-tauri/src/lib.rs"), "utf8");
const handler = rust.split("tauri::generate_handler![")[1].split("])")[0];
const registered = new Set(handler.match(/\w+/g));
const commands = new Map();
for (const match of rust.matchAll(/#\[tauri::command(?:\([^\]]*\))?\]\s*(?:#\[[^\]]*\]\s*)*(?:async\s+)?fn\s+(\w+)\s*\(([\s\S]*?)\)\s*->/g)) {
  const args = [...match[2].matchAll(/\b(\w+)\s*:\s*([^,\n]+)/g)]
    .filter(x => x[1] !== "state" && x[1] !== "app")
    .map(x => ({
      name: x[1].replace(/_([a-z])/g, (_, c) => c.toUpperCase()),
      optional: x[2].startsWith("Option<"),
    }));
  commands.set(match[1], args);
}
let checked = 0;
const errors = [];
function walk(dir) {
  for (const file of fs.readdirSync(dir)) {
    const p = path.join(dir, file);
    if (fs.statSync(p).isDirectory()) { walk(p); continue; }
    if (!/\.(ts|vue)$/.test(file)) continue;
    let source = fs.readFileSync(p, "utf8");
    if (file.endsWith(".vue")) source = source.match(/<script[^>]*>([\s\S]*?)<\/script>/)?.[1] || "";
    const ast = ts.createSourceFile(p, source, ts.ScriptTarget.Latest, true);
    function visit(node) {
      if (ts.isCallExpression(node) && node.arguments[0] && ts.isStringLiteral(node.arguments[0])) {
        const name = ts.isPropertyAccessExpression(node.expression)
          ? node.expression.name.text : node.expression.getText(ast);
        if (["invoke", "start", "startJob"].includes(name)) {
          const method = node.arguments[0].text;
          const spec = commands.get(method);
          const location = path.relative(root, p) + ":" + (ast.getLineAndCharacterOfPosition(node.getStart(ast)).line + 1);
          checked++;
          if (!spec || !registered.has(method)) {
            errors.push(location + " unregistered command " + method);
          } else {
            const params = node.arguments[1];
            // Object spreads or computed argument bags require a runtime contract test.
            if (!params || (ts.isObjectLiteralExpression(params) && !params.properties.some(ts.isSpreadAssignment))) {
              const actual = params ? params.properties.map(x => x.name?.getText(ast).replace(/['"]/g, "")) : [];
              const extra = actual.filter(x => !spec.some(z => z.name === x));
              const missing = spec.filter(z => !z.optional && !actual.includes(z.name)).map(z => z.name);
              if (extra.length || missing.length)
                errors.push(location + " " + method + " unexpected=[" + extra + "] missing=[" + missing + "]");
            }
          }
        }
      }
      ts.forEachChild(node, visit);
    }
    visit(ast);
  }
}
walk(path.join(root, "src"));
if (checked < 100) errors.push("Unexpectedly few desktop calls checked: " + checked);
if (errors.length) {
  console.error(errors.join("\n"));
  process.exitCode = 1;
} else {
  console.log("Desktop command contracts: " + checked + " literal calls checked.");
}

