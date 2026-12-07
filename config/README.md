# Configuration examples

The agent is configured with environment variables (see `.env.example`).

- `agent.demo.env.example` enables real mutations so the approval and rollback
  flow can be demonstrated against the in-memory cluster.
- `agent.guarded-auto.env.example` allows only low-risk actions to auto-execute.
  High-risk actions still require a human approval.

Copy one next to the project as `.env` and edit values. Do not commit the result.
