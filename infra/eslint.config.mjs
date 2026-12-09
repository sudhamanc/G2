// Flat ESLint config (eslint 9+). TypeScript rules come from typescript-eslint.
import tseslint from 'typescript-eslint';

export default tseslint.config(
  { ignores: ['cdk.out/', 'node_modules/', 'coverage/', 'dist/', 'cdk-outputs*.json'] },
  ...tseslint.configs.recommended,
);