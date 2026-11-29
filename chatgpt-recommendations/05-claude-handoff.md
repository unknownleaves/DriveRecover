# Instructions to give Claude

Review the entire `chatgpt-recommendations` directory inside the DriveRecover repository.

Treat these recommendations as an independent engineering audit. Evaluate each finding against the existing codebase and prioritize the P0 safety and data-integrity issues before proceeding with performance or GUI improvements.

Requirements:

- Retain existing functionality and GUI quality.
- Do not sacrifice data integrity for speed.
- Prioritize lossless content preservation.
- Implement improvements incrementally rather than rewriting the application unnecessarily.
- Create regression tests before resolving critical defects.
- Benchmark performance before and after optimization.
- Document architectural decisions, implementation progress and test results.
- Reference the finding IDs from ChatGPT's audit in each relevant commit or pull request.
- Record any disagreements with the recommendations, including technical justification.

The objective is to establish a production-quality, secure, reliable and maintainable application with a solid engineering foundation.

Leave sufficient documentation and test evidence for ChatGPT to independently review the implementation.

## Supporting material

- [Proposed backend architecture](diagrams/backend-architecture.svg)
- [Foundation audit](01-foundation-audit.md)
- [Content preservation](02-content-preservation.md)
- [Performance](03-performance.md)
- [Validation roadmap](04-validation-roadmap.md)

Do not run destructive tests on real user drives. Use disposable fixtures and isolated virtual disks. Treat the diagram as a design proposal, not an instruction to rewrite everything at once.
