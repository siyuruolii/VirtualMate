# Domain Docs

VirtualMate uses a single-context documentation layout rooted at `GLOSSARY.md` and `docs/adr/`.

## Before exploring, read these

- **`GLOSSARY.md`** at the repo root.
- **`docs/adr/`**: read ADRs relevant to the area you are changing.

## Structure

```text
/
├── GLOSSARY.md
├── docs/adr/
│   └── 0001-...md .. 0011-...md
└── src/
```

## Conventions

- **Use the glossary's vocabulary**: When naming domain concepts in specs, issues, symbols, or tests, match the terms in `GLOSSARY.md` rather than inventing synonyms.
- **Flag ADR conflicts**: If a proposed design contradicts an existing ADR, surface it explicitly with the ADR number and rationale instead of silently overriding it.
