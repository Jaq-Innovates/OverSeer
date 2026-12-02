import csv
import io
import json
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Event, Persona, Post, Run


def _iter_run_records(s: Session, run: Run, batch_size: int = 1000):
    """Yield flat, self-contained dictionaries for every post in a run."""
    offset = 0
    while True:
        rows = s.execute(
            select(Post, Persona, Event)
            .join(Persona, Post.persona_id == Persona.id)
            .outerjoin(Event, Post.event_id == Event.id)
            .where(Post.run_id == run.id)
            .order_by(Post.sim_time.asc(), Post.id.asc())
            .limit(batch_size)
            .offset(offset)
        ).all()
        if not rows:
            break

        for p, u, ev in rows:
            yield {
                "post_id": p.id,
                "run_id": run.id,
                "scenario_seed": run.seed,
                "model_version": run.model_version,
                "timestamp": p.sim_time.isoformat(),
                "post_type": p.post_type,
                "category": p.category,
                "narrative": p.narrative or "",
                "text": p.text,
                "is_synthetic": p.is_synthetic,
                "parent_id": p.parent_id or "",
                "persona_id": u.id,
                "persona_handle": u.handle,
                "persona_type": u.persona_type,
                "source_event_id": ev.id if ev else "",
                "source_dataset": ev.source if ev else "injection",
                "source_event_ref": ev.source_id if ev else "",
            }
        offset += batch_size


def stream_run_export(s: Session, run: Run, fmt: str) -> StreamingResponse:
    fmt = fmt.lower()
    filename = f"overseer_run_{run.id}_seed_{run.seed}.{fmt}"

    if fmt == "jsonl":
        def gen_jsonl():
            for rec in _iter_run_records(s, run):
                yield json.dumps(rec) + "\n"

        return StreamingResponse(
            gen_jsonl(),
            media_type="application/x-ndjson",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    if fmt == "csv":
        def gen_csv():
            buf = io.StringIO()
            writer = None
            for rec in _iter_run_records(s, run):
                if writer is None:
                    writer = csv.DictWriter(buf, fieldnames=list(rec.keys()))
                    writer.writeheader()
                writer.writerow(rec)
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate(0)

        return StreamingResponse(
            gen_csv(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    if fmt == "parquet":
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise HTTPException(500, "pyarrow is required for Parquet exports (pip install pyarrow)") from exc

        records = list(_iter_run_records(s, run))
        table = pa.Table.from_pylist(records) if records else pa.table({})
        sink = io.BytesIO()
        pq.write_table(table, sink)
        sink.seek(0)

        return StreamingResponse(
            sink,
            media_type="application/vnd.apache.parquet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    raise HTTPException(400, f"Unsupported export format '{fmt}'. Use jsonl, csv, or parquet.")