# Working agreements

- Get the user's explicit approval before writing code.
- Discuss the work thoroughly with the user and settle important decisions together before implementation.
- When proposing or implementing Fusion tools, consult the Fusion Mac demo (`../juscad-fusion-mac-demo`). Look at its tool catalogue for capability ideas and read the relevant native Fusion implementation and tests for API usage and known edge cases. Carry forward what fits the production harness.
- Base design discussions and implementation decisions on what makes the production harness capable, correct, and fast for engineers using Fusion. Favor simplicity where it serves that goal. Define the intended behavior independently of planned tests, demos, and fixtures. Derive tests from that behavior and revise them when it changes.
- Keep `SPECS.md` concise and current. Record agreed software specifications and indicate which are implemented and which are pending.
- Show the user the proposed change and get permission before creating or updating `SPECS.md`.
