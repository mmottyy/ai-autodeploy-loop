# Codex V3 design notes

V1 ships with the Docker development container as its isolation boundary. The following are design topics for a future version. [V1 English guide](codex.md) · [V1 日本語ガイド](codex.ja.md)

1. **Three execution phases.** Run implementation, independent verification, and deployment handoff in separate trust contexts. Keep the deploy controller and the acceptance assertions outside the agent's writable environment.
2. **Pin the artifact to a Git tree.** Export the candidate by tree ID, verify that exact snapshot in a read-only environment, and bind the deploy request to the verified artifact. Define how the verified tree relates to the commit SHA consumed by the host.
3. **Isolate credentials.** Give model authentication only to the component that needs it. Keep it out of agent commands and the environment that runs generated tests. Evaluate short-lived credentials or a broker and define rotation and revocation.
4. **Control network access.** Limit model traffic to the endpoints required for authentication and inference. Evaluate the needed network access for each phase, including offline verification and protection against access to host or cloud metadata endpoints.
