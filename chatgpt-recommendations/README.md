# ChatGPT engineering review — 2026-11-29

Scope: static review of main tree bd7549b0d524cb75e7e4ebc06d52351c2f41ab62. Reviewed README, core, CLI, disk adapter, server, Condense, evidence, free-space and updater excerpts, Windows CI and Condense test. No runtime tests, physical media validation or exhaustive security audit performed. Findings are code observations or explicitly identified risks, not measured performance results.

Priority: P0 = release blocker for affected destructive feature; P1 = reliability/security; P2 = measured optimization. Preserve existing modular backend, demo mode, GUI, Windows installer tests, SMB integration test, read-only recovery and two-stage duplicate hashing. Avoid wholesale rewrite.

Read [findings](01-foundation-audit.md), [content preservation](02-content-preservation.md), [performance](03-performance.md), [quality gates and handoff](04-validation-roadmap.md). Claude/ChatGPT: implement small PRs, reference finding IDs, add failing regression tests first, record evidence and decisions. Never claim a test passed without logs. Do not run destructive tests against real user disks. Owner approves changes to destructive defaults and lossy policies. Review is documentation only.
