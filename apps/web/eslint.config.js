/**
 * ESLint 配置（flat config，ESLint 9 的写法）。
 *
 * 之前仓库里 `npm run lint` 跑不起来：脚本指向 `eslint src/`，
 * 但完全没有配置文件，ESLint 9 会直接以"找不到配置"退出（exit 2）。
 *
 * 这里只用已经装好的两个包（`@eslint/js` + `typescript-eslint`），
 * 不额外引入 react-hooks 插件，目的是"能跑起来且不误报"，
 * 而不是一次性堆满规则。
 */
import js from "@eslint/js";
import tseslint from "typescript-eslint";

export default tseslint.config(
  {
    ignores: ["dist/**", "node_modules/**", "coverage/**"],
  },

  js.configs.recommended,
  ...tseslint.configs.recommended,

  {
    files: ["src/**/*.{ts,tsx}", "*.ts"],
    rules: {
      // TypeScript 自己会检查未定义变量，而 TS 的类型（DOM、Node 等）
      // ESLint 看不到，开着 no-undef 只会满屏误报。
      "no-undef": "off",

      // 允许 `_` 前缀表示"故意不用"，测试里的 stub 常用。
      "@typescript-eslint/no-unused-vars": [
        "warn",
        { argsIgnorePattern: "^_", varsIgnorePattern: "^_" },
      ],

      // any 在工具函数/第三方边界上确实躲不掉，降级成提示而不是报错。
      "@typescript-eslint/no-explicit-any": "warn",

      "no-console": ["warn", { allow: ["warn", "error"] }],
      eqeqeq: ["error", "smart"],
    },
  },

  {
    // 测试文件放宽限制
    files: ["src/**/*.test.{ts,tsx}"],
    rules: {
      "@typescript-eslint/no-explicit-any": "off",
      "no-console": "off",
    },
  },
);
