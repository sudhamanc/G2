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
      // Python workspaces under infra/lambda carry their own .venv trees
      // (thousands of third-party JS/text files); never lint or crawl them.
      '**/.venv/**',
      '**/venv/**',
      '**/__pycache__/**',
      '**/.pytest_cache/**',
      '**/.mypy_cache/**',
      '**/.ruff_cache/**',
    ],
  },
  ...tseslint.configs.recommended,
);