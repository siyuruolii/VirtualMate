import path from "node:path";
import { DatabaseSync } from "node:sqlite";

export function readTraces(dataDir) {
  const db = new DatabaseSync(path.join(dataDir, "traces.sqlite3"));
  try {
    db.exec("PRAGMA busy_timeout = 5000");
    const runs = db
      .prepare("SELECT * FROM runs ORDER BY started_at ASC, rowid ASC")
      .all()
      .map((row) => ({
        ...row,
        message_ids: JSON.parse(row.message_ids_json),
        memory_ids: JSON.parse(row.memory_ids_json),
        attributes: JSON.parse(row.attributes_json),
        context_budget:
          row.context_budget_json === null
            ? null
            : JSON.parse(row.context_budget_json),
      }));
    const spanStmt = db.prepare(
      "SELECT * FROM spans WHERE run_id = ? ORDER BY sequence ASC",
    );
    return runs.map((run) => ({
      ...run,
      spans: spanStmt.all(run.run_id).map((span) => ({
        ...span,
        attributes: JSON.parse(span.attributes_json),
        context_budget:
          span.context_budget_json === null
            ? null
            : JSON.parse(span.context_budget_json),
        payload:
          span.payload_json === null ? null : JSON.parse(span.payload_json),
      })),
    }));
  } finally {
    db.close();
  }
}
