---
name: software-design
description: Apply John Ousterhout's A Philosophy of Software Design (2nd ed.) when designing, writing, or refactoring code. Fight complexity with deep modules, information hiding, clean layer boundaries, and obvious interfaces.
---

# Software Design

The central goal of software design is to minimize **complexity**—anything that makes code hard to understand or modify. Complexity comes from **dependencies** and **obscurity**, and shows up as **change amplification** (one change touches many places), **cognitive load** (how much a reader must hold in mind), and **unknown unknowns** (not knowing what code must change or what invariants matter).

## Core principles

1. **Invest strategically, not tactically.** Working code is not enough. Avoid "tactical" quick patches that add special cases and leave technical debt; spend the small extra effort to leave the design cleaner than you found it.
2. **Build deep modules.** A module's value is its functionality; its cost is its interface. Aim for a small, simple interface hiding substantial implementation. Avoid "classitis" and tiny wrappers that add interface overhead without hiding complexity.
3. **Hide information inside one module.** Encapsulate each design decision (data format, protocol, storage layout, concurrency policy) in a single place. Group code by shared knowledge, not by execution order.
4. **Make modules somewhat general-purpose; pull specialization upward.** General-purpose interfaces are often simpler and deeper than over-specialized ones. Keep lower layers general and push use-case-specific logic toward the caller or edge. Only generalize when it simplifies the interface—never invent speculative frameworks.
5. **Different layer, different abstraction.** Adjacent layers should present distinct conceptual models. If a wrapper mirrors its callee's signature or concepts, collapse it or rethink the boundary.
6. **Pull complexity downward.** When complexity is unavoidable, handle it once inside the module rather than pushing configuration flags, boilerplate, or edge-case checks onto every caller.
7. **Define errors and special cases out of existence—without masking bugs.** Redesign contracts so benign edge cases are valid normal behavior (e.g., idempotent delete, empty input as a no-op, masking/aggregating exceptions at one boundary). **Boundary:** only eliminate errors when the normal behavior is unambiguously right for all callers; fail fast on invariant violations, corrupted state, or logic bugs rather than silently swallowing them.
8. **Design it twice and decide what matters.** Before implementing a non-trivial interface or module, sketch at least two genuinely different approaches and compare their interfaces and tradeoffs. Separate what is critical from what is incidental: make the important concepts prominent and minimize or hide the rest.

## Red flags (triggers to redesign)

| Red flag | Signal in code | Remedy |
| --- | --- | --- |
| **Shallow module** | Interface is nearly as complex as the implementation; callers write almost as much code as it saves | Widen scope, merge with caller/callee, or drop the wrapper |
| **Information leakage** | Same format, invariant, or decision appears in multiple modules | Consolidate the knowledge behind one module boundary |
| **Temporal decomposition** | Split strictly by "step 1, step 2, step 3" (e.g., read/process/write) while sharing format details | Re-group around shared knowledge instead of execution order |
| **Pass-through method / variable** | Forwards arguments to a similar signature or threads config through untouched layers | Expose the underlying class, dispatch directly, or use a context object |
| **Conjoined methods** | Cannot understand one function without reading another separated function | Merge them into one cohesive, longer function (prefer cohesion over tiny functions) |
| **Overexposure** | Callers must learn rare options or internals to do the common case | Provide sensible defaults and hide uncommon knobs |
| **Special-case accumulation** | Growing `if/else` chains for edge cases | Rethink the core abstraction so special cases become normal cases |
| **Hard to name / vague name** | Names like `data`, `manager`, `handle`, `process`, or struggling to pick a concise name | Re-examine the module's responsibility; split or clarify its purpose |

## Naming, comments, and obviousness

- **Comments capture what code cannot express.** Write interface comments for contracts, invariants, units, and edge-case semantics; write implementation comments for *why* and high-level intent. Never repeat syntax, and delete or update stale comments immediately.
- **Keep code obvious and consistent.** Follow the codebase's existing conventions so readers can rely on pattern recognition. Prefer straightforward control flow over clever indirection.
- **Balance length with cohesion.** Do not split a clean, linear function just to hit a line-count target if splitting forces readers to jump back and forth; split only when the extracted unit is genuinely self-contained and deeper.
