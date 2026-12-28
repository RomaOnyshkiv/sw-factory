# 0001: LangGraph state machine with MongoDB checkpoints

**Status:** accepted (Phase 2)

**Context.** A run takes minutes to hours and stops several times for a human: questions, plan
approval, scope expansion, flash approval. Answers arrive through any channel, possibly after
the server restarted. The flow has loops (verify → fix → verify) with a budget, and every
transition must be audited.

**Decision.** The run is a LangGraph `StateGraph` (`fab.engine.graph`) whose nodes call the stage
objects. Human waits use `interrupt()`, and state is checkpointed to MongoDB with
`langgraph-checkpoint-mongodb`. The graph holds only routing state; the facts (task, run,
interactions, events) live in fab's own collections, and statuses change only through the
transition table in `fab.domain.transitions`.

**Consequences.**
- A run survives restarts. The worker resumes a graph by thread id after an answer or a crash.
- Stages must be safe to run again: one that waits for a human runs again when it is resumed,
  and it reads the answer from MongoDB.
- Two stores must agree (checkpoint and documents). The engine moves a task only through the
  transition table, and recovery ends runs that no worker drives.
- The engine is tested to 100% branch coverage with scripted stages, so routing is verified
  without goose.
