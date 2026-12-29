# Tasks

## 1. Hosting

- [ ] 1.1 [devops-engineer] Add the web ACL custom resource. verify: `infra/lambda/web-firewall` tests pass
- [ ] 1.2 [devops-engineer] Add `Galaxy-dev-WebHosting`. verify: `infra/test/web-hosting-stack.test.ts` passes and synth is cdk-nag clean
- [ ] 1.3 [devops-engineer] Build the apps in `scripts/release.mjs`. verify: the release publishes a fresh build

## 2. Apps

- [ ] 2.1 [frontend-developer] Read settings from `/runtime-config.js`. verify: `runtimeConfig.test.ts` passes in both apps

## 3. Deploy

- [ ] 3.1 [devops-engineer] Release to create the addresses. verify: stack outputs exist
- [ ] 3.2 [devops-engineer] Register the addresses for sign-in and document transfer, and release. verify: the hosting checks in `scripts/smoke-test.mjs` pass
- [ ] 3.3 [test-engineer] Sign in to both apps and load data. verify: recorded in `factory/deploy-report.md`

## 4. Docs

- [ ] 4.1 [tech-writer] Document the addresses, ADR and runbook. verify: README and architecture brief say hosting is deployed
