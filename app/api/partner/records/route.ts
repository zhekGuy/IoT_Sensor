import { neon } from "@neondatabase/serverless";
import { timingSafeEqual } from "crypto";
import { NextResponse } from "next/server";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const noStore = { "Cache-Control": "no-store" };

function authorised(req: Request) {
  const expected = process.env.PARTNER_API_KEY ?? "";
  const bearer = (req.headers.get("authorization") ?? "").replace(/^Bearer /, "");
  const got = bearer || (req.headers.get("x-api-key") ?? "");
  const a = Buffer.from(got);
  const b = Buffer.from(expected);
  return expected.length > 0 && a.length === b.length && timingSafeEqual(a, b);
}

const bad = (msg: string) =>
  NextResponse.json({ error: msg }, { status: 400, headers: noStore });

export async function GET(req: Request) {
  if (!authorised(req)) {
    return NextResponse.json(
      { error: "unauthorised" },
      { status: 401, headers: noStore }
    );
  }

  const dbUrl = process.env.DATABASE_URL;
  if (!dbUrl) {
    return NextResponse.json(
      { error: "server not configured" },
      { status: 500, headers: noStore }
    );
  }

  const p = new URL(req.url).searchParams;

  const afterId = p.get("after_id") === null ? 0 : Number(p.get("after_id"));
  if (!Number.isInteger(afterId) || afterId < 0) return bad("invalid after_id");

  const sinceRaw = p.get("since");
  if (sinceRaw !== null && Number.isNaN(Date.parse(sinceRaw))) {
    return bad("invalid since");
  }
  const since = sinceRaw ? new Date(sinceRaw).toISOString() : null;

  const station = p.get("station_id");
  if (station !== null && !/^[A-Za-z0-9_-]{1,64}$/.test(station)) {
    return bad("invalid station_id");
  }

  // latest=true returns the newest record(s); after_id and since are ignored
  const latest = p.get("latest") === "true";

  let limit = p.get("limit") === null ? (latest ? 1 : 500) : Number(p.get("limit"));
  if (!Number.isInteger(limit) || limit < 1) return bad("invalid limit");
  limit = Math.min(limit, 1000);

  try {
    const sql = neon(dbUrl);
    const rows = latest
      ? await sql`
          SELECT id, station_id, recorded_at, car, motorcycle, bus, truck, bicycle,
                 temp_c, humid_percent, wind_avg_ms, wind_max_ms, wind_dir_degree,
                 noise_dba, sensor_value_adc, status_code, status
          FROM sensor_recordsv1
          WHERE (${station}::text IS NULL OR station_id = ${station}::text)
          ORDER BY recorded_at DESC, id DESC
          LIMIT ${limit}
        `
      : await sql`
          SELECT id, station_id, recorded_at, car, motorcycle, bus, truck, bicycle,
                 temp_c, humid_percent, wind_avg_ms, wind_max_ms, wind_dir_degree,
                 noise_dba, sensor_value_adc, status_code, status
          FROM sensor_recordsv1
          WHERE id > ${afterId}
            AND (${station}::text IS NULL OR station_id = ${station}::text)
            AND (${since}::timestamptz IS NULL OR recorded_at >= ${since}::timestamptz)
          ORDER BY id
          LIMIT ${limit}
        `;

    const data = rows.map((r: any) => ({ ...r, id: Number(r.id) }));

    return NextResponse.json({ data }, { headers: noStore });
  } catch (err) {
    console.error(err);
    return NextResponse.json(
      { error: "database error" },
      { status: 500, headers: noStore }
    );
  }
}
