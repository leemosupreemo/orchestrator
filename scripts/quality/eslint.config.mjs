import globals from "globals";
export default [{
  files: ["**/*.js", "**/*.mjs"],
  languageOptions: { globals: globals.browser, sourceType: "script" },
  rules: {
    "no-undef": "error", "no-unreachable": "error", "no-dupe-keys": "error",
    "no-const-assign": "error", "no-func-assign": "error", "no-dupe-args": "error"
  }
}, {files: ["**/*.mjs"], languageOptions: {sourceType: "module", globals: globals.node}}];
