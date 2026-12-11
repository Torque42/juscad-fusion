# Working agreements

- Get the user's explicit approval before writing code.
- Discuss the work thoroughly with the user and settle important decisions together before implementation.
- For now, prioritize straightforward features that improve common engineering workflows.
- When proposing or implementing Fusion tools, consult the Fusion Mac demo (`../juscad-fusion-mac-demo`). Look at its tool catalogue for capability ideas and read the relevant native Fusion implementation and tests for API usage and known edge cases. Carry forward what fits the production harness.
- Base design discussions and implementation decisions on what makes the production harness capable, correct, and fast for engineers using Fusion. Favor simplicity where it serves that goal. Define the intended behavior independently of planned tests, demos, and fixtures. Derive tests from that behavior and revise them when it changes.
- Keep `SPECS.md` concise and current. Record agreed software specifications and indicate which are implemented and which are pending.
- Show the user the proposed change and get permission before creating or updating `SPECS.md`.

## Codex and OpenCode references

- Draw on Codex and OpenCode for behavior and implementation across the entire JusCAD harness. Check both projects for comparable approaches before making decisions. Read the relevant source code closely, including callers and tests where they explain the behavior. Use documentation, issue discussions, and other research alongside the code.
- If either project offers a reasonably applicable approach, discuss it with the user even for a small decision. Get the user's agreement before adopting it, adapting it, or choosing another approach. When neither project offers an applicable precedent, handle routine choices directly and bring important decisions to the user.
- Batch related decisions. For each one, show the applicable Codex and OpenCode approaches with source links, compare them with the JusCAD-specific options, and give a recommendation. Present shared approaches once and link both implementations.

## Worker workflow

- The main chat owns design discussions, approvals, and handoffs. Use subagents under this chat so the user can discuss the next item while approved work proceeds. Give each worker the agreed contract, relevant decisions, checkout, and scope. Relay any new decision to affected workers.
- For each approved implementation, assign three workers. Use GPT-6.2 Sol (`gpt-6.2-sol`) with extra-high reasoning effort (`xhigh`) for all three.
  1. **Implementer and tester.** One worker owns the change across the adapter and backend, plus any affected Pilot code. It runs its own rigorous tests, including edge cases, interactions with existing tools, and live Fusion or Pilot checks where applicable. It hands off the exact revision or unchanged working tree, test results, and known gaps.
  2. **Independent tester.** Starting from that handoff, independently exercise the agreed behavior through the relevant entry points. Probe failure cases and assumptions the implementer’s tests may have missed. Report reproducible failures and what was verified.
  3. **Code reviewer.** Starting from the same handoff, review the diff and affected callers against the contract. Check correctness, regressions, failure handling, and maintainability. Report actionable findings with file locations.
- Start fresh independent tester and reviewer subthreads for each new implementation. Run workers 2 and 3 in parallel after worker 1 finishes implementation and testing. Keep their review target stable. Coordinate access to the shared Fusion desktop explicitly so one worker’s actions cannot invalidate another’s results.
- The implementer owns fixes and reruns affected tests. Have the same tester and reviewer subthreads recheck fixes to that implementation before declaring it complete. Bring important design decisions back to the user.
- Return to the discussion after dispatch. Report material findings, blockers, and final verification in the main chat so the user can follow the work without managing the workers.
