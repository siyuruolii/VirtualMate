import js from "@eslint/js";
import globals from "globals";
import tseslint from "typescript-eslint";

export default [
  { ignores: ["dist/**", "node_modules/**"] },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    files: ["**/*.cjs", "**/*.mjs"],
    languageOptions: { globals: globals.node },
  },
  {
    files: ["src/renderer/**/*.{ts,tsx}"],
    languageOptions: { globals: globals.browser },
  },
  {
    files: ["src/desktop/tests/**/*.mjs"],
    rules: {
      "no-restricted-syntax": [
        "error",
        {
          selector: "CallExpression[callee.property.name='waitForTimeout']",
          message:
            "Do not use fixed waitForTimeout sleeps in E2E tests; await post-action state transitions (e.g. waitFor or waitForCount from ./ui-helpers.mjs).",
        },
      ],
    },
  },
  {
    files: ["src/virtualmate/evaluation/assets/*.js"],
    languageOptions: { globals: globals.browser },
    rules: {
      "no-var": "off",
      "prefer-const": "off",
    },
  },
  { rules: { "@typescript-eslint/no-require-imports": "off" } },
];
