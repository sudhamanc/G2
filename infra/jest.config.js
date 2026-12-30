/** @type {import('jest').Config} */
module.exports = {
  preset: 'ts-jest',
  testEnvironment: 'node',
  testMatch: ['<rootDir>/test/**/*.test.ts'],
  // Never crawl CDK build output (staged Lambda assets can be gigabytes);
  // Jest's haste-map scan would otherwise dominate test startup.
  modulePathIgnorePatterns: ['<rootDir>/cdk.out/'],
  watchPathIgnorePatterns: ['<rootDir>/cdk.out/'],
  // Tests run against TypeScript sources via ts-jest's transpile-only mode
  // (tsconfig `isolatedModules`); full type checking is enforced separately
  // by `npm run typecheck`.
  // CDK stack tests are independent files and dominate the test wall time;
  // use up to 80% of CPUs (still bounded inside the workspace task pool).
  maxWorkers: '80%',
};
