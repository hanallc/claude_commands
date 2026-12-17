// Run the page fixture scripts of test_memory_hover.py in one node process.
// Each request is one JSON line: {prefix, script, input}. The reply is one JSON line: {output} or {error}.
// Each request runs in a new V8 context, as a new node process runs it.
// The prefix holds the page functions. It compiles once, and each new context runs the compiled script.
// The script reads input with require('fs').readFileSync(0) and writes its result with process.stdout.write.
// console.log adds to the output and console.error adds to the error text, as stdout and stderr do.
'use strict';
const vm = require('node:vm');
const readline = require('node:readline');

const compiled = new Map();
readline.createInterface({input: process.stdin}).on('line', line => {
  const {prefix, script, input} = JSON.parse(line);
  let output = '';
  let errors = '';
  const write = text => { output += text; return true; };
  const toOutput = (...parts) => { output += parts.map(String).join(' ') + '\n'; };
  const toErrors = (...parts) => { errors += parts.map(String).join(' ') + '\n'; };
  const context = vm.createContext({
    require: name => {
      if (name === 'fs') return {readFileSync: () => input};
      throw new Error(`The fixture evaluator gives only the fs module, not ${name}.`);
    },
    process: {stdout: {write}},
    console: {log: toOutput, info: toOutput, debug: toOutput, warn: toErrors, error: toErrors},
    setTimeout, clearTimeout, setInterval, clearInterval, setImmediate, clearImmediate, queueMicrotask,
    structuredClone, URL, URLSearchParams, TextEncoder, TextDecoder,
  });
  let reply;
  try {
    if (!compiled.has(prefix)) compiled.set(prefix, new vm.Script(prefix, {filename: 'page-functions.cjs'}));
    compiled.get(prefix).runInContext(context);
    new vm.Script(script, {filename: 'fixture.cjs'}).runInContext(context);
    reply = {output};
  } catch (error) {
    reply = {error: output + errors + String(error?.stack ?? error)};
  }
  process.stdout.write(JSON.stringify(reply) + '\n');
});
