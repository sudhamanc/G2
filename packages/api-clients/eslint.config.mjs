// Flat ESLint config (eslint 9+). TypeScript rules come from typescript-eslint.
import tseslint from 'typescript-eslint';

export default tseslint.config(
  { ignores: ['node_modules/', 'coverage/', 'dist/', 'src/generated/'] },
  ...tseslint.configs.recommended,
);
