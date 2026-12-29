// Flat ESLint config (eslint 9+). TypeScript rules come from typescript-eslint.
import tseslint from 'typescript-eslint';

export default tseslint.config(
  {
    ignores: [
      'cdk.out/',
      'node_modules/',
      'coverage/',
      'dist/',
      'cdk-outputs*.json',
      // Python lambda standalone uv virtualenvs live under infra/lambda/*/.venv;
      // their third-party dependencies (e.g. aws-lambda-powertools) ship .js
      // assets that are not Galaxy TypeScript source.
      '**/.venv/',
    ],
  },
  ...tseslint.configs.recommended,
);