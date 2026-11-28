import { readFileSync, writeFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

const [backendModule, capturePath, resultPath] = process.argv.slice(2);
const { generateFromHar } = await import(pathToFileURL(backendModule));
const sanitizedCapture = readFileSync(capturePath, 'utf8');

// Observed values are examples. Future callers may supply other values.
const result = generateFromHar(sanitizedCapture, { enums: false });
const inferredContract = {
  openapi: JSON.parse(result.files['openapi.json']),
  warnings: result.warnings,
  leaks: result.leaks,
};
writeFileSync(resultPath, JSON.stringify(inferredContract));
