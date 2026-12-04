#!/usr/bin/env node
import * as cdk from 'aws-cdk-lib';

// Galaxy CDK app entry point.
//
// Scaffolding only (task 1.2 of add-platform-baseline): task 3.4 wires the
// app-level tags (project=galaxy, env=dev), the RegionConfinementCheck and
// RequiredTagsCheck aspects, cdk-nag AwsSolutionsChecks, and the
// BaselineStack instantiation pinned to us-east-2.
new cdk.App();